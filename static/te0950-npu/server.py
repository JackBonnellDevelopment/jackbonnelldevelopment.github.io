#!/usr/bin/env python3
"""NPU inference HTTP server for the TE0950 (run on the board).

  python3 server.py --model yolox --snapshot /home/amd-edf/snapshot_yolox --port 8080
  python3 server.py --model ssd --snapshot /home/amd-edf/snapshot --port 8080

POST /infer  raw image bytes (image/jpeg or image/png)  -> JSON detections
GET  /health                                           -> status
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import Any


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

import numpy as np

from ssd_postprocess import COCO_DICT, Encoder, dboxes_R34_coco
from yolox_postprocess import INPUT_SIZE as YOLOX_SIZE
from yolox_postprocess import decode_outputs as yolox_decode
from yolox_postprocess import letterbox_nchw

SSD_INPUT_SIZE = 1200
_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
_MEAN_255 = _MEAN * 255.0
_STD_255 = _STD * 255.0

try:
    import cv2 as _cv2  # type: ignore
except ImportError:
    _cv2 = None


def _ssd_decode_and_prep(data: bytes) -> tuple[np.ndarray, int, int]:
    """SSD-ResNet34: decode + resize 1200² + ImageNet normalize → NHWC batch."""
    cv2 = _cv2
    if cv2 is not None:
        arr = np.frombuffer(data, dtype=np.uint8)
        bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if bgr is None:
            raise ValueError("failed to decode image")
        h_ori, w_ori = bgr.shape[:2]
        bgr = cv2.resize(bgr, (SSD_INPUT_SIZE, SSD_INPUT_SIZE), interpolation=cv2.INTER_LINEAR)
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        x = rgb.astype(np.float32)
        x -= _MEAN_255
        x /= _STD_255
        return np.expand_dims(x, 0), w_ori, h_ori

    from PIL import Image

    img = Image.open(io.BytesIO(data)).convert("RGB")
    w_ori, h_ori = img.size
    resized = np.asarray(img.resize((SSD_INPUT_SIZE, SSD_INPUT_SIZE), Image.BILINEAR), dtype=np.float32)
    resized /= 255.0
    resized -= _MEAN
    resized /= _STD
    return np.expand_dims(resized, 0), w_ori, h_ori


def _yolox_decode_and_prep(data: bytes) -> tuple[np.ndarray, int, int, float]:
    """YOLOX: decode + letterbox 640 → NCHW float32 batch + ratio."""
    cv2 = _cv2
    if cv2 is None:
        raise RuntimeError("OpenCV required for YOLOX letterbox preprocess")
    arr = np.frombuffer(data, dtype=np.uint8)
    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if bgr is None:
        raise ValueError("failed to decode image")
    h_ori, w_ori = bgr.shape[:2]
    batch, ratio = letterbox_nchw(bgr, YOLOX_SIZE)
    return batch, w_ori, h_ori, ratio


class NpuEngine:
    def __init__(self, snapshot: Path, score_threshold: float, mock: bool, model: str):
        self.snapshot = snapshot
        self.score_threshold = score_threshold
        self.mock = mock
        self.model = model
        self.encoder = Encoder(dboxes_R34_coco()) if model == "ssd" else None
        self.runner = None
        self.backend = "mock" if mock else "uninitialized"
        if not mock:
            self._init_runner()

    def _init_runner(self) -> None:
        snap = str(self.snapshot)
        os.environ.setdefault("VAISW_SNAPSHOT_DIRECTORY", snap)
        os.environ.setdefault("VAISW_SNAPSHOT_MODE", "embedded")
        try:
            import vart_ml  # type: ignore

            self.runner = vart_ml.VartMLRunner(snapshot_dir=snap)
            self.backend = "vart_ml"
            print("model", self.model)
            print("vart_ml inputs", self.runner.input_names, self.runner.input_shapes)
            print("vart_ml outputs", self.runner.output_names, self.runner.output_shapes)
            return
        except Exception as exc:
            print("vart_ml init failed:", exc)
            pass
        try:
            import VART  # type: ignore

            os.chdir(snap)
            self.runner = VART.Runner()
            self.backend = "VART"
            return
        except Exception as exc:
            raise RuntimeError(
                "VART/vart_ml is not available on this rootfs. "
                "Install vartml-sw (meta-vitis-ai) or start with --mock to test the IP path. "
                f"Detail: {exc}"
            ) from exc

    def _decode_ssd(self, outs, w_ori: int, h_ori: int) -> list[dict[str, Any]]:
        if isinstance(outs, (list, tuple)) and len(outs) >= 2:
            a, b = outs[0], outs[1]
            if getattr(a, "ndim", 0) == 3 and a.shape[1] == 4:
                ploc, plabel = a, b
            elif getattr(b, "ndim", 0) == 3 and b.shape[1] == 4:
                plabel, ploc = a, b
            else:
                plabel, ploc = a, b
        else:
            plabel, ploc = outs
        loc, label, prob = self.encoder.decode_batch(ploc, plabel, 0.50, 200)[0]
        detections: list[dict[str, Any]] = []
        for i in range(prob.shape[0] - 1, -1, -1):
            score = float(prob[i])
            if score < self.score_threshold:
                break
            class_id = int(label[i])
            detections.append(
                {
                    "label": COCO_DICT[class_id] if 0 <= class_id < len(COCO_DICT) else str(class_id),
                    "class_id": class_id,
                    "score": round(score, 4),
                    "bbox_xyxy": [
                        int(loc[i][0] * w_ori),
                        int(loc[i][1] * h_ori),
                        int(loc[i][2] * w_ori),
                        int(loc[i][3] * h_ori),
                    ],
                }
            )
        return detections

    def infer(self, image_bytes: bytes) -> dict[str, Any]:
        t0 = time.perf_counter()
        ratio = 1.0
        if self.model == "yolox":
            batch, w_ori, h_ori, ratio = _yolox_decode_and_prep(image_bytes)
        else:
            batch, w_ori, h_ori = _ssd_decode_and_prep(image_bytes)
        pre_ms = (time.perf_counter() - t0) * 1000.0

        if self.mock:
            detections = [
                {
                    "label": "person",
                    "score": 0.91,
                    "bbox_xyxy": [
                        int(0.2 * w_ori),
                        int(0.2 * h_ori),
                        int(0.6 * w_ori),
                        int(0.8 * h_ori),
                    ],
                }
            ]
            ms = (time.perf_counter() - t0) * 1000.0
            print(
                f"[infer] {w_ori}x{h_ori}  pre={pre_ms:.1f}ms  npu=0.0ms  total={ms:.1f}ms  "
                f"dets={len(detections)}  backend=mock model={self.model}",
                flush=True,
            )
            return {
                "ok": True,
                "backend": self.backend,
                "model": self.model,
                "width": w_ori,
                "height": h_ori,
                "latency_ms": round(ms, 2),
                "pre_latency_ms": round(pre_ms, 2),
                "npu_latency_ms": 0.0,
                "detections": detections,
                "note": "mock mode — NPU not used",
            }

        t_npu0 = time.perf_counter()
        outs = self.runner.run(batch)
        npu_ms = (time.perf_counter() - t_npu0) * 1000.0

        t_dec0 = time.perf_counter()
        if self.model == "yolox":
            detections = yolox_decode(
                outs,
                ratio,
                conf_thre=self.score_threshold,
                nms_thre=0.45,
            )
        else:
            detections = self._decode_ssd(outs, w_ori, h_ori)
        dec_ms = (time.perf_counter() - t_dec0) * 1000.0
        ms = (time.perf_counter() - t0) * 1000.0
        print(
            f"[infer] {w_ori}x{h_ori}  pre={pre_ms:.1f}ms  npu={npu_ms:.1f}ms  "
            f"dec={dec_ms:.1f}ms  total={ms:.1f}ms  dets={len(detections)}  "
            f"backend={self.backend} model={self.model}",
            flush=True,
        )
        return {
            "ok": True,
            "backend": self.backend,
            "model": self.model,
            "snapshot": str(self.snapshot),
            "width": w_ori,
            "height": h_ori,
            "latency_ms": round(ms, 2),
            "pre_latency_ms": round(pre_ms, 2),
            "npu_latency_ms": round(npu_ms, 2),
            "decode_latency_ms": round(dec_ms, 2),
            "detections": detections,
        }


def make_handler(engine: NpuEngine):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/health":
                self._json(
                    200,
                    {
                        "ok": True,
                        "backend": engine.backend,
                        "model": engine.model,
                        "snapshot": str(engine.snapshot),
                        "mock": engine.mock,
                    },
                )
                return
            self._json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path.rstrip("/") != "/infer":
                self._json(404, {"ok": False, "error": "not found"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                self._json(400, {"ok": False, "error": "empty body"})
                return
            data = self.rfile.read(length)
            try:
                result = engine.infer(data)
                self._json(200, result)
            except Exception as exc:
                print(f"[infer] ERROR: {exc}", flush=True)
                self._json(
                    500,
                    {
                        "ok": False,
                        "error": str(exc),
                        "trace": traceback.format_exc(),
                    },
                )

    return Handler


def main() -> int:
    ap = argparse.ArgumentParser(description="TE0950 NPU IP inference server")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument(
        "--model",
        choices=("yolox", "ssd"),
        default=os.environ.get("NPU_MODEL", "yolox"),
        help="Detector family (yolox@640 or ssd-resnet34@1200)",
    )
    ap.add_argument(
        "--snapshot",
        default=None,
        help="Path to VA snapshot directory (embedded export root or snapshot/)",
    )
    ap.add_argument("--score", type=float, default=0.5)
    ap.add_argument(
        "--mock",
        action="store_true",
        help="Skip VART; return a fake detection (for testing client/network)",
    )
    ap.add_argument(
        "--xclbin",
        default=os.environ.get("NPU_XCLBIN", "/boot/npu.xclbin"),
        help="Optional xclbin to program at startup via xrt-smi",
    )
    args = ap.parse_args()

    if args.snapshot:
        snap = Path(args.snapshot)
    else:
        env_snap = os.environ.get("NPU_SNAPSHOT")
        if env_snap:
            snap = Path(env_snap)
        elif args.model == "yolox":
            snap = Path.home() / "snapshot_yolox"
        else:
            snap = Path.home() / "snapshot"

    if (snap / "embedded_export").is_dir():
        pass
    elif (snap / "snapshot" / "embedded_export").is_dir():
        snap = snap / "snapshot"
    elif not args.mock and not snap.exists():
        print(f"snapshot not found: {snap}", file=sys.stderr)
        return 2

    if args.xclbin and Path(args.xclbin).is_file() and not args.mock:
        rc = os.system(f"xrt-smi program -u {args.xclbin} >/tmp/xrt-program.log 2>&1")
        print(f"xrt-smi program rc={rc} ({args.xclbin})")

    engine = NpuEngine(snap, args.score, args.mock, args.model)
    httpd = ThreadedHTTPServer((args.host, args.port), make_handler(engine))
    print(
        f"listening on http://{args.host}:{args.port} backend={engine.backend} "
        f"model={args.model} snapshot={snap}"
    )
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Send an image or video to the TE0950 NPU server over IP.

  python client.py --host 192.168.8.195 photo.jpg
  python client.py --host 192.168.8.195 clip.mp4
  python client.py --host 192.168.8.195 clip.mp4 --every 2 --max-frames 100
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

_VIDEO_EXTS = {".mp4", ".avi", ".mov", ".mkv", ".webm", ".m4v", ".wmv"}

# Distinct colors cycling per detection (RGB)
_PALETTE = [
    (0, 200, 80),
    (255, 90, 40),
    (40, 140, 255),
    (255, 200, 0),
    (200, 60, 200),
    (0, 220, 220),
    (255, 120, 180),
]


def _post_infer(host: str, port: int, data: bytes, ctype: str, timeout: float) -> tuple[dict, float]:
    url = f"http://{host}:{port}/infer"
    req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": ctype})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8")
    rtt = (time.perf_counter() - t0) * 1000.0
    return json.loads(body), rtt


def _draw_boxes_pil(img, detections):
    from PIL import ImageDraw, ImageFont

    out = img.copy().convert("RGB")
    draw = ImageDraw.Draw(out)
    try:
        font = ImageFont.truetype("arial.ttf", max(14, out.height // 40))
    except OSError:
        font = ImageFont.load_default()

    for i, d in enumerate(detections):
        box = d.get("bbox_xyxy")
        if not box or len(box) != 4:
            continue
        x0, y0, x1, y1 = [int(v) for v in box]
        color = _PALETTE[i % len(_PALETTE)]
        label = f"{d.get('label', '?')} {float(d.get('score', 0)):.2f}"
        draw.rectangle([x0, y0, x1, y1], outline=color, width=max(2, out.width // 400))
        tb = draw.textbbox((x0, y0), label, font=font)
        pad = 2
        ty1 = tb[1] - (tb[3] - tb[1]) - pad * 2
        if ty1 < 0:
            ty1 = y0
            y_text = y0 + pad
        else:
            y_text = ty1 + pad
        draw.rectangle(
            [x0, ty1, tb[2] + pad * 2, ty1 + (tb[3] - tb[1]) + pad * 2],
            fill=color,
        )
        draw.text((x0 + pad, y_text), label, fill=(0, 0, 0), font=font)
    return out


def _draw_boxes_bgr(frame, detections):
    import cv2

    out = frame.copy()
    for i, d in enumerate(detections):
        box = d.get("bbox_xyxy")
        if not box or len(box) != 4:
            continue
        x0, y0, x1, y1 = [int(v) for v in box]
        color = _PALETTE[i % len(_PALETTE)][::-1]  # RGB -> BGR
        label = f"{d.get('label', '?')} {float(d.get('score', 0)):.2f}"
        cv2.rectangle(out, (x0, y0), (x1, y1), color, max(2, out.shape[1] // 400))
        cv2.putText(
            out,
            label,
            (x0, max(16, y0 - 6)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            color,
            1,
            cv2.LINE_AA,
        )
    return out


def _side_by_side(left, right, latency_ms=None, npu_ms=None, ndets=0):
    from PIL import Image, ImageDraw, ImageFont

    h = max(left.height, right.height)
    gap = 8
    header = 48
    canvas = Image.new("RGB", (left.width + gap + right.width, h + header), (24, 24, 24))
    canvas.paste(left, (0, header))
    canvas.paste(right, (left.width + gap, header))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("arial.ttf", 16)
        font_sm = ImageFont.truetype("arial.ttf", 14)
    except OSError:
        font = ImageFont.load_default()
        font_sm = font
    draw.text((8, 8), "original", fill=(200, 200, 200), font=font)
    draw.text((left.width + gap + 8, 8), "detections", fill=(200, 200, 200), font=font)
    bits = [f"{ndets} dets"]
    if npu_ms is not None:
        bits.append(f"NPU {npu_ms:.1f} ms")
    if latency_ms is not None:
        bits.append(f"total {latency_ms:.1f} ms")
    draw.text((8, 28), "  |  ".join(bits), fill=(120, 220, 140), font=font_sm)
    return canvas


def _side_by_side_bgr(
    left, right, latency_ms=None, npu_ms=None, ndets=0, frame_i=None, fps=None
):
    """OpenCV BGR side-by-side with the same header layout as the PIL image viewer."""
    import cv2
    import numpy as np

    h = max(left.shape[0], right.shape[0])
    gap = 8
    header = 48
    out_w = left.shape[1] + gap + right.shape[1]
    canvas = np.full((h + header, out_w, 3), 24, dtype=np.uint8)
    canvas[header : header + left.shape[0], : left.shape[1]] = left
    x1 = left.shape[1] + gap
    canvas[header : header + right.shape[0], x1 : x1 + right.shape[1]] = right
    cv2.putText(canvas, "original", (8, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (200, 200, 200), 1, cv2.LINE_AA)
    cv2.putText(
        canvas,
        "detections",
        (x1 + 8, 22),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.55,
        (200, 200, 200),
        1,
        cv2.LINE_AA,
    )
    bits = [f"{ndets} dets"]
    if npu_ms is not None:
        bits.append(f"NPU {npu_ms:.1f} ms")
    if latency_ms is not None:
        bits.append(f"total {latency_ms:.1f} ms")
    if fps is not None:
        bits.append(f"{fps:.1f} FPS")
    if frame_i is not None:
        bits.append(f"frame {frame_i}")
    cv2.putText(
        canvas,
        "  |  ".join(bits),
        (8, 42),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.5,
        (120, 220, 140),
        1,
        cv2.LINE_AA,
    )
    return canvas


def _open_viewer(path: Path) -> None:
    path = path.resolve()
    print(f"opening viewer: {path}", flush=True)
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # type: ignore[attr-defined]
        return
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
        return
    subprocess.Popen(["xdg-open", str(path)])


def _print_board(payload: dict, rtt: float) -> None:
    dets = payload.get("detections") or []
    print("---- board ----", flush=True)
    print(
        f"  backend={payload.get('backend')}  model={payload.get('model')}  "
        f"{payload.get('width')}x{payload.get('height')}  detections={len(dets)}",
        flush=True,
    )
    for key, label in (
        ("pre_latency_ms", "preprocess"),
        ("npu_latency_ms", "NPU latency"),
        ("decode_latency_ms", "decode"),
        ("latency_ms", "board total"),
    ):
        if payload.get(key) is not None:
            print(f"  {label + ':':14s} {float(payload[key]):.1f} ms", flush=True)
    print(f"  client RTT:    {rtt:.1f} ms", flush=True)
    print("---- detections ----", flush=True)
    for d in dets:
        print(f"  {d.get('label'):16s}  {float(d.get('score', 0)):.3f}  {d.get('bbox_xyxy')}", flush=True)


def _run_image(args) -> int:
    print(f"-> POST http://{args.host}:{args.port}/infer  ({args.media.name})", flush=True)
    data = args.media.read_bytes()
    ctype = mimetypes.guess_type(str(args.media))[0] or "application/octet-stream"
    try:
        payload, rtt = _post_infer(args.host, args.port, data, ctype, args.timeout)
    except urllib.error.URLError as exc:
        print(f"request failed: {exc}", file=sys.stderr)
        print("Is the board server running?", file=sys.stderr)
        return 1

    if args.out:
        args.out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    if not payload.get("ok"):
        print(json.dumps(payload, indent=2))
        return 1

    dets = payload.get("detections") or []
    _print_board(payload, rtt)

    if not args.no_viz:
        from PIL import Image

        src = Image.open(args.media).convert("RGB")
        boxed = _draw_boxes_pil(src, dets)
        combo = _side_by_side(
            src,
            boxed,
            latency_ms=payload.get("latency_ms"),
            npu_ms=payload.get("npu_latency_ms"),
            ndets=len(dets),
        )
        viz_path = args.viz or args.media.with_name(args.media.stem + "_viz.jpg")
        combo.save(viz_path, quality=92)
        print(f"wrote {viz_path}", flush=True)
        if not args.no_show:
            print(f"opening viewer: {viz_path}", flush=True)
            _open_viewer(viz_path)
    return 0


def _run_video(args) -> int:
    import cv2

    cap = cv2.VideoCapture(str(args.media))
    if not cap.isOpened():
        print(f"cannot open video: {args.media}", file=sys.stderr)
        return 2

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    gap = 8
    header = 48
    viz_w = w * 2 + gap
    viz_h = h + header
    out_path = args.viz or args.media.with_name(args.media.stem + "_viz.mp4")
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = None if args.no_viz else cv2.VideoWriter(
        str(out_path), fourcc, fps / max(1, args.every), (viz_w, viz_h)
    )
    show = not args.no_show
    win = "NPU detections"
    if show:
        cv2.namedWindow(win, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(win, min(1280, viz_w), min(720, viz_h))

    print(
        f"-> video {args.media.name}  {w}x{h} @ {fps:.1f}fps  "
        f"every={args.every}  max_frames={args.max_frames or 'all'}",
        flush=True,
    )
    if show:
        print(f"live viewer: '{win}'  (press q to stop)", flush=True)

    frame_i = 0
    sent = 0
    npu_sum = 0.0
    rtt_sum = 0.0
    stop = False
    t_run0 = time.perf_counter()
    while not stop:
        ok, frame = cap.read()
        if not ok:
            break
        if frame_i % args.every != 0:
            frame_i += 1
            continue
        if args.max_frames and sent >= args.max_frames:
            break

        ok_enc, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        if not ok_enc:
            frame_i += 1
            continue
        try:
            payload, rtt = _post_infer(
                args.host, args.port, buf.tobytes(), "image/jpeg", args.timeout
            )
        except urllib.error.URLError as exc:
            print(f"frame {frame_i}: request failed: {exc}", file=sys.stderr)
            break

        if not payload.get("ok"):
            print(f"frame {frame_i}: {payload}", flush=True)
            frame_i += 1
            continue

        dets = payload.get("detections") or []
        npu = float(payload.get("npu_latency_ms") or 0)
        board = float(payload.get("latency_ms") or 0)
        npu_sum += npu
        rtt_sum += rtt
        sent += 1
        elapsed = time.perf_counter() - t_run0
        fps_live = sent / elapsed if elapsed > 0 else 0.0
        npu_fps = 1000.0 / npu if npu > 0 else 0.0
        print(
            f"  frame {frame_i:5d}  dets={len(dets):2d}  "
            f"npu={npu:5.1f}ms ({npu_fps:5.1f} FPS)  "
            f"board={board:5.1f}ms  rtt={rtt:5.1f}ms  "
            f"pipe={fps_live:5.1f} FPS",
            flush=True,
        )

        combo = _side_by_side_bgr(
            frame,
            _draw_boxes_bgr(frame, dets),
            latency_ms=board,
            npu_ms=npu,
            ndets=len(dets),
            frame_i=frame_i,
            fps=fps_live,
        )
        if writer is not None:
            writer.write(combo)
        if show:
            cv2.imshow(win, combo)
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27):
                print("viewer quit", flush=True)
                stop = True

        frame_i += 1

    cap.release()
    if show:
        cv2.destroyWindow(win)
    if writer is not None:
        writer.release()
        print(f"wrote {out_path}  ({sent} frames)", flush=True)
        if show and sent > 0:
            _open_viewer(out_path)

    if sent:
        elapsed = time.perf_counter() - t_run0
        avg_npu = npu_sum / sent
        avg_rtt = rtt_sum / sent
        pipe_fps = sent / elapsed if elapsed > 0 else 0.0
        npu_fps = 1000.0 / avg_npu if avg_npu > 0 else 0.0
        rtt_fps = 1000.0 / avg_rtt if avg_rtt > 0 else 0.0
        print(
            f"---- summary ----  frames={sent}  elapsed={elapsed:.1f}s\n"
            f"  avg NPU={avg_npu:.1f}ms  ({npu_fps:.1f} FPS NPU-only)\n"
            f"  avg RTT={avg_rtt:.1f}ms  ({rtt_fps:.1f} FPS RTT-limited)\n"
            f"  pipeline={pipe_fps:.1f} FPS  (end-to-end processed)",
            flush=True,
        )
    return 0 if sent else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="TE0950 NPU IP inference client (image or video)")
    ap.add_argument("--host", required=True, help="Board IP or hostname")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("media", type=Path, help="Image (jpg/png) or video (mp4/avi/...)")
    ap.add_argument("--out", type=Path, default=None, help="Write JSON (image mode only)")
    ap.add_argument(
        "--viz",
        type=Path,
        default=None,
        help="Output path (default: <stem>_viz.jpg or _viz.mp4)",
    )
    ap.add_argument("--no-viz", action="store_true", help="Skip drawing boxes / output media")
    ap.add_argument("--no-show", action="store_true", help="Do not open the result")
    ap.add_argument("--every", type=int, default=1, help="Video: process every Nth frame")
    ap.add_argument("--max-frames", type=int, default=0, help="Video: stop after N processed frames (0=all)")
    ap.add_argument("--timeout", type=float, default=120.0)
    args = ap.parse_args()

    if not args.media.is_file():
        print(f"file not found: {args.media}", file=sys.stderr)
        return 2

    if args.media.suffix.lower() in _VIDEO_EXTS:
        return _run_video(args)
    return _run_image(args)


if __name__ == "__main__":
    raise SystemExit(main())

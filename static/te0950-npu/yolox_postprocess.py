"""YOLOX postprocess (numpy only — no torch) for TE0950 board deploy.

Ported from Vitis-AI versal_ve/examples/python_examples/yolox/yolox_postprocess.py
and yolox_npu_runner.py letterbox preprocess.
"""
from __future__ import annotations

import numpy as np

INPUT_SIZE = 640  # YOLOX-s default test size

COCO_CLASSES = [
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck",
    "boat", "traffic light", "fire hydrant", "stop sign", "parking meter", "bench",
    "bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra",
    "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove",
    "skateboard", "surfboard", "tennis racket", "bottle", "wine glass", "cup",
    "fork", "knife", "spoon", "bowl", "banana", "apple", "sandwich", "orange",
    "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse",
    "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink",
    "refrigerator", "book", "clock", "vase", "scissors", "teddy bear",
    "hair drier", "toothbrush",
]


def letterbox_nchw(bgr: np.ndarray, input_size: int = INPUT_SIZE) -> tuple[np.ndarray, float]:
    """Letterbox BGR image to input_size², return NCHW float32 batch and scale ratio."""
    import cv2

    h, w = bgr.shape[:2]
    r = min(input_size / h, input_size / w)
    nh, nw = int(h * r), int(w * r)
    resized = cv2.resize(bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
    padded = np.full((input_size, input_size, 3), 114, dtype=np.uint8)
    padded[:nh, :nw] = resized
    # NCHW float32 — YOLOX VA path does not apply ImageNet mean/std
    x = padded.transpose(2, 0, 1).astype(np.float32)
    x = np.ascontiguousarray(x)
    return np.expand_dims(x, 0), r


def nms(boxes: np.ndarray, scores: np.ndarray, nms_thr: float) -> list[int]:
    """Single-class NMS (numpy)."""
    x1 = boxes[:, 0]
    y1 = boxes[:, 1]
    x2 = boxes[:, 2]
    y2 = boxes[:, 3]
    areas = (x2 - x1 + 1.0) * (y2 - y1 + 1.0)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        w = np.maximum(0.0, xx2 - xx1 + 1.0)
        h = np.maximum(0.0, yy2 - yy1 + 1.0)
        inter = w * h
        ovr = inter / (areas[i] + areas[order[1:]] - inter)
        inds = np.where(ovr <= nms_thr)[0]
        order = order[inds + 1]
    return keep


def _to_xyxy(pred: np.ndarray) -> np.ndarray:
    """cx,cy,w,h -> x1,y1,x2,y2 in-place-ish copy of first 4 cols."""
    out = pred.copy()
    out[:, 0] = pred[:, 0] - pred[:, 2] / 2.0
    out[:, 1] = pred[:, 1] - pred[:, 3] / 2.0
    out[:, 2] = pred[:, 0] + pred[:, 2] / 2.0
    out[:, 3] = pred[:, 1] + pred[:, 3] / 2.0
    return out


def post_process(
    prediction: np.ndarray,
    num_classes: int = 80,
    conf_thre: float = 0.25,
    nms_thre: float = 0.45,
) -> list[np.ndarray | None]:
    """Numpy YOLOX postprocess.

    prediction: (B, N, 85) with [cx, cy, w, h, obj, cls0..cls79]
    returns list of (M, 7) arrays: x1,y1,x2,y2,obj,cls_conf,cls_id
    """
    if prediction.ndim == 2:
        prediction = prediction[np.newaxis, ...]
    prediction = prediction.astype(np.float32, copy=False)
    output: list[np.ndarray | None] = [None] * prediction.shape[0]
    for bi in range(prediction.shape[0]):
        image_pred = prediction[bi]
        if image_pred.shape[0] == 0:
            continue
        xyxy = _to_xyxy(image_pred)
        class_conf = image_pred[:, 5 : 5 + num_classes].max(axis=1)
        class_pred = image_pred[:, 5 : 5 + num_classes].argmax(axis=1).astype(np.float32)
        obj = image_pred[:, 4]
        scores = obj * class_conf
        mask = scores >= conf_thre
        if not np.any(mask):
            continue
        dets = np.concatenate(
            [
                xyxy[mask, :4],
                obj[mask, None],
                class_conf[mask, None],
                class_pred[mask, None],
            ],
            axis=1,
        )
        keep = nms(dets[:, :4], dets[:, 4] * dets[:, 5], nms_thre)
        output[bi] = dets[keep]
    return output


def decode_outputs(
    outs,
    ratio: float,
    conf_thre: float = 0.25,
    nms_thre: float = 0.45,
) -> list[dict]:
    """Turn VartMLRunner outputs into detection dicts in original image coords."""
    # Prefer a single (1,N,85) or (N,85) tensor; else concatenate if multiple heads.
    if isinstance(outs, (list, tuple)):
        if len(outs) == 1:
            pred = np.asarray(outs[0])
        else:
            # Some exports wrap differently — take the largest last-dim==85 array
            cands = [np.asarray(o) for o in outs]
            cands = [c for c in cands if c.ndim >= 2 and c.shape[-1] >= 85]
            if not cands:
                pred = np.asarray(outs[0])
            else:
                pred = max(cands, key=lambda c: c.size)
    else:
        pred = np.asarray(outs)

    if pred.ndim == 3 and pred.shape[0] == 1:
        pass
    elif pred.ndim == 2:
        pred = pred[np.newaxis, ...]
    elif pred.ndim == 3 and pred.shape[-1] != 85 and pred.shape[1] == 85:
        pred = np.transpose(pred, (0, 2, 1))

    # Flatten odd layouts to (1, N, 85)
    if pred.ndim == 3 and pred.shape[-1] > 85:
        pred = pred[..., :85]
    if pred.ndim != 3:
        pred = pred.reshape(1, -1, 85)

    processed = post_process(pred, 80, conf_thre, nms_thre)[0]
    detections: list[dict] = []
    if processed is None:
        return detections
    for row in processed:
        x1, y1, x2, y2, obj, cls_conf, cls_id = row.tolist()
        score = float(obj * cls_conf)
        cid = int(cls_id)
        detections.append(
            {
                "label": COCO_CLASSES[cid] if 0 <= cid < len(COCO_CLASSES) else str(cid),
                "class_id": cid,
                "score": round(score, 4),
                "bbox_xyxy": [
                    int(x1 / ratio),
                    int(y1 / ratio),
                    int(x2 / ratio),
                    int(y2 / ratio),
                ],
            }
        )
    detections.sort(key=lambda d: d["score"], reverse=True)
    return detections

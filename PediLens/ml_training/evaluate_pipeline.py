#!/usr/bin/env python3
"""
End-to-end evaluation of the shipped CoreML models, replicating the iOS pipeline in
`CoreMLWoundDetectionService.swift` (thresholds, crop geometry, component selection,
truncation retry, deduplication and full-frame fallback).

Unlike the per-stage metrics written by the training scripts, every score here is computed
on the *full image* against the ground-truth mask, with Stage 2 driven by Stage-1
*predicted* boxes. Pipelines compared:

  two_stage            Stage 1 -> Stage 2 crops, no fallback (PR #51 as first submitted)
  two_stage_fallback   ...plus full-frame fallback when Stage 1/2 finds nothing (evaluated, not shipped)
  full_frame           new segmenter on the full frame + 2.8x refinement (single-model path)
  oracle_roi           Stage 2 on ground-truth boxes (upper bound; not achievable on device)
  baseline_main        the 256x256 U-Net shipped on `main`, full frame + refinement

Usage:
    python evaluate_pipeline.py \
        --manifest dfu_dataset_manifest.json \
        --leakage-audit models/split_leakage_audit.json \
        --baseline-model /path/to/main/WoundSegmentation.mlpackage
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import coremltools as ct
import cv2
import numpy as np
from PIL import Image

# Constants mirrored from CoreMLWoundDetectionService.swift
DETECTOR_CONF = 0.35
DETECTOR_NMS_IOU = 0.45
MAX_WOUNDS = 8
SEG_THRESHOLD = 0.5
MIN_FULL_FRAME_AREA = 80
MIN_ROI_AREA = 45
CROP_MARGIN = 2.8
MIN_CROP_SIDE = 48
DEDUP_IOU = 0.65
MIN_BOX_SIDE = 0.01

Box = Tuple[float, float, float, float]  # x1, y1, x2, y2 in pixels


# MARK: - Model wrappers

class CoreMLSegmenter:
    """Runs a segmentation mlpackage on an RGB uint8 array with Vision-style `.scaleFill`."""

    def __init__(self, path: Path) -> None:
        self.model = ct.models.MLModel(str(path), compute_units=ct.ComputeUnit.CPU_AND_GPU)
        spec = self.model.get_spec().description
        self.input_name = spec.input[0].name
        self.output_name = spec.output[0].name
        self.size = (spec.input[0].type.imageType.width, spec.input[0].type.imageType.height)

    def __call__(self, rgb: np.ndarray) -> np.ndarray:
        img = Image.fromarray(rgb).resize(self.size, Image.BILINEAR)
        out = np.asarray(self.model.predict({self.input_name: img})[self.output_name], dtype=np.float32)
        return np.squeeze(out)  # (H, W) probabilities


class CoreMLDetector:
    def __init__(self, path: Path) -> None:
        self.model = ct.models.MLModel(str(path), compute_units=ct.ComputeUnit.CPU_AND_GPU)
        spec = self.model.get_spec().description
        self.input_name = spec.input[0].name
        self.output_name = spec.output[0].name
        self.size = (spec.input[0].type.imageType.width, spec.input[0].type.imageType.height)

    def __call__(self, rgb: np.ndarray) -> List[Tuple[Box, float]]:
        """Returns NMS-filtered proposals as pixel boxes with scores, best first."""
        h, w = rgb.shape[:2]
        img = Image.fromarray(rgb).resize(self.size, Image.BILINEAR)
        det = np.asarray(self.model.predict({self.input_name: img})[self.output_name], dtype=np.float32).reshape(-1, 5)
        det = det[det[:, 4] >= DETECTOR_CONF]
        cx, cy, bw, bh, score = det.T
        x1 = np.clip(cx - bw / 2, 0, 1)
        y1 = np.clip(cy - bh / 2, 0, 1)
        x2 = np.clip(cx + bw / 2, 0, 1)
        y2 = np.clip(cy + bh / 2, 0, 1)
        keep = ((x2 - x1) >= MIN_BOX_SIDE) & ((y2 - y1) >= MIN_BOX_SIDE)
        boxes = [((a * w, b * h, c * w, d * h), float(s)) for a, b, c, d, s in zip(x1[keep], y1[keep], x2[keep], y2[keep], score[keep])]
        boxes.sort(key=lambda t: -t[1])
        kept: List[Tuple[Box, float]] = []
        for box, s in boxes:
            if all(box_iou(box, k[0]) <= DETECTOR_NMS_IOU for k in kept):
                kept.append((box, s))
        return kept[:MAX_WOUNDS]


# MARK: - Geometry helpers (mirror WoundDetectionGeometry)

def box_iou(a: Box, b: Box) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def square_crop(box: Box, margin: float, img_w: int, img_h: int) -> Tuple[int, int, int]:
    """Returns (x0, y0, side) like `squareCropRect(around:margin:imageWidth:imageHeight:)`."""
    bw, bh = box[2] - box[0], box[3] - box[1]
    side = min(min(img_w, img_h), max(MIN_CROP_SIDE, float(np.ceil(max(bw, bh) * margin))))
    mx, my = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    x0 = int(np.floor(min(max(0.0, mx - side / 2), img_w - side)))
    y0 = int(np.floor(min(max(0.0, my - side / 2), img_h - side)))
    return x0, y0, int(side)


def components(mask: np.ndarray, min_area: int) -> List[np.ndarray]:
    """4-connected components (matches the Swift BFS) as boolean masks."""
    n, labels = cv2.connectedComponents(mask.astype(np.uint8), connectivity=4)
    out = []
    for k in range(1, n):
        comp = labels == k
        if comp.sum() >= max(min_area, 20):
            out.append(comp)
    return out


def touches_edge(comp: np.ndarray, margin: int) -> bool:
    ys, xs = np.nonzero(comp)
    h, w = comp.shape
    return bool((xs <= margin).any() or (ys <= margin).any() or (xs >= w - 1 - margin).any() or (ys >= h - 1 - margin).any())


def touches_interior_crop_edge(comp: np.ndarray, x0: int, y0: int, side: int, img_w: int, img_h: int) -> bool:
    ys, xs = np.nonzero(comp)
    h, w = comp.shape
    return bool(
        (x0 > 0 and (xs < 1).any())
        or (y0 > 0 and (ys < 1).any())
        or (x0 + side < img_w and (xs > w - 2).any())
        or (y0 + side < img_h and (ys > h - 2).any())
    )


def paste(comp: np.ndarray, x0: int, y0: int, side: int, img_h: int, img_w: int) -> np.ndarray:
    full = np.zeros((img_h, img_w), dtype=bool)
    full[y0 : y0 + side, x0 : x0 + side] = cv2.resize(comp.astype(np.uint8), (side, side), interpolation=cv2.INTER_NEAREST) > 0
    return full


def mask_box(mask: np.ndarray) -> Box:
    ys, xs = np.nonzero(mask)
    return float(xs.min()), float(ys.min()), float(xs.max() + 1), float(ys.max() + 1)


# MARK: - Pipelines (each returns a list of full-resolution wound masks)

def segment_roi(rgb: np.ndarray, box: Box, segmenter: CoreMLSegmenter, retry: bool = True) -> Optional[np.ndarray]:
    img_h, img_w = rgb.shape[:2]
    margin = CROP_MARGIN
    for attempt in range(2 if retry else 1):
        x0, y0, side = square_crop(box, margin, img_w, img_h)
        prob = segmenter(rgb[y0 : y0 + side, x0 : x0 + side])
        mh, mw = prob.shape
        scale = side / mw
        bw, bh = box[2] - box[0], box[3] - box[1]
        search = (box[0] - 0.25 * bw, box[1] - 0.25 * bh, box[2] + 0.25 * bw, box[3] + 0.25 * bh)

        best = None
        for comp in components(prob >= SEG_THRESHOLD, MIN_ROI_AREA):
            ys, xs = np.nonzero(comp)
            cx, cy = x0 + (xs.mean() + 0.5) * scale, y0 + (ys.mean() + 0.5) * scale
            if search[0] <= cx <= search[2] and search[1] <= cy <= search[3]:
                if best is None or comp.sum() > best.sum():
                    best = comp
        if best is None:
            return None
        if not touches_interior_crop_edge(best, x0, y0, side, img_w, img_h):
            return paste(best, x0, y0, side, img_h, img_w)
        if not retry or side >= min(img_w, img_h) or attempt == 1:
            return None if retry else paste(best, x0, y0, side, img_h, img_w)
        margin *= 2
    return None


def dedupe(masks: List[Tuple[np.ndarray, float]]) -> List[np.ndarray]:
    kept: List[Tuple[np.ndarray, float]] = []
    for m, conf in sorted(masks, key=lambda t: -t[1]):
        if all(box_iou(mask_box(m), mask_box(k[0])) <= DEDUP_IOU for k in kept):
            kept.append((m, conf))
    return [m for m, _ in kept]


def run_two_stage(rgb, detector, segmenter, retry=True) -> List[np.ndarray]:
    masks = []
    for box, score in detector(rgb):
        m = segment_roi(rgb, box, segmenter, retry=retry)
        if m is not None:
            masks.append((m, score))
    return dedupe(masks)


def run_full_frame(rgb, segmenter, margin: float = CROP_MARGIN) -> List[np.ndarray]:
    """Single-model path: full-frame components, edge filter, then `margin`x refinement."""
    img_h, img_w = rgb.shape[:2]
    prob = segmenter(rgb)
    mh, mw = prob.shape
    out = []
    for comp in components(prob >= SEG_THRESHOLD, MIN_FULL_FRAME_AREA):
        if touches_edge(comp, 4):
            continue
        coarse = cv2.resize(comp.astype(np.uint8), (img_w, img_h), interpolation=cv2.INTER_NEAREST) > 0
        refined = refine(rgb, coarse, segmenter, margin)
        out.append(refined if refined is not None else coarse)
    return out


def refine(rgb, coarse: np.ndarray, segmenter, margin: float = CROP_MARGIN) -> Optional[np.ndarray]:
    img_h, img_w = rgb.shape[:2]
    box = mask_box(coarse)
    side = float(np.ceil(max(box[2] - box[0], box[3] - box[1]) * margin))
    if side < 16 or side >= min(img_w, img_h) * 0.8:
        return None
    mx, my = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    x0 = int(np.floor(min(max(0.0, mx - side / 2), img_w - side)))
    y0 = int(np.floor(min(max(0.0, my - side / 2), img_h - side)))
    side = int(side)
    prob = segmenter(rgb[y0 : y0 + side, x0 : x0 + side])
    scale = side / prob.shape[1]
    best = None
    for comp in components(prob >= SEG_THRESHOLD, MIN_FULL_FRAME_AREA):
        ys, xs = np.nonzero(comp)
        cx, cy = x0 + (xs.mean() + 0.5) * scale, y0 + (ys.mean() + 0.5) * scale
        if box[0] <= cx <= box[2] and box[1] <= cy <= box[3] and (best is None or comp.sum() > best.sum()):
            best = comp
    if best is None or touches_edge(best, 2):
        return None
    refined = paste(best, x0, y0, side, img_h, img_w)
    ratio = refined.sum() / max(1, coarse.sum())
    return refined if 0.5 <= ratio <= 2.0 else None


def run_oracle(rgb, gt_boxes: Sequence[Box], segmenter) -> List[np.ndarray]:
    masks = [segment_roi(rgb, b, segmenter, retry=False) for b in gt_boxes]
    return [m for m in masks if m is not None]


# MARK: - Metrics

def score_image(pred_masks: List[np.ndarray], gt: np.ndarray) -> Dict[str, float]:
    pred = np.zeros_like(gt) if not pred_masks else np.logical_or.reduce(pred_masks)
    inter = float((pred & gt).sum())
    p, g = float(pred.sum()), float(gt.sum())
    dice = 2 * inter / (p + g) if p + g > 0 else 1.0
    iou = inter / (p + g - inter) if p + g - inter > 0 else 1.0
    return {
        "dice": dice,
        "iou": iou,
        "found": float(len(pred_masks) > 0),
        "hit": float(inter > 0),  # at least one predicted wound overlaps the true wound
        "area_rel_err": abs(p - g) / g if g > 0 else float("nan"),
    }


def aggregate(rows: List[Dict[str, float]]) -> Dict[str, float]:
    if not rows:
        return {}
    arr = {k: np.array([r[k] for r in rows], dtype=np.float64) for k in rows[0]}
    return {
        "n": len(rows),
        "mean_dice": float(arr["dice"].mean()),
        "median_dice": float(np.median(arr["dice"])),
        "mean_iou": float(arr["iou"].mean()),
        "no_wound_returned_rate": float(1 - arr["found"].mean()),
        "wound_hit_rate": float(arr["hit"].mean()),
        "median_area_rel_err": float(np.nanmedian(arr["area_rel_err"])),
        "area_within_20pct": float(np.nanmean(arr["area_rel_err"] <= 0.20)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="End-to-end CoreML pipeline evaluation on the held-out test split.")
    parser.add_argument("--manifest", type=Path, default=Path("dfu_dataset_manifest.json"))
    parser.add_argument("--split", default="test")
    parser.add_argument("--detector", type=Path, default=Path("../PediLens/Resources/WoundDetector.mlpackage"))
    parser.add_argument("--segmenter", type=Path, default=Path("../PediLens/Resources/WoundSegmentation.mlpackage"))
    parser.add_argument("--baseline-model", type=Path, default=None, help="WoundSegmentation.mlpackage from `main`")
    parser.add_argument("--leakage-audit", type=Path, default=None, help="output of near_duplicates.py")
    parser.add_argument("--output", type=Path, default=Path("models/pipeline_eval.json"))
    args = parser.parse_args()

    with open(args.manifest) as f:
        records = json.load(f)["splits"][args.split]
    leaked = set()
    if args.leakage_audit:
        with open(args.leakage_audit) as f:
            leaked = set(json.load(f)["leaked_ids"].get(args.split, []))

    detector = CoreMLDetector(args.detector)
    segmenter = CoreMLSegmenter(args.segmenter)
    baseline = CoreMLSegmenter(args.baseline_model) if args.baseline_model else None

    pipelines: Dict[str, Callable] = {
        "two_stage": lambda rgb, gt_boxes: run_two_stage(rgb, detector, segmenter),
        "two_stage_fallback": lambda rgb, gt_boxes: run_two_stage(rgb, detector, segmenter) or run_full_frame(rgb, segmenter),
        "full_frame": lambda rgb, gt_boxes: run_full_frame(rgb, segmenter),
        "oracle_roi": lambda rgb, gt_boxes: run_oracle(rgb, gt_boxes, segmenter),
    }
    if baseline is not None:
        # `main` refined with a 3.0x crop margin
        pipelines["baseline_main"] = lambda rgb, gt_boxes: run_full_frame(rgb, baseline, margin=3.0)

    rows: Dict[str, Dict[str, List[Dict[str, float]]]] = defaultdict(lambda: defaultdict(list))
    evaluated = 0
    for rec in records:
        if not rec["boxes"] or rec.get("mask_path") is None:
            continue  # pixel metrics need a wound; empty masks are scored by the detector script
        rgb = cv2.cvtColor(cv2.imread(rec["image_path"]), cv2.COLOR_BGR2RGB)
        gt = cv2.imread(rec["mask_path"], cv2.IMREAD_GRAYSCALE) > 127
        h, w = gt.shape
        if rgb.shape[:2] != gt.shape:
            rgb = cv2.resize(rgb, (w, h))
        gt_boxes = [(b["x1"] * w, b["y1"] * h, b["x2"] * w, b["y2"] * h) for b in rec["boxes"]]

        subsets = ["overall", rec["source"]]
        if leaked:
            subsets += ["clean", f"clean_{rec['source']}"] if rec["id"] not in leaked else []
        for name, fn in pipelines.items():
            result = score_image(fn(rgb, gt_boxes), gt)
            for subset in subsets:
                rows[name][subset].append(result)
        evaluated += 1
        if evaluated % 25 == 0:
            print(f"  evaluated {evaluated} images")

    report = {name: {subset: aggregate(r) for subset, r in by_subset.items()} for name, by_subset in rows.items()}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with open(args.output, "w") as f:
        json.dump({"manifest": args.manifest.name, "split": args.split, "results": report}, f, indent=2)

    for subset in ("overall", "fusc", "clean", "clean_fusc"):
        if subset not in report.get("two_stage", {}):
            continue
        print(f"\n[{subset}] n={report['two_stage'][subset]['n']}")
        print(f"  {'pipeline':20s} {'Dice':>6s} {'IoU':>6s} {'no-wound':>9s} {'hit':>6s} {'area±20%':>9s} {'med|ΔA|':>8s}")
        for name in pipelines:
            m = report[name][subset]
            print(
                f"  {name:20s} {m['mean_dice']:6.3f} {m['mean_iou']:6.3f} {m['no_wound_returned_rate']:9.3f} "
                f"{m['wound_hit_rate']:6.3f} {m['area_within_20pct']:9.3f} {m['median_area_rel_err']:8.3f}"
            )
    print(f"\nSaved {args.output.resolve()}")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Stratified DFU & Wound Dataset Manifest Generator.

Fixes the alphabetical train/val split bug in the legacy TensorFlow pipeline
(which put 100% of `fusc` diabetic foot ulcers into training and validated only
on `wsnet`) and extracts tight bounding boxes from segmentation masks so both
Stage-1 (DFU ROI detector) and Stage-2 (pixel-accurate boundary tracer) train
and evaluate on the exact same leak-free splits.

Zero image duplication: references existing files under `wound_data/` in place.
"""

from __future__ import annotations

import argparse
import json
import random
from collections import defaultdict
from pathlib import Path
from typing import Dict, List

import cv2
import numpy as np


def infer_source(filename: str) -> str:
    stem = Path(filename).stem.lower()
    if "_" in stem:
        return stem.split("_", 1)[0]
    return "other"


def find_mask_for_image(image_path: Path, masks_dir: Path) -> Path | None:
    direct = masks_dir / image_path.name
    if direct.exists():
        return direct
    for ext in (".png", ".jpg", ".jpeg", ".PNG", ".JPG"):
        candidate = masks_dir / f"{image_path.stem}{ext}"
        if candidate.exists():
            return candidate
    return None


def extract_boxes_from_mask(
    mask_path: Path, min_area_px: int = 16
) -> tuple[int, int, List[Dict[str, float]]]:
    mask = cv2.imread(str(mask_path), cv2.IMREAD_GRAYSCALE)
    if mask is None:
        raise ValueError(f"Could not read mask: {mask_path}")

    height, width = mask.shape[:2]
    binary = (mask > 127).astype(np.uint8)
    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)

    boxes: List[Dict[str, float]] = []
    for label_idx in range(1, num_labels):
        x = int(stats[label_idx, cv2.CC_STAT_LEFT])
        y = int(stats[label_idx, cv2.CC_STAT_TOP])
        w = int(stats[label_idx, cv2.CC_STAT_WIDTH])
        h = int(stats[label_idx, cv2.CC_STAT_HEIGHT])
        area = int(stats[label_idx, cv2.CC_STAT_AREA])
        if area < min_area_px or w < 2 or h < 2:
            continue

        boxes.append(
            {
                "x1": round(x / width, 6),
                "y1": round(y / height, 6),
                "x2": round((x + w) / width, 6),
                "y2": round((y + h) / height, 6),
                "cx": round((x + w / 2.0) / width, 6),
                "cy": round((y + h / 2.0) / height, 6),
                "w": round(w / width, 6),
                "h": round(h / height, 6),
                "area_px": area,
                "area_ratio": round(area / float(width * height), 6),
            }
        )

    # Sort largest wound first so primary wound is index 0
    boxes.sort(key=lambda b: b["area_px"], reverse=True)
    return width, height, boxes


def build_manifest(
    data_dir: Path,
    output_path: Path,
    val_ratio: float = 0.12,
    test_ratio: float = 0.12,
    seed: int = 42,
    min_area_px: int = 16,
) -> Dict:
    images_dir = data_dir / "images"
    masks_dir = data_dir / "masks"
    negatives_dir = data_dir / "negatives"

    if not images_dir.exists() or not masks_dir.exists():
        raise FileNotFoundError(
            f"Expected {images_dir} and {masks_dir} to exist."
        )

    image_paths = sorted(
        p
        for p in images_dir.iterdir()
        if p.suffix.lower() in {".png", ".jpg", ".jpeg"}
    )

    records_by_source: Dict[str, List[Dict]] = defaultdict(list)

    for img_path in image_paths:
        mask_path = find_mask_for_image(img_path, masks_dir)
        if mask_path is None:
            continue

        width, height, boxes = extract_boxes_from_mask(mask_path, min_area_px=min_area_px)
        source = infer_source(img_path.name)
        records_by_source[source].append(
            {
                "id": img_path.stem,
                "source": source,
                "image_path": str(img_path.resolve()),
                "mask_path": str(mask_path.resolve()),
                "width": width,
                "height": height,
                "is_negative": len(boxes) == 0,
                "boxes": boxes,
            }
        )

    # Include optional real negative photos (healthy feet, socks, rulers, sheets)
    if negatives_dir.exists():
        neg_paths = sorted(
            p
            for p in negatives_dir.iterdir()
            if p.suffix.lower() in {".png", ".jpg", ".jpeg"}
        )
        for neg_path in neg_paths:
            img = cv2.imread(str(neg_path))
            if img is None:
                continue
            h, w = img.shape[:2]
            records_by_source["negative"].append(
                {
                    "id": f"neg_{neg_path.stem}",
                    "source": "negative",
                    "image_path": str(neg_path.resolve()),
                    "mask_path": None,
                    "width": w,
                    "height": h,
                    "is_negative": True,
                    "boxes": [],
                }
            )

    rng = random.Random(seed)
    splits: Dict[str, List[Dict]] = {"train": [], "val": [], "test": []}
    summary: Dict[str, Dict[str, int]] = {}

    for source, items in sorted(records_by_source.items()):
        shuffled = items.copy()
        rng.shuffle(shuffled)

        n = len(shuffled)
        n_test = max(1, int(round(n * test_ratio))) if n >= 10 else 0
        n_val = max(1, int(round(n * val_ratio))) if n >= 5 else 0
        n_train = n - n_val - n_test

        train_items = shuffled[:n_train]
        val_items = shuffled[n_train : n_train + n_val]
        test_items = shuffled[n_train + n_val :]

        for item in train_items:
            item["split"] = "train"
            splits["train"].append(item)
        for item in val_items:
            item["split"] = "val"
            splits["val"].append(item)
        for item in test_items:
            item["split"] = "test"
            splits["test"].append(item)

        non_empty = sum(1 for it in items if not it["is_negative"])
        total_boxes = sum(len(it["boxes"]) for it in items)
        summary[source] = {
            "total": n,
            "train": len(train_items),
            "val": len(val_items),
            "test": len(test_items),
            "with_wound": non_empty,
            "empty_mask": n - non_empty,
            "total_boxes": total_boxes,
        }

    manifest = {
        "version": "1.0",
        "seed": seed,
        "val_ratio": val_ratio,
        "test_ratio": test_ratio,
        "summary_by_source": summary,
        "splits": splits,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w") as f:
        json.dump(manifest, f, indent=2)

    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Build stratified DFU dataset manifest.")
    parser.add_argument("--data-dir", type=Path, default=Path("wound_data"))
    parser.add_argument(
        "--output", type=Path, default=Path("dfu_dataset_manifest.json")
    )
    parser.add_argument("--val-ratio", type=float, default=0.12)
    parser.add_argument("--test-ratio", type=float, default=0.12)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--min-area-px", type=int, default=16)
    args = parser.parse_args()

    manifest = build_manifest(
        data_dir=args.data_dir,
        output_path=args.output,
        val_ratio=args.val_ratio,
        test_ratio=args.test_ratio,
        seed=args.seed,
        min_area_px=args.min_area_px,
    )

    print("Stratified DFU Dataset Summary:")
    for source, stats in manifest["summary_by_source"].items():
        print(
            f"  {source:10s} | total={stats['total']:4d} "
            f"(train={stats['train']:4d}, val={stats['val']:3d}, test={stats['test']:3d}) "
            f"| boxes={stats['total_boxes']:4d} | empty={stats['empty_mask']:2d}"
        )
    print(f"\nSaved manifest to {args.output.resolve()}")


if __name__ == "__main__":
    main()

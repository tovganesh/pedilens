#!/usr/bin/env python3
"""
Stratified DFU & Wound Dataset Manifest Generator.

Fixes the alphabetical train/val split bug in the legacy TensorFlow pipeline
(which put 100% of `fusc` diabetic foot ulcers into training and validated only
on `wsnet`) and extracts tight bounding boxes from segmentation masks so both
Stage-1 (DFU ROI detector) and Stage-2 (pixel-accurate boundary tracer) train
and evaluate on the same splits.

The datasets have no patient IDs and contain many copies / re-shots of the same
wound, so by default images are first grouped with `near_duplicates.py` and whole
groups are assigned to a split (`--split-unit group`). `--split-unit image`
reproduces the original per-image split used for the v2.0 models.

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
    split_unit: str = "group",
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

    if split_unit == "group":
        from near_duplicates import connected_groups, similarity_adjacency

        all_records = [r for items in records_by_source.values() for r in items]
        group_ids = connected_groups(similarity_adjacency([r["image_path"] for r in all_records]))
        for rec, gid in zip(all_records, group_ids):
            rec["group"] = int(gid)
    else:
        for items in records_by_source.values():
            for idx, rec in enumerate(items):
                rec["group"] = f"{rec['source']}_{idx}"

    # A group may span sources (the same photo appears in two collections); stratify it
    # under the source contributing most of its images so it is assigned exactly once.
    groups: Dict[object, List[Dict]] = defaultdict(list)
    for items in records_by_source.values():
        for rec in items:
            groups[rec["group"]].append(rec)
    groups_by_source: Dict[str, List[List[Dict]]] = defaultdict(list)
    for members in groups.values():
        sources = [m["source"] for m in members]
        groups_by_source[max(sorted(set(sources)), key=sources.count)].append(members)

    for source, source_groups in sorted(groups_by_source.items()):
        source_groups.sort(key=lambda g: sorted(m["id"] for m in g))
        rng.shuffle(source_groups)

        n = sum(len(g) for g in source_groups)
        n_test = max(1, int(round(n * test_ratio))) if n >= 10 else 0
        n_val = max(1, int(round(n * val_ratio))) if n >= 5 else 0

        n_train = n - n_val - n_test

        assigned: Dict[str, List[Dict]] = {"train": [], "val": [], "test": []}
        for members in source_groups:
            # Fill train, then val, then test (same order as the legacy per-image split);
            # a group never straddles two splits
            if len(assigned["train"]) < n_train:
                target = "train"
            elif len(assigned["val"]) < n_val:
                target = "val"
            else:
                target = "test"
            assigned[target].extend(members)

        for split_name, members in assigned.items():
            for item in members:
                item["split"] = split_name
                splits[split_name].append(item)

        items = [m for g in source_groups for m in g]
        non_empty = sum(1 for it in items if not it["is_negative"])
        summary[source] = {
            "total": n,
            "groups": len(source_groups),
            "train": len(assigned["train"]),
            "val": len(assigned["val"]),
            "test": len(assigned["test"]),
            "with_wound": non_empty,
            "empty_mask": n - non_empty,
            "total_boxes": sum(len(it["boxes"]) for it in items),
        }

    manifest = {
        "version": "1.1",
        "seed": seed,
        "split_unit": split_unit,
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
    parser.add_argument(
        "--split-unit",
        choices=("group", "image"),
        default="group",
        help="'group' keeps copies/re-shots of the same wound in one split; 'image' is the legacy per-image split",
    )
    args = parser.parse_args()

    manifest = build_manifest(
        data_dir=args.data_dir,
        output_path=args.output,
        val_ratio=args.val_ratio,
        test_ratio=args.test_ratio,
        seed=args.seed,
        min_area_px=args.min_area_px,
        split_unit=args.split_unit,
    )

    print("Stratified DFU Dataset Summary:")
    for source, stats in manifest["summary_by_source"].items():
        print(
            f"  {source:10s} | total={stats['total']:4d} "
            f"(train={stats['train']:4d}, val={stats['val']:3d}, test={stats['test']:3d}) "
            f"| groups={stats['groups']:4d} | boxes={stats['total_boxes']:4d} | empty={stats['empty_mask']:2d}"
        )
    print(f"\nSaved manifest to {args.output.resolve()}")


if __name__ == "__main__":
    main()

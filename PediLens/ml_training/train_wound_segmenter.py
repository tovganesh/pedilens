#!/usr/bin/env python3
"""
Stage-2 Permissive Pixel-Accurate Wound Boundary Segmenter + CoreML Exporter.

Architecture (100% permissive open-source licenses):
- `segmentation-models-pytorch` `UnetPlusPlus` (MIT)
- ImageNet-pretrained `efficientnet-b2` encoder (Apache-2.0)

Trained on the exact same stratified split manifest as Stage 1 (`dfu_dataset_manifest.json`),
with 75% Stage-1-aligned ROI crops (1.8x–3.8x padded square crops with ±15% center jitter)
and 25% full-frame images, optimizing BCE + SoftDice + Sobel Boundary Loss for crisp
ulcer perimeter tracing on small plantar `fusc` DFUs.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from pathlib import Path
from typing import Dict, List, Tuple

import coremltools as ct
import cv2
import numpy as np
import segmentation_models_pytorch as smp
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import DataLoader, Dataset


def get_device() -> torch.device:
    if torch.backends.mps.is_available():
        return torch.device("mps")
    if torch.cuda.is_available():
        return torch.device("cuda")
    return torch.device("cpu")


class SegmentationExportWrapper(nn.Module):
    """Wraps ImageNet normalization and sigmoid so Vision/CoreML feeds raw [0,1] RGB."""

    def __init__(self, core_model: nn.Module) -> None:
        super().__init__()
        self.core = core_model
        mean = torch.tensor([0.485, 0.456, 0.406], dtype=torch.float32).view(1, 3, 1, 1)
        std = torch.tensor([0.229, 0.224, 0.225], dtype=torch.float32).view(1, 3, 1, 1)
        self.register_buffer("img_mean", mean)
        self.register_buffer("img_std", std)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x_norm = (x - self.img_mean) / self.img_std
        logits = self.core(x_norm)
        return torch.sigmoid(logits)


class DiceBCESobelLoss(nn.Module):
    def __init__(self) -> None:
        super().__init__()
        kx = torch.tensor([[-1, 0, 1], [-2, 0, 2], [-1, 0, 1]], dtype=torch.float32).view(1, 1, 3, 3)
        ky = torch.tensor([[-1, -2, -1], [0, 0, 0], [1, 2, 1]], dtype=torch.float32).view(1, 1, 3, 3)
        self.register_buffer("sobel_x", kx)
        self.register_buffer("sobel_y", ky)

    def _edge_map(self, tensor: torch.Tensor) -> torch.Tensor:
        gx = F.conv2d(tensor, self.sobel_x, padding=1)
        gy = F.conv2d(tensor, self.sobel_y, padding=1)
        return torch.sqrt(gx * gx + gy * gy + 1e-6)

    def forward(self, logits: torch.Tensor, targets: torch.Tensor) -> torch.Tensor:
        bce = F.binary_cross_entropy_with_logits(logits, targets)
        probs = torch.sigmoid(logits)

        inter = (probs * targets).sum(dim=(1, 2, 3))
        denom = probs.sum(dim=(1, 2, 3)) + targets.sum(dim=(1, 2, 3))
        dice_loss = (1.0 - (2.0 * inter + 1.0) / (denom + 1.0)).mean()

        pred_edges = torch.clamp(self._edge_map(probs) / 4.0, 0.0, 1.0)
        true_edges = torch.clamp(self._edge_map(targets) / 4.0, 0.0, 1.0)
        edge_loss = F.l1_loss(pred_edges, true_edges)

        return 0.35 * bce + 0.45 * dice_loss + 0.20 * edge_loss


def extract_roi_crop(
    img: np.ndarray,
    mask: np.ndarray,
    box: Dict[str, float],
    crop_margin: float,
    jitter_frac: float = 0.0,
) -> Tuple[np.ndarray, np.ndarray]:
    h, w = img.shape[:2]
    bx1, by1 = box["x1"] * w, box["y1"] * h
    bx2, by2 = box["x2"] * w, box["y2"] * h
    bw, bh = max(8.0, bx2 - bx1), max(8.0, by2 - by1)
    cx = 0.5 * (bx1 + bx2) + random.uniform(-jitter_frac, jitter_frac) * bw
    cy = 0.5 * (by1 + by2) + random.uniform(-jitter_frac, jitter_frac) * bh

    side = max(32.0, max(bw, bh) * crop_margin)
    side = min(side, float(min(w, h)))

    x0 = int(round(min(max(0.0, cx - 0.5 * side), max(0.0, w - side))))
    y0 = int(round(min(max(0.0, cy - 0.5 * side), max(0.0, h - side))))
    side_i = max(16, int(round(side)))
    x1 = min(w, x0 + side_i)
    y1 = min(h, y0 + side_i)

    return img[y0:y1, x0:x1], mask[y0:y1, x0:x1]


class WoundSegmenterDataset(Dataset):
    def __init__(
        self,
        records: List[Dict],
        img_size: int = 384,
        mode: str = "train",
        roi_prob: float = 0.75,
        fixed_crop_margin: float = 2.8,
        cache_in_ram: bool = True,
    ) -> None:
        self.img_size = img_size
        self.mode = mode
        self.roi_prob = roi_prob
        self.fixed_crop_margin = fixed_crop_margin

        if mode == "val_roi":
            self.records = [r for r in records if len(r["boxes"]) > 0]
        else:
            self.records = records

        self.cached_data: List[Tuple[np.ndarray, np.ndarray]] | None = None
        if cache_in_ram:
            loaded = []
            for rec in self.records:
                img = cv2.imread(rec["image_path"], cv2.IMREAD_COLOR)
                if img is None:
                    raise ValueError(f"Failed to read {rec['image_path']}")
                img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
                if rec["mask_path"]:
                    mask = cv2.imread(rec["mask_path"], cv2.IMREAD_GRAYSCALE)
                    mask = (mask > 127).astype(np.uint8) if mask is not None else np.zeros(img.shape[:2], dtype=np.uint8)
                else:
                    mask = np.zeros(img.shape[:2], dtype=np.uint8)
                loaded.append((img, mask))
            self.cached_data = loaded

    def __len__(self) -> int:
        return len(self.records)

    def _augment(self, img: np.ndarray, mask: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
        if random.random() < 0.5:
            img = np.ascontiguousarray(img[:, ::-1])
            mask = np.ascontiguousarray(mask[:, ::-1])
        if random.random() < 0.5:
            img = np.ascontiguousarray(img[::-1, :])
            mask = np.ascontiguousarray(mask[::-1, :])

        if random.random() < 0.75:
            h, w = img.shape[:2]
            angle = random.uniform(-180.0, 180.0)
            scale = random.uniform(0.88, 1.15)
            mat = cv2.getRotationMatrix2D((w / 2.0, h / 2.0), angle, scale)
            img = cv2.warpAffine(img, mat, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT_101)
            mask = cv2.warpAffine(mask, mat, (w, h), flags=cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT, borderValue=0)

        if random.random() < 0.8:
            img_f = img.astype(np.float32)
            alpha = random.uniform(0.78, 1.22)
            beta = random.uniform(-22.0, 22.0)
            gains = np.array(
                [random.uniform(0.92, 1.08), random.uniform(0.94, 1.06), random.uniform(0.90, 1.10)],
                dtype=np.float32,
            )
            img = np.clip((img_f * alpha + beta) * gains, 0, 255).astype(np.uint8)

        if random.random() < 0.2:
            img = cv2.GaussianBlur(img, (3, 3), sigmaX=0.7)

        return img, mask

    def __getitem__(self, index: int) -> Tuple[torch.Tensor, torch.Tensor, str]:
        rec = self.records[index]
        if self.cached_data is not None:
            img, mask = self.cached_data[index]
            img = img.copy()
            mask = mask.copy()
        else:
            img = cv2.imread(rec["image_path"], cv2.IMREAD_COLOR)
            if img is None:
                raise ValueError(f"Failed to read {rec['image_path']}")
            img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
            if rec["mask_path"]:
                mask = cv2.imread(rec["mask_path"], cv2.IMREAD_GRAYSCALE)
                mask = (mask > 127).astype(np.uint8) if mask is not None else np.zeros(img.shape[:2], dtype=np.uint8)
            else:
                mask = np.zeros(img.shape[:2], dtype=np.uint8)

        boxes = rec["boxes"]
        if self.mode == "train":
            if len(boxes) > 0 and random.random() < self.roi_prob:
                chosen_box = random.choice(boxes)
                margin = random.uniform(1.8, 3.8)
                img, mask = extract_roi_crop(img, mask, chosen_box, crop_margin=margin, jitter_frac=0.15)
            img, mask = self._augment(img, mask)
        elif self.mode == "val_roi" and len(boxes) > 0:
            img, mask = extract_roi_crop(
                img, mask, boxes[0], crop_margin=self.fixed_crop_margin, jitter_frac=0.0
            )

        img_res = cv2.resize(img, (self.img_size, self.img_size), interpolation=cv2.INTER_LINEAR)
        mask_res = cv2.resize(mask, (self.img_size, self.img_size), interpolation=cv2.INTER_NEAREST)

        img_t = torch.from_numpy(img_res.transpose(2, 0, 1)).float() / 255.0
        mask_t = torch.from_numpy(mask_res).unsqueeze(0).float()
        return img_t, mask_t, rec["source"]


@torch.no_grad()
def evaluate_segmenter(
    model: nn.Module, loader: DataLoader, device: torch.device, threshold: float = 0.5
) -> Dict[str, Dict[str, float]]:
    model.eval()
    dice_by_src: Dict[str, List[float]] = {"overall": []}
    iou_by_src: Dict[str, List[float]] = {"overall": []}

    for images, masks, sources in loader:
        images = images.to(device)
        masks = masks.to(device)
        probs = model(images)
        preds = (probs >= threshold).float()

        inter = (preds * masks).sum(dim=(1, 2, 3)).cpu().numpy()
        pred_sum = preds.sum(dim=(1, 2, 3)).cpu().numpy()
        gt_sum = masks.sum(dim=(1, 2, 3)).cpu().numpy()

        for i, src in enumerate(sources):
            if gt_sum[i] == 0 and pred_sum[i] == 0:
                d = 1.0
                j = 1.0
            else:
                d = float((2.0 * inter[i] + 1e-6) / (pred_sum[i] + gt_sum[i] + 1e-6))
                j = float((inter[i] + 1e-6) / (pred_sum[i] + gt_sum[i] - inter[i] + 1e-6))
            dice_by_src.setdefault(src, []).append(d)
            iou_by_src.setdefault(src, []).append(j)
            dice_by_src["overall"].append(d)
            iou_by_src["overall"].append(j)

    metrics: Dict[str, Dict[str, float]] = {}
    for src, dices in dice_by_src.items():
        ious = iou_by_src[src]
        metrics[src] = {
            "dice": float(np.mean(dices)) if dices else 0.0,
            "iou": float(np.mean(ious)) if ious else 0.0,
            "count": len(dices),
        }
    return metrics


def export_segmenter_coreml(
    wrapper_model: SegmentationExportWrapper, output_path: Path, img_size: int = 384
) -> float:
    model_cpu = wrapper_model.to("cpu").eval()
    example = torch.rand(1, 3, img_size, img_size, dtype=torch.float32)
    with torch.no_grad():
        traced = torch.jit.trace(model_cpu, example)

    mlmodel = ct.convert(
        traced,
        source="pytorch",
        inputs=[
            ct.ImageType(
                name="image",
                shape=(1, 3, img_size, img_size),
                scale=1.0 / 255.0,
                bias=[0.0, 0.0, 0.0],
                color_layout=ct.colorlayout.RGB,
            )
        ],
        outputs=[ct.TensorType(name="mask_probabilities")],
        convert_to="mlprogram",
        minimum_deployment_target=ct.target.iOS16,
        compute_precision=ct.precision.FLOAT16,
    )
    mlmodel.author = "PediLens Team"
    mlmodel.license = "MIT / Apache-2.0 (segmentation-models-pytorch U-Net++ + EfficientNet-B2)"
    mlmodel.short_description = (
        f"Stage-2 pixel-accurate wound boundary segmentation ({img_size}x{img_size})"
    )
    mlmodel.version = "2.0"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    mlmodel.save(str(output_path))

    total_bytes = sum(p.stat().st_size for p in output_path.rglob("*") if p.is_file())
    return total_bytes / (1024 * 1024)


def seed_everything(seed: int) -> None:
    """Seed Python, NumPy and PyTorch RNGs so runs are repeatable (MPS kernels may still be nondeterministic)."""
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)


def main() -> None:
    parser = argparse.ArgumentParser(description="Train Stage-2 Pixel-Accurate Wound Segmenter.")
    parser.add_argument("--manifest", type=Path, default=Path("dfu_dataset_manifest.json"))
    parser.add_argument("--output-dir", type=Path, default=Path("models"))
    parser.add_argument("--encoder", type=str, default="efficientnet-b2")
    parser.add_argument("--img-size", type=int, default=384)
    parser.add_argument("--batch-size", type=int, default=12)
    parser.add_argument("--epochs", type=int, default=3)
    parser.add_argument("--lr", type=float, default=2.5e-4)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--export-only", action="store_true")
    parser.add_argument("--no-ram-cache", action="store_true")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    seed_everything(args.seed)

    device = get_device()
    print(f"Stage-2 Segmenter training on device: {device}")

    with open(args.manifest) as f:
        manifest = json.load(f)

    train_records = manifest["splits"]["train"]
    val_records = manifest["splits"]["val"]
    test_records = manifest["splits"]["test"]

    cache_ram = not args.no_ram_cache
    t_load = time.time()
    train_ds = WoundSegmenterDataset(train_records, img_size=args.img_size, mode="train", roi_prob=0.75, cache_in_ram=cache_ram)
    val_roi_ds = WoundSegmenterDataset(val_records, img_size=args.img_size, mode="val_roi", cache_in_ram=cache_ram)
    test_roi_ds = WoundSegmenterDataset(test_records, img_size=args.img_size, mode="val_roi", cache_in_ram=cache_ram)
    test_full_ds = WoundSegmenterDataset(test_records, img_size=args.img_size, mode="val_full", cache_in_ram=cache_ram)
    print(f"Datasets ready in {time.time() - t_load:.1f}s (ram_cache={cache_ram})")

    train_loader = DataLoader(train_ds, batch_size=args.batch_size, shuffle=True, num_workers=0)
    val_roi_loader = DataLoader(val_roi_ds, batch_size=args.batch_size, shuffle=False, num_workers=0)
    test_roi_loader = DataLoader(test_roi_ds, batch_size=args.batch_size, shuffle=False, num_workers=0)
    test_full_loader = DataLoader(test_full_ds, batch_size=args.batch_size, shuffle=False, num_workers=0)

    core = smp.UnetPlusPlus(
        encoder_name=args.encoder,
        encoder_weights=None if (args.export_only or args.resume) else "imagenet",
        in_channels=3,
        classes=1,
    )
    wrapper = SegmentationExportWrapper(core).to(device)
    criterion = DiceBCESobelLoss().to(device)

    ckpt_path = args.output_dir / "best_wound_segmenter.pt"
    args.output_dir.mkdir(parents=True, exist_ok=True)

    mean_t = torch.tensor([0.485, 0.456, 0.406], dtype=torch.float32, device=device).view(1, 3, 1, 1)
    std_t = torch.tensor([0.229, 0.224, 0.225], dtype=torch.float32, device=device).view(1, 3, 1, 1)

    best_score = -1.0
    if args.resume and ckpt_path.exists():
        wrapper.load_state_dict(torch.load(ckpt_path, map_location=device))
        roi_0 = evaluate_segmenter(wrapper, val_roi_loader, device)
        best_score = 0.6 * roi_0.get("fusc", {"dice": 0.0})["dice"] + 0.4 * roi_0.get("overall", {"dice": 0.0})["dice"]
        print(f"Resumed from {ckpt_path} (baseline composite={best_score:.4f})")

    if not args.export_only:
        optimizer = torch.optim.AdamW(wrapper.parameters(), lr=args.lr, weight_decay=1e-4)
        scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(
            optimizer, T_max=args.epochs, eta_min=1e-5
        )
        # Keep earlier runs' history when resuming so the file reflects every epoch that
        # produced the saved checkpoint, tagged by run number.
        history_path = args.output_dir / "segmenter_history.json"
        history = []
        if args.resume and history_path.exists():
            with open(history_path) as f:
                history = json.load(f)
        run_id = 1 + max((h.get("run", 1) for h in history), default=0)

        for epoch in range(1, args.epochs + 1):
            t0 = time.time()
            wrapper.train()
            running_loss = 0.0
            steps = 0

            for images, masks, _ in train_loader:
                images = images.to(device)
                masks = masks.to(device)
                optimizer.zero_grad()
                logits = wrapper.core((images - mean_t) / std_t)
                loss = criterion(logits, masks)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(wrapper.parameters(), max_norm=5.0)
                optimizer.step()

                running_loss += float(loss.detach().cpu())
                steps += 1

            scheduler.step()
            roi_m = evaluate_segmenter(wrapper, val_roi_loader, device)

            roi_all = roi_m.get("overall", {"dice": 0.0, "iou": 0.0})
            roi_fusc = roi_m.get("fusc", {"dice": 0.0, "iou": 0.0})

            composite = 0.6 * roi_fusc["dice"] + 0.4 * roi_all["dice"]
            elapsed = time.time() - t0
            print(
                f"Epoch {epoch:02d}/{args.epochs} ({elapsed:.1f}s) | "
                f"loss={running_loss/max(1,steps):.3f} | "
                f"val ROI overall Dice={roi_all['dice']:.4f} | "
                f"val ROI fusc Dice={roi_fusc['dice']:.4f}"
            )
            history.append(
                {
                    "run": run_id,
                    "seed": args.seed,
                    "epoch": epoch,
                    "train_loss": running_loss / max(1, steps),
                    "val_roi": roi_m,
                }
            )

            if composite > best_score:
                best_score = composite
                torch.save(wrapper.state_dict(), ckpt_path)
                print(f"  -> Saved new best checkpoint (composite={best_score:.4f})")

        with open(history_path, "w") as f:
            json.dump(history, f, indent=2)

    if ckpt_path.exists():
        wrapper.load_state_dict(torch.load(ckpt_path, map_location=device))

    test_roi_m = evaluate_segmenter(wrapper, test_roi_loader, device)
    test_full_m = evaluate_segmenter(wrapper, test_full_loader, device)

    print("\nStage-2 Segmenter Test Metrics (ROI Crops):")
    for src, m in test_roi_m.items():
        print(f"  {src:10s} | Dice={m['dice']:.4f} IoU={m['iou']:.4f} (n={m['count']})")

    print("\nStage-2 Segmenter Test Metrics (Full Frame):")
    for src, m in test_full_m.items():
        print(f"  {src:10s} | Dice={m['dice']:.4f} IoU={m['iou']:.4f} (n={m['count']})")

    with open(args.output_dir / "segmenter_test_metrics.json", "w") as f:
        json.dump({"roi": test_roi_m, "full": test_full_m}, f, indent=2)

    mlpackage_path = args.output_dir / "WoundSegmentation.mlpackage"
    size_mb = export_segmenter_coreml(wrapper, mlpackage_path, img_size=args.img_size)
    print(f"\nExported Stage-2 CoreML model: {mlpackage_path} ({size_mb:.2f} MB)")


if __name__ == "__main__":
    main()

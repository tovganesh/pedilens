#!/usr/bin/env python3
"""
Stage-1 Permissive DFU & Wound ROI Detector Trainer + CoreML Exporter.

Architecture (100% permissive open-source licenses):
- ImageNet-pretrained `resnet18d` / `resnet34d` backbone via `timm` (Apache-2.0)
- Top-down + bottom-up PAFPN (`P3/8`, `P4/16`, `P5/32`)
- Anchor-free decoupled YOLOX-style detection head (architectural credit:
  Megvii YOLOX, Apache-2.0) predicting normalized [cx, cy, w, h, score].

Trains on the stratified manifest produced by `prepare_dfu_dataset.py`,
including synthetic background/healthy-skin hard negatives so Stage 1 rejects
non-wound backgrounds while maintaining high recall on small plantar `fusc` DFUs.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import time
from pathlib import Path
from typing import Dict, List, Tuple

import coremltools as ct
import cv2
import numpy as np
import timm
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


class ConvBNSiLU(nn.Module):
    def __init__(
        self,
        in_ch: int,
        out_ch: int,
        k: int = 3,
        s: int = 1,
        p: int | None = None,
    ) -> None:
        super().__init__()
        if p is None:
            p = k // 2
        self.conv = nn.Conv2d(in_ch, out_ch, k, stride=s, padding=p, bias=False)
        self.bn = nn.BatchNorm2d(out_ch)
        self.act = nn.SiLU(inplace=True)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.act(self.bn(self.conv(x)))


class DecoupledHead(nn.Module):
    def __init__(self, in_ch: int, hidden_ch: int = 96) -> None:
        super().__init__()
        self.stem = ConvBNSiLU(in_ch, hidden_ch, k=1)
        self.cls_convs = nn.Sequential(
            ConvBNSiLU(hidden_ch, hidden_ch, k=3),
            ConvBNSiLU(hidden_ch, hidden_ch, k=3),
        )
        self.reg_convs = nn.Sequential(
            ConvBNSiLU(hidden_ch, hidden_ch, k=3),
            ConvBNSiLU(hidden_ch, hidden_ch, k=3),
        )
        self.cls_pred = nn.Conv2d(hidden_ch, 1, kernel_size=1)
        self.reg_pred = nn.Conv2d(hidden_ch, 4, kernel_size=1)

        # Focal loss prior init (p=0.01) prevents background instability early on
        nn.init.constant_(self.cls_pred.bias, -math.log((1.0 - 0.01) / 0.01))
        nn.init.normal_(self.reg_pred.weight, mean=0.0, std=0.01)
        nn.init.constant_(self.reg_pred.bias, 0.0)

    def forward(self, feat: torch.Tensor) -> Tuple[torch.Tensor, torch.Tensor]:
        x = self.stem(feat)
        cls_logits = self.cls_pred(self.cls_convs(x))
        reg_raw = self.reg_pred(self.reg_convs(x))
        return cls_logits, reg_raw


class DFUAnchorFreeDetector(nn.Module):
    """
    CoreML-friendly single-class anchor-free DFU detector.

    Input: RGB tensor in [0, 1] with shape [B, 3, img_size, img_size].
    Output (inference/export): [B, N, 5] -> [cx, cy, w, h, score] in [0, 1].
    """

    STRIDES = (8, 16, 32)
    BASE_SCALES = (24.0, 64.0, 160.0)

    def __init__(
        self,
        backbone_name: str = "resnet18d",
        pretrained: bool = True,
        fpn_ch: int = 128,
        img_size: int = 512,
    ) -> None:
        super().__init__()
        self.img_size = img_size
        self.backbone = timm.create_model(
            backbone_name,
            pretrained=pretrained,
            features_only=True,
            out_indices=(2, 3, 4),
        )
        c3, c4, c5 = self.backbone.feature_info.channels()

        self.lat3 = ConvBNSiLU(c3, fpn_ch, k=1)
        self.lat4 = ConvBNSiLU(c4, fpn_ch, k=1)
        self.lat5 = ConvBNSiLU(c5, fpn_ch, k=1)

        self.up = nn.Upsample(scale_factor=2, mode="nearest")
        self.td4 = ConvBNSiLU(fpn_ch * 2, fpn_ch, k=3)
        self.td3 = ConvBNSiLU(fpn_ch * 2, fpn_ch, k=3)

        self.down3 = ConvBNSiLU(fpn_ch, fpn_ch, k=3, s=2)
        self.bu4 = ConvBNSiLU(fpn_ch * 2, fpn_ch, k=3)
        self.down4 = ConvBNSiLU(fpn_ch, fpn_ch, k=3, s=2)
        self.bu5 = ConvBNSiLU(fpn_ch * 2, fpn_ch, k=3)

        self.heads = nn.ModuleList([DecoupledHead(fpn_ch) for _ in range(3)])

        mean = torch.tensor([0.485, 0.456, 0.406], dtype=torch.float32).view(1, 3, 1, 1)
        std = torch.tensor([0.229, 0.224, 0.225], dtype=torch.float32).view(1, 3, 1, 1)
        self.register_buffer("img_mean", mean)
        self.register_buffer("img_std", std)

        # Precompute spatial grid buffers for clean static CoreML tracing
        for lvl, stride in enumerate(self.STRIDES):
            gh = img_size // stride
            gw = img_size // stride
            yv, xv = torch.meshgrid(
                torch.arange(gh, dtype=torch.float32),
                torch.arange(gw, dtype=torch.float32),
                indexing="ij",
            )
            self.register_buffer(f"gx_{lvl}", xv.reshape(1, 1, gh, gw))
            self.register_buffer(f"gy_{lvl}", yv.reshape(1, 1, gh, gw))

    def forward_features(self, x: torch.Tensor) -> List[Tuple[torch.Tensor, torch.Tensor]]:
        x_norm = (x - self.img_mean) / self.img_std
        f3, f4, f5 = self.backbone(x_norm)

        l3 = self.lat3(f3)
        l4 = self.lat4(f4)
        l5 = self.lat5(f5)

        u4 = self.up(l5)
        t4 = self.td4(torch.cat([l4, u4], dim=1))

        u3 = self.up(t4)
        p3 = self.td3(torch.cat([l3, u3], dim=1))

        d3 = self.down3(p3)
        p4 = self.bu4(torch.cat([t4, d3], dim=1))

        d4 = self.down4(p4)
        p5 = self.bu5(torch.cat([l5, d4], dim=1))

        return [self.heads[0](p3), self.heads[1](p4), self.heads[2](p5)]

    def decode_level(
        self, lvl: int, cls_logits: torch.Tensor, reg_raw: torch.Tensor
    ) -> Tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        stride = float(self.STRIDES[lvl])
        base_scale = float(self.BASE_SCALES[lvl])
        gx = getattr(self, f"gx_{lvl}")
        gy = getattr(self, f"gy_{lvl}")

        tx, ty, tw, th = reg_raw.chunk(4, dim=1)
        cx = torch.clamp((gx + 0.5 + 1.5 * torch.tanh(tx)) * (stride / self.img_size), 0.0, 1.0)
        cy = torch.clamp((gy + 0.5 + 1.5 * torch.tanh(ty)) * (stride / self.img_size), 0.0, 1.0)
        w = torch.clamp(torch.exp(torch.clamp(tw, -4.0, 3.5)) * (base_scale / self.img_size), 1e-3, 1.0)
        h = torch.clamp(torch.exp(torch.clamp(th, -4.0, 3.5)) * (base_scale / self.img_size), 1e-3, 1.0)

        boxes = torch.cat([cx, cy, w, h], dim=1).permute(0, 2, 3, 1).flatten(1, 2)
        logits = cls_logits.permute(0, 2, 3, 1).flatten(1, 2)
        scores = torch.sigmoid(logits)
        return boxes, logits, scores

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        outputs = self.forward_features(x)
        decoded = []
        for lvl, (cls_logits, reg_raw) in enumerate(outputs):
            boxes, _, scores = self.decode_level(lvl, cls_logits, reg_raw)
            decoded.append(torch.cat([boxes, scores], dim=-1))
        return torch.cat(decoded, dim=1)


def box_cxcywh_to_xyxy(boxes: torch.Tensor) -> torch.Tensor:
    cx, cy, w, h = boxes.unbind(-1)
    half_w = 0.5 * w
    half_h = 0.5 * h
    return torch.stack([cx - half_w, cy - half_h, cx + half_w, cy + half_h], dim=-1)


def compute_ciou_loss(pred_cxcywh: torch.Tensor, target_cxcywh: torch.Tensor) -> torch.Tensor:
    p = box_cxcywh_to_xyxy(pred_cxcywh)
    t = box_cxcywh_to_xyxy(target_cxcywh)

    inter_x1 = torch.maximum(p[..., 0], t[..., 0])
    inter_y1 = torch.maximum(p[..., 1], t[..., 1])
    inter_x2 = torch.minimum(p[..., 2], t[..., 2])
    inter_y2 = torch.minimum(p[..., 3], t[..., 3])
    inter_w = torch.clamp(inter_x2 - inter_x1, min=0.0)
    inter_h = torch.clamp(inter_y2 - inter_y1, min=0.0)
    inter_area = inter_w * inter_h

    p_area = torch.clamp(p[..., 2] - p[..., 0], min=1e-6) * torch.clamp(p[..., 3] - p[..., 1], min=1e-6)
    t_area = torch.clamp(t[..., 2] - t[..., 0], min=1e-6) * torch.clamp(t[..., 3] - t[..., 1], min=1e-6)
    union = torch.clamp(p_area + t_area - inter_area, min=1e-6)
    iou = inter_area / union

    enc_x1 = torch.minimum(p[..., 0], t[..., 0])
    enc_y1 = torch.minimum(p[..., 1], t[..., 1])
    enc_x2 = torch.maximum(p[..., 2], t[..., 2])
    enc_y2 = torch.maximum(p[..., 3], t[..., 3])
    c2 = torch.clamp((enc_x2 - enc_x1) ** 2 + (enc_y2 - enc_y1) ** 2, min=1e-6)

    rho2 = (pred_cxcywh[..., 0] - target_cxcywh[..., 0]) ** 2 + (
        pred_cxcywh[..., 1] - target_cxcywh[..., 1]
    ) ** 2

    pw = torch.clamp(pred_cxcywh[..., 2], min=1e-6)
    ph = torch.clamp(pred_cxcywh[..., 3], min=1e-6)
    tw = torch.clamp(target_cxcywh[..., 2], min=1e-6)
    th = torch.clamp(target_cxcywh[..., 3], min=1e-6)

    v = (4.0 / (math.pi**2)) * (torch.atan(tw / th) - torch.atan(pw / ph)) ** 2
    with torch.no_grad():
        alpha = v / torch.clamp(1.0 - iou + v, min=1e-6)

    ciou = iou - (rho2 / c2 + alpha * v)
    return (1.0 - ciou).mean()


def focal_bce_with_logits(
    logits: torch.Tensor, targets: torch.Tensor, alpha: float = 0.25, gamma: float = 2.0
) -> torch.Tensor:
    bce = F.binary_cross_entropy_with_logits(logits, targets, reduction="none")
    probs = torch.sigmoid(logits)
    pt = probs * targets + (1.0 - probs) * (1.0 - targets)
    alpha_t = alpha * targets + (1.0 - alpha) * (1.0 - targets)
    focal_weight = alpha_t * torch.pow(torch.clamp(1.0 - pt, min=1e-6), gamma)
    return (focal_weight * bce).sum()


def build_grid_metadata(img_size: int = 512) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    xs, ys, strides = [], [], []
    for stride in DFUAnchorFreeDetector.STRIDES:
        g = img_size // stride
        yv, xv = np.meshgrid(np.arange(g), np.arange(g), indexing="ij")
        xs.append(((xv.reshape(-1) + 0.5) * stride) / img_size)
        ys.append(((yv.reshape(-1) + 0.5) * stride) / img_size)
        strides.append(np.full(g * g, stride, dtype=np.float32))
    return np.concatenate(xs), np.concatenate(ys), np.concatenate(strides)


def compute_detector_loss(
    model: DFUAnchorFreeDetector,
    images: torch.Tensor,
    gt_boxes_list: List[np.ndarray],
    grid_x: np.ndarray,
    grid_y: np.ndarray,
    grid_stride: np.ndarray,
) -> Tuple[torch.Tensor, Dict[str, float]]:
    outputs = model.forward_features(images)
    all_boxes = []
    all_logits = []
    for lvl, (cls_logits, reg_raw) in enumerate(outputs):
        boxes, logits, _ = model.decode_level(lvl, cls_logits, reg_raw)
        all_boxes.append(boxes)
        all_logits.append(logits)

    pred_boxes = torch.cat(all_boxes, dim=1)  # [B, N, 4]
    pred_logits = torch.cat(all_logits, dim=1).squeeze(-1)  # [B, N]

    bsz, num_cells, _ = pred_boxes.shape
    device = images.device
    img_size = float(model.img_size)

    cls_targets = np.zeros((bsz, num_cells), dtype=np.float32)
    pos_batch_idx: List[int] = []
    pos_cell_idx: List[int] = []
    pos_box_targets: List[np.ndarray] = []

    size_ranges = {8: (0.0, 96.0), 16: (48.0, 224.0), 32: (140.0, img_size * 1.5)}

    for b_idx, gt_boxes in enumerate(gt_boxes_list):
        if len(gt_boxes) == 0:
            continue

        assigned_area = np.full(num_cells, np.inf, dtype=np.float32)
        assigned_box = np.zeros((num_cells, 4), dtype=np.float32)

        for box in gt_boxes:
            cx, cy, w, h = float(box[0]), float(box[1]), float(box[2]), float(box[3])
            max_dim_px = max(w, h) * img_size
            area = w * h

            dist_x = np.abs(grid_x - cx)
            dist_y = np.abs(grid_y - cy)

            rad_x = np.maximum(0.5 * w, 1.5 * grid_stride / img_size)
            rad_y = np.maximum(0.5 * h, 1.5 * grid_stride / img_size)
            center_x = np.maximum(0.35 * w, 1.5 * grid_stride / img_size)
            center_y = np.maximum(0.35 * h, 1.5 * grid_stride / img_size)

            scale_ok = np.zeros(num_cells, dtype=bool)
            for s, (lo, hi) in size_ranges.items():
                scale_ok |= (grid_stride == s) & (max_dim_px >= lo) & (max_dim_px <= hi)

            matches = (
                scale_ok
                & (dist_x <= np.minimum(rad_x, center_x))
                & (dist_y <= np.minimum(rad_y, center_y))
            )

            if not np.any(matches):
                if max_dim_px <= 72:
                    best_stride = 8
                elif max_dim_px <= 180:
                    best_stride = 16
                else:
                    best_stride = 32
                stride_mask = grid_stride == best_stride
                d2 = (grid_x - cx) ** 2 + (grid_y - cy) ** 2
                d2[~stride_mask] = np.inf
                matches[int(np.argmin(d2))] = True

            match_indices = np.where(matches)[0]
            for idx in match_indices:
                if area < assigned_area[idx]:
                    assigned_area[idx] = area
                    assigned_box[idx] = box

        pos_indices = np.where(np.isfinite(assigned_area))[0]
        cls_targets[b_idx, pos_indices] = 1.0
        for idx in pos_indices:
            pos_batch_idx.append(b_idx)
            pos_cell_idx.append(int(idx))
            pos_box_targets.append(assigned_box[idx])

    cls_target_t = torch.from_numpy(cls_targets).to(device)
    num_pos = max(len(pos_cell_idx), 1)

    cls_loss = focal_bce_with_logits(pred_logits, cls_target_t) / float(num_pos)

    if len(pos_cell_idx) > 0:
        b_t = torch.tensor(pos_batch_idx, dtype=torch.long, device=device)
        c_t = torch.tensor(pos_cell_idx, dtype=torch.long, device=device)
        p_pos = pred_boxes[b_t, c_t]
        t_pos = torch.tensor(np.array(pos_box_targets, dtype=np.float32), device=device)
        iou_loss = compute_ciou_loss(p_pos, t_pos)
        l1_loss = F.smooth_l1_loss(p_pos, t_pos)
    else:
        iou_loss = pred_boxes.sum() * 0.0
        l1_loss = pred_boxes.sum() * 0.0

    total = cls_loss + 5.0 * iou_loss + 1.0 * l1_loss
    return total, {
        "loss": float(total.detach().cpu()),
        "cls": float(cls_loss.detach().cpu()),
        "iou": float(iou_loss.detach().cpu()),
    }


class DFUDetectorDataset(Dataset):
    def __init__(
        self,
        records: List[Dict],
        img_size: int = 512,
        augment: bool = True,
        hard_negative_prob: float = 0.15,
        cache_in_ram: bool = True,
    ) -> None:
        self.records = records
        self.img_size = img_size
        self.augment = augment
        self.hard_negative_prob = hard_negative_prob
        self.cached_images: List[np.ndarray] | None = None
        self.cached_boxes: List[np.ndarray] = []

        for rec in records:
            boxes = np.array(
                [[b["x1"], b["y1"], b["x2"], b["y2"]] for b in rec["boxes"]],
                dtype=np.float32,
            )
            if len(boxes) == 0:
                boxes = np.zeros((0, 4), dtype=np.float32)
            self.cached_boxes.append(boxes)

        if cache_in_ram:
            imgs = []
            for rec in records:
                img = cv2.imread(rec["image_path"], cv2.IMREAD_COLOR)
                if img is None:
                    raise ValueError(f"Failed to read {rec['image_path']}")
                img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
                if img.shape[0] != img_size or img.shape[1] != img_size:
                    img = cv2.resize(img, (img_size, img_size), interpolation=cv2.INTER_LINEAR)
                imgs.append(img)
            self.cached_images = imgs

    def __len__(self) -> int:
        return len(self.records)

    def _load_image_and_boxes(self, index: int) -> Tuple[np.ndarray, np.ndarray]:
        boxes = self.cached_boxes[index].copy()
        if self.cached_images is not None:
            return self.cached_images[index].copy(), boxes
        rec = self.records[index]
        img = cv2.imread(rec["image_path"], cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError(f"Failed to read {rec['image_path']}")
        img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
        return img, boxes

    def _sample_hard_negative(self, img: np.ndarray, boxes_norm: np.ndarray) -> np.ndarray | None:
        h, w = img.shape[:2]
        if len(boxes_norm) == 0:
            return img

        boxes_px = boxes_norm.copy()
        boxes_px[:, [0, 2]] *= w
        boxes_px[:, [1, 3]] *= h

        for _ in range(16):
            cw = int(w * random.uniform(0.28, 0.5))
            ch = int(h * random.uniform(0.28, 0.5))
            x1 = random.randint(0, max(0, w - cw))
            y1 = random.randint(0, max(0, h - ch))
            x2, y2 = x1 + cw, y1 + ch

            overlaps = False
            for bx1, by1, bx2, by2 in boxes_px:
                ix1 = max(x1, bx1 - 8)
                iy1 = max(y1, by1 - 8)
                ix2 = min(x2, bx2 + 8)
                iy2 = min(y2, by2 + 8)
                if ix2 > ix1 and iy2 > iy1:
                    overlaps = True
                    break
            if not overlaps:
                return img[y1:y2, x1:x2]
        return None

    def _apply_augmentations(
        self, img: np.ndarray, boxes_xyxy: np.ndarray
    ) -> Tuple[np.ndarray, np.ndarray]:
        h, w = img.shape[:2]
        boxes = boxes_xyxy

        if random.random() < 0.5:
            img = np.ascontiguousarray(img[:, ::-1])
            if len(boxes) > 0:
                boxes[:, [0, 2]] = 1.0 - boxes[:, [2, 0]]
        if random.random() < 0.5:
            img = np.ascontiguousarray(img[::-1, :])
            if len(boxes) > 0:
                boxes[:, [1, 3]] = 1.0 - boxes[:, [3, 1]]

        k = random.randint(0, 3)
        if k > 0:
            img = np.ascontiguousarray(np.rot90(img, k))
            if len(boxes) > 0:
                for _ in range(k):
                    x1, y1, x2, y2 = (
                        boxes[:, 0].copy(),
                        boxes[:, 1].copy(),
                        boxes[:, 2].copy(),
                        boxes[:, 3].copy(),
                    )
                    boxes[:, 0] = y1
                    boxes[:, 1] = 1.0 - x2
                    boxes[:, 2] = y2
                    boxes[:, 3] = 1.0 - x1

        if random.random() < 0.65 and len(boxes) > 0:
            scale = random.uniform(0.70, 1.0)
            cw = max(32, int(w * scale))
            ch = max(32, int(h * scale))
            x0 = random.randint(0, max(0, w - cw))
            y0 = random.randint(0, max(0, h - ch))

            crop_img = img[y0 : y0 + ch, x0 : x0 + cw]
            boxes_px = boxes.copy()
            boxes_px[:, [0, 2]] *= w
            boxes_px[:, [1, 3]] *= h

            boxes_px[:, 0] = np.clip(boxes_px[:, 0] - x0, 0, cw)
            boxes_px[:, 2] = np.clip(boxes_px[:, 2] - x0, 0, cw)
            boxes_px[:, 1] = np.clip(boxes_px[:, 1] - y0, 0, ch)
            boxes_px[:, 3] = np.clip(boxes_px[:, 3] - y0, 0, ch)

            valid = ((boxes_px[:, 2] - boxes_px[:, 0]) >= 6) & (
                (boxes_px[:, 3] - boxes_px[:, 1]) >= 6
            )
            if np.any(valid):
                img = crop_img
                boxes = boxes_px[valid]
                boxes[:, [0, 2]] /= float(cw)
                boxes[:, [1, 3]] /= float(ch)

        if random.random() < 0.8:
            img_f = img.astype(np.float32)
            alpha = random.uniform(0.75, 1.25)
            beta = random.uniform(-24.0, 24.0)
            gains = np.array(
                [random.uniform(0.92, 1.08), random.uniform(0.94, 1.06), random.uniform(0.90, 1.10)],
                dtype=np.float32,
            )
            img = np.clip((img_f * alpha + beta) * gains, 0, 255).astype(np.uint8)

        if random.random() < 0.2:
            img = cv2.GaussianBlur(img, (3, 3), sigmaX=0.8)

        return img, boxes

    def __getitem__(self, index: int) -> Tuple[torch.Tensor, np.ndarray, str]:
        rec = self.records[index]
        img, boxes_xyxy = self._load_image_and_boxes(index)

        if self.augment and random.random() < self.hard_negative_prob:
            neg_crop = self._sample_hard_negative(img, boxes_xyxy)
            if neg_crop is not None:
                img = neg_crop
                boxes_xyxy = np.zeros((0, 4), dtype=np.float32)

        if self.augment:
            img, boxes_xyxy = self._apply_augmentations(img, boxes_xyxy)

        if img.shape[0] != self.img_size or img.shape[1] != self.img_size:
            img = cv2.resize(img, (self.img_size, self.img_size), interpolation=cv2.INTER_LINEAR)

        tensor = torch.from_numpy(img.transpose(2, 0, 1)).float() / 255.0

        if len(boxes_xyxy) > 0:
            cx = 0.5 * (boxes_xyxy[:, 0] + boxes_xyxy[:, 2])
            cy = 0.5 * (boxes_xyxy[:, 1] + boxes_xyxy[:, 3])
            bw = np.clip(boxes_xyxy[:, 2] - boxes_xyxy[:, 0], 1e-3, 1.0)
            bh = np.clip(boxes_xyxy[:, 3] - boxes_xyxy[:, 1], 1e-3, 1.0)
            boxes_cxcywh = np.stack([cx, cy, bw, bh], axis=-1).astype(np.float32)
        else:
            boxes_cxcywh = np.zeros((0, 4), dtype=np.float32)

        return tensor, boxes_cxcywh, rec["source"]


def collate_detector_batch(batch):
    images = torch.stack([b[0] for b in batch], dim=0)
    boxes = [b[1] for b in batch]
    sources = [b[2] for b in batch]
    return images, boxes, sources


def nms_numpy(boxes_xyxy: np.ndarray, scores: np.ndarray, iou_thresh: float = 0.45) -> List[int]:
    if len(boxes_xyxy) == 0:
        return []
    x1, y1, x2, y2 = boxes_xyxy[:, 0], boxes_xyxy[:, 1], boxes_xyxy[:, 2], boxes_xyxy[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]
    keep: List[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        iou = inter / np.maximum(1e-6, areas[i] + areas[order[1:]] - inter)
        order = order[1:][iou <= iou_thresh]
    return keep


def box_iou_matrix(a_xyxy: np.ndarray, b_xyxy: np.ndarray) -> np.ndarray:
    if len(a_xyxy) == 0 or len(b_xyxy) == 0:
        return np.zeros((len(a_xyxy), len(b_xyxy)), dtype=np.float32)
    ax1, ay1, ax2, ay2 = a_xyxy[:, 0:1], a_xyxy[:, 1:2], a_xyxy[:, 2:3], a_xyxy[:, 3:4]
    bx1, by1, bx2, by2 = b_xyxy[:, 0], b_xyxy[:, 1], b_xyxy[:, 2], b_xyxy[:, 3]
    ix1 = np.maximum(ax1, bx1)
    iy1 = np.maximum(ay1, by1)
    ix2 = np.minimum(ax2, bx2)
    iy2 = np.minimum(ay2, by2)
    inter = np.maximum(0.0, ix2 - ix1) * np.maximum(0.0, iy2 - iy1)
    area_a = np.maximum(0.0, ax2 - ax1) * np.maximum(0.0, ay2 - ay1)
    area_b = np.maximum(0.0, bx2 - bx1) * np.maximum(0.0, by2 - by1)
    return inter / np.maximum(1e-6, area_a + area_b - inter)


@torch.no_grad()
def evaluate_detector(
    model: DFUAnchorFreeDetector,
    loader: DataLoader,
    device: torch.device,
    conf_thresh: float = 0.35,
    iou_eval: float = 0.45,
) -> Dict[str, Dict[str, float]]:
    model.eval()
    stats_by_src: Dict[str, Dict[str, int]] = {}

    def ensure_src(s: str) -> Dict[str, int]:
        if s not in stats_by_src:
            stats_by_src[s] = {"tp": 0, "fp": 0, "fn": 0}
        return stats_by_src[s]

    for images, gt_list, sources in loader:
        images = images.to(device)
        preds = model(images).cpu().numpy()

        for b_idx, gt_cxcywh in enumerate(gt_list):
            src = sources[b_idx]
            st_src = ensure_src(src)
            st_all = ensure_src("overall")

            pred = preds[b_idx]
            scores = pred[:, 4]
            mask = scores >= conf_thresh
            pred = pred[mask]
            if len(pred) > 0:
                xyxy = np.stack(
                    [
                        pred[:, 0] - 0.5 * pred[:, 2],
                        pred[:, 1] - 0.5 * pred[:, 3],
                        pred[:, 0] + 0.5 * pred[:, 2],
                        pred[:, 1] + 0.5 * pred[:, 3],
                    ],
                    axis=-1,
                )
                keep = nms_numpy(xyxy, pred[:, 4], iou_thresh=0.45)
                pred_xyxy = xyxy[keep]
            else:
                pred_xyxy = np.zeros((0, 4), dtype=np.float32)

            if len(gt_cxcywh) > 0:
                gt_xyxy = np.stack(
                    [
                        gt_cxcywh[:, 0] - 0.5 * gt_cxcywh[:, 2],
                        gt_cxcywh[:, 1] - 0.5 * gt_cxcywh[:, 3],
                        gt_cxcywh[:, 0] + 0.5 * gt_cxcywh[:, 2],
                        gt_cxcywh[:, 1] + 0.5 * gt_cxcywh[:, 3],
                    ],
                    axis=-1,
                )
            else:
                gt_xyxy = np.zeros((0, 4), dtype=np.float32)

            if len(gt_xyxy) == 0:
                st_src["fp"] += len(pred_xyxy)
                st_all["fp"] += len(pred_xyxy)
                continue

            if len(pred_xyxy) == 0:
                st_src["fn"] += len(gt_xyxy)
                st_all["fn"] += len(gt_xyxy)
                continue

            iou_mat = box_iou_matrix(pred_xyxy, gt_xyxy)
            matched_gt = set()
            tp = 0
            for p_i in range(len(pred_xyxy)):
                best_gt = int(np.argmax(iou_mat[p_i]))
                if iou_mat[p_i, best_gt] >= iou_eval and best_gt not in matched_gt:
                    matched_gt.add(best_gt)
                    tp += 1
            fp = len(pred_xyxy) - tp
            fn = len(gt_xyxy) - len(matched_gt)

            st_src["tp"] += tp
            st_src["fp"] += fp
            st_src["fn"] += fn
            st_all["tp"] += tp
            st_all["fp"] += fp
            st_all["fn"] += fn

    metrics: Dict[str, Dict[str, float]] = {}
    for src, st in stats_by_src.items():
        tp, fp, fn = st["tp"], st["fp"], st["fn"]
        prec = tp / max(1, tp + fp)
        rec = tp / max(1, tp + fn)
        f1 = (2 * prec * rec) / max(1e-6, prec + rec)
        metrics[src] = {"precision": prec, "recall": rec, "f1": f1, "tp": tp, "fp": fp, "fn": fn}
    return metrics


def export_detector_coreml(
    model: DFUAnchorFreeDetector, output_path: Path, img_size: int = 512
) -> float:
    model_cpu = model.to("cpu").eval()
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
        outputs=[ct.TensorType(name="detections")],
        convert_to="mlprogram",
        minimum_deployment_target=ct.target.iOS16,
        compute_precision=ct.precision.FLOAT16,
    )
    mlmodel.author = "PediLens Team"
    mlmodel.license = "Apache-2.0 (backbone/head architecture); trained on Wound Segmentation dataset"
    mlmodel.short_description = (
        "Stage-1 DFU & wound region detector outputting [1, N, 5] (cx, cy, w, h, score)"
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
    parser = argparse.ArgumentParser(description="Train Stage-1 DFU ROI Detector.")
    parser.add_argument("--manifest", type=Path, default=Path("dfu_dataset_manifest.json"))
    parser.add_argument("--output-dir", type=Path, default=Path("models"))
    parser.add_argument("--backbone", type=str, default="resnet18d")
    parser.add_argument("--img-size", type=int, default=512)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--epochs", type=int, default=18)
    parser.add_argument("--lr", type=float, default=3e-4)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--export-only", action="store_true")
    parser.add_argument("--no-ram-cache", action="store_true")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    seed_everything(args.seed)

    device = get_device()
    print(f"Stage-1 Detector training on device: {device}")

    with open(args.manifest) as f:
        manifest = json.load(f)

    train_records = manifest["splits"]["train"]
    val_records = manifest["splits"]["val"]
    test_records = manifest["splits"]["test"]

    cache_ram = not args.no_ram_cache
    t_load = time.time()
    train_ds = DFUDetectorDataset(
        train_records, img_size=args.img_size, augment=True, cache_in_ram=cache_ram
    )
    val_ds = DFUDetectorDataset(
        val_records, img_size=args.img_size, augment=False, hard_negative_prob=0.0, cache_in_ram=cache_ram
    )
    test_ds = DFUDetectorDataset(
        test_records, img_size=args.img_size, augment=False, hard_negative_prob=0.0, cache_in_ram=cache_ram
    )
    print(f"Datasets ready in {time.time() - t_load:.1f}s (ram_cache={cache_ram})")

    train_loader = DataLoader(
        train_ds,
        batch_size=args.batch_size,
        shuffle=True,
        num_workers=0,
        collate_fn=collate_detector_batch,
    )
    val_loader = DataLoader(
        val_ds,
        batch_size=args.batch_size,
        shuffle=False,
        num_workers=0,
        collate_fn=collate_detector_batch,
    )
    test_loader = DataLoader(
        test_ds,
        batch_size=args.batch_size,
        shuffle=False,
        num_workers=0,
        collate_fn=collate_detector_batch,
    )

    model = DFUAnchorFreeDetector(
        backbone_name=args.backbone, pretrained=not (args.export_only or args.resume), img_size=args.img_size
    ).to(device)

    ckpt_path = args.output_dir / "best_dfu_detector.pt"
    args.output_dir.mkdir(parents=True, exist_ok=True)

    best_score = -1.0
    if args.resume and ckpt_path.exists():
        model.load_state_dict(torch.load(ckpt_path, map_location=device))
        val_m = evaluate_detector(model, val_loader, device, conf_thresh=0.35)
        overall_0 = val_m.get("overall", {"f1": 0.0})
        fusc_0 = val_m.get("fusc", {"f1": 0.0})
        best_score = 0.6 * fusc_0["f1"] + 0.4 * overall_0["f1"]
        print(f"Resumed from {ckpt_path} (baseline composite={best_score:.4f})")

    if not args.export_only:
        optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-4)
        scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(
            optimizer, T_max=args.epochs, eta_min=1e-5
        )
        grid_x, grid_y, grid_stride = build_grid_metadata(args.img_size)

        # Keep earlier runs' history when resuming so the file reflects every epoch that
        # produced the saved checkpoint, tagged by run number.
        history_path = args.output_dir / "detector_history.json"
        history = []
        if args.resume and history_path.exists():
            with open(history_path) as f:
                history = json.load(f)
        run_id = 1 + max((h.get("run", 1) for h in history), default=0)

        for epoch in range(1, args.epochs + 1):
            t0 = time.time()
            model.train()
            running = {"loss": 0.0, "cls": 0.0, "iou": 0.0}
            steps = 0

            for images, gt_list, _ in train_loader:
                images = images.to(device)
                optimizer.zero_grad()
                loss, parts = compute_detector_loss(
                    model, images, gt_list, grid_x, grid_y, grid_stride
                )
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=5.0)
                optimizer.step()

                for k in running:
                    running[k] += parts[k]
                steps += 1

            scheduler.step()
            val_metrics = evaluate_detector(model, val_loader, device, conf_thresh=0.35)
            overall = val_metrics.get("overall", {"f1": 0.0, "recall": 0.0, "precision": 0.0})
            fusc = val_metrics.get("fusc", {"f1": 0.0, "recall": 0.0, "precision": 0.0})

            composite = 0.6 * fusc["f1"] + 0.4 * overall["f1"]
            elapsed = time.time() - t0
            print(
                f"Epoch {epoch:02d}/{args.epochs} ({elapsed:.1f}s) | "
                f"loss={running['loss']/max(1,steps):.3f} | "
                f"val overall F1={overall['f1']:.3f} (P={overall['precision']:.3f}, R={overall['recall']:.3f}) | "
                f"val fusc F1={fusc['f1']:.3f} (P={fusc['precision']:.3f}, R={fusc['recall']:.3f})"
            )
            history.append(
                {
                    "run": run_id,
                    "seed": args.seed,
                    "epoch": epoch,
                    "train_loss": running["loss"] / max(1, steps),
                    "val_overall": overall,
                    "val_fusc": fusc,
                }
            )

            if composite > best_score:
                best_score = composite
                torch.save(model.state_dict(), ckpt_path)
                print(f"  -> Saved new best checkpoint (composite={best_score:.4f})")

        with open(history_path, "w") as f:
            json.dump(history, f, indent=2)

    if ckpt_path.exists():
        model.load_state_dict(torch.load(ckpt_path, map_location=device))

    test_metrics = evaluate_detector(model, test_loader, device, conf_thresh=0.35)
    print("\nStage-1 Detector Test Metrics:")
    for src, m in test_metrics.items():
        print(
            f"  {src:10s} | P={m['precision']:.3f} R={m['recall']:.3f} F1={m['f1']:.3f} "
            f"(TP={m['tp']}, FP={m['fp']}, FN={m['fn']})"
        )

    with open(args.output_dir / "detector_test_metrics.json", "w") as f:
        json.dump(test_metrics, f, indent=2)

    mlpackage_path = args.output_dir / "WoundDetector.mlpackage"
    size_mb = export_detector_coreml(model, mlpackage_path, img_size=args.img_size)
    print(f"\nExported Stage-1 CoreML model: {mlpackage_path} ({size_mb:.2f} MB)")


if __name__ == "__main__":
    main()

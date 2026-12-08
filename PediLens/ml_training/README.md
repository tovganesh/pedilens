# Wound & DFU Detection ML Training (Two-Stage Permissive Pipeline)

This directory contains the local PyTorch + CoreML training pipeline for PediLens's **two-stage diabetic foot ulcer (DFU) detection and pixel-accurate boundary tracing** models.

---

## Architecture Overview (100% Permissive Open-Source Stack)

PediLens uses two specialized on-device CoreML models (both accelerated on the Apple Neural Engine, zero AGPL dependencies):

1. **Stage 1 — DFU & Wound ROI Detector (`WoundDetector.mlpackage`, `512×512`, `26.48 MB` FP16)**
   - **Backbone:** ImageNet-pretrained `resnet18d` via `timm` (**Apache-2.0**)
   - **Neck & Head:** Top-down/bottom-up PAFPN (`P3/8`, `P4/16`, `P5/32`) with a decoupled anchor-free detection head inspired by **YOLOX** (**Apache-2.0**)
   - **Purpose:** Identifies actual wound/DFU regions (`[1, 5376, 5]` normalized `[cx, cy, w, h, score]`) while rejecting healthy skin and non-wound backgrounds via hard-negative patch training.
2. **Stage 2 — Pixel-Accurate Boundary Tracer (`WoundSegmentation.mlpackage`, `384×384`, `19.07 MB` FP16)**
   - **Architecture:** `UnetPlusPlus` (`segmentation-models-pytorch`, **MIT**) with an ImageNet-pretrained `efficientnet-b2` encoder (**Apache-2.0**)
   - **Purpose:** Runs exclusively inside `2.8×` padded square crops around Stage-1 detections, optimizing BCE + SoftDice + Sobel Boundary Loss for crisp ulcer perimeter tracing.

---

## Dataset & Attribution

Primary training dataset (`ml_training/wound_data/`): **2,208** matched `512×512` image/mask pairs sourced from:
- **Wound Segmentation Images** by `leoscode` on Kaggle: https://www.kaggle.com/datasets/leoscode/wound-segmentation-images
  - **FUSeg (`fusc_*`, 658 pairs):** Diabetic Foot Ulcers (Wang et al., UW–Milwaukee / AZH)
  - **Medetec (`medetec_*`, 374 pairs):** Medetec Wound Database (Thomas)
  - **WSNet (`wsnet_*`, 1,176 pairs):** Open wound segmentation images

Full citations, licenses, and model component acknowledgments live in [`DATASET_ATTRIBUTION.md`](./DATASET_ATTRIBUTION.md).

---

## Benchmark Results (Held-Out Stratified Test Split)

[`prepare_dfu_dataset.py`](./prepare_dfu_dataset.py) creates a leak-free, source-stratified `train / val / test` split (`76% / 12% / 12%`, `seed=42`) saved to `dfu_dataset_manifest.json` so `fusc` DFUs are properly represented in validation and testing.

### Stage 1: `WoundDetector.mlpackage` (`conf >= 0.35`, `IoU >= 0.45`)

| Split Subset | Precision | Recall | F1 |
| :--- | :---: | :---: | :---: |
| **`fusc` (DFU)** | `0.794` | `0.859` | **`0.825`** |
| **`medetec`** | `0.841` | `0.852` | `0.847` |
| **`wsnet`** | `0.794` | `0.898` | `0.843` |
| **Overall** | `0.804` | `0.876` | **`0.839`** |

### Stage 2: `WoundSegmentation.mlpackage` (ROI Crop vs. Full-Frame)

| Split Subset | ROI Crop Dice | ROI Crop IoU | Full-Frame Dice |
| :--- | :---: | :---: | :---: |
| **`fusc` (DFU)** | **`0.8790`** | `0.8009` | `0.7767` |
| **`medetec`** | `0.9245` | `0.8649` | `0.8989` |
| **`wsnet`** | `0.8984` | `0.8265` | `0.8672` |
| **Overall** | **`0.8971`** | `0.8255` | `0.8456` |

> Running Stage 2 inside Stage-1 ROI crops improves `fusc` DFU segmentation accuracy by **+10.2 Dice points** (`0.7767 → 0.8790`) compared to full-frame inference.

---

## Local Training Workflow (Apple Silicon / Linux GPU)

### 1. Environment Setup (Python 3.11 / 3.12)

> `coremltools` requires Python `3.11` or `3.12`. Use `--no-cache-dir` if disk space is tight.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install --no-cache-dir -r requirements-pytorch.txt
```

### 2. Build Stratified Manifest & Bounding Boxes

*(References existing files in `wound_data/` in place with zero image duplication.)*

```bash
python prepare_dfu_dataset.py \
  --data-dir wound_data \
  --output dfu_dataset_manifest.json
```

Optional: Place non-wound healthy-foot, sock, ruler, or background images in `wound_data/negatives/` before running `prepare_dfu_dataset.py` to further suppress false positives.

### 3. Train & Export Stage-1 DFU Detector

```bash
python train_dfu_detector.py \
  --manifest dfu_dataset_manifest.json \
  --output-dir models \
  --backbone resnet18d \
  --img-size 512 \
  --batch-size 16 \
  --epochs 18
```

Supports `--resume` to continue from `models/best_dfu_detector.pt`. Outputs `models/WoundDetector.mlpackage`.

### 4. Train & Export Stage-2 Boundary Segmenter

```bash
python train_wound_segmenter.py \
  --manifest dfu_dataset_manifest.json \
  --output-dir models \
  --encoder efficientnet-b2 \
  --img-size 384 \
  --batch-size 12 \
  --epochs 6
```

Supports `--resume` to continue from `models/best_wound_segmenter.pt`. Outputs `models/WoundSegmentation.mlpackage`.

### 5. Deploy to PediLens Xcode Resources

```bash
cp -R models/WoundDetector.mlpackage ../PediLens/Resources/
cp -R models/WoundSegmentation.mlpackage ../PediLens/Resources/
```

Both models are consumed automatically by `CoreMLWoundDetectionService` (`PediLens/Services/CoreMLWoundDetectionService.swift`).

---

## Legacy TensorFlow Baseline

The original single-stage TensorFlow scripts (`train_wound_model.py`, `train_wound_model_efficient.py`, `convert_to_mlpackage.py`) remain in this directory for reference, but are superseded by the two-stage PyTorch pipeline above.

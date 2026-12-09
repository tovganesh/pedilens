# Wound & DFU Detection ML Training (Two-Stage Pipeline)

This directory contains the local PyTorch + CoreML training pipeline for PediLens's **two-stage diabetic foot ulcer (DFU) detection and pixel-accurate boundary tracing** models.

---

## Architecture Overview

PediLens uses two on-device CoreML models. All **code, architectures and pretrained backbones** are under permissive licenses (MIT / Apache-2.0 / BSD-3-Clause, no AGPL). The **trained weights** also inherit the terms of the training images, which are not yet confirmed — see [Licensing status](#licensing-status-of-the-trained-weights).

1. **Stage 1 — DFU & Wound ROI Detector (`WoundDetector.mlpackage`, `512×512`, `26.48 MB` FP16)**
   - **Backbone:** ImageNet-pretrained `resnet18d` via `timm` (**Apache-2.0**)
   - **Neck & Head:** Top-down/bottom-up PAFPN (`P3/8`, `P4/16`, `P5/32`) with a decoupled anchor-free detection head inspired by **YOLOX** (**Apache-2.0**)
   - **Output:** `[1, 5376, 5]` normalized `[cx, cy, w, h, score]` (FP16). Hard negatives are background crops from the wound photos themselves; no healthy-foot images were available, so the false-positive rate on wound-free photos is **unmeasured**.
2. **Stage 2 — Pixel-Accurate Boundary Tracer (`WoundSegmentation.mlpackage`, `384×384`, `19.07 MB` FP16)**
   - **Architecture:** `UnetPlusPlus` (`segmentation-models-pytorch`, **MIT**) with an ImageNet-pretrained `efficientnet-b2` encoder (**Apache-2.0**)
   - **Purpose:** Runs inside `2.8×` padded square crops around Stage-1 detections, optimizing BCE + SoftDice + Sobel Boundary Loss.

---

## Dataset & Attribution

Primary training dataset (`ml_training/wound_data/`): **2,208** matched `512×512` image/mask pairs sourced from:
- **Wound Segmentation Images** by `leoscode` on Kaggle: https://www.kaggle.com/datasets/leoscode/wound-segmentation-images
  - **FUSeg (`fusc_*`, 658 pairs):** Diabetic Foot Ulcers (Wang et al., UW–Milwaukee / AZH)
  - **Medetec (`medetec_*`, 374 pairs):** Medetec Wound Database (Thomas)
  - **WSNet (`wsnet_*`, 1,176 pairs):** Wound segmentation images (original source unverified)

Full citations, licenses, and model component acknowledgments live in [`DATASET_ATTRIBUTION.md`](./DATASET_ATTRIBUTION.md).

---

## Dataset Splits & Leakage

The collections have **no patient IDs** and are heavily longitudinal: the same ulcer appears across follow-up visits and re-framed shots, and 126 images are exact copies of another image under a different ID.

[`near_duplicates.py`](./near_duplicates.py) links images that are copies (dHash under all flips/rotations, Hamming ≤ 12/256) or likely the same wound (ImageNet ResNet-50 embedding cosine ≥ 0.83, chosen by visual inspection of neighbour pairs).

- **v2.0 models (shipped)** were trained on the original **per-image** split (`prepare_dfu_dataset.py --split-unit image`, `seed=42`). The audit in [`models/split_leakage_audit.json`](./models/split_leakage_audit.json) shows **57 / 265 test images** (19/79 `fusc`) have a copy or same-wound neighbour in train.
- **Future training** should use the default **group** split (`--split-unit group`), which keeps every linked group inside one split (0 cross-split neighbours).

The end-to-end results below are reported both on the full test split and on the **clean** subset (the 208 test images with no train neighbour). The two agree within 0.3 Dice points, so the leakage did not materially inflate the reported numbers.

---

## Benchmark Results

### End-to-End Pipeline (what the app actually runs)

[`evaluate_pipeline.py`](./evaluate_pipeline.py) runs the shipped `.mlpackage` files through `coremltools`, replicating `CoreMLWoundDetectionService.swift` (thresholds, crop geometry, component selection, truncation retry, dedup). All scores are on the **full image** against the ground-truth mask, with Stage 2 driven by Stage-1 **predicted** boxes. Results: [`models/pipeline_eval.json`](./models/pipeline_eval.json).

| Pipeline (test split) | `fusc` Dice | `fusc` clean Dice | Overall Dice | Overall clean Dice | No wound returned | Area within ±20% |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Two-stage (shipped)** | **`0.828`** | **`0.840`** | **`0.871`** | **`0.869`** | `0.8%` | `72.3%` |
| Two-stage + full-frame fallback (not shipped) | `0.838` | `0.840` | `0.874` | `0.869` | `0.4%` | `72.7%` |
| New segmenter, full frame + refinement | `0.818` | `0.820` | `0.853` | `0.856` | `1.9%` | `71.6%` |
| `main` 256×256 U-Net, full frame + refinement † | `0.780` | `0.788` | `0.813` | `0.810` | `4.2%` | `62.9%` |
| Stage 2 on ground-truth boxes (upper bound) | `0.878` | `0.883` | `0.897` | `0.894` | `0.0%` | `79.9%` |

† The `main` model was trained on the legacy alphabetical split, which put **all of `fusc`** in its training set, so its `fusc` numbers are optimistic and the margin shown is conservative.

Takeaways:
- Versus `main`, the two-stage pipeline gains **+4.8 Dice** on `fusc` and **+5.8** overall, and returns no wound far less often.
- Cropping around Stage-1 boxes is worth about **+1 to +2 Dice** over the same segmenter on the full frame. The larger gap to the ground-truth-box upper bound (`0.878`) is the cost of imperfect Stage-1 boxes.
- A full-frame fallback when Stage 1 finds nothing recovers only 1 of 264 test images and would bypass Stage 1 on wound-free photos, so the app does **not** fall back.

### Per-Stage Metrics (training scripts)

These isolate each model and are **not** end-to-end numbers.

**Stage 1** (`train_dfu_detector.py`, `conf ≥ 0.35`, box `IoU ≥ 0.45`, per-box matching):

| Split Subset | Precision | Recall | F1 |
| :--- | :---: | :---: | :---: |
| **`fusc` (DFU)** | `0.794` | `0.859` | **`0.825`** |
| **`medetec`** | `0.841` | `0.852` | `0.847` |
| **`wsnet`** | `0.794` | `0.898` | `0.843` |
| **Overall** | `0.804` | `0.876` | **`0.839`** |

**Stage 2** (`train_wound_segmenter.py`): the "ROI crop" column crops around the **ground-truth** box and scores Dice on crop pixels, so it is an upper bound and is not comparable to the full-frame column.

| Split Subset | ROI Crop Dice (GT box) | Full-Frame Dice |
| :--- | :---: | :---: |
| **`fusc` (DFU)** | `0.8790` | `0.7767` |
| **`medetec`** | `0.9245` | `0.8989` |
| **`wsnet`** | `0.8984` | `0.8672` |
| **Overall** | `0.8971` | `0.8456` |

### Reproducibility notes

- Training scripts now take `--seed` (default `42`) and append to `*_history.json` across `--resume` runs. The committed history files predate this change and only record the final resumed run (4 detector epochs, 1 segmenter epoch), not the full training of the shipped weights.
- MPS kernels are not fully deterministic, so retraining with the same seed gives close but not identical weights.

---

## Licensing Status of the Trained Weights

| Source | Images | Status |
| :--- | :---: | :--- |
| Kaggle bundle (`leoscode`) | 2,208 | License not recorded — **unconfirmed** |
| FUSeg (`fusc`) | 658 | Released for the MICCAI 2021 challenge; confirm terms with the authors before commercial use |
| Medetec (`medetec`) | 374 | Copyrighted images (© Medetec); commercial reuse **not established** |
| WSNet (`wsnet`) | 1,176 | Original source and license **unverified** |

Until these are confirmed, treat the shipped weights as **suitable for research and evaluation only**, regardless of the permissive code licenses.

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
  --output dfu_dataset_manifest.json \
  --split-unit group      # keeps copies / re-shots of the same wound in one split
```

Use `--split-unit image` to reproduce the per-image split the v2.0 models were trained on. To audit any manifest for train/test leakage:

```bash
python near_duplicates.py --manifest dfu_dataset_manifest.json --output models/split_leakage_audit.json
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

Both models are consumed automatically by `CoreMLWoundDetectionService` (`PediLens/Services/CoreMLWoundDetectionService.swift`). Only the copies under `PediLens/Resources/` are tracked in git; `models/*.mlpackage` is ignored to avoid committing every model twice.

### 6. Evaluate the Deployed Pipeline End to End

```bash
# Baseline: the model currently on main
git archive main PediLens/PediLens/Resources/WoundSegmentation.mlpackage | tar -x -C /tmp/main_model

python evaluate_pipeline.py \
  --manifest dfu_dataset_manifest.json \
  --leakage-audit models/split_leakage_audit.json \
  --baseline-model /tmp/main_model/PediLens/PediLens/Resources/WoundSegmentation.mlpackage
```

---

## Legacy TensorFlow Baseline

The original single-stage TensorFlow scripts (`train_wound_model.py`, `train_wound_model_efficient.py`, `convert_to_mlpackage.py`) remain in this directory for reference, but are superseded by the two-stage PyTorch pipeline above.

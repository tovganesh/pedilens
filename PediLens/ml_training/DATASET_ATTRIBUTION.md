# Dataset, Model, and Open-Source Attribution

This document provides complete attribution and license documentation for all datasets, pretrained model backbones, architectures, and training libraries used in PediLens's two-stage wound detection and boundary tracing pipeline.

---

## 1. Training Datasets

### Primary Curated Collection: Wound Segmentation Images

- **Creator:** leoscode
- **Platform:** Kaggle
- **URL:** https://www.kaggle.com/datasets/leoscode/wound-segmentation-images
- **Local Subset (`ml_training/wound_data/`):** 2,208 matched 512×512 image/mask pairs (`658` DFU + `374` Medetec + `1,176` WSNet)
- **License:** Not recorded in this repository — **unconfirmed** (check the Kaggle dataset page). The bundle redistributes third-party images, so the upstream terms below also apply.

**Citation:**
```text
leoscode. (2024). Wound images segmentation [2760 samples].
Kaggle. https://www.kaggle.com/datasets/leoscode/wound-segmentation-images
```

### Underlying Source Collections in `ml_training/wound_data/`

1. **FUSeg — Foot Ulcer Segmentation Challenge (`fusc_*`, 658 samples)**
   - **Focus:** Diabetic Foot Ulcers (DFUs) — primary clinical target for PediLens Stage 1 & Stage 2.
   - **Attribution:** Wang, C., Anisuzzaman, D. M., Williamson, V., Dhar, M. K., Rostami, B., Niezgoda, J., Gopalakrishnan, S., & Yu, Z. (2020/2022), *Fully automatic wound segmentation with deep convolutional neural networks* / *MICCAI Foot Ulcer Segmentation (FUSeg) Challenge*, University of Wisconsin–Milwaukee & Advancing the Zenith of Healthcare (AZH) Wound and Vascular Center.
2. **Medetec Medical Wound Database (`medetec_*`, 374 samples)**
   - **Attribution:** Thomas, S. / Medetec Wound Database (`http://www.medetec.co.uk/`). Used for chronic wound morphology diversity.
   - **License:** Images carry a Medetec copyright notice; permission for commercial reuse or for distributing derived model weights is **not established**.
3. **WSNet / WoundSeg (`wsnet_*`, 1,176 samples)**
   - **Attribution:** Wound segmentation image collection distributed within the curated Kaggle bundle.
   - **License:** Original source and license **unverified**.

---

## 2. Open-Source Model & Architecture Attributions

The two-stage pipeline's **code, architectures and pretrained backbones** use only permissive licenses (MIT, Apache-2.0, BSD-3-Clause) and avoid copyleft (`AGPL-3.0`) dependencies.

> **Trained weights:** the shipped `.mlpackage` weights are derived from the datasets in Section 1, whose licenses are not all confirmed. Permissive code licenses do **not** make the weights permissively licensed. Treat them as research/evaluation-only until the dataset terms are cleared.

### Stage 1: DFU & Wound ROI Detector (`WoundDetector.mlpackage`)
- **Backbone:** `resnet18d` pretrained on ImageNet-1K via **`timm` (`pytorch-image-models`)**
  - **Author:** Ross Wightman / Hugging Face
  - **URL:** https://github.com/huggingface/pytorch-image-models
  - **License:** **Apache-2.0**
- **Neck & Head Architecture:** Path-Aggregation FPN (`P3/8`, `P4/16`, `P5/32`) with a single-class decoupled anchor-free detection head inspired by **YOLOX**
  - **Architectural Reference:** Ge, Z., Liu, S., Wang, F., Li, Z., & Sun, J. (2021). *YOLOX: Exceeding YOLO Series in 2021*. Megvii Technology. https://github.com/Megvii-BaseDetection/YOLOX
  - **License:** **Apache-2.0**

### Stage 2: Pixel-Accurate Wound Boundary Segmenter (`WoundSegmentation.mlpackage`)
- **Segmentation Decoder:** `UnetPlusPlus` (Nested U-Net) via **`segmentation-models-pytorch`**
  - **Author:** Pavel Iakubovskii
  - **URL:** https://github.com/qubvel-org/segmentation_models.pytorch
  - **License:** **MIT**
  - **Architectural Paper:** Zhou, Z., Siddiquee, M. M. R., Tajbakhsh, N., & Liang, J. (2018). *UNet++: A Nested U-Net Architecture for Medical Image Segmentation*.
- **Encoder:** `efficientnet-b2` pretrained on ImageNet-1K (`timm` / Google EfficientNet)
  - **License:** **Apache-2.0**

---

## 3. Training & Export Tooling Licenses

| Component | Purpose | License |
| :--- | :--- | :--- |
| **PyTorch & TorchVision** | Model training on Apple Silicon MPS | **BSD-3-Clause** |
| **Apple `coremltools`** | PyTorch to CoreML `.mlpackage` (FP16 ML Program) conversion | **BSD-3-Clause** |
| **`timm`** | ImageNet-pretrained DFU detector backbone | **Apache-2.0** |
| **`segmentation-models-pytorch`** | U-Net++ boundary segmentation architecture | **MIT** |
| **OpenCV (`opencv-python-headless`)** | Connected-component bbox extraction & augmentations | **Apache-2.0** |
| **NumPy, SciPy, scikit-learn** | Metrics, array processing, stratified splits | **BSD-3-Clause** |
| **Pillow** | Image decoding | **HPND (MIT-like)** |

---

## 4. Attribution & Compliance Guidelines

### Example Attribution Text (App About Screen / Documentation / Papers)

```text
The two-stage diabetic foot ulcer detection and boundary tracing models in PediLens
were trained using the "Wound Segmentation Images" curated dataset by leoscode
(https://www.kaggle.com/datasets/leoscode/wound-segmentation-images), incorporating
the FUSeg Diabetic Foot Ulcer Challenge dataset (Wang et al., UW–Milwaukee / AZH),
the Medetec Wound Database, and WSNet.

Model architectures and components are built on permissive open-source software:
timm (Apache-2.0), YOLOX-style decoupled anchor-free head (Apache-2.0 architectural
design), segmentation-models-pytorch / U-Net++ (MIT), EfficientNet-B2 (Apache-2.0),
PyTorch (BSD-3-Clause), and Apple coremltools (BSD-3-Clause).
```

### Compliance Reminders
1. **Dataset Terms (blocking for commercial release):** Obtain written confirmation of terms for the Kaggle bundle, `FUSeg`, `Medetec` and `WSNet` before clinical or commercial distribution of the trained weights, or retrain on data with confirmed terms.
2. **Privacy (HIPAA/GDPR):** Never add un-anonymized patient capture photos to `ml_training/wound_data/` without explicit informed consent and full de-identification.
3. **Clinical Disclaimer:** Automated wound boundaries are decision-support aids and must always be verified/adjusted by a clinician before clinical measurement.

---

**Last Updated:** December 2026

# PediLens - iOS Application

PediLens is a native, offline-first iOS application (iOS 16+) for documenting, segmenting, calibrating, and longitudinally tracking diabetic foot ulcer (DFU) healing progression.

---

## Architecture Overview

```text
PediLens/
├── PediLensApp.swift                        # App entry point & Core Data environment
├── PediLens.entitlements                    # iCloud/CloudKit & Data Protection capabilities
├── Info.plist                               # Camera, Location, Photo Library permissions
├── Managers/                                # Capture, Patient, Wound, Measurement, Security, Sync
├── Models/                                  # Core Data entities, WoundBoundary, AnnotatedWound
├── Services/
│   ├── CoreMLWoundDetectionService.swift    # 2-stage CoreML DFU detector + crop segmenter
│   ├── WoundDetectionService.swift          # Detection protocol & boundary refinement
│   ├── ScaleDetectionService.swift          # Automatic scale/ruler calibration
│   └── ARMeasurementManager.swift           # LiDAR/depth measurement estimation
├── Storage/
│   └── FileStorageManager.swift             # Encrypted HEIC, depth, thumbnail storage
├── Views/                                   # SwiftUI screens, capture & annotation editors
└── Resources/
    ├── WoundDetector.mlpackage              # Stage-1 DFU ROI detector (512×512, FP16)
    ├── WoundSegmentation.mlpackage          # Stage-2 U-Net++ boundary tracer (384×384, FP16)
    └── Assets.xcassets/
```

---

## On-Device Two-Stage DFU Detection & Boundary Tracing

[`CoreMLWoundDetectionService.swift`](./Services/CoreMLWoundDetectionService.swift) executes a fully offline, Apple Neural Engine (ANE) accelerated two-stage pipeline:

1. **Stage 1 — DFU & Wound ROI Detection (`WoundDetector.mlpackage`, `26.48 MB`):**
   - `resnet18d` (**Apache-2.0**, `timm`) + PAFPN + YOLOX-style anchor-free decoupled head (**Apache-2.0** architectural design).
   - Evaluates the full `512×512` frame, applies confidence filtering (`>= 0.35`) and Non-Maximum Suppression (`IoU <= 0.45`), and suppresses non-wound backgrounds (`noContoursFound` if no ulcer ROI is detected).
2. **Stage 2 — Pixel-Accurate Boundary Tracing (`WoundSegmentation.mlpackage`, `19.07 MB`):**
   - `UnetPlusPlus` (**MIT**, `segmentation-models-pytorch`) with an `efficientnet-b2` encoder (**Apache-2.0**).
   - Runs **only inside `2.8×` padded square crops** around each Stage-1 ROI (`384×384`), then extracts crack-walked polygons simplified via Douglas-Peucker. If the traced wound runs off an interior crop edge, it retries with a crop twice as wide and drops the outline if still truncated.
   - End-to-end on the held-out test split (full-image Dice, Stage-1 predicted boxes): `0.828` on `fusc` DFUs and `0.871` overall, versus `0.780` / `0.813` for the previous single-stage U-Net.
3. **Graceful Fallbacks:**
   - If Stage 1 runs and finds no wound, the service reports `noContoursFound` (no full-frame fallback, so Stage 1 still rejects wound-free photos); the user can trace manually.
   - Single-model coarse+refine fallback only if `WoundDetector` is missing or errors; heuristic CV fallback only if no CoreML models are present.

---

## Dataset & Open-Source Attribution

The bundled CoreML models were trained locally on **2,208** wound image/mask pairs from:
- **Wound Segmentation Images** (`leoscode`, Kaggle: https://www.kaggle.com/datasets/leoscode/wound-segmentation-images), comprising **FUSeg** (`fusc_*`, 658 DFU pairs — Wang et al., UW–Milwaukee / AZH), **Medetec Wound Database** (`medetec_*`, 374 pairs), and **WSNet** (`wsnet_*`, 1,176 pairs).

All model architectures and training libraries use permissive licenses (`MIT`, `Apache-2.0`, `BSD-3-Clause`). The trained weights also inherit the training images' terms, which are **not yet confirmed** (notably Medetec and the Kaggle bundle); treat them as research/evaluation-only until cleared. See [`../ml_training/DATASET_ATTRIBUTION.md`](../ml_training/DATASET_ATTRIBUTION.md) and [`../ml_training/README.md`](../ml_training/README.md) for full citations, training instructions, and benchmark tables.

---

## Core Data, Storage & Privacy

- **Core Data + CloudKit (`NSPersistentCloudKitContainer`):** Container `iCloud.com.pedilens.app` with persistent history tracking and conflict resolution (`Models/PersistenceController.swift`).
- **Encrypted File Storage (`Storage/FileStorageManager.swift`):** HEIC capture storage, 300×300 thumbnails, Live Photo video, and depth maps protected via iOS Data Protection (`.complete`) and Keychain-managed keys (`Managers/SecurityManager.swift`).
- **Offline Privacy Guarantee:** All ML inference runs strictly on-device with zero third-party network transmission.

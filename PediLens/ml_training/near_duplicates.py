#!/usr/bin/env python3
"""
Near-duplicate / same-wound image grouping for leak-resistant dataset splits.

The source collections carry no patient IDs, but they are heavily longitudinal: FUSeg,
WSNet and Medetec all contain several photos of the same ulcer (follow-up visits,
re-framed shots), and the curated Kaggle bundle also contains exact copies under
different IDs. A random per-image split therefore puts the same wound in train and test.

Two signals link images into groups that must stay inside a single split:
  * dHash under all 8 flips/rotations (Hamming <= DHASH_THRESHOLD of 256 bits) catches
    exact and re-encoded copies.
  * Cosine similarity of ImageNet ResNet-50 embeddings (>= EMBEDDING_THRESHOLD) catches
    re-shots of the same wound. Visual inspection of top-1 neighbour pairs showed nearly
    all pairs above ~0.83 are the same wound; lower thresholds chain unrelated images into
    one giant group (0.80 -> a 278-image group).

Run directly to audit an existing manifest:
    python near_duplicates.py --manifest dfu_dataset_manifest.json --output split_leakage_audit.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Dict, List, Sequence

import cv2
import numpy as np

HASH_SIZE = 16                  # 16x16 = 256-bit dHash
DHASH_THRESHOLD = 12            # exact / re-encoded copies sit at 0-4; nothing between 4 and 16
EMBEDDING_THRESHOLD = 0.83      # same-wound re-shots


def _dhash_bits(gray: np.ndarray) -> np.ndarray:
    small = cv2.resize(gray, (HASH_SIZE + 1, HASH_SIZE), interpolation=cv2.INTER_AREA)
    return (small[:, 1:] > small[:, :-1]).reshape(-1)


def dihedral_hashes(image_path: str | Path) -> np.ndarray:
    """Returns an (8, HASH_SIZE**2) bool array: dHash of the image under each flip/rotation."""
    gray = cv2.imread(str(image_path), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        raise ValueError(f"Could not read {image_path}")
    variants = []
    for flipped in (gray, gray[:, ::-1]):
        for k in range(4):
            variants.append(_dhash_bits(np.ascontiguousarray(np.rot90(flipped, k))))
    return np.stack(variants)


def min_hamming_matrix(hashes: Sequence[np.ndarray]) -> np.ndarray:
    """(N, N) minimum Hamming distance between image i and any flip/rotation of image j."""
    identity = np.stack([h[0] for h in hashes]).astype(np.int32)          # (N, B)
    variants = np.stack(hashes).astype(np.int32)                           # (N, 8, B)
    n, v, b = variants.shape
    flat = variants.reshape(n * v, b)
    # Hamming distance on {0,1} vectors: |a| + |b| - 2 a.b
    dist = (identity.sum(1)[:, None] + flat.sum(1)[None, :] - 2 * identity @ flat.T).reshape(n, n, v).min(axis=2)
    return np.minimum(dist, dist.T)


def embedding_similarity_matrix(image_paths: Sequence[str], batch_size: int = 64) -> np.ndarray:
    """(N, N) cosine similarity of L2-normalized ImageNet ResNet-50 (timm) global features."""
    import timm
    import torch

    device = torch.device("mps" if torch.backends.mps.is_available() else "cuda" if torch.cuda.is_available() else "cpu")
    model = timm.create_model("resnet50", pretrained=True, num_classes=0).eval().to(device)
    mean = torch.tensor([0.485, 0.456, 0.406]).view(1, 3, 1, 1)
    std = torch.tensor([0.229, 0.224, 0.225]).view(1, 3, 1, 1)

    chunks = []
    with torch.no_grad():
        for start in range(0, len(image_paths), batch_size):
            batch = []
            for p in image_paths[start : start + batch_size]:
                img = cv2.imread(str(p))
                if img is None:
                    raise ValueError(f"Could not read {p}")
                img = cv2.cvtColor(cv2.resize(img, (224, 224)), cv2.COLOR_BGR2RGB)
                batch.append(torch.from_numpy(img).permute(2, 0, 1).float() / 255.0)
            x = (torch.stack(batch) - mean) / std
            chunks.append(torch.nn.functional.normalize(model(x.to(device)).cpu(), dim=1))
    emb = torch.cat(chunks).numpy()
    return emb @ emb.T


def similarity_adjacency(
    image_paths: Sequence[str],
    dhash_threshold: int = DHASH_THRESHOLD,
    embedding_threshold: float = EMBEDDING_THRESHOLD,
) -> np.ndarray:
    """(N, N) bool matrix: True where two images are copies or likely the same wound."""
    dist = min_hamming_matrix([dihedral_hashes(p) for p in image_paths])
    sim = embedding_similarity_matrix(image_paths)
    adj = (dist <= dhash_threshold) | (sim >= embedding_threshold)
    np.fill_diagonal(adj, False)
    return adj


def connected_groups(adj: np.ndarray) -> List[int]:
    """Union-find over an adjacency matrix; returns a dense group index per node."""
    parent = list(range(adj.shape[0]))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, j in np.argwhere(np.triu(adj, k=1)).tolist():
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    roots: Dict[int, int] = {}
    return [roots.setdefault(find(i), len(roots)) for i in range(adj.shape[0])]


def audit_manifest(manifest: Dict) -> Dict:
    """Flags val/test images that have a copy or same-wound neighbour in train."""
    records = [r for split in ("train", "val", "test") for r in manifest["splits"][split]]
    adj = similarity_adjacency([r["image_path"] for r in records])
    is_train = np.array([r["split"] == "train" for r in records])

    leaked: Dict[str, List[str]] = {"val": [], "test": []}
    for i, rec in enumerate(records):
        if rec["split"] in leaked and (adj[i] & is_train).any():
            leaked[rec["split"]].append(rec["id"])

    summary = {}
    for split in ("val", "test"):
        for source in sorted({r["source"] for r in manifest["splits"][split]}):
            total = sum(1 for r in manifest["splits"][split] if r["source"] == source)
            hit = sum(1 for r in manifest["splits"][split] if r["source"] == source and r["id"] in set(leaked[split]))
            summary.setdefault(split, {})[source] = {"total": total, "with_train_neighbour": hit}

    return {
        "dhash_threshold": DHASH_THRESHOLD,
        "embedding_threshold": EMBEDDING_THRESHOLD,
        "summary": summary,
        "leaked_ids": leaked,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit a dataset manifest for train/test near-duplicate leakage.")
    parser.add_argument("--manifest", type=Path, default=Path("dfu_dataset_manifest.json"))
    parser.add_argument("--output", type=Path, default=Path("models/split_leakage_audit.json"))
    args = parser.parse_args()

    with open(args.manifest) as f:
        manifest = json.load(f)
    audit = audit_manifest(manifest)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with open(args.output, "w") as f:
        json.dump(audit, f, indent=2)

    for split, by_source in audit["summary"].items():
        for source, s in by_source.items():
            print(f"  {split:4s} {source:8s} | {s['with_train_neighbour']:3d}/{s['total']:3d} have a train copy/same-wound neighbour")
    print(f"Saved audit to {args.output.resolve()}")


if __name__ == "__main__":
    main()

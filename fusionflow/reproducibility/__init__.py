"""Portable, content-addressed experiment evidence (manifest schema 1.0).

Manifests describe inputs and observed/declared outcomes, not a proof that a
model can be reproduced or is suitable for promotion. No networking or cache.
"""
from .manifest import (
    ManifestComparison,
    RunManifest,
    capture_external,
    compare_manifests,
    fingerprint_bytes,
    fingerprint_file,
    fingerprint_split,
)

__all__ = [
    "ManifestComparison", "RunManifest", "capture_external", "compare_manifests",
    "fingerprint_bytes", "fingerprint_file", "fingerprint_split",
]

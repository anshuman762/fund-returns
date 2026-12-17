"""Production returns engine (METRICS.md §0, §1, §2 and §4).

Deterministic pandas and NumPy only. Nothing here calls an AI model or imports from expert/ (CLAUDE.md).
"""

from engine.metrics import METRICS, METRICS_VERSION

__all__ = ["METRICS", "METRICS_VERSION"]

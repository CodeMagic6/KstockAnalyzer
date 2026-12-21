"""扫描层对外入口。"""

from .factors import Features, compute_features
from .phase import PHASE_LABELS, PhaseResult, classify_phase
from .regime import RegimeResult, classify
from .score import build_signal
from .universe import ProgressCallback, ScanReport, scan_market, scan_symbol

__all__ = [
    "PHASE_LABELS",
    "Features",
    "PhaseResult",
    "ProgressCallback",
    "RegimeResult",
    "ScanReport",
    "build_signal",
    "classify",
    "classify_phase",
    "compute_features",
    "scan_market",
    "scan_symbol",
]

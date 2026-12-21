"""扫描层对外入口。"""

from .factors import Features, compute_features
from .phase import PHASE_LABELS, PhaseResult, classify_phase
from .regime import RegimeResult, classify
from .score import build_signal
from .screener import FIELDS, ScreenerError, evaluate_expression
from .universe import ProgressCallback, ScanReport, scan_market, scan_symbol

__all__ = [
    "FIELDS",
    "PHASE_LABELS",
    "Features",
    "PhaseResult",
    "ProgressCallback",
    "RegimeResult",
    "ScanReport",
    "ScreenerError",
    "build_signal",
    "classify",
    "classify_phase",
    "compute_features",
    "evaluate_expression",
    "scan_market",
    "scan_symbol",
]

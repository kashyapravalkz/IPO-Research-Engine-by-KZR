"""Mainboard IPO Model Research Score engine (v1.0).

Import the engine explicitly to keep ``python -m ipo_engine.scoring_engine`` clean::

    from ipo_engine.scoring_engine import score_ipo, score_all_modes, verify_result
"""

from .config import BACKTEST_CONFIG, LOCKED_CONFIG, MODEL_VERSION, EngineConfig
from .models import EngineInput, Mode, ScoreResult, SnapshotType, Verdict

__all__ = ["BACKTEST_CONFIG", "LOCKED_CONFIG", "MODEL_VERSION", "EngineConfig", "EngineInput", "Mode",
           "ScoreResult", "SnapshotType", "Verdict"]

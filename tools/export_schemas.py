"""Export JSON Schemas for the engine contracts and example inputs.

    python tools/export_schemas.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ipo_engine.cases import CASES  # noqa: E402
from ipo_engine.models import EngineInput, ScoreResult  # noqa: E402
from ipo_engine.scoring_engine import score_ipo  # noqa: E402


def main() -> None:
    schemas = ROOT / "schemas"
    schemas.mkdir(exist_ok=True)
    (schemas / "engine_input.schema.json").write_text(json.dumps(EngineInput.model_json_schema(), indent=2))
    (schemas / "score_output.schema.json").write_text(json.dumps(ScoreResult.model_json_schema(), indent=2))
    examples = ROOT / "examples"
    examples.mkdir(exist_ok=True)
    for case in CASES:
        slug = case.name.lower().replace(" ", "_")
        (examples / f"{slug}_input.json").write_text(case.engine_input.model_dump_json(indent=2))
    sky = next(c for c in CASES if c.name.startswith("Skyways"))
    (examples / "skyways_air_output_DEFAULT.json").write_text(score_ipo(sky.engine_input).model_dump_json(indent=2))
    print("schemas + example inputs written")


if __name__ == "__main__":
    main()

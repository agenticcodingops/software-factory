"""The diff-scoped mutation gate. ../diff-mutation.py starts it, and ../diff-mutation.md documents it.

Everything here comes from the gate's own checkout. Load no module from the repository under test: this process must
have all its code in memory before a test of that repository runs.
"""

import importlib.util
from pathlib import Path

GATE = Path(__file__).resolve().parents[2]
RISK_MAP_CHECKER = GATE / "risk-map/risk_map.py"


class GateError(Exception):
    """The gate cannot judge the change, so the verdict is fail. The text is one line."""


def _risk_map_module():
    # Only for its globs, so that a pattern means the same in both files. The tiers come from its command line.
    spec = importlib.util.spec_from_file_location("diff_mutation_risk_map", RISK_MAP_CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


risk_map = _risk_map_module()

"""The guardrail rule set, one module per family of defect."""

from .context import CheckContext
from .correctness import check_correctness
from .cost import check_cost, estimate_scan
from .fanout import check_fanout
from .grounding import check_grounding
from .metrics import check_metric_contract
from .policy import check_policy

# Order matters only for readability of the report; every check always runs.
# Grounding runs first: everything downstream reads names it proves exist.
ALL_CHECKS = (
    ("grounding", check_grounding),
    ("policy", check_policy),
    ("fanout", check_fanout),
    ("metric", check_metric_contract),
    ("cost", check_cost),
    ("correctness", check_correctness),
)

CHECK_NAMES = tuple(name for name, _ in ALL_CHECKS)

__all__ = [
    "ALL_CHECKS",
    "CHECK_NAMES",
    "CheckContext",
    "check_correctness",
    "check_cost",
    "check_fanout",
    "check_grounding",
    "check_metric_contract",
    "check_policy",
    "estimate_scan",
]

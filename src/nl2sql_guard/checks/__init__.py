"""The guardrail rule set, one module per family of defect."""

from .context import CheckContext
from .correctness import check_correctness
from .cost import check_cost, estimate_scan
from .fanout import check_fanout
from .metrics import check_metric_contract
from .policy import check_policy

# Order matters only for readability of the report; every check always runs.
ALL_CHECKS = (
    ("policy", check_policy),
    ("fanout", check_fanout),
    ("metric", check_metric_contract),
    ("cost", check_cost),
    ("correctness", check_correctness),
)

__all__ = [
    "ALL_CHECKS",
    "CheckContext",
    "check_correctness",
    "check_cost",
    "check_fanout",
    "check_metric_contract",
    "check_policy",
    "estimate_scan",
]

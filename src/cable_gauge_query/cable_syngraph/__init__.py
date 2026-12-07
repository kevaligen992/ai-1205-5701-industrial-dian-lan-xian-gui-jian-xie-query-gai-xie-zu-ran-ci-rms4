"""M3: Cycle-checked cable synonym DAG and canonical rewrite tree builder."""

from .contracts import RewriteBranch, RewriteTree, SynonymRule
from .service import SynonymGraphService

__all__ = [
    "RewriteBranch",
    "RewriteTree",
    "SynonymGraphService",
    "SynonymRule",
]

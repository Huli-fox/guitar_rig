"""Stages of the per-frame arm and guitar solve. The public entry points live in core.solver."""

import math

from ..jobs import JobError

TOLERANCE_M = 1e-4
TOLERANCE_ANGLE = math.radians(0.05)


class SolveError(JobError):
    """The scene is not ready to solve."""

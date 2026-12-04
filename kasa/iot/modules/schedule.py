"""Schedule module implementation."""

from .rulemodule import RuleModule


class Schedule(RuleModule):
    """Implements the scheduling interface."""

    MINIMUM_UPDATE_INTERVAL_SECS = 60

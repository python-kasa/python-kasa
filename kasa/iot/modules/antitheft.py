"""Implementation of the antitheft module."""

from .rulemodule import RuleModule


class Antitheft(RuleModule):
    """Implementation of the antitheft module.

    This shares the functionality among other rule-based modules.
    """

    MINIMUM_UPDATE_INTERVAL_SECS = 60

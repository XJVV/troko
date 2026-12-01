"""Expected failures: their message is safe to show to the model and to the user."""


class UserFacingError(Exception):
    """An expected, explainable failure (denied path, missing plan, unknown app...)."""


class PolicyError(UserFacingError):
    """The request was denied by the permission policy."""


class PlanError(UserFacingError):
    """A plan is missing, expired, already used or no longer valid."""

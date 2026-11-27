"""Domain errors returned as JSON by the API."""


class KilnError(Exception):
    def __init__(self, code: str, status: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.message = message


class UnknownIdentifier(Exception):
    """Stripe has not accepted the meter event this adjustment cancels yet."""


class AdjustmentExpired(Exception):
    """Stripe only cancels a meter event within 24 hours of receiving it."""

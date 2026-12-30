"""Sanitized failures safe to return to a control client."""


class ControlError(Exception):
    """Fixed public failures, never raw runtime output or submitted secrets."""

    MESSAGES = {
        "denied": "Access denied.",
        "invalid": "Invalid control request.",
        "conflict": "The resource is busy or already registered.",
        "unavailable": "Control state is unavailable.",
        "invalid_request": "Invalid control request.",
        "forbidden": "Access denied.",
        "unsupported": "This control operation is unavailable.",
        "output_limit": "The control output limit was reached.",
        "runtime_unavailable": "The Docker operation could not be completed.",
        "runtime_failed": "The server operation failed.",
        "identity_mismatch": "Container identity changed; ask the owner to review it.",
    }

    def __init__(self, code="denied", message=None):
        self.code = code if code in self.MESSAGES else "unavailable"
        self.message = self.MESSAGES[self.code]
        super().__init__(self.message)

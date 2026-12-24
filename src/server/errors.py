"""Shared server exception types."""


class ServerError(Exception):
    """An Exception thrown when there is an error with the server.

    ``hint`` is an optional next step the CLI prints after the error line.
    """

    def __init__(self, *args, hint=None):
        super().__init__(*args)
        self.hint = hint

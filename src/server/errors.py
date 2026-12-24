"""Shared server exception types."""

from utils.settings import ConfigError


class ServerError(Exception):
    """An Exception thrown when there is an error with the server.

    ``hint`` is an optional next step the CLI prints after the error line.
    """

    def __init__(self, *args, hint=None):
        super().__init__(*args)
        self.hint = hint


class CrontabError(ConfigError):
    """The user's crontab can't be used; an environment problem, not a server one."""

    def __init__(self, name, error, running=False):
        why = " ".join(str(error).split()).rstrip(".")
        message = "Can't activate {}: {}".format(name, why)
        if running:
            message += ". The server is running but won't restart automatically."
        hint = "Hint: Install cron or allow your user to use crontab, then try again."
        super().__init__("crontab", message, hint)

    def __str__(self):
        return self.reason

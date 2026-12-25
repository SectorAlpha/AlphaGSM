"""Shared server exception types."""

import os

from utils.settings import ConfigError


class ServerError(Exception):
    """An Exception thrown when there is an error with the server.

    ``hint`` is an optional next step the CLI prints after the error line.
    """

    def __init__(self, *args, hint=None):
        super().__init__(*args)
        self.hint = hint


def _on_windows():
    return os.name == "nt"


class CrontabError(ConfigError):
    """The user's crontab can't be used; an environment problem, not a server one."""

    def __init__(self, name, error, running=False, action="activate"):
        why = " ".join(str(error).split()).rstrip(".")
        message = "Can't {} {}: {}".format(action, name, why)
        if running:
            message += ". The server is running but won't restart automatically."
        if _on_windows():
            hint = ("Hint: {} isn't supported on Windows; use Task Scheduler to start the "
                    "server at boot, or start it manually.".format(action))
        else:
            hint = "Hint: Install cron or allow your user to use crontab, then try again."
        super().__init__("crontab", message, hint)

    def __str__(self):
        return self.reason

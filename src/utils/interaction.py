"""Guards for code that is about to ask the operator a question.

Scripts and AlphaGSM Desktop run the CLI without a terminal, where ``input()``
either blocks or fails, so callers check here first and fail with a next step.
"""

import sys

from server.errors import ServerError

SETUP_HINT = "Re-run setup with -n/--noask to use arguments and defaults, or run it in a terminal"


def stdin_is_tty():
    """Return True only when stdin is an open terminal that can answer a prompt."""

    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (ValueError, OSError):  # closed or broken stream
        return False


def require_tty(action, *, reason="needs confirmation", hint="Re-run with --yes"):
    """Raise ServerError unless stdin is a terminal that can answer a prompt."""

    if not stdin_is_tty():
        raise ServerError("{} {}".format(action, reason), hint=hint)


def require_setup_input(field, *, hint=SETUP_HINT):
    """Raise ServerError naming *field* if setup cannot prompt for it."""

    require_tty("Setup", reason="needs a value for {}: stdin is not a terminal".format(field), hint=hint)

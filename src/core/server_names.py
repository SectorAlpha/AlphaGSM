"""Names reserved by ordinary top-level server dispatch and interactive setup."""

from server import Server

RESERVED_SERVER_NAMES = frozenset(
    (
        "help",
        "create",
        "up",
        "down",
        "shell",
        "logs",
        "compose",
        "ps",
        "self-update",
        "steam-auth",
        "agent",
    )
    + Server.default_commands
)


def valid_local_name(name):
    """Accept a single local server name with no directory or drive component."""
    return (
        bool(name)
        and name not in (".", "..")
        and not name.startswith("-")
        and not any(char in name for char in "/\\:")
        and not any(ord(char) < 32 or ord(char) == 127 for char in name)
    )

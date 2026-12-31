"""Make CLI output reach pipe-reading callers as it is written.

Kept free of other imports so the launcher can use it before any command is dispatched.
"""

import sys


def configure_output_streams():
    """Line-buffer stdout and stderr, skipping streams that cannot be reconfigured."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(line_buffering=True)

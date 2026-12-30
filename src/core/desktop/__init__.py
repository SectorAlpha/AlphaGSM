"""Versioned operations for AlphaGSM Desktop, shared by source and frozen CLI."""

import contextlib
import io
import json
from pathlib import Path
import sys


OPERATIONS = ("catalog", "connection", "first-start", "game-requirements",
              "mod-state", "module-commands", "settings", "installation-folder")


def dispatch(arguments):
    """Return None for ordinary server commands on a server named desktop."""
    if not arguments:
        return None
    operation, *args = arguments
    if operation == "capabilities":
        if args:
            return 2
        from core.version import get_version
        print(json.dumps({"protocolVersion": 1, "alphaGsmVersion": get_version(), "operations": OPERATIONS}))
        return 0
    if operation not in OPERATIONS:
        return None
    try:
        if operation == "installation-folder":
            from .installation_folder import main
            return main(args)
        if operation == "first-start":
            from .first_start import main
            return main(args)
        if operation == "module-commands" and args[:1] == ["stream"]:
            return _server_operation(operation, args)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            if operation == "catalog" and not args:
                from .catalog import describe_catalog
                payload = describe_catalog()
            elif operation == "game-requirements" and len(args) == 1:
                from .requirements import inspect
                payload = inspect(args[0])
            elif operation in ("mod-state", "module-commands", "settings", "connection"):
                payload = _server_operation(operation, args)
            else:
                return 2
        print(json.dumps(payload))
        return 0
    except Exception:
        # Exceptions from a module can contain operator configuration or credentials.
        print(f"AlphaGSM Desktop {operation} failed.", file=sys.stderr)
        return 1


def _server_operation(operation, args):
    from core import program
    from core.server_names import valid_local_name
    from server.server import DATAPATH
    from utils.state_io import state_lock
    from . import connection, mod_state, module_commands, settings

    if operation == "connection" and len(args) != 1:
        raise ValueError("Connection requires one server name")
    server_id = args[0] if operation in ("connection", "mod-state") else args[1]
    if not valid_local_name(server_id):
        raise ValueError("Invalid local server name")
    program.PATH = sys.executable if getattr(sys, "frozen", False) else str(Path(sys.argv[0]).resolve())
    # Loading an old definition can migrate it. Hold the same lock as the CLI
    # before loading for both read and write commands.
    with state_lock(Path(DATAPATH) / (server_id + ".json")):
        if operation == "connection":
            return connection.inspect(server_id)
        handlers = {"mod-state": mod_state.main, "module-commands": module_commands.main, "settings": settings.main}
        return handlers[operation](args)

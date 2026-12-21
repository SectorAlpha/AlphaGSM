"""Create and set up a server in a guarded, persisted installation directory.

This operation runs inside the frozen or source CLI. It never imports an
operator-provided source tree or launches another copy of the executable.
"""

import contextlib
import io
import json
import os
from pathlib import Path
import re
import sys


class InstallationFolderError(RuntimeError):
    """An operator-facing error containing only application-owned text."""


def _validate_directory(folder, *, new=False):
    if not isinstance(folder, str) or not folder.strip() or len(folder) > 4096 or any(ord(char) < 32 or ord(char) == 127 for char in folder):
        raise InstallationFolderError("Choose a single-line absolute installation folder.")
    path = Path(folder)
    if not path.is_absolute() or ".." in path.parts:
        raise InstallationFolderError("Choose an absolute server folder without parent-directory components.")
    resolved = path.resolve()
    if resolved == Path(resolved.anchor):
        raise InstallationFolderError("Choose a server folder below a filesystem root.")
    if path.exists() and not path.is_dir():
        raise InstallationFolderError("The installation location must be a directory.")
    if new and path.exists() and any(path.iterdir()):
        raise InstallationFolderError("Choose an empty folder for a new server.")
    parent = path
    while not parent.exists():
        parent = parent.parent
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        raise InstallationFolderError("The installation folder's existing parent must be writable.")
    return str(resolved)


def _preflight_directory(folder, *, new=False):
    from server import runtime
    folder = _validate_directory(folder, new=new)
    try:
        runtime.validate_mount_path_identity([{"source": folder, "target": "/srv/server", "mode": "rw"}])
    except Exception:
        raise InstallationFolderError("This installation folder is unavailable to the selected runtime.") from None
    return folder


def _persist_directory(server_id, module_id, folder):
    from server.server import MODULE_CATALOG, Server
    # Module notices and old definition migrations are not job output.
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        server = Server(server_id)
    if MODULE_CATALOG.resolve(server.data.get("module")) != MODULE_CATALOG.resolve(module_id):
        raise InstallationFolderError("The selected game changed. Check its setup choices again.")
    current = server.data.get("dir")
    same = bool(current) and Path(current).resolve() == Path(folder).resolve()
    if current and not same:
        previous = Path(current)
        if previous.exists() and (not previous.is_dir() or any(previous.iterdir())):
            raise InstallationFolderError("This server already has installed files. Its installation folder cannot be changed.")
    folder = _preflight_directory(folder, new=not same)
    server.data["dir"] = folder
    server.data.save()


def _guarded_setup(core_main, binary, server_id, folder, setup_args):
    from server import server as server_module
    original_setup = server_module.Server.setup

    def setup_with_guard(server, *args, **kwargs):
        original_configure = server.module.configure

        def configure_with_guard(instance, *configure_args, **configure_kwargs):
            try:
                return original_configure(instance, *configure_args, **configure_kwargs)
            finally:
                effective = instance.data.get("dir")
                try:
                    same = bool(effective) and Path(effective).resolve() == Path(folder).resolve()
                except (OSError, RuntimeError, TypeError, ValueError):
                    same = False
                if not same:
                    # Configure hooks can save before returning or raising. Keep
                    # their other settings, but never leave a rejected folder.
                    instance.data["dir"] = folder
                    instance.data.save()
                    raise InstallationFolderError("The game changed the chosen installation folder. Setup stopped before installing files.")

        server.module.configure = configure_with_guard
        try:
            return original_setup(server, *args, **kwargs)
        finally:
            server.module.configure = original_configure

    server_module.Server.setup = setup_with_guard
    try:
        return int(core_main(binary, [server_id, "setup", *setup_args]))
    finally:
        server_module.Server.setup = original_setup


def _request(argv):
    if len(argv) != 5:
        raise InstallationFolderError("Unsupported installation folder request.")
    mode, server_id, module_id, folder, raw_setup_args = argv
    from core.server_names import RESERVED_SERVER_NAMES
    valid_id = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    reserved = {name.lower() for name in RESERVED_SERVER_NAMES} | {"all", "version", "setup", "create"}
    invalid_name = (not valid_id.fullmatch(server_id) or server_id.isdigit()
                    or server_id.lower() in reserved or server_id.lower().endswith(".secrets"))
    if mode not in ("create", "setup") or invalid_name or not valid_id.fullmatch(module_id):
        raise InstallationFolderError("Choose a registered server or a valid new instance ID.")
    setup_args = json.loads(raw_setup_args)
    if setup_args is not None and (not isinstance(setup_args, list) or len(setup_args) > 64
                                  or not all(isinstance(value, str) and len(value) <= 4096
                                             and not any(ord(char) < 32 or ord(char) == 127 for char in value)
                                             for value in setup_args)):
        raise InstallationFolderError("Unsupported server setup arguments.")
    if mode == "setup" and setup_args is None:
        raise InstallationFolderError("Server setup arguments are required.")
    return mode, server_id, module_id, folder, setup_args


def main(argv):
    """Stream native CLI progress and return its exit status with safe errors."""
    try:
        mode, server_id, module_id, folder, setup_args = _request(argv)
        # Load the dispatcher with real streams: it binds stdout/stderr at import.
        from core.main import main as core_main
        from core import program
        from server.server import DATAPATH
        from utils.state_io import state_lock
        program.PATH = sys.executable if getattr(sys, "frozen", False) else str(Path(sys.argv[0]).resolve())
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(line_buffering=True)
        folder = _preflight_directory(folder, new=mode == "create")
        definition = Path(DATAPATH) / (server_id + ".json")
        with state_lock(definition):
            if mode == "create":
                if os.path.lexists(definition) or os.path.lexists(Path(DATAPATH) / (server_id + ".secrets.json")):
                    raise InstallationFolderError("This server is already registered. Open it to continue setup.")
                result = core_main(program.PATH, [server_id, "create", module_id])
                if result:
                    return int(result)
            elif not definition.is_file():
                raise InstallationFolderError("This server is no longer registered. Refresh your library.")
            _persist_directory(server_id, module_id, folder)
            if setup_args is not None:
                return _guarded_setup(core_main, program.PATH, server_id, folder, setup_args)
        return 0
    except InstallationFolderError as error:
        print(str(error), file=sys.stderr, flush=True)
    except Exception:
        print("The installation folder operation failed. Check the runtime and folder permissions.", file=sys.stderr, flush=True)
    return 1

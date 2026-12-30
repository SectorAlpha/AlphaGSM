"""Fixed first-world inspection and creation; no arbitrary settings or commands."""
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import sys
import re
import time
import stat
from types import SimpleNamespace

TERRARIA_MODULES = frozenset(("terraria.vanilla", "terraria.tshock", "terraria.tmodloader"))
WORLD_NAME_MAX_LENGTH = 80
WORLD_SIZE_LABELS = {1: "Small", 2: "Medium", 3: "Large"}
WORLD_PHASES = frozenset(("reading-world-options", "loading-server-tools", "locating-server-tools",
                         "preparing-world-settings", "starting-game-server", "waiting-for-world", "saving-world"))


def failure_category(error):
    # Fixed categories only: exception messages and arbitrary exception class
    # names can contain operator data or credentials.
    for kind, category in ((json.JSONDecodeError, "invalid-json"),
                           (ModuleNotFoundError, "missing-python-module"),
                           (ImportError, "python-import"),
                           (PermissionError, "file-access"),
                           (FileNotFoundError, "missing-file"),
                           (TimeoutError, "timeout"),
                           (ValueError, "invalid-world-state"),
                           (OSError, "os-error")):
        if isinstance(error, kind):
            return category
    return "unexpected-error"


def validate_options(values):
    if not isinstance(values, dict) or set(values) != {"worldName", "worldSize"}:
        raise ValueError("Choose a world name and size")
    name, size = values["worldName"], values["worldSize"]
    if not isinstance(name, str) or not name.strip() or len(name) > WORLD_NAME_MAX_LENGTH or any(ord(char) < 32 or 127 <= ord(char) < 160 for char in name):
        raise ValueError("Choose a single-line world name up to 80 characters")
    if not isinstance(size, int) or isinstance(size, bool) or size not in WORLD_SIZE_LABELS:
        raise ValueError("Choose Small, Medium or Large")
    return name.strip(), size


def module_info(module_id):
    from server.module_catalog import load_default_module_catalog
    catalog = load_default_module_catalog()
    canonical = catalog.resolve(module_id)
    if canonical not in catalog.canonical_modules:
        raise ValueError("Choose a registered game module")
    module = importlib.import_module("gamemodules." + canonical)
    spec = getattr(module, "command_args", {}).get("start")
    supported = bool(spec and any(
        option.keyword == "autocreate" and "autocreate" in option.longforms
        and option.argument is None and option.value is True
        for option in spec.options
    ))
    return canonical, module, supported


def supports_world_creation(module_id):
    return module_info(module_id)[2]


class LegacyWorldError(ValueError):
    """A previous release stored this configured world beside the executable."""


def entry_exists(path):
    """Return false only for a missing entry, including dangling links as present."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def world_path(data):
    directory, world = data.get("dir"), data.get("world")
    if not isinstance(directory, str) or not os.path.isabs(directory) or not os.path.isdir(directory):
        raise ValueError("Install the game server before creating its world")
    if not isinstance(world, str) or not world.lower().endswith(".wld") or any(char in world for char in ("/", "\\", ":")):
        raise ValueError("The configured world path could not be verified")
    worlds = Path(directory) / "Worlds"
    if entry_exists(worlds) and (worlds.is_symlink() or not worlds.is_dir()):
        raise ValueError("The configured world folder could not be verified")
    expected = worlds / world
    executable = data.get("exe_name")
    if not entry_exists(expected) and isinstance(executable, str):
        relative = Path(executable)
        if not relative.is_absolute() and ".." not in relative.parts and ":" not in executable:
            legacy = Path(directory) / relative.parent / "Worlds" / world
            if legacy != expected and entry_exists(legacy):
                raise LegacyWorldError("An existing executable-relative world needs its location reviewed before creating another world")
    return expected


def inspect_definition(server_id, data):
    """Use a read-only definition snapshot and the same module/rules as creation."""
    from server.runtime import get_runtime

    canonical, module, supported = module_info(data["module"])
    supported = supported and canonical in TERRARIA_MODULES
    report = {
        "serverId": server_id, "moduleId": canonical, "canCreateWorld": False, "worldState": "unknown",
        "message": "Use Start to open this server. Guided first-world creation is unavailable.",
        "worldName": None, "worldSize": None, "legacyWorldDetected": False,
        "options": {"worldNameMaxLength": WORLD_NAME_MAX_LENGTH, "worldSizes": [
            {"value": size, "label": label} for size, label in WORLD_SIZE_LABELS.items()] if supported else []},
        "nativePrerequisiteIds": list(getattr(module, "native_prerequisite_ids", ())),
    }
    if not supported:
        return report
    name = data.get("worldname")
    if isinstance(name, str):
        try:
            report["worldName"], _ = validate_options({"worldName": name, "worldSize": 1})
        except ValueError:
            pass
    size = data.get("worldsize")
    if isinstance(size, (int, str)) and str(size) in {str(value) for value in WORLD_SIZE_LABELS}:
        report["worldSize"] = int(size)
    try:
        path = world_path(data)
        if entry_exists(path):
            report.update(worldState="present", message="This world already exists. Use Start to open it.")
            return report
    except LegacyWorldError:
        report.update(legacyWorldDetected=True, message="An existing world beside the game executable needs its location reviewed.")
        return report
    except (ValueError, OSError):
        return report
    # Constructing an ordinary Server can migrate aliases and secrets on disk.
    # Runtime selection/inspection needs only the module, name and snapshot.
    server = SimpleNamespace(name=server_id, data=data, module=module)
    try:
        running = get_runtime(server).inspect_running(server)
    except Exception:
        report["message"] = "The game server's current runtime could not be checked."
        return report
    if running is False:
        report.update(canCreateWorld=True, worldState="missing",
                      message="Create this server's first world, then start it. Existing worlds are preserved.")
    elif running is True:
        report["message"] = "Stop the server before creating its first world."
    return report


def inspect_server(server_id):
    from core.server_names import valid_local_name
    from server.server import DATAPATH

    if not valid_local_name(server_id):
        raise ValueError("Invalid local server name")
    path = Path(DATAPATH) / (server_id + ".json")
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Invalid server definition")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Invalid server definition")
        raw = stream.read(1048577)
    if len(raw) > 1048576:
        raise ValueError("Invalid server definition")
    return inspect_definition(server_id, json.loads(raw))


class WorldReadiness:
    """Follow only newly emitted, bounded lines from the started runtime."""
    def __init__(self, baseline, port):
        self.previous = str(baseline)[-65536:].splitlines()[-200:]
        self.port = int(port)
        self.listening = False
        self.ready = False

    def observe(self, contents):
        current = str(contents)[-65536:].splitlines()[-200:]
        overlap = 0
        for count in range(min(len(self.previous),len(current)),0,-1):
            if self.previous[-count:] == current[:count]:
                overlap = count
                break
        additions = current[overlap:]
        self.previous = current
        for line in additions:
            if re.fullmatch(r"\s*Listening on port " + str(self.port) + r"\s*",line):
                self.listening = True
            elif self.listening and re.fullmatch(r"\s*:?\s*Server started\s*",line):
                self.ready = True


def recent_runtime_logs(runtime, server):
    # Never relay game output, which can contain operator data or chat, into
    # a setup job. Inspect at most200 recent lines and keep only64KiB locally.
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            return str(runtime.read_logs(server, lines=200))[-65536:]
        except Exception:
            return ""


def run_world(server_id, values, *, report_phase=lambda _phase: None):
    report_phase("reading-world-options")
    name, size = validate_options(values)
    report_phase("loading-server-tools")
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        from server.server import DATAPATH, Server
        from server.runtime import get_runtime
        from utils.state_io import state_lock
        from core import program
        from core.server_names import valid_local_name
    if not valid_local_name(server_id):
        raise ValueError("Invalid local server name")
    report_phase("locating-server-tools")
    program.PATH = sys.executable if getattr(sys, "frozen", False) else str(Path(sys.argv[0]).resolve())
    # The operation is mutating and explicitly approved by the Create button.
    # Use the CLI's paired main/secrets transaction and never serialize a whole
    # definition ourselves or print any of its values.
    report_phase("preparing-world-settings")
    print("Preparing world settings", flush=True)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        with state_lock(os.path.join(DATAPATH, server_id + ".json")):
            server = Server(server_id)
            canonical, module, supported = module_info(str(server.data.get("module", "")))
            if not supported or canonical not in TERRARIA_MODULES:
                raise ValueError("This game does not support guided Terraria world creation")
            path = world_path(server.data)
            if entry_exists(path):
                raise ValueError("This world already exists. Use Start to open it")
            runtime = get_runtime(server)
            if runtime.inspect_running(server) is not False:
                raise ValueError("Stop the server before creating its first world")
            checked_name = module.checkvalue(server, ("worldname",), name)
            checked_size = module.checkvalue(server, ("worldsize",), str(size))
            with server.data.transaction():
                # Recheck the current definition after acquiring its state lock.
                path = world_path(server.data)
                if entry_exists(path):
                    raise ValueError("This world already exists. Use Start to open it")
                server.data["worldname"] = checked_name
                server.data["worldsize"] = checked_size
            port = int(server.data.get("port", 0))
            if not 1 <= port <= 65535:
                raise ValueError("The selected game port could not be verified")
            readiness = WorldReadiness(recent_runtime_logs(runtime, server), port)
            report_phase("starting-game-server")
            server.run_command("start", autocreate=True)
    report_phase("waiting-for-world")
    print("Creating your world. Larger worlds can take several minutes.", flush=True)
    deadline = time.monotonic() + 300
    save_requested = False
    while time.monotonic() < deadline:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            running = runtime.is_running(server)
        if not running:
            raise ValueError("The game stopped before its world was ready")
        readiness.observe(recent_runtime_logs(runtime, server))
        if readiness.ready and not save_requested:
            # Current vanilla Terraria can start a freshly generated world
            # without saving it. Queue exactly one supported, fixed console
            # command after this runtime reports its selected game listener.
            print("Saving your first world", flush=True)
            report_phase("saving-world")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                runtime.send_input(server, "save\n")
            save_requested = True
            print("Verifying saved world", flush=True)
        if save_requested and path.is_file() and path.stat().st_size > 0:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                still_running = runtime.is_running(server)
            if not still_running:
                raise ValueError("The game stopped before its world was saved")
            print("World saved and server started.", flush=True)
            return
        time.sleep(1)
    raise ValueError("World generation is still unverified. Check server logs before retrying")


def main(arguments):
    phase = "reading-world-options"
    def report_phase(value):
        nonlocal phase
        phase = value if value in WORLD_PHASES else "unknown"
    try:
        if len(arguments) == 6 and arguments[0] == "run":
            _, _, system_config, user_config, server_id, options_json = arguments
            # A standalone executable can use built-in defaults when its
            # adjacent config is absent. An empty argument inherits that policy.
            if system_config:
                os.environ["ALPHAGSM_CONFIG_LOCATION"] = system_config
            os.environ["ALPHAGSM_USERCONFIG_LOCATION"] = user_config
            run_world(server_id, json.loads(options_json), report_phase=report_phase)
        elif len(arguments) == 2 and arguments[0] == "inspect":
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                report = inspect_server(arguments[1])
            sys.stdout.write(json.dumps(report))
        elif len(arguments) == 1:
            phase = "loading-server-tools"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                canonical, module, supported = module_info(arguments[0])
            sys.stdout.write(json.dumps({"moduleId": canonical, "supportsAutocreate": supported, "worldSettingsSupported": supported and canonical in TERRARIA_MODULES}))
        else:
            return 2
        return 0
    except Exception as error:
        # Runtime exceptions can contain configuration or credentials.
        sys.stderr.write(f"World setup did not finish [{phase}; {failure_category(error)}]. Check the server logs and its current world before retrying.\n")
        return 1

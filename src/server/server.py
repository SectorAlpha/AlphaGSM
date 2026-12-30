"""The core server class and the related ServerError exception

We also define in here the constants that specify the path where server data stores are saved
(DATAPATH) and what package game server modules are searched for in (SERVERMODULEPACKAGE).

For details of how to write a game server module see the gamemodules module in this package.
"""

# pylint: disable=too-many-lines

import inspect
import re
import json
import os
import subprocess as sp
import contextlib
import copy
from . import data
from .module_catalog import load_default_module_catalog
from . import port_manager
from . import runtime as runtime_module
from . import diagnostics as diagnostics_module
from . import worlds as worlds_module
from . import assets as assets_module
from .modsupport import workshop_downloads
from .settable_keys import KeyResolutionError, resolve_requested_key
from .settable_keys import get_effective_aliases
from .errors import CrontabError, ServerError
from .module_contract import validate_module_contract
from importlib import import_module
import screen
import time
import crontab
from types import SimpleNamespace
from utils.cmdparse.cmdspec import CmdSpec, ArgSpec, OptSpec
from utils.settings import settings
from utils.state_io import make_state_dirs
from collections.abc import Mapping as MappingABC

__all__ = ["Server", "ServerError"]

_CRON_SAFE_NAME = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]*")

DATAPATH = os.path.expanduser(
    settings.user.getsection("server").get(
        "datapath",
        os.path.join(
            settings.user.getsection("core").get("alphagsm_path", "~/.alphagsm"), "conf"
        ),
    )
)
SERVERMODULEPACKAGE = settings.system.getsection("server").get(
    "servermodulespackage", "gamemodules."
)
_DISABLED_SERVERS_PATH = os.path.join(
    runtime_module.REPO_ROOT,
    "disabled_servers.conf",
)
_ENABLED_BYO_SERVERS_PATH = os.path.join(
    runtime_module.REPO_ROOT,
    "enabled_byo_servers.conf",
)
_ENABLED_AUTH_SERVERS_PATH = os.path.join(
    runtime_module.REPO_ROOT,
    "enabled_auth_servers.conf",
)
MODULE_CATALOG = load_default_module_catalog()
# Commands that work on a server that was created but not set up yet. stop, kill, send
# and deactivate act on a running server and don't need setup to do it; "mod" and "map"
# only edit the desired content lists and "workshop list" only shows what was staged,
# except for the actions in SETUP_REQUIRED_ACTIONS, which change the installed files.
SETUP_EXEMPT_COMMANDS = frozenset(
    ("setup", "set", "dump", "status", "doctor", "help", "assets", "create", "mod", "map",
     "workshop", "stop", "kill", "send", "deactivate")
)
SETUP_REQUIRED_ACTIONS = {
    "mod": frozenset(("apply", "cleanup")),
    "map": frozenset(("apply",)),
    "workshop": frozenset(("download",)),
}
_ENABLED_BYO_CATEGORY_DESCRIPTIONS = {
    "assets": "operator-supplied files or installed game content",
    "auth": "authenticated install access, entitlement, or account credentials",
    "config": "operator-supplied config, tokens, credentials, or staged data",
    "url": "a direct download URL or staged artifact override",
    "export": "client-exported files from an owned game install",
    "service": "an external local service dependency",
    "mixed": "operator-managed prerequisites",
}
_ENABLED_AUTH_CATEGORY_DESCRIPTIONS = {
    "provider-auth": "provider-managed credentials or account authentication",
    "provider-token": "provider-issued runtime token",
    "provider-license": "provider-issued license or entitlement",
    "provider-provisioning": "provider-managed setup or provisioning flow",
    "mixed": "provider-managed prerequisites",
}


def _load_status_reason_file(path):
    """Load a tab-separated module->reason mapping file.

    Returns a dict mapping module name to reason string.
    """
    rows = {}
    if not os.path.isfile(path):
        return rows
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t", 1)
            module_name = parts[0].strip()
            reason = parts[1].strip() if len(parts) > 1 else "No reason given"
            rows[module_name] = reason
    return rows


def _load_disabled_servers():
    """Load the disabled servers list from disabled_servers.conf."""

    return _load_status_reason_file(_DISABLED_SERVERS_PATH)


def _load_typed_supported_status_file(path, *, default_category="mixed"):
    """Load a typed supported-status file."""
    rows = {}
    if not os.path.isfile(path):
        return rows

    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            module_name = parts[0].strip()
            if len(parts) >= 3:
                category = parts[1].strip() or default_category
                reason = "\t".join(parts[2:]).strip() or "No reason given"
            elif len(parts) == 2:
                category = default_category
                reason = parts[1].strip() or "No reason given"
            else:
                category = default_category
                reason = "No reason given"
            rows[module_name] = {"category": category, "reason": reason}
    return rows


def _load_enabled_byo_servers():
    """Load the BYO-enabled servers list from enabled_byo_servers.conf."""

    return _load_typed_supported_status_file(
        _ENABLED_BYO_SERVERS_PATH,
        default_category="mixed",
    )


def _load_enabled_auth_servers():
    """Load the AUTH-enabled servers list from enabled_auth_servers.conf."""

    return _load_typed_supported_status_file(
        _ENABLED_AUTH_SERVERS_PATH,
        default_category="mixed",
    )


def _normalize_supported_entry(entry, *, default_category="mixed"):
    """Return a normalized supported-status metadata mapping."""

    if isinstance(entry, MappingABC):
        category = str(entry.get("category", default_category)).strip() or default_category
        reason = str(entry.get("reason", "No reason given")).strip() or "No reason given"
        return {"category": category, "reason": reason}
    return {"category": default_category, "reason": str(entry).strip() or "No reason given"}


def _normalize_enabled_byo_entry(entry):
    """Return a normalized BYO metadata mapping."""

    return _normalize_supported_entry(entry, default_category="mixed")


def _format_enabled_byo_notice(module_name, entry):
    """Return the standard create-time notice for ENABLED (BYO) modules."""

    metadata = _normalize_enabled_byo_entry(entry)
    category = metadata["category"]
    reason = metadata["reason"]
    category_description = _ENABLED_BYO_CATEGORY_DESCRIPTIONS.get(
        category,
        _ENABLED_BYO_CATEGORY_DESCRIPTIONS["mixed"],
    )
    return (
        "ENABLED (BYO): Server module '{}' is supported, but still requires "
        "{} before setup/start can fully succeed.\nWhat to provide: {}"
    ).format(module_name, category_description, reason)


def _format_enabled_auth_notice(module_name, entry):
    """Return the standard create-time notice for ENABLED (AUTH) modules."""

    metadata = _normalize_supported_entry(entry, default_category="mixed")
    category = metadata["category"]
    reason = metadata["reason"]
    category_description = _ENABLED_AUTH_CATEGORY_DESCRIPTIONS.get(
        category,
        _ENABLED_AUTH_CATEGORY_DESCRIPTIONS["mixed"],
    )
    return (
        "ENABLED (AUTH): Server module '{}' is supported, but still requires "
        "{} before setup/start can fully succeed.\nWhat to provide: {}"
    ).format(module_name, category_description, reason)


def _get_a2s_wake_hook(module):
    """Return an optional hook that wakes a hibernating A2S server."""

    return _get_module_hook(module, "wake_a2s_query")


def _a2s_request_kwargs(wake_hook):
    """Return A2S timeout kwargs, extending timeouts for hibernating servers."""

    if wake_hook is None:
        return {}
    return {"timeout": 15.0, "phase2_timeout": 120.0}


def _get_hibernating_console_info_hook(module):
    """Return an optional hook that provides console-derived info when idle."""

    return _get_module_hook(module, "get_hibernating_console_info")


def _iter_http_query_hosts(preferred_host):
    """Yield HTTP query host candidates, preferring the module-specified host."""

    seen = set()
    preferred_host = str(preferred_host)
    candidates = [preferred_host]
    if preferred_host == "127.0.0.1":
        candidates.append("localhost")
        candidates.append("::1")
    elif preferred_host == "localhost":
        candidates.append("127.0.0.1")
        candidates.append("::1")
    elif preferred_host == "::1":
        candidates.append("localhost")
        candidates.append("127.0.0.1")

    if preferred_host in ("127.0.0.1", "localhost"):
        try:
            from utils.valve_server import detect_query_host

            candidates.append(detect_query_host(default=preferred_host))
        except Exception:
            pass

    for candidate in candidates:
        candidate = str(candidate)
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        yield candidate


def _query_http_json_candidates(query_utils, host, port, path, timeout=10.0):
    """Query an HTTP JSON endpoint across local host candidates."""

    errors = []
    for candidate_host in _iter_http_query_hosts(host):
        try:
            payload = query_utils.http_json(candidate_host, port, path, timeout=timeout)
        except query_utils.QueryError as exc:
            errors.append("{}: {}".format(candidate_host, exc))
            continue
        if not isinstance(payload, MappingABC):
            raise query_utils.QueryError(
                "HTTP JSON query failed for {}:{}{}: endpoint returned a non-object JSON payload".format(
                    candidate_host, port, path
                )
            )
        return candidate_host, dict(payload)

    if errors:
        raise query_utils.QueryError("; ".join(errors))
    raise query_utils.QueryError(
        "HTTP JSON query failed for {}:{}{}".format(host, port, path)
    )


def _query_robust_status_payload(query_utils, host, port):
    """Return merged RobustToolbox status and info payloads."""

    used_host, status_payload = _query_http_json_candidates(
        query_utils, host, port, "/status"
    )
    merged = dict(status_payload)
    try:
        _, info_payload = _query_http_json_candidates(
            query_utils, used_host, port, "/info"
        )
    except query_utils.QueryError:
        info_payload = {}

    description = info_payload.get("desc")
    if description not in (None, ""):
        merged["description"] = description
    for key in ("connect_address", "auth", "build", "privacy_policy"):
        if key in info_payload:
            merged[key] = info_payload[key]
    if "max_players" not in merged:
        soft_max = merged.get("soft_max_players")
        if isinstance(soft_max, int) and not isinstance(soft_max, bool):
            merged["max_players"] = soft_max
    return used_host, merged


def _slp_info_payload(result):
    """Copy an SLP result and add lifecycle info fields."""

    payload = dict(result)
    if "name" not in payload:
        description = payload.get("description", "")
        if isinstance(description, str):
            payload["name"] = description
        elif description is None:
            payload["name"] = ""
        else:
            payload["name"] = str(description)
    for source_key, dest_key in (
        ("players_online", "players"),
        ("players_max", "max_players"),
    ):
        if dest_key in payload:
            continue
        value = payload.get(source_key)
        if isinstance(value, int) and not isinstance(value, bool):
            payload[dest_key] = value
    if "map" not in payload:
        payload["map"] = None
    return payload


def _query_http_status_payload(query_utils, host, port, server=None):
    """Return a generic JSON status payload from ``/status``."""

    if server is not None:
        payload_hook = _get_module_hook(server.module, "get_http_status_payload")
        if payload_hook is not None:
            try:
                payload = payload_hook(server)
            except (OSError, RuntimeError, ValueError) as exc:
                raise query_utils.QueryError(str(exc)) from exc
            if payload is not None:
                if not isinstance(payload, MappingABC):
                    raise query_utils.QueryError(
                        "Module HTTP status hook returned a non-object payload"
                    )
                return "127.0.0.1", dict(payload)

    return _query_http_json_candidates(
        query_utils,
        host,
        port,
        "/status",
    )


def _get_module_hook(module, hook_name):
    """Return a callable hook from a module or its shared MODULE namespace."""

    for owner in (module, getattr(module, "MODULE", None)):
        hook = getattr(owner, hook_name, None)
        if callable(hook):
            return hook
    return None


def _folders_overlap(first, second, pathmod=os.path):
    """Return whether two resolved folders are the same or one holds the other."""
    first, second = pathmod.normcase(first), pathmod.normcase(second)
    try:
        common = pathmod.commonpath((first, second))
    except ValueError:  # e.g. different Windows drives
        return False
    return common in (first, second)


def _findmodule(name):
    """Resolve a game module name through the canonical catalog."""

    requested_name = str(name)
    name = MODULE_CATALOG.resolve(requested_name)
    disabled = _load_disabled_servers()
    if name in disabled:
        raise ServerError(
            "Server module '" + name + "' is currently disabled: "
            + disabled[name]
            + "\nIf you'd like to help fix this, please open an issue or "
            "submit a pull request."
        )
    if len(name) < 2 and all((len(el) > 0 and el.isalnum()) for el in name.split(".")):
        raise ServerError("Invalid module requested: " + name)
    try:
        module = import_module(SERVERMODULEPACKAGE + name)
    except ImportError as ex:
        raise ServerError("Can't find module: " + name, ex)
    validate_module_contract(name, module)
    runtime_module.ensure_runtime_hooks(module)
    return name, module


def find_module(name):
    """Public wrapper around module resolution for non-server helpers."""

    return _findmodule(name)


class Server(object):
    """An object that represents a game server

    Each instance of this class corresponds to a specific game server with a specified backend.


    Class Attributes: (DO NOT CHANGE)
        default_commands: the default list of commands that all servers handle.
        default_command_args: the default arguments for each of the commands specified in this package.
                    More arguments can be specified by the backend module but these are required to be optional.
        default_command_description: the default description for each of the commands specified in this package.
                    Extra description can be provided by the backend module which is appended to this description.

    Instance Attributes:
        self.name: the name of this server. DO NOT CHANGE
        self.module: the module object for the backend of this server. DO NOT CHANGE
        self.data: the backend data store for this server. DO NOT REPLACE
    """

    default_commands = (
        "setup",
        "start",
        "stop",
        "restart",
        "kill",
        "activate",
        "deactivate",
        "status",
        "send",
        "message",
        "connect",
        "logs",
        "dump",
        "set",
        "backup",
        "restore",
        "wipe",
        "reset-world",
        "query",
        "info",
        "doctor",
        "assets",
    )
    default_command_args = {
        "setup": CmdSpec(
            options=(
                OptSpec(
                    "n",
                    ["noask"],
                    "Don't ask for input. Just fail if we can't cope",
                    "ask",
                    None,
                    False,
                ),
                OptSpec("", ["assets"], "Import an owned game folder or local ZIP/tar archive.", "assets_source", "PATH", str),
                OptSpec("", ["auth-profile"], "Acquire owned files with a private SteamCMD session.", "auth_profile", "NAME", str),
                OptSpec("", ["steam-dir"], "Import owned files from an explicit Steam library.", "steam_dir", "PATH", str),
            )
        ),
        "assets": CmdSpec(
            requiredarguments=(ArgSpec("ACTION", "requirements, check, import, export, or fetch", str),),
            optionalarguments=(ArgSpec("SOURCE", "Owned local path or declared acquisition source ID", str),),
            options=(OptSpec("", ["output"], "ZIP destination for export", "output", "ZIP", str),
                     OptSpec("", ["auth-profile"], "Private SteamCMD session for file acquisition", "auth_profile", "NAME", str),
                     OptSpec("j", ["json"], "Print machine-readable asset results", "as_json", None, True)),
        ),
        "start": CmdSpec(),
        "stop": CmdSpec(),
        "activate": CmdSpec(
            options=(
                OptSpec(
                    "d",
                    ["delay"],
                    "Delay starting the server just setup the crontab",
                    "start",
                    None,
                    False,
                ),
            )
        ),
        "deactivate": CmdSpec(
            options=(
                OptSpec(
                    "d",
                    ["delay"],
                    "Delay stopping the server just remove the crontab",
                    "stop",
                    None,
                    False,
                ),
            )
        ),
        "status": CmdSpec(
            options=(
                OptSpec(
                    "v",
                    ["verbose"],
                    "Verbose status. argument is the level from 0 (normal) to 3 (max)",
                    "verbose",
                    "LEVEL",
                    int,
                ),
            )
        ),
        "restart": CmdSpec(),
        "kill": CmdSpec(),
        "send": CmdSpec(
            requiredarguments=(
                ArgSpec("INPUT", "The text to send to the server console", str),
            )
        ),
        "message": CmdSpec(
            requiredarguments=(ArgSpec("MESSAGE", "The message to send", str),)
        ),
        "connect": CmdSpec(),
        "logs": CmdSpec(
            options=(
                OptSpec(
                    "n",
                    ["lines"],
                    "Number of lines to show (default 50)",
                    "lines",
                    "N",
                    int,
                ),
            )
        ),
        "dump": CmdSpec(),
        "set": CmdSpec(
            optionalarguments=(
                ArgSpec(
                    "KEY", "The key to set or inspect in the form of dot seperated elements", str
                ),
                ArgSpec(
                    "VALUE",
                    "The value to set. New nodes in the structure will be created as needed. "
                    "Exactly how many values can be specified is KEY dependant.",
                    str,
                ),
            ),
            repeatable=True,
            options=(
                OptSpec(
                    "l",
                    ["list"],
                    "List schema-backed keys for this server",
                    "list_settings",
                    None,
                    True,
                ),
                OptSpec(
                    "d",
                    ["describe"],
                    "Describe the requested key instead of setting it",
                    "describe",
                    None,
                    True,
                ),
                OptSpec(
                    "V",
                    ["values"],
                    "List allowed values for the requested key",
                    "values",
                    None,
                    True,
                ),
                OptSpec(
                    "v",
                    ["verbose"],
                    "Show verbose metadata in discovery output",
                    "verbose",
                    None,
                    True,
                ),
            ),
        ),
        "backup": CmdSpec(),
        "restore": CmdSpec(
            optionalarguments=(
                ArgSpec(
                    "BACKUP",
                    "Backup file name or index to restore. "
                    "If omitted, available backups are listed.",
                    str,
                ),
            )
        ),
        "wipe": CmdSpec(options=(
            OptSpec("Y", ["yes"], "Delete the listed world data without prompting",
                    "yes", None, True),
            OptSpec("", ["mode"], "soft deletes world data; hard reinstalls server files and keeps configuration",
                    "mode", "MODE", str),
        )),
        "reset-world": CmdSpec(options=(
            OptSpec("Y", ["yes"], "Delete the listed world data without prompting",
                    "yes", None, True),
            OptSpec("", ["mode"], "soft deletes world data; hard reinstalls server files and keeps configuration",
                    "mode", "MODE", str),
        )),
        "query": CmdSpec(),
        "info": CmdSpec(
            options=(
                OptSpec(
                    "j",
                    ["json"],
                    "Output result as JSON instead of human-readable text",
                    "as_json",
                    None,
                    True,
                ),
                OptSpec(
                    "d",
                    ["detailed"],
                    "Include extended details (e.g. TeamSpeak 3 channel list)",
                    "detailed",
                    None,
                    True,
                ),
            )
        ),
        "doctor": CmdSpec(options=(
            OptSpec("j", ["json"], "Output a versioned diagnostic JSON report", "as_json", None, True),
        )),
    }
    default_command_descriptions = {
        "setup": "Setup the game server.\nThis will include processing the required settings,"
        " downloading or copying any needed files and doing any setup task so that a"
        " 'start' should work.\nIf noask is specified then this may fail if extra "
        "game server dependant settings are not provided.",
        "start": "Start the server.",
        "stop": "Stop the server.",
        "restart": "Stop the server and start it again.",
        "kill": "Force-kill the server process immediately without a graceful shutdown.",
        "activate": "Set the server to restart on reboots and start now unless --delay is specified.",
        "deactivate": "Stop the server from restarting on reboots and stop now unless --delay is specified.",
        "status": "Check the status of the server. At the minimum will report if the server is running.",
        "send": "Send a line of text directly to the server console (for admin commands, not player chat).",
        "message": "Message the server. By default sends the message to all users.",
        "connect": "Connect to the server's console session.",
        "logs": "Show the last lines of the server console log (default 50). Use -n to change the count.",
        "dump": "Dump the servers data store.",
        "set": "Set a parameter in data store to a new value.\nFor keys that index into lists the special entry 'APPEND' my be used to create a new "
        "entry at the end of the list. Also for some keys value 'DELETE' is a value that causes the entry to be deleted.\n\n"
        "Which values are changable is game module dependent.\nUse -l / --list to inspect schema-backed keys, -d / --describe to inspect a key, and -V / --values to list allowed values when a module exposes them.",
        "backup": "Backup the game server",
        "restore": "Restore the game server from a backup.\n"
        "With no argument, lists available backups with their index numbers.\n"
        "Pass an index or the exact filename to restore that backup.\n"
        "The server will be stopped first if it is running.",
        "wipe": "Delete game-world data, or reinstall the server and keep configuration.\n"
        "The default mode is soft. --mode hard reinstalls server files.\n"
        "The server must be stopped. Lists targets before asking for confirmation; -Y skips the prompt.",
        "reset-world": "Alias for wipe. --mode soft deletes world data. --mode hard reinstalls server files and keeps configuration. "
        "Stop the server first; -Y skips the confirmation prompt.",
        "query": "Query the game server to check whether it is responding.\n"
        "Uses the Source A2S protocol when a query port is configured, "
        "otherwise falls back to a TCP ping on the game port.",
        "info": "Retrieve detailed server information: player count, map, version, etc.\n"
        "For Minecraft servers uses the Server List Ping (SLP) protocol.\n"
        "For Source/Steam servers uses A2S_INFO.  Falls back to a TCP ping.\n"
        "Use -j / --json to emit the result as a JSON object.\n"
        "Use -d / --detailed to include extended data (e.g. TeamSpeak 3 channel list).",
        "doctor": "Print runtime diagnostics for this server, including the effective backend, Docker image/container details, and local runtime health checks.",
        "assets": "Check, import or export module-declared owned game assets from local folders or archives.",
    }

    def __init__(self, name, module=None):
        """Initialise this Server object.

        If module is not None this is a new Server so initialise it with a data store containing
        only the module name otherwise load the data from the data store and use the module specified there.

        Raises a ServerError if we can't load the data store or if the module isn't specified or can't be loaded.
        """
        self.name = name
        if module is not None:
            truename, self.module = _findmodule(module)
            auth_reason = _load_enabled_auth_servers().get(truename)
            byo_reason = _load_enabled_byo_servers().get(truename)
            if not os.path.isdir(DATAPATH):
                try:
                    make_state_dirs(DATAPATH)
                except OSError:
                    raise ServerError(
                        "Data Path doesn't exist and can't create it", DATAPATH
                    )
            self.data = data.JSONDataStore(
                os.path.join(DATAPATH, name + ".json"), {"module": truename}
            )
            try:
                self.data.save()
            except IOError as ex:
                raise ServerError("Error saving initial data", ex)
            if auth_reason:
                print(_format_enabled_auth_notice(truename, auth_reason))
            if byo_reason:
                print(_format_enabled_byo_notice(truename, byo_reason))
        else:
            try:
                self.data = data.JSONDataStore(os.path.join(DATAPATH, name + ".json"))
            except (IOError, data.DataError) as ex:
                raise ServerError("Error reading data", ex)
        if "module" not in self.data:
            raise ServerError("Invalid data store: No module specified")
        if module is None:
            truename, self.module = _findmodule(self.data["module"])
        try:
            self._configure_secret_split()
        except data.DataError as ex:
            raise ServerError("Error reading data", ex)
        metadata_changed = runtime_module.sync_runtime_metadata(self, save=False)
        if truename != self.data["module"]:
            print(
                "Module has been redirected. Actual module is '"
                + truename
                + "'. Saving to data store."
            )
            self.data["module"] = truename
            metadata_changed = True
        if metadata_changed:
            self.data.save()

    def get_commands(self):
        """Get a list of all the commands available for this server"""
        extra = ("workshop",) if workshop_downloads.supports_anonymous_workshop(self) else ()
        return self.default_commands + self.module.commands + extra

    def get_command_args(self, command):
        """Get the full argument spec for the command specified on this server"""
        if command == "workshop" and workshop_downloads.supports_anonymous_workshop(self):
            return workshop_downloads.COMMAND_SPEC
        args = self.default_command_args.get(command, None)
        extra_args = self.module.command_args.get(command, None)
        if args is None:
            return extra_args
        return args.combine(extra_args)

    def get_command_description(self, command):
        """Get the complete description for the command specified for this server"""
        if command == "workshop" and workshop_downloads.supports_anonymous_workshop(self):
            return workshop_downloads.COMMAND_DESCRIPTION
        desc = self.default_command_descriptions.get(command, None)
        extra_desc = self.module.command_descriptions.get(command, None)
        if extra_desc is not None:
            if desc is None:
                desc = extra_desc
            else:
                desc = desc + "\n\n" + extra_desc
        return desc

    def _configure_secret_split(self):
        """Wire up the secret-key split on the data store once the module is known."""
        schema = self.get_setting_schema()
        secret_storage_keys = {
            spec.storage_key or spec.canonical_key
            for spec in schema.values()
            if spec.secret
        }
        self.data.set_secret_keys(
            secret_storage_keys,
            os.path.join(DATAPATH, self.name + ".secrets.json"),
        )

    def get_setting_schema(self):
        """Return the schema-backed settings exposed by the module."""
        if not hasattr(self.module, "setting_schema"):
            return {}
        schema = getattr(self.module, "setting_schema")
        if isinstance(schema, MappingABC):
            return schema
        raise ServerError(
            "Module setting_schema must be a mapping, got " + type(schema).__name__
        )

    def _iter_setting_schema_items(self):
        """Yield schema items in a stable order for discovery output."""
        schema = self.get_setting_schema()
        for canonical_key, spec in sorted(
            schema.items(), key=lambda item: str(item[1].canonical_key)
        ):
            yield canonical_key, spec

    def _print_setting_schema_list(self, verbose=False):
        """Print the schema-backed setting keys exposed by the module."""
        schema = self.get_setting_schema()
        if not schema:
            print("No schema-backed settings are exposed by this server.")
            return
        for _, spec in self._iter_setting_schema_items():
            aliases = ", ".join(get_effective_aliases(spec, schema))
            line = spec.canonical_key
            if aliases:
                line += " (aliases: " + aliases + ")"
            if spec.description:
                line += ": " + spec.description
            if verbose:
                details = []
                if spec.storage_key and spec.storage_key != spec.canonical_key:
                    details.append("storage key=" + spec.storage_key)
                if spec.value_type:
                    details.append("type=" + spec.value_type)
                if spec.apply_to:
                    details.append("applies to=" + ", ".join(spec.apply_to))
                if spec.secret:
                    details.append("secret")
                if spec.examples:
                    details.append("examples=" + ", ".join(spec.examples))
                if details:
                    line += " [" + "; ".join(details) + "]"
            print(line)

    def _print_setting_schema_description(self, requested_key):
        """Print the description for a schema-backed setting key."""
        resolved = resolve_requested_key(requested_key, self.get_setting_schema())
        spec = resolved.spec
        aliases = get_effective_aliases(spec, self.get_setting_schema())
        print("Requested key: " + resolved.input_key)
        print("Canonical key: " + resolved.canonical_key)
        if resolved.storage_key != resolved.canonical_key:
            print("Storage key: " + resolved.storage_key)
        if aliases:
            print("Aliases: " + ", ".join(aliases))
        if spec.value_type:
            print("Type: " + spec.value_type)
        if spec.apply_to:
            print("Applies to: " + ", ".join(spec.apply_to))
        print("Secret: " + ("yes" if spec.secret else "no"))
        if spec.description:
            print("Description: " + spec.description)
        if spec.examples:
            print("Examples: " + ", ".join(spec.examples))

    def _print_setting_schema_values(self, requested_key):
        """Print allowed values for a schema-backed key if the module exposes them."""
        resolved = resolve_requested_key(requested_key, self.get_setting_schema())
        list_values_fn = getattr(self.module, "list_setting_values", None)
        if not callable(list_values_fn):
            raise ServerError(
                "Module does not expose allowed values for '" + resolved.canonical_key + "'"
            )
        values = list_values_fn(self, resolved.canonical_key)
        if values is None:
            raise ServerError(
                "Module does not expose allowed values for '" + resolved.canonical_key + "'"
            )
        for value in values:
            print(value)

    def _required_setup_keys(self):
        """Return the data keys a finished setup stores for this server's module.

        Every module's configure stores the install folder; the port and executable are
        required when its configure takes them.
        """
        configure = getattr(self.module, "configure", None)
        if not callable(configure):
            return ()
        try:
            params = inspect.signature(configure).parameters
        except (TypeError, ValueError):
            params = {}
        return ("dir",) + tuple(key for key in ("port", "exe_name") if key in params)

    def require_setup(self, command, action=None):
        """Raise a ServerError if *command* needs a server that hasn't been set up yet.

        *action* is the first argument of the command; it decides whether "mod" or "map"
        touches the installed files.
        """
        exempt = command in SETUP_EXEMPT_COMMANDS
        if action in SETUP_REQUIRED_ACTIONS.get(command, ()):
            exempt = False
        if exempt:
            return
        if any(self.data.get(key) is None for key in self._required_setup_keys()):
            raise ServerError(
                "Server '{}' isn't set up yet".format(self.name),
                hint="Run alphagsm {} setup".format(self.name),
            )

    def run_command(self, command, *args, **kwargs):
        """Run the specified command with the specified arguments on this server

        This raises ServerError if the command can't be found or the server state isnt valid
        for the requested command (e.g. stop command on a server that isn't running).

        It can also raise AttributeError if the backend modules doesn't provide some of the
        required functions. It can also raise other Exceptions if the arguments don't match those
        required by either this or the backend module
        """
        if command in self.default_commands or command in self.module.commands or command == "workshop":
            self.require_setup(command, args[0] if args else kwargs.get("action"))
        if command == "workshop":
            workshop_downloads.run_workshop_command(self, *args, **kwargs)
        elif command in self.default_commands:
            if command == "setup":
                self.setup(*args, **kwargs)
            elif command == "start":
                self.start(*args, **kwargs)
            elif command == "stop":
                self.stop(*args, **kwargs)
            elif command == "restart":
                self.restart(*args, **kwargs)
            elif command == "kill":
                self.kill(*args, **kwargs)
            elif command == "activate":
                self.activate(*args, **kwargs)
            elif command == "deactivate":
                self.deactivate(*args, **kwargs)
            elif command == "status":
                self.status(*args, **kwargs)
            elif command == "send":
                self.send(*args, **kwargs)
            elif command == "message":
                self.module.message(self, *args, **kwargs)
            elif command == "connect":
                self.connect(*args, **kwargs)
            elif command == "logs":
                self.logs(*args, **kwargs)
            elif command == "dump":
                self.dump(*args, **kwargs)
            elif command == "set":
                self.doset(*args, **kwargs)
            elif command == "backup":
                self.module.backup(self, *args, **kwargs)
            elif command == "restore":
                self.restore(*args, **kwargs)
            elif command in ("wipe", "reset-world"):
                self.wipe(*args, **kwargs)
            elif command in ("query", "info"):
                try:
                    getattr(self, command)(*args, **kwargs)
                except ServerError:
                    # A Docker server can't answer while Docker itself is away.
                    runtime_module.assert_runtime_reachable(self)
                    raise
            elif command == "doctor":
                self.doctor(*args, **kwargs)
            elif command == "assets":
                self.assets(*args, **kwargs)
        elif command in self.module.commands:
            if command == "update":
                try:
                    runtime_module.assert_platform_requirements(self, phase="update")
                except runtime_module.RuntimeError as ex:
                    raise ServerError(str(ex)) from ex
            self.module.command_functions[command](self, *args, **kwargs)
            if command == "update":
                diagnostics_module.record_installation_provenance(self, "update")
        else:
            raise ServerError(
                "Unknown command '"
                + command
                + "' can't be executed. Please check the help"
            )

    def setup(self, *args, ask=True, assets_source=None, auth_profile=None, steam_dir=None, **kwargs):
        """Setup this server. Once this returns the server should be ready to start.

        Nothing is saved until the chosen settings pass their checks, and a failed
        install puts the definition back as it was.
        """
        if sum(source is not None for source in (assets_source, auth_profile, steam_dir)) > 1:
            raise ServerError("Select only one of --auth-profile, --steam-dir or --assets")
        before = copy.deepcopy(dict(self.data))
        # configure() hooks save as they go, so hold those writes back.
        defer_saves = getattr(self.data, "deferred_saves", contextlib.nullcontext)
        with defer_saves():
            explicit_keys = self._explicit_setup_port_keys(args, kwargs)
            claim_values_before = self._claim_affecting_value_snapshot(self.data)
            args, kwargs = self.module.configure(self, ask, *args, **kwargs)
            if ask:
                explicit_keys.update(
                    self._interactive_setup_explicit_keys(claim_values_before, self.data)
                )
            self._assert_install_dir_unshared()
            runtime_module.sync_runtime_metadata(self, save=True)
            self._resolve_setup_port_claims(explicit_keys)
            runtime_module.sync_runtime_metadata(self, save=True)
            try:
                runtime_module.assert_platform_requirements(self, phase="setup")
                runtime_module.assert_host_install_requirements(self, phase="setup")
            except runtime_module.RuntimeError as ex:
                raise ServerError(str(ex))
        # Saved before installing so other servers see the claimed ports and folder.
        committed = dict(self.data) != before
        if committed:
            self.data.save()
        try:
            assets_module.prepare_for_setup(
                self, assets_source=assets_source, auth_profile=auth_profile, steam_dir=steam_dir
            )
            self.module.install(self, *args, **kwargs)
            runtime_module.sync_runtime_metadata(self, save=True)
        except BaseException:
            if committed or dict(self.data) != before:
                self.data.clear()
                self.data.update(before)
                self.data.save()
            raise
        diagnostics_module.record_installation_provenance(self, "setup")

    def _assert_install_dir_unshared(self):
        """Refuse an install folder that is, holds or sits inside another server's."""
        install_dir = self.data.get("dir")
        if not install_dir:
            return
        chosen = os.path.realpath(install_dir)
        for other in port_manager.iter_managed_servers(self):
            other_dir = other.data.get("dir")
            if not isinstance(other_dir, str) or not other_dir:
                continue
            if _folders_overlap(chosen, os.path.realpath(other_dir)):
                raise ServerError(
                    "Can't use {}: it's the install folder of server '{}'".format(
                        install_dir, other.name
                    ),
                    hint="Choose a different folder, e.g. alphagsm {} setup -n PORT DIR".format(
                        self.name
                    ),
                )

    def assets(self, action, source=None, *, output=None, as_json=False, auth_profile=None):
        """Manage module-declared owned game content without launching a game."""
        return assets_module.execute(self, action, source, output=output, as_json=as_json, auth_profile=auth_profile)

    def start(self, *args, **kwargs):
        """Start a server. Won't start it if the server is already running."""
        runtime = runtime_module.get_runtime(self)
        if runtime.is_running(self):
            raise ServerError("Error: Can't start server that is already running")
        self._assert_start_ports_available()
        try:
            runtime_module.assert_platform_requirements(self, phase="start")
            runtime_module.assert_host_install_requirements(self, phase="start")
        except runtime_module.RuntimeError as ex:
            raise ServerError(str(ex))
        try:
            prestart = self.module.prestart
        except AttributeError:
            pass
        else:
            prestart(self, *args, **kwargs)
        runtime.start(self, *args, **kwargs)
        runtime_module.verify_server_stayed_up(self, runtime)
        try:
            poststart = self.module.poststart
        except AttributeError:
            pass
        else:
            poststart(self, *args, **kwargs)

    def stop(self, *args, **kwargs):
        """Stop the server. If the server can't be stopped even after multiple attempts then raises a ServerError"""
        runtime = runtime_module.get_runtime(self)
        if not runtime.is_running(self):
            raise ServerError("Error: Can't stop a server that isn't running")
        if runtime_module.get_stop_mode(self) == "docker-stop":
            try:
                runtime.kill(self)
            except runtime_module.RuntimeError as ex:
                raise ServerError(str(ex))
            if runtime.is_running(self):
                raise ServerError("Error can't kill server")
            return
        jmax = 5
        try:
            jmax = min(jmax, self.module.max_stop_wait)
        except AttributeError:
            pass
        print("Will try and stop server for " + str(jmax) + " minutes")
        for j in range(jmax):
            try:
                self.module.do_stop(self, j, *args, **kwargs)
            except (screen.ProcessError, runtime_module.RuntimeError):
                break  # backend can't send input cross-invocation; fall through to kill
            for i in range(6):
                if not runtime.is_running(self):
                    return  # session doesn't exist so success
                time.sleep(10)
            if not runtime.is_running(self):
                return
            print("Server isn't stopping after " + str(j + 1) + " minutes")
        print("Killing Server")
        try:
            runtime.kill(self)
        except runtime_module.RuntimeError as ex:
            raise ServerError(str(ex))
        time.sleep(1)
        if runtime.is_running(self):
            raise ServerError("Error can't kill server")

    def restart(self, *args, **kwargs):
        """Stop then start the server."""
        self.stop(*args, **kwargs)
        self.start(*args, **kwargs)

    def kill(self):
        """Force-kill the server by terminating the screen session immediately."""
        runtime = runtime_module.get_runtime(self)
        if not runtime.is_running(self):
            raise ServerError("Error: Can't kill a server that isn't running")
        try:
            runtime.kill(self)
        except runtime_module.RuntimeError as ex:
            raise ServerError(str(ex))
        time.sleep(1)
        if runtime.is_running(self):
            raise ServerError("Error: Could not kill server")
        print("Server killed")

    def status(self, *args, verbose=0, **kwargs):
        """Print the status of the server. At the least shows if there is a server screen session running"""
        runtime = runtime_module.get_runtime(self)
        if not runtime.is_running(self):
            print("Server isn't running as " + runtime.missing_description)
        else:
            print("Server is running as " + runtime.running_description)
            if verbose > 0:
                self.module.status(self, verbose, *args, **kwargs)

    def connect(self):
        """Connect to the screen session to manually interact with the server"""
        try:
            if not runtime_module.get_runtime(self).is_running(self):
                raise ServerError(
                    "Error: Can't connect to a server that isn't running",
                    hint="Start it with: alphagsm {} start".format(self.name),
                )
            runtime_module.connect_to_server(self)
        except runtime_module.RuntimeError as ex:
            raise ServerError(str(ex))

    def send(self, input, **kwargs):
        """Send a line of text directly to the server console."""
        runtime = runtime_module.get_runtime(self)
        if not runtime.is_running(self):
            raise ServerError("Error: Can't send to a server that isn't running")
        try:
            runtime.send_input(self, input + "\n")
        except runtime_module.RuntimeError as ex:
            raise ServerError(str(ex))

    def logs(self, lines=50, **kwargs):
        """Print the last *lines* lines of the server console log."""
        try:
            runtime_module.show_server_logs(self, lines=lines)
        except runtime_module.RuntimeError as ex:
            raise ServerError(str(ex))

    def doctor(self, as_json=False, **kwargs):
        """Print redacted diagnostics; failed checks produce a nonzero CLI exit."""
        report = diagnostics_module.get_diagnostic_report(self)
        if as_json:
            print(json.dumps(report, sort_keys=True))
        else:
            runtime_module.print_runtime_doctor_report(self, report=report["runtime"])
            print("Status: " + report["status"])
            for check in report["checks"]:
                print(check["status"].upper() + " [" + check["category"] + "] " + check["message"])
        if report["status"] == "failed":
            raise ServerError("Doctor found failing checks; see the diagnostic report")
        return report

    def restore(self, backup=None, **kwargs):
        """Restore the server from a backup archive.

        With no argument, lists available backups with index numbers.
        Pass an index (int string) or the exact filename to restore that backup.
        The archive is checked first; then the server is stopped if it is running,
        the current files are saved as a ``pre-restore`` backup and the backup's
        targets are replaced.
        """
        from utils.backups import backups as backup_utils

        game_dir = self.data["dir"]
        available = backup_utils.list_backups(game_dir)
        if backup is None:
            if not available:
                print("No backups found.")
                return
            for i, (tag, ts, fname) in enumerate(available):
                print(
                    "[{}]  {}  {}  ({})".format(
                        i, tag, ts.strftime("%Y-%m-%d %H:%M:%S"), fname
                    )
                )
            return
        # Resolve index or filename.
        try:
            idx = int(backup)
            if idx < 0 or idx >= len(available):
                raise ServerError(
                    "Backup index {} out of range (0–{})".format(
                        idx, len(available) - 1
                    )
                )
            filename = available[idx][2]
        except ValueError:
            filename = backup
        entry = next((item for item in available if item[2] == filename), None)
        if entry is None:
            raise ServerError(
                "No backup named " + filename,
                hint="Run 'alphagsm {} restore' to list the backups.".format(self.name),
            )
        config = self.data.get("backup") or {}
        # Used only for archives without their own record; otherwise the
        # archive's recorded targets and exclusions win.
        targets = exclusions = None
        if entry[0] in config.get("profiles", {}):
            profile = backup_utils.getprofiledata(config, entry[0])
            targets, exclusions = profile.get("targets"), profile.get("exclusions")
        stopped = []

        def stop_if_running():
            if runtime_module.check_server_running(self):
                print("Stopping server before restore...")
                self.stop()
                stopped.append(True)

        stopped_note = (
            "Server was stopped for the restore. Start it again with: alphagsm {} start"
            .format(self.name)
        )
        try:
            backup_utils.restore(game_dir, filename, targets, prepare=stop_if_running,
                                 exclusions=exclusions)
        except BaseException:
            if stopped:
                print(stopped_note)
            raise
        print("Restore complete: " + filename)
        if stopped:
            print(stopped_note)

    def wipe(self, *, yes=False, mode="soft"):
        """Delete world data, or reinstall the server and keep configuration."""

        selected = str(mode or "soft").strip().lower()
        if selected == "soft":
            worlds_module.wipe_worlds(self, yes=yes)
            return
        if selected == "hard":
            worlds_module.hard_wipe(self, yes=yes)
            return
        raise ServerError("Wipe mode must be soft or hard.")

    def query(self, **kwargs):
        """Query the game server to check whether it is responding.

        If the game module provides ``get_query_address(server)`` returning
        ``(host, port, protocol)`` that is used; otherwise the method falls
        back to a TCP ping on ``server.data["port"]``.  Protocol may be
        ``"a2s"`` (Source/Steam UDP), ``"quake"`` (Quake3/QFusion UDP),
        ``"quakeworld"`` (QuakeWorld UDP), ``"quake2"`` (Quake II UDP), ``"ut3"`` (Unreal3/GameSpy4 UDP),
        ``"bedrock"`` (Minecraft Bedrock RakNet UDP ping),
        ``"ts3"`` (TeamSpeak 3 ServerQuery),
        ``"udp"`` (generic UDP reachability),
        ``"soldat"`` (classic Soldat TCP file query), ``"source_rcon"``
        (authenticated Source RCON), ``"squad_rcon"`` (native Squad game state),
        ``"http_status"`` (JSON ``/status`` endpoint), ``"terraria"``
        (native framed connection handshake), or ``"tcp"``.
        """
        from utils import query as query_utils

        get_addr = _get_module_hook(self.module, "get_query_address")
        if callable(get_addr):
            host, port, protocol = get_addr(self)
            _explicit = True
        else:
            host = runtime_module.resolve_query_host(self)
            port = self.data.get("queryport", self.data["port"])
            protocol = "a2s"
            _explicit = False
        port = int(port)

        if protocol == "reclaimer_rcon":
            from utils import reclaimer
            result = reclaimer.server_info(host, port, self.data.get("rconpassword", ""))
            print("Server is responding (Reclaimer RCON on port {}): {} players on {}".format(
                port, result["players"], result["map"]))
            return

        if protocol == "a2s":
            wake_hook = _get_a2s_wake_hook(self.module)
            a2s_kwargs = _a2s_request_kwargs(wake_hook)
            if wake_hook is not None:
                try:
                    delay = wake_hook(self)
                except Exception:
                    delay = None
                else:
                    time.sleep(delay if isinstance(delay, (int, float)) else 1.0)
            try:
                raw = query_utils.a2s_info(host, port, **a2s_kwargs)
                info = query_utils.parse_a2s_info(raw)
                if info:
                    print(
                        "Server is responding (A2S on port {port}): "
                        "{name!r}  map={map!r}  "
                        "players={players}/{max_players}  game={game!r}".format(
                            port=port, **info
                        )
                    )
                else:
                    print("Server is responding (A2S query on port {}).".format(port))
                return
            except query_utils.QueryError as exc:
                if wake_hook is not None:
                    try:
                        delay = wake_hook(self)
                    except Exception:
                        delay = None
                    else:
                        time.sleep(delay if isinstance(delay, (int, float)) else 1.0)
                    try:
                        raw = query_utils.a2s_info(host, port, **a2s_kwargs)
                        info = query_utils.parse_a2s_info(raw)
                        if info:
                            print(
                                "Server is responding (A2S on port {port}): "
                                "{name!r}  map={map!r}  "
                                "players={players}/{max_players}  game={game!r}".format(
                                    port=port, **info
                                )
                            )
                        else:
                            print("Server is responding (A2S query on port {}).".format(port))
                        return
                    except query_utils.QueryError as retry_exc:
                        exc = retry_exc
                if _explicit:
                    # A2S failed on the game's dedicated query port.  Try TCP on
                    # the game port (e.g. RCON or game-data TCP listener) before
                    # giving up — useful for UE4/other games in Docker CI where
                    # UDP may be unreliable but a TCP game port is still open.
                    try:
                        _game_port = int(self.data["port"])
                        _ms = query_utils.tcp_ping(host, _game_port)
                        print(
                            "Server port is open (TCP ping on port {} \u2014 {:.1f} ms).".format(
                                _game_port, _ms
                            )
                        )
                        return
                    except query_utils.QueryError:
                        pass
                    raise ServerError(
                        "Server does not appear to be responding: " + str(exc)
                    )
                # Default heuristic: fall back to TCP ping on the main game port.
                host = runtime_module.resolve_query_host(self)
                port = int(self.data["port"])
                protocol = "tcp"

        if protocol == "http_status":
            try:
                _, status_payload = _query_http_status_payload(
                    query_utils,
                    host,
                    port,
                    server=self,
                )
                print(
                    "Server is responding (HTTP status API on port {port}): "
                    "status={status!r}  players={players}".format(
                        port=port,
                        status=status_payload.get("status", ""),
                        players=status_payload.get("player_count", "?"),
                    )
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError(
                    "Server does not appear to be responding: " + str(exc)
                )

        if protocol == "robust_status":
            try:
                _, status_payload = _query_http_json_candidates(
                    query_utils, host, port, "/status"
                )
                print(
                    "Server is responding (Robust status API on port {port}): "
                    "{name!r}  players={players}".format(
                        port=port,
                        name=status_payload.get("name", ""),
                        players=status_payload.get("players", "?"),
                    )
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError(
                    "Server does not appear to be responding: " + str(exc)
                )

        if protocol == "quake":
            try:
                qinfo = query_utils.quake_status(host, port, timeout=10.0)
                print(
                    "Server is responding (Quake status on port {port}): "
                    "{name!r}  map={map!r}  "
                    "players={players}/{max_players}".format(port=port, **qinfo)
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError(
                    "Server does not appear to be responding: " + str(exc)
                )

        if protocol == "quakeworld":
            try:
                qinfo = query_utils.quakeworld_status(host, port, timeout=10.0)
                print(
                    "Server is responding (QuakeWorld status on port {port}): "
                    "{name!r}  map={map!r}  "
                    "players={players}/{max_players}".format(port=port, **qinfo)
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError(
                    "Server does not appear to be responding: " + str(exc)
                )

        if protocol == "quake2":
            try:
                qinfo = query_utils.quake2_status(host, port, timeout=10.0)
                print(
                    "Server is responding (Quake II status on port {port}): "
                    "{name!r}  map={map!r}  "
                    "players={players}/{max_players}".format(port=port, **qinfo)
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError(
                    "Server does not appear to be responding: " + str(exc)
                )

        if protocol == "soldat":
            try:
                soldat = query_utils.soldat_info(host, port, timeout=10.0)
                print(
                    "Server is responding (Soldat status on port {port}): "
                    "map={map!r}  players={players}".format(port=port, **soldat)
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError("Server does not appear to be responding: " + str(exc))

        if protocol == "squad_rcon":
            try:
                result = query_utils.squad_rcon_info(
                    host, port, self.data.get("adminpassword", ""), timeout=30.0)
                print("Server is responding (Squad RCON on port {}): "
                      "players={}/{}  layer={}".format(
                          port, result["players"], result["max_players"], result["layer"]))
                return
            except query_utils.QueryError as exc:
                raise ServerError("Server does not appear to be responding: " + str(exc))

        if protocol == "source_rcon":
            try:
                result = query_utils.source_rcon_info(
                    host,
                    port,
                    self.data.get("adminpassword", ""),
                    timeout=30.0,
                    retries=2,
                    retry_delay=2.0,
                )
                players = result.get("players")
                print(
                    "Server is responding (Source RCON on port {}): players={}".format(
                        port, "?" if players is None else players
                    )
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError("Server does not appear to be responding: " + str(exc))

        if protocol == "ut3":
            try:
                query_utils.ut3_status(host, port, timeout=10.0)
                print("Server is responding (UT3/GameSpy4 query on port {}).".format(port))
                return
            except query_utils.QueryError as exc:
                raise ServerError(
                    "Server does not appear to be responding: " + str(exc)
                )

        if protocol == "bedrock":
            try:
                bedrock_info = query_utils.bedrock_info(host, port, timeout=10.0)
                print(
                    "Server is responding (Bedrock ping on port {port}): "
                    "{name!r}  map={map!r}  players={players_online}/{players_max}  version={version!r}".format(
                        port=port, **bedrock_info
                    )
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError(
                    "Server does not appear to be responding: " + str(exc)
                )

        if protocol == "terraria":
            try:
                query_utils.terraria_info(host, port, timeout=10.0)
                print(
                    "Server is responding (Terraria handshake on port {}).".format(
                        port
                    )
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError(
                    "Server does not appear to be responding: " + str(exc)
                )

        if protocol == "ts3":
            get_creds = getattr(self.module, "get_query_credentials", None)
            login_creds = get_creds(self) if callable(get_creds) else None
            try:
                ts3info = query_utils.ts3_serverinfo(host, port, login=login_creds)
                print(
                    "Server is responding (TS3 ServerQuery on port {port}): "
                    "{name!r}  clients={clients_online}/{max_clients}".format(
                        port=port, **ts3info
                    )
                )
                return
            except query_utils.QueryError:
                # No credentials or authentication failed — fall back to a
                # plain TCP ping to confirm the ServerQuery port is reachable.
                try:
                    ms = query_utils.tcp_ping(host, port)
                    print(
                        "Server port is open (TCP ping on port {} \u2014 {:.1f} ms).".format(
                            port, ms
                        )
                    )
                    return
                except query_utils.QueryError as tcp_exc:
                    raise ServerError(
                        "Server does not appear to be responding: " + str(tcp_exc)
                    )

        if protocol == "udp":
            try:
                ms = query_utils.udp_ping(host, port)
                print(
                    "Server port is open (UDP ping on port {} - {:.1f} ms).".format(
                        port, ms
                    )
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError(
                    "Server does not appear to be responding: " + str(exc)
                )

        # TCP ping — either explicitly requested or after A2S fallback.
        try:
            ms = query_utils.tcp_ping(host, port)
            print(
                "Server port is open (TCP ping on port {} \u2014 {:.1f} ms).".format(
                    port, ms
                )
            )
        except query_utils.QueryError as exc:
            raise ServerError("Server does not appear to be responding: " + str(exc))

    def info(self, as_json=False, detailed=False, **kwargs):
        """Retrieve detailed server information (player count, map, version, etc.).

        The game module may define ``get_info_address(server)`` returning
        ``(host, port, protocol)`` where *protocol* is ``"slp"`` (Minecraft
        Server List Ping), ``"bedrock"`` (Minecraft Bedrock RakNet ping),
        ``"a2s"`` (Source/Steam A2S_INFO), ``"quake"``
        (Quake3/QFusion UDP getstatus), ``"quakeworld"`` (QuakeWorld UDP status), ``"quake2"`` (Quake II UDP status),
        ``"ut3"`` (Unreal3/GameSpy4 UDP),
        ``"ts3"`` (TeamSpeak 3 ServerQuery),
        ``"soldat"`` (classic Soldat TCP file query), ``"source_rcon"``
        (authenticated Source RCON), ``"squad_rcon"`` (native Squad game state),
        ``"udp"`` (generic UDP reachability), ``"http_status"`` (JSON
        ``/status`` endpoint), ``"terraria"`` (native framed connection
        handshake), or ``"tcp"`` (TCP ping only).  When the hook is absent the method
        falls back to an A2S query on the game port, then TCP.

        When *as_json* is ``True`` the result is printed as a JSON object
        instead of human-readable text.  When *detailed* is ``True`` extended
        information (e.g. the TeamSpeak 3 channel list) is included.
        """
        from utils import query as query_utils

        get_addr = _get_module_hook(self.module, "get_info_address")
        if callable(get_addr):
            host, port, protocol = get_addr(self)
            _explicit = True
        else:
            host = runtime_module.resolve_query_host(self)
            port = self.data.get("queryport", self.data["port"])
            protocol = "a2s"
            _explicit = False
        port = int(port)

        if protocol == "reclaimer_rcon":
            from utils import reclaimer
            result = reclaimer.server_info(host, port, self.data.get("rconpassword", ""))
            if as_json:
                print(json.dumps({"protocol": protocol, "port": port, **result}))
            else:
                print("Server info (Reclaimer RCON on port {}):\n  Name        : {}\n"
                      "  Map         : {}\n  Players     : {}/{}".format(
                          port, result["name"], result["map"], result["players"], result["max_players"]))
            return

        if protocol == "bedrock":
            try:
                result = query_utils.bedrock_info(host, port, timeout=10.0)
                if as_json:
                    print(json.dumps({"protocol": "bedrock", "port": port, **result}))
                    return
                lines = [
                    "Server info (Bedrock ping on port {}):".format(port),
                    "  Name        : {}".format(result.get("name", "")),
                    "  Map         : {}".format(result.get("map", "")),
                    "  Players     : {}/{}".format(
                        result.get("players_online", "?"),
                        result.get("players_max", "?"),
                    ),
                    "  Version     : {}".format(result.get("version", "")),
                ]
                gamemode = result.get("gamemode")
                if gamemode not in (None, ""):
                    lines.append("  Game Mode   : {}".format(gamemode))
                print("\n".join(lines))
                return
            except query_utils.QueryError as exc:
                raise ServerError("Info query failed: " + str(exc))

        if protocol == "slp":
            try:
                result = query_utils.slp_info(host, port)
                if as_json:
                    payload = _slp_info_payload(result)
                    print(json.dumps({"protocol": "slp", "port": port, **payload}))
                    return
                print(
                    "Server info (SLP on port {port}):\n"
                    "  Description : {description}\n"
                    "  Players     : {players_online}/{players_max}\n"
                    "  Version     : {version}".format(port=port, **result)
                )
                names = result.get("player_names")
                if names:
                    print("  Online      : " + ", ".join(names))
                return
            except query_utils.QueryError as exc:
                raise ServerError("Info query failed: " + str(exc))

        if protocol == "a2s":
            console_info_hook = _get_hibernating_console_info_hook(self.module)
            console_info = None
            if console_info_hook is not None:
                try:
                    console_info = console_info_hook(self)
                except Exception:
                    console_info = None
            wake_hook = _get_a2s_wake_hook(self.module)
            a2s_kwargs = _a2s_request_kwargs(wake_hook)
            if wake_hook is not None:
                try:
                    delay = wake_hook(self)
                except Exception:
                    delay = None
                else:
                    time.sleep(delay if isinstance(delay, (int, float)) else 1.0)
            try:
                raw = query_utils.a2s_info(host, port, **a2s_kwargs)
                parsed = query_utils.parse_a2s_info(raw)
                if parsed:
                    if as_json:
                        print(json.dumps({"protocol": "a2s", "port": port, **parsed}))
                        return
                    print(
                        "Server info (A2S on port {port}):\n"
                        "  Protocol    : A2S\n"
                        "  Name        : {name}\n"
                        "  Map         : {map}\n"
                        "  Folder      : {folder}\n"
                        "  Game        : {game}\n"
                        "  App ID      : {appid}\n"
                        "  Players     : {players}/{max_players}"
                        " ({bots} bots)".format(port=port, **parsed)
                    )
                else:
                    if as_json:
                        print(json.dumps({"protocol": "a2s", "port": port}))
                        return
                    print("Server is responding (A2S on port {}), "
                          "but details could not be parsed.".format(port))
                return
            except query_utils.QueryError as exc:
                if wake_hook is not None:
                    try:
                        delay = wake_hook(self)
                    except Exception:
                        delay = None
                    else:
                        time.sleep(delay if isinstance(delay, (int, float)) else 1.0)
                    try:
                        raw = query_utils.a2s_info(host, port, **a2s_kwargs)
                        parsed = query_utils.parse_a2s_info(raw)
                        if parsed:
                            if as_json:
                                print(json.dumps({"protocol": "a2s", "port": port, **parsed}))
                                return
                            print(
                                "Server info (A2S on port {port}):\n"
                                "  Protocol    : A2S\n"
                                "  Name        : {name}\n"
                                "  Map         : {map}\n"
                                "  Folder      : {folder}\n"
                                "  Game        : {game}\n"
                                "  App ID      : {appid}\n"
                                "  Players     : {players}/{max_players}"
                                " ({bots} bots)".format(port=port, **parsed)
                            )
                        else:
                            if as_json:
                                print(json.dumps({"protocol": "a2s", "port": port}))
                                return
                            print("Server is responding (A2S on port {}), "
                                  "but details could not be parsed.".format(port))
                        return
                    except query_utils.QueryError as retry_exc:
                        exc = retry_exc
                if console_info:
                    if as_json:
                        print(json.dumps({"protocol": "console", "port": port, **console_info}))
                        return
                    print(
                        "Server info (console status on port {port}):\n"
                        "  Name        : {name}\n"
                        "  Map         : {map}\n"
                        "  Version     : {version}\n"
                        "  Players     : {players}/{max_players}"
                        " ({bots} bots)".format(port=port, **console_info)
                    )
                    return
                if _explicit:
                    # A2S failed on the dedicated query port — try TCP on the
                    # game port before giving up.
                    try:
                        _game_port = int(self.data["port"])
                        _ms = query_utils.tcp_ping(host, _game_port)
                        if as_json:
                            print(
                                json.dumps(
                                    {
                                        "protocol": "tcp",
                                        "port": _game_port,
                                        "latency_ms": round(_ms, 1),
                                        "a2s_error": str(exc),
                                    }
                                )
                            )
                            return
                        print(
                            "Server port is open (TCP ping on port {} \u2014 {:.1f} ms)."
                            "  No further details available.".format(_game_port, _ms)
                        )
                        return
                    except query_utils.QueryError:
                        pass
                    raise ServerError("Info query failed: " + str(exc))
                # Default heuristic: fall through to TCP
                host = runtime_module.resolve_query_host(self)
                port = int(self.data["port"])

        if protocol == "soldat":
            try:
                parsed = query_utils.soldat_info(host, port, timeout=10.0)
                if as_json:
                    print(json.dumps({"protocol": "soldat", "port": port, **parsed}))
                    return
                print(
                    "Server info (Soldat status on port {port}):\n"
                    "  Map         : {map}\n"
                    "  Players     : {players}".format(port=port, **parsed)
                )
                if parsed.get("gamemode"):
                    print("  Gamemode    : " + parsed["gamemode"])
                return
            except query_utils.QueryError as exc:
                raise ServerError("Info query failed: " + str(exc))

        if protocol == "squad_rcon":
            try:
                result = query_utils.squad_rcon_info(
                    host, port, self.data.get("adminpassword", ""), timeout=30.0)
                if as_json:
                    print(json.dumps({"protocol": "squad_rcon", "port": port, **result}))
                    return
                print("Server info (Squad RCON on port {}):\n"
                      "  Name        : {}\n  Map         : {}\n"
                      "  Layer       : {}\n  Players     : {}/{}".format(
                          port, result.get("name", "unknown"), result["map"],
                          result["layer"], result["players"], result["max_players"]))
                return
            except query_utils.QueryError as exc:
                raise ServerError("Info query failed: " + str(exc))

        if protocol == "source_rcon":
            try:
                result = query_utils.source_rcon_info(
                    host,
                    port,
                    self.data.get("adminpassword", ""),
                    timeout=30.0,
                    retries=2,
                    retry_delay=2.0,
                )
                payload = {"protocol": "source_rcon", "port": port, **result}
                if as_json:
                    print(json.dumps(payload))
                    return
                players = result.get("players")
                print(
                    "Server info (Source RCON on port {}):\n"
                    "  Players     : {}".format(
                        port, "unknown" if players is None else players
                    )
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError("Info query failed: " + str(exc))

        if protocol == "quake2":
            try:
                parsed = query_utils.quake2_status(host, port, timeout=10.0)
                if as_json:
                    print(json.dumps({"protocol": "quake2", "port": port, **parsed}))
                    return
                print(
                    "Server info (Quake II status on port {port}):\n"
                    "  Name        : {name}\n"
                    "  Map         : {map}\n"
                    "  Players     : {players}/{max_players}".format(port=port, **parsed)
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError("Info query failed: " + str(exc))

        if protocol == "quakeworld":
            try:
                parsed = query_utils.quakeworld_status(host, port, timeout=10.0)
                if as_json:
                    print(json.dumps({"protocol": "quakeworld", "port": port, **parsed}))
                    return
                print(
                    "Server info (QuakeWorld status on port {port}):\n"
                    "  Name       : {name}\n"
                    "  Map        : {map}\n"
                    "  Players    : {players}/{max_players}".format(port=port, **parsed)
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError("Info query failed: " + str(exc))

        if protocol == "http_status":
            try:
                _, result = _query_http_status_payload(
                    query_utils,
                    host,
                    port,
                    server=self,
                )
                if as_json:
                    print(json.dumps({"protocol": "http_status", "port": port, **result}))
                    return

                lines = [
                    "Server info (HTTP status API on port {}):".format(port),
                    "  Status      : {}".format(result.get("status", "")),
                    "  Players     : {}".format(result.get("player_count", "?")),
                ]
                player_names = result.get("player_names")
                if isinstance(player_names, list) and player_names:
                    lines.append(
                        "  Online      : {}".format(
                            ", ".join(str(name) for name in player_names)
                        )
                    )
                print("\n".join(lines))
                return
            except query_utils.QueryError as exc:
                raise ServerError("Info query failed: " + str(exc))

        if protocol == "robust_status":
            try:
                _, result = _query_robust_status_payload(query_utils, host, port)
                if as_json:
                    print(json.dumps({"protocol": "robust_status", "port": port, **result}))
                    return

                lines = [
                    "Server info (Robust status API on port {}):".format(port),
                    "  Name        : {}".format(result.get("name", "")),
                    "  Players     : {}".format(result.get("players", "?")),
                ]
                description = result.get("description")
                if description not in (None, ""):
                    lines.append("  Description : {}".format(description))
                connect_address = result.get("connect_address")
                if connect_address not in (None, ""):
                    lines.append("  Connect     : {}".format(connect_address))
                auth_mode = result.get("auth", {}).get("mode")
                if auth_mode not in (None, ""):
                    lines.append("  Auth        : {}".format(auth_mode))
                build = result.get("build", {})
                version = ""
                if isinstance(build, MappingABC):
                    version = build.get("version") or build.get("engine_version") or ""
                if version:
                    lines.append("  Version     : {}".format(version))
                tags = result.get("tags")
                if detailed and isinstance(tags, list) and tags:
                    lines.append("  Tags        : {}".format(", ".join(str(tag) for tag in tags)))
                print("\n".join(lines))
                return
            except query_utils.QueryError as exc:
                raise ServerError("Info query failed: " + str(exc))

        if protocol == "quake":
            try:
                qinfo = query_utils.quake_status(host, port, timeout=10.0)
                if as_json:
                    print(json.dumps({"protocol": "quake", "port": port, **qinfo}))
                    return
                print(
                    "Server info (Quake status on port {port}):\n"
                    "  Name       : {name}\n"
                    "  Map        : {map}\n"
                    "  Players    : {players}/{max_players}".format(port=port, **qinfo)
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError("Info query failed: " + str(exc))

        if protocol == "ut3":
            try:
                query_utils.ut3_status(host, port, timeout=10.0)
                if as_json:
                    print(json.dumps({"protocol": "ut3", "port": port}))
                    return
                print(
                    "Server is responding (UT3/GameSpy4 query on port {})."
                    "  No further details available.".format(port)
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError("Info query failed: " + str(exc))

        if protocol == "terraria":
            try:
                result = query_utils.terraria_info(host, port, timeout=10.0)
                if as_json:
                    print(
                        json.dumps(
                            {"protocol": "terraria", "port": port, **result}
                        )
                    )
                    return
                print(
                    "Server info (Terraria handshake on port {}):\n"
                    "  Response    : {}".format(port, result["response"])
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError("Info query failed: " + str(exc))

        if protocol == "ts3":
            get_creds = getattr(self.module, "get_query_credentials", None)
            login_creds = get_creds(self) if callable(get_creds) else None
            try:
                ts3info = query_utils.ts3_serverinfo(host, port, login=login_creds)
                channels = ts3info.get("channels", [])
                channels_count = len(channels)
                if as_json:
                    if detailed:
                        print(json.dumps({"protocol": "ts3", "port": port, **ts3info}))
                    else:
                        summary = {k: v for k, v in ts3info.items() if k != "channels"}
                        summary["channels_count"] = channels_count
                        print(json.dumps({"protocol": "ts3", "port": port, **summary}))
                    return
                print(
                    "Server info (TS3 ServerQuery on port {port}):\n"
                    "  Name     : {name}\n"
                    "  Clients  : {clients_online}/{max_clients}\n"
                    "  Version  : {version}\n"
                    "  Platform : {platform}\n"
                    "  Uptime   : {uptime}s".format(port=port, **ts3info)
                )
                if detailed:
                    if channels:
                        print("  Channels : {} channel(s)".format(channels_count))
                        for ch in channels:
                            print("    [{id}] {name}".format(**ch))
                    else:
                        print("  Channels : (none)")
                else:
                    print(
                        "  Channels : {} channel(s)  "
                        "(use --detailed to list)".format(channels_count)
                    )
                return
            except query_utils.QueryError:
                # No credentials or authentication failed — fall back to TCP ping.
                pass

        if protocol == "udp":
            try:
                ms = query_utils.udp_ping(host, port)
                if as_json:
                    print(json.dumps({"protocol": "udp", "port": port, "latency_ms": round(ms, 1)}))
                    return
                print(
                    "Server port is open (UDP ping on port {} - {:.1f} ms)."
                    "  No further details available.".format(port, ms)
                )
                return
            except query_utils.QueryError as exc:
                raise ServerError("Server does not appear to be responding: " + str(exc))

        # TCP fallback
        try:
            ms = query_utils.tcp_ping(host, port)
            if as_json:
                print(json.dumps({"protocol": "tcp", "port": port, "latency_ms": round(ms, 1)}))
                return
            print(
                "Server port is open (TCP ping on port {} \u2014 {:.1f} ms)."
                "  No further details available.".format(port, ms)
            )
        except query_utils.QueryError as exc:
            raise ServerError("Server does not appear to be responding: " + str(exc))

    def dump(self):
        """Dump of the data in the data store"""
        print(self.data.prettydump())

    def _mark_port_policy(self, key, policy):
        """Record whether a claim key is explicit or default-owned."""

        policies = dict(self.data.get("port_claim_policy", {}))
        key = str(key)
        if policies.get(key) == policy:
            return False
        policies[key] = policy
        self.data["port_claim_policy"] = policies
        return True

    def _is_claim_affecting_set_key(self, key):
        """Return whether a top-level datastore key changes the claimed endpoint set."""

        key = str(key).lower()
        return port_manager.is_port_key(key) or key in (
            "bindaddress",
            "publicip",
            "externalip",
            "hostip",
        )

    def _claim_affecting_value_snapshot(self, payload):
        """Return a deep-copied snapshot of top-level claim-affecting values."""

        snapshot = {}
        for key, value in dict(payload).items():
            key_name = str(key).lower()
            if self._is_claim_affecting_set_key(key_name) or key_name == "ports":
                snapshot[key_name] = copy.deepcopy(value)
        return snapshot

    def _explicit_setup_port_keys(self, args, kwargs):
        """Return setup argument names that were explicitly provided as port keys."""

        explicit = set()
        spec = self.get_command_args("setup")
        for value, arg_spec in zip(args, getattr(spec, "optionalarguments", ())):
            if value is None:
                continue
            key = str(arg_spec.name).lower()
            if port_manager.is_port_key(key):
                explicit.add(key)
        for key, value in kwargs.items():
            if value is None:
                continue
            key = str(key).lower()
            if port_manager.is_port_key(key):
                explicit.add(key)
        return explicit

    def _interactive_setup_explicit_keys(self, before, after):
        """Return claim keys changed by interactive configure() prompts."""

        explicit = set()
        current = self._claim_affecting_value_snapshot(after)
        for key in set(before) | set(current):
            if before.get(key) != current.get(key):
                explicit.add(str(key).lower())
        return explicit

    def _format_recommended_port_set(self, recommendation):
        """Return a compact display string for a port-shift recommendation."""

        if recommendation is None:
            return None
        values = getattr(recommendation, "values", None)
        if not values:
            return None
        return ", ".join(f"{key}={value}" for key, value in sorted(values.items()))

    def _build_port_conflict_error(self, prefix, conflicts, recommendation=None):
        """Return a user-facing error message for detected port conflicts."""

        message = prefix + port_manager.describe_conflicts(conflicts)
        recommended = self._format_recommended_port_set(recommendation)
        if recommended is not None:
            message += "\nRecommended free port set: " + recommended
        return message

    def _resolve_setup_port_claims(self, explicit_keys):
        """Persist setup-time port policy and auto-shift default-owned claims."""

        claim_set = port_manager.collect_claim_set(self)
        if not claim_set.shift_group_keys:
            return

        changed = False
        existing_policies = dict(self.data.get("port_claim_policy", {}))
        effective_explicit_keys = set()
        for key in claim_set.shift_group_keys:
            key_name = str(key)
            current_policy = existing_policies.get(key_name)
            if current_policy == "explicit" or key_name.lower() in explicit_keys:
                policy = "explicit"
            else:
                policy = "default"
            changed = self._mark_port_policy(key, policy) or changed
            if policy == "explicit":
                effective_explicit_keys.add(key_name.lower())

        conflicts = port_manager.detect_conflicts(self)
        if not conflicts:
            if changed:
                self.data.save()
            return

        recommendation = port_manager.recommend_shift(self)
        if effective_explicit_keys:
            raise ServerError(
                self._build_port_conflict_error(
                    "Can't complete setup because explicit port choices conflict: ",
                    conflicts,
                    recommendation,
                )
            )
        if recommendation is None:
            raise ServerError(
                self._build_port_conflict_error(
                    "Can't complete setup because claimed ports conflict: ",
                    conflicts,
                )
            )

        for key, value in recommendation.values.items():
            self.data[key] = value
        self.data.save()
        print(
            "Warning: shifted claimed port set by "
            + f"{recommendation.offset:+d}"
            + " to avoid collisions."
        )

    def _assert_start_ports_available(self):
        """Raise when the current server claim set is not startable."""

        conflicts = port_manager.detect_conflicts(self)
        if conflicts:
            raise ServerError(
                "Can't start server because claimed ports are not free: "
                + port_manager.describe_conflicts(conflicts)
            )

    def _is_claim_affecting_key_path(self, key_path):
        """Return whether a parsed set path changes the claimed endpoint set."""

        if len(key_path) == 0:
            return False
        top_level_key = str(key_path[0]).lower()
        return top_level_key == "ports" or (
            len(key_path) == 1 and self._is_claim_affecting_set_key(top_level_key)
        )

    def _apply_set_value(self, data, types, key, value):
        """Apply a parsed set mutation into *data*."""

        for t, el in zip(types[1:], key[:-1]):
            if el is None:
                print("Appending", el, t)
                data.append(t())
                data = data[-1]
            else:
                if isinstance(data, MappingABC) and el not in data:
                    print("Adding as absent", el, t)
                    data[el] = t()
                data = data[el]
        if value == "DELETE":
            del data[key[-1]]
        elif key[-1] is None:
            data.append(value)
        else:
            data[key[-1]] = value

    def _run_set_sync_hooks(self, key, *args, **kwargs):
        """Run any module hooks that keep real server config aligned after ``set``."""

        top_level_key = str(key[0]).lower() if key else None
        sync_fn = getattr(self.module, "sync_server_config", None)
        if sync_fn is not None:
            configured_keys = getattr(self.module, "config_sync_keys", None)
            if configured_keys is None:
                configured_keys = getattr(self.module, "set_sync_keys", None)
            if configured_keys is not None:
                normalized_keys = {str(config_key).lower() for config_key in configured_keys}
                should_sync = top_level_key in normalized_keys
            else:
                should_sync = False
            if should_sync:
                sync_fn(self)

        postset_fn = getattr(self.module, "postset", None)
        if postset_fn is not None:
            postset_fn(self, key, *args, **kwargs)

    def doset(  # pylint: disable=keyword-arg-before-vararg
        self,
        key=None,
        *args,
        list_settings=False,
        describe=False,
        values=False,
        verbose=False,
        **kwargs,
    ):
        """Set a value in the data store or inspect schema-backed setting metadata."""
        if list_settings:
            self._print_setting_schema_list(verbose=verbose)
            return
        if describe:
            if key is None:
                raise ServerError("Error: set --describe requires a key")
            try:
                self._print_setting_schema_description(key)
            except KeyResolutionError as ex:
                raise ServerError(str(ex))
            return
        if values:
            if key is None:
                raise ServerError("Error: set --values requires a key")
            try:
                self._print_setting_schema_values(key)
            except KeyResolutionError as ex:
                raise ServerError(str(ex))
            return
        if key is None:
            raise ServerError("Error: set requires a key")

        if key.split(".", 1)[0] == "steam_auth_profile":
            if key != "steam_auth_profile" or len(args) != 1 or kwargs:
                raise ServerError("Use set steam_auth_profile NAME or set steam_auth_profile DELETE")
            value = args[0]
            if value == "DELETE":
                self.data.pop("steam_auth_profile", None)
            else:
                assets_module.validate_profile_reference(self, value)
                self.data["steam_auth_profile"] = value
            self.data.save()
            return

        resolved = None
        schema = self.get_setting_schema()
        if schema:
            try:
                resolved = resolve_requested_key(key, schema)
            except KeyResolutionError as ex:
                if "Ambiguous setting key" in str(ex):
                    raise ServerError(str(ex))
                resolved = None
        effective_key = resolved.storage_key if resolved is not None else key
        types, key = _parsekey(effective_key)
        runtime_managed_key = runtime_module.handles_set_key(key)
        if runtime_managed_key:
            try:
                value = runtime_module.validate_set_value(self, key, *args)
            except runtime_module.RuntimeError as ex:
                raise ServerError(str(ex))
        else:
            value = self.module.checkvalue(self, key, *args, **kwargs)
        claim_affecting_key_path = (
            value != "DELETE" and self._is_claim_affecting_key_path(key)
        )
        if claim_affecting_key_path:
            candidate_data = copy.deepcopy(dict(self.data))
            self._apply_set_value(candidate_data, types, key, value)
            candidate_server = SimpleNamespace(
                name=self.name,
                data=candidate_data,
                module=self.module,
            )
            conflicts = port_manager.detect_conflicts(candidate_server)
            if conflicts:
                raise ServerError(
                    self._build_port_conflict_error(
                        "Can't set claim-affecting value because it conflicts: ",
                        conflicts,
                        port_manager.recommend_shift(candidate_server),
                    )
                )
        self._apply_set_value(self.data, types, key, value)
        self._run_set_sync_hooks(key, *args, **kwargs)
        if (
            len(key) == 1
            and value != "DELETE"
            and port_manager.is_port_key(key[-1])
        ):
            self._mark_port_policy(key[-1], "explicit")
        if runtime_managed_key:
            runtime_module.sync_runtime_metadata(self, save=False)
        self.data.save()

    def activate(self, start=True):
        """Start the server if wanted and needed, then enable it in crontab.

        The crontab is checked before starting, and only written once the start
        has succeeded, so a server that fails to start is not registered to
        start at boot.
        """
        if not _CRON_SAFE_NAME.fullmatch(self.name):
            raise ServerError(
                "Cannot activate a server whose name has characters other than "
                "letters, digits, '.', '_' and '-': cron would run them as shell code"
            )
        try:
            crontab.CronTab(user=True)
        except OSError as ex:
            raise CrontabError(self.name, ex) from ex
        if start and not runtime_module.check_server_running(self):
            self.start()
        try:
            self._add_boot_entry()
        except OSError as ex:
            running = start or runtime_module.check_server_running(self)
            raise CrontabError(self.name, ex, running) from ex

    def _add_boot_entry(self):
        """Add this server to the start-on-boot line of the user's crontab."""
        from core import program

        programpath = program.PATH
        ct = crontab.CronTab(user=True)
        jobs = (
            (job, _parsecmd(job.command.split()))
            for job in ct
            if job.is_enabled()
            and job.slices.special == "@reboot"
            and job.command.startswith(programpath)
        )
        jobs = [
            (job, cmd[1])
            for job, cmd in jobs
            if cmd[0] == programpath and cmd[2:] == ["start"]
        ]
        if any(self.name in servers for job, servers in jobs):
            print("Server is already active. Can't activate again")
        elif len(jobs) > 0:
            job, servers = jobs[0]
            servers.append(self.name)
            job.command = (
                programpath
                + " "
                + str(len(servers))
                + " "
                + " ".join(servers)
                + " start"
            )
            ct.write()
        else:
            ct.new(command=programpath + " " + self.name + " start").every_reboot()
            ct.write()

    def deactivate(self, stop=True):
        """Check the crontab, stop the server if wanted, then remove it from start-on-boot."""
        from core import program

        programpath = program.PATH
        try:
            ct = crontab.CronTab(user=True)
        except OSError as ex:
            raise CrontabError(self.name, ex, action="deactivate") from ex
        if stop and runtime_module.check_server_running(self):
            self.stop()
        jobs = (
            (job, _parsecmd(job.command.split()))
            for job in ct
            if job.is_enabled()
            and job.slices.special == "@reboot"
            and job.command.startswith(programpath)
        )
        jobs = [
            (job, cmd[1])
            for job, cmd in jobs
            if cmd[0] == programpath and self.name in cmd[1] and cmd[2:] == ["start"]
        ]
        if len(jobs) == 0:
            print(self.name + " was not activated")
        else:
            for job, servers in jobs:
                if len(servers) == 1:
                    ct.remove(job)
                else:
                    servers.remove(self.name)
                    job.command = (
                        programpath
                        + " "
                        + str(len(servers))
                        + " "
                        + " ".join(servers)
                        + " start"
                    )
            try:
                ct.write()
            except OSError as ex:
                raise CrontabError(self.name, ex, action="deactivate") from ex


def _parsekeyelement(el):
    """Parse one element of a dotted `set` path into a list or mapping key."""
    if el == "APPEND":
        return list, None
    elif el.isdigit():
        return list, int(el)
    else:
        return dict, str(el)


def _parsekey(key):
    """Parse a dotted `set` key into the nested elements needed for traversal."""
    return zip(*(_parsekeyelement(el) for el in key.split(".")))


def _parsecmd(cmd):
    """Parse a raw command vector into command name, server list, and arguments."""
    if cmd[1].isdigit():
        count = int(cmd[1])
        return [cmd[0], cmd[2 : 2 + count]] + cmd[2 + count :]
    return [cmd[0], [cmd[1]]] + cmd[2:]

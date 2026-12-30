from __future__ import annotations

import contextlib
import io
import json
import sys
from typing import Any

from utils.cmdparse import cmdparse


def _serialize_argspec(arg_spec: Any, *, required: bool) -> dict[str, Any]:
    return {
        "name": str(getattr(arg_spec, "name", "ARG")),
        "description": str(getattr(arg_spec, "description", "")),
        "required": required,
    }


def read_module_commands(server_id: str):
    from server.server import Server

    server = Server(server_id)
    commands = []
    default_commands = set(getattr(server, "default_commands", ()))
    for command_name in server.module.commands:
        if command_name in default_commands:
            continue
        command_args = server.get_command_args(command_name)
        if command_args is None:
            continue
        commands.append(
            {
                "name": command_name,
                "description": server.get_command_description(command_name) or "",
                "repeatable": command_args.repeatable,
                "options": [{"shortForms": ["-" + flag for flag in option.shortforms],
                             "longForms": ["--" + flag for flag in option.longforms],
                             "description": option.description, "valueName": option.argument}
                            for option in command_args.options],
                "requiredArguments": [
                    _serialize_argspec(arg_spec, required=True)
                    for arg_spec in getattr(command_args, "requiredarguments", ())
                ],
                "optionalArguments": [
                    _serialize_argspec(arg_spec, required=False)
                    for arg_spec in getattr(command_args, "optionalarguments", ())
                ],
            }
        )

    return {
        "serverId": server.name,
        "moduleId": str(server.data.get("module", "")),
        "commands": commands,
    }


def _load_declared_command(server_id, command_name):
    from server.server import Server
    server = Server(server_id)
    if command_name not in server.module.commands or command_name in server.default_commands:
        raise ValueError("Unsupported module command")
    return server


def _execute(server, command_name, args):
    try:
        spec = server.get_command_args(command_name)
        if spec is None:
            raise cmdparse.OptionError("Missing command declaration")
        positional, options = cmdparse.parse(args, spec)
    except cmdparse.OptionError:
        print("The arguments do not match this game command's declaration.", file=sys.stderr)
        return 2
    try:
        server.run_command(command_name, *positional, **options)
    except Exception:
        print("The game module command failed. Check its server logs.", file=sys.stderr)
        return 1
    return 0


def run_module_command(server_id: str, command_name: str, args: list[str], *, stream=False):
    # Old profile migrations and module loading can print private diagnostics.
    # Only the selected game operation's output belongs in the job.
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        server = _load_declared_command(server_id, command_name)
    if stream:
        for output in (sys.stdout, sys.stderr):
            if hasattr(output, "reconfigure"):
                output.reconfigure(line_buffering=True)
        return _execute(server, command_name, args)
    stdout_buffer, stderr_buffer = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout_buffer), contextlib.redirect_stderr(stderr_buffer):
        code = _execute(server, command_name, args)
    return {"serverId": server.name, "command": command_name, "args": list(args),
            "success": code == 0, "exitCode": code,
            "stdout": stdout_buffer.getvalue(), "stderr": stderr_buffer.getvalue()}


def main(argv: list[str]):
    if len(argv) < 2:
        raise RuntimeError(
            "Usage: alphagsm desktop module-commands <read|run> <server-id> [command] [args-json]"
        )

    command = argv[0]
    server_id = argv[1]
    if command == "read":
        return read_module_commands(server_id)
    if command in ("run", "stream"):
        if len(argv) < 4:
            raise RuntimeError("run requires <command> and <args-json>")
        args = json.loads(argv[3])
        if not isinstance(args, list):
            raise RuntimeError("args-json must decode to a JSON array")
        return run_module_command(server_id, argv[2], [str(value) for value in args], stream=command == "stream")

    raise RuntimeError(f"Unsupported helper command: {command}")

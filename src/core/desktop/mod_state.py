from __future__ import annotations

from typing import Any


def _jsonify(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(key): _jsonify(inner) for key, inner in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonify(inner) for inner in value]
    return str(value)


def _save_server_data(server: Any) -> None:
    save = getattr(server.data, "save", None)
    if callable(save):
        save()


def _resolve_server_mod_state(server_id: str) -> tuple[Any, dict[str, Any], bool]:
    from server.server import Server

    server = Server(server_id)
    ensure_mod_state = getattr(server.module, "ensure_mod_state", None)
    if callable(ensure_mod_state):
        mods = ensure_mod_state(server)
    else:
        mods = server.data.get("mods")

    supports_mod = "mod" in getattr(server.module, "commands", ())
    if mods is None:
        mods = {}
    return server, mods, supports_mod


def _build_payload(server: Any, mods: dict[str, Any], supports_mod: bool) -> dict[str, Any]:
    return {
        "serverId": server.name,
        "moduleId": str(server.data.get("module", "")),
        "supportsMod": supports_mod,
        "enabled": bool(mods.get("enabled", True)),
        "autoapply": bool(mods.get("autoapply", True)),
        "desired": _jsonify(mods.get("desired", {})),
        "installed": _jsonify(mods.get("installed", [])),
        "lastApply": mods.get("last_apply"),
        "errors": [str(entry) for entry in mods.get("errors", [])],
    }


def _remove_desired_entry(server: Any, mods: dict[str, Any], source: str, raw_index: str) -> None:
    try:
        index = int(raw_index)
    except ValueError as exc:
        raise RuntimeError(f"Desired mod index must be an integer, got '{raw_index}'.") from exc

    if index < 0:
        raise RuntimeError("Desired mod index must be zero or greater.")

    desired = mods.setdefault("desired", {})
    entries = desired.get(source)
    if not isinstance(entries, list):
        raise RuntimeError(f"Desired mod source '{source}' is not available for this server.")

    if index >= len(entries):
        raise RuntimeError(
            f"Desired mod index {index} is out of range for source '{source}'."
        )

    entries.pop(index)
    _save_server_data(server)


def main(argv: list[str]):
    if len(argv) < 1:
        raise RuntimeError(
            "Usage: alphagsm desktop mod-state <server-id> [read|remove <source> <index>]"
        )

    server_id = argv[0]
    action = argv[1] if len(argv) > 1 else "read"

    server, mods, supports_mod = _resolve_server_mod_state(server_id)

    if action == "remove":
        if not supports_mod:
            raise RuntimeError("This server module does not expose AlphaGSM mod support.")
        if len(argv) < 4:
            raise RuntimeError(
                "Usage: alphagsm desktop mod-state <server-id> remove <source> <index>"
            )
        _remove_desired_entry(server, mods, argv[2], argv[3])
    elif action != "read":
        raise RuntimeError(f"Unsupported mod state helper action '{action}'.")

    return _build_payload(server, mods, supports_mod)

from __future__ import annotations

import json
from typing import Any


def _to_json_compatible(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(key): _to_json_compatible(inner) for key, inner in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_to_json_compatible(inner) for inner in value]
    return str(value)


def _display_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple, set)):
        return json.dumps(_to_json_compatible(value), separators=(",", ":"), sort_keys=True)
    return str(value)


def _build_payload(server):
    from server.settable_keys import get_effective_aliases

    schema = server.get_setting_schema()
    settings = []
    for _, spec in sorted(schema.items(), key=lambda item: str(item[1].canonical_key)):
        storage_key = spec.storage_key or spec.canonical_key
        current_value = server.data.get(storage_key)
        settings.append(
            {
                "canonicalKey": spec.canonical_key,
                "storageKey": storage_key,
                "description": spec.description,
                "valueType": spec.value_type,
                "applyTo": list(spec.apply_to),
                "aliases": list(get_effective_aliases(spec, schema)),
                "secret": bool(spec.secret),
                "examples": list(spec.examples),
                "hasValue": storage_key in server.data,
                "currentValue": _to_json_compatible(current_value),
                "displayValue": _display_value(current_value),
            }
        )

    return {
        "serverId": server.name,
        "moduleId": str(server.data.get("module", "")),
        "settings": settings,
    }


def read_settings(server_id: str):
    from server.server import Server

    return _build_payload(Server(server_id))


def write_setting(server_id: str, key: str, value: str):
    from server.server import Server
    from server.settable_keys import resolve_requested_key

    server = Server(server_id)
    resolved = resolve_requested_key(key, server.get_setting_schema())
    server.doset(key, value)
    storage_key = resolved.storage_key
    current_value = server.data.get(storage_key)
    return {
        "serverId": server.name,
        "canonicalKey": resolved.canonical_key,
        "storageKey": storage_key,
        "success": True,
        "currentValue": _to_json_compatible(current_value),
        "displayValue": _display_value(current_value),
    }


def main(argv: list[str]):
    if len(argv) < 2:
        raise RuntimeError("Usage: alphagsm desktop settings <read|write> <server-id> [key] [value]")

    command = argv[0]
    server_id = argv[1]
    if command == "read":
        return read_settings(server_id)
    if command == "write":
        if len(argv) < 4:
            raise RuntimeError("write requires <key> and <value>")
        return write_setting(server_id, argv[2], argv[3])

    raise RuntimeError(f"Unsupported helper command: {command}")

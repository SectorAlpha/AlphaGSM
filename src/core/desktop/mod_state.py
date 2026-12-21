from __future__ import annotations

import re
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


# Display labels for the positional forms supported by the AlphaGSM mod CLI.
# Availability comes from the selected module's own command declaration.
_MOD_FIELDS = {
    "curated": ("Curated manifest", "Family or manifest ID", "Channel"),
    "manifest": ("Curated manifest", "Family or manifest ID", "Channel"),
    "url": ("Direct download", "Download URL", "Filename override"),
    "gamebanana": ("GameBanana", "GameBanana item ID", None),
    "moddb": ("Mod DB", "Mod DB page URL", None),
    "workshop": ("Steam Workshop item", "Workshop item ID or URL", None),
    "workshop-collection": ("Steam Workshop collection", "Workshop collection ID or URL", None),
    "community": ("Community resource", "Community resource page URL", None),
}


def _declared_choices(description: str) -> list[str]:
    return re.split(r",\s*(?:or\s+)?|\s+or\s+", description.strip())


def _mod_sources(spec: Any) -> list[dict]:
    if spec is None or [arg.name for arg in spec.requiredarguments] != ["ACTION"]:
        return []
    args = list(spec.optionalarguments)
    if [arg.name for arg in args] not in (["SOURCE", "IDENTIFIER"], ["SOURCE", "IDENTIFIER", "EXTRA"]):
        return []
    # Support the finite SOURCE grammar of existing game modules. Do not interpret
    # free-form descriptions or infer CLI operations from saved state bucket names.
    tokens = _declared_choices(args[0].description)
    ids = ["curated" if token == "manifest/curated" else token for token in tokens]
    if any(key not in _MOD_FIELDS for key in ids):
        return []
    sources = []
    for key in dict.fromkeys(ids):
        label, identifier, extra = _MOD_FIELDS[key]
        if len(ids) == 1 and key == "url":
            identifier = args[1].description
        fields = [{"id": "identifier", "label": identifier, "required": True}]
        if extra and len(args) == 3:
            fields.append({"id": "extra", "label": extra, "required": False})
        sources.append({"id": key, "label": label, "fields": fields})
    return sources


def _curated_manifests(registry: Any) -> list[dict]:
    """List selectable family/channels without disclosing download URLs or paths."""
    results = []
    for family, metadata in sorted(registry.families.items()):
        if not isinstance(metadata, dict) or not isinstance(metadata.get("releases"), dict):
            continue
        channels = []
        for channel in sorted(metadata["releases"]):
            try:
                registry.resolve_with_dependencies(family, channel)
            except RuntimeError:
                continue
            channels.append(channel)
        if channels:
            default = metadata.get("default")
            results.append({"id": family, "defaultChannel": default if default in channels else None,
                            "channels": channels})
    return results


def mod_capabilities(server: Any, supported: bool) -> dict:
    result = {"actions": [], "addSources": [], "curatedManifests": []}
    if not supported:
        return result
    module = server.module
    handler = getattr(module, "command_functions", {}).get("mod")
    if not callable(handler):
        return result
    spec = getattr(module, "command_args", {}).get("mod")
    sources = _mod_sources(spec)
    if not sources:
        return result
    # The established generic "mod action" contract implements list, add, apply,
    # cleanup. Native Workshop explicitly enumerates its choices instead.
    actions = ["list", "add", "apply", "cleanup"]
    if spec.requiredarguments[0].description != "mod action":
        declared = _declared_choices(spec.requiredarguments[0].description)
        if any(action not in (*actions, "remove") for action in declared):
            return result
        actions = [action for action in actions if action in declared]
    result["actions"] = [name for name in ("list", "add", "removeDesired", "apply", "cleanup")
                         if name in actions or name == "removeDesired"]
    if "add" not in actions:
        return result
    result["addSources"] = sources
    loader = getattr(handler, "curated_mod_registry", None)
    if callable(loader) and any(s["id"] in ("curated", "manifest") for s in sources):
        try:
            result["curatedManifests"] = _curated_manifests(loader(server))
        except (OSError, RuntimeError, ValueError):
            # An unavailable optional registry must leave state and other sources accessible.
            result["curatedManifestsUnavailable"] = True
    return result


def _build_payload(server: Any, mods: dict[str, Any], supports_mod: bool) -> dict[str, Any]:
    return {
        "serverId": server.name,
        "moduleId": str(server.data.get("module", "")),
        "supportsMod": supports_mod,
        "capabilities": mod_capabilities(server, supports_mod),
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

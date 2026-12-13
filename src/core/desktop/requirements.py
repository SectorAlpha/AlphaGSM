"""Read module declarations without creating an instance or running configure.

Only the fixed, nonsecret port/directory/version subset has a guided input today. A
CmdSpec is not an exhaustive prerequisite declaration, so absence of an input
must never become a claim that a game has no additional requirements.
"""
import ast
import contextlib
import importlib
import inspect as introspection
import io
import json
from pathlib import Path


_UNKNOWN = object()


def read_declarations(root, module_id):
    """Read a deliberately narrow set of literal module declarations.

    Runtime hooks can mutate settings or require an installed payload. Parse
    source instead: constants, named constants and no-argument helpers consisting
    only of a literal return are safe to read. Dynamic values remain unknown.
    No module code or hook is executed here.
    """
    module_path = Path(root).joinpath("gamemodules", *module_id.split("."))
    trees = []
    for source in (module_path.with_suffix(".py"), module_path / "__init__.py", module_path / "main.py"):
        try:
            trees.append(ast.parse(source.read_text(encoding="utf-8")))
        except (OSError, SyntaxError, UnicodeError):
            continue
    assignments, functions, runtime_calls = {}, {}, []
    for tree in trees:
        for statement in tree.body:
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    if isinstance(target, ast.Name):
                        assignments[target.id] = statement.value
                        if target.id == "get_runtime_requirements" and isinstance(statement.value, ast.Call):
                            runtime_calls.append(statement.value)
            elif isinstance(statement, ast.FunctionDef):
                functions[statement.name] = statement
                if statement.name == "get_runtime_requirements":
                    runtime_calls.extend(node for node in ast.walk(statement) if isinstance(node, ast.Call))

    def literal(node, seen=()):
        if len(seen) > 12:
            return _UNKNOWN
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name) and node.id in assignments and node.id not in seen:
            return literal(assignments[node.id], (*seen, node.id))
        if isinstance(node, (ast.List, ast.Tuple)):
            return [literal(value, (*seen, "item")) for value in node.elts]
        if isinstance(node, ast.Dict):
            result = {}
            for key, value in zip(node.keys, node.values):
                key, value = literal(key, (*seen, "key")), literal(value, (*seen, "value"))
                if isinstance(key, str) and value is not _UNKNOWN:
                    result[key] = value
            return result
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.args and not node.keywords:
            function = functions.get(node.func.id)
            if function and node.func.id not in seen:
                body = [statement for statement in function.body if not (
                    isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
                    and isinstance(statement.value.value, str))]
                if len(body) == 1 and isinstance(body[0], ast.Return):
                    return literal(body[0].value, (*seen, node.func.id))
        return _UNKNOWN

    def text(value):
        return value if isinstance(value, str) and 0 < len(value) <= 2048 and not any(
            ord(character) < 32 or ord(character) == 127 for character in value) else None

    notices = []

    def add(identifier, kind, title, details):
        details = [value for value in details if text(value)]
        if details:
            notices.append({"id": identifier, "kind": kind, "title": title, "details": details[:12]})

    anonymous = literal(assignments.get("steam_anonymous_login_possible"))
    app_id = literal(assignments.get("steam_app_id"))
    if isinstance(app_id, int) and not isinstance(app_id, bool) and 0 < app_id < 2**32:
        if anonymous is True:
            add("steam-anonymous", "download", "Steam download", [f"Steam app {app_id} declares anonymous downloads."])
        elif anonymous is False:
            add("steam-account", "download", "Steam download account", [
                f"Downloading Steam app {app_id} requires an account with access to this server.",
                "Configure the shared Steam download account in Runtime & Config, under [downloader.steamcmd]. Steam Guard may require separate authentication.",
            ])

    families, dependencies, ports = [], [], []
    for call in runtime_calls:
        name = call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id if isinstance(call.func, ast.Name) else ""
        if name not in ("make_runtime_requirements_builder", "build_runtime_requirements", "get_runtime_requirements"):
            continue
        keywords = {keyword.arg: literal(keyword.value) for keyword in call.keywords if keyword.arg}
        families.append(keywords.get("family"))
        extra = keywords.get("extra", {})
        if isinstance(extra, dict) and isinstance(extra.get("host_dependencies"), list):
            dependencies.extend(extra["host_dependencies"])
        if isinstance(keywords.get("port_definitions"), list):
            ports.extend(keywords["port_definitions"])

    # The generated inventory is declarative fallback evidence, not proof of a
    # working install. Never interpret hook presence or PASSED as compatibility.
    recorded = {}
    try:
        inventory = json.loads(Path(root, "server/module_capabilities.json").read_text(encoding="utf-8"))
        if inventory.get("schema_version") == 1:
            recorded = next((row for row in inventory.get("modules", []) if row.get("module") == module_id), {})
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    if isinstance(recorded.get("runtime"), dict):
        families.append(recorded["runtime"].get("family"))
    if "java" in families:
        add("java", "runtime", "Java runtime", ["This module declares Java. The exact version depends on the selected server version and remains unverified before setup."])
    dependency_details = []
    for dependency in dependencies:
        if not isinstance(dependency, dict):
            continue
        name = text(dependency.get("display_name")) or text(dependency.get("id"))
        if name and name not in dependency_details:
            dependency_details.append(name)
            hint = text(dependency.get("install_hint"))
            if hint:
                dependency_details.append(hint)
    if dependency_details:
        add("host-dependencies", "runtime", "Declared computer dependencies", [
            "These dependencies apply when running directly on this computer. Docker has a separate environment.",
            *dependency_details,
        ])

    provider = functions.get("get_provider_requirements")
    if provider:
        # A literal return is readable even though the actual hook accepts a
        # server. Any other statement makes it dynamic and therefore unknown.
        body = [statement for statement in provider.body if not (
            isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str))]
        requirements = literal(body[0].value) if len(body) == 1 and isinstance(body[0], ast.Return) else _UNKNOWN
        if isinstance(requirements, list):
            for position, requirement in enumerate(requirements[:8]):
                if isinstance(requirement, dict):
                    actions = requirement.get("actions", [])
                    add(f"provider-{position}", "provider", "Publisher setup", [
                        requirement.get("summary"), *(actions if isinstance(actions, list) else []),
                    ])

    port_groups = {}
    labels = {"port": "Game port", "queryport": "Query port", "rconport": "Remote console port", "httpport": "Web port"}
    for port in ports:
        if not isinstance(port, dict) or not text(port.get("key")) or port.get("protocol") not in ("tcp", "udp"):
            continue
        offset = port.get("offset", 0)
        if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= 65535:
            continue
        label = labels.get(port["key"], port["key"])
        label += f" + {offset}" if offset else ""
        protocol = port["protocol"].upper()
        if protocol not in port_groups.setdefault(label, []):
            port_groups[label].append(protocol)
    add("ports", "network", "Declared network ports", [f"{label}: {' / '.join(protocols)}." for label, protocols in port_groups.items()])
    platforms = literal(assignments.get("process_platforms", assignments.get("supported_platforms")))
    if isinstance(platforms, list):
        add("native-platforms", "platform", "Declared native operating systems", [
            ", ".join(value for value in platforms if text(value)),
            "This declaration does not verify this computer's full compatibility or a Docker installation.",
        ])
    if recorded.get("support_state") == "ENABLED (BYO)":
        add("provided-files", "files", "Your own files or configuration", [
            "This module is recorded as requiring files or configuration you supply. Register the server, then follow its setup instructions in Activity.",
        ])
    return notices


def inspect(module_id):
    root = Path(__file__).resolve().parents[2]
    # Module import diagnostics can contain configuration values. Return only
    # known metadata; do not import Server or construct a persisted instance.
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        from server.module_catalog import load_default_module_catalog
        catalog = load_default_module_catalog()
        canonical = catalog.resolve(module_id)
        if canonical not in catalog.canonical_modules:
            raise ValueError("Choose a game from this computer's catalog")
        module = importlib.import_module("gamemodules." + canonical)
        spec = getattr(module, "command_args", {}).get("setup")
        configure = getattr(module, "configure", None)
        parameters = introspection.signature(configure).parameters if callable(configure) else {}
        fields = []
        unsupported = []
        manual = False
        if spec is None:
            manual = True
        else:
            arguments = list(spec.requiredarguments) + list(spec.optionalarguments)
            for position, argument in enumerate(arguments):
                key = argument.name.lower()
                required = position < len(spec.requiredarguments)
                if key == "port" and position == 0 and argument.conversion is int and "port" in parameters:
                    fields.append({"key": "port", "label": "Game port", "description": argument.description,
                                   "valueType": "integer", "required": required})
                elif key == "dir" and argument.conversion is str and "dir" in parameters:
                    positional_dir = (
                        position == 0 or (position == 1 and any(field["key"] == "port" for field in fields)))
                    if not positional_dir:
                        unsupported.append(argument.name)
                        manual = manual or required
                        continue
                    fields.append({"key": "directory", "label": "Installation folder", "description": argument.description,
                                   "valueType": "string", "required": required})
                else:
                    unsupported.append(argument.name)
                    manual = manual or required
            for option in spec.options:
                if option.keyword == "version" and "version" in option.longforms and option.argument is not None and option.conversion is str and "version" in parameters:
                    label = "TShock release tag" if canonical == "terraria.tshock" else "Game version"
                    description = ("Exact upstream release tag, or latest. Unavailable tags fail without installing another release."
                                   if canonical == "terraria.tshock" else option.description)
                    fields.append({"key": "version", "label": label, "description": description,
                                   "valueType": "string", "required": False})
                elif option.keyword != "eula":
                    unsupported.append(str(option.keyword))
        agreement = "minecraftEula" if canonical in ("minecraft.vanilla", "minecraft.paper", "minecraft.custom") and spec and any(
            option.keyword == "eula" and "eula" in option.longforms and option.argument is None and option.value is True
            for option in spec.options
        ) else None
    return {"moduleId": canonical, "requirementsKnown": False, "fields": fields,
            "declarations": read_declarations(root, canonical),
            "nativePrerequisiteIds": list(getattr(module, "native_prerequisite_ids", ())),
            "unsupportedInputs": unsupported, "requiresManualSetup": manual, "agreement": agreement,
            "directoryRequiresPort": any(field["key"] == "port" for field in fields)}

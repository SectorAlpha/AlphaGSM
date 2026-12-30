"""Describe installed game modules without importing game code."""

import ast
from pathlib import Path
import re

from server.module_catalog import load_default_module_catalog
from server.server import _load_disabled_servers


_STEAMCMD_IMPORT = re.compile(r"^(?:import\s+utils\.steamcmd\b|from\s+utils\s+import\s+steamcmd\b|from\s+utils\.steamcmd\s+import\b)", re.M)


def _uses_steamcmd(source):
    if _STEAMCMD_IMPORT.search(source):
        return True
    # Valve modules may inherit their complete installation hook from the
    # factory. Count an actual factory declaration, including aliased imports.
    if "utils.valve_server" not in source:
        return False
    tree = ast.parse(source)
    factories = {alias.asname or alias.name
                 for node in tree.body if isinstance(node, ast.ImportFrom) and node.module == "utils.valve_server"
                 for alias in node.names if alias.name == "define_valve_server_module"}
    return any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
               and node.func.id in factories for node in ast.walk(tree))


def describe_catalog():
    catalog = load_default_module_catalog()
    root = Path(__file__).resolve().parents[2] / "gamemodules"
    install_platforms = {}
    for module in catalog.canonical_modules:
        path = root.joinpath(*module.split("."))
        sources = (path.with_suffix(".py"), path / "__init__.py", path / "main.py")
        if any(source.is_file() and _uses_steamcmd(source.read_text(encoding="utf-8")) for source in sources):
            # The bundled SteamCMD installer supports Linux; the game runtime
            # and its supported operating systems are a separate capability.
            install_platforms[module] = ["linux"]
    return {"modules": catalog.canonical_modules, "aliases": catalog.aliases,
            "disabled": _load_disabled_servers(), "installPlatforms": install_platforms}

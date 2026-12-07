"""Describe installed game modules without importing game code."""

from pathlib import Path
import re

from server.module_catalog import load_default_module_catalog
from server.server import _load_disabled_servers


_STEAMCMD_IMPORT = re.compile(r"^(?:import\s+utils\.steamcmd\b|from\s+utils\s+import\s+steamcmd\b|from\s+utils\.steamcmd\s+import\b)", re.M)


def describe_catalog():
    catalog = load_default_module_catalog()
    root = Path(__file__).resolve().parents[2] / "gamemodules"
    install_platforms = {}
    for module in catalog.canonical_modules:
        path = root.joinpath(*module.split("."))
        sources = (path.with_suffix(".py"), path / "__init__.py", path / "main.py")
        if any(source.is_file() and _STEAMCMD_IMPORT.search(source.read_text(encoding="utf-8")) for source in sources):
            # The bundled SteamCMD installer supports Linux; the game runtime
            # and its supported operating systems are a separate capability.
            install_platforms[module] = ["linux"]
    return {"modules": catalog.canonical_modules, "aliases": catalog.aliases,
            "disabled": _load_disabled_servers(), "installPlatforms": install_platforms}

"""Shared fixtures for the AlphaGSM unit test suite.

This conftest is intentionally self-contained so that ``pytest tests/unit_tests``
works without needing the parent ``tests/conftest.py`` to be loaded first.
"""

import os
import re
import sys
import urllib.request
from pathlib import Path

import pytest

# Ensure src/ is on the path so game modules etc. are importable when pytest
# is invoked directly as ``pytest tests/unit_tests`` without PYTHONPATH=.:src.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_src = str(_REPO_ROOT / "src")
if _src not in sys.path:
    sys.path.insert(0, _src)

os.environ["ALPHAGSM_CONFIG_LOCATION"] = str(_REPO_ROOT / "tests" / "alphagsm-test.conf")

_GAMEMODULE_POP_RE = re.compile(r"sys\.modules\.pop\('gamemodules\.([^']+)'")


def _clear_cached_package_main_modules(test_file):
    """Reset cached package-backed module impls before importing a test module.

    Many generated coverage tests still clear only ``gamemodules.<name>``.
    After the package-backed migration, the real implementation lives in
    ``gamemodules.<name>.main`` and can stay cached across test-module imports,
    bypassing the import-time mocks those tests rely on.
    """

    try:
        source = Path(test_file).read_text(encoding="utf-8")
    except OSError:
        return

    for module_name in set(_GAMEMODULE_POP_RE.findall(source)):
        sys.modules.pop("gamemodules.%s.main" % (module_name,), None)


def pytest_pycollect_makemodule(module_path, parent):
    """Clear cached package submodules before pytest imports a test module."""

    _clear_cached_package_main_modules(module_path)
    return None


def _blocked(name):
    """Return a callable that raises RuntimeError when invoked."""
    def _fail(*args, **kwargs):
        raise RuntimeError(
            f"Network call blocked by tests/unit_tests/conftest.py: {name}() — "
            "add a mock in the test that needs it"
        )
    return _fail


@pytest.fixture(autouse=True)
def _block_network(monkeypatch):
    """Prevent real downloads in every unit test.

    * urllib — raises so tests that need it must supply their own mock.
    * steamcmd — silent no-op so _cov tests get coverage of install/update
      paths without triggering a real SteamCMD download.
    """
    monkeypatch.setattr(
        urllib.request, "urlopen", _blocked("urllib.request.urlopen")
    )
    monkeypatch.setattr(
        urllib.request, "urlretrieve", _blocked("urllib.request.urlretrieve")
    )
    # Workshop imports urlopen directly. Block that alias as well so synthetic
    # addon tests cannot accidentally make real Steam API calls.
    import server.modsupport.workshop as workshop
    import server.modsupport.source_addons as source_addons
    import server.modsupport.workshop_downloads as workshop_downloads
    monkeypatch.setattr(workshop, "urlopen", _blocked("Workshop.urlopen"))
    monkeypatch.setattr(source_addons.workshop_provider, "urlopen", _blocked("Workshop.urlopen"))
    monkeypatch.setattr(workshop_downloads.workshop, "urlopen", _blocked("Workshop.urlopen"))
    try:
        import utils.steamcmd as _sc
        monkeypatch.setattr(_sc, "download", lambda *a, **kw: None)
        monkeypatch.setattr(_sc, "install_steamcmd", lambda *a, **kw: None)
        monkeypatch.setattr(
            _sc, "get_autoupdate_script",
            lambda name, path, app_id, force=False, mod=None: "/dev/null",
        )
    except ImportError:
        pass


@pytest.fixture
def desktop_cli_responses():
    """Structured responses from an isolated resource-only verification profile."""
    import json
    from subprocess import CompletedProcess

    def run(*args, check=True):
        if args[1:3] == ("module-commands", "stream"):
            if args[4] == "update" and not check:
                return CompletedProcess(args, 2, "", "Invalid arguments")
            return CompletedProcess(args, 0, "Mod configuration", "")
        if args in (("--version",), ("--help",)):
            return CompletedProcess(args, 0, "AlphaGSM test", "")
        if args == ("control", "capabilities"):
            return CompletedProcess(args, 0, json.dumps({"protocolVersion": 1, "delegation": True, "nodeRuntime": ["linux"]}), "")
        assert args[0] == "desktop"
        if args[1] == "mod-state":
            sources = ["workshop", "workshop-collection"]
            families = []
            if args[2] == "resource0":
                sources.extend(["curated", "gamebanana", "moddb"])
                families.append({"id": "metamod", "channels": ["stable"], "defaultChannel": "stable"})
            state = {"serverId": args[2], "supportsMod": True, "desired": {"workshop": [], "curated": []},
                     "capabilities": {"addSources": [{"id": source} for source in sources],
                                      "actions": ["list", "add", "removeDesired", "apply", "cleanup"],
                                      "curatedManifests": families}}
            return CompletedProcess(args, 0, json.dumps(state), "")
        result = {
            "capabilities": {"protocolVersion": 1, "alphaGsmVersion": "test", "operations": [
                "catalog", "connection", "first-start", "game-requirements", "mod-state", "module-commands", "settings"]},
            "catalog": {"modules": ["terraria.vanilla"], "installPlatforms": {"teamfortress2": ["linux"], "tfcserver": ["linux"]},
                        "aliases": {"tf2": "teamfortress2"}, "disabled": {"abfserver": "disabled"}},
            "game-requirements": {"moduleId":"minecraft.vanilla", "agreement":"minecraftEula",
                                  "declarations":[{"id":"java"}]},
            "first-start": {"moduleId":"terraria.vanilla","worldSettingsSupported":True,"supportsAutocreate":True},
            "connection": {"running":False,"runtime":"process"},
            "settings": {"serverId":"resource0","settings":[]},
            "module-commands": {"serverId":"resource0","moduleId":"teamfortress2","commands":[
                {"name":"update","repeatable":False,"options":[{"longForms":["--validate"],"valueName":None}]}]},
        }[args[1]]
        if args[1:4] == ("module-commands", "run", "resource0"):
            result = {"success": args[4] == "mod", "exitCode": 0 if args[4] == "mod" else 2}
        if args[1:] == ("game-requirements", "terraria"):
            result = {"nativePrerequisiteIds": ["terraria-windows"]}
        if args[1:] == ("first-start", "inspect", "resource9"):
            result = {"moduleId": "terraria.tshock", "worldState": "unknown",
                      "options": {"worldSizes": [{"value": 1}, {"value": 2}, {"value": 3}]}}
        if args[1:] == ("first-start", "inspect", "resource0"):
            result = {"moduleId": "teamfortress2", "worldState": "unknown", "canCreateWorld": False,
                      "options": {"worldSizes": []}, "nativePrerequisiteIds": []}
        return CompletedProcess(args, 0, json.dumps(result), "")
    return run

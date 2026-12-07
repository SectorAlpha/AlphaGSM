"""The native desktop protocol must also work from the ordinary source entry point."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


pytestmark = pytest.mark.timeout(60)  # These integration-shaped tests start multiple real CLI processes.

ROOT = Path(__file__).resolve().parents[3]
OPERATIONS = {"catalog", "mod-state", "module-commands", "settings", "connection",
              "game-requirements", "first-start"}


@pytest.fixture
def cli(tmp_path):
    env = dict(os.environ)
    env.update(ALPHAGSM_CONFIG_LOCATION=str(ROOT / "alphagsm.conf-template"),
               ALPHAGSM_USERCONFIG_LOCATION=str(tmp_path / "user.conf"), HOME=str(tmp_path),
               USERPROFILE=str(tmp_path), ALPHAGSM_ROOT=str(tmp_path / "untrusted-source-root"))
    env.pop("PYTHONPATH", None)
    (tmp_path / "user.conf").write_text(f"[server]\ndatapath = {tmp_path / 'servers'}\n"
                                        f"[core]\nalphagsm_path = {tmp_path / 'profile'}\n")

    def run(*args):
        return subprocess.run([sys.executable, str(ROOT / "alphagsm"), *args], env=env,
                              cwd=tmp_path, text=True, capture_output=True, check=False)

    return run


def payload(cli, *args):
    result = cli("desktop", *args)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def test_capabilities_and_catalog_from_unrelated_directory(cli):
    capabilities = payload(cli, "capabilities")
    assert capabilities["protocolVersion"] == 1
    assert set(capabilities["operations"]) == OPERATIONS
    catalog = payload(cli, "catalog")
    assert catalog["aliases"]["tf2"] == "teamfortress2"
    assert catalog["modules"].count("terraria.vanilla") == 1
    assert "terraria.common" not in catalog["modules"]
    assert catalog["disabled"]["abfserver"]
    assert catalog["installPlatforms"]["teamfortress2"] == ["linux"]
    assert "minecraft.vanilla" not in catalog["installPlatforms"]


def test_guided_declarations_and_first_world(cli):
    requirements = payload(cli, "game-requirements", "minecraft")
    assert requirements["moduleId"] == "minecraft.vanilla"
    assert requirements["agreement"] == "minecraftEula"
    assert any(row["id"] == "java" for row in requirements["declarations"])
    assert payload(cli, "first-start", "terraria") == {
        "moduleId": "terraria.vanilla", "supportsAutocreate": True, "worldSettingsSupported": True}


def test_existing_server_named_desktop_uses_ordinary_lifecycle(cli):
    assert cli("desktop", "create", "terraria.vanilla").returncode == 0
    settings = payload(cli, "settings", "read", "desktop")
    assert settings["serverId"] == "desktop"
    assert payload(cli, "module-commands", "read", "desktop")["moduleId"] == "terraria.vanilla"
    assert payload(cli, "mod-state", "desktop", "read")["serverId"] == "desktop"


def test_first_start_error_hides_input_and_uses_positional_config(cli):
    result = cli("desktop", "first-start", "run", "no-source-needed", "config", "user", "probe", "private-input")
    assert result.returncode == 1
    assert "invalid-json" in result.stderr and "private-input" not in result.stderr + result.stdout


def test_desktop_rejects_parent_server_path_before_locking(cli, tmp_path):
    result = cli("desktop", "first-start", "run", str(tmp_path), str(ROOT / "alphagsm.conf-template"),
                 str(tmp_path / "user.conf"), "../outside", '{"worldName":"World","worldSize":1}')
    assert result.returncode == 1
    assert not (tmp_path / "outside.json.lock").exists()


def test_legacy_alias_notice_does_not_pollute_json(cli, tmp_path):
    assert cli("old", "create", "terraria.vanilla").returncode == 0
    path = tmp_path / "servers" / "old.json"
    old = json.loads(path.read_text())
    old["module"] = "terraria"
    path.write_text(json.dumps(old))
    assert payload(cli, "settings", "read", "old")["moduleId"] == "terraria.vanilla"


@pytest.mark.parametrize(("inherited", "argument", "effective"), [
    (None, "", None),
    ("explicit-missing.conf", "", "explicit-missing.conf"),
    (None, "selected.conf", "selected.conf"),
])
def test_first_world_inherits_default_or_explicit_system_configuration(monkeypatch, inherited, argument, effective):
    from core.desktop import first_start

    monkeypatch.delenv("ALPHAGSM_CONFIG_LOCATION", raising=False)
    if inherited is not None:
        monkeypatch.setenv("ALPHAGSM_CONFIG_LOCATION", inherited)
    monkeypatch.delenv("ALPHAGSM_USERCONFIG_LOCATION", raising=False)
    observed = []
    def inspect_start(_server_id, _options, *, report_phase):
        observed.append((os.environ.get("ALPHAGSM_CONFIG_LOCATION"), os.environ.get("ALPHAGSM_USERCONFIG_LOCATION")))
    monkeypatch.setattr(first_start, "run_world", inspect_start)
    assert first_start.main(["run", "external", argument, "user.conf", "probe", "{}"]) == 0
    assert observed == [(effective, "user.conf")]


def test_setting_write_and_mod_edit_use_persisted_server_data(cli):
    assert cli("modded", "create", "teamfortress2").returncode == 0
    assert cli("modded", "mod", "add", "curated", "metamod").returncode == 0
    before = payload(cli, "mod-state", "modded")
    assert before["desired"]["curated"]
    removed = payload(cli, "mod-state", "modded", "remove", "curated", "0")
    assert removed["desired"]["curated"] == []
    assert payload(cli, "mod-state", "modded")["desired"]["curated"] == []
    assert cli("world", "create", "terraria.vanilla").returncode == 0
    result = payload(cli, "settings", "write", "world", "serverpassword", "example-test-setting")
    assert result["success"] and result["currentValue"] == "example-test-setting"
    settings = payload(cli, "settings", "read", "world")
    assert any(row["currentValue"] == "example-test-setting" for row in settings["settings"])

def test_setting_write_rejects_undeclared_key_before_mutation(cli, tmp_path):
    assert cli("instance", "create", "terraria.vanilla").returncode == 0
    path = tmp_path / "servers" / "instance.json"
    before = json.loads(path.read_text())
    result = cli("desktop", "settings", "write", "instance", "worldname", "unlisted-setting")
    assert result.returncode == 1 and "unlisted-setting" not in result.stderr
    assert json.loads(path.read_text()) == before


def test_module_failure_keeps_result_shape_and_hides_exception(monkeypatch):
    from types import SimpleNamespace
    from core.desktop import module_commands
    from server import server

    def fail(*_args):
        raise RuntimeError("confidential-example")

    instance = SimpleNamespace(name="example", module=SimpleNamespace(commands=("test",)), default_commands=(),
                               run_command=fail)
    monkeypatch.setattr(server, "Server", lambda _server_id: instance)
    result = module_commands.run_module_command("example", "test", [])
    assert result["success"] is False and result["exitCode"] == 1
    assert "confidential-example" not in result["stderr"]

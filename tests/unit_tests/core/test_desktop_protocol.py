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

    def run(*args, extra_env=None):
        return subprocess.run([sys.executable, str(ROOT / "alphagsm"), *args], env=env | (extra_env or {}),
                              cwd=tmp_path, text=True, capture_output=True, check=False)

    return run


def payload(cli, *args):
    result = cli("desktop", *args)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def test_capabilities_and_catalog_from_unrelated_directory(cli):
    capabilities = payload(cli, "capabilities")
    assert capabilities["protocolVersion"] == 1
    assert OPERATIONS.issubset(capabilities["operations"])
    assert "installation-folder" in capabilities["operations"]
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

    from utils.cmdparse.cmdspec import CmdSpec
    instance = SimpleNamespace(name="example", get_command_args=lambda _cmd: CmdSpec(), module=SimpleNamespace(commands=("test",)), default_commands=(),
                               run_command=fail)
    monkeypatch.setattr(server, "Server", lambda _server_id: instance)
    result = module_commands.run_module_command("example", "test", [])
    assert result["success"] is False and result["exitCode"] == 1
    assert "confidential-example" not in result["stderr"]


def test_shared_valve_installer_restricts_setup_host(cli):
    catalog = payload(cli, "catalog")["installPlatforms"]
    for module in ("tfcserver", "dodserver", "insserver", "doiserver"):
        assert catalog[module] == ["linux"]
    assert "terraria.vanilla" not in catalog


def test_native_prerequisites_follow_module_and_alias(cli):
    for module in ("terraria", "terraria.vanilla"):
        assert payload(cli, "game-requirements", module)["nativePrerequisiteIds"] == ["terraria-windows"]
    assert payload(cli, "game-requirements", "terraria.tshock")["nativePrerequisiteIds"] == []


def test_first_world_inspect_is_readonly_and_preserves_existing_worlds(cli, tmp_path):
    servers = tmp_path / "servers"
    servers.mkdir()
    install = tmp_path / "installed"
    install.mkdir()
    definition = servers / "profile.json"
    before = json.dumps({"module": "terraria", "dir": str(install), "world": "Friday.wld",
                         "worldname": "Friday", "worldsize": "2", "exe_name": "Linux/TerrariaServer",
                         "unrelatedPrivateValue": "private-marker"})
    definition.write_text(before)
    report = payload(cli, "first-start", "inspect", "profile")
    assert report == {"serverId": "profile", "moduleId": "terraria.vanilla", "worldState": "missing",
                      "canCreateWorld": True, "message": report["message"], "worldName": "Friday",
                      "worldSize": 2, "legacyWorldDetected": False, "options": {
                          "worldNameMaxLength": 80, "worldSizes": [{"value": 1, "label": "Small"},
                              {"value": 2, "label": "Medium"}, {"value": 3, "label": "Large"}]},
                      "nativePrerequisiteIds": ["terraria-windows"]}
    assert "private-marker" not in str(report)
    legacy = install / "Linux" / "Worlds" / "Friday.wld"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"operator world")
    report = payload(cli, "first-start", "inspect", "profile")
    assert (report["worldState"], report["canCreateWorld"], report["legacyWorldDetected"]) == ("unknown", False, True)
    canonical = install / "Worlds" / "Friday.wld"
    canonical.parent.mkdir()
    canonical.write_bytes(b"current")
    report = payload(cli, "first-start", "inspect", "profile")
    assert (report["worldState"], report["canCreateWorld"], report["legacyWorldDetected"]) == ("present", False, False)
    assert definition.read_text() == before
    assert set(servers.iterdir()) == {definition}
    assert canonical.read_bytes() == b"current" and legacy.read_bytes() == b"operator world"


def test_first_world_obeys_running_state_and_module_metadata(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from core.desktop import first_start
    from server import runtime
    monkeypatch.setattr(runtime, "get_runtime", lambda _s: SimpleNamespace(inspect_running=lambda _s: True))
    data = {"module": "terraria.tshock", "dir": str(tmp_path), "world": "Friday.wld"}
    report = first_start.inspect_definition("fixture", data)
    assert (report["worldState"], report["canCreateWorld"], report["nativePrerequisiteIds"]) == ("unknown", False, [])
    data["module"] = "minecraft"
    report = first_start.inspect_definition("fixture", data)
    assert (report["worldState"], report["canCreateWorld"], report["options"]["worldSizes"]) == ("unknown", False, [])


def test_first_world_invalid_or_missing_profile_does_not_create_files(cli, tmp_path):
    for name in ("../outside", "missing"):
        assert cli("desktop", "first-start", "inspect", name).returncode == 1
    assert not (tmp_path / "servers").exists()


def test_unavailable_docker_does_not_offer_first_world(monkeypatch, tmp_path):
    from core.desktop import first_start
    from server import runtime
    backend = runtime.ContainerRuntime()
    monkeypatch.setattr(runtime, "get_runtime", lambda _s: backend)
    def unavailable(*_args, **_kwargs):
        raise runtime.RuntimeError("private connection details")
    monkeypatch.setattr(backend, "_run_check_output", unavailable)
    report = first_start.inspect_definition("friday", {"module": "terraria", "dir": str(tmp_path), "world": "Friday.wld"})
    assert (report["worldState"], report["canCreateWorld"]) == ("unknown", False)
    assert "private connection details" not in str(report)



@pytest.mark.parametrize(("names", "expected"), [
    ("", ("missing", True)), ("alphagsm-friday-alt", ("missing", True)), ("alphagsm-friday", ("unknown", False)),
])
def test_docker_first_world_checks_exact_running_name(monkeypatch, tmp_path, names, expected):
    from core.desktop import first_start
    from server import runtime
    backend = runtime.ContainerRuntime()
    monkeypatch.setattr(runtime, "get_runtime", lambda _s: backend)
    calls = []
    def list_matching_names(command, *, text):
        calls.append((command, text))
        return names
    monkeypatch.setattr(backend, "_run_check_output", list_matching_names)
    report = first_start.inspect_definition("friday", {"module": "terraria", "dir": str(tmp_path), "world": "World.wld"})
    assert (report["worldState"], report["canCreateWorld"]) == expected
    assert calls == [(["docker", "ps", "--filter", "name=alphagsm-friday", "--format", "{{.Names}}"], True)]


@pytest.mark.parametrize("module_id, archive_sources", [
    ("asrdserver", set()), ("doiserver", {"curated", "url", "gamebanana", "moddb"}),
    ("insserver", {"curated", "url", "gamebanana", "moddb"}),
])
def test_mod_sources_describe_workshop_collection_independent_of_state(cli, tmp_path, module_id, archive_sources):
    server_dir = tmp_path / "servers"
    server_dir.mkdir()
    profile = server_dir / "mods.json"
    profile.write_text(json.dumps({"module": module_id, "mods": {"desired": {"workshop": []}}}))
    before = profile.read_bytes()
    state = payload(cli, "mod-state", "mods", "read")
    assert "workshop-collection" not in state["desired"]
    caps = state["capabilities"]
    sources = {row["id"]: row for row in caps["addSources"]}
    assert set(sources) == archive_sources | {"workshop", "workshop-collection"}
    assert set(caps["actions"]) == {"list", "add", "removeDesired", "apply", "cleanup"}
    assert [(f["id"], f["required"]) for f in sources["workshop-collection"]["fields"]] == [("identifier", True)]
    assert profile.read_bytes() == before


def test_curated_mod_declarations_follow_real_server_registry(cli, tmp_path):
    servers = tmp_path / "servers"
    servers.mkdir()
    for name, module, cache in (("velocity", "minecraft.velocity", "minecraft-velocity"), ("plain", "terraria.vanilla", "")):
        (servers / (name + ".json")).write_text(json.dumps({"module": module, "mod_cache_dirname": cache}))
    capabilities = payload(cli, "mod-state", "velocity")["capabilities"]
    families = {entry["id"]: entry for entry in capabilities["curatedManifests"]}
    assert families["viaversion"] == {"id": "viaversion", "defaultChannel": "stable", "channels": ["stable"]}
    assert "luckperms" in families
    assert payload(cli, "mod-state", "plain")["capabilities"] == {
        "actions": [], "addSources": [], "curatedManifests": []}


def test_curated_registry_override_is_used_for_composed_workshop_support(cli, tmp_path):
    servers = tmp_path / "servers"
    servers.mkdir()
    (servers / "fixture.json").write_text(json.dumps({"module": "insserver"}))
    registry = tmp_path / "registry.json"
    source = json.loads((ROOT / "src/gamemodules/insserver/curated_mods.json").read_text())
    family = next(iter(source["families"].values()))
    registry.write_text(json.dumps({"families": {"local-example": family}}))
    result = cli("desktop", "mod-state", "fixture", extra_env={"ALPHAGSM_INS_CURATED_MODS_PATH": str(registry)})
    assert result.returncode == 0, result.stderr
    caps = json.loads(result.stdout)["capabilities"]
    assert caps["curatedManifests"] == [{"id": "local-example", "defaultChannel": family["default"],
                                         "channels": sorted(family["releases"])}]


def test_mod_action_descriptor_respects_explicit_subset_and_unknown_source():
    from types import SimpleNamespace
    from core.desktop.mod_state import mod_capabilities
    from utils.cmdparse.cmdspec import ArgSpec, CmdSpec

    module = SimpleNamespace(command_functions={"mod": lambda: None}, command_args={})
    server = SimpleNamespace(module=module)
    for source, expected in (("workshop", ["list", "add", "removeDesired"]), ("arbitrary input", [])):
        module.command_args["mod"] = CmdSpec(
            requiredarguments=(ArgSpec("ACTION", "list or add", str),),
            optionalarguments=(ArgSpec("SOURCE", source, str), ArgSpec("IDENTIFIER", "ID", str)))
        assert mod_capabilities(server, True)["actions"] == expected


def test_module_command_declares_flags_and_repeated_last_positional(cli):
    assert cli("source", "create", "tf2").returncode == 0
    commands = payload(cli, "module-commands", "read", "source")["commands"]
    update = next(command for command in commands if command["name"] == "update")
    assert update["repeatable"] is False
    assert [(o["shortForms"], o["longForms"], o["valueName"]) for o in update["options"]] == [
        (["-v"], ["--validate"], None), (["-r"], ["--restart"], None)]
    assert all(o["description"] for o in update["options"])
    assert cli("players", "create", "minecraft").returncode == 0
    commands = payload(cli, "module-commands", "read", "players")["commands"]
    op = next(command for command in commands if command["name"] == "op")
    assert op["repeatable"] is True and op["options"] == []


def test_module_command_dispatches_native_arguments_and_rejects_before_handler(monkeypatch):
    from types import SimpleNamespace
    from core.desktop import module_commands
    from server import server
    from utils.cmdparse.cmdspec import ArgSpec, CmdSpec, OptSpec
    from utils.gamemodules.common import STANDARD_UPDATE_CMDSPEC
    calls = []
    specs = {"update": STANDARD_UPDATE_CMDSPEC, "count": CmdSpec(
        requiredarguments=(ArgSpec("PLAYER", "Player", str),), repeatable=True,
        options=(OptSpec("n", ["number"], "Count", "count", "NUMBER", int),))}
    instance = SimpleNamespace(name="game", data={"module": "example"}, module=SimpleNamespace(commands=tuple(specs)),
                               default_commands=(), get_command_args=specs.get, get_command_description=lambda _cmd: "",
                               run_command=lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(server, "Server", lambda _server_id: instance)
    update = module_commands.run_module_command("game", "update", ["--validate", "-r"])
    assert update["success"] and calls == [(("update",), {"validate": True, "restart": True})]
    count = module_commands.run_module_command("game", "count", ["Alice", "Bob", "--number", "3"])
    assert count["success"] and calls[-1] == (("count", "Alice", "Bob"), {"count": 3})
    serialized = module_commands.read_module_commands("game")["commands"][1]
    assert serialized["options"] == [{"longForms": ["--number"], "shortForms": ["-n"],
                                       "description": "Count", "valueName": "NUMBER"}]
    for cmd, tokens in (("update", ["bogus"]), ("update", ["--unknown"]), ("count", ["--number", "12"]),
                        ("count", ["Alice", "--number"]), ("count", ["Alice", "--number", "private-bad"])):
        result = module_commands.run_module_command("game", cmd, tokens)
        assert result["success"] is False and result["exitCode"] == 2
        assert "private-bad" not in result["stderr"]
    assert len(calls) == 2


def test_streaming_module_command_uses_native_status_and_plain_logs(cli):
    assert cli("probe", "create", "tf2").returncode == 0
    def stream(command, args):
        return cli("desktop", "module-commands", "stream", "probe", command, json.dumps(args))
    result = stream("mod", ["list"])
    assert result.returncode == 0 and result.stdout.strip()
    assert '"exitCode"' not in result.stdout and not result.stderr
    invalid = stream("update", ["--unknown"])
    assert invalid.returncode == 2 and not invalid.stdout and "arguments" in invalid.stderr
    forbidden = stream("status", [])
    assert forbidden.returncode and not forbidden.stdout
    assert stream("mod", ["add", "curated", "metamod"]).returncode == 0
    assert payload(cli, "mod-state", "probe")["desired"]["curated"]
    removed = payload(cli, "mod-state", "probe", "remove", "curated", "0")
    assert removed["desired"]["curated"] == []


def test_tshock_guided_version_describes_an_exact_release_tag(cli):
    requirement = payload(cli, "game-requirements", "terraria.tshock")
    version = next(field for field in requirement["fields"] if field["key"] == "version")
    assert version["label"] == "TShock release tag"
    assert "latest" in version["description"]

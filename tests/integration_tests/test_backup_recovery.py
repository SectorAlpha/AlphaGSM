"""Real CLI backup failures and restore results need no game download."""

import json

import pytest

from conftest import (
    alphagsm_env,
    run_alphagsm,
    write_config,
)


pytestmark = pytest.mark.integration


def test_cli_backup_failure_preserves_archive_and_restore_recovers_bytes(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "alphagsm.conf"
    write_config(config, home, backend="subprocess", module_name="terraria.vanilla")
    env = alphagsm_env(config)
    env["ALPHAGSM_USERCONFIG_LOCATION"] = str(tmp_path / "user.conf")
    server = "backupfixture"
    result = run_alphagsm(env, server, "create", "terraria.vanilla")
    assert result.returncode == 0, (result.stdout, result.stderr)
    install = tmp_path / "game"
    install.mkdir()
    world = install / "world.wld"
    world.write_bytes(b"original world fixture")
    datastore = home / "conf" / (server + ".json")
    data = json.loads(datastore.read_text())
    data.update({"dir": str(install), "port": 7777, "exe_name": "TerrariaServer", "backup": {"profiles": {
        "snapshot": {"targets": ["world.wld"], "lifetime": [1, "day"]},
    }, "schedule": [["snapshot", 0, "day"]]}})
    datastore.write_text(json.dumps(data))
    result = run_alphagsm(env, server, "backup")
    assert result.returncode == 0, (result.stdout, result.stderr)
    archives = list((install / "backup").glob("*.zip"))
    assert len(archives) == 1
    previous = archives[0].read_bytes()
    world.unlink()
    result = run_alphagsm(env, server, "backup", capture_diagnostics=False)
    assert result.returncode != 0, (result.stdout, result.stderr)
    assert "Can't back up" in result.stdout + result.stderr
    assert list((install / "backup").iterdir()) == archives
    assert archives[0].read_bytes() == previous
    result = run_alphagsm(env, server, "restore")
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout.count(archives[0].name) == 1
    world.write_bytes(b"changed world fixture")
    result = run_alphagsm(env, server, "restore", archives[0].name)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert world.read_bytes() == b"original world fixture"
    assert "Made a pre-restore backup of the current files: pre-restore " in result.stdout
    safety = [path for path in (install / "backup").glob("pre-restore *.zip")]
    assert len(safety) == 1 and ":" not in safety[0].name

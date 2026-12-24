import os
import subprocess as sp
import pytest

import utils.steamcmd as steamcmd_module


def test_install_steamcmd_creates_directory_and_downloads_when_missing(tmp_path, monkeypatch):
    downloads = []
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_DIR", str(tmp_path / "steam") + "/")
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", str(tmp_path / "steam" / "steamcmd.sh"))
    monkeypatch.setattr(steamcmd_module, "url_download", lambda path, args: downloads.append((path, args)))

    steamcmd_module.install_steamcmd()

    assert os.path.isdir(steamcmd_module.STEAMCMD_DIR)
    assert downloads == [
        (
            steamcmd_module.STEAMCMD_DIR,
            (steamcmd_module.STEAMCMD_URL, "steamcmd_linux.tar.gz", "tar.gz"),
        )
    ]


def test_download_runs_steamcmd_with_validate(monkeypatch):
    calls = []
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: calls.append("install"))
    monkeypatch.setattr(
        steamcmd_module,
        "_run_streaming",
        lambda cmd: (
            calls.append(cmd)
            or sp.CompletedProcess(cmd, 0, "Success! App '232250' fully installed.\n")
        ),
    )
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", "/steam/steamcmd.sh")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(steamcmd_module.os.path, "abspath", lambda path: "/abs/" + path)

    steamcmd_module.download("srv/game", 232250, True, validate=True)

    assert calls[0] == "install"
    assert calls[1] == [
        "/steam/steamcmd.sh",
        "+force_install_dir",
        "/abs/srv/game",
        "+login",
        "anonymous",
        "+app_update",
        "232250",
        "validate",
        "+quit",
    ]


def test_download_includes_goldsrc_mod_configuration(monkeypatch):
    calls = []
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: calls.append("install"))
    monkeypatch.setattr(
        steamcmd_module,
        "_run_streaming",
        lambda cmd: (
            calls.append(cmd)
            or sp.CompletedProcess(cmd, 0, "Success! App '90' fully installed.\n")
        ),
    )
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", "/steam/steamcmd.sh")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(steamcmd_module.os.path, "abspath", lambda path: "/abs/" + path)

    steamcmd_module.download("srv/game", 90, True, validate=False, mod="cstrike")

    assert calls[1] == [
        "/steam/steamcmd.sh",
        "+force_install_dir",
        "/abs/srv/game",
        "+login",
        "anonymous",
        "+app_set_config",
        "90",
        "mod",
        "cstrike",
        "+app_update",
        "90",
        "+quit",
    ]


def test_download_retries_until_steamcmd_reports_success(monkeypatch):
    outputs = [
        sp.CompletedProcess(["cmd"], 0, "Steam Console Client bootstrap\n"),
        sp.CompletedProcess(["cmd"], 0, "Success! App '232250' already up to date.\n"),
    ]
    calls = []

    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", "/steam/steamcmd.sh")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(steamcmd_module.os.path, "abspath", lambda path: path)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda seconds: calls.append(("sleep", seconds)))
    monkeypatch.setattr(
        steamcmd_module,
        "_run_streaming",
        lambda cmd: calls.append(cmd) or outputs.pop(0),
    )

    steamcmd_module.download("/srv/game", 232250, True, validate=False)

    assert calls[0][0] == "/steam/steamcmd.sh"
    assert calls[1] == ("sleep", 2)
    assert calls[2][0] == "/steam/steamcmd.sh"


def test_download_raises_when_steamcmd_never_reports_success(monkeypatch):
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", "/steam/steamcmd.sh")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(steamcmd_module.os.path, "abspath", lambda path: path)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        steamcmd_module,
        "_run_streaming",
        lambda cmd: sp.CompletedProcess(
            cmd,
            0,
            "ERROR! Failed to install app '232250' (Missing configuration)\n",
        ),
    )

    try:
        steamcmd_module.download("/srv/game", 232250, True, validate=False)
    except steamcmd_module.SteamCMDError as ex:
        assert ex.returncode == 0
        assert "Missing configuration" in ex.output
    else:
        raise AssertionError("Expected steamcmd download failure to raise SteamCMDError")


def test_steamcmd_state_202_flake_matches_known_bare_flake_app_ids():
    assert steamcmd_module._steamcmd_state_202_flake(
        "Error! App '232130' state is 0x202 after update job.",
        232130,
    )
    assert steamcmd_module._steamcmd_state_202_flake(
        "Error! App '294420' state is 0x202 after update job.",
        294420,
    )
    assert steamcmd_module._steamcmd_state_202_flake(
        "Error! App '346680' state is 0x202 after update job.",
        346680,
    )
    assert steamcmd_module._steamcmd_state_202_flake(
        "Error! App '746200' state is 0x202 after update job.",
        746200,
    )


def test_steamcmd_retry_delay_uses_reconfig_delay_for_known_bare_state_202_flakes():
    assert (
        steamcmd_module._steamcmd_retry_delay(
            "Error! App '294420' state is 0x202 after update job.",
            294420,
        )
        == steamcmd_module.STEAMCMD_RETRY_DELAY_RECONFIG_SECONDS
    )
    assert (
        steamcmd_module._steamcmd_retry_delay(
            "Error! App '418480' state is 0x202 after update job.",
            418480,
        )
        == steamcmd_module.STEAMCMD_RETRY_DELAY_RECONFIG_SECONDS
    )
    assert (
        steamcmd_module._steamcmd_retry_delay(
            "Error! App '746200' state is 0x202 after update job.",
            746200,
        )
        == steamcmd_module.STEAMCMD_RETRY_DELAY_RECONFIG_SECONDS
    )


def test_steamcmd_state_202_flake_does_not_match_unknown_bare_state_202_app_ids():
    assert not steamcmd_module._steamcmd_state_202_flake(
        "Error! App '317670' state is 0x202 after update job.",
        317670,
    )


def test_steamcmd_state_202_flake_matches_zero_progress_reconfigure_for_any_app():
    output = (
        "Update state (0x3) reconfiguring, progress: 0.00 (0 / 0)\n"
        "Update state (0x0) unknown, progress: 0.00 (0 / 0)\n"
        "Error! App '232370' state is 0x202 after update job.\n"
    )
    assert steamcmd_module._steamcmd_state_202_flake(output, 232370)
    assert steamcmd_module._steamcmd_should_retry(output, 232370, 8)
    assert (
        steamcmd_module._steamcmd_retry_delay(output, 232370)
        == steamcmd_module.STEAMCMD_RETRY_DELAY_RECONFIG_SECONDS
    )


def test_download_retries_bare_state_202_for_sevendaystodie(monkeypatch):
    outputs = [
        sp.CompletedProcess(
            ["cmd"],
            0,
            "Error! App '294420' state is 0x202 after update job.\n",
        ),
        sp.CompletedProcess(
            ["cmd"],
            0,
            "Success! App '294420' fully installed.\n",
        ),
    ]
    calls = []

    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", "/steam/steamcmd.sh")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(steamcmd_module.os.path, "abspath", lambda path: path)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda seconds: calls.append(("sleep", seconds)))
    monkeypatch.setattr(
        steamcmd_module,
        "_run_streaming",
        lambda cmd: calls.append(cmd) or outputs.pop(0),
    )

    steamcmd_module.download("/srv/game", 294420, True, validate=False)

    assert calls[1] == ("sleep", steamcmd_module.STEAMCMD_RETRY_DELAY_RECONFIG_SECONDS)


def test_download_skips_subprocess_for_non_anonymous_login(monkeypatch):
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module, "_run_streaming", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not run")))

    import pytest
    with pytest.raises(RuntimeError, match="SteamCMD username required"):
        steamcmd_module.download("/srv/game", 232250, False)


def test_download_forces_windows_platform_when_flag_set(monkeypatch):
    calls = []
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: calls.append("install"))
    monkeypatch.setattr(
        steamcmd_module,
        "_run_streaming",
        lambda cmd: (
            calls.append(cmd)
            or sp.CompletedProcess(cmd, 0, "Success! App '232250' fully installed.\n")
        ),
    )
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", "/steam/steamcmd.sh")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(steamcmd_module.os.path, "abspath", lambda path: "/abs/" + path)

    steamcmd_module.download("srv/game", 232250, True, validate=False, force_windows=True)

    cmd = calls[1]
    assert "+@sSteamCmdForcePlatformType" in cmd
    platform_idx = cmd.index("+@sSteamCmdForcePlatformType")
    assert cmd[platform_idx + 1] == "windows"
    # Platform override must come before app_update
    assert platform_idx < cmd.index("+app_update")


def test_download_forces_named_platform_when_requested(monkeypatch):
    calls = []
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: calls.append("install"))
    monkeypatch.setattr(
        steamcmd_module,
        "_run_streaming",
        lambda cmd: (
            calls.append(cmd)
            or sp.CompletedProcess(cmd, 0, "Success! App '222860' fully installed.\n")
        ),
    )
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", "/steam/steamcmd.sh")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(steamcmd_module.os.path, "abspath", lambda path: "/abs/" + path)

    steamcmd_module.download(
        "srv/game",
        222860,
        True,
        validate=False,
        force_platform="linux",
    )

    cmd = calls[1]
    assert "+@sSteamCmdForcePlatformType" in cmd
    platform_idx = cmd.index("+@sSteamCmdForcePlatformType")
    assert cmd[platform_idx + 1] == "linux"
    assert platform_idx < cmd.index("+app_update")


def test_download_does_not_add_platform_flag_by_default(monkeypatch):
    calls = []
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: calls.append("install"))
    monkeypatch.setattr(
        steamcmd_module,
        "_run_streaming",
        lambda cmd: (
            calls.append(cmd)
            or sp.CompletedProcess(cmd, 0, "Success! App '232250' fully installed.\n")
        ),
    )
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", "/steam/steamcmd.sh")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(steamcmd_module.os.path, "abspath", lambda path: "/abs/" + path)

    steamcmd_module.download("srv/game", 232250, True, validate=False)

    cmd = calls[1]
    assert "+@sSteamCmdForcePlatformType" not in cmd


@pytest.mark.parametrize("identifier", [12345, "https://steamcommunity.com/sharedfiles/filedetails/?id=12345"])
def test_download_workshop_item_runs_steamcmd_and_returns_content_dir(tmp_path, monkeypatch, identifier):
    calls = []
    content_dir = tmp_path / "workshop" / "steamapps" / "workshop" / "content" / "440" / "12345"

    def fake_run(cmd, stdout, stderr, text, check):
        calls.append(cmd)
        content_dir.mkdir(parents=True)
        (content_dir / "addon.vpk").write_bytes(b"addon")
        return sp.CompletedProcess(cmd, 0, f'Success. Downloaded item 12345 to "{content_dir}" (5 bytes)\n')

    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: calls.append("install"))
    monkeypatch.setattr(steamcmd_module.sp, "run", fake_run)
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", "/steam/steamcmd.sh")

    result = steamcmd_module.download_workshop_item(str(tmp_path / "workshop"), 440, identifier, True)

    assert result == str(content_dir)
    assert calls[0] == "install"
    assert calls[1] == [
        "/steam/steamcmd.sh",
        "+force_install_dir",
        str(tmp_path / "workshop"),
        "+login",
        "anonymous",
        "+workshop_download_item",
        "440",
        "12345",
        "+quit",
    ]


@pytest.mark.parametrize("output", ["ERROR! Download item failed\n",
                                   "Success. Downloaded item 999 to somewhere\n", ""])
def test_workshop_stale_content_does_not_mask_failed_download(tmp_path, monkeypatch, output):
    content = tmp_path / "steamapps/workshop/content/440/12345"
    content.mkdir(parents=True)
    (content / "old.vpk").write_bytes(b"stale")
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(steamcmd_module.sp, "run", lambda *a, **kw: sp.CompletedProcess(a[0], 0, output))
    with pytest.raises(sp.CalledProcessError):
        steamcmd_module.download_workshop_item(tmp_path, 440, 12345, True)


def test_workshop_uses_actual_steamcmd_content_root(tmp_path, monkeypatch):
    steam_root = tmp_path / "steam"
    content = steam_root / "steamapps/workshop/content/550/10"
    content.mkdir(parents=True)
    (content / "addon.vpk").write_bytes(b"addon")
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_DIR", str(steam_root))
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(steamcmd_module.sp, "run", lambda *a, **kw: sp.CompletedProcess(
        a[0], 0, f'Success. Downloaded item 10 to "{content}" (5 bytes)\n'))
    assert steamcmd_module.download_workshop_item(tmp_path / "cache", 550, 10, True) == str(content)


def test_workshop_legacy_success_reports_payload_file(tmp_path, monkeypatch):
    content = tmp_path / "steamapps/workshop/content/550/10"
    content.mkdir(parents=True)
    payload = content / "123_legacy.bin"
    payload.write_bytes(b"payload")
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(steamcmd_module.sp, "run", lambda *a, **kw: sp.CompletedProcess(
        a[0], 0, f'Success. Downloaded item 10 to "{payload}" (7 bytes)\n'))
    assert steamcmd_module.download_workshop_item(tmp_path, 550, 10, True) == str(content)


def test_workshop_access_denied_fails_without_retry(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda _: None)

    def denied(*args, **kwargs):
        calls.append(args[0])
        return sp.CompletedProcess(args[0], 0, "ERROR! Download item 10 failed (Access Denied).\n")

    monkeypatch.setattr(steamcmd_module.sp, "run", denied)
    with pytest.raises(sp.CalledProcessError) as error:
        steamcmd_module.download_workshop_item(tmp_path, 550, 10, True)
    assert "anonymous" in error.value.output.lower()
    assert len(calls) == 1


def test_workshop_item_busy_is_retried_with_a_bounded_delay(tmp_path, monkeypatch):
    content = tmp_path / "steamapps/workshop/content/393380/10"
    outputs = ["ERROR! Download item 10 failed (Busy).\n", "ERROR! Download item 10 failed (Busy).\n", None]
    calls, sleeps = [], []
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module.time, "sleep", sleeps.append)

    def run(*args, **kwargs):
        calls.append(args[0])
        output = outputs[len(calls) - 1]
        if output is None:
            content.mkdir(parents=True)
            (content / "mod.pak").write_bytes(b"mod")
            output = f'Success. Downloaded item 10 to "{content}" (3 bytes)\n'
        return sp.CompletedProcess(args[0], 0, output)

    monkeypatch.setattr(steamcmd_module.sp, "run", run)
    assert steamcmd_module.download_workshop_item(tmp_path, 393380, 10, True) == str(content)
    assert len(calls) == 3
    assert sleeps == [steamcmd_module.STEAMCMD_WORKSHOP_BUSY_RETRY_DELAY_SECONDS] * 2


def test_workshop_item_busy_stops_at_the_retry_limit(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda _: None)

    def busy(*args, **kwargs):
        calls.append(args[0])
        return sp.CompletedProcess(args[0], 0, "ERROR! Download item 10 failed (Busy).\n")

    monkeypatch.setattr(steamcmd_module.sp, "run", busy)
    with pytest.raises(sp.CalledProcessError) as error:
        steamcmd_module.download_workshop_item(tmp_path, 393380, 10, True)
    assert len(calls) == steamcmd_module.STEAMCMD_RETRIES
    assert "(Busy)" in error.value.output


@pytest.mark.parametrize("output", [
    "ERROR! Download item 11 failed (Busy).\n",
    "ERROR! Download item 10 failed (Busy).\nERROR! Failed to write content: disk full\n",
])
def test_workshop_busy_for_another_item_or_with_other_errors_is_not_retried(tmp_path, monkeypatch, output):
    calls = []
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(steamcmd_module.sp, "run", lambda *a, **kw: calls.append(a[0]) or sp.CompletedProcess(a[0], 0, output))
    with pytest.raises(sp.CalledProcessError):
        steamcmd_module.download_workshop_item(tmp_path, 393380, 10, True)
    assert len(calls) == 1


@pytest.mark.parametrize("app_id,item_id", [(0, 10), (550, "10 +quit"), (2**32, 10), (550, 0)])
def test_workshop_invalid_ids_fail_before_install(tmp_path, monkeypatch, app_id, item_id):
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: pytest.fail("must validate first"))
    with pytest.raises(ValueError):
        steamcmd_module.download_workshop_item(tmp_path, app_id, item_id, True)


def test_workshop_empty_directory_is_not_a_download(tmp_path, monkeypatch):
    content = tmp_path / "steamapps/workshop/content/550/10"
    content.mkdir(parents=True)
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda _: None)
    monkeypatch.setattr(steamcmd_module.sp, "run", lambda *a, **kw: sp.CompletedProcess(
        a[0], 0, f'Success. Downloaded item 10 to "{content}" (0 bytes)\n'))
    with pytest.raises(sp.CalledProcessError):
        steamcmd_module.download_workshop_item(tmp_path, 550, 10, True)


def test_download_workshop_item_raises_when_content_dir_never_appears(monkeypatch):
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", "/steam/steamcmd.sh")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(steamcmd_module.os.path, "abspath", lambda path: path)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        steamcmd_module.sp,
        "run",
        lambda cmd, stdout, stderr, text, check: sp.CompletedProcess(
            cmd,
            0,
            "ERROR! Failed to download workshop item\n",
        ),
    )

    import pytest
    with pytest.raises(sp.CalledProcessError):
        steamcmd_module.download_workshop_item("/srv/workshop", 440, 12345, True)


def test_get_autoupdate_script_writes_template(tmp_path, monkeypatch):
    scripts_dir = tmp_path / "scripts"
    template = tmp_path / "steamcmd_gamescript_template.txt"
    template.write_text("force_install_dir %s\nlogin anonymous\n%sapp_update %s\n")
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_SCRIPTS", str(scripts_dir))
    monkeypatch.setattr(steamcmd_module.os.path, "dirname", lambda path: str(tmp_path))
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path.replace("~", "/home/tester"))
    monkeypatch.setattr(
        steamcmd_module.os.path,
        "abspath",
        lambda path: "/abs" + path if path == "/home/tester/srv/game" else path,
    )

    path = steamcmd_module.get_autoupdate_script("alpha", "~/srv/game", 232250, force=True)

    assert path == str(scripts_dir / "alpha_update.txt")
    assert (scripts_dir / "alpha_update.txt").read_text() == (
        "force_install_dir /abs/home/tester/srv/game\n"
        "login anonymous\n"
        "app_update 232250\n"
    )


def test_get_autoupdate_script_writes_goldsrc_mod_line(tmp_path, monkeypatch):
    scripts_dir = tmp_path / "scripts"
    template = tmp_path / "steamcmd_gamescript_template.txt"
    template.write_text("force_install_dir %s\nlogin anonymous\n%sapp_update %s\n")
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_SCRIPTS", str(scripts_dir))
    monkeypatch.setattr(steamcmd_module.os.path, "dirname", lambda path: str(tmp_path))
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(steamcmd_module.os.path, "abspath", lambda path: path)

    path = steamcmd_module.get_autoupdate_script("goldsrc", "/srv/game", 90, force=True, mod="dod")

    assert path == str(scripts_dir / "goldsrc_update.txt")
    assert (scripts_dir / "goldsrc_update.txt").read_text() == (
        "force_install_dir /srv/game\n"
        "login anonymous\n"
        "app_set_config 90 mod dod\n"
        "app_update 90\n"
    )


def _expand_under(home):
    """Map a leading ``~`` onto *home* without touching the real account."""

    def expand(path):
        text = str(path)
        if text == "~":
            return home
        if text.startswith("~/"):
            return os.path.join(home, text[2:])
        return text

    return expand


def test_default_steamcmd_dir_linux_prefers_xdg_client(monkeypatch):
    home = "/home/player"
    xdg = os.path.join(home, ".local", "share", "Steam")
    steam_root = os.path.join(home, ".steam", "root")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", _expand_under(home))
    monkeypatch.setattr(
        steamcmd_module.os.path,
        "isdir",
        lambda path: os.path.normpath(path) in {xdg, steam_root},
    )

    found = steamcmd_module.default_steamcmd_dir("linux")

    assert os.path.normpath(found) == xdg
    assert found.endswith(os.sep)


def test_default_steamcmd_dir_linux_uses_steam_root_link(monkeypatch):
    home = "/home/player"
    steam_root = os.path.join(home, ".steam", "root")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", _expand_under(home))
    monkeypatch.setattr(
        steamcmd_module.os.path,
        "isdir",
        lambda path: os.path.normpath(path) == steam_root,
    )

    found = steamcmd_module.default_steamcmd_dir("linux")

    assert os.path.normpath(found) == steam_root


def test_default_steamcmd_dir_linux_fallback(monkeypatch):
    home = "/home/player"
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", _expand_under(home))
    monkeypatch.setattr(steamcmd_module.os.path, "isdir", lambda _path: False)

    found = steamcmd_module.default_steamcmd_dir("linux")

    assert os.path.normpath(found) == os.path.join(home, "Steam")


def test_default_steamcmd_dir_macos_library(monkeypatch):
    home = "/Users/player"
    library = os.path.join(home, "Library", "Application Support", "Steam")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", _expand_under(home))
    monkeypatch.setattr(
        steamcmd_module.os.path,
        "isdir",
        lambda path: os.path.normpath(path) == library,
    )

    found = steamcmd_module.default_steamcmd_dir("macos")

    assert os.path.normpath(found) == library


def test_default_steamcmd_dir_macos_fallback_stays_in_library(monkeypatch):
    home = "/Users/player"
    library = os.path.join(home, "Library", "Application Support", "Steam")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", _expand_under(home))
    monkeypatch.setattr(steamcmd_module.os.path, "isdir", lambda _path: False)

    found = steamcmd_module.default_steamcmd_dir("macos")

    assert os.path.normpath(found) == library


def test_default_steamcmd_dir_windows_registry(monkeypatch):
    registered = os.path.join("D:/Games", "Steam")
    monkeypatch.setattr(steamcmd_module, "_windows_registry_steam_dir", lambda: registered)
    monkeypatch.setenv("ProgramFiles(x86)", "C:/Program Files (x86)")
    monkeypatch.setattr(
        steamcmd_module.os.path,
        "isdir",
        lambda path: os.path.normpath(path) == os.path.normpath(registered),
    )

    found = steamcmd_module.default_steamcmd_dir("windows")

    assert os.path.normpath(found) == os.path.normpath(registered)


def test_default_steamcmd_dir_windows_program_files(monkeypatch):
    x86 = "C:/Program Files (x86)"
    expected = os.path.join(x86, "Steam")
    monkeypatch.setattr(steamcmd_module, "_windows_registry_steam_dir", lambda: None)
    monkeypatch.setenv("ProgramFiles(x86)", x86)
    monkeypatch.setenv("ProgramFiles", "C:/Program Files")
    monkeypatch.setattr(
        steamcmd_module.os.path,
        "isdir",
        lambda path: os.path.normpath(path) == os.path.normpath(expected),
    )

    found = steamcmd_module.default_steamcmd_dir("windows")

    assert os.path.normpath(found) == os.path.normpath(expected)


def test_default_steamcmd_dir_windows_fallback(monkeypatch):
    home = "/Users/player"
    monkeypatch.setattr(steamcmd_module, "_windows_registry_steam_dir", lambda: None)
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.delenv("ProgramFiles", raising=False)
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", _expand_under(home))
    monkeypatch.setattr(steamcmd_module.os.path, "isdir", lambda _path: False)

    found = steamcmd_module.default_steamcmd_dir("windows")

    assert os.path.normpath(found) == os.path.join(home, "Steam")


def test_resolve_steamcmd_dir_keeps_explicit_path(monkeypatch):
    monkeypatch.setattr(steamcmd_module.os.path, "isdir", lambda _path: True)

    found = steamcmd_module.resolve_steamcmd_dir("~/custom/Steam", "linux")

    assert os.path.normpath(found) == os.path.normpath(os.path.expanduser("~/custom/Steam"))


def test_steamcmd_executable_name_follows_platform():
    assert steamcmd_module.steamcmd_executable_name("linux") == "steamcmd.sh"
    assert steamcmd_module.steamcmd_executable_name("macos") == "steamcmd.sh"
    assert steamcmd_module.steamcmd_executable_name("windows") == "steamcmd.exe"


def test_linux_steamcmd_installer_rejects_windows_before_files_or_download(tmp_path, monkeypatch):
    import pytest
    monkeypatch.setattr(steamcmd_module, 'PLATFORM', 'windows', raising=False)
    monkeypatch.setattr(steamcmd_module, 'STEAMCMD_DIR', str(tmp_path / 'steam'))
    monkeypatch.setattr(steamcmd_module, 'url_download', lambda *a: pytest.fail('must reject before download'))
    with pytest.raises(RuntimeError, match='Linux.*manager container'):
        steamcmd_module.install_steamcmd()
    assert not (tmp_path / 'steam').exists()


def test_should_retry_allows_only_known_transient_results():
    missing = "ERROR! Failed to install app '232250' (Missing configuration)\n"
    assert steamcmd_module._steamcmd_should_retry(missing, 232250, 0)
    assert steamcmd_module._steamcmd_should_retry(
        "Error! App '294420' state is 0x202 after update job.\n",
        294420,
        0,
    )
    assert steamcmd_module._steamcmd_should_retry(
        "Error! App '361580' state is 0x2 after update job.\n",
        361580,
        8,
    )
    assert steamcmd_module._steamcmd_should_retry(
        "Steam Console Client bootstrap\n",
        232250,
        0,
    )


def test_state_0x2_retry_does_not_match_other_apps_or_state_0x202():
    state_2 = "Error! App '361580' state is 0x2 after update job.\n"
    assert steamcmd_module._steamcmd_retry_delay(
        state_2,
        361580,
    ) == steamcmd_module.STEAMCMD_RETRY_DELAY_RECONFIG_SECONDS
    assert not steamcmd_module._steamcmd_should_retry(state_2, 232250, 8)
    assert not steamcmd_module._steamcmd_should_retry(
        "Error! App '317670' state is 0x202 after update job.\n",
        317670,
        8,
    )


def test_download_retries_state_0x2_then_succeeds(monkeypatch):
    calls = _patch_steamcmd_download(
        monkeypatch,
        [
            sp.CompletedProcess(
                ["cmd"],
                8,
                "Update state (0x3) reconfiguring, progress: 0.00 (0 / 0)\n"
                "Error! App '361580' state is 0x2 after update job.\n",
            ),
            sp.CompletedProcess(["cmd"], 0, "Success! App '361580' fully installed.\n"),
        ],
    )

    steamcmd_module.download("/srv/game", 361580, True, validate=False)

    assert calls[1] == ("sleep", steamcmd_module.STEAMCMD_RETRY_DELAY_RECONFIG_SECONDS)
    assert sum(1 for call in calls if isinstance(call, list)) == 2


def test_should_retry_rejects_other_failures():
    assert not steamcmd_module._steamcmd_should_retry(
        "ERROR! Failed to install app '232250' (Disk write failure)\n",
        232250,
        1,
    )
    assert not steamcmd_module._steamcmd_should_retry("", 232250, 1)
    assert not steamcmd_module._steamcmd_should_retry(
        "Steam Console Client bootstrap\nERROR! Failed to install app '232250' (Disk write failure)\n",
        232250,
        0,
    )
    assert not steamcmd_module._steamcmd_should_retry(
        "ERROR! Failed to install app '90' (Missing configuration)\n",
        232250,
        0,
    )
    assert not steamcmd_module._steamcmd_should_retry(
        "Steam Console Client bootstrap\n",
        232250,
        7,
    )


def _patch_steamcmd_download(monkeypatch, outputs):
    calls = []
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", "/steam/steamcmd.sh")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(steamcmd_module.os.path, "abspath", lambda path: path)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda seconds: calls.append(("sleep", seconds)))

    def run(cmd):
        calls.append(cmd)
        result = outputs.pop(0)
        print(result.stdout, end="")
        return result

    monkeypatch.setattr(steamcmd_module, "_run_streaming", run)
    return calls


def test_download_retries_missing_configuration_once_then_succeeds(monkeypatch):
    calls = _patch_steamcmd_download(
        monkeypatch,
        [
            sp.CompletedProcess(
                ["cmd"],
                0,
                "ERROR! Failed to install app '232250' (Missing configuration)\n",
            ),
            sp.CompletedProcess(["cmd"], 0, "Success! App '232250' fully installed.\n"),
        ],
    )

    steamcmd_module.download("/srv/game", 232250, True, validate=False)

    assert calls[1] == ("sleep", steamcmd_module.STEAMCMD_RETRY_DELAY_SECONDS)
    assert sum(1 for call in calls if isinstance(call, list)) == 2


def test_download_does_not_retry_an_unrecognized_error(monkeypatch):
    calls = _patch_steamcmd_download(
        monkeypatch,
        [
            sp.CompletedProcess(
                ["cmd"],
                8,
                "ERROR! Failed to install app '232250' (Disk write failure)\n",
            ),
        ],
    )

    with pytest.raises(steamcmd_module.SteamCMDError) as error:
        steamcmd_module.download("/srv/game", 232250, True, validate=False)

    assert error.value.returncode == 8
    assert "Disk write failure" in error.value.output
    assert not any(call[0] == "sleep" for call in calls if isinstance(call, tuple))
    assert sum(1 for call in calls if isinstance(call, list)) == 1


def test_download_beta_branch_does_not_retry_an_unrecognized_error(monkeypatch):
    calls = _patch_steamcmd_download(
        monkeypatch,
        [
            sp.CompletedProcess(
                ["cmd"],
                8,
                "ERROR! Failed to install app '730' (Disk write failure)\n",
            ),
        ],
    )

    with pytest.raises(steamcmd_module.SteamCMDError) as error:
        steamcmd_module.download(
            "/srv/game",
            730,
            True,
            validate=False,
            beta_branch="public",
        )

    assert error.value.returncode == 8
    assert sum(1 for call in calls if isinstance(call, list)) == 1


def test_workshop_unrecognized_error_fails_on_first_attempt(monkeypatch):
    calls = []
    monkeypatch.setattr(steamcmd_module, "install_steamcmd", lambda: None)
    monkeypatch.setattr(steamcmd_module, "STEAMCMD_EXE", "/steam/steamcmd.sh")
    monkeypatch.setattr(steamcmd_module.os.path, "expanduser", lambda path: path)
    monkeypatch.setattr(steamcmd_module.os.path, "abspath", lambda path: path)
    monkeypatch.setattr(steamcmd_module.time, "sleep", lambda seconds: calls.append("sleep"))

    def run(cmd, stdout, stderr, text, check):
        calls.append(cmd)
        return sp.CompletedProcess(cmd, 0, "ERROR! Failed to download workshop item\n")

    monkeypatch.setattr(steamcmd_module.sp, "run", run)

    with pytest.raises(sp.CalledProcessError) as error:
        steamcmd_module.download_workshop_item("/srv/workshop", 440, 12345, True)

    assert "Failed to download workshop item" in error.value.output
    assert "anonymous" not in error.value.output.lower()
    assert calls == [[
        "/steam/steamcmd.sh",
        "+force_install_dir",
        "/srv/workshop",
        "+login",
        "anonymous",
        "+workshop_download_item",
        "440",
        "12345",
        "+quit",
    ]]



_HLDS_PARTIAL_DOWNLOAD = (
    "Update state (0x3) reconfiguring, progress: 0.00 (0 / 0)\n"
    "Update state (0x61) downloading, progress: 26.68 (39451053 / 147867421)\n"
    "Update state (0x3) reconfiguring, progress: 0.00 (0 / 0)\n"
    "Update state (0x3) reconfiguring, progress: 0.00 (0 / 0)\n"
    "Update state (0x0) unknown, progress: 0.00 (0 / 0)\n"
    "Error! App '90' state is 0x206 after update job.\n"
)


def test_hlds_resumes_partial_install_with_the_same_mod_and_directory(monkeypatch, capsys):
    calls = _patch_steamcmd_download(monkeypatch, [
        sp.CompletedProcess([], 8, _HLDS_PARTIAL_DOWNLOAD),
        sp.CompletedProcess([], 0, "Success! App '90' fully installed.\n"),
    ])
    monkeypatch.setattr(steamcmd_module, "_ensure_steamclient_symlinks", lambda: None)
    steamcmd_module.download("/srv/tfc", 90, True, validate=False, mod="tfc")
    expected = ["/steam/steamcmd.sh", "+force_install_dir", "/srv/tfc", "+login", "anonymous",
                "+app_set_config", "90", "mod", "tfc", "+app_update", "90", "+quit"]
    assert calls == [expected, ("sleep", steamcmd_module.STEAMCMD_RETRY_DELAY_RECONFIG_SECONDS), expected]
    assert _HLDS_PARTIAL_DOWNLOAD in capsys.readouterr().out


def test_hlds_partial_state_still_fails_after_retry_limit(monkeypatch):
    attempts = steamcmd_module.STEAMCMD_RETRIES
    calls = _patch_steamcmd_download(monkeypatch, [sp.CompletedProcess([], 8, _HLDS_PARTIAL_DOWNLOAD)] * attempts)
    with pytest.raises(steamcmd_module.SteamCMDError) as failure:
        steamcmd_module.download("/srv/tfc", 90, True, validate=False, mod="tfc")
    assert len([call for call in calls if isinstance(call, list)]) == attempts
    assert failure.value.returncode == 8 and failure.value.output == _HLDS_PARTIAL_DOWNLOAD


def test_hlds_0x206_retry_requires_app_exit_download_and_reconfigure():
    state_only = "Error! App '90' state is 0x206 after update job."
    assert not steamcmd_module._steamcmd_should_retry(state_only, 90, 8)
    assert not steamcmd_module._steamcmd_should_retry(_HLDS_PARTIAL_DOWNLOAD, 90, 5)
    assert not steamcmd_module._steamcmd_should_retry(_HLDS_PARTIAL_DOWNLOAD.replace("'90'", "'232250'"), 232250, 8)
    assert not steamcmd_module._steamcmd_should_retry(_HLDS_PARTIAL_DOWNLOAD.replace("reconfiguring", "other"), 90, 8)
    assert not steamcmd_module._steamcmd_should_retry(_HLDS_PARTIAL_DOWNLOAD.replace("39451053 /", "0 /"), 90, 8)
    assert not steamcmd_module._steamcmd_should_retry("ERROR! Disk write failure\n" + _HLDS_PARTIAL_DOWNLOAD, 90, 8)


def test_hlds_resume_requires_steamcmd_to_confirm_app_90(monkeypatch):
    calls = _patch_steamcmd_download(monkeypatch, [
        sp.CompletedProcess([], 8, _HLDS_PARTIAL_DOWNLOAD),
        sp.CompletedProcess([], 0, "Success! App '70' fully installed.\n"),
    ])
    with pytest.raises(steamcmd_module.SteamCMDError) as failure:
        steamcmd_module.download("/srv/tfc", 90, True, validate=False, mod="tfc")
    assert len([call for call in calls if isinstance(call, list)]) == 2
    assert "App '70'" in failure.value.output


_EMPIRES_PARTIAL_DOWNLOAD = (
    "Update state (0x61) downloading, progress: 99.74 (5768298404 / 5783166889)\n"
    "Update state (0x61) downloading, progress: 99.74 (5768298404 / 5783166889)\n"
    "Update state (0x0) unknown, progress: 0.00 (0 / 0)\n"
    "Error! App '460040' state is 0x402 after update job.\n"
)


def test_empires_resumes_interrupted_download_in_same_directory(monkeypatch):
    calls = _patch_steamcmd_download(monkeypatch, [
        sp.CompletedProcess([], 8, _EMPIRES_PARTIAL_DOWNLOAD),
        sp.CompletedProcess([], 0, "Success! App '460040' fully installed.\n"),
    ])
    steamcmd_module.download("/srv/empires", 460040, True)
    commands = [call for call in calls if isinstance(call, list)]
    assert len(commands) == 2
    assert commands[0] == commands[1]
    assert commands[0][1:3] == ["+force_install_dir", "/srv/empires"]
    assert ("sleep", steamcmd_module.STEAMCMD_RETRY_DELAY_RECONFIG_SECONDS) in calls


def test_empires_interruption_still_fails_after_retry_limit(monkeypatch):
    attempts = steamcmd_module.STEAMCMD_RETRIES
    calls = _patch_steamcmd_download(monkeypatch, [
        sp.CompletedProcess([], 8, _EMPIRES_PARTIAL_DOWNLOAD)
    ] * attempts)
    with pytest.raises(steamcmd_module.SteamCMDError) as failure:
        steamcmd_module.download("/srv/empires", 460040, True)
    assert len([call for call in calls if isinstance(call, list)]) == attempts
    assert failure.value.returncode == 8
    assert failure.value.output == _EMPIRES_PARTIAL_DOWNLOAD


@pytest.mark.parametrize("output,app_id,exit_code", [
    ("Error! App '460040' state is 0x402 after update job.", 460040, 8),
    (_EMPIRES_PARTIAL_DOWNLOAD, 460040, 5),
    (_EMPIRES_PARTIAL_DOWNLOAD.replace("'460040'", "'232250'"), 232250, 8),
    (_EMPIRES_PARTIAL_DOWNLOAD.replace("5768298404 /", "0 /"), 460040, 8),
    (_EMPIRES_PARTIAL_DOWNLOAD.replace("99.74", "100.00"), 460040, 8),
    (_EMPIRES_PARTIAL_DOWNLOAD.replace("5783166889", "5768298404"), 460040, 8),
    (_EMPIRES_PARTIAL_DOWNLOAD.replace("state is 0x402", "state is 0x202"), 460040, 8),
    ("ERROR! Disk write failure\n" + _EMPIRES_PARTIAL_DOWNLOAD, 460040, 8),
    ("ERROR! Failed to install app '460040' (No subscription)\n" + _EMPIRES_PARTIAL_DOWNLOAD, 460040, 8),
])
def test_empires_retry_requires_known_partial_download_without_fatal_error(output, app_id, exit_code):
    assert not steamcmd_module._steamcmd_should_retry(output, app_id, exit_code)


def test_empires_resume_requires_steamcmd_success_for_this_app(monkeypatch):
    calls = _patch_steamcmd_download(monkeypatch, [
        sp.CompletedProcess([], 8, _EMPIRES_PARTIAL_DOWNLOAD),
        sp.CompletedProcess([], 0, "Success! App '232250' fully installed.\n"),
    ])
    with pytest.raises(steamcmd_module.SteamCMDError):
        steamcmd_module.download("/srv/empires", 460040, True)
    assert len([call for call in calls if isinstance(call, list)]) == 2


_HLDS_PARTIAL_VALIDATION = (
    " Update state (0x61) downloading, progress: 9.14 (13521956 / 147867421)\n"
    " Update state (0x0) unknown, progress: 0.00 (0 / 0)\n"
    "Error! App '90' state is 0x10E after update job.\n"
)


def test_hlds_resumes_partial_validation_with_same_dmc_request(monkeypatch):
    calls = _patch_steamcmd_download(monkeypatch, [
        sp.CompletedProcess([], 8, _HLDS_PARTIAL_VALIDATION),
        sp.CompletedProcess([], 0, "Success! App '90' fully installed.\n"),
    ])
    monkeypatch.setattr(steamcmd_module, "_ensure_steamclient_symlinks", lambda: None)
    steamcmd_module.download("/srv/dmc", 90, True, validate=False, mod="dmc")
    expected = ["/steam/steamcmd.sh", "+force_install_dir", "/srv/dmc", "+login", "anonymous",
                "+app_set_config", "90", "mod", "dmc", "+app_update", "90", "+quit"]
    assert calls == [expected, ("sleep", steamcmd_module.STEAMCMD_RETRY_DELAY_RECONFIG_SECONDS), expected]


def test_hlds_partial_validation_is_bounded_and_never_claims_success(monkeypatch):
    calls = _patch_steamcmd_download(monkeypatch, [
        sp.CompletedProcess([], 8, _HLDS_PARTIAL_VALIDATION)
    ] * steamcmd_module.STEAMCMD_RETRIES)
    with pytest.raises(steamcmd_module.SteamCMDError) as failure:
        steamcmd_module.download("/srv/dmc", 90, True, validate=False, mod="dmc")
    assert len([call for call in calls if isinstance(call, list)]) == steamcmd_module.STEAMCMD_RETRIES
    assert failure.value.returncode == 8
    assert failure.value.output == _HLDS_PARTIAL_VALIDATION


@pytest.mark.parametrize("output,app_id,code", [
    ("Error! App '90' state is 0x10E after update job.", 90, 8),
    (_HLDS_PARTIAL_VALIDATION, 90, 5),
    (_HLDS_PARTIAL_VALIDATION, 232250, 8),
    (_HLDS_PARTIAL_VALIDATION.replace("state is 0x10E", "state is 0x10F"), 90, 8),
    (_HLDS_PARTIAL_VALIDATION.replace("13521956 /", "0 /"), 90, 8),
    (_HLDS_PARTIAL_VALIDATION.replace("9.14", "100.00"), 90, 8),
    (_HLDS_PARTIAL_VALIDATION.replace("147867421", "13521956"), 90, 8),
    ("ERROR! Disk write failure\n" + _HLDS_PARTIAL_VALIDATION, 90, 8),
    ("ERROR! Failed to install app '90' (No subscription)\n" + _HLDS_PARTIAL_VALIDATION, 90, 8),
])
def test_hlds_partial_validation_retry_requires_observed_nonfatal_download(output, app_id, code):
    assert not steamcmd_module._steamcmd_should_retry(output, app_id, code)


def test_hlds_partial_validation_resume_needs_explicit_success_for_app_90(monkeypatch):
    calls = _patch_steamcmd_download(monkeypatch, [
        sp.CompletedProcess([], 8, _HLDS_PARTIAL_VALIDATION),
        sp.CompletedProcess([], 0, "Success! App '70' fully installed.\n"),
    ])
    with pytest.raises(steamcmd_module.SteamCMDError):
        steamcmd_module.download("/srv/dmc", 90, True, validate=False, mod="dmc")
    assert len([call for call in calls if isinstance(call, list)]) == 2


# Recorded from a GitHub runner: Steam's connection manager refused the
# anonymous login before any app update began, and steamcmd exited 3.
_STEAM_CM_UNAVAILABLE = (
    "Steam Console Client (c) Valve Corporation - version 1797911874\n"
    "-- type 'quit' to exit --\n"
    "Loading Steam API...\x1b[0mOK\n"
    "\x1b[0m\"@sSteamCmdForcePlatformType\" = \"windows\"\n"
    "\x1b[0m\n"
    "Connecting anonymously to Steam Public...\x1b[0mFAILED (Try another CM)\n"
    "\x1b[0mUnloading Steam API...\x1b[0mOK\n"
)


def test_should_retry_when_steam_refused_the_connection_before_any_update():
    assert steamcmd_module._steamcmd_should_retry(_STEAM_CM_UNAVAILABLE, 476400, 3)
    assert steamcmd_module._steamcmd_should_retry(
        _STEAM_CM_UNAVAILABLE.replace("\x1b[0m", ""), 476400, 3)
    assert (steamcmd_module._steamcmd_retry_delay(_STEAM_CM_UNAVAILABLE, 476400)
            == steamcmd_module.STEAMCMD_RETRY_DELAY_CONNECT_SECONDS)


def test_connection_retry_needs_a_failed_connection_and_nothing_else():
    assert not steamcmd_module._steamcmd_should_retry(
        _STEAM_CM_UNAVAILABLE.replace("FAILED (Try another CM)", "OK"), 476400, 3)
    assert not steamcmd_module._steamcmd_should_retry(
        _STEAM_CM_UNAVAILABLE + "ERROR! Failed to install app '476400' (Disk write failure)\n", 476400, 3)
    assert not steamcmd_module._steamcmd_should_retry(
        _STEAM_CM_UNAVAILABLE + "Update state (0x61) downloading, progress: 4.20 (1 / 24)\n", 476400, 3)


def test_download_retries_a_refused_steam_connection_then_succeeds(monkeypatch):
    calls = _patch_steamcmd_download(
        monkeypatch,
        [
            sp.CompletedProcess(["cmd"], 3, _STEAM_CM_UNAVAILABLE),
            sp.CompletedProcess(["cmd"], 0, "Success! App '476400' fully installed.\n"),
        ],
    )

    steamcmd_module.download("/srv/game", 476400, True, validate=False)

    assert calls[1] == ("sleep", steamcmd_module.STEAMCMD_RETRY_DELAY_CONNECT_SECONDS)
    assert sum(1 for call in calls if isinstance(call, list)) == 2


def test_download_stops_after_steam_keeps_refusing_the_connection(monkeypatch):
    calls = _patch_steamcmd_download(
        monkeypatch,
        [sp.CompletedProcess(["cmd"], 3, _STEAM_CM_UNAVAILABLE)] * steamcmd_module.STEAMCMD_RETRIES,
    )

    with pytest.raises(steamcmd_module.SteamCMDError) as error:
        steamcmd_module.download("/srv/game", 476400, True, validate=False)

    assert error.value.returncode == 3
    assert sum(1 for call in calls if isinstance(call, list)) == steamcmd_module.STEAMCMD_RETRIES


class _ClosedStdin:
    def isatty(self):
        raise ValueError("I/O operation on closed file")


def test_run_streaming_treats_closed_stdin_as_no_terminal(monkeypatch):
    import sys

    seen = {}
    real_popen = sp.Popen

    def popen(*args, **kwargs):
        seen["stdin"] = kwargs.get("stdin")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(steamcmd_module.sys, "stdin", _ClosedStdin())
    monkeypatch.setattr(steamcmd_module.sp, "Popen", popen)

    result = steamcmd_module._run_streaming([sys.executable, "-c", "print('steam ok')"])

    assert seen["stdin"] == sp.DEVNULL
    assert result.returncode == 0
    assert "steam ok" in result.stdout

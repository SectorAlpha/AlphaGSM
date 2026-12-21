"""Replay smoke lifecycle decisions using successful CI log messages."""

import os
import subprocess

import pytest

from tests.helpers import REPO_ROOT


GOLDSRC = ("bdserver", "csserver", "csczserver", "dmcserver", "dodserver",
           "hldmserver", "opforserver", "ricochetserver", "svenserver", "tfcserver")
SOURCE = ("bb2server", "bmdmserver", "ccserver", "counterstrike2", "cssserver",
          "dodsserver", "doiserver", "emserver", "fofserver", "gmodserver",
          "hl2dmserver", "hldmsserver", "insserver", "l4dserver", "l4d2server",
          "nmrihserver", "pvkiiserver", "tf2")


@pytest.mark.parametrize("module", GOLDSRC + SOURCE + (
    "argoserver", "lifeisfeudalserver", "groundbranchserver", "solserver", "pcarserver",
    "notdserver", "noonesurvivedserver", "icarusserver", "soulmask", "codwawserver",
    "arksurvivalascended", "onsetserver", "exfilserver", "terraria_vanilla",
    ))
@pytest.mark.parametrize("query_rc", [0, 1])
def test_smoke_readiness_requires_protocol_response(tmp_path, module, query_rc):
    script = (REPO_ROOT / f"tests/smoke_tests/run_{module}.sh").read_text()
    start = (
        'run_start_with_port_retry "$SERVER_NAME"'
        if module == "arksurvivalascended"
        else 'run_alphagsm "$SERVER_NAME" start'
    )
    lifecycle = script[script.index(start):]
    log = tmp_path / "server.log"
    log.write_text(
        "Connection to Steam servers successful.\n"
        "VAC secure mode is activated.\n"
        "Server loaded. Entering simulation...\n"
        "GameNetDriver SteamSocketsNetDriver_1 started listening on 27015\n"
        "LogNet: IpNetDriver listening on port 27015\n"
    )
    commands = tmp_path / "commands"
    prelude = '''set -Eeuo pipefail
SERVER_NAME=test
START_TIMEOUT_SECONDS=1
run_alphagsm() { echo "$*" >> "$COMMANDS"; }
run_start_with_port_retry() { echo "$1 start" >> "$COMMANDS"; }
wait_for_ready() { grep -Eq "${3:-ready|started|listening|Done}" "$1"; }
wait_for_log_ready() { wait_for_ready "$@"; }
wait_for_info_protocol() { echo "protocol $2" >> "$COMMANDS"; return "$QUERY_RC"; }
run_stop_or_skip() { echo stop >> "$COMMANDS"; }
'''
    if module == "counterstrike2":
        prelude += '''PYTHON_BIN=python3
run_alphagsm() {
  echo "$*" >> "$COMMANDS"
  if [[ "${2:-}" == info && "${3:-}" == --json ]]; then
    echo '{"protocol":"a2s","port":27015,"map":"de_dust2","players":0,"bots":0,"max_players":16}'
  fi
}
'''
    if module == "codwawserver":
        prelude += '''PYTHON_BIN=python3
run_alphagsm() {
  echo "$*" >> "$COMMANDS"
  if [[ "${2:-}" == info && "${3:-}" == --json ]]; then
    echo '{"protocol":"quake","port":27015,"map":"mp_airfield","players":0,"max_players":16}'
  elif [[ "${2:-}" == status ]]; then
    echo "Server isn't running"
  fi
}
wait_for_codwaw_stopped() { echo closed >> "$COMMANDS"; }
'''
    result = subprocess.run(["bash", "-c", prelude + lifecycle], capture_output=True,
                            env=dict(os.environ, LOG_PATH=str(log), COMMANDS=str(commands),
                                     QUERY_RC=str(query_rc), PORT="27015",
                                     QUERY_PORT="27016"), check=False)
    calls = commands.read_text().splitlines()
    assert (result.returncode == 0) == (query_rc == 0)
    protocol = {
        "solserver": "soldat",
        "soulmask": "tcp",
        "icarusserver": "tcp",
        "notdserver": "tcp",
        "noonesurvivedserver": "tcp",
        "codwawserver": "quake",
        "arksurvivalascended": "source_rcon",
        "onsetserver": "tcp",
        "groundbranchserver": "udp",
        "exfilserver": "a2s",
        "terraria_vanilla": "terraria",
    }.get(module, "a2s")
    protocol_call = f"protocol {protocol}"
    assert protocol_call in calls
    if query_rc == 0:
        assert calls.index(protocol_call) < calls.index("test query") < calls.index("stop")
        assert "test info --json" in calls


@pytest.mark.parametrize("change", [
    {}, {"players": 2, "bots": 2}, {"players": 0, "bots": 1},
    {"map": "de_inferno"}, {"port": 27016}, {"protocol": "tcp"},
])
def test_cs2_smoke_requires_empty_native_map_response(tmp_path, change):
    import json

    script = (REPO_ROOT / "tests/smoke_tests/run_counterstrike2.sh").read_text()
    lifecycle = script[script.index('run_alphagsm "$SERVER_NAME" start'):]
    commands = tmp_path / "commands"
    payload = dict(protocol="a2s", port=27015, map="de_dust2", players=0, bots=0)
    payload.update(change)
    prelude = '''set -Eeuo pipefail
SERVER_NAME=test
PYTHON_BIN=python3
START_TIMEOUT_SECONDS=1
run_alphagsm() {
  echo "$*" >> "$COMMANDS"
  if [[ "${2:-}" == info && "${3:-}" == --json ]]; then
    printf '%s\\n' "$PAYLOAD"
  fi
}
wait_for_info_protocol() { return 0; }
run_stop_or_skip() { echo stop >> "$COMMANDS"; }
'''
    result = subprocess.run(["bash", "-c", prelude + lifecycle], capture_output=True,
                            env=dict(os.environ, COMMANDS=str(commands), PORT="27015",
                                     PAYLOAD=json.dumps(payload)), check=False)
    assert (result.returncode == 0) == (not change)
    if not change:
        assert "stop" in commands.read_text().splitlines()


@pytest.mark.parametrize("listener_port", [27015, 270150])
@pytest.mark.parametrize("query_rc", [0, 1])
def test_exfil_smoke_requires_its_steam_sockets_listener_and_a2s(tmp_path, listener_port, query_rc):
    script = (REPO_ROOT / "tests/smoke_tests/run_exfilserver.sh").read_text()
    lifecycle = script[script.index('run_alphagsm "$SERVER_NAME" start'):]
    log = tmp_path / "server.log"
    log.write_text(f"LogNet: Name:GameNetDriver Def:GameNetDriver SteamSocketsNetDriver_2147482262 started listening on {listener_port}\n")
    prelude = '''set -Eeuo pipefail
SERVER_NAME=test
START_TIMEOUT_SECONDS=1
run_alphagsm() { :; }
wait_for_ready() { grep -Eq "$3" "$1"; }
wait_for_info_protocol() { [[ "$2" == a2s && "$4" == 28015 ]] && return "$QUERY_RC"; }
run_stop_or_skip() { :; }
'''
    result = subprocess.run(["bash", "-c", prelude + lifecycle], capture_output=True,
                            env=dict(os.environ, LOG_PATH=str(log), QUERY_RC=str(query_rc),
                                     PORT="27015", QUERY_PORT="28015"), check=False)
    assert (result.returncode == 0) == (listener_port == 27015 and query_rc == 0)


@pytest.mark.parametrize("log_line,query_rc,expected_rc", [
    ("INF StartGame done", 0, 0),
    ("INF StartGame done", 2, 2),
    ("INF Net: GameSense", 0, 1),
])
def test_sevendaystodie_smoke_readiness(tmp_path, log_line, query_rc, expected_rc):
    script = (REPO_ROOT / "tests/smoke_tests/run_sevendaystodie.sh").read_text()
    lifecycle = script[script.index('run_setup_or_skip_steamcmd "$SERVER_NAME"'):]
    prelude = '''set -Eeuo pipefail
SERVER_NAME=test
START_TIMEOUT_SECONDS=1
PORT=26900
run_setup_or_skip_steamcmd() { echo crossplatform=EOS > "$INSTALL_DIR/platform.cfg"; }
pick_free_port() { echo 26910; }
run_alphagsm() {
  if [[ "$2" == start ]]; then
    grep -qx 'crossplatform=NONE' "$INSTALL_DIR/platform.cfg"
    echo "$LOG_LINE" > "$INSTALL_DIR/output_log__today.txt"
  fi
}
wait_for_glob_ready() { grep -Eq "$3" "$INSTALL_DIR/output_log__today.txt"; }
wait_for_info_protocol() { [[ "$2" == a2s && "$4" == 26910 ]]; return "$QUERY_RC"; }
run_stop_or_skip() { :; }
'''
    result = subprocess.run(["bash", "-c", prelude + lifecycle], capture_output=True,
                            env=dict(os.environ, INSTALL_DIR=str(tmp_path), REPO_ROOT=str(REPO_ROOT),
                                     LOG_LINE=log_line, QUERY_RC=str(query_rc)), check=False)
    assert result.returncode == expected_rc, result.stderr


def test_palworld_accepts_its_listening_message(tmp_path):
    script = (REPO_ROOT / "tests/smoke_tests/run_palworld.sh").read_text()
    readiness = next(line for line in script.splitlines() if line.startswith("wait_for_ready "))
    log = tmp_path / "server.log"
    log.write_text("Running Palworld dedicated server on :28116\n")
    result = subprocess.run(["bash", "-c", '''
START_TIMEOUT_SECONDS=1
wait_for_ready() { grep -Eq "${3:-ready|started|listening|Done}" "$1"; }
''' + readiness], capture_output=True, env=dict(os.environ, LOG_PATH=str(log)), check=False)
    assert result.returncode == 0

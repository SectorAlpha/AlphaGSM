"""Read only allowlisted facts from the integration fixture and its managed game."""

import contextlib
import hashlib
import inspect
import json
import re
import subprocess
import threading
import time
from itertools import islice
from pathlib import Path


def _owned_file(root, candidate):
    return candidate.resolve() == candidate and candidate.is_relative_to(root) and candidate.is_file()


def _tail(path):
    with path.open("rb") as handle:
        handle.seek(max(0, path.stat().st_size - 262144))
        return handle.read(262144).decode("utf-8", errors="replace")


def _steam_events(contents):
    # Emit fixed status labels and numeric results, never a native log line.
    patterns = (
        "SteamServerConnectFailure_t", "SteamServersConnected_t", "SteamServersDisconnected_t",
        "Could not login anonymously", "could not be started in secure mode",
        "Steam server has been shut down", "LogOnResponse", "NoConnection",
        "ServiceUnavailable", "ConnectFailed", "RateLimitExceeded", "AccessDenied",
        "network is unreachable", "Connection refused", "timed out", "Connect to",
        "ConnectionCompleted", "RecvMsgClientLogOnResponse", "Connected to CM",
        "Game has started",
    )
    events = set()
    for line in contents.splitlines():
        if not re.search(r"Steam|CMClient|ConnectionManager|LogOn|game has started|login anonymously", line, re.I):
            continue
        for label in patterns:
            if label.lower() in line.lower():
                events.add(label)
        for result in re.findall(r"\b(?:m_eResult|EResult|eResult)\s*[=:]\s*(\d{1,3})\b", line, re.I):
            events.add("EResult=" + result)
    return sorted(events)


def installed_facts(root):
    """Extract native settings, runtime artifacts, and Steam service result labels."""
    root = Path(root).absolute()
    facts = {"settings": {}, "binary_identity": {}, "steam_events": {}, "steam_identifiers": {}}
    config = root / "Configuration/ServerSettings.cfg"
    if _owned_file(root, config):
        match_settings = r"^\s*(portNumber|steamAuthPort|asyncPort|pingPort|maxPlayers|isPrivate|enablePingLimit)\s*=\s*'(\d{1,5}|True|False)'"
        facts["settings"] = dict(re.findall(match_settings, _tail(config), re.M))
        configured = _tail(config)
        facts["server_settings_sha256"] = hashlib.sha256(config.read_bytes()).hexdigest()
        if re.search(r"^\s*serverName\s*=\s*'My Heat Server'", configured, re.M):
            facts["config_name"] = "vendor_default"
        elif re.search(r"^\s*serverName\s*=\s*'AlphaGSM itheatserver'", configured, re.M):
            facts["config_name"] = "alphagsm_fixture_default"
    for relative in ("steamapps/appmanifest_996600.acf", "steam_appid.txt"):
        path = root / relative
        if _owned_file(root, path):
            data = _tail(path).strip()
            if relative.endswith(".acf"):
                facts["steam_identifiers"].update(re.findall(r'"(appid|buildid)"\s+"(\d{1,12})"', data))
            elif re.fullmatch(r"\d{1,12}", data):
                facts["steam_identifiers"]["steam_appid.txt"] = data

    libraries = re.compile(
        r"(?:Heat|Server)\.exe|(?:steam(?:client|_api)(?:64)?|lib(?:eay32|ssl[\w.-]*|crypto[\w.-]*)|ssleay32|UnityPlayer)\.dll", re.I
    )
    folders = ("", "Heat_Data/Plugins", "Heat_Data/Plugins/x86_64", "Server_Data/Plugins",
               "Server_Data/Plugins/x86_64", "EasyAntiCheat")
    for name in folders:
        folder = root / name
        if folder.resolve() != folder or not folder.is_dir():
            continue
        for entry in islice(folder.iterdir(), 512):
            if not libraries.fullmatch(entry.name) or not _owned_file(root, entry):
                continue
            size = entry.stat().st_size
            if size > 96 * 1024 * 1024:
                continue
            digest = hashlib.sha256()
            markers = set()
            with entry.open("rb") as handle:
                carry = b""
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
                    markers.update(re.findall(rb"OpenSSL \d+\.\d+\.\d+[a-z]{0,2}\b", carry + chunk))
                    carry = chunk[-32:]
            facts["binary_identity"][str(entry.relative_to(root))] = {
                "sha256": digest.hexdigest(), "bytes": size,
                "openssl_markers": sorted(marker.decode("ascii") for marker in markers),
            }

    roots = [root / "Logs", root / "logs", root / "Heat_Data", root / "Server_Data",
             root / ".alphagsm-wineprefix/drive_c/Program Files (x86)/Steam/logs",
             root / ".alphagsm-wineprefix/drive_c/Program Files/Steam/logs"]
    log_name = re.compile(r"(?:connection_log(?:\.previous)?|console_log|output_log|Console[^/]*)\.txt|Player\.log", re.I)
    for index, directory in enumerate(roots):
        if directory.resolve() != directory or not directory.is_dir():
            continue
        for entry in islice(directory.iterdir(), 128):
            if not log_name.fullmatch(entry.name) or not _owned_file(root, entry):
                continue
            # The bucket and index identify the origin without printing file names.
            facts["steam_events"][f"log_group_{index}_{len(facts['steam_events'])}"] = _steam_events(_tail(entry))
    return facts


def runtime_sample(game_port, query_port):
    """Sample only configured binds, Valve transport port/state and known module names."""
    import re
    from pathlib import Path

    bound = set()
    connections = set()
    modules = set()
    process_masks = set()
    for protocol in ("tcp", "tcp6", "udp", "udp6"):
        rows = Path("/proc/net", protocol)
        if not rows.is_file():
            continue
        for line in rows.read_text().splitlines()[1:]:
            entries = line.split()
            local_port = int(entries[1].split(":")[1], 16)
            remote_port = int(entries[2].split(":")[1], 16)
            if local_port in (game_port, query_port, game_port + 4):
                bound.add((protocol, local_port, entries[3]))
            if remote_port == 443 or 27000 <= remote_port <= 27100:
                connections.add((protocol, remote_port, entries[3]))
    for pid in Path("/proc").iterdir():
        if not pid.name.isdigit():
            continue
        try:
            game_modules = set()
            with (pid / "maps").open() as handle:
                for line in handle:
                    name = line.rsplit("/", 1)[-1].strip()
                    if re.fullmatch(r"(?:Heat|Server)\.exe|(?:steam(?:client|_api)(?:64)?|lib(?:eay32|crypto[\w.-]*)|ssleay32)\.dll", name, re.I):
                        game_modules.add(name.lower())
            modules.update(game_modules)
            if "heat.exe" in game_modules or "server.exe" in game_modules:
                # Report only this one known setting from owned fixture processes.
                environ = (pid / "environ").read_bytes().split(b"\0")
                values = [key.split(b"=", 1)[1] for key in environ if key.startswith(b"OPENSSL_ia32cap=")]
                state = "default" if not values else "masked" if values == [b":~0x20000000"] else "other"
                process_masks.add(("Heat.exe" if "heat.exe" in game_modules else "Server.exe", state))
        except OSError:
            continue
    return {"bound": sorted(bound), "candidate_peer_ports": sorted(connections), "mapped_modules": sorted(modules),
            "process_sha_masks": sorted(process_masks)}


@contextlib.contextmanager
def observe_heat(install_dir, game_port, query_port):
    """Observe early launch concurrently, preserving all normal command and query checks."""
    finished = threading.Event()

    def sample():
        script = "import json\n" + inspect.getsource(runtime_sample)
        script += f"\nprint(json.dumps(runtime_sample({int(game_port)}, {int(query_port)})))"
        started = time.monotonic()
        previous = None
        while not finished.is_set() and time.monotonic() - started < 180:
            try:
                command = ["docker", "exec", "alphagsm-itheatserver", "python3", "-c", script]
                run = subprocess.run(command, capture_output=True, text=True, timeout=5, check=False)
                if run.returncode == 0:
                    record = json.loads(run.stdout)
                    if record != previous:
                        print("[heat-observation] runtime " + json.dumps(
                            {"seconds": round(time.monotonic() - started), **record}), flush=True)
                        previous = record
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
            finished.wait(4)

    try:
        cpu = Path("/proc/cpuinfo").read_text().split("\n\n", 1)[0]
        model = re.search(r"^model name\s*:\s*([ A-Za-z0-9@().+_-]{1,120})$", cpu, re.M)
        print("[heat-observation] cpu " + json.dumps({
            "model": model.group(1) if model else None,
            "vendor": next((v for v in ("GenuineIntel", "AuthenticAMD") if v in cpu), None), "sha_ni": bool(re.search(r"\bsha_ni\b", cpu))
        }), flush=True)
    except OSError:
        pass
    worker = threading.Thread(target=sample, daemon=True)
    worker.start()
    try:
        yield
    finally:
        finished.set()
        worker.join(timeout=6)
        try:
            print("[heat-observation] installation " + json.dumps(installed_facts(install_dir)), flush=True)
        except (OSError, ValueError) as exc:
            print("[heat-observation] installation metadata unavailable: " + type(exc).__name__, flush=True)


def verify_image_comparison(base, masked):
    """Require identical base filesystem and launch configuration except the one mask."""
    assert base["RootFS"]["Layers"] == masked["RootFS"]["Layers"]
    base_config = dict(base["Config"])
    masked_config = dict(masked["Config"])
    environment = "OPENSSL_ia32cap=:~0x20000000"
    base_env = base_config.pop("Env")
    masked_env = masked_config.pop("Env")
    assert not any(value.startswith("OPENSSL_ia32cap=") for value in base_env)
    assert environment in masked_env
    assert [value for value in masked_env if value != environment] == base_env
    # Legacy Docker stores its parent image digest under Config.Image.
    base_config.pop("Image", None)
    masked_config.pop("Image", None)
    assert base_config == masked_config


def prepare_comparison_image(image):
    """Build one runner-local config-only image; never publish its contents."""
    import uuid

    # Both names are locally assigned, independent of registry reference syntax.
    suffix = uuid.uuid4().hex
    base_name = "alphagsm-heat-control-" + suffix
    masked_name = "alphagsm-heat-masked-" + suffix
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True, check=False).returncode:
        subprocess.run(["docker", "pull", image], check=True)
    subprocess.run(["docker", "tag", image, base_name], check=True)
    subprocess.run(
        ["docker", "build", "--pull=false", "--network=none", "-t", masked_name, "-"],
        input=f"FROM {base_name}\nENV OPENSSL_ia32cap=:~0x20000000\n", text=True, check=True,
    )
    base, masked = json.loads(subprocess.check_output(
        ["docker", "image", "inspect", base_name, masked_name], text=True))
    verify_image_comparison(base, masked)
    print("[heat-comparison] runtime images", json.dumps({
        "base": base["Id"], "masked": masked["Id"], "layers": base["RootFS"]["Layers"],
    }), flush=True)
    return base_name, masked_name


def run_comparison(launch):
    """Retain every trial's native verdict; an original failure still fails the test."""
    import pytest

    original_error = None
    outcomes = {}
    for stage in ("baseline-before", "masked", "baseline-after"):
        print("[heat-comparison] beginning", stage, flush=True)
        try:
            launch(stage)
        except (AssertionError, pytest.fail.Exception, subprocess.SubprocessError, OSError) as exc:
            outcomes[stage] = type(exc).__name__
            if original_error is None:
                original_error = exc
        else:
            outcomes[stage] = "pass"
        print("[heat-comparison] outcomes", json.dumps(outcomes), flush=True)
    if original_error is not None:
        raise original_error

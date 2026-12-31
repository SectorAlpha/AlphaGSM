"""CI-only bounded symbol-category probe; never evaluates target expressions.

The root watchdog holds a pidfd, validates the exact disposable executable/owner,
limits LLDB to main/GameThread frames and verifies detach/resume, including timeout.
Raw debugger output, arguments, addresses, source paths and memory are discarded.
"""
import json
from itertools import islice
import os
from pathlib import Path
import re
import select
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time

CATEGORIES = {"engine-tick", "world-tick", "engine-init", "tick-rate", "timer-wait",
              "steam-callback", "package-loading", "task-wait", "unknown"}
NATIVE_EXE = "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping"


def classify_symbol(symbol):
    """Reduce a function symbol to a fixed category without publishing its text."""
    symbol = symbol or ""
    for needles, category in (
        (("UpdateTimeAndHandleMaxTickRate",), "tick-rate"),
        (("UWorld::Tick",), "world-tick"),
        (("FEngineLoop::Tick", "UGameEngine::Tick"), "engine-tick"),
        (("FEngineLoop::Init", "FEngineLoop::PreInit"), "engine-init"),
        (("nanosleep", "PlatformProcess::Sleep"), "timer-wait"),
        (("SteamGameServer_RunCallbacks", "SteamAPI_RunCallbacks"), "steam-callback"),
        (("LoadPackage", "AsyncLoading", "ProcessLoading"), "package-loading"),
        (("pthread_cond", "futex", "FEventLinux::Wait"), "task-wait"),
    ):
        if any(needle in symbol for needle in needles):
            return category
    return "unknown"


def symbol_identifier(symbol):
    """Allow a bounded compiletime identifier, never parameters/addresses/paths."""
    if not isinstance(symbol, str):
        return None
    identifier = symbol.partition("(")[0]
    return identifier if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_:.$~]{0,159}", identifier, re.ASCII) else None


def module_tag(module_path, fixture):
    """Release fixture identifiers only for the canonical executable file."""
    path = Path(module_path)
    try:
        if path.is_absolute() and path.resolve(strict=True) == Path(fixture).resolve(strict=True) and path.is_file():
            return "fixture"
    except (OSError, RuntimeError):
        pass
    if path.name in {"steamclient.so", "libsteam_api.so"}:
        return "steam"
    if path.name in {"libc.so.6", "libpthread.so.0", "libstdc++.so.6", "libgcc_s.so.1", "ld-linux-x86-64.so.2"}:
        return "system"
    return "other"


def read_save_class(stream):
    """Read only the bounded GVAS v2/v3 header, stopping before save properties.

    Header field layout corroborated by the primary gvas/uesave implementations:
    https://docs.rs/gvas/latest/src/gvas/lib.rs.html
    """
    consumed = 0

    def take(size):
        nonlocal consumed
        if not 0 <= size <= 8192 - consumed:
            raise ValueError("oversized save header")
        value = stream.read(size)
        consumed += size
        if len(value) != size:
            raise ValueError("incomplete save header")
        return value

    def integer():
        return struct.unpack("<I", take(4))[0]

    def string(limit):
        length = struct.unpack("<i", take(4))[0]
        if abs(length) > limit:
            raise ValueError("oversized header string")
        if not length:
            return ""
        width = 2 if length < 0 else 1
        raw = take(abs(length) * width)
        if raw[-width:] != b"\0" * width:
            raise ValueError("invalid string terminator")
        return raw[:-width].decode("utf-16-le" if width == 2 else "ascii")

    try:
        if take(4) != b"GVAS":
            return None
        version = integer()
        if version not in {2, 3}:
            return None
        take(8 if version == 3 else 4)  # Package versions, not property data.
        take(10)  # Engine version components.
        string(512)  # Engine branch, deliberately never returned.
        if integer() != 3:
            return None
        count = integer()
        if count > 256:
            return None
        take(count * 20)  # Custom version GUIDs and numbers.
        name = string(161)
        if re.fullmatch(r"/Script/FrozenFlame\.[A-Za-z_][A-Za-z0-9_]{0,127}", name, re.ASCII):
            return name.rsplit(".", 1)[1]
        if re.fullmatch(r"FSaveGame[A-Za-z0-9_]{0,119}", name, re.ASCII):
            return name
        if re.fullmatch(r"/Game/FrozenFlame/(?:[A-Za-z_][A-Za-z0-9_]*/)*[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?", name, re.ASCII):
            leaf = name.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
            return leaf if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", leaf, re.ASCII) else None
    except (OSError, ValueError, struct.error, TypeError):
        pass
    return None


def save_inventory(install, *, include_classes=False):
    """Count bounded local save metadata and known header only; omit names/content."""
    install = Path(install).resolve(strict=True)
    root = install / "FrozenFlame/Saved/SaveGames"
    result = {"files": 0, "bytes": 0, "unreal_headers": 0}
    if include_classes:
        result["classes"] = {}
    if root.is_symlink() or not root.resolve().is_relative_to(install) or not root.is_dir():
        return result
    pending, examined = [(root, 0)], 0
    while pending and examined < 256 and result["files"] < 64:
        directory, depth = pending.pop()
        try:
            entries = list(islice(directory.iterdir(), 256 - examined))
        except OSError:
            continue
        for path in entries:
            examined += 1
            try:
                if path.is_symlink() or not path.resolve().is_relative_to(root):
                    continue
                if path.is_dir():
                    if depth < 2:
                        pending.append((path, depth + 1))
                    continue
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(descriptor, "rb", buffering=0) as stream:
                    metadata = os.fstat(stream.fileno())
                    if not stat.S_ISREG(metadata.st_mode):
                        continue
                    result["files"] += 1
                    result["bytes"] += metadata.st_size
                    has_header = stream.read(4) == b"GVAS"
                    result["unreal_headers"] += has_header
                    if include_classes and has_header:
                        stream.seek(0)
                        name = read_save_class(stream)
                        if name and (name in result["classes"] or len(result["classes"]) < 8):
                            result["classes"][name] = result["classes"].get(name, 0) + 1
                if result["files"] >= 64:
                    return result
            except OSError:
                continue
    return result


def read_record(path):
    with path.open("rb") as stream:
        data = stream.read(8193)
    if len(data) > 8192:
        raise ValueError("oversized procfs record")
    return data.decode("ascii", errors="replace")


def identity(pid, executable, uid):
    """Exact executable, all UID fields and start time; no raw procfs text escapes."""
    if type(pid) is not int or not 0 < pid < 2**31:
        raise ValueError("invalid fixture pid")
    process = Path("/proc") / str(pid)
    if (process / "exe").resolve(strict=True) != Path(executable).resolve(strict=True):
        raise ValueError("different executable")
    status = dict(line.split(":", 1) for line in read_record(process / "status").splitlines() if ":" in line)
    owners = status["Uid"].split()
    if len(owners) != 4 or any(int(owner) != uid for owner in owners):
        raise ValueError("different owner")
    fields = read_record(process / "stat").rpartition(")")[2].split()
    start = int(fields[19])
    if start <= 0:
        raise ValueError("invalid process start")
    return {"start": start, "state": fields[0], "tracer": int(status["TracerPid"])}


def worker(debugger, lldb, control_path):
    """Run within LLDB's interpreter, collecting no expressions/locals/memory dumps."""
    config = json.loads(Path(control_path).read_text())
    output = Path(config["output"])
    result = {"status": "attach-failed", "attached": False, "frames": []}
    process = None
    try:
        observed = identity(config["pid"], config["exe"], config["uid"])
        if observed["start"] != config["start"] or observed["tracer"] or observed["state"] in {"T", "t"}:
            raise ValueError("fixture changed")
        poller = select.poll()
        poller.register(config["pidfd"], select.POLLIN)
        if poller.poll(0):
            raise ValueError("fixture exited")
        debugger.SetAsync(False)
        target = debugger.CreateTarget(None)
        error = lldb.SBError()
        process = target.AttachToProcessWithID(debugger.GetListener(), config["pid"], error)
        if not error.Success() or not process.IsValid():
            return
        observed = identity(config["pid"], config["exe"], config["uid"])
        if observed["start"] != config["start"] or poller.poll(0):
            raise ValueError("fixture changed")
        result["attached"] = True
        result["status"] = "attached"
        output.write_text(json.dumps(result))
        if config["stall"]:
            time.sleep(60)  # hosted watchdog fixture ONLY; never enabled by the game CLI
        selected = [("main", process.GetThreadByID(config["pid"]))]
        for index in range(min(process.GetNumThreads(), 64)):
            thread = process.GetThreadAtIndex(index)
            if thread.GetThreadID() != config["pid"] and thread.GetName() == "GameThread":
                selected.append(("game", thread))
                break
        for role, thread in selected:
            if thread.IsValid():
                categories, identifiers, modules = [], [], []
                for index in range(min(thread.GetNumFrames(), 12)):
                    frame = thread.GetFrameAtIndex(index)
                    name = frame.GetFunctionName() or frame.GetSymbol().GetName()
                    file_spec = frame.GetModule().GetFileSpec()
                    module_path = Path(file_spec.GetDirectory() or "") / (file_spec.GetFilename() or "")
                    tag = module_tag(module_path, config["exe"])
                    categories.append(classify_symbol(name))
                    identifiers.append(symbol_identifier(name) if tag == "fixture" else None)
                    modules.append(tag)
                result["frames"].append({"role": role, "categories": categories,
                                         "identifiers": identifiers, "modules": modules})
        result["status"] = "observed"
    except Exception:
        result["status"] = "unavailable"
    finally:
        if process is not None and process.IsValid():
            detached = process.Detach(False)
            if not detached.Success():
                result["status"] = "detach-failed"
        output.write_text(json.dumps(result))


def run_probe(pid, executable, uid, timeout=10, stall=False):
    """Root watchdog; timeout kills the debugger group, then checks the pinned target."""
    before = identity(pid, executable, uid)
    if before["tracer"] or before["state"] in {"T", "t"}:
        raise ValueError("fixture already stopped or traced")
    result = {"status": "unavailable", "attached": False, "frames": [],
              "timed_out": False, "resume_verified": False}
    pidfd = os.pidfd_open(pid)
    try:
        if identity(pid, executable, uid)["start"] != before["start"]:
            raise ValueError("fixture changed")
        with tempfile.TemporaryDirectory(prefix="alphagsm-stack-") as directory:
            root = Path(directory)
            output, control, commands = root / "result.json", root / "control.json", root / "commands.lldb"
            config = {"pid": pid, "exe": str(Path(executable).resolve()), "uid": uid,
                      "start": before["start"], "pidfd": pidfd, "output": str(output), "stall": stall}
            control.write_text(json.dumps(config))
            commands.write_text("\n".join([
                "settings set target.load-script-from-symbol-file false",
                "settings set target.load-cwd-lldbinit false",
                "settings set target.process.detach-keeps-stopped false",
                "script import runpy; runpy.run_path(" + repr(str(Path(__file__).resolve()))
                + ")[\"worker\"](lldb.debugger, lldb, " + repr(str(control)) + ")",
                "quit", "",
            ]))
            with open(os.devnull, "wb") as discarded:
                child = subprocess.Popen(["/usr/bin/lldb-18", "--no-lldbinit", "--batch",
                                          "--source-quietly", "--source", str(commands)],
                                         stdout=discarded, stderr=discarded,
                                         start_new_session=True, pass_fds=(pidfd,))
                try:
                    child.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    result["timed_out"] = True
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=3)
            try:
                payload = json.loads(read_record(output))
                if payload.get("status") in {"attach-failed", "attached", "observed", "unavailable", "detach-failed"}:
                    result["status"] = payload["status"]
                    result["attached"] = payload.get("attached") is True
                    rows = payload.get("frames", [])
                    for row in rows[:2]:
                        if row.get("role") in {"main", "game"}:
                            result["frames"].append({"role": row["role"], "categories":
                                [category if category in CATEGORIES else "unknown"
                                 for category in row.get("categories", [])[:12]],
                                "identifiers": [symbol_identifier(name) for name in row.get("identifiers", [])[:12]],
                                "modules": [tag if tag in {"fixture", "steam", "system"} else "other"
                                            for tag in row.get("modules", [])[:12]]})
            except (OSError, ValueError, KeyError, TypeError):
                pass
    finally:
        # A pidfd signal cannot accidentally resume a newly recycled numeric PID.
        try:
            if identity(pid, executable, uid)["start"] == before["start"]:
                signal.pidfd_send_signal(pidfd, signal.SIGCONT)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    after = identity(pid, executable, uid)
                    if after["start"] == before["start"] and after["tracer"] == 0 and after["state"] not in {"T", "t"}:
                        result["resume_verified"] = True
                        break
                    time.sleep(.05)
        except (OSError, ValueError, KeyError, IndexError):
            result["status"] = "fixture-exited"
        os.close(pidfd)
    if result["timed_out"]:
        result["status"] = "timeout"
    return result


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--save-metadata":
        install = Path(sys.argv[2]).resolve(strict=True)
        expected = (install / NATIVE_EXE).resolve(strict=True)
        if (os.environ.get("GITHUB_ACTIONS") != "true" or install.stat().st_uid != os.geteuid()
                or not expected.is_relative_to(install) or not expected.is_file()):
            raise SystemExit("This metadata probe requires the owned disposable CI fixture")
        print(json.dumps(save_inventory(install, include_classes=True)), flush=True)
        return
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.geteuid() != 0:
        raise SystemExit("This probe is limited to the disposable GitHub fixture")
    install = Path(sys.argv[1]).resolve(strict=True)
    expected = (install / NATIVE_EXE).resolve(strict=True)
    if not expected.is_relative_to(install):
        raise SystemExit("Invalid native fixture path")
    uid = int(os.environ["SUDO_UID"])
    candidates = []
    for process in islice(Path("/proc").iterdir(), 4096):
        if process.name.isascii() and process.name.isdecimal():
            try:
                pid = int(process.name)
                identity(pid, expected, uid)
                candidates.append(pid)
            except (OSError, ValueError, KeyError, IndexError):
                continue
    if len(candidates) != 1:
        print(json.dumps({"status": "no-unique-owned-fixture"}), flush=True)
        return
    result = run_probe(candidates[0], expected, uid)
    result["save_inventory"] = save_inventory(install)
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()

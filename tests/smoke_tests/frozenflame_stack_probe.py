"""CI-only bounded symbol-category probe; never evaluates target expressions.

The root watchdog holds a pidfd, validates the exact disposable executable/owner,
limits LLDB to main/GameThread frames and verifies detach/resume, including timeout.
Raw debugger output, arguments, addresses, source paths and memory are discarded.
"""
import json
from itertools import islice
import os
from pathlib import Path
import select
import signal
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
                categories = [classify_symbol(thread.GetFrameAtIndex(index).GetFunctionName())
                              for index in range(min(thread.GetNumFrames(), 12))]
                result["frames"].append({"role": role, "categories": categories})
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
                                 for category in row.get("categories", [])[:12]]})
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
    print(json.dumps(run_probe(candidates[0], expected, uid)), flush=True)


if __name__ == "__main__":
    main()

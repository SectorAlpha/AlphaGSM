"""Report bounded The Front startup facts from the CI-owned installation."""

import hashlib
import json
import os
from pathlib import Path
import re
import sys


def owned_file(root, path):
    """Restrict reads to regular files under this exact installation."""
    return path.is_file() and path.resolve().is_relative_to(root.resolve())


def install_facts(root):
    """Compare the exact depot build and executable across runners."""
    binary = root / "ProjectWar/Binaries/Linux/TheFrontServer"
    manifest = root / "steamapps/appmanifest_2334200.acf"
    digest = build_id = None
    if owned_file(root, binary):
        with binary.open("rb") as handle:
            checksum = hashlib.sha256()
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                checksum.update(chunk)
            digest = checksum.hexdigest()
    if owned_file(root, manifest):
        with manifest.open("rb") as handle:
            match = re.search(rb'"buildid"\s+"([0-9]{1,16})"', handle.read(65536))
        if match:
            build_id = match[1].decode()
    return {"executableSha256": digest, "steamBuildId": build_id}


def host_facts():
    """Record hardware and available memory without printing the environment."""
    cpu = Path("/proc/cpuinfo").read_text().split("\n\n", 1)[0]
    fields = dict(line.split(":", 1) for line in cpu.splitlines() if ":" in line)
    fields = {k.strip(): v.strip() for k, v in fields.items()}
    memory = Path("/proc/meminfo").read_text().splitlines()
    return {
        "cpuModel": fields.get("model name", "")[:100],
        "cpuFlags": fields.get("flags", "").split()[:256],
        "availableCpuCount": len(os.sched_getaffinity(0)),
        "memoryAvailableKiB": next((int(m.split()[1]) for m in memory
                                    if m.startswith("MemAvailable:")), None),
    }


def crash_facts(root):
    """Extract stack symbols only, excluding raw arguments, paths, and memory."""
    saved = root / "ProjectWar/Saved"
    patterns = ("Crashes/*/CrashContext.runtime-xml", "Crashes/*/Diagnostics.txt",
                "Logs/ProjectWar.log", "Logs/TheFrontServer.log")
    files = []
    symbols = []
    frame = re.compile(
        r"\b0x[0-9A-Fa-f]+\s+"
        r"(TheFrontServer|lib[A-Za-z0-9_.+-]{1,64})!"
        r"([A-Za-z_~][A-Za-z0-9_:~]{0,140})(?:\(|\s|$)"
    )
    for pattern in patterns:
        for path in sorted(saved.glob(pattern))[:8]:
            if not owned_file(root, path):
                continue
            files.append(path.name)
            with path.open("rb") as handle:
                handle.seek(max(0, path.stat().st_size - 131072))
                data = handle.read(131072).decode(errors="replace")
            for module, symbol in frame.findall(data):
                label = f"{module}!{symbol}"
                if label not in symbols and len(symbols) < 25:
                    symbols.append(label)
    return {"crashFiles": files, "stackSymbols": symbols}


def report(phase, root):
    """Keep diagnostics observational if a runner lacks a file or capability."""
    facts = {}
    readers = (host_facts, lambda: install_facts(root)) if phase == "startup" else (
        lambda: crash_facts(root),)
    for reader in readers:
        try:
            facts.update(reader())
        except (OSError, ValueError) as error:
            facts["readError"] = type(error).__name__
    print(f"The Front {phase} evidence: {json.dumps(facts, sort_keys=True)}", flush=True)


if __name__ == "__main__":
    report(sys.argv[1], Path(sys.argv[2]))

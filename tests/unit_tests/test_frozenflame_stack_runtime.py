"""Hosted-only debugger detach/watchdog proof using a fresh owned C fixture."""
import importlib.util
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import time


def main():
    probe_path = Path(__file__).resolve().parents[1] / "smoke_tests/frozenflame_stack_probe.py"
    spec = importlib.util.spec_from_file_location("stack_probe", probe_path)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    assert os.geteuid() == 0, "Run on the disposable hosted runner with sudo"
    with tempfile.TemporaryDirectory(prefix="stack-fixture-") as directory:
        root = Path(directory)
        source = root / "fixture.c"
        source.write_text('''#include <stdio.h>
#include <unistd.h>
int main(int argc, char **argv) {
  unsigned long ticks = 0;
  if (argc != 2) return 1;
  for (;;) { FILE *f = fopen(argv[1], "w"); if (!f) return 2;
    fprintf(f, "%lu\\n", ++ticks); fclose(f); usleep(50000); }
}
''')
        executable = root / "FrozenFlame/Binaries/Linux/FrozenFlameServer-Linux-Shipping"
        executable.parent.mkdir(parents=True)
        subprocess.run(["cc", "-g", "-O0", str(source), "-o", str(executable)], check=True)
        counter = root / "ticks"
        process = subprocess.Popen([str(executable), str(counter)])
        try:
            deadline = time.monotonic() + 3
            while not counter.exists() and time.monotonic() < deadline:
                time.sleep(.05)
            assert counter.exists()
            for forced_timeout in (False, True):
                result = probe.run_probe(process.pid, executable, os.getuid(),
                                         timeout=6 if forced_timeout else 12,
                                         stall=forced_timeout)
                print(json.dumps({"forced_timeout": forced_timeout, "result": result}), flush=True)
                assert result["attached"] is True, "The probe must actually attach"
                assert result["resume_verified"] is True
                assert result["timed_out"] is forced_timeout
                if not forced_timeout:
                    assert any(frame == "timer-wait" for row in result["frames"] for frame in row["categories"])
                    assert "main" in result["frames"][0]["identifiers"], "Owned fixture symbols were not observed"
                before = int(counter.read_text())
                time.sleep(.2)
                assert int(counter.read_text()) > before, "Fixture did not continue after detach"
                identity = probe.identity(process.pid, executable, os.getuid())
                assert identity["tracer"] == 0 and identity["state"] not in {"T", "t"}
                assert process.poll() is None
            environment = {**os.environ, "SUDO_UID": str(os.getuid()), "GITHUB_ACTIONS": "true"}
            cli = subprocess.run([sys.executable, str(probe_path), str(root)],
                                 env=environment, check=True, capture_output=True, text=True, timeout=20)
            result = json.loads(cli.stdout)
            print(json.dumps({"exact_install_cli": result}), flush=True)
            assert result["attached"] and result["resume_verified"]
            assert not result["timed_out"]
            assert result["save_inventory"] == {"files": 0, "bytes": 0, "unreal_headers": 0}
            metadata = subprocess.run([sys.executable, str(probe_path), "--save-metadata", str(root)],
                                      env=environment, check=True, capture_output=True, text=True, timeout=5)
            assert json.loads(metadata.stdout) == {"files": 0, "bytes": 0, "unreal_headers": 0, "classes": {}}
            environment["SUDO_UID"] = str(os.getuid() + 1)
            rejected = subprocess.run([sys.executable, str(probe_path), str(root)],
                                      env=environment, check=True, capture_output=True, text=True, timeout=5)
            assert json.loads(rejected.stdout) == {"status": "no-unique-owned-fixture"}
        finally:
            process.terminate()
            process.wait(timeout=3)
    print("PASS: normal detach and forced debugger timeout both resume the exact owned fixture")


if __name__ == "__main__":
    main()

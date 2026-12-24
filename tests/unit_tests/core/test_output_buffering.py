"""Callers reading CLI output through a pipe must see progress as it happens."""
import io
import os
import queue
import runpy
import subprocess
import sys
import threading
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]


def _read_line(stream, timeout):
    lines = queue.Queue()
    threading.Thread(target=lambda: lines.put(stream.readline()), daemon=True).start()
    try:
        return lines.get(timeout=timeout).strip()
    except queue.Empty:
        return None


def test_stdout_is_line_buffered_when_piped(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"),
               HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    env.pop("PYTHONUNBUFFERED", None)
    script = (
        "import os, time\n"
        "from core.main import configure_output_streams\n"
        "configure_output_streams()\n"
        "os.write(2, b'imported\\n')\n"
        "print('a')\n"
        "time.sleep(30)\n"
    )
    with subprocess.Popen([sys.executable, "-c", script], cwd=tmp_path, env=env, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            # Wait out interpreter start-up so the deadline below measures only buffering.
            assert _read_line(process.stderr, 30) == "imported"
            assert _read_line(process.stdout, 1) == "a"
        finally:
            process.kill()


class RecordingStream(io.StringIO):
    def __init__(self):
        super().__init__()
        self.options = {}

    def reconfigure(self, **options):
        self.options.update(options)


def test_configure_output_streams_tolerates_streams_without_reconfigure(monkeypatch):
    main_module = import_module("core.main")
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", None)

    main_module.configure_output_streams()


def test_main_configures_output_streams(monkeypatch):
    main_module = import_module("core.main")
    out, err = RecordingStream(), RecordingStream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)

    assert main_module.main("alphagsm", ["--version"]) == 0

    assert out.options == err.options == {"line_buffering": True}


@pytest.mark.parametrize("argument, module_name, entry_point", [
    ("control", "core.control.cli", "dispatch"),
    ("desktop", "core.desktop", "dispatch"),
    ("--_download", "downloader", "run_download_helper"),
])
def test_launcher_configures_output_streams_before_early_exits(
        monkeypatch, argument, module_name, entry_point):
    out, err = RecordingStream(), RecordingStream()
    seen = []

    def early_exit(_args):
        seen.append((dict(out.options), dict(err.options)))
        return 0

    import_module(module_name)
    monkeypatch.setitem(sys.modules, module_name, SimpleNamespace(**{entry_point: early_exit}))
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", ["alphagsm", argument])

    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(REPO_ROOT / "alphagsm"), run_name="__main__")

    assert result.value.code == 0
    assert seen == [({"line_buffering": True}, {"line_buffering": True})]

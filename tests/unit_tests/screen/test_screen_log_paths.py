"""GNU screen must write real output to the configured, literal log directory."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import uuid

import pytest

from screen import screen as legacy_screen
from screen.backend import ProcessError
from screen.screen_backend import ScreenBackend


def configured_writer(root, log_directory, writer, monkeypatch):
    """Use the shipped template through either supported screenrc writer."""
    profile = root / "profile"
    profile.mkdir(exist_ok=True)
    configuration = profile / "screenrc"
    tag = "SG-" + uuid.uuid4().hex[:8] + "#"
    if writer == "backend":
        backend = ScreenBackend(tag, str(log_directory), 1, str(configuration),
                                str(Path(legacy_screen.__file__).parent))
        # Render without start() touching any shared screen session discovery.
        return backend._write_screenrc, configuration, tag, ProcessError  # pylint: disable=protected-access
    settings = SimpleNamespace(user=SimpleNamespace(
        getsection=lambda _name: {"alphagsm_path": str(profile)}))
    monkeypatch.setattr(legacy_screen, "settings", settings)
    monkeypatch.setattr(legacy_screen, "SCREENRC", str(configuration))
    monkeypatch.setattr(legacy_screen, "LOGPATH", str(log_directory))
    return legacy_screen.write_screenrc, configuration, tag, legacy_screen.ScreenError


@pytest.mark.skipif(os.name == "nt" or shutil.which("screen") is None,
                    reason="Requires the real GNU screen executable")
@pytest.mark.parametrize("writer", ["backend", "legacy"])
@pytest.mark.parametrize("directory", ["home with spaces é", "literal 'quote' \"double\" #hash $ALPHAGSM_SCREEN_ESCAPE \\back %Y\tend"])
def test_native_screen_logs_to_the_exact_literal_directory(writer, directory, monkeypatch):
    # GNU screen's Unix socket pathname has a small limit; never use a long
    # pytest path or the user's default shared screen socket namespace.
    with tempfile.TemporaryDirectory(prefix="sg-") as temporary:
        root = Path(temporary)
        sockets = root / "s"
        sockets.mkdir(mode=0o700)
        logs = root / directory / "logs"
        logs.mkdir(parents=True)
        write, configuration, tag, _error = configured_writer(root, logs, writer, monkeypatch)
        write()
        session = tag + "literal"
        environment = {**os.environ, "HOME": str(root), "SCREENDIR": str(sockets),
                       "TERM": "xterm", "ALPHAGSM_SCREEN_ESCAPE": "must-not-substitute"}
        try:
            result = subprocess.run(
                [shutil.which("screen"), "-D", "-m", "-L", "-S", session, "-c", str(configuration),
                 "/bin/sh", "-c", "printf 'native-screen-path-proof\\n'; sleep 0.05"],
                env=environment, cwd=root, capture_output=True, timeout=5, check=False,
            )
            assert result.returncode == 0, "The isolated GNU screen fixture did not exit successfully"
            expected = logs / (session + ".log")
            assert expected.is_file(), "GNU screen ignored or changed the configured literal log path"
            assert "native-screen-path-proof" in expected.read_text(encoding="utf-8")
        finally:
            subprocess.run([shutil.which("screen"), "-S", session, "-X", "quit"],
                           env=environment, cwd=root, capture_output=True, timeout=5, check=False)


@pytest.mark.skipif(os.name == "nt", reason="The screen backend is unavailable on Windows")
@pytest.mark.parametrize("writer", ["backend", "legacy"])
def test_existing_user_screenrc_is_preserved(writer, tmp_path, monkeypatch):
    logs = tmp_path / "home with spaces é" / "logs"
    write, configuration, _tag, _error = configured_writer(tmp_path, logs, writer, monkeypatch)
    configuration.write_text("# existing user preferences\n", encoding="utf-8")
    write()
    assert configuration.read_text(encoding="utf-8") == "# existing user preferences\n"


@pytest.mark.skipif(os.name == "nt", reason="The screen backend is unavailable on Windows")
@pytest.mark.parametrize("writer", ["backend", "legacy"])
@pytest.mark.parametrize("line_break", ["\n", "\r"])
def test_generated_screenrc_rejects_log_paths_with_line_breaks(writer, line_break, tmp_path, monkeypatch):
    logs = tmp_path / ("logs" + line_break + "logfile injected")
    write, configuration, _tag, error = configured_writer(tmp_path, logs, writer, monkeypatch)
    with pytest.raises(error, match="line break"):
        write()
    assert not configuration.exists(), "An invalid log path must not write an injected screen command"

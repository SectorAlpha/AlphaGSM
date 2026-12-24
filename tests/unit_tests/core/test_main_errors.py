"""CLI failures print one clear error line, never the full help."""

import importlib
import sys

import pytest

main_module = importlib.import_module("core.main")


@pytest.fixture(autouse=True)
def datastore(monkeypatch, tmp_path):
    """Keep every server definition inside the test directory."""
    path = tmp_path / "conf"
    monkeypatch.setattr(main_module.servermodule, "DATAPATH", str(path))
    monkeypatch.setattr(main_module, "DEBUG", False)
    # Restored after each test; run() points them at the captured streams.
    monkeypatch.setattr(main_module, "stderr", main_module.stderr)
    monkeypatch.setattr(main_module, "stdout", main_module.stdout)
    return path


def run(capsys, *args):
    """Run the CLI and return (status, stdout, stderr)."""
    # core.main binds the streams at import time, before capsys replaces them.
    main_module.stderr, main_module.stdout = sys.stderr, sys.stdout
    status = main_module.main("alphagsm", list(args))
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def create(capsys, tag="x"):
    """Register a server without setting it up."""
    result = run(capsys, tag, "create", "minecraft.vanilla")
    assert result[0] == 0
    return result


def test_unknown_server_prints_one_line(capsys):
    status, out, err = run(capsys, "nosuch", "status")
    assert status == 1
    assert len(err.splitlines()) <= 2
    assert err.startswith("Error: Can't find server 'nosuch'")
    assert "Top-level commands" not in out + err


def test_unknown_module_prints_one_line(capsys):
    status, out, err = run(capsys, "x", "create", "minecraft.nope")
    assert status == 1
    assert len(err.splitlines()) == 1
    assert err.startswith("Error: Can't create server: ")
    assert "Can't find module: minecraft.nope" in err
    assert "Top-level commands" not in out + err


def test_unknown_command_points_to_help(capsys):
    create(capsys)
    status, out, err = run(capsys, "x", "frobnicate")
    assert status == 2
    assert err.splitlines() == [
        "Error: Unknown command 'frobnicate'",
        "Run 'alphagsm x help' for usage.",
    ]
    assert out == ""


def test_parse_error_points_to_command_help(capsys):
    create(capsys)
    status, _, err = run(capsys, "x", "status", "--bogus")
    assert status == 2
    lines = err.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("Error: Can't parse arguments for 'status': ")
    assert lines[1] == "Run 'alphagsm x help status' for usage."


@pytest.mark.parametrize(
    "args,status,usage",
    [
        (["x", "create"], 2, "Run 'alphagsm x help create' for usage."),
        (["x"], 2, "Run 'alphagsm x help' for usage."),
        (["status", "start"], 2, "Run 'alphagsm --help' for usage."),
        (["0", "status"], 2, "Run 'alphagsm --help' for usage."),
    ],
)
def test_usage_errors_are_two_lines(capsys, args, status, usage):
    result, out, err = run(capsys, *args)
    assert result == status
    assert out == ""
    lines = err.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("Error: ")
    assert lines[1] == usage


def test_followup_other_than_setup_points_to_create_help(capsys):
    status, out, err = run(capsys, "x", "create", "minecraft.vanilla", "start")
    assert status == 2
    assert out == "Server created\n"
    assert err.splitlines() == [
        "Error: Only setup can be called after create",
        "Run 'alphagsm x help create' for usage.",
    ]


def test_create_success_prints_no_help(capsys):
    status, out, _ = create(capsys)
    assert status == 0
    assert out == "Server created\n"


@pytest.mark.parametrize("command", ["list", "status"])
def test_star_with_no_servers_is_empty_success(capsys, datastore, command):
    assert run(capsys, "*", command) == (0, "", "")
    datastore.mkdir()
    assert run(capsys, "*", command) == (0, "", "")


def test_star_start_with_no_servers_is_one_line_failure(capsys):
    assert run(capsys, "*", "start") == (1, "", "Error: No servers found for 'start'\n")


def test_star_user_with_named_server_stays_a_failure(capsys):
    status, out, err = run(capsys, "*/x", "list")
    assert status == 1
    assert out == ""
    assert err.startswith("Error: Can't specify a server but '*' user\n")


def test_format_error_flattens_tuple_args():
    error = main_module.ServerError("Error reading data", OSError(13, "Permission denied"))
    assert main_module.format_error(error) == "Error reading data: [Errno 13] Permission denied"
    assert main_module.format_error(RuntimeError()) == "RuntimeError"


@pytest.mark.parametrize(
    "error,status,expected",
    [
        (main_module.ServerError("bad run"), 1, "Error: bad run\n"),
        (
            main_module.ServerError("Error: Can't stop a server that isn't running"),
            1,
            "Error: Can't stop a server that isn't running\n",
        ),
        (main_module.ServerError("Error can't kill server"), 1, "Error: Can't kill server\n"),
        (KeyError("exe_name"), 3, "Error: Command 'status' failed: 'exe_name'\n"),
        (RuntimeError("a\nb\nc\nd"), 3, "Error: Command 'status' failed: a\nb\nc d\n"),
    ],
)
def test_error_prefix_is_consistent(capsys, monkeypatch, error, status, expected):
    create(capsys)

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(main_module.Server, "run_command", fail)
    assert run(capsys, "x", "status") == (status, "", expected)


def test_debug_still_prints_traceback(capsys, monkeypatch):
    monkeypatch.setattr(main_module, "DEBUG", True)
    status, _, err = run(capsys, "nosuch", "status")
    assert status == 1
    assert "Traceback (most recent call last)" in err
    assert "Error: Can't find server 'nosuch'" in err


def test_bare_help_prints_help(capsys):
    status, out, err = run(capsys, "help")
    assert status == 0
    assert "Top-level commands" in out
    assert "Error" not in err

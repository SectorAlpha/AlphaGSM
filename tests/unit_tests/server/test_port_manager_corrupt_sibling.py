"""One corrupt server definition must not stop port checks for the healthy ones."""

import server.port_manager as port_manager
import server.server as server_module


def _healthy(monkeypatch, tmp_path):
    port_manager.reset_skip_warnings()
    monkeypatch.setattr(server_module, "DATAPATH", str(tmp_path))
    healthy = server_module.Server("a", "minecraft.vanilla")
    healthy.data["port"] = 25570
    return healthy


def test_corrupt_sibling_does_not_block_healthy_server(monkeypatch, tmp_path, capsys):
    healthy = _healthy(monkeypatch, tmp_path)
    (tmp_path / "b.json").write_text('{"module": "minecraft.vanilla", "port": "abc"}')

    assert port_manager.detect_conflicts(healthy, include_live=False) == []

    err = capsys.readouterr().err
    assert err.startswith("Warning: Skipping server 'b': ")
    assert "abc" in err
    assert "port_manager.py" not in err and "RuntimeWarning" not in err


def test_unreadable_sibling_is_skipped_with_a_warning(monkeypatch, tmp_path, capsys):
    healthy = _healthy(monkeypatch, tmp_path)
    (tmp_path / "b.json").write_text("{")

    assert port_manager.detect_conflicts(healthy, include_live=False) == []
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 1 and lines[0].startswith("Warning: Skipping server 'b': ")


def test_skip_warning_prints_once_across_shift_search(monkeypatch, tmp_path, capsys):
    port_manager.reset_skip_warnings()
    healthy = _healthy(monkeypatch, tmp_path)
    (tmp_path / "b.json").write_text('{"module": "minecraft.vanilla", "port": "abc"}')
    clash = {(25570,), (25571,), (25569,)}
    monkeypatch.setattr(port_manager, "probe_live_listener",
                        lambda ip, port: (port,) in clash)

    recommendation = port_manager.recommend_shift(healthy)

    assert recommendation is not None and recommendation.offset == 2
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith("Warning:")]
    assert len(lines) == 1
    assert lines[0].startswith("Warning: Skipping server 'b': ")

"""A mistyped port is asked for again; a bad port value is refused in one line."""

import io
from types import SimpleNamespace

import pytest

from server.errors import ServerError
from utils.gamemodules import common as gamemodule_common
from utils.gamemodules.terraria import common as terraria_common


class Data(dict):
    def save(self):
        pass


class Terminal(io.StringIO):
    def isatty(self):
        return True


def _common_port(server, ask, port):
    gamemodule_common.configure_port(server, ask, port, default_port=25565, prompt="Port:")


def _terraria_port(server, ask, port):
    terraria_common.configure_base(
        server, ask, port, "/srv/terraria",
        exe_name="TerrariaServer", download_name="t.zip", version="1", url="u",
    )


CONFIGURERS = pytest.mark.parametrize("configure", [_common_port, _terraria_port])


@CONFIGURERS
def test_interactive_bad_port_is_asked_again(configure, monkeypatch, capsys):
    server = SimpleNamespace(name="example", data=Data())
    answers = iter(["x", "70000", "25570"])
    monkeypatch.setattr("sys.stdin", Terminal())
    monkeypatch.setattr(
        "builtins.input",
        lambda prompt: next(answers) if "port" in prompt.lower() else "",
    )

    configure(server, True, None)

    assert server.data["port"] == 25570
    out = capsys.readouterr().out
    assert out.splitlines() == ["x isn't a valid port number", "70000 isn't a valid port number"]


@CONFIGURERS
@pytest.mark.parametrize("bad", [0, 70000, "x"])
def test_noask_bad_port_is_refused(configure, bad):
    server = SimpleNamespace(name="example", data=Data())

    with pytest.raises(ServerError) as error:
        configure(server, False, bad)

    assert str(error.value) == "Can't set the port: '{}' isn't a valid port number".format(bad)
    assert "port" not in server.data


def test_port_zero_stays_valid_where_it_is_the_module_default():
    server = SimpleNamespace(name="example", data=Data())

    gamemodule_common.configure_port(server, False, None, default_port=0, prompt="Port:")

    assert server.data["port"] == 0

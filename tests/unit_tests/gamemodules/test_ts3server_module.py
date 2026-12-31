import pytest

import gamemodules.ts3server as ts3server


class DummyData(dict):
    def __init__(self):
        super().__init__()
        self.saved = 0

    def save(self):
        self.saved += 1


class DummyServer:
    def __init__(self, name="alpha"):
        self.name = name
        self.data = DummyData()


def test_resolve_teamspeak_download_uses_explicit_version():
    version, url = ts3server.resolve_teamspeak_download("3.13.7")

    assert version == "3.13.7"
    assert url.endswith("/3.13.7/teamspeak3-server_linux_amd64-3.13.7.tar.bz2")


def test_resolve_teamspeak_download_parses_download_page(monkeypatch):
    monkeypatch.setattr(ts3server, "_read_download_page", lambda: 'href="https://files.teamspeak-services.com/releases/server/3.13.7/teamspeak3-server_linux_amd64-3.13.7.tar.bz2"')

    version, url = ts3server.resolve_teamspeak_download()

    assert version == "3.13.7"
    assert url.endswith("/3.13.7/teamspeak3-server_linux_amd64-3.13.7.tar.bz2")


def test_ts3_configure_sets_defaults(tmp_path):
    server = DummyServer("tsalpha")

    args, kwargs = ts3server.configure(server, ask=False, dir=str(tmp_path), version="3.13.7")

    assert args == ()
    assert kwargs == {}
    assert server.data["port"] == 9987
    assert server.data["queryport"] == "10011"
    assert server.data["filetransferport"] == "30033"
    assert server.data["download_name"] == "teamspeak3-server_linux_amd64-3.13.7.tar.bz2"


def test_ts3_install_extracts_archive(tmp_path, monkeypatch):
    server = DummyServer("tsalpha")
    server.data.update(
        {
            "dir": str(tmp_path) + "/",
            "exe_name": "ts3server",
            "url": "http://example.com/ts3.tar.bz2",
            "download_name": "teamspeak3-server_linux_amd64-3.13.7.tar.bz2",
        }
    )
    download_root = tmp_path / "download"
    extracted = download_root / "teamspeak3-server_linux_amd64"
    binary = extracted / "ts3server"
    binary.parent.mkdir(parents=True)
    binary.write_text("")

    monkeypatch.setattr(ts3server.downloader, "getpath", lambda module, args: str(download_root))

    ts3server.install(server)

    assert (tmp_path / "ts3server").exists()
    assert server.data["current_url"] == "http://example.com/ts3.tar.bz2"


def test_ts3_get_start_command_builds_ports(tmp_path):
    server = DummyServer("tsalpha")
    exe = tmp_path / "ts3server"
    exe.write_text("")
    server.data.update(
        {
            "dir": str(tmp_path) + "/",
            "exe_name": "ts3server",
            "port": 9987,
            "queryport": "10011",
            "filetransferport": "30033",
            "license_accepted": True,
        }
    )

    cmd, cwd = ts3server.get_start_command(server)

    assert cmd[0] == "./ts3server"
    assert "default_voice_port=9987" in cmd
    assert "query_port=10011" in cmd
    assert "filetransfer_port=30033" in cmd
    assert cwd == server.data["dir"]


def test_ts3_runtime_requirements_include_udp_and_tcp_ports(tmp_path):
    (tmp_path / "ts3server").write_text("")
    server = DummyServer("tsalpha")
    server.data.update(
        {
            "dir": str(tmp_path) + "/",
            "exe_name": "ts3server",
            "port": 9987,
            "queryport": "10011",
            "filetransferport": "30033",
            "license_accepted": True,
        }
    )

    requirements = ts3server.get_runtime_requirements(server)
    spec = ts3server.get_container_spec(server)

    assert requirements["engine"] == "docker"
    assert requirements["family"] == "service-console"
    assert requirements["mounts"] == [
        {"source": str(tmp_path) + "/", "target": "/srv/server", "mode": "rw"}
    ]
    assert requirements["ports"] == [
        {"host": 9987, "container": 9987, "protocol": "udp"},
        {"host": 10011, "container": 10011, "protocol": "tcp"},
        {"host": 30033, "container": 30033, "protocol": "tcp"},
    ]
    assert spec["working_dir"] == "/srv/server"
    assert spec["command"][0] == "./ts3server"
    assert "network_mode" not in spec


@pytest.mark.parametrize("modern", [False, True])
def test_mariadb_command_keeps_password_out_of_argv_and_joins_private_network(tmp_path, modern):
    server = DummyServer("Voice One")
    if modern:
        (tmp_path / "ts3server_migrate.sh").write_text("")
    exe = tmp_path / "ts3server"
    exe.write_text("")
    server.data.update(
        {
            "dir": str(tmp_path) + "/",
            "exe_name": "ts3server",
            "port": 9987,
            "queryport": "10011",
            "filetransferport": "30033",
            "license_accepted": True,
            "db_mode": "mariadb",
            "db_name": "sa_teamspeak",
            "db_user": "root",
            "db_password": "secret-value",
            "runtime": "docker",
            "licensepath": "/srv/server",
        }
    )

    cmd, _cwd = ts3server.get_start_command(server)
    spec = ts3server.get_container_spec(server)
    parameter = (tmp_path / "ts3db_mariadb.ini").read_text()

    assert cmd[:2] == (["./ts3server_migrate.sh", "--run"] if modern else ["./ts3server", "default_voice_port=9987"])
    assert "dbsqlpath=sql/" in cmd
    assert "dbsqlcreatepath=create_mariadb/" in cmd
    assert "dbplugin=ts3db_mariadb" in cmd
    assert "dbpluginparameter=ts3db_mariadb.ini" in cmd
    assert "licensepath=/srv/server" in cmd
    assert all("secret-value" not in argument for argument in cmd)
    assert "host=database" in parameter
    assert "database=sa_teamspeak" in parameter
    assert "password=secret-value" in parameter
    assert oct((tmp_path / "ts3db_mariadb.ini").stat().st_mode & 0o777) == "0o600"
    assert spec["network_mode"] == "alphagsm-ts3-voice-one"
    assert spec["env"]["LD_LIBRARY_PATH"] == "/srv/server/redist"
    assert spec["env"]["LANG"] == "C.UTF-8"
    created = ts3server.managed_database_run_args(server, initialize=False)
    assert "mariadb:11.5" in created
    assert not any(argument == "-p" or argument.startswith("127.0.0.1:") or argument.startswith("0.0.0.0:") for argument in created)
    fresh = ts3server.managed_database_run_args(server, initialize=True)
    assert not any(argument.startswith("MYSQL_USER=") for argument in fresh)


def test_resolve_teamspeak_download_preserves_advertised_archive(monkeypatch):
    url = ('https://files.teamspeak-services.com/releases/server/3.15.0/'
           'teamspeak3-server_linux_amd64-3.15.0.tar.gz')
    monkeypatch.setattr(ts3server, '_read_download_page', lambda: f'<a href="{url}">Download</a>')

    assert ts3server.resolve_teamspeak_download() == ('3.15.0', url)


def test_ts3_configure_keeps_gzip_archive_name(tmp_path, monkeypatch):
    server = DummyServer('tsalpha')
    url = ('https://files.teamspeak-services.com/releases/server/3.15.0/'
           'teamspeak3-server_linux_amd64-3.15.0.tar.gz')
    monkeypatch.setattr(ts3server, 'resolve_teamspeak_download', lambda **_kw: ('3.15.0', url))

    ts3server.configure(server, ask=False, dir=str(tmp_path))

    assert server.data['download_name'] == 'teamspeak3-server_linux_amd64-3.15.0.tar.gz'


def test_ts3_install_uses_gzip_extraction(tmp_path, monkeypatch):
    server = DummyServer('tsalpha')
    server.data.update({'dir': str(tmp_path / 'installed'), 'exe_name': 'ts3server',
                        'url': 'https://example.com/ts3.tar.gz', 'download_name': 'ts3.tar.gz'})
    extracted = tmp_path / 'download' / 'teamspeak3-server_linux_amd64'
    extracted.mkdir(parents=True)
    (extracted / 'ts3server').write_text('')
    requests = []
    def getpath(module, args):
        requests.append((module, args))
        return str(extracted.parent)
    monkeypatch.setattr(ts3server.downloader, 'getpath', getpath)

    ts3server.install(server)

    assert requests == [('url', (server.data['url'], 'ts3.tar.gz', 'tar.gz'))]


def test_resolve_teamspeak_download_explicit_modern_version_uses_gzip():
    version, url = ts3server.resolve_teamspeak_download('3.15.0')
    assert version == '3.15.0'
    assert url.endswith('/3.15.0/teamspeak3-server_linux_amd64-3.15.0.tar.gz')


def test_ts3_start_uses_bundled_legacy_argument_migration(tmp_path):
    server = DummyServer('tsalpha')
    (tmp_path / 'ts3server').write_text('')
    (tmp_path / 'ts3server_migrate.sh').write_text('')
    server.data.update({'dir': str(tmp_path), 'exe_name': 'ts3server',
                        'port': 9987, 'queryport': 10011, 'filetransferport': 30033,
                        'license_accepted': True})

    command, cwd = ts3server.get_start_command(server)

    assert command[:2] == ['./ts3server_migrate.sh', '--run']
    assert 'default_voice_port=9987' in command
    assert 'query_port=10011' in command
    assert 'license_accepted=1' in command
    assert cwd == str(tmp_path)


def test_ts3_start_preserves_custom_executable_with_migration_script(tmp_path):
    server = DummyServer('tsalpha')
    (tmp_path / 'custom-ts3server').write_text('')
    (tmp_path / 'ts3server_migrate.sh').write_text('')
    server.data.update({'dir': str(tmp_path), 'exe_name': 'custom-ts3server',
                        'port': 9987, 'queryport': 10011, 'filetransferport': 30033,
                        'license_accepted': True})

    command, cwd = ts3server.get_start_command(server)

    assert command[0] == './custom-ts3server'
    assert 'default_voice_port=9987' in command
    assert cwd == str(tmp_path)

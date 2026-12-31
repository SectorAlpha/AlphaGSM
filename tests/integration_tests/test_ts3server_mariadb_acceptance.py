"""Temporary hosted acceptance of the TS3 3.15 managed MariaDB path."""
import json
import secrets
import subprocess

import pytest

from conftest import (
    alphagsm_env, pick_free_tcp_port, require_command, require_integration_opt_in,
    run_alphagsm, run_and_assert_ok, wait_for_info_protocol, wait_for_tcp_closed,
    wait_for_udp_closed, write_config,
)

pytestmark = [pytest.mark.integration]


def test_ts3server_mariadb_lifecycle(tmp_path):
    require_integration_opt_in()
    require_command('docker')
    server_name = 'itts3mariadb'
    home = tmp_path / 'home'
    home.mkdir()
    install = tmp_path / 'server'
    config = tmp_path / 'alphagsm.conf'
    write_config(config, home, runtime_backend='docker', module_name='ts3server')
    env = alphagsm_env(config)
    ports = set()
    while len(ports) < 3:
        ports.add(pick_free_tcp_port())
    voice, query, transfer = ports
    run_and_assert_ok(env, server_name, 'create', 'ts3server')
    run_and_assert_ok(env, server_name, 'set', 'queryport', str(query))
    run_and_assert_ok(env, server_name, 'set', 'filetransferport', str(transfer))
    run_and_assert_ok(env, server_name, 'setup', '-n', str(voice), str(install))
    assert (install / 'ts3server_migrate.sh').is_file()
    db_password = secrets.token_hex(24)
    for key, value in [('db_mode', 'mariadb'), ('db_name', 'ts3'),
                       ('db_user', 'ts3'), ('db_password', db_password)]:
        run_and_assert_ok(env, server_name, 'set', key, value)
    try:
        run_and_assert_ok(env, server_name, 'start')
        wait_for_info_protocol(env, server_name, 'ts3', 180, expected_port=query)
        run_and_assert_ok(env, server_name, 'status')
        result = run_and_assert_ok(env, server_name, 'query')
        assert 'Server is responding' in result.stdout
        result = run_and_assert_ok(env, server_name, 'info')
        assert 'Clients  :' in result.stdout
        result = run_and_assert_ok(env, server_name, 'info', '--json', '--detailed')
        info = json.loads(result.stdout.strip())
        assert info['protocol'] == 'ts3'
        assert info['clients_online'] == 0
        assert info['max_clients'] > 0
        assert info['channels']
        running = subprocess.run(['docker', 'inspect', '-f', '{{.State.Running}}',
                                  'alphagsm-ts3-db-' + server_name],
                                 capture_output=True, text=True, check=True)
        assert running.stdout.strip() == 'true'
        # Feed the fresh test password over stdin, never argv or logs.
        database = subprocess.run(
            ['docker', 'exec', '-i', 'alphagsm-ts3-db-' + server_name,
             'sh', '-c', 'IFS= read -r MYSQL_PWD; export MYSQL_PWD; '
             'exec mariadb --user=ts3 --database=ts3 --batch --skip-column-names '
             '--execute="SELECT COUNT(*) FROM servers;"'],
            input=db_password + '\n', capture_output=True, text=True, check=True,
        )
        count = int(database.stdout.strip())
        print('Fresh managed MariaDB TeamSpeak servers rows:', count)
        assert count > 0
        assert (install / 'ts3db_mariadb.ini').stat().st_mode & 0o777 == 0o600
        run_and_assert_ok(env, server_name, 'stop')
        wait_for_udp_closed('127.0.0.1', voice, 90)
        wait_for_tcp_closed('127.0.0.1', query, 90)
        wait_for_tcp_closed('127.0.0.1', transfer, 90)
    finally:
        run_alphagsm(env, server_name, 'stop')
        subprocess.run(['docker', 'rm', '-f', 'alphagsm-ts3-db-' + server_name],
                       check=False, capture_output=True)
        subprocess.run(['docker', 'network', 'rm', 'alphagsm-ts3-' + server_name],
                       check=False, capture_output=True)

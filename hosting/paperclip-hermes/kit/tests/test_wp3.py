"""WP3 host contracts and failure recovery; all credentials generated in memory."""
import argparse
import base64
import contextlib
import uuid
from contextlib import contextmanager, redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
import os
import re
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

import pytest
import yaml

KIT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('control', KIT / 'kit-control.py')
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)
r = c.r
NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolate_host_state(tmp_path, monkeypatch):
    monkeypatch.setattr(r, '_utcnow', lambda: NOW)
    monkeypatch.setattr(r, 'STATE_DIR', tmp_path / 'default-state')
    monkeypatch.setattr(c, 'STATE', tmp_path / 'default-state')
    monkeypatch.setattr(r, 'LOCK_DIR', tmp_path / 'default-lock')
    monkeypatch.setattr(c, 'HOST', tmp_path / 'default-host')
    (tmp_path / 'apt.conf.d').mkdir()
    monkeypatch.setattr(c, 'APT_CONF', tmp_path / 'apt.conf.d')
    (tmp_path / 'default-sbin').mkdir()
    monkeypatch.setattr(c, 'SBIN', tmp_path / 'default-sbin')
    monkeypatch.setattr(c, 'REBOOT_REQUIRED', tmp_path / 'reboot-required')
    (tmp_path / 'default-units').mkdir()
    monkeypatch.setattr(c, 'UNITS', tmp_path / 'default-units')
    monkeypatch.setattr(c, 'CGROUP', tmp_path / 'cgroup')
    # Upgrade fixtures model an installed immutable checkout, not this edit tree.
    monkeypatch.setattr(r, 'kit_modified', lambda: False)


def delegation(**changes):
    now = NOW
    query = dict(sv='2023-11-03', sr='c', sp='cw', spr='https', sig=base64.b64encode(secrets.token_bytes(32)).decode(),
                 skoid=str(uuid.uuid4()), sktid=str(uuid.uuid4()), sks='b', skv='2023-11-03',
                 skt=(now - timedelta(minutes=1)).isoformat(),
                 ske=(now + timedelta(days=6)).isoformat(), se=(now + timedelta(days=5)).isoformat())
    for key, value in changes.items():
        if value is None:
            query.pop(key, None)
        else:
            query[key] = value
    return 'https://storage.example.test/backups?' + urlencode(query)


def test_user_delegation_accept():
    assert r.sas_url(delegation(sp='cw')).scheme == 'https'


def test_create_only_sas_rejected_before_any_upload():
    with patch.object(r.urllib.request, 'build_opener') as opener, pytest.raises(r.RecoveryError):
        r.sas_url(delegation(sp='c'))
    opener.assert_not_called()


@pytest.mark.parametrize('change', [dict(si='policy'), dict(skoid=None), dict(sktid=None),
    dict(ske=None), dict(skt=None), dict(sks='f'), dict(se=None), dict(sp='wc'), dict(sp='rcw'),
    dict(sp='cwl'), dict(sp='cwd'), dict(sr='b'), dict(ss='b'), dict(srt='co'),
    dict(ske=(NOW+timedelta(days=8)).isoformat()),
    dict(ske=(NOW-timedelta(seconds=1)).isoformat()),
    dict(se=(NOW+timedelta(days=7)).isoformat()),
    dict(skt=(NOW+timedelta(minutes=5)).isoformat()),
    dict(ske='unparseable'), dict(ske='2026-01-01')])
def test_shared_key_disabled_rejects_service_account_policy_and_broad_sas(change):
    # Local acceptance gate rejects these before any request; disabling Shared
    # Key cannot be bypassed by substituting a service/account/stored-policy SAS.
    with pytest.raises(r.RecoveryError):
        r.sas_url(delegation(**change))


def test_upload_metadata_on_single_put_and_block_commit(tmp_path):
    archive = tmp_path / 'blob'
    archive.write_bytes(secrets.token_bytes(64))
    for limit in (100, 1):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.status = 201
        response.headers = {'x-ms-version-id': 'test-version', 'ETag': 'test-etag'}
        with patch.object(r, 'SINGLE_PUT_LIMIT', limit), patch.object(r.urllib.request, 'build_opener', return_value=opener):
            result = r.upload(r.sas_url(delegation()), archive, 'unique.age', {'target': 'test', 'reason': 'nightly'})
        final = opener.open.call_args.args[0]
        assert final.get_header('X-ms-meta-target') == 'test'
        assert final.get_header('X-ms-meta-reason') == 'nightly'
        assert result['version'] == 'test-version'
        requests = [call.args[0] for call in opener.open.call_args_list]
        assert all(req.get_header('X-ms-version') == '2023-11-03' for req in requests)
        if limit == 1:
            assert '&comp=block&' in requests[0].full_url
            assert '&comp=blocklist' in requests[-1].full_url
        else:
            assert len(requests) == 1 and 'comp=block' not in final.full_url


@pytest.mark.parametrize('reason', ['nightly', 'pre-stop', 'pre-upgrade', 'canary', 'final'])
def test_metadata_and_durable_receipts(tmp_path, reason):
    archive = tmp_path / 'blob'
    archive.write_bytes(secrets.token_bytes(64))
    args = SimpleNamespace(reason=reason, canary=reason=='canary', target='fixture', vm_id='fixture-vm', stop_operation_id='stop-1')
    with patch.object(r, 'STATE_DIR', tmp_path / 'status'), patch.object(r, 'upload', return_value={'version': 'v1'}) as upload:
        receipt = r.publish_backup(args, 'age1'+secrets.token_hex(29), r.sas_url(delegation()), archive, 'unique.age', 
                                   None if reason == 'canary' else {'paperclip_schema': {'applied': [1]}, 'kit_modified': reason == 'final'})
    assert receipt == json.loads((tmp_path/('status/last-canary.json' if reason=='canary' else 'status/last-backup.json')).read_text())
    assert (tmp_path/('status/last-canary.json' if reason=='canary' else 'status/last-backup.json')).stat().st_mode & 0o777 == 0o600
    metadata = upload.call_args_list[0].args[3]
    assert set(metadata) >= {'kit_commit', 'image_digests', 'schema', 'recipient_fp', 'target', 'vm_id', 'backup_id', 'completed_at', 'reason'}
    # Issue 199: what the manifest in the archive says, readable without the backup key. A canary has no manifest.
    assert metadata['kit_modified'] == receipt['kit_modified'] == ('true' if reason == 'final' else 'false')
    assert receipt['sha256'] == r.digest(archive)
    assert receipt['data_backup'] == (reason != 'canary')
    assert upload.call_args_list[1].args[2].startswith('receipts/fixture/')
    assert ('stop_operation_id' in metadata) == (reason in ('pre-stop', 'final'))


@pytest.mark.parametrize('offsite', [True, False])
def test_a_writer_that_runs_again_leaves_no_receipt(tmp_path, offsite):
    # Issue 168: the receipt alone makes a stop count as backed up. Only the encrypted archive may be left.
    archive = tmp_path / 'blob'
    archive.write_bytes(secrets.token_bytes(64))
    args = SimpleNamespace(reason='pre-stop', target='fixture', vm_id='fixture-vm', stop_operation_id='stop-1', local_dir=tmp_path)
    check = MagicMock(side_effect=r.RecoveryError('Services still run'))
    with patch.object(r, 'STATE_DIR', tmp_path / 'status'), patch.object(r, 'upload', return_value={}) as upload, \
         patch.object(r, 'publish_local') as local, pytest.raises(r.RecoveryError, match='still run'):
        r.publish_backup(args, 'age1' + secrets.token_hex(29), r.sas_url(delegation()) if offsite else None, archive,
                         'unique.age', {}, check)
    assert [call.args[2] for call in upload.call_args_list] == (['backups/unique.age'] if offsite else [])
    local.assert_not_called()
    assert not (tmp_path / 'status').exists()


def test_canary_does_not_touch_applications(tmp_path):
    args = SimpleNamespace(work_dir=tmp_path, target='test', vm_id='test', reason='canary')
    with patch.object(r, 'run') as run, patch.object(r, 'publish_backup', return_value={'blob':'canary'}) as publish, patch.object(r, 'Compose') as compose:
        r.canary(args, 'age1'+secrets.token_hex(29), r.sas_url(delegation()))
    compose.assert_not_called()
    assert run.call_args.args[0][0] == 'age'
    assert args.canary
    assert publish.call_count == 1


class Stack:
    def __init__(self, root, paperclip=True):
        self.kit, self.name = KIT, 'fixture'
        self.installed = ['postgres','paperclip','caddy'] if paperclip else ['hermes','sandbox','caddy']
        self.running = set(self.installed)
        self.calls = []
        self.volumes = {}
        for name in self.installed:
            path = root / name
            path.mkdir()
            (path/'state').write_text('old-data')
            self.volumes[name] = path
        self.fail_dump = self.fail_restart = self.fail_restore = False

    @property
    def inventory(self):
        return {name: {'name': 'fixture_' + name, 'mountpoint': str(path), 'created_at': 'fixture-generation'}
                for name, path in self.volumes.items()}

    def fence(self, compose):
        assert compose is self
        self.calls.append(('fence-project',))
        self.running.clear()

    def images(self):
        return {service: {'image_id': 'fixture'} for service in self.installed}

    def services(self):
        return self.installed

    def preserve_build_images(self):
        pass  # This stack models volumes and service state, without Docker images.

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        if args[0] == 'start' and '--wait' in args:
            raise r.RecoveryError('unknown flag: --wait (Compose 2.38.2)')
        if args[0] == 'ps':
            return '\n'.join(s for s in self.installed if s in self.running)
        if args[0] == 'stop':
            self.running -= set(args[3:]) if len(args)>3 else self.running.copy()
        if args[0] == 'start' or args[0] == 'up':
            if self.fail_restart:
                raise r.RecoveryError('restart failed')
            selected = [arg for arg in args[2:] if arg in self.installed]
            self.running.update(selected if '--no-deps' in args else self.installed)
        if 'pg_restore' in args:
            assert self.running == {'postgres'}
            assert kwargs['input_file'].read() == b'database dump'
            if self.fail_restore:
                raise r.RecoveryError('restore failed')
        if 'pg_dump' in args:
            assert 'postgres' in self.running
            assert not set(r.SERVICES) & self.running
            if self.fail_dump:
                raise r.RecoveryError('dump failed')
            kwargs['output'].write(b'database dump')
        if 'pg_database_size' in ' '.join(args):
            return '100'
        return ''


@pytest.mark.parametrize('paperclip', [True, False])
def test_rollback_point_sequence_and_restore_data(tmp_path, paperclip):
    stack = Stack(tmp_path, paperclip)
    point = tmp_path/'rollback'
    with patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory), patch.object(c, 'fence_project', side_effect=stack.fence):
        record = c.rollback_point('create', point, stack)
        assert not stack.running
        assert point.stat().st_mode & 0o777 == 0o700
        for volume in stack.volumes.values():
            (volume/'state').write_text('migration floor: candidate data')
        c.rollback_point('restore', point, stack)
    assert stack.running == set(stack.installed)
    assert all((volume/'state').read_text() == 'old-data' for volume in stack.volumes.values())
    dumps = [index for index,args in enumerate(stack.calls) if 'pg_dump' in args]
    if paperclip:
        stop_db = stack.calls.index(('stop','--timeout','90','postgres'))
        assert dumps[0] < stop_db
        assert 'database.dump' in record['files']
    else:
        assert not dumps
        assert 'database.dump' not in record['files']


def test_dump_failure_restores_old_stack_and_prevents_archives(tmp_path):
    stack = Stack(tmp_path)
    stack.fail_dump = True
    with patch.object(c, 'volume_map') as volumes, pytest.raises(r.RecoveryError, match='dump failed'):
        c.rollback_point('create', tmp_path/'rollback', stack)
    volumes.assert_not_called()
    assert stack.running == set(stack.installed)
    assert ('stop','--timeout','90','postgres') not in stack.calls
    assert any(args[:7] == ('up','-d','--no-recreate','--no-build','--pull','never','--no-deps')
               for args in stack.calls)
    assert not (tmp_path/'rollback').exists()


class StubbornStack(Stack):
    """compose stop returns success, but the service keeps running for the given number of stops (issue 168)."""
    def __init__(self, root, service, stops):
        super().__init__(root)
        self.service, self.stops = service, stops

    def container(self, service):
        return 'fixture-' + service

    def __call__(self, *args, **kwargs):
        if 'pg_dump' in args:
            assert self.running == {'postgres'}
        result = super().__call__(*args, **kwargs)
        if args[0] == 'stop' and self.service in args and self.stops:
            self.stops -= 1
            self.running.add(self.service)
        return result


@pytest.mark.parametrize('service', ['paperclip', 'postgres'])
def test_rollback_point_stops_a_service_that_survived_the_first_stop(tmp_path, capsys, service):
    stack = StubbornStack(tmp_path, service, 1)
    with patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory), \
         patch.object(r, 'running_details', return_value='Status=running'):
        record = c.rollback_point('create', tmp_path/'rollback', stack)
    assert not stack.running
    assert 'database.dump' in record['files']
    assert 'NOTICE ' + service + ' still runs after stop 1 of 2: Status=running' in capsys.readouterr().err


@pytest.mark.parametrize('service', ['paperclip', 'postgres'])
def test_rollback_point_never_reads_beside_a_running_service(tmp_path, service):
    stack = StubbornStack(tmp_path, service, 2)
    with patch.object(c, 'volume_map') as volumes, pytest.raises(r.RecoveryError, match='after two stops: ' + service):
        c.rollback_point('create', tmp_path/'rollback', stack)
    volumes.assert_not_called()
    assert any('pg_dump' in args for args in stack.calls) == (service == 'postgres')
    assert stack.running == set(stack.installed)
    assert not (tmp_path/'rollback').exists()


def test_stop_services_without_a_name_never_stops_the_whole_project(tmp_path):
    stack = Stack(tmp_path)
    r.stop_services(stack, [])
    assert stack.calls == [] and stack.running == set(stack.installed)


def test_running_details_never_fail(tmp_path):
    stack = StubbornStack(tmp_path, 'caddy', 0)
    with patch.object(r, 'run', return_value='{"Status": "running", "Restarting": false, "StartedAt": "a", "Error": "private"}'):
        assert r.running_details(stack, 'caddy') == 'Status=running Restarting=False StartedAt=a FinishedAt=None'
    with patch.object(r, 'run', side_effect=r.RecoveryError('gone')):
        assert r.running_details(stack, 'caddy') == 'state unavailable'


def test_a_signal_while_a_surviving_service_is_inspected_ends_the_operation(tmp_path):
    stack = StubbornStack(tmp_path, 'paperclip', 1)
    with patch.object(r, 'hold_signals') as held, patch.object(c, 'volume_map') as volumes, \
         patch.object(r, 'kit_commit', return_value='unknown'), \
         patch.object(r, 'run', side_effect=lambda *args, **kwargs: r.interrupted(r.signal.SIGTERM, None)), \
         pytest.raises(r.RecoveryError, match='Recovery interrupted'):
        c.rollback_point('create', tmp_path/'rollback', stack)
    held.assert_called()
    assert len([args for args in stack.calls if args[0] == 'stop']) == 1
    volumes.assert_not_called()
    assert not any('pg_dump' in args for args in stack.calls)
    assert stack.running == set(stack.installed)


def test_dump_restart_failure_alerts(tmp_path, capsys):
    stack = Stack(tmp_path)
    stack.fail_dump = stack.fail_restart = True
    with pytest.raises(r.RecoveryError, match='restart failed'):
        c.rollback_point('create', tmp_path/'rollback', stack)
    assert 'ops-alert: previous stack restart failed' in capsys.readouterr().err


def test_upgrade_dump_failure_never_installs_candidate(tmp_path):
    stack = Stack(tmp_path)
    stack.fail_dump = True
    with patch.object(c.r, 'Compose', return_value=stack), patch.object(c, 'STATE', tmp_path/'status'), \
         patch.object(c, 'required_space', return_value=0), patch.object(c.r, 'kit_commit', return_value='a'*40), \
         patch.object(c, 'checkout', return_value=KIT) as checkout, patch.object(c, 'ROLLBACK_ROOT', tmp_path/'points'), \
         pytest.raises(r.RecoveryError, match='dump failed'):
        c.upgrade('b'*40, 'run-1', 0)
    checkout.assert_called_once_with('a' * 40)
    assert stack.running == set(stack.installed)


def test_space_refusal_precedes_stop_or_checkout(tmp_path):
    with patch.object(c.r, 'Compose'), patch.object(c, 'required_space', return_value=100), \
         patch.object(c.shutil, 'disk_usage', return_value=SimpleNamespace(free=99)), \
         patch.object(c, 'rollback_point') as point, patch.object(c, 'checkout') as checkout, \
         patch.object(c, 'STATE', tmp_path/'status'), patch.object(c, 'ROLLBACK_ROOT', tmp_path/'points'), \
         pytest.raises(r.RecoveryError, match='Insufficient free space'):
        c.upgrade('b'*40, 'run', 0)
    point.assert_not_called()
    checkout.assert_not_called()


def test_space_requirement_volumes_plus_database_times_2_2(tmp_path):
    stack = Stack(tmp_path)
    size = sum((path/'state').stat().st_size for path in stack.volumes.values())
    with patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory), patch.object(c, 'fence_project', side_effect=stack.fence):
        assert c.required_space(stack) == __import__('math').ceil((size+100)*2.2)


def test_op_lock_excludes_backup_restore_upgrade(tmp_path):
    with patch.object(r, 'LOCK_DIR', tmp_path/'run'):
        with r.locked():
            with pytest.raises(r.RecoveryError, match='Another host operation'):
                with r.locked():
                    pytest.fail('Overlapping operation was permitted')
    assert (tmp_path/'run/op.lock').stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('profiles,expected', [('paperclip',{'postgres','paperclip','caddy'}),('hermes',{'hermes','sandbox','caddy'}),('paperclip,hermes',{'postgres','paperclip','hermes','sandbox','caddy'})])
def test_profile_matrix_compose_config(tmp_path, profiles, expected):
    root=tmp_path/'kit'; shutil.copytree(KIT, root)
    (root/'.secrets').mkdir()
    (root/'.secrets/compose.env').write_text('COMPOSE_PROFILES='+profiles+'\n')
    env = {name: value for name, value in os.environ.items() if not name.startswith('COMPOSE_')}
    result=subprocess.run(['docker','compose','--env-file','.secrets/compose.env','config','--format','json'],cwd=root,env=env,capture_output=True,text=True,check=True)
    config=json.loads(result.stdout)
    assert set(config['services']) == expected


@pytest.mark.parametrize('settings,provider,resource', [
    ('', 'openai', ''), ('HERMES_PROVIDER=openai\n', 'openai', ''), ('HERMES_PROVIDER=anthropic\n', 'anthropic', ''),
    ('HERMES_PROVIDER=azure-openai\nHERMES_AZURE_RESOURCE=demo\n', 'azure-openai', 'demo')])
def test_compose_mounts_only_the_key_of_the_chosen_provider(tmp_path, settings, provider, resource):
    root = tmp_path / 'kit'; shutil.copytree(KIT, root)
    (root / '.secrets').mkdir()
    (root / '.secrets/compose.env').write_text('COMPOSE_PROFILES=paperclip,hermes\n' + settings)
    env = {name: value for name, value in os.environ.items() if not name.startswith(('COMPOSE_', 'HERMES_'))}
    result = subprocess.run(['docker', 'compose', '--env-file', '.secrets/compose.env', 'config', '--format', 'json'],
                            cwd=root, env=env, capture_output=True, text=True, check=True)
    config = json.loads(result.stdout)
    files = {name: Path(item['file']) for name, item in config['secrets'].items()}
    assert files['provider_api_key'] == root / '.secrets' / (provider + '-api-key')
    assert [name for name, path in files.items() if path.name.endswith('-api-key')] == ['provider_api_key']
    environment = config['services']['hermes']['environment']
    assert (environment['HERMES_PROVIDER'], environment['HERMES_AZURE_RESOURCE']) == (provider, resource)


def test_compose_publishes_two_ports_and_only_on_the_loopback_address():
    services = yaml.safe_load((KIT/'compose.yaml').read_text())['services']
    assert {name: service['ports'] for name, service in services.items() if 'ports' in service} == {
        'paperclip': ['127.0.0.1:3100:3100'], 'hermes': ['127.0.0.1:9119:9119']}
    assert not any('network_mode' in service for service in services.values())  # the host network needs no published port


def test_secret_to_service_isolation_and_capabilities():
    config=yaml.safe_load((KIT/'compose.yaml').read_text())
    services=config['services']
    assert not any('claude' in name or 'anthropic' in name for name in config['secrets'])
    for service in services.values():
        assert not any(name in {'ANTHROPIC_API_KEY', 'CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_AUTH_TOKEN',
                               'CLAUDE_CONFIG_DIR'} or name.startswith('ACPX_AUTH_')
                       for name in service.get('environment', {}))
    intended={
        'postgres_password': {'postgres','paperclip'},
        'better_auth_secret': {'paperclip'}, 'paperclip_agent_jwt_secret': {'paperclip'},
        'paperclip_tool_action_signing_secret': {'paperclip'}, 'paperclip_secrets_master_key': {'paperclip'},
        'hermes_gateway_key': {'hermes'}, 'hermes_dashboard_basic_auth_password': {'hermes'},
        'hermes_dashboard_basic_auth_secret': {'hermes'}, 'provider_api_key': {'hermes'},
        'fixture_github_token': {'paperclip','hermes','sandbox'}, 'sandbox_ssh_key': {'hermes'},
        'sandbox_ssh_public_key': {'sandbox'}}
    for secret, owners in intended.items():
        assert {name for name,service in services.items() if secret in service.get('secrets',[])} == owners
    for name,service in services.items():
        assert service['cap_drop'] == ['ALL']
        assert service['cap_add']
        if name in ('paperclip', 'hermes'):
            assert 'KILL' in service['cap_add']
        assert not any(name in service['environment'] for name in ('OPENAI_API_KEY','AZURE_FOUNDRY_API_KEY','POSTGRES_PASSWORD','BETTER_AUTH_SECRET')) if 'environment' in service else True
        assert not any('backup.env' in mount or 'delivery.key' in mount for mount in service.get('volumes',[]))


def test_non_tty_refused_without_stdin_and_atomic_secret_with_stdin(tmp_path):
    inp=io.TextIOWrapper(io.BytesIO(secrets.token_bytes(16).hex().encode()+b'\n'))
    with patch.object(c, 'KIT', tmp_path), patch.object(sys, 'stdin', inp), pytest.raises(r.RecoveryError,match='--stdin'):
        c.secret_set('openai-api-key')
    with patch.object(c, 'KIT', tmp_path), patch.object(sys,'stdin',inp):
        c.secret_set('openai-api-key', True)
    saved=tmp_path/'.secrets/openai-api-key'
    assert saved.stat().st_mode & 0o777 == 0o600
    assert saved.read_bytes().strip()
    assert not (tmp_path/'.secrets/compose.env').exists()


def anthropic_key(kind='api03-'):
    return 'sk-ant-' + kind + secrets.token_hex(8)


def set_secret(name, value):
    with patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(value.encode() + b'\n'))):
        c.secret_set(name, True)


def test_provider_keys_are_stored_also_during_an_open_upgrade(tmp_path):
    c.journal('healthy-awaiting-handoff')
    with patch.object(c, 'KIT', tmp_path):
        for name, value in (('openai-api-key', 'sk-proj-' + secrets.token_hex(8)), ('azure-openai-api-key', secrets.token_hex(32)),
                            ('anthropic-api-key', anthropic_key())):
            set_secret(name, value)
            assert (tmp_path / '.secrets' / name).read_text() == value + '\n'
            assert (tmp_path / '.secrets' / name).stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize('name,value', [
    ('openai-api-key', anthropic_key('oat01-')), ('azure-openai-api-key', anthropic_key()), ('anthropic-api-key', anthropic_key('oat01-')),
    ('anthropic-api-key', anthropic_key('admin01-')), ('anthropic-api-key', secrets.token_hex(32))], ids=['openai', 'azure', 'plan', 'admin', 'other'])
def test_a_key_for_the_wrong_provider_is_not_stored(tmp_path, name, value):
    with patch.object(c, 'KIT', tmp_path), pytest.raises(r.RecoveryError, match='^' + name + ': this is ') as error:
        set_secret(name, value)
    assert value not in str(error.value)
    assert not (tmp_path / '.secrets').exists()


def test_secret_cli_rejects_non_tty(tmp_path):
    copied = tmp_path / 'kit'
    shutil.copytree(KIT, copied)
    recovery = copied / 'backup-restore.py'
    recovery.write_text(recovery.read_text().replace("LOCK_DIR = Path('/run/paperclip-hermes')",
                                                    'LOCK_DIR = Path(' + repr(str(tmp_path / 'lock')) + ')'))
    result=subprocess.run([str(copied/'sfctl'),'secret','set','openai-api-key'],input='generated-fixture',text=True,capture_output=True)
    assert result.returncode == 1
    assert '--stdin' in result.stderr
    assert 'generated-fixture' not in result.stderr


def test_github_expiry_recorded_from_real_header(tmp_path):
    token=secrets.token_hex(32)
    inp=io.TextIOWrapper(io.BytesIO(token.encode()))
    response=MagicMock(); response.__enter__.return_value.headers={'github-authentication-token-expiration':'2099-01-01 00:00:00 UTC'}
    with patch.object(c,'KIT',tmp_path),patch.object(c,'STATE',tmp_path/'state'),patch.object(sys,'stdin',inp),patch.object(c.urllib.request,'urlopen',return_value=response) as request:
        c.secret_set('github-token',True)
    assert request.call_args.args[0].full_url == 'https://api.github.com/'
    assert json.loads((tmp_path/'state/github-token.json').read_text())['expires_at'].startswith('2099-')
    assert (tmp_path/'.secrets/github-token').read_text().strip()==token


@pytest.mark.parametrize('header,stored', [('2027-01-02 03:04:05 +0000', '2027-01-02 03:04:05 UTC'),
                                           ('2027-01-02 03:04:05 -0700', '2027-01-02 10:04:05 UTC')])
def test_github_expiry_with_an_offset_is_stored_as_utc(tmp_path, header, stored):
    response = MagicMock(); response.__enter__.return_value.headers = {'github-authentication-token-expiration': header}
    with patch.object(c, 'KIT', tmp_path), patch.object(c.urllib.request, 'urlopen', return_value=response), \
         patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(secrets.token_hex(32).encode()))):
        c.secret_set('github-token', True)
    assert json.loads((c.STATE / 'github-token.json').read_text())['expires_at'] == stored


def test_health_is_one_json_line_under_4kb_even_unhealthy(tmp_path,capsys):
    with patch.object(c.r, 'Compose', side_effect=r.RecoveryError('Docker unavailable')),patch.object(c,'probe',return_value=None):
        assert not c.health()
    output=capsys.readouterr().out
    assert len(output.encode())<4096
    assert len(output.splitlines())==1
    assert json.loads(output)['healthy'] is False


def test_join_rejects_report_only_unreviewed_or_unapplied_before_decrypt(tmp_path):
    valid=dict(mode='enforcing', passed=True, applied=True, reviewed=True,policy_sha256='a'*64,applied_policy_sha256='a'*64)
    for change in [dict(mode='report-only'),dict(applied=False),dict(reviewed=False),dict(passed=False),dict(applied_policy_sha256='b'*64)]:
        receipt=tmp_path/'receipt';receipt.write_text(json.dumps({**valid,**change}));receipt.chmod(0o600)
        with patch.object(c,'decrypt_input') as decrypt,pytest.raises(r.RecoveryError,match='enforcing'):
            c.join_tailnet(receipt)
        decrypt.assert_not_called()


def test_bootstrap_key_pin_and_package_pins():
    bootstrap=(KIT/'bootstrap.sh').read_text()
    assert bootstrap.count('9DC858229FC7DD38854AE2D88D81803C0EBFCD88')==2
    dockerfile=(KIT/'Dockerfile.hermes').read_text()
    # Each pin twice: from the mirror, and from the snapshot archive after a newer version replaced it on the mirror.
    for pin in ('gh=2.46.0-3', 'openssh-server=1:10.0p1-7+deb13u4'):
        assert dockerfile.count('install -y --no-install-recommends ' + pin) == 2
        assert ('(apt-get install -y --no-install-recommends ' + pin + ' \\\n        || (apt-get $SNAPSHOT update '
                '&& apt-get $SNAPSHOT install -y --no-install-recommends ' + pin + '))') in dockerfile
    assert re.search(r"RUN echo 'deb \[signed-by=\S+\] https://snapshot\.debian\.org/archive/debian/\d{8}T\d{6}Z trixie main' "
                     r"> /etc/apt/snapshot\.list ", dockerfile)
    assert '--non-interactive' in bootstrap and '--prepare-only' in bootstrap
    assert 'Persistent=true' not in (KIT/'systemd/paperclip-hermes-backup.timer').read_text()


@pytest.mark.parametrize('restore_fails', [False, True])
def test_upgrade_failed_health_restores_previous_code_and_data(tmp_path, restore_fails):
    stack=Stack(tmp_path)
    stack.fail_restore = restore_fails
    error = 'restore failed' if restore_fails else 'previous kit and data restored'
    previous='a'*40
    candidate_sha='b'*40
    candidate=tmp_path/'candidate';candidate.mkdir()
    old=tmp_path/'old'; shutil.copytree(KIT, old); (old/'.secrets').mkdir(mode=0o700)
    install=tmp_path/'install';install.mkdir()
    events=[]
    original=r.run
    def compose_factory(kit, project):
        return stack
    def execute(args,**kwargs):
        if args[0]=='bash':
            for volume in stack.volumes.values():
                (volume/'state').write_text('candidate schema')
            raise r.RecoveryError('health failed')
        if 'recover-locked' in args and '--help' not in args:
            assert (install/'current').resolve()==old
            events.append('previous-activated-before-restore')
            c.recover_point(Path(args[args.index('--point')+1]), stack)
            return ''
        return original(args,**kwargs)
    with patch.object(c,'KIT',old),patch.object(c,'INSTALL',install),patch.object(c,'STATE',tmp_path/'status'), \
         patch.object(c,'ROLLBACK_ROOT',tmp_path/'points'),patch.object(c.r,'kit_commit',return_value=previous), \
         patch.object(c,'volume_map',side_effect=lambda *args: stack.inventory),patch.object(c,'required_space',return_value=0), \
         patch.object(c,'fence_project',side_effect=stack.fence), \
         patch.object(c.r,'Compose',side_effect=compose_factory),patch.object(c,'checkout',side_effect=lambda sha: old if sha==previous else candidate), \
         patch.object(c.r,'run',side_effect=execute),pytest.raises(r.RecoveryError,match=error):
        c.upgrade(candidate_sha,'upgrade-1',0)
    assert events==['previous-activated-before-restore']
    assert all((v/'state').read_text()=='old-data' for v in stack.volumes.values())
    assert stack.running == (set() if restore_fails else set(stack.installed))
    assert json.loads((tmp_path/'status/last-op.json').read_text())['phase'] == ('rollback-failed' if restore_fails else 'rolled-back')


def test_upgrade_handoff_journal_blocks_another_candidate(tmp_path):
    status=tmp_path/'status';status.mkdir(mode=0o700)
    r.atomic_json(status/'last-op.json',dict(protocol=1,operation='upgrade',phase='healthy-awaiting-handoff'))
    with patch.object(c,'STATE',status),patch.object(c.r,'Compose') as compose,pytest.raises(r.RecoveryError,match='handoff'):
        c.upgrade('b'*40,'run',0)
    compose.assert_not_called()


@pytest.mark.parametrize('entry', ['directory', 'file', 'symlink', 'dangling-symlink'])
def test_upgrade_reused_run_id_preserves_journal(tmp_path, entry):
    state = tmp_path / 'state'
    points = tmp_path / 'points'
    points.mkdir()
    point = points / 'used-run'
    if entry == 'directory':
        point.mkdir()
        (point / 'rollback.json').write_text('{"old": "snapshot"}')
    elif entry == 'file':
        point.write_text('retained snapshot')
    else:
        target = tmp_path / 'target'
        if entry == 'symlink':
            target.mkdir()
        point.symlink_to(target)
    with patch.object(c, 'STATE', state), patch.object(c, 'ROLLBACK_ROOT', points), \
         patch.object(r, 'Compose') as compose, patch.object(c, 'required_space', return_value=0), \
         patch.object(r, 'kit_commit', return_value='a' * 40), \
         patch.object(c, 'rollback_point', wraps=c.rollback_point) as snapshot:
        compose.return_value.return_value = ''
        c.journal('rolled-back', run_id='used-run', previous_sha='a' * 40)
        before = (state / 'last-op.json').read_bytes()
        with pytest.raises(r.RecoveryError, match='Rollback path already exists'):
            c.upgrade('b' * 40, 'used-run', 0)
        assert (state / 'last-op.json').read_bytes() == before
        compose.assert_not_called()
        snapshot.assert_not_called()


@pytest.mark.parametrize('run_id', ['', '.', '..', '../escape', '/absolute', 'a/b', 'a b', 'a\n', 'x' * 256])
def test_upgrade_invalid_run_id_preserves_journal(tmp_path, run_id):
    with patch.object(c, 'STATE', tmp_path / 'state'), patch.object(r, 'Compose') as compose:
        c.journal('rolled-back', run_id='previous')
        before = (c.STATE / 'last-op.json').read_bytes()
        with pytest.raises(r.RecoveryError, match='Invalid operation ID'):
            c.upgrade('b' * 40, run_id, 0)
        assert (c.STATE / 'last-op.json').read_bytes() == before
        compose.assert_not_called()


def test_prepare_config_generates_once_and_removes_legacy_env_secrets(tmp_path):
    directory=tmp_path/'.secrets';directory.mkdir(mode=0o700)
    original=secrets.token_hex(32)
    c.atomic_secret(directory/'compose.env',('COMPOSE_PROFILES=paperclip\nBETTER_AUTH_SECRET='+original+'\n').encode())
    with patch.object(c,'KIT',tmp_path):
        c.prepare_config()
        first={p.name:p.read_bytes() for p in directory.iterdir()}
        c.prepare_config()
    assert first=={p.name:p.read_bytes() for p in directory.iterdir()}
    assert (directory/'better-auth-secret').read_text().strip()==original
    assert 'BETTER_AUTH_SECRET' not in (directory/'compose.env').read_text()
    assert (directory/'openai-api-key').read_bytes()==b''
    assert len({(directory/name).read_text() for name in r.SECRET_NAMES if name!='openai-api-key'})==len(r.SECRET_NAMES)-1


@pytest.mark.parametrize('settings,extra', [
    ({}, set()), ({'HERMES_PROVIDER': 'openai'}, set()), ({'HERMES_PROVIDER': 'anthropic'}, {'anthropic-api-key'}),
    ({'HERMES_PROVIDER': 'azure-openai', 'HERMES_AZURE_RESOURCE': 'demo'}, {'azure-openai-api-key'}), ({'HERMES_PROVIDER': '../x'}, set())])
def test_prepare_config_writes_a_provider_only_when_it_is_not_openai(tmp_path, settings, extra):
    with patch.object(c, 'KIT', tmp_path):
        c.update_settings(HERMES_MODEL='example-model', **settings)
        c.prepare_config()
        expected = {name: value for name, value in settings.items() if value != 'openai'}
        assert {name: value for name, value in c.settings().items() if name.startswith('HERMES_')} == {'HERMES_MODEL': 'example-model', **expected}
        assert {path.name for path in (tmp_path / '.secrets').iterdir()} == {'compose.env', *r.SECRET_NAMES, *extra}
        for name in extra:
            path = tmp_path / '.secrets' / name
            assert (path.read_bytes(), path.stat().st_mode & 0o777) == (b'', 0o600)
            c.atomic_secret(path, b'kept')
            c.prepare_config()
            assert path.read_bytes() == b'kept'


@pytest.mark.parametrize('has_credential,prepare_only', [(False,False),(True,False),(True,True)])
def test_timezone_timer_and_credential_gate(tmp_path,has_credential,prepare_only):
    host=tmp_path/'host';host.mkdir(mode=0o700)
    units=tmp_path/'units';units.mkdir()
    (host/'config.json').write_text(json.dumps(dict(timezone='Europe/London',shutdown_time='00:20')))
    if has_credential:
        (host/'backup.env').touch()
    with patch.object(c,'HOST',host),patch.object(c,'UNITS',units),patch.object(c.r,'run') as run,patch.object(c.r,'backup_settings') as validate:
        c.configure_host(prepare_only)
    text=(units/'paperclip-hermes-backup.timer').read_text()
    assert '23:35:00 Europe/London' in text
    assert 'Persistent=true' not in text
    assert run.call_args_list[0].args[0]==['timedatectl','set-timezone','Europe/London']
    assert run.call_args.args[0][1]==('enable' if has_credential and not prepare_only else 'disable')
    assert validate.called==(has_credential and not prepare_only)


# The backup starts 45 minutes before shutdown_time. A reboot must not come up to 15 minutes before or 3 hours after that.
@pytest.mark.parametrize('shutdown,reboot', [
    ('22:00', '04:00'), ('23:00', '04:00'), ('00:20', '04:00'), ('01:44', '04:00'), ('01:45', '04:00'), ('01:46', '04:01'),
    ('02:30', '04:45'), ('04:44', '06:59'), ('04:45', '07:00'), ('04:46', '07:01'), ('05:00', '07:15'), ('05:01', '04:00'), ('12:00', '04:00')])
def test_a_host_reboots_for_updates_away_from_the_backup(tmp_path, shutdown, reboot):
    host = tmp_path / 'host'; host.mkdir(mode=0o700)
    units = tmp_path / 'units'; units.mkdir()
    (host / 'config.json').write_text(json.dumps({'timezone': 'Europe/London', 'shutdown_time': shutdown}))
    directory_mode = c.APT_CONF.stat().st_mode
    with patch.object(c, 'HOST', host), patch.object(c, 'UNITS', units), patch.object(c.r, 'run'):
        for _ in range(2):  # a second run replaces the file
            c.configure_host()
    timer = (units / 'paperclip-hermes-reboot.timer').read_text()
    assert f'\nOnCalendar=*-*-* {reboot}:00 Europe/London\n' in timer and 'Persistent=false' in timer
    # The update of Docker and Tailscale comes one hour earlier.
    assert f'\nOnCalendar=*-*-* {int(reboot[:2]) - 1:02}{reboot[2:]}:00 Europe/London\n' in (units / 'paperclip-hermes-update.timer').read_text()
    script = c.SBIN / 'paperclip-hermes-update'
    assert script.read_bytes() == (KIT / 'systemd/paperclip-hermes-update.py').read_bytes() and script.stat().st_mode & 0o777 == 0o755
    # Ubuntu's own reboot does not look at op.lock, so it is off. The file has the name of the one that v0.11.0 wrote.
    path = c.APT_CONF / '52paperclip-hermes-reboot'
    assert [item.name for item in c.APT_CONF.iterdir()] == [path.name]
    assert path.name > '50unattended-upgrades'
    assert path.stat().st_mode & 0o777 == 0o644 and c.APT_CONF.stat().st_mode == directory_mode
    assert [line for line in path.read_text().splitlines() if not line.startswith('//')] == [
        'Unattended-Upgrade::Automatic-Reboot "false";']


@pytest.mark.parametrize('prepare_only, keep_timer', [(False, False), (True, False), (False, True)])
def test_the_reboot_of_ubuntu_goes_off_only_after_the_timer_is_on(prepare_only, keep_timer):
    c.HOST.mkdir()
    path = c.APT_CONF / c.REBOOT_CONF
    enable = ['systemctl', 'enable', '--now', 'paperclip-hermes-reboot.timer']
    path.write_text('old')

    def fail(args, **kwargs):
        if args == enable:
            raise r.RecoveryError('no systemd')
    with patch.object(r, 'run', side_effect=fail), pytest.raises(r.RecoveryError):
        c.configure_host(prepare_only, keep_timer)
    assert path.read_text() == 'old'
    with patch.object(r, 'run') as run:
        c.configure_host(prepare_only, keep_timer)
    commands = [call.args[0] for call in run.call_args_list]
    assert commands.index(['systemctl', 'daemon-reload']) < commands.index(enable)
    assert 'Automatic-Reboot "false"' in path.read_text()


# Issue 222: the command of the unit, with the lock of the kit, a systemctl that only writes a file, and no real sleep.
@pytest.fixture
def nightly_reboot(tmp_path):
    unit = (KIT / 'systemd/paperclip-hermes-reboot.service').read_text()
    assert '\nConditionPathExists=/run/reboot-required\n' in unit and '\nTimeoutStartSec=5min\n' in unit
    line, = re.findall(r'(?m)^ExecStart=(.*)$', unit)
    lock = str(r.LOCK_DIR / 'op.lock')
    assert line.count('/run/paperclip-hermes/op.lock') == 1
    command = shlex.split(line.replace('/run/paperclip-hermes/op.lock', lock))
    tools, done = tmp_path / 'tools', tmp_path / 'done'
    tools.mkdir()
    for name in ('systemctl', 'sleep'):
        # Each one also reports whether another process can take the lock.
        (tools / name).write_text(f'#!/bin/sh\nflock --nonblock {lock} true && lock=free || lock=held\necho {name} "$@" $lock >> {done}\n')
        (tools / name).chmod(0o755)

    def start():
        done.write_text('')
        result = subprocess.run(command, env={'PATH': f'{tools}:/usr/bin:/bin'}, capture_output=True, text=True, timeout=30, check=True)
        return done.read_text().splitlines(), result.stdout
    return start


REBOOTED = ['systemctl reboot held', 'sleep 60 held']  # no operation can start between the command and the reboot


def test_no_reboot_while_a_host_operation_holds_the_lock(nightly_reboot):
    with r.locked():
        assert nightly_reboot() == ([], 'Another host operation is running: no reboot until tomorrow\n')
        with pytest.raises(r.RecoveryError, match='Another host operation'), r.locked():
            pass  # the check did not take the lock away


def test_the_reboot_happens_without_a_host_operation(nightly_reboot):
    r.LOCK_DIR.mkdir(mode=0o700)  # ExecStartPre makes it when nothing has run since the start of the host
    assert nightly_reboot() == (REBOOTED, '')
    with r.locked():  # a reboot that failed leaves the lock free
        pass


def test_a_lock_left_over_after_a_crash_does_not_stop_the_reboot(nightly_reboot):
    code = f"""
import importlib.util, pathlib, time
spec = importlib.util.spec_from_file_location('r', {str(KIT / 'backup-restore.py')!r})
r = importlib.util.module_from_spec(spec); spec.loader.exec_module(r)
r.LOCK_DIR = pathlib.Path({str(r.LOCK_DIR)!r})
with r.locked():
    print('locked', flush=True)
    time.sleep(60)
"""
    with subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True) as operation:
        assert operation.stdout.readline() == 'locked\n'
        assert nightly_reboot()[0] == []
        operation.kill()
    assert (r.LOCK_DIR / 'op.lock').exists()
    assert nightly_reboot()[0] == REBOOTED


# Issue 230: the update of Docker and Tailscale, with tools that only write down their calls.
@pytest.fixture
def host_update(tmp_path, monkeypatch):
    source = importlib.util.spec_from_file_location('host_update', KIT / 'systemd/paperclip-hermes-update.py')
    u = importlib.util.module_from_spec(source)
    source.loader.exec_module(u)
    tools = tmp_path / 'tools'
    tools.mkdir()
    for name, value in (('LOCKS', r.LOCK_DIR), ('STATE', c.STATE), ('CONFIG', c.HOST / 'config.json'), ('WAIT', 0), ('HEALTH', ['sfctl', 'health']), ('DPKG', tmp_path / 'dpkg')):
        monkeypatch.setattr(u, name, value)
    monkeypatch.setitem(u.ENVIRONMENT, 'PATH', f'{tools}:/usr/bin:/bin')
    (tmp_path / 'dpkg/updates').mkdir(parents=True)
    for name in ('versions', 'new', 'held', 'fails', 'calls', 'audit'):
        (tools / name).write_text('')
    (tools / 'versions').write_text(''.join(f'{name} installed 1\n' for name in (*u.DOCKER, 'tailscale')))
    log = f'''#!/bin/sh
cd {tools}
flock --nonblock {r.LOCK_DIR}/op.lock true && lock=free || lock=held
echo "$(basename "$0") $* $lock $(sed 's/.*"result": "\\([a-z]*\\)".*/\\1/' {c.STATE}/last-update.json 2>/dev/null)" >> calls
while read -r word; do case "$(basename "$0") $*" in *"$word"*) exit 100;; esac; done < fails
'''
    for name, rest in (('apt-get', 'case "$*" in *update*|*--download-only*) ;; *) [ ! -s new ] || cp new versions;; esac\n'), ('dpkg', 'case "$*" in --audit) cat audit;; *) : > audit;; esac\n'), ('sfctl', '')):
        (tools / name).write_text(log + rest)
    # As the real one: a line for each package that dpkg knows.
    (tools / 'dpkg-query').write_text(f'#!/bin/sh\nshift 2\nfor name; do grep "^$name " {tools}/versions; done\n')
    (tools / 'apt-mark').write_text(f'#!/bin/sh\ncat {tools}/held\n')
    for path in tools.iterdir():
        path.chmod(0o755)

    def start(**files):
        for name, text in files.items():
            (tools / name).write_text(text)
        (tools / 'calls').write_text('')
        code = u.main()
        path = c.STATE / 'last-update.json'
        assert path.stat().st_mode & 0o777 == 0o600
        record = json.loads(path.read_text())
        return code, record['result'], (tools / 'calls').read_text().splitlines(), record
    start.module, start.new = u, ''.join(f'{name} installed 2\n' for name in (*u.DOCKER, 'tailscale'))
    return start


def test_an_update_runs_under_the_lock_and_checks_the_health_after_it(host_update, capsys):
    code, result, calls, record = host_update(new=host_update.new)
    assert (code, result) == (0, 'ok') and record['current_at']
    dpkg, source, download, install, health = calls
    names = ' '.join((*host_update.module.DOCKER, 'tailscale'))
    assert dpkg == 'dpkg --audit held '
    assert 'APT::Update::Error-Mode=any update held' in source
    assert '--download-only ' + names + ' held ' in download
    # The record says that an update runs from just before the first change.
    assert install.endswith('--force-confold install --only-upgrade --no-remove -y ' + names + ' held running')
    # The applications of a host that has just started need the lock to start, so the check does not hold it.
    assert health == 'sfctl health free running'
    assert capsys.readouterr().out.endswith('\nUp to date: ' + names + '\n')
    environment = host_update.module.ENVIRONMENT
    assert (environment['DEBIAN_FRONTEND'], environment['NEEDRESTART_SUSPEND']) == ('noninteractive', '1')
    # Nothing new: nothing restarts, and there is no health check.
    code, result, calls, _ = host_update()
    assert (code, result, len(calls)) == (0, 'ok', 4)


def test_a_busy_host_postpones_the_update(host_update, capsys):
    code, result, calls, record = 0, 'postponed', [], {}
    with r.locked():
        assert host_update(new=host_update.new)[:3] == (code, result, calls)
    lock = r.LOCK_DIR / 'bootstrap.lock'
    with subprocess.Popen(['flock', str(lock), 'sh', '-c', 'echo locked; read -r line'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as bootstrap:
        assert bootstrap.stdout.readline() == 'locked\n'
        assert host_update()[:3] == (code, result, calls)
        bootstrap.communicate('\n')
    for name, journal in (('last-op', {'operation': 'upgrade', 'phase': 'healthy-awaiting-handoff'}), ('service-op', {'operation': 'backup', 'phase': 'running'})):
        r.atomic_json(c.STATE / (name + '.json'), journal)
        assert host_update()[:3] == (code, result, calls)
        r.atomic_json(c.STATE / (name + '.json'), {**journal, 'phase': 'complete'})
    assert 'Up to date' not in capsys.readouterr().out
    record = host_update()[3]
    assert record['result'] == 'ok'
    with r.locked():
        assert host_update()[3]['current_at'] == record['current_at']  # the age of the last good run stays


def test_the_record_keeps_the_time_of_the_first_run(host_update):
    record = host_update(fails='update\n')[3]
    assert record['first_at'] == record['at']
    r.atomic_json(c.STATE / 'last-update.json', {**record, 'first_at': '2026-11-01T00:00:00+00:00'})
    assert host_update()[3]['first_at'] == c.update_status()['first_at'] == '2026-11-01T00:00:00+00:00'


@pytest.mark.parametrize('fails', ['update', '--download-only'])
def test_a_source_that_does_not_answer_changes_nothing(host_update, fails):
    code, result, calls, record = host_update(new=host_update.new, fails=fails + '\n')
    assert (code, result, record.get('current_at')) == (0, 'postponed', None)
    assert fails in calls[-1] and not any('running' in call for call in calls)


@pytest.mark.parametrize('fails, result', [('-y docker-ce', 'failed'), ('sfctl', 'unhealthy')])
def test_a_failure_stays_visible_until_a_run_ends_well(host_update, fails, result):
    assert host_update(new=host_update.new, fails=fails + '\n')[:2] == (1, result)
    assert host_update(fails='update\n')[:2] == (0, result)  # postponed: nothing was proved
    # The next run finishes what was cut off, and checks the health also when nothing is new.
    code, ending, calls, _ = host_update(fails='', audit='docker-ce\n')
    assert (code, ending) == (0, 'ok')
    # The record says that something changes from just before the repair.
    assert calls[1] == 'dpkg --force-confold --configure -a held running' and calls[-1].startswith('sfctl health free')


def test_a_repair_is_a_change_of_the_host(host_update):
    # The source does not answer after the repair, but the repair can have restarted Docker.
    code, result, calls, record = host_update(audit='docker-ce\n', fails='update\n')
    assert (code, result, record.get('current_at'), calls[-1]) == (0, 'postponed', None, 'sfctl health free running')
    assert host_update(audit='docker-ce\n', fails='update\nsfctl\n')[:2] == (1, 'unhealthy')
    # An older failure stays visible, because no update proved anything.
    assert host_update(audit='docker-ce\n', fails='update\n')[:2] == (0, 'failed')
    assert host_update(audit='docker-ce\n', fails='--configure\n')[:2] == (1, 'failed')
    assert host_update(audit='', fails='')[:2] == (0, 'ok')
    # No version changes, but the health is checked. dpkg also keeps unfinished work in this directory.
    (host_update.module.DPKG / 'updates/0001').touch()
    code, result, calls, _ = host_update()
    assert (code, result, calls[-1]) == (0, 'ok', 'sfctl health free running') and '--configure -a' in calls[0]


def test_an_update_waits_for_other_package_programs(host_update):
    lock = host_update.module.DPKG / 'lock-frontend'
    with subprocess.Popen([sys.executable, '-c', 'import fcntl, sys; f = open(sys.argv[1], "a"); fcntl.lockf(f, fcntl.LOCK_EX); print("locked", flush=True); input()',
                           lock], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as other:
        assert other.stdout.readline() == 'locked\n'
        assert host_update(audit='docker-ce\n')[:3] == (0, 'postponed', [])
        other.communicate('\n')
    assert host_update()[1] == 'ok'


def test_docker_can_be_off_and_a_held_package_stays(host_update, capsys):
    def names(**files):
        return next(call for call in host_update(**files)[2] if '--download-only' in call).split('--download-only ')[1].split(' held')[0]
    assert names(held='docker-ce\ncontainerd.io\n') == 'docker-ce-cli docker-buildx-plugin docker-compose-plugin tailscale'
    assert c.update_status()['held'] == 2
    assert 'Not updated, because they are held: docker-ce containerd.io\nUp to date: docker-ce-cli ' in capsys.readouterr().out
    with patch.object(sys, 'argv', ['sfctl', 'docker-updates', 'off']), patch.object(r.signal, 'signal'):
        assert c.main() == 0
    assert names(held='') == 'tailscale' and c.update_status()['held'] == 0
    # A host without Docker gets none.
    assert names(versions='docker-ce config-files 1\ntailscale installed 1\n') == 'tailscale'


def test_a_command_waits_for_a_running_update_only(monkeypatch):
    states = []

    def run(args, **kwargs):
        assert args == ['systemctl', 'show', '--property=ActiveState', '--value', 'paperclip-hermes-update.service']
        states.append(1)
        if len(states) == 3:
            holder.__exit__(None, None, None)
        return 'activating\n'
    holder = r.locked()
    holder.__enter__()
    # Another command has the lock while the update waits for it, or checks the health, or was killed.
    for phase, state in ((None, 'activating\n'), ('done', 'activating\n'), ('locked', 'inactive\n')):
        if phase:
            (r.LOCK_DIR / 'update-phase').write_text(phase)
        with patch.object(r, 'run', return_value=state), patch.object(r.time, 'sleep') as sleep:
            with pytest.raises(r.RecoveryError, match='Another host operation'), r.locked():
                pass
            sleep.assert_not_called()
    with patch.object(r, 'run', side_effect=run), patch.object(r.time, 'sleep') as sleep, r.locked():
        assert sleep.call_count == 2


@pytest.mark.parametrize('waits', ['ActiveState=inactive\nJob=7\n', 'ActiveState=activating\nJob=7\n'])
def test_the_applications_start_after_a_missed_update(waits):
    phase, states, events = r.LOCK_DIR / 'update-phase', [waits, waits], []

    def run(args, **kwargs):
        assert args == ['systemctl', 'show', '--property=ActiveState,Job', 'paperclip-hermes-update.service']
        return states.pop(0)

    def start():
        events.append('start')
    with patch.object(sys, 'argv', ['sfctl', 'start-services']), patch.object(r.signal, 'signal'), patch.object(c, 'start_services', start), \
            patch.object(r, 'run', side_effect=run), patch.object(r.time, 'sleep', side_effect=lambda _: events.append('wait')):
        states.append('ActiveState=inactive\n')  # it ended without a record
        assert c.main() == 0 and events == ['wait', 'wait', 'start']
        # The unit still runs its health check, which needs the applications.
        phase.write_text('done')
        states.append('ActiveState=activating\nJob=7\n')
        assert c.main() == 0 and events[3:] == ['start']
        # A new run waits for another unit, and the file is of the last one.
        states += ['ActiveState=inactive\nJob=7\n', 'ActiveState=inactive\nJob=\n']
        assert c.main() == 0 and events[4:] == ['wait', 'start']
        phase.write_text('locked')
    with patch.object(r, 'run', side_effect=r.RecoveryError('no systemd')):
        r.wait_for_update()


def test_an_update_says_when_it_restarts_nothing_any_more(host_update):
    phase, health = r.LOCK_DIR / 'update-phase', host_update.module.healthy
    seen = []
    with patch.object(host_update.module, 'healthy', side_effect=lambda: seen.append(phase.read_text()) or health()), \
            patch.object(host_update.module, 'update', side_effect=lambda started: seen.append(phase.read_text()) or (True, [], [])):
        r.LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        phase.write_text('done')  # of the last run
        assert host_update()[1] == 'ok' and seen == ['locked', 'done']
    for fails in ('update', '-y docker-ce'):  # postponed, failed
        phase.unlink()
        host_update(new=host_update.new, fails=fails + '\n')
        assert phase.read_text() == 'done'
    with r.locked():
        host_update()  # It never had the lock.
    assert phase.read_text() == 'done'


@pytest.mark.parametrize('setting, switch, timer, package, expected', [
    ('1', '', 'enabled', 'installed', True), ('1', '1', 'enabled', 'installed', True), ('1', '0', 'enabled', 'installed', False),
    ('0', '', 'enabled', 'installed', False), ('', '', 'enabled', 'installed', False),
    ('1', '', None, 'installed', False), ('1', '', 'enabled', None, False)])
def test_the_status_reports_the_updates(setting, switch, timer, package, expected, capsys):
    answers = {'APT::Periodic::Unattended-Upgrade': setting, 'APT::Periodic::Enable': switch, 'apt-daily-upgrade.timer': timer,
               'unattended-upgrades': package}
    with patch.object(c, 'probe', side_effect=lambda args: answers[args[-1]]):
        assert c.update_status() == {'result': None, 'at': None, 'current_at': None, 'first_at': None, 'held': None, 'docker': True, 'security_updates': expected, 'reboot_waits': False}
        c.REBOOT_REQUIRED.touch()
        r.atomic_json(c.STATE / 'last-update.json', {'result': 'ok', 'at': 'a', 'current_at': 'b', 'first_at': 'c', 'held': 1})
        c.write_host_config({'docker_updates': False})
        assert c.update_status() == {'result': 'ok', 'at': 'a', 'current_at': 'b', 'first_at': 'c', 'held': 1, 'docker': False, 'security_updates': expected, 'reboot_waits': True}
        (c.HOST / 'config.json').write_text('{')
        assert c.update_status()['docker'] is None
        (c.HOST / 'config.json').unlink()
        with patch.object(r, 'run'):
            c.configure_host()
        assert ('security updates of Ubuntu are off' in capsys.readouterr().err) == (not expected)


@pytest.mark.parametrize('state, phase, expected', [
    ('activating', 'locked', (0, '3\n', '')), ('inactive', 'locked', (1, '', 'Another bootstrap is running.\n')),
    ('activating', 'done', (1, '', 'Another bootstrap is running.\n'))])
def test_bootstrap_waits_for_a_running_update_only(state, phase, expected):
    block = re.search(r'(?ms)^exec 9>>[^\n]*\n(.*?)^if ', (KIT / 'bootstrap.sh').read_text()).group(1)
    stubs = ('set -euo pipefail\ndie() { printf "%s\\n" "$*" >&2; exit 1; }\nsleep() { :; }\ntries=0\n'
             f'flock() {{ tries=$((tries + 1)); [[ $tries == 3 ]]; }}\nsystemctl() {{ echo {state}; }}\ncat() {{ printf {phase}; }}\n')
    result = subprocess.run(['bash', '-c', stubs + block + 'echo "$tries"'], capture_output=True, text=True, timeout=60)
    assert (result.returncode, result.stdout, result.stderr) == expected


def test_the_update_ends_before_the_reboot():
    unit = (KIT / 'systemd/paperclip-hermes-update.service').read_text()
    assert '\nTimeoutStartSec=50min\n' in unit and '\nType=oneshot\n' in unit
    assert '\nAfter=network-online.target docker.service\n' in unit  # a unit that can take long would keep the applications off
    assert '\nPersistent=true\n' in (KIT / 'systemd/paperclip-hermes-update.timer').read_text()


def test_a_backup_ends_before_the_reboot():
    unit = (KIT / 'systemd/paperclip-hermes-backup.service').read_text()
    assert 'TimeoutStartSec=2h\n' in unit and 'TimeoutStopSec=15min\n' in unit


def test_the_reboot_file_appears_only_complete(tmp_path):
    names = []

    def fsync(descriptor):
        names.extend(item.name for item in c.APT_CONF.iterdir())
        raise OSError('disk full')
    with patch.object(c.os, 'fsync', side_effect=fsync), pytest.raises(OSError):
        c.atomic_write(c.APT_CONF / 'example', b'text', 0o644)
    # apt skips a name that starts with a dot.
    assert len(names) == 1 and names[0].startswith('.')
    assert not list(c.APT_CONF.iterdir())


def test_every_service_comes_back_after_a_reboot():
    """Docker starts an 'unless-stopped' container again, except one that was stopped before the reboot."""
    text = (KIT / 'compose.yaml').read_text()
    assert text.count('restart: ') == 1 and 'x-runtime: &runtime\n  restart: unless-stopped\n' in text
    services = re.split(r'(?m)^  (?=[a-z][a-z-]*:$)', text.split('\nservices:\n', 1)[1].split('\nnetworks:\n', 1)[0])[1:]
    assert len(services) >= 5
    assert all('    <<: *runtime\n' in service for service in services), [service.split(':')[0] for service in services]


def test_host_rejects_ipv6_and_requires_dashboard_pair():
    spec=importlib.util.spec_from_file_location('wp3_host',KIT/'host-config.py')
    host=importlib.util.module_from_spec(spec);spec.loader.exec_module(host)
    with patch.object(host,'docker_config',return_value={'ipv6':True}),pytest.raises(SystemExit,match='IPv6 must stay off'):
        host.desired('/data')
    # Reuse the original input fixture to test both missing halves.
    from test_host_config import InputTests
    case=InputTests()
    for key,value in [('DASHBOARD_GATEWAY','172.30.99.2'),('DASHBOARD_SUBNET','172.30.99.0/24')]:
        values=case.valid_values();values[key]=value
        with pytest.raises(SystemExit,match='together'):
            case.validate(values)


def test_join_valid_evidence_uses_file_key_and_serve(tmp_path):
    receipt=tmp_path/'receipt'
    receipt.write_text(json.dumps(dict(mode='enforcing',passed=True,applied=True,reviewed=True,policy_sha256='a'*64,applied_policy_sha256='a'*64)))
    receipt.chmod(0o600)
    stack=MagicMock(profiles=['--profile','hermes'])
    key=secrets.token_hex(32)
    with patch.object(c,'decrypt_input',return_value=key),patch.object(c.r,'run',side_effect=ServeCli()) as run,patch.object(c.r,'Compose',return_value=stack):
        c.join_tailnet(receipt)
    command=run.call_args_list[0].args[0]
    assert '--ssh' in command and '--advertise-tags=tag:pcpilot' in command
    assert any(arg.startswith('--auth-key=file:/run/') for arg in command)
    assert key not in repr(run.call_args_list)
    assert '--https=9443' in run.call_args_list[-3].args[0]
    assert run.call_args.args[0] == ['tailscale', 'status', '--json']


def verify_only(root, changed=(), without=(), manifest=None, prepare=None, target='restored', **state):
    """A real verify-only run of main() on a host with a project, records and the journal of a cut-off backup.

    Returns its error and its output, after the check that it left the host as it was."""
    kit, payload = root / 'kit', root / 'payload'
    for path in (root, payload, kit, kit / '.secrets'):
        path.mkdir(mode=0o700)
    for name, path in r.kit_files(KIT, r.CONFIG).items():
        (kit / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, kit / name)
    for name in r.PAYLOADS:
        (payload / name).write_text('data')
    with tarfile.open(payload / 'config.tar', 'w') as archive:
        for name, data in {**{name: path.read_bytes() for name, path in r.kit_files(KIT, r.CONFIG).items()},
                           **{'.secrets/' + name: b'secret' for name in r.SECRET_FILES}}.items():
            if name not in without:
                data += b' ' if name in changed else b''
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
    (payload / 'manifest.json').write_text(json.dumps({
        'format': 1, 'started_at': NOW.isoformat(), 'completed_at': NOW.isoformat(), 'kit_commit': 'a' * 40, 'kit_modified': bool(changed),
        'images': {'postgres': {}, 'paperclip': {}}, 'image_pins': r.image_pins(KIT), 'paperclip_schema': {'applied': [1]},
        'files': {name: r.digest(payload / name) for name in r.PAYLOADS}, **(manifest or {})}))
    with tarfile.open(root / 'bundle', 'w') as archive:
        for name in sorted(r.PAYLOADS | {'manifest.json'}):
            archive.add(payload / name, arcname=name)
    key, records, work = Path('/run') / ('wp3-test-' + secrets.token_hex(8)), root / 'state', root / 'work'
    work.mkdir(mode=0o700)
    for name, operation in (('service-op', 'backup'), ('last-op', 'backup'), ('last-restore', 'restore')):
        r.atomic_json(records / (name + '.json'), {'protocol': 1, 'operation': operation, 'phase': 'running'})
    for path in (key, root / 'archive'):
        path.write_text('one use')
        path.chmod(0o600)
    if prepare:
        prepare(root)

    def run(args, **kwargs):
        assert args[0] == 'age', args  # above all no docker command
        kwargs['output'].write((root / 'bundle').read_bytes())
        return ''

    def files():
        return {str(path): path.read_bytes() if path.is_file() else None for path in (key, *sorted(root.rglob('*')))}

    before, error, umask = files(), None, os.umask(0o077)
    argv = ['restore', '--fenced', '--staged', '--verify-only', '--archive', str(root / 'archive'), '--identity', str(key),
            '--target', str(root / target), '--work-dir', str(work)]
    try:
        with patch.multiple(r, **{'KIT': kit, 'STATE_DIR': records, 'STAGED_DIR': root, 'locked': contextlib.nullcontext, 'run': run,
                                  'kit_commit': lambda *args: 'a' * 40, 'validate_config': MagicMock(), **state}), \
             patch.object(r, 'Compose') as compose, patch.object(r.signal, 'signal'), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            compose.return_value.services.return_value = ['postgres', 'paperclip']
            try:
                r.main(argv)
            except r.RecoveryError as failure:
                error = str(failure)
        assert not compose.called or [str(item) for item in compose.return_value.mock_calls] == ['call.services()']
        assert files() == before
    finally:
        os.umask(umask)
        key.unlink(missing_ok=True)
    return error, output.getvalue()


@pytest.fixture
def root_home():
    # /tmp is no safe parent for a restore target.
    with tempfile.TemporaryDirectory(dir='/root') as directory:
        yield Path(directory)


def test_restore_verify_only_checks_without_creating_project(root_home):
    for name, prepare in (('new', None), ('empty', lambda root: (root / 'restored').mkdir(mode=0o700))):
        error, output = verify_only(root_home / name, prepare=prepare)
        assert error is None
        assert output == 'Verified recovery bundle hashes and manifest\nThis kit can restore this backup\n'


def test_restore_verify_only_refuses_what_a_restore_would_refuse_later(root_home):
    def used(root):  # an earlier restore without --activate
        (root / 'restored/.secrets').mkdir(parents=True, mode=0o700)
        (root / 'restored').chmod(0o700)

    for number, (options, message) in enumerate((
            # Issue 199: the same commit, but somebody changed the kit files on the host that made the backup.
            ({'changed': ['Caddyfile']}, 'different kit code (kit commit ' + 'a' * 40 + ', with local changes)'),
            ({'without': ['.secrets/github-token']}, 'lacks the kit secrets'),
            ({'manifest': {'image_pins': ['other']}}, 'image pins differ'),
            ({'manifest': {'images': {'hermes': {}}}}, 'profile selection differs'),
            ({'validate_config': MagicMock(side_effect=r.RecoveryError('invalid setting'))}, 'invalid setting'),
            ({'kit_modified': lambda: True}, 'unmodified kit'), ({'kit_modified': lambda: 'unknown'}, 'unmodified kit'),
            ({'kit_commit': lambda *args: 'unknown'}, 'known commit'),
            ({'prepare': used}, 'new or empty directory'),
            ({'prepare': lambda root: (root / 'restored').symlink_to(root / 'work')}, 'root-owned directory'),
            ({'prepare': lambda root: root.chmod(0o777)}, 'Every parent of the restore target'),
            ({'prepare': lambda root: (root / 'kit/.secrets').chmod(0o755)}, 'root-owned directory'),
            ({'target': 'kit/restored'}, 'outside the installed kit'), ({'target': 'work'}, 'and the target'))):
        error, output = verify_only(root_home / str(number), **options)
        assert error is not None and message in error and output == '', (number, error)


def test_staged_restore_identity_removed_even_on_failure(tmp_path):
    key=Path('/run')/('wp3-test-'+secrets.token_hex(8))
    key.write_text('generated ephemeral fixture');key.chmod(0o600)
    argv=['backup-restore.py','restore','--fenced','--staged','--archive',str(tmp_path/'blob'),'--identity',str(key),'--target',str(tmp_path/'restore')]
    with patch.object(sys,'argv',argv),patch.object(r,'locked',__import__('contextlib').nullcontext),patch.object(r,'STATE_DIR',tmp_path/'state'),patch.object(r,'check_restore'),patch.object(r,'restore',side_effect=r.RecoveryError('restore failed')),patch.object(r.signal,'signal'),pytest.raises(r.RecoveryError,match='restore failed'):
        r.main()
    assert not key.exists()
    assert json.loads((tmp_path / 'state/last-op.json').read_text())['phase'] == 'failed'


def test_canary_preserves_last_successful_data_receipt(tmp_path):
    archive=tmp_path/'archive';archive.write_bytes(secrets.token_bytes(16))
    state=tmp_path/'state'
    args=SimpleNamespace(reason='nightly',canary=False,target='fixture',vm_id='fixture-vm')
    with patch.object(r,'STATE_DIR',state),patch.object(r,'upload',return_value={}):
        r.publish_backup(args,'age1'+secrets.token_hex(29),r.sas_url(delegation()),archive,'data.age')
        data=(state/'last-backup.json').read_bytes()
        args.canary=True
        r.publish_backup(args,'age1'+secrets.token_hex(29),r.sas_url(delegation()),archive,'canary.age')
    assert (state/'last-backup.json').read_bytes()==data
    assert json.loads((state/'last-canary.json').read_text())['data_backup'] is False


def test_health_checks_tls_authenticated_endpoint_and_drop_counters(tmp_path,capsys):
    daemon=tmp_path/'daemon.json';daemon.write_text('{"ipv6":false}')
    compose=MagicMock()
    compose.services.return_value=['postgres','paperclip','hermes','sandbox','caddy']
    def command(*args):
        if args[0]=='ps':
            return json.dumps([dict(Service=service, Health='healthy') for service in compose.services()])
        if args[2]=='caddy':
            assert args[3] == 'curl'
            assert args[args.index('--cacert')+1] == '/public-ca/root.crt'
            assert 'https://caddy/health/detailed' in args[-1]
            return '401'
        return ''
    compose.side_effect=command
    def probe(args):
        if args[0]=='iptables':
            return '1 64 DROP all -- * * 0.0.0.0/0 169.254.169.254\n2 128 DROP tcp -- * * 0.0.0.0/0 168.63.129.16 tcp dpt:80\n3 192 DROP tcp -- * * 0.0.0.0/0 168.63.129.16 tcp dpt:32526'
        return json.dumps({'TCP': {'443': {'HTTPS': True}, '9443': {'HTTPS': True}}, 'Web': {'fixture:443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:3100'}}},
                                   'fixture:9443': {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:9119'}}}}})
    with patch.object(c.r,'Compose',return_value=compose),patch.object(c,'probe',side_effect=probe),patch.object(c,'settings',return_value={'TAILSCALE_HOSTNAME':'fixture'}),patch.object(c,'DOCKER_DAEMON',daemon),patch.object(c.r,'schema_state',return_value={'applied':[1]}):
        assert c.health()
    output=capsys.readouterr().out
    assert len(output.encode())<4096
    assert json.loads(output)['checks']['metadata_drop_counters']==[['1','64'],['2','128'],['3','192']]


def test_pre_stop_validation_failure_never_starts_services():
    args=SimpleNamespace(reason='pre-stop')
    with patch.object(r,'data_backup',side_effect=r.RecoveryError('invalid credential')),patch.object(r,'Compose') as compose,pytest.raises(r.RecoveryError):
        r.backup(args)
    compose.assert_not_called()


def test_pre_stop_failure_after_shutdown_restarts_previous_writers():
    args=SimpleNamespace(reason='pre-stop')
    stack=MagicMock()
    def stopped(args):
        args._restart_services=(stack,['paperclip','caddy'])
        raise r.RecoveryError('dump failed')
    with patch.object(r,'data_backup',side_effect=stopped),pytest.raises(r.RecoveryError,match='dump failed'):
        r.backup(args)
    stack.assert_called_once_with('up','-d','--no-recreate','--no-build','--pull','never',
                                  '--no-deps','--wait','--wait-timeout','300','paperclip','caddy')


@pytest.mark.parametrize('command', ['backup','restore'])
@pytest.mark.parametrize('failure', [False,True])
def test_operation_status_durable_on_success_and_failure(tmp_path,command,failure):
    if command=='backup':
        argv=['backup-restore.py','backup']
    else:
        argv=['backup-restore.py','restore','--fenced','--archive','archive','--identity','key','--target','target']
    operation=MagicMock(side_effect=r.RecoveryError('injected') if failure else None)
    with patch.object(sys,'argv',argv),patch.object(r,'STATE_DIR',tmp_path/'state'),patch.object(r,'locked',__import__('contextlib').nullcontext),patch.object(r,command,operation),patch.object(r,'check_restore'),patch.object(r.signal,'signal'):
        if failure:
            with pytest.raises(r.RecoveryError):
                r.main()
        else:
            r.main()
    record=json.loads((tmp_path/'state/last-op.json').read_text())
    assert record['operation']==command
    assert record['phase']==('failed' if failure else 'complete')
    assert record['completed_at']>=record['started_at']


@pytest.mark.parametrize('mode', ['on','off'])
def test_sfctl_messaging_mutation_is_locked_and_recreates_services(tmp_path,mode):
    stack=MagicMock()
    with patch.object(sys,'argv',['sfctl','messaging',mode]),patch.object(c.r,'locked',__import__('contextlib').nullcontext),patch.object(c,'update_settings') as update,patch.object(c.r,'Compose',return_value=stack),patch.object(c.r.signal,'signal'),patch.object(c,'install_slices') as slices:
        assert c.main()==0
    update.assert_called_once_with(KIT_MESSAGING_OFF='1' if mode=='off' else None)
    slices.assert_called_once_with()
    stack.assert_called_once_with('up','-d','--wait')


def test_sfctl_credential_validation_precedes_atomic_replacement(tmp_path):
    host=tmp_path/'host';host.mkdir(mode=0o700)
    original=secrets.token_hex(32).encode()
    c.atomic_secret(host/'backup.env',original)
    with patch.object(sys,'argv',['sfctl','set-backup-credential']),patch.object(c.r,'locked',__import__('contextlib').nullcontext),patch.object(c,'HOST',host),patch.object(c,'decrypt_input',return_value='invalid replacement'),patch.object(c.r,'backup_settings',side_effect=r.RecoveryError('invalid credential')),patch.object(c.r.signal,'signal'),pytest.raises(r.RecoveryError):
        c.main()
    assert (host/'backup.env').read_bytes()==original


def test_sfctl_public_delivery_recipient_does_not_print_identity(tmp_path,capsys):
    host=tmp_path/'host';host.mkdir(mode=0o700)
    identity=secrets.token_hex(32)
    c.atomic_secret(host/'delivery.key',identity.encode())
    recipient='age1'+secrets.token_hex(29)
    with patch.object(sys,'argv',['sfctl','delivery-recipient']),patch.object(c.r,'locked',__import__('contextlib').nullcontext),patch.object(c,'HOST',host),patch.object(c.r,'run',return_value=recipient),patch.object(c.r.signal,'signal'):
        c.main()
    assert capsys.readouterr().out.strip()==recipient


def test_verify_staging_refuses_kit_directory():
    args=SimpleNamespace(fenced=True,identity=Path('/run/key'),verify_only=True,work_dir=KIT/'container',target=Path('/run/restored'))
    with patch.object(r,'private_file'),patch.object(r,'private_directory'),patch.object(r,'kit_commit',return_value='a'*40),patch.object(r,'run') as run,pytest.raises(r.RecoveryError,match='outside the kit'):
        r.restore(args)
    run.assert_not_called()


@pytest.mark.parametrize('missing', [False, True])
def test_rollback_inventory_allows_candidate_volumes_but_requires_originals(tmp_path, missing):
    stack = Stack(tmp_path)
    point = tmp_path / 'rollback'
    with patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory), patch.object(c, 'fence_project', side_effect=stack.fence):
        c.rollback_point('create', point, stack)
        original = dict(stack.volumes)
        added = tmp_path / 'candidate_only'
        added.mkdir()
        (added / 'state').write_text('candidate-only data')
        stack.volumes['candidate_only'] = added
        for volume in original.values():
            (volume / 'state').write_text('candidate migration')
        if missing:
            del stack.volumes['postgres']
            with pytest.raises(r.RecoveryError, match='volume inventory changed'):
                c.rollback_point('restore', point, stack)
            assert all((v / 'state').read_text() == 'candidate migration' for v in original.values())
        else:
            c.rollback_point('restore', point, stack)
            assert all((v / 'state').read_text() == 'old-data' for v in original.values())
        assert (added / 'state').read_text() == 'candidate-only data'


@pytest.mark.parametrize('tls_status', ['401', '200', '502', None])
def test_hermes_health_uses_verified_curl_status(tmp_path, capsys, tls_status):
    compose = MagicMock()
    compose.services.return_value = ['hermes', 'sandbox', 'caddy']
    def call(*args):
        if args[0] == 'ps':
            return json.dumps([{'Service': service, 'Health': 'healthy'} for service in compose.services()])
        assert args[:4] == ('exec', '-T', 'caddy', 'curl')
        assert args[args.index('--cacert') + 1] == '/public-ca/root.crt'
        assert args[-1] == 'https://caddy/health/detailed'
        assert '--insecure' not in args and '-k' not in args
        if tls_status is None:
            raise r.RecoveryError('TLS verification failed')
        return tls_status
    compose.side_effect = call
    with patch.object(r, 'Compose', return_value=compose), patch.object(c, 'probe', return_value=None):
        assert not c.health()  # Host controls are deliberately absent here.
    checks = json.loads(capsys.readouterr().out)['checks']
    assert checks.get('hermes_tls_401', False) == (tls_status == '401')


def test_checkout_under_private_umask_is_container_readable(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    git_env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    subprocess.run(['git', 'init', str(source)], env=git_env, check=True, capture_output=True)
    container = source / 'hosting/paperclip-hermes/kit/container'
    container.mkdir(parents=True)
    (container / 'gitconfig').write_text('[credential]\n')
    (container / 'gh.sh').write_text('#!/bin/sh\nexit 0\n')
    (container / 'gh.sh').chmod(0o755)
    subprocess.run(['git', '-C', str(source), 'add', '.'], env=git_env, check=True)
    # Reuse the repository identity without changing any Git configuration.
    identity = subprocess.check_output(['git', '-C', str(KIT), 'log', '-1', '--format=%an%n%ae'], env=git_env, text=True).splitlines()
    env = {**git_env, 'GIT_AUTHOR_NAME': identity[0], 'GIT_AUTHOR_EMAIL': identity[1],
           'GIT_COMMITTER_NAME': identity[0], 'GIT_COMMITTER_EMAIL': identity[1]}
    subprocess.run(['git', '-C', str(source), 'commit', '-m', 'test: checkout fixture'], env=env, check=True, capture_output=True)
    sha = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], env=git_env, text=True).strip()
    original = r.run
    def local_fetch(args, **kwargs):
        args = [str(a) for a in args]
        if 'fetch' in args:
            args[args.index('fetch') + 2] = str(source)
        return original(args, **kwargs)
    mask = os.umask(0o077)
    try:
        with patch.object(c, 'INSTALL', tmp_path / 'install'), patch.object(r, 'run', side_effect=local_fetch):
            kit = c.checkout(sha)
            assert c.checkout(sha) == kit  # Cached rollback checkout too.
            assert os.umask(0o077) == 0o077
            c.atomic_secret(kit / '.secrets/key', b'fixture')
        for path in (kit, *kit.rglob('*')):
            if '.secrets' in path.parts:
                continue
            expected = 0o755 if path.is_dir() or path.name == 'gh.sh' else 0o644
            assert path.stat().st_mode & 0o777 == expected
        assert (kit / '.secrets').stat().st_mode & 0o777 == 0o700
        assert (kit / '.secrets/key').stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(mask)


@pytest.mark.parametrize('content,mode,owner,expected', [
    (None, 0o644, 0, 'https://github.com/agenticcodingops/software-factory.git'),  # a kit installed by hand
    ('example-fork/software-factory\n', 0o644, 0, 'https://github.com/example-fork/software-factory.git'),
    ('example-fork/software-factory', 0o644, 0, None), ('', 0o644, 0, None),
    ('https://github.com/example-fork/software-factory\n', 0o644, 0, None),
    ('example-fork/..\n', 0o644, 0, None), ('../software-factory\n', 0o644, 0, None),
    ('example-fork/software-factory\nexample-fork/other\n', 0o644, 0, None),
    ('example-fork/software-factory\n', 0o664, 0, None), ('example-fork/software-factory\n', 0o646, 0, None),
    ('example-fork/software-factory\n', 0o644, 1000, None)])
def test_kit_fetch_uses_the_source_file(tmp_path, content, mode, owner, expected):
    source, sha = tmp_path / 'source', 'a' * 40
    if content is not None:
        source.write_text(content)
        source.chmod(mode)
    real, calls = os.fstat, []
    def owned(descriptor):
        return SimpleNamespace(st_mode=real(descriptor).st_mode, st_uid=owner)
    def record(args, **kwargs):
        calls.append([str(value) for value in args])
        return sha
    with patch.object(c, 'SOURCE_FILE', source), patch.object(c.os, 'fstat', side_effect=owned), \
         patch.object(r, 'run', side_effect=record):
        if expected is None:
            with pytest.raises(r.RecoveryError, match=str(source)):
                c.fetch_checkout(tmp_path / 'kit', sha)
            assert calls == []
        else:
            c.fetch_checkout(tmp_path / 'kit', sha)
            assert [args[-2:] for args in calls if 'fetch' in args] == [[expected, sha]]


@pytest.mark.parametrize('kind', ['link', 'dangling-link', 'directory'])
def test_source_that_is_no_regular_file_refused(tmp_path, kind):
    if kind == 'directory':
        (tmp_path / 'source').mkdir()
    else:
        (tmp_path / 'source').symlink_to(tmp_path / 'real')
    if kind == 'link':
        (tmp_path / 'real').write_text('example-fork/software-factory\n')
    with patch.object(c, 'SOURCE_FILE', tmp_path / 'source'), pytest.raises(r.RecoveryError, match='cannot be read safely'):
        c.source_remote()


def test_upgrade_refuses_a_bad_source_file_before_it_stops_anything(tmp_path):
    source, stack = tmp_path / 'source', Stack(tmp_path)
    source.write_text('example-fork\n')
    with patch.object(c, 'SOURCE_FILE', source), patch.object(r, 'Compose', return_value=stack), \
         patch.object(r, 'kit_commit', return_value='a' * 40), patch.object(c, 'required_space', return_value=0), \
         patch.object(c, 'checkout', return_value=KIT), patch.object(c, 'STATE', tmp_path / 'status'), \
         patch.object(c, 'ROLLBACK_ROOT', tmp_path / 'points'), \
         patch.object(c, 'rollback_point', side_effect=AssertionError('the stack stops here')), \
         pytest.raises(r.RecoveryError, match='one line with a repository'):
        c.upgrade('b' * 40, 'run', 0)
    assert not stack.calls
    assert not (tmp_path / 'status/last-op.json').exists()


def test_checkout_failure_restores_private_umask(tmp_path):
    mask = os.umask(0o077)
    try:
        with patch.object(c, 'INSTALL', tmp_path / 'install'), patch.object(c, 'fetch_checkout', side_effect=r.RecoveryError('fetch failed')):
            with pytest.raises(r.RecoveryError, match='fetch failed'):
                c.checkout('a' * 40)
        assert os.umask(0o077) == 0o077
        assert not list((tmp_path / 'install').iterdir())
    finally:
        os.umask(mask)


@pytest.mark.parametrize('limit', [1, 100])
def test_large_inventories_have_bounded_public_metadata(tmp_path, limit):
    archive = tmp_path / 'backup.age'
    archive.write_bytes(secrets.token_bytes(64))
    schema = {'journal': 'drizzle.__drizzle_migrations', 'applied': [
        {'id': i, 'hash': secrets.token_hex(32), 'created_at': 1700000000000 + i}
        for i in range(1000)]}
    pins = ['example/image' + str(i) + '@sha256:' + secrets.token_hex(32) for i in range(500)]
    for name in r.PAYLOADS:
        (tmp_path / name).write_bytes(b'fixture')
    with patch.object(r, 'image_pins', return_value=pins):
        record = r.manifest(tmp_path, {}, schema, 'fixture', r.utc())
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.status = 201
        opener.open.return_value.__enter__.return_value.headers = {}
        args = SimpleNamespace(reason='nightly', canary=False, target='fixture', vm_id='fixture-vm')
        with patch.object(r, 'STATE_DIR', tmp_path / 'state'), patch.object(r, 'SINGLE_PUT_LIMIT', limit), \
             patch.object(r.urllib.request, 'build_opener', return_value=opener):
            receipt = r.publish_backup(args, 'age1' + secrets.token_hex(29),
                                       r.sas_url(delegation()), archive, 'unique.age', record)
    assert record['paperclip_schema'] == schema  # Full encrypted manifest inventory.
    assert record['image_pins'] == pins
    assert receipt['schema_count'] == 1000 and receipt['image_count'] == 500
    compact = lambda value: __import__('hashlib').sha256(json.dumps(
        value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    assert receipt['schema'] == compact(schema) and receipt['image_digests'] == compact(pins)
    for call in opener.open.call_args_list:
        metadata = {key: value for key, value in call.args[0].header_items() if key.lower().startswith('x-ms-meta-')}
        assert sum(len(key) + len(value) for key, value in metadata.items()) < 2048
    assert 'applied' not in json.dumps(receipt)


def test_fence_project_includes_stopped_and_candidate_only_containers():
    stack = SimpleNamespace(name='fixture')
    with patch.object(r, 'run', side_effect=['old\ncandidate-only\nstopped\n', '', '']) as run:
        c.fence_project(stack)
    assert run.call_args_list[0].args[0] == ['docker', 'container', 'ls', '--all', '--quiet',
                                           '--filter', 'label=com.docker.compose.project=fixture']
    assert run.call_args_list[1].args[0] == ['docker', 'container', 'stop', '--time', '90', 'old', 'candidate-only', 'stopped']
    assert run.call_args_list[2].args[0] == ['docker', 'container', 'rm', 'old', 'candidate-only', 'stopped']


@pytest.mark.parametrize('command', ['rollback', 'recover'])
@pytest.mark.parametrize('phase', ['complete', 'rolled-back', 'prepare-failed', 'failed', None])
def test_recovery_rejects_resolved_or_other_journals_before_checkout(tmp_path, command, phase):
    r.atomic_json(tmp_path / 'state/last-op.json', {'operation': 'upgrade', 'phase': phase})
    with patch.object(sys, 'argv', ['sfctl', command, '--point', str(tmp_path / 'point')]), \
         patch.object(r, 'locked', __import__('contextlib').nullcontext), patch.object(r.signal, 'signal'), \
         patch.object(c, 'STATE', tmp_path / 'state'), patch.object(c, 'checkout') as checkout, \
         patch.object(c, 'activate') as activate, patch.object(r, 'run') as run, \
         pytest.raises(r.RecoveryError, match='unresolved upgrade'):
        c.main()
    checkout.assert_not_called()
    activate.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize('command', ['rollback', 'recover'])
@pytest.mark.parametrize('phase', ['installing', 'healthy-awaiting-handoff', 'rollback-failed', 'creating-rollback-point'])
def test_recovery_accepts_only_unresolved_upgrades_and_copies_restored_secrets(tmp_path, command, phase):
    source = tmp_path / 'restored'
    source.mkdir()
    c.atomic_secret(source / '.secrets/key', b'restored secret')
    previous = tmp_path / 'previous'
    previous.mkdir()
    fields = dict(previous_sha='a' * 40, candidate_sha='b' * 40, rollback_point=str(tmp_path / 'point'), run_id='fixture')
    r.atomic_json(tmp_path / 'state/last-op.json', {'protocol': 1, 'operation': 'upgrade', 'phase': phase, 'operation_id': 'c' * 64, 'previous_running': [], **fields})
    with patch.object(sys, 'argv', ['sfctl', command]), patch.object(r, 'locked', return_value=__import__('contextlib').nullcontext(7)), \
         patch.object(r.signal, 'signal'), patch.object(c, 'STATE', tmp_path / 'state'), patch.object(c, 'KIT', source), \
         patch.object(c, 'checkout', return_value=previous), patch.object(c, 'activate') as activate, patch.object(r, 'run') as run, patch.object(c, 'validate_point'):
        c.main()
    activate.assert_called_once_with(previous)
    assert (previous / '.secrets/key').read_bytes() == b'restored secret'
    assert 'recover-locked' in run.call_args.args[0]
    assert json.loads((tmp_path / 'state/last-op.json').read_text())['phase'] == 'rolled-back'


PROVIDER_NAMES = [{'HERMES_PROVIDER': 'anthropic'}, {'HERMES_PROVIDER': 'azure-openai', 'HERMES_AZURE_RESOURCE': 'demo'}, {'HERMES_AZURE_RESOURCE': 'demo'}]


def provider_kits(tmp_path, settings, supported):
    """The installed kit with these settings, and another kit that knows the providers or not."""
    source, other = tmp_path / 'source', tmp_path / 'other'
    with patch.object(c, 'KIT', source):
        c.update_settings(HERMES_MODEL='example-model', **settings)
    c.atomic_secret(source / '.secrets/anthropic-api-key', b'fixture')
    (other / 'container').mkdir(parents=True)
    if supported:
        (other / 'container/hermes-providers.py').write_text('')
    return source, other


@pytest.mark.parametrize('command', ['rollback', 'recover'])
@pytest.mark.parametrize('settings', [{}, *PROVIDER_NAMES])
@pytest.mark.parametrize('supported', [True, False])
def test_rollback_to_a_kit_that_knows_only_openai_is_refused_before_it_changes_anything(tmp_path, command, settings, supported):
    source, previous = provider_kits(tmp_path, settings, supported)
    r.atomic_json(c.STATE / 'last-op.json', {'protocol': 1, 'operation': 'upgrade', 'phase': 'healthy-awaiting-handoff', 'operation_id': 'c' * 64,
        'previous_running': [], 'previous_sha': 'a' * 40, 'candidate_sha': 'b' * 40, 'rollback_point': str(tmp_path / 'point'), 'run_id': 'fixture'})
    before = (c.STATE / 'last-op.json').read_bytes()
    def attempt():
        with patch.object(sys, 'argv', ['sfctl', command]), patch.object(r, 'locked', return_value=contextlib.nullcontext(7)), \
             patch.object(r.signal, 'signal'), patch.object(c, 'KIT', source), patch.object(c, 'checkout', return_value=previous), \
             patch.object(c, 'activate') as activate, patch.object(r, 'run') as run, patch.object(c, 'validate_point'):
            try:
                c.main()
            finally:
                assert activate.called == run.called == (previous / '.secrets').exists()
    if settings and not supported:
        with pytest.raises(r.RecoveryError, match='supports only OpenAI for Hermes.*sfctl secret set openai-api-key, then repeat'):
            attempt()
        assert not (previous / '.secrets').exists() and (c.STATE / 'last-op.json').read_bytes() == before
        with patch.object(c, 'KIT', source):  # the steps that the text names
            c.update_settings(HERMES_PROVIDER=None, HERMES_AZURE_RESOURCE=None)
    attempt()
    assert (previous / '.secrets/anthropic-api-key').read_bytes() == b'fixture'
    copied = c.settings(previous)
    assert copied.pop('KIT_IMAGE_TAG')
    assert copied == {'HERMES_MODEL': 'example-model', **(settings if supported else {})}


@pytest.mark.parametrize('settings', [{}, *PROVIDER_NAMES])
@pytest.mark.parametrize('supported', [True, False])
def test_upgrade_to_a_kit_that_knows_only_openai_is_refused_before_anything_stops(tmp_path, settings, supported):
    source, candidate = provider_kits(tmp_path, settings, supported)
    stack = Stack(tmp_path)
    events = []
    def checkout(sha):
        events.append(sha[0])
        return candidate if sha == 'b' * 40 else KIT
    def point(*args, **kwargs):
        events.append('rollback point')
        raise r.RecoveryError('stopped here')
    refused = bool(settings) and not supported
    with patch.object(c, 'KIT', source), patch.object(r, 'Compose', return_value=stack), patch.object(r, 'kit_commit', return_value='a' * 40), \
         patch.object(c, 'required_space', return_value=0), patch.object(c, 'ROLLBACK_ROOT', tmp_path / 'points'), \
         patch.object(c, 'checkout', side_effect=checkout), patch.object(c, 'rollback_point', side_effect=point), \
         pytest.raises(r.RecoveryError, match=r'supports only OpenAI for Hermes.*openai-api-key, run sudo \./bootstrap\.sh /data .*, then repeat'
                       if refused else 'stopped here'):
        c.upgrade('b' * 40, 'run-1', 0)
    # An OpenAI host fetches the candidate only after its rollback point, as before.
    assert events == (['a', 'b'] if refused else ['a', 'b', 'rollback point'] if settings else ['a', 'rollback point'])
    assert (c.STATE / 'last-op.json').exists() != refused
    assert stack.running == set(stack.installed)


def test_recovery_rejects_non_upgrade_operation(tmp_path):
    r.atomic_json(tmp_path / 'state/last-op.json', {'operation': 'restore', 'phase': 'installing'})
    with patch.object(sys, 'argv', ['sfctl', 'recover']), patch.object(r, 'locked', __import__('contextlib').nullcontext), \
         patch.object(r.signal, 'signal'), patch.object(c, 'STATE', tmp_path / 'state'), \
         patch.object(c, 'checkout') as checkout, pytest.raises(r.RecoveryError, match='unresolved upgrade'):
        c.main()
    checkout.assert_not_called()


def test_fencing_failure_prevents_volume_wipe(tmp_path):
    stack = Stack(tmp_path)
    point = tmp_path / 'point'
    with patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory):
        c.rollback_point('create', point, stack)
        for volume in stack.volumes.values():
            (volume / 'state').write_text('candidate data')
        with patch.object(c, 'fence_project', side_effect=r.RecoveryError('stop failed')), \
             pytest.raises(r.RecoveryError, match='stop failed'):
            c.rollback_point('restore', point, stack)
    assert all((volume / 'state').read_text() == 'candidate data' for volume in stack.volumes.values())


def run_until_crash(action):
    # os._exit bypasses all exception/finally cleanup, like losing the process.
    pid = os.fork()
    if pid == 0:
        try:
            action()
        except BaseException:
            os._exit(74)
        os._exit(75)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 73


@pytest.mark.parametrize('interruption', ['before-services', 'after-services', 'before-parent-journal'])
def test_interrupted_rollback_never_replays_after_writer_barrier(tmp_path, interruption):
    stack = Stack(tmp_path)
    point = tmp_path / 'point'
    state = tmp_path / 'state'
    fields = dict(previous_sha='a' * 40, candidate_sha='b' * 40,
                  rollback_point=str(point), run_id='crash', operation_id='c' * 64, previous_running=stack.installed)
    original_journal = c.journal
    original_compose = Stack.__call__
    with patch.object(c, 'STATE', state), patch.object(r, 'private_stat'), patch.object(r, 'kit_commit', return_value='a' * 40), \
         patch.object(r, 'private_directory'), patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory), \
         patch.object(c, 'fence_project', side_effect=stack.fence):
        with patch.object(r, 'kit_commit', return_value=fields['previous_sha']):
            c.rollback_point('create', point, stack, operation=fields)
        c.journal('installing', **fields)

        def journal(phase, **values):
            if phase == 'rolled-back':
                os._exit(73)
            result = original_journal(phase, **values)
            if phase == 'restored-services-started' and interruption == 'before-services':
                os._exit(73)
            return result

        def compose(self, *args, **kwargs):
            if args[:3] == ('up', '-d', '--build'):
                assert json.loads((state / 'last-op.json').read_text())['phase'] == 'restored-services-started'
            result = original_compose(self, *args, **kwargs)
            if args[:3] == ('up', '-d', '--build'):
                for volume in stack.volumes.values():
                    (volume / 'state').write_text('acknowledged post-rollback write')
                if interruption == 'after-services':
                    os._exit(73)
            return result

        def crash():
            with patch.object(c, 'journal', side_effect=journal), patch.object(Stack, '__call__', compose):
                c.recover_point(point, stack)
                assert json.loads((state / 'last-op.json').read_text())['phase'] == 'restored-services-started'
                # The child has returned; the parent has not published its final phase.
                c.journal('rolled-back', **fields)

        run_until_crash(crash)
        assert json.loads((state / 'last-op.json').read_text())['phase'] == 'restored-services-started'
        expected = 'old-data' if interruption == 'before-services' else 'acknowledged post-rollback write'
        stack.calls.clear()
        # Resume startup repeatedly, with no archive replay or fencing.
        with patch.object(c, 'rollback_point') as restore, patch.object(c, 'fence_project') as fence:
            c.recover_point(point, stack)
            c.recover_point(point, stack)
        restore.assert_not_called()
        fence.assert_not_called()
        assert stack.running == set(stack.installed)
        assert all((volume / 'state').read_text() == expected for volume in stack.volumes.values())


@pytest.mark.parametrize('interruption', ['after-postgres-stop', 'before-manifest', 'after-manifest', 'during-cleanup'])
def test_interrupted_preparation_recovers_inventory_or_complete_point(tmp_path, interruption):
    stack = Stack(tmp_path)
    # Do not start services that were already stopped before the upgrade.
    stack.running.remove('caddy')
    previous_running = [service for service in stack.installed if service in stack.running]
    point = tmp_path / 'points/crash'
    state = tmp_path / 'state'
    original_atomic = r.atomic_json
    original_compose = Stack.__call__

    def compose(self, *args, **kwargs):
        if args[0] == 'stop':
            inventory = json.loads((state / 'last-op.json').read_text())
            assert inventory['previous_running'] == previous_running
        return original_compose(self, *args, **kwargs)

    def volumes(compose):
        assert not stack.running
        inventory = json.loads((state / 'last-op.json').read_text())
        assert inventory['previous_running'] == previous_running
        if interruption == 'after-postgres-stop':
            os._exit(73)
        return stack.inventory

    def atomic(path, record):
        if path.name == 'rollback.json' and interruption == 'before-manifest':
            os._exit(73)
        original_atomic(path, record)
        if path.name == 'rollback.json' and interruption == 'after-manifest':
            os._exit(73)
        if path.name == 'rollback.json' and interruption == 'during-cleanup':
            raise r.RecoveryError('failure after publishing manifest')

    original_cleanup = shutil.rmtree

    def cleanup(path):
        if interruption == 'during-cleanup':
            assert not (path / 'rollback.json').exists()
            next(path.glob('*.tar')).unlink()
            os._exit(73)
        original_cleanup(path)

    with patch.object(c, 'STATE', state), patch.object(c, 'ROLLBACK_ROOT', tmp_path / 'points'), \
         patch.object(r, 'Compose', return_value=stack), patch.object(c, 'required_space', return_value=0), \
         patch.object(c, 'checkout', return_value=KIT), \
         patch.object(r, 'kit_commit', return_value='a' * 40), patch.object(r, 'private_stat'), \
         patch.object(r, 'private_directory'):
        def crash():
            with patch.object(c, 'volume_map', side_effect=volumes), \
                 patch.object(r, 'atomic_json', side_effect=atomic), patch.object(Stack, '__call__', compose), \
                 patch.object(shutil, 'rmtree', side_effect=cleanup):
                c.upgrade('b' * 40, 'crash', 7)
        run_until_crash(crash)
        assert json.loads((state / 'last-op.json').read_text())['phase'] == 'creating-rollback-point'
        assert (point / 'rollback.json').exists() == (interruption == 'after-manifest')
        # Parent observes the stopped stack after the child abruptly exits.
        stack.running.clear()
        stack.calls.clear()
        for volume in stack.volumes.values():
            (volume / 'state').write_text('current data')
        with patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory) as mapped, \
             patch.object(c, 'fence_project', side_effect=stack.fence) as fence:
            c.recover_point(point, stack)
        phase = json.loads((state / 'last-op.json').read_text())['phase']
        if interruption == 'after-manifest':
            assert phase == 'restored-services-started'
            fence.assert_called_once()
            expected = 'old-data'
        else:
            assert phase == 'prepare-failed'
            mapped.assert_not_called()
            fence.assert_not_called()
            assert stack.calls == [('up', '-d', '--no-recreate', '--no-build', '--pull', 'never',
                                    '--no-deps', '--wait', '--wait-timeout', '300', *previous_running)]
            expected = 'current data'
        assert stack.running == set(previous_running)
        assert all((volume / 'state').read_text() == expected for volume in stack.volumes.values())


@pytest.mark.parametrize('failure', ['child', 'parent-journal'])
def test_upgrade_preserves_writer_barrier_when_recovery_completion_fails(tmp_path, failure):
    stack = Stack(tmp_path)
    original = r.run
    original_journal = c.journal

    def journal(phase, **fields):
        result = original_journal(phase, **fields)
        if phase == 'rolled-back' and failure == 'parent-journal':
            raise r.RecoveryError('injected completion failure')
        return result

    def execute(args, **kwargs):
        if args[0] == 'bash':
            raise r.RecoveryError('candidate failed')
        if 'recover-locked' in args and '--help' not in args:
            c.recover_point(Path(args[args.index('--point') + 1]), stack)
            for volume in stack.volumes.values():
                (volume / 'state').write_text('acknowledged write')
            if failure == 'child':
                raise r.RecoveryError('injected completion failure')
            return ''
        return original(args, **kwargs)

    with patch.object(c, 'STATE', tmp_path / 'state'), patch.object(c, 'ROLLBACK_ROOT', tmp_path / 'points'), \
         patch.object(r, 'Compose', return_value=stack), patch.object(c, 'required_space', return_value=0), \
         patch.object(r, 'kit_commit', return_value='a' * 40), patch.object(r, 'private_stat'), \
         patch.object(r, 'private_directory'), patch.object(c, 'checkout', return_value=KIT), \
         patch.object(c, 'activate'), patch.object(c, 'copy_secrets'), patch.object(r, 'run', side_effect=execute), \
         patch.object(c, 'journal', side_effect=journal), \
         patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory), \
         patch.object(c, 'fence_project', side_effect=stack.fence) as fence, \
         pytest.raises(r.RecoveryError, match='injected completion failure'):
        c.upgrade('b' * 40, 'crash', 7)
    phase = 'restored-services-started' if failure == 'child' else 'rolled-back'
    assert json.loads((tmp_path / 'state/last-op.json').read_text())['phase'] == phase
    assert fence.call_count == 1
    assert stack.running == set(stack.installed)
    assert all((volume / 'state').read_text() == 'acknowledged write' for volume in stack.volumes.values())


def test_incomplete_preparation_restart_failure_remains_recoverable(tmp_path):
    stack = Stack(tmp_path)
    point = tmp_path / 'incomplete'
    fields = dict(previous_sha='a' * 40, candidate_sha='b' * 40,
                  rollback_point=str(point), run_id='crash', operation_id='c' * 64, previous_running=stack.installed)
    with patch.object(c, 'STATE', tmp_path / 'state'), patch.object(r, 'private_stat'), \
         patch.object(r, 'private_directory'), patch.object(c, 'rollback_point') as restore:
        c.journal('creating-rollback-point', **fields)
        stack.fail_restart = True
        with pytest.raises(r.RecoveryError, match='restart failed'):
            c.recover_point(point, stack)
        assert json.loads((tmp_path / 'state/last-op.json').read_text())['phase'] == 'preparation-restarting'
        stack.fail_restart = False
        c.recover_point(point, stack)
        assert json.loads((tmp_path / 'state/last-op.json').read_text())['phase'] == 'prepare-failed'
    restore.assert_not_called()


@pytest.mark.parametrize('change', [
    {'st': (NOW + timedelta(days=1)).isoformat()},
    {'st': '2026-99-01T00:00:00Z'}, {'st': ''}, {'st': '2026-01-01'},
    {'se': '2026-99-01T00:00:00Z'}, {'skt': '2026-01-01T00:00:00+01:00'},
    {'sv': '2023-99-99'}, {'sv': '2099-01-01'}, {'skv': 'nonsense'},
    {'skoid': 'bad-id'}, {'sktid': 'bad-id'}, {'sig': 'not-base64'},
    {'sig': base64.b64encode(b'short').decode()}, {'sp': 'cw '},
    {'sr': 'b'}, {'spr': 'https,http'}, {'sduoid': str(uuid.uuid4())},
])
def test_invalid_sas_never_replaces_working_credential(tmp_path, change):
    host = tmp_path / 'host'
    host.mkdir(mode=0o700)
    original = ('BACKUP_AGE_RECIPIENT=age1' + secrets.token_hex(29) + '\n'
                + 'BACKUP_CONTAINER_SAS_URL=' + delegation() + '\n')
    c.atomic_secret(host / 'backup.env', original.encode())
    replacement = original.split('BACKUP_CONTAINER_SAS_URL=')[0] + 'BACKUP_CONTAINER_SAS_URL=' + delegation(**change) + '\n'
    with patch.object(sys, 'argv', ['sfctl', 'set-backup-credential']), \
         patch.object(r, 'locked', __import__('contextlib').nullcontext), patch.object(r.signal, 'signal'), \
         patch.object(c, 'HOST', host), patch.object(c, 'decrypt_input', return_value=replacement), \
         patch.object(r, 'run', return_value='') as age, \
         pytest.raises(r.RecoveryError, match='container SAS'):
        c.main()
    age.assert_not_called()
    assert (host / 'backup.env').read_text() == original


@pytest.mark.parametrize('start', [None, (NOW - timedelta(seconds=10)).isoformat(),
                                   (NOW - timedelta(days=1)).isoformat()])
def test_sas_optional_active_start(start):
    assert r.sas_url(delegation(st=start))


@pytest.mark.parametrize('cleanup', ['remove', 'sync'])
@pytest.mark.parametrize('restart_fails', [False, True])
def test_dump_cleanup_failure_still_restarts_and_alerts(tmp_path, capsys, cleanup, restart_fails):
    stack = Stack(tmp_path)
    stack.fail_dump = True
    stack.fail_restart = restart_fails
    target = 'rmtree' if cleanup == 'remove' else 'sync_directory'
    owner = shutil if cleanup == 'remove' else r
    def cleanup_failure(*args):
        if stack.running == {'postgres'}:
            raise OSError('cleanup failed')
    with patch.object(owner, target, side_effect=cleanup_failure), \
         pytest.raises(r.RecoveryError, match='restart failed' if restart_fails else 'dump failed'):
        c.rollback_point('create', tmp_path / 'point', stack)
    assert stack.running == ({'postgres'} if restart_fails else set(stack.installed))
    alert = capsys.readouterr().err
    assert 'ops-alert: rollback point cleanup failed' in alert
    assert ('ops-alert: previous stack restart failed' in alert) == restart_fails


def test_uncertain_manifest_invalidation_never_restarts_writers(tmp_path, capsys):
    stack = Stack(tmp_path)
    atomic = r.atomic_json
    published = False
    def publish_then_fail(path, record):
        nonlocal published
        atomic(path, record)
        published = True
        raise OSError('publication durability uncertain')
    def sync(path):
        if published and path.name == 'point':
            raise OSError('invalidation failed')
    with patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory), \
         patch.object(r, 'atomic_json', side_effect=publish_then_fail), \
         patch.object(r, 'sync_directory', side_effect=sync), \
         pytest.raises(OSError):
        c.rollback_point('create', tmp_path / 'point', stack)
    assert not stack.running
    assert 'ops-alert: rollback point invalidation failed' in capsys.readouterr().err


@pytest.mark.parametrize('wrong', ['run_id', 'operation_id', 'candidate_sha', 'previous_running'])
def test_point_bound_to_run_before_activation_and_in_child(tmp_path, wrong, monkeypatch):
    monkeypatch.setattr(r, 'kit_commit', lambda kit=None: 'a' * 40)  # also passes from the release archive
    stack = Stack(tmp_path)
    stack.name = 'paperclip-hermes'
    point = tmp_path / 'point'
    fields = dict(previous_sha=r.kit_commit(), candidate_sha='b' * 40, run_id='run-b',
                  operation_id='c' * 64, previous_running=stack.installed, rollback_point=str(point))
    with patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory), \
         patch.object(c, 'STATE', tmp_path / 'state'), patch.object(r, 'LOCK_DIR', tmp_path / 'lock'):
        c.rollback_point('create', point, stack, operation=fields)
        bad = {**fields, wrong: [] if wrong == 'previous_running' else ('d' * 40 if wrong == 'candidate_sha' else 'other')}
        manifest = json.loads((point / 'rollback.json').read_text())
        manifest['operation'] = bad
        r.atomic_json(point / 'rollback.json', manifest)
        c.journal('installing', **fields)
        for command in ('recover', 'recover-locked'):
            with r.locked() as fd:
                argv = ['sfctl', command, '--point', str(point)]
                if command == 'recover-locked':
                    argv += ['--lock-fd', str(fd)]
                with patch.object(sys, 'argv', argv), patch.object(r.signal, 'signal'), \
                     patch.object(r, 'locked', __import__('contextlib').nullcontext), \
                     patch.object(c, 'checkout') as checkout, patch.object(c, 'activate') as activate, \
                     patch.object(r, 'Compose', return_value=stack), \
                     pytest.raises(r.RecoveryError, match='does not belong'):
                    c.main()
                checkout.assert_not_called()
                activate.assert_not_called()


def test_matching_point_can_be_relocated(tmp_path):
    stack = Stack(tmp_path)
    fields = dict(previous_sha=r.kit_commit(), candidate_sha='b' * 40, run_id='run', operation_id='c' * 64,
                  previous_running=stack.installed, rollback_point=str(tmp_path / 'point'))
    with patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory):
        c.rollback_point('create', tmp_path / 'point', stack, operation=fields)
    (tmp_path / 'point').rename(tmp_path / 'relocated')
    c.validate_point(tmp_path / 'relocated', {**fields, 'phase': 'installing'})


@pytest.mark.parametrize('recreated', [False, True])
def test_volume_resolution_uses_recorded_name_and_generation(tmp_path, recreated):
    original = tmp_path / 'original'
    candidate = tmp_path / 'candidate'
    original.mkdir(); candidate.mkdir()
    model = MagicMock(name='compose')
    model.name = 'fixture'
    model.return_value = json.dumps({'volumes': {'paperclip': {'name': 'original'}}})
    volumes = {'original': dict(Name='original', Mountpoint=str(original), CreatedAt='generation-a',
                Labels={'com.docker.compose.project': 'fixture', 'com.docker.compose.volume': 'paperclip'}),
               'candidate': dict(Name='candidate', Mountpoint=str(candidate), CreatedAt='generation-b',
                Labels={'com.docker.compose.project': 'fixture', 'com.docker.compose.volume': 'paperclip'})}
    def docker(args, **kwargs):
        if args[1:3] == ['volume', 'ls']:
            return 'original\ncandidate\n'
        return json.dumps([volumes[args[-1]]])
    with patch.object(r, 'run', side_effect=docker):
        captured = c.volume_map(model)
        assert captured['paperclip']['name'] == 'original'
        if recreated:
            volumes['original']['CreatedAt'] = 'generation-new'
            with pytest.raises(r.RecoveryError, match='inventory changed'):
                c.volume_map(model, captured)
        else:
            assert c.volume_map(model, captured) == captured


@pytest.mark.parametrize('selected', [['paperclip'], ['hermes'], ['paperclip', 'hermes']])
@pytest.mark.parametrize('broken', [None, 'missing', 'wrong-proxy', 'http-only'])
def test_health_checks_exact_routes_for_selected_profiles(tmp_path, capsys, selected, broken):
    compose = MagicMock()
    compose.services.return_value = selected
    compose.side_effect = lambda *args: json.dumps([{'Service': service, 'Health': 'healthy'} for service in selected]) if args[0] == 'ps' else ('401' if args[2] == 'caddy' else '')
    daemon = tmp_path / 'daemon.json'; daemon.write_text('{"ipv6":false}')
    config = {'TCP': {}, 'Web': {}}
    for service, port, target in [('paperclip', '443', '3100'), ('hermes', '9443', '9119')]:
        if service in selected:
            config['TCP'][port] = {'HTTPS': True}
            config['Web']['fixture:' + port] = {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:' + target}}}
    port = '9443' if 'hermes' in selected else '443'
    if broken == 'missing':
        del config['Web']['fixture:' + port]
    elif broken == 'wrong-proxy':
        config['Web']['fixture:' + port]['Handlers']['/']['Proxy'] = 'http://127.0.0.1:9999'
    elif broken == 'http-only':
        config['TCP'][port]['HTTPS'] = False
    def probe(args):
        return json.dumps(config) if args[0] == 'tailscale' else '1 1 DROP 169.254.169.254\n1 1 DROP 168.63.129.16 dpt:80\n1 1 DROP 168.63.129.16 dpt:32526'
    with patch.object(r, 'Compose', return_value=compose), patch.object(c, 'probe', side_effect=probe), \
         patch.object(c, 'settings', return_value={'TAILSCALE_HOSTNAME': 'fixture'}), \
         patch.object(c, 'DOCKER_DAEMON', daemon), patch.object(r, 'schema_state', return_value={'applied': [1]}):
        assert c.health() == (broken is None)
    assert json.loads(capsys.readouterr().out)['checks']['tailscale_serve'] == (broken is None)


@pytest.mark.parametrize('crash', ['receipt-published', 'token-published'])
def test_token_expiry_matches_installed_generation_after_crash(tmp_path, capsys, crash):
    old = secrets.token_hex(32).encode(); new = secrets.token_hex(32).encode()
    response = MagicMock()
    response.__enter__.return_value.headers = {'github-authentication-token-expiration': '2099-01-01 00:00:00 UTC'}
    original_json, original_secret = r.atomic_json, c.atomic_secret
    with patch.object(c, 'KIT', tmp_path), patch.object(c, 'STATE', tmp_path / 'state'), patch.object(r.signal, 'signal'):
        c.atomic_secret(tmp_path / '.secrets/github-token', old + b'\n')
        def publish_receipt(path, record):
            original_json(path, record)
            if crash == 'receipt-published':
                os._exit(73)
        def publish_token(path, value):
            original_secret(path, value)
            os._exit(73)
        def rotate():
            with patch.object(r, 'atomic_json', side_effect=publish_receipt), \
                 patch.object(c, 'atomic_secret', side_effect=publish_token), \
                 patch.object(c.urllib.request, 'urlopen', return_value=response), \
                 patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(new))):
                c.secret_set('github-token', True)
        run_until_crash(rotate)
        with patch.object(sys, 'argv', ['sfctl', 'status']):
            c.main()
    receipt = json.loads(capsys.readouterr().out)['github-token']
    assert receipt['expires_at'] == ('2099-01-01 00:00:00 UTC' if crash == 'token-published' else None)


def test_empty_restart_inventory_does_not_start_entire_project():
    compose = MagicMock()
    r.restart_services(compose, [])
    compose.assert_not_called()


@pytest.mark.parametrize('expiry', ['not a date', '2099-99-01 00:00:00 UTC', '2000-01-01 00:00:00 UTC',
                                    '2099-01-01 00:00:00', '2099-01-01 00:00:00 PST', '2026-11-30 13:00:00 +0200'])
def test_invalid_github_expiry_preserves_token_and_receipt(tmp_path, expiry):
    response = MagicMock(); response.__enter__.return_value.headers = {'github-authentication-token-expiration': expiry}
    with patch.object(c, 'KIT', tmp_path), patch.object(c, 'STATE', tmp_path / 'state'):
        c.atomic_secret(tmp_path / '.secrets/github-token', b'old-token\n')
        with patch.object(c.urllib.request, 'urlopen', return_value=response), \
             patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(secrets.token_hex(32).encode()))), \
             pytest.raises(r.RecoveryError):
            c.secret_set('github-token', True)
    assert (tmp_path / '.secrets/github-token').read_bytes() == b'old-token\n'
    assert not (tmp_path / 'state/github-token.json').exists()


@pytest.mark.parametrize('code,message', [(401, 'GitHub rejected this token'), (503, 'GitHub answered with HTTP status 503'),
                                          (None, 'The host cannot reach api.github.com')])
def test_a_failed_github_check_names_its_cause(tmp_path, code, message):
    value = secrets.token_hex(32)
    cause = c.urllib.error.HTTPError('https://api.github.com/', code, value, {}, None) if code else c.urllib.error.URLError(value)
    with patch.object(c, 'KIT', tmp_path), patch.object(c.urllib.request, 'urlopen', side_effect=cause), \
         patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(value.encode()))), pytest.raises(r.RecoveryError) as failure:
        c.secret_set('github-token', True)
    report = '\n'.join(r.report_failure(failure.value))
    assert message in report and 'nothing was stored' in report
    assert value not in report and 'Earlier error' not in report
    assert not (tmp_path / '.secrets').exists() and not (c.STATE / 'github-token.json').exists()


@pytest.mark.parametrize('phase', ['restored-services-started', 'preparation-restarting'])
def test_no_replay_phases_block_another_upgrade(tmp_path, phase):
    with patch.object(c, 'STATE', tmp_path / 'state'), patch.object(c, 'ROLLBACK_ROOT', tmp_path / 'points'), \
         patch.object(r, 'STATE_DIR', tmp_path / 'state'), patch.object(r, 'Compose') as compose:
        c.journal(phase)
        with pytest.raises(r.RecoveryError, match='previous upgrade'):
            c.upgrade('a' * 40, 'new-run', 7)
    compose.assert_not_called()


def test_preparation_restart_has_durable_barrier_before_writer_start(tmp_path, monkeypatch):
    monkeypatch.setattr(r, 'kit_commit', lambda kit=None: 'a' * 40)  # also passes from the release archive
    stack = Stack(tmp_path)
    point = tmp_path / 'point'
    fields = dict(previous_sha=r.kit_commit(), candidate_sha='b' * 40, run_id='run', operation_id='c' * 64,
                  previous_running=stack.installed, rollback_point=str(point))
    with patch.object(c, 'STATE', tmp_path / 'state'):
        c.journal('creating-rollback-point', **fields)
        def start(compose, running):
            assert json.loads((tmp_path / 'state/last-op.json').read_text())['phase'] == 'preparation-restarting'
            # A failure after writers start must remain resumable without replay.
            (tmp_path / 'paperclip/state').write_text('new acknowledged write')
            raise r.RecoveryError('interrupted restart')
        with patch.object(r, 'restart_services', side_effect=start), pytest.raises(r.RecoveryError):
            c.recover_point(point, stack)
        # Even if an old manifest reappears, this phase never reads it.
        point.mkdir(); (point / 'rollback.json').write_text('stale manifest')
        c.recover_point(point, stack)
        assert (tmp_path / 'paperclip/state').read_text() == 'new acknowledged write'
        assert json.loads((tmp_path / 'state/last-op.json').read_text())['phase'] == 'prepare-failed'


def test_restore_flushes_volumes_before_database_and_barrier(tmp_path):
    stack = Stack(tmp_path)
    fields = dict(previous_sha=r.kit_commit(), candidate_sha='b' * 40, run_id='run', operation_id='c' * 64,
                  previous_running=stack.installed, rollback_point=str(tmp_path / 'point'))
    original_run, original_compose = r.run, Stack.__call__
    events = []
    def run(args, **kwargs):
        if args[:2] == ['sync', '-f']:
            events.append('sync -f')
        return original_run(args, **kwargs)
    def compose(self, *args, **kwargs):
        for command in ('pg_restore', 'CHECKPOINT'):
            if command in args:
                events.append(command)
        return original_compose(self, *args, **kwargs)
    def barrier(phase, **kwargs):
        assert phase == 'restored-services-started'
        events.append('barrier')
        assert events == ['sync -f'] * len(stack.volumes) + ['pg_restore', 'CHECKPOINT', 'barrier']
        assert not set(r.SERVICES) & stack.running
    with patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory), \
         patch.object(c, 'fence_project', side_effect=stack.fence):
        c.rollback_point('create', tmp_path / 'point', stack, operation=fields)
        with patch.object(r, 'run', side_effect=run), patch.object(Stack, '__call__', compose), \
             patch.object(c, 'journal', side_effect=barrier) as journal:
            c.rollback_point('restore', tmp_path / 'point', stack, operation=fields)
        journal.assert_called_once()


@pytest.mark.parametrize('bad', [{'previous_running': ['--privileged']}, {'operation_id': ''},
                                  {'run_id': '../old'}, {'candidate_sha': 'HEAD'},
                                  {'rollback_point': 'relative'}])
def test_invalid_operation_fields_fail_before_checkout(tmp_path, bad):
    fields = dict(previous_sha='a' * 40, candidate_sha='b' * 40, run_id='run', operation_id='c' * 64,
                  previous_running=['paperclip'], rollback_point=str(tmp_path / 'point'))
    with patch.object(c, 'STATE', tmp_path / 'state'), patch.object(r, 'STATE_DIR', tmp_path / 'state'):
        c.journal('restored-services-started', **{**fields, **bad})
        with patch.object(sys, 'argv', ['sfctl', 'recover']), patch.object(r.signal, 'signal'), \
             patch.object(r, 'locked', __import__('contextlib').nullcontext), \
             patch.object(c, 'checkout') as checkout, pytest.raises(r.RecoveryError, match='Invalid upgrade'):
            c.main()
        checkout.assert_not_called()


@pytest.mark.parametrize('operation', ['backup', 'restore'])
@pytest.mark.parametrize('crash_at', ['before-side-effect', 'after-side-effect'])
def test_interrupted_service_operation_recovers_without_data_replay(tmp_path, operation, crash_at):
    stack = Stack(tmp_path)
    stack.container = lambda service: 'container-' + service
    stack.kit = tmp_path
    args = SimpleNamespace(command=operation, _track_service_operation=True)
    with patch.object(r, 'STATE_DIR', tmp_path / 'state'), patch.object(c, 'STATE', tmp_path / 'state'), \
         patch.object(c, 'KIT', tmp_path), patch.object(r, 'kit_commit', return_value='a' * 40), patch.object(r, 'Compose', return_value=stack):
        def crash():
            r.service_operation(args, stack, ['paperclip'] if operation == 'backup' else None)
            if crash_at == 'after-side-effect':
                (tmp_path / 'paperclip/state').write_text('new data')
            os._exit(73)
        run_until_crash(crash)
        expected = 'new data' if crash_at == 'after-side-effect' else 'old-data'
        if operation == 'backup':
            stack.running.remove('paperclip')
            with patch.object(r, 'run', return_value=''):
                c.recover_service_operation()
            assert 'paperclip' in stack.running
        else:
            with patch.object(r, 'run', side_effect=['restore-container', '', '']) as run:
                c.recover_service_operation()
            assert 'label=org.software-factory.recovery-run=' in ' '.join(run.call_args_list[0].args[0])
            assert run.call_args_list[-1].args[0] == ['docker', 'container', 'rm', '--volumes', 'restore-container']
        assert (tmp_path / 'paperclip/state').read_text() == expected
        assert not c.recover_service_operation()


def test_backup_recovery_rejects_replaced_container(tmp_path):
    stack = Stack(tmp_path)
    stack.container = lambda service: 'original-container'
    stack.kit = tmp_path
    args = SimpleNamespace(command='backup', _track_service_operation=True)
    with patch.object(r, 'STATE_DIR', tmp_path / 'state'), patch.object(c, 'STATE', tmp_path / 'state'), \
         patch.object(c, 'KIT', tmp_path), patch.object(r, 'kit_commit', return_value='a' * 40), patch.object(r, 'Compose', return_value=stack):
        r.service_operation(args, stack, ['paperclip'])
        stack.container = lambda service: 'replacement-container'
        with pytest.raises(r.RecoveryError, match='generation changed'):
            c.recover_service_operation()
        assert not stack.calls


@pytest.mark.parametrize('command', [['messaging', 'on'], ['set-hostname', 'host.example.ts.net']])
def test_other_startup_commands_cannot_bypass_pending_recovery(tmp_path, command):
    c.journal('rollback-failed')
    with patch.object(sys, 'argv', ['sfctl', *command]), patch.object(r.signal, 'signal'), \
         patch.object(r, 'locked', __import__('contextlib').nullcontext), patch.object(c, 'update_settings') as update, \
         patch.object(r, 'Compose') as compose, pytest.raises(r.RecoveryError, match='before changing'):
        c.main()
    update.assert_not_called()
    compose.assert_not_called()


def test_secret_transfer_failure_keeps_previous_complete_file(tmp_path):
    source, destination = tmp_path / 'source', tmp_path / 'destination'
    c.atomic_secret(source / '.secrets/key', b'new-generation')
    c.atomic_secret(destination / '.secrets/key', b'old-generation')
    with patch.object(os, 'replace', side_effect=OSError('replacement failed')), pytest.raises(OSError):
        c.copy_secrets(source, destination)
    assert (destination / '.secrets/key').read_bytes() == b'old-generation'
    assert list((destination / '.secrets').iterdir()) == [destination / '.secrets/key']


def test_locked_barrier_recovery_records_completion_after_health(tmp_path):
    stack = Stack(tmp_path)
    fields = dict(previous_sha='a' * 40, candidate_sha='b' * 40, run_id='run', operation_id='c' * 64,
                  previous_running=['postgres', 'paperclip'], rollback_point=str(tmp_path / 'missing'))
    c.journal('restored-services-started', **fields)
    with r.locked() as fd, patch.object(sys, 'argv', ['sfctl', 'recover-locked', '--point', fields['rollback_point'], '--lock-fd', str(fd)]), \
         patch.object(r.signal, 'signal'), patch.object(r, 'Compose', return_value=stack), \
         patch.object(c, 'health', return_value=True) as health:
        assert c.main() == 0
    health.assert_called_once_with(['postgres', 'paperclip'])
    assert json.loads((c.STATE / 'last-op.json').read_text())['phase'] == 'rolled-back'


def test_partial_recovery_health_does_not_probe_stopped_caddy(tmp_path, capsys):
    stack = MagicMock()
    stack.services.return_value = ['paperclip', 'postgres', 'caddy']
    def compose(*args):
        if args[0] == 'ps':
            return json.dumps([{'Service': service, 'Health': 'healthy'} for service in ['postgres', 'paperclip']])
        assert args[:4] == ('exec', '-T', 'paperclip', 'node')
        assert '127.0.0.1:3100' in args[-1]
        return ''
    stack.side_effect = compose
    with patch.object(r, 'Compose', return_value=stack), patch.object(c, 'probe', return_value=None), \
         patch.object(r, 'schema_state', return_value={'applied': [1]}):
        c.health(['postgres', 'paperclip'])
    assert json.loads(capsys.readouterr().out)['checks']['paperclip']


@pytest.mark.parametrize('serve', ['[]', '{"Web":[]}', '{"Web":{"fixture:443":[]}}', '{"TCP":[]}'])
def test_malformed_serve_status_still_returns_bounded_health_json(tmp_path, capsys, serve):
    compose = MagicMock()
    compose.services.return_value = ['paperclip']
    compose.side_effect = lambda *args: '[{"Service":"paperclip","Health":"healthy"}]' if args[0] == 'ps' else ''
    with patch.object(r, 'Compose', return_value=compose), patch.object(c, 'probe', return_value=serve), \
         patch.object(c, 'settings', return_value={'TAILSCALE_HOSTNAME': 'fixture'}), \
         patch.object(r, 'schema_state', return_value={'applied': [1]}):
        assert not c.health()
    output = capsys.readouterr().out
    assert len(output.encode()) < 4096 and len(output.splitlines()) == 1
    assert not json.loads(output)['checks']['tailscale_serve']


@pytest.mark.parametrize('phase', ['restored-services-started', 'preparation-restarting'])
def test_barrier_rejects_changing_point_identity(tmp_path, phase):
    with pytest.raises(r.RecoveryError, match='Cannot change rollback point'):
        c.validate_point(tmp_path / 'old-run', {'phase': phase, 'rollback_point': str(tmp_path / 'this-run')})


@pytest.mark.parametrize('field,value', [('target', 'bad target'), ('vm_id', 'bad\r\nheader'),
                                        ('vm_id', 'v' * 513), ('stop_operation_id', '../old')])
def test_invalid_backup_identifiers_fail_before_downtime(tmp_path, field, value):
    args = SimpleNamespace(local_dir=None, recipient=None, env_file=tmp_path / 'backup.env',
                           target='fixture', vm_id='fixture-vm', reason='pre-stop', stop_operation_id='stop')
    setattr(args, field, value)
    with patch.object(r, 'BACKUP_ENV_FILE', tmp_path / 'backup.env'), \
         patch.object(r, 'backup_settings', return_value=('age1' + secrets.token_hex(29), r.sas_url(delegation()))), \
         patch.object(r, 'Compose') as compose, pytest.raises(r.RecoveryError, match='Invalid'):
        r.data_backup(args)
    compose.assert_not_called()


@pytest.mark.parametrize('case', ['pre-stop', 'all running', 'final', 'failed', 'replaced container', 'interrupted',
                                  'unresolved upgrade', 'messaging off', 'no backup', 'start fails'])
def test_start_services_starts_only_what_a_pre_stop_backup_stopped(tmp_path, case, capsys, monkeypatch):
    stack = Stack(tmp_path)
    stack.kit = tmp_path
    stack.container = lambda service: 'original-' + service
    monkeypatch.setattr(c, 'KIT', tmp_path)
    monkeypatch.setattr(r, 'Compose', lambda *args: stack)
    monkeypatch.setattr(r, 'kit_commit', lambda: 'a' * 40)
    monkeypatch.setattr(r, 'read_private', lambda path: Path(path).read_bytes())
    monkeypatch.setattr(r, 'atomic_json', lambda path, record: (path.parent.mkdir(exist_ok=True), path.write_text(json.dumps(record))))
    args = SimpleNamespace(command='backup', _track_service_operation=True)
    r.service_operation(args, stack, stack.services())
    if case != 'interrupted':
        r.finish_service_operation(args)
    if case != 'no backup':
        r.atomic_json(c.STATE / 'last-backup.json', {'success': case != 'failed', 'reason': 'final' if case == 'final' else 'pre-stop'})
    if case == 'replaced container':
        stack.container = lambda service: 'other-' + service
    if case == 'unresolved upgrade':
        r.atomic_json(c.STATE / 'last-op.json', {'operation': 'upgrade', 'phase': 'installing'})
    if case == 'messaging off':
        (tmp_path / '.secrets').mkdir()
        (tmp_path / '.secrets/compose.env').write_text('KIT_MESSAGING_OFF=1\n')
    if case != 'all running':
        stack.running = {'postgres'}
    before = set(stack.running)
    stack.fail_restart = case == 'start fails'
    if case in ('unresolved upgrade', 'messaging off', 'start fails'):
        with pytest.raises(r.RecoveryError, match={'unresolved upgrade': 'interrupted upgrade', 'messaging off': 'Messaging is off',
                                                   'start fails': 'restart failed'}[case]):
            c.start_services()
    else:
        c.start_services()
    assert ('ops-alert:' in capsys.readouterr().err) == (case == 'start fails')
    starts = [call for call in stack.calls if call[0] == 'up']
    assert bool(starts) == (case in ('pre-stop', 'start fails'))
    assert stack.running == (set(stack.installed) if case == 'pre-stop' else before)
    if starts:
        assert starts == [('up', '-d', '--no-recreate', '--no-build', '--pull', 'never', '--no-deps', '--wait',
                           '--wait-timeout', '300', *stack.installed)]
    if case not in ('pre-stop', 'all running', 'start fails'):
        return
    # A failed start can be repeated. After a successful one, a service that the operator stops stays stopped,
    # until another pre-stop backup stops the services.
    stack.fail_restart = False
    if case == 'start fails':
        c.start_services()
        assert stack.running == set(stack.installed)
    stack.running, stack.calls = {'postgres'}, []
    c.start_services()
    assert stack.running == {'postgres'}
    assert [call for call in stack.calls if call[0] == 'up'] == []
    r.atomic_json(c.STATE / 'last-backup.json', {'success': True, 'reason': 'pre-stop', 'backup_id': 'next'})
    c.start_services()
    assert stack.running == set(stack.installed)


@pytest.mark.parametrize('cleanup_fails', [False, True])
def test_interrupted_backup_removes_oneoffs_before_cleanup_and_restart(tmp_path, cleanup_fails, capsys):
    stack = Stack(tmp_path)
    stack.kit = tmp_path
    stack.container = lambda service: 'original'
    stage = tmp_path / 'paperclip-hermes-recovery-generation'
    stage.mkdir(mode=0o700); (stage / 'plaintext').write_text('private')
    args = SimpleNamespace(command='backup', _track_service_operation=True)
    with patch.object(c, 'KIT', tmp_path), patch.object(r, 'kit_commit', return_value='a' * 40), \
         patch.object(r, 'Compose', return_value=stack):
        r.service_operation(args, stack, ['paperclip'], stage)
        events = []
        original = shutil.rmtree
        def remove(path):
            events.append('purge')
            assert events[:2] == ['list', 'rm']
            if cleanup_fails:
                raise OSError('purge failed')
            original(path)
        def docker(argv, **kwargs):
            events.append('list' if argv[1:3] == ['container', 'ls'] else 'rm')
            if events[-1] == 'list':
                assert 'label=org.software-factory.recovery-run=' + args._service_operation['run_id'] in argv
                return 'oneoff'
            assert argv == ['docker', 'rm', '--force', '--volumes', 'oneoff']
            return ''
        with patch.object(r, 'run', side_effect=docker), patch.object(shutil, 'rmtree', side_effect=remove), \
             patch.object(r, 'restart_services', side_effect=lambda *args: events.append('restart')):
            if cleanup_fails:
                with pytest.raises(OSError):
                    c.recover_service_operation()
            else:
                c.recover_service_operation()
        assert events == ['list', 'rm', 'purge', 'restart']
    assert ('ops-alert: interrupted backup plaintext cleanup failed' in capsys.readouterr().err) == cleanup_fails


def test_documented_compose_minimum_supports_gateway_priority():
    import re
    readme = (KIT.parents[2] / 'README.md').read_text()
    version = re.search(r'Docker Compose v([0-9]+)\.([0-9]+)\.([0-9]+) or later', readme)
    assert version and tuple(map(int, version.groups())) >= (2, 33, 1)
    assert 'no daemon needed' in readme
    assert any('gw_priority' in network for service in yaml.safe_load((KIT / 'compose.yaml').read_text())['services'].values()
               if isinstance(service.get('networks'), dict)
               for network in service['networks'].values() if isinstance(network, dict))


def test_persistent_container_lookup_excludes_abandoned_oneoffs():
    compose = r.Compose(Path('/kit'), 'fixture')
    def docker(args, **kwargs):
        assert 'label=com.docker.compose.project=fixture' in args
        assert 'label=com.docker.compose.service=hermes' in args
        return 'original\n' if 'label=com.docker.compose.oneoff=False' in args else 'original\noneoff\n'
    with patch.object(r, 'run', side_effect=docker):
        assert compose.container('hermes') == 'original'


def test_database_started_for_restore_does_not_escape_recorded_inventory(tmp_path):
    stack = Stack(tmp_path)
    point = tmp_path / 'point'
    with patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory), \
         patch.object(c, 'fence_project', side_effect=stack.fence):
        record = c.rollback_point('create', point, stack)
        record['running'].remove('postgres')
        r.atomic_json(point / 'rollback.json', record)
        c.rollback_point('restore', point, stack)
    assert stack.running == {'paperclip', 'caddy'}


@pytest.mark.parametrize('old,new', [('storage.example.test', 'bad%00host.example.test'),
                                    ('storage.example.test', '-bad.example.test'),
                                    ('storage.example.test', 'bad..example.test'),
                                    ('/backups?', '/bad--container?')])
def test_invalid_sas_resource_uri_is_rejected(old, new):
    with pytest.raises(r.RecoveryError):
        r.sas_url(delegation().replace(old, new))


@pytest.mark.parametrize('action', ['create', 'restore'])
def test_standalone_points_cannot_bypass_pending_upgrade(action, tmp_path):
    c.journal('restored-services-started')
    with patch.object(r.signal, 'signal'), patch.object(r, 'locked', __import__('contextlib').nullcontext), \
         pytest.raises(r.RecoveryError, match='before standalone'):
        r.main(['rollback-point', action, '--path', str(tmp_path / 'point')])


def test_failed_preparation_journal_cannot_skip_safe_restart(tmp_path, capsys):
    stack = Stack(tmp_path)
    stack.fail_dump = True
    fields = dict(previous_running=stack.installed)
    with patch.object(c, 'journal', side_effect=OSError('state disk failed')), \
         pytest.raises(r.RecoveryError, match='dump failed'):
        c.rollback_point('create', tmp_path / 'point', stack, operation=fields)
    assert stack.running == set(stack.installed)
    assert 'ops-alert: preparation restart journal failed' in capsys.readouterr().err


@pytest.mark.parametrize('modified', [True, 'unknown'])
def test_upgrade_refuses_source_that_cannot_be_recovered_from_its_commit(tmp_path, modified, monkeypatch):
    monkeypatch.setattr(r, 'kit_commit', lambda kit=None: 'a' * 40)  # also passes from the release archive
    with patch.object(r, 'kit_modified', return_value=modified), patch.object(r, 'Compose', return_value=Stack(tmp_path)) as compose, \
         patch.object(c, 'required_space', return_value=0), patch.object(c, 'ROLLBACK_ROOT', tmp_path / 'points'), \
         patch.object(c, 'rollback_point') as snapshot, pytest.raises(r.RecoveryError, match='recorded commit'):
        c.upgrade('b' * 40, 'run', 7)
    snapshot.assert_not_called()
    assert not compose.return_value.calls


@pytest.mark.parametrize('unsafe', ['writable', 'other-owner'])
def test_staging_and_stale_cleanup_refuse_renameable_ancestors(tmp_path, unsafe):
    parent = tmp_path / 'parent'
    parent.mkdir(mode=0o700)
    work = parent / 'work'; work.mkdir(mode=0o700)
    stale = work / 'paperclip-hermes-recovery-retained'; stale.mkdir(mode=0o700)
    (stale / 'sentinel').write_text('retained')
    if unsafe == 'writable':
        parent.chmod(0o777)
    else:
        os.chown(parent, 10000, 10000)
    with pytest.raises(r.RecoveryError, match='protected against renames'):
        with r.staging(work):
            pytest.fail('unsafe staging was entered')
    with pytest.raises(r.RecoveryError, match='protected against renames'):
        r.clear_stale(work)
    assert (stale / 'sentinel').read_text() == 'retained'


def test_host_git_commands_cannot_touch_inherited_repository_or_index(tmp_path):
    victim = tmp_path / 'victim'; victim.mkdir()
    index = tmp_path / 'host-index'; index.write_bytes(b'preserve host index')
    intended = tmp_path / 'intended'
    with patch.dict(os.environ, GIT_DIR=str(victim), GIT_WORK_TREE=str(victim), GIT_INDEX_FILE=str(index)):
        r.run(['git', 'init', intended])
        (intended / 'file').write_text('fixture')
        r.run(['git', '-C', intended, 'add', 'file'])
    assert index.read_bytes() == b'preserve host index'
    assert not list(victim.iterdir())
    assert (intended / '.git/index').is_file()


def test_staging_uses_validated_canonical_parent_even_if_input_link_changes(tmp_path):
    secure = tmp_path / 'secure'; secure.mkdir(mode=0o700)
    unsafe = tmp_path / 'unsafe'; unsafe.mkdir(mode=0o777); unsafe.chmod(0o777)
    link = tmp_path / 'link'; link.symlink_to(secure)
    original = r.tempfile.TemporaryDirectory
    def swap_link(**kwargs):
        link.unlink(); link.symlink_to(unsafe)
        return original(**kwargs)
    with patch.object(r.tempfile, 'TemporaryDirectory', side_effect=swap_link):
        with r.staging(link) as stage:
            assert stage.parent == secure
    assert not list(unsafe.iterdir())


@pytest.mark.parametrize('recipient_usable', [False, True])
def test_backup_recipient_must_encrypt_before_credential_replacement(tmp_path, recipient_usable):
    host = tmp_path / 'host'; host.mkdir(mode=0o700)
    original = b'working credential'
    c.atomic_secret(host / 'backup.env', original)
    public = 'age1' + secrets.token_hex(29)
    replacement = 'BACKUP_AGE_RECIPIENT=' + public + '\nBACKUP_CONTAINER_SAS_URL=' + delegation() + '\n'
    def encrypt(args, **kwargs):
        assert (host / 'backup.env').read_bytes() == original
        assert args == ['age', '--encrypt', '--recipient', public]
        assert kwargs['output'].tell() == 0
        assert 'sig=' not in repr(args)
        if not recipient_usable:
            raise r.RecoveryError('invalid age recipient')
        kwargs['output'].write(b'encrypted empty payload')
        return ''
    with patch.object(c, 'HOST', host), patch.object(c, 'decrypt_input', return_value=replacement), \
         patch.object(sys, 'argv', ['sfctl', 'set-backup-credential']), patch.object(r.signal, 'signal'), \
         patch.object(r, 'run', side_effect=encrypt), patch.object(r, 'locked', __import__('contextlib').nullcontext):
        if recipient_usable:
            c.main()
        else:
            with pytest.raises(r.RecoveryError, match='invalid age recipient'):
                c.main()
    assert (host / 'backup.env').read_bytes() == (replacement.encode() if recipient_usable else original)


@pytest.mark.parametrize('name', ['postgres-password', 'paperclip-secrets-master-key'])
@pytest.mark.parametrize('phase', ['installing', 'restored-services-started'])
def test_snapshot_bound_secrets_cannot_rotate_during_recovery(tmp_path, name, phase):
    c.journal(phase)
    original = secrets.token_hex(32).encode() + b'\n'
    with patch.object(c, 'KIT', tmp_path):
        c.atomic_secret(tmp_path / '.secrets' / name, original)
        with patch.object(sys, 'stdin', io.TextIOWrapper(io.BytesIO(secrets.token_hex(32).encode()))), \
             pytest.raises(r.RecoveryError, match='Recover the interrupted upgrade'):
            c.secret_set(name, True)
        assert (tmp_path / '.secrets' / name).read_bytes() == original


@pytest.mark.parametrize('legacy', ['missing', 'no-command', 'broken-import'])
def test_upgrade_refuses_previous_without_locked_recovery_before_capture(tmp_path, legacy):
    previous = tmp_path / 'previous'
    previous.mkdir()
    if legacy == 'no-command':
        (previous / 'kit-control.py').write_text(
            "import argparse\np = argparse.ArgumentParser()\np.add_subparsers().add_parser('status')\np.parse_args()\n")
    elif legacy == 'broken-import':
        (previous / 'kit-control.py').write_text('import missing_legacy_dependency\n')
    stack = Stack(tmp_path)
    with patch.object(r, 'Compose', return_value=stack), patch.object(r, 'kit_commit', return_value='a' * 40), \
         patch.object(c, 'required_space', return_value=0), patch.object(c, 'checkout', return_value=previous), \
         patch.object(c, 'ROLLBACK_ROOT', tmp_path / 'points'), patch.object(c, 'rollback_point') as capture, \
         pytest.raises(r.RecoveryError, match='Previous kit cannot run recover-locked; pre-WP3.*migration'):
        c.upgrade('b' * 40, 'first-wp3', 0)
    capture.assert_not_called()
    assert not stack.calls
    assert not (c.STATE / 'last-op.json').exists()


def test_current_kit_can_run_locked_recovery_help():
    c.require_recovery_support(KIT)


def test_backup_retry_runbook_resolves_pending_operation_before_restart():
    text = (KIT / 'README.md').read_text()
    retry = text[text.index('To re-run a failed backup,'):text.index('The host-level')]
    assert retry.index('sfctl status') < retry.index('sfctl recover') < retry.index('systemctl start')
    assert 'no pending\noperation, retry directly' in retry


@pytest.mark.parametrize('start,expiry,accepted', [
    (-2, 6, False), (-1, 6, True), (None, 6, True), (None, 8, False),
])
def test_sas_signed_lifetime_is_at_most_seven_days(start, expiry, accepted):
    now = datetime(2026, 11, 26, tzinfo=timezone.utc)
    url = delegation(st=None if start is None else (now + timedelta(days=start)).isoformat(),
                     se=(now + timedelta(days=expiry)).isoformat(),
                     skt=(now - timedelta(hours=1)).isoformat(),
                     ske=(now + timedelta(days=6, hours=1)).isoformat())
    with patch.object(r, '_utcnow', return_value=now):
        if accepted:
            assert r.sas_url(url)
        else:
            with pytest.raises(r.RecoveryError, match='at most 7 days'):
                r.sas_url(url)


@pytest.mark.parametrize('phase', c.RECOVERY_PHASES)
def test_backup_refuses_unresolved_upgrade_before_capture_and_preserves_journal(tmp_path, phase):
    c.journal(phase, previous_sha='a' * 40, candidate_sha='b' * 40)
    before = (c.STATE / 'last-op.json').read_bytes()
    with patch.object(r.signal, 'signal'), patch.object(r, 'data_backup') as capture, \
         patch.object(r, 'Compose') as compose:
        with pytest.raises(r.RecoveryError, match='unresolved upgrade'):
            r.main(['backup'])
        with pytest.raises(r.RecoveryError, match='unresolved upgrade'):
            r.backup(SimpleNamespace())
    capture.assert_not_called()
    compose.assert_not_called()
    assert (c.STATE / 'last-op.json').read_bytes() == before
    assert not (c.STATE / 'service-op.json').exists()


@pytest.mark.parametrize('phase', c.RESOLVED_PHASES)
def test_backup_accepts_resolved_upgrade(phase):
    c.journal(phase)
    with patch.object(r, 'data_backup', return_value='captured'):
        assert r.backup(SimpleNamespace()) == 'captured'


@pytest.mark.parametrize('rows,healthy', [
    (['hermes', 'sandbox', 'caddy'], True),
    (['hermes', 'orphan', 'caddy'], False),
    (['hermes', 'hermes', 'caddy'], False),
    (['hermes', 'sandbox', 'caddy', 'orphan'], False),
    (['hermes', 'caddy'], False),
])
def test_health_requires_exact_service_inventory(tmp_path, capsys, rows, healthy):
    compose = MagicMock()
    compose.services.return_value = ['hermes', 'sandbox', 'caddy']
    compose.side_effect = lambda *args: json.dumps(
        [{'Service': name, 'Health': 'healthy'} for name in rows]) if args[0] == 'ps' else '401'
    with patch.object(r, 'Compose', return_value=compose), patch.object(c, 'probe', return_value=None):
        c.health()
    assert json.loads(capsys.readouterr().out)['checks']['compose'] is healthy


@pytest.mark.parametrize('rows', [[], [{'Service': 'orphan', 'Health': 'healthy'}]])
def test_empty_recovery_inventory_checks_only_that_project_is_stopped(capsys, rows):
    compose = MagicMock(return_value=json.dumps(rows))
    compose.services.return_value = []
    with patch.object(r, 'Compose', return_value=compose), patch.object(c, 'probe') as probe:
        assert c.health([]) is (not rows)
        probe.assert_not_called()
        assert compose.call_count == 1
    assert json.loads(capsys.readouterr().out)['healthy'] is (not rows)
    with patch.object(r, 'Compose', return_value=compose), patch.object(c, 'probe', return_value=None):
        assert not c.health()  # Ordinary health remains strict even with an empty model.


def test_stopped_hermes_rollback_completes_and_unblocks_upgrade(tmp_path, capsys):
    stack = Stack(tmp_path, paperclip=False)
    stack.running.clear()
    point = tmp_path / 'point'
    fields = dict(previous_sha='a' * 40, candidate_sha='b' * 40, run_id='stopped', operation_id='c' * 64,
                  previous_running=[], rollback_point=str(point))
    with patch.object(r, 'kit_commit', return_value='a' * 40), \
         patch.object(c, 'volume_map', side_effect=lambda *args: stack.inventory), \
         patch.object(c, 'fence_project', side_effect=stack.fence):
        c.rollback_point('create', point, stack, operation=fields)
        c.journal('installing', **fields)
        # Stack.ps emits an empty string when stopped, as Compose does.
        with r.locked() as fd, patch.object(sys, 'argv', [
                'sfctl', 'recover-locked', '--point', str(point), '--lock-fd', str(fd)]), \
             patch.object(r.signal, 'signal'), patch.object(r, 'Compose', return_value=stack):
            assert c.main() == 0
    assert json.loads((c.STATE / 'last-op.json').read_text())['phase'] == 'rolled-back'
    assert not stack.running
    assert not any(args[0] == 'up' for args in stack.calls)
    r.require_resolved_upgrade()


def test_kit_build_images_are_distinct_and_recovery_uses_previous_tag(tmp_path, monkeypatch):
    previous, candidate = tmp_path / 'previous', tmp_path / 'candidate'
    for kit in (previous, candidate):
        shutil.copytree(KIT, kit)
        (kit / '.secrets').mkdir(mode=0o700)
        c.atomic_secret(kit / '.secrets/compose.env', b'COMPOSE_PROFILES=hermes\nKIT_IMAGE_TAG=stale\n')
    with (candidate / 'Dockerfile.hermes').open('a') as stream:
        stream.write('\nLABEL candidate=true\n')
    monkeypatch.setenv('KIT_IMAGE_TAG', 'inherited-candidate')
    old, new = r.Compose(previous, 'fixture'), r.Compose(candidate, 'fixture')
    assert old.image_tag != new.image_tag
    old_model, new_model = [json.loads(compose('config', '--format', 'json')) for compose in (old, new)]
    for service in ('hermes', 'sandbox'):
        assert old_model['services'][service]['image'] == 'software-factory-' + service + ':' + old.image_tag
        assert new_model['services'][service]['image'] != old_model['services'][service]['image']
    c.journal('restored-services-started', previous_sha='a' * 40, candidate_sha='b' * 40,
              run_id='run', operation_id='c' * 64, previous_running=['hermes'],
              rollback_point=str(tmp_path / 'missing'))
    with patch.object(r, 'run', return_value='') as execute, patch.object(c, 'rollback_point') as replay:
        c.recover_point(tmp_path / 'missing', old)
    replay.assert_not_called()
    command = execute.call_args.args[0]
    assert '--no-build' in command and command[-1] == 'hermes'
    assert execute.call_args.kwargs['env']['KIT_IMAGE_TAG'] == old.image_tag


def test_restore_completion_failure_running_record_recovers_with_no_containers(tmp_path, capsys):
    # A failed completion write leaves running intent after the fencing handler.
    r.atomic_json(c.STATE / 'service-op.json', {
        'protocol': 1, 'operation': 'restore', 'phase': 'running', 'run_id': 'c' * 32,
        'kit_commit': r.kit_commit(), 'project': 'fixture', 'stage': None,
    })
    commit = r.kit_commit()
    with patch.object(r, 'run', return_value='') as execute, patch.object(r, 'restart_services') as restart, \
         patch.object(r, 'kit_commit', return_value=commit):
        assert c.recover_service_operation()
        assert not c.recover_service_operation()
    assert execute.call_count == 1  # Only list the generation: it is already fenced.
    restart.assert_not_called()
    assert json.loads((c.STATE / 'service-op.json').read_text())['phase'] == 'complete'
    assert 'Interrupted restore fenced' in capsys.readouterr().out


def test_identical_code_from_distinct_kit_commits_has_distinct_image_tags(tmp_path):
    previous, restored = tmp_path / 'previous', tmp_path / 'restored'
    previous.mkdir()
    (previous / 'compose.yaml').write_text('services: {}\n')
    files = {name: r.digest(path) for name, path in r.kit_files(previous, r.CODE).items()}
    r.atomic_json(previous / '.kit-provenance.json', {'kit_commit': 'a' * 40, 'files': files})
    shutil.copytree(previous, restored)
    assert r.kit_image_tag(previous) == r.kit_image_tag(restored)
    r.atomic_json(restored / '.kit-provenance.json', {'kit_commit': 'b' * 40, 'files': files})
    assert r.kit_image_tag(previous) != r.kit_image_tag(restored)


def test_previous_builds_are_tagged_from_actual_container_images_even_when_stopped():
    compose = r.Compose(KIT, 'fixture')
    def docker(args, **kwargs):
        if args[:2] == ['docker', 'inspect']:
            return 'sha256:' + ('a' if args[-1] == 'hermes-container' else 'b') * 64
        return ''
    with patch.object(compose, 'services', return_value=['hermes', 'sandbox', 'caddy']), \
         patch.object(compose, 'container', side_effect=lambda name: name + '-container'), \
         patch.object(r, 'run', side_effect=docker) as execute:
        compose.preserve_build_images()
    assert [call.args[0] for call in execute.call_args_list] == [
        ['docker', 'inspect', '--format', '{{.Image}}', 'hermes-container'],
        ['docker', 'image', 'tag', 'sha256:' + 'a' * 64, 'software-factory-hermes:' + compose.image_tag],
        ['docker', 'inspect', '--format', '{{.Image}}', 'sandbox-container'],
        ['docker', 'image', 'tag', 'sha256:' + 'b' * 64, 'software-factory-sandbox:' + compose.image_tag],
    ]


@pytest.mark.parametrize('tagging_fails', [False, True])
def test_upgrade_preserves_previous_build_before_snapshot(tmp_path, tagging_fails):
    stack = Stack(tmp_path, paperclip=False)
    events = []
    def preserve():
        events.append('preserve')
        assert stack.running == set(stack.installed)
        if tagging_fails:
            raise r.RecoveryError('tag failed')
    def capture(*args, **kwargs):
        events.append('capture')
        raise r.RecoveryError('capture reached')
    with patch.object(r, 'Compose', return_value=stack), patch.object(r, 'kit_commit', return_value='a' * 40), \
         patch.object(c, 'required_space', return_value=0), patch.object(c, 'checkout', return_value=KIT), \
         patch.object(c, 'ROLLBACK_ROOT', tmp_path / 'points'), \
         patch.object(stack, 'preserve_build_images', side_effect=preserve), \
         patch.object(c, 'rollback_point', side_effect=capture), \
         pytest.raises(r.RecoveryError, match='tag failed' if tagging_fails else 'capture reached'):
        c.upgrade('b' * 40, 'preserve', 0)
    assert events == (['preserve'] if tagging_fails else ['preserve', 'capture'])
    assert (c.STATE / 'last-op.json').exists() is (not tagging_fails)
    assert stack.running == set(stack.installed)


def test_claude_auth_mount_and_wrapper():
    config = yaml.safe_load((KIT / 'compose.yaml').read_text())
    assert config['volumes']['claude_auth'] == {}
    mounts = {name: [mount for mount in service.get('volumes', []) if mount.startswith('claude_auth:')]
              for name, service in config['services'].items()}
    assert mounts.pop('paperclip') == ['claude_auth:/claude-auth']
    assert not any(mounts.values())
    assert './container/claude-subscription.sh:/usr/local/bin/claude-subscription:ro' in config['services']['paperclip']['volumes']


def test_claude_bundled_pin_consistency():
    wrapper = KIT / 'container/claude-subscription.sh'
    script = wrapper.read_text()
    version = re.search(r'^CLAUDE_CODE_VERSION=(\d+\.\d+\.\d+)$', script, re.M).group(1)
    assert f'Claude Code **{version}**' in (KIT / 'README.md').read_text()
    assert wrapper.stat().st_mode & 0o111 == 0o111
    auth = re.search(r'^CLAUDE_AUTH_DIR=(/[^\n]+)$', script, re.M).group(1)
    model = yaml.safe_load((KIT / 'compose.yaml').read_text())
    target = next(mount.split(':')[1] for mount in model['services']['paperclip']['volumes']
                  if mount.startswith('claude_auth:'))
    assert Path(target) in Path(auth).parents
    assert all('CLAUDE_CONFIG_DIR' not in service.get('environment', {}) for service in model['services'].values())
    entry = (KIT / 'container/paperclip-entrypoint.sh').read_text()
    assert 'install -d -m 0700 -o 1000 -g 1000 /claude-auth /claude-auth/.claude' in entry


def test_restore_override_keeps_claude_auth(tmp_path):
    root = tmp_path / 'kit'
    shutil.copytree(KIT, root)
    # Mirror backup-restore.restore's nocopy override, including all services.
    mounts = {service: [] for service in ('postgres', *r.SERVICES)}
    for name, (service, destination) in {**r.VOLUMES, 'hermes': ('hermes', '/opt/data'),
            'sandbox': ('sandbox', '/workspace'), 'postgres': ('postgres', '/var/lib/postgresql/data')}.items():
        mounts[service].append(dict(type='volume', source=name, target=destination, volume={'nocopy': True}))
    mounts['paperclip'].append(dict(type='volume', source='public_ca', target='/caddy-ca',
                                   read_only=True, volume={'nocopy': True}))
    override = root / 'restore-volumes.json'
    override.write_text(json.dumps({'services': {service: {'volumes': volumes} for service, volumes in mounts.items()}}))
    env = {name: value for name, value in os.environ.items() if not name.startswith('COMPOSE_')}
    result = subprocess.run(['docker', 'compose', '--profile', '*', '-f', 'compose.yaml', '-f', str(override),
                             'config', '--format', 'json'], cwd=root, env=env, text=True, capture_output=True, check=True)
    model = json.loads(result.stdout)
    auth = [mount for mount in model['services']['paperclip']['volumes'] if mount['target'] == '/claude-auth']
    assert len(auth) == 1 and auth[0]['source'] == 'claude_auth' and auth[0]['type'] == 'volume'


def test_rollback_capture_excludes_claude_auth(tmp_path):
    # Exercise real volume_map, never Stack's patched inventory.
    logicals = ('postgres', 'paperclip', 'hermes', 'sandbox', 'sandbox_hostkeys',
                'caddy_data', 'caddy_config', 'public_ca', 'claude_auth')
    model = MagicMock(name='compose')
    model.name = 'fixture'
    model.return_value = json.dumps({'volumes': {name: {'name': 'fixture_' + name} for name in logicals}})
    inspected = []
    for name in logicals:
        (tmp_path / name).mkdir()
    def docker(args, **kwargs):
        if args[1:3] == ['volume', 'ls']:
            return '\n'.join('fixture_' + name for name in logicals)
        name = args[-1].removeprefix('fixture_')
        inspected.append(name)
        return json.dumps([dict(Name='fixture_' + name, Mountpoint=str(tmp_path / name), CreatedAt='generation',
            Labels={'com.docker.compose.project': 'fixture', 'com.docker.compose.volume': name})])
    with patch.object(r, 'run', side_effect=docker):
        captured = c.volume_map(model)
        assert set(captured) == set(logicals) - {'claude_auth'}
        assert 'claude_auth' not in inspected
        assert c.volume_map(model, captured) == captured
        # Existing exact physical-identity verification still applies to captures.
        (tmp_path / 'paperclip').rename(tmp_path / 'old-paperclip')
        (tmp_path / 'paperclip').mkdir()
        with pytest.raises(r.RecoveryError, match='inventory changed'):
            c.volume_map(model, captured)


# Issue 83 P-E: sfctl complete-upgrade ends a healthy, handed-off upgrade.
HANDOFF = dict(previous_sha='a' * 40, candidate_sha='b' * 40, rollback_point='/data/rollback/run-1',
               run_id='run-1', previous_running=['postgres', 'paperclip', 'caddy'], operation_id='c' * 64)


def complete_command(sha='b' * 40, operation_id='c' * 64, *, healthy=True, commit='b' * 40, modified=False,
                     locked=None, slices=None):
    lock = locked if locked is not None else __import__('contextlib').nullcontext
    with patch.object(sys, 'argv', ['sfctl', 'complete-upgrade', sha, '--operation-id', operation_id]), \
         patch.object(r, 'locked', lock), patch.object(r.signal, 'signal'), \
         patch.object(r, 'kit_commit', return_value=commit), patch.object(r, 'kit_modified', return_value=modified), \
         patch.object(c, 'install_slices', slices or MagicMock()), patch.object(c, 'health', return_value=healthy) as health:
        return c.main(), health


def test_complete_upgrade_keeps_operation_fields_and_reruns_as_no_op(capsys):
    c.journal('healthy-awaiting-handoff', **HANDOFF)
    status, health = complete_command()
    assert status == 0
    health.assert_called_once_with()
    record = json.loads((c.STATE / 'last-op.json').read_text())
    assert record['phase'] == 'complete' and record['operation'] == 'upgrade' and record['protocol'] == 1
    assert {key: record[key] for key in HANDOFF} == HANDOFF
    assert record['completed_at'] == NOW.isoformat()
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [{'journal': 'complete'}]
    before = (c.STATE / 'last-op.json').read_bytes()
    status, health = complete_command(healthy=False, commit='unknown')
    assert status == 0
    health.assert_not_called()
    assert (c.STATE / 'last-op.json').read_bytes() == before
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [{'journal': 'complete'}]


def upgrade_point(root, name, age, **changes):
    # A point as an upgrade writes it; HANDOFF is the upgrade being completed.
    point = root / name
    root.mkdir(mode=0o700, exist_ok=True)
    point.mkdir(mode=0o700)
    (point / 'database.dump').write_text('retained')
    (point / 'home.tar').write_text('retained')
    operation = {**HANDOFF, 'rollback_point': str(point), 'run_id': name}
    if name != HANDOFF['run_id']:
        operation['operation_id'] = r.hashlib.sha256(name.encode()).hexdigest()
    record = {'protocol': 1, 'kit_commit': 'a' * 40, 'image_pins': {}, 'running': HANDOFF['previous_running'],
              'project': 'paperclip-hermes', 'images': {}, 'volumes': {'home': {}},
              'files': {'database.dump': 'd' * 64, 'home.tar': 'e' * 64}, 'operation': operation}
    r.atomic_json(point / 'rollback.json', {**record, **changes})
    os.utime(point / 'rollback.json', (1_800_000_000 - age, 1_800_000_000 - age))
    return point


def handoff_at(root):
    c.journal('healthy-awaiting-handoff', **{**HANDOFF, 'rollback_point': str(root / 'run-1')})


def test_complete_upgrade_prunes_older_upgrade_points(tmp_path, capsys):
    root = tmp_path / 'rollback'
    for name, age in (('run-0', 200), ('rolled-back-run', 100), ('run-1', 0)):
        upgrade_point(root, name, age)
    with patch.object(c, 'ROLLBACK_ROOT', root):
        handoff_at(root)
        assert complete_command()[0] == 0
        assert {path.name for path in root.iterdir()} == {'run-1'}
        assert (root / 'run-1/database.dump').read_text() == 'retained'
        captured = capsys.readouterr()
        assert captured.out.splitlines() == ['{"journal":"complete"}']
        assert 'Removed older rollback point run-0' in captured.err and 'Kept' not in captured.err
        # A rerun of the completed command prunes too.
        upgrade_point(root, 'left-over', 100)
        assert complete_command()[0] == 0
        assert {path.name for path in root.iterdir()} == {'run-1'}


def test_complete_upgrade_keeps_every_point_it_cannot_prove_superseded(tmp_path, capsys):
    root, outside = tmp_path / 'rollback', tmp_path / 'outside'
    upgrade_point(root, 'run-1', 0)
    operation = {**HANDOFF, 'operation_id': 'f' * 64}
    upgrade_point(root, 'manual', 100, operation=None)
    upgrade_point(root, 'newer', -100)
    upgrade_point(root, 'same-age', 0)
    upgrade_point(root, 'other-project', 100, project='drill')
    upgrade_point(root, 'other-protocol', 100, protocol=2)
    upgrade_point(root, 'renamed', 100, operation={**operation, 'run_id': 'original'})
    upgrade_point(root, 'same-operation', 100, operation={**HANDOFF, 'run_id': 'same-operation'})
    upgrade_point(root, 'no-operation-id', 100, operation={**HANDOFF, 'run_id': 'no-operation-id', 'operation_id': None})
    upgrade_point(root, 'other-commit', 100, kit_commit='d' * 40)
    upgrade_point(root, 'other-inventory', 100, running=['postgres'])
    upgrade_point(root, 'operation-is-text', 100, operation='upgrade')
    upgrade_point(root, 'no-manifest', 100).joinpath('rollback.json').unlink()
    for name, text in (('empty', ''), ('not-json', '{'), ('a-list', '[]'), ('too-deep', '[' * 100_000)):
        (upgrade_point(root, name, 100) / 'rollback.json').write_text(text)
    linked = upgrade_point(root, 'linked-manifest', 100) / 'rollback.json'
    linked.rename(tmp_path / 'manifest')
    linked.symlink_to(tmp_path / 'manifest')
    upgrade_point(root, 'open-to-others', 100).chmod(0o755)
    os.chown(upgrade_point(root, 'other-owner', 100), 10000, 10000)
    (root / 'link').symlink_to(upgrade_point(outside, 'link', 100))
    (root / 'note.txt').write_text('operator note')
    before = {str(path) for path in (*root.rglob('*'), *outside.rglob('*'))}
    with patch.object(c, 'ROLLBACK_ROOT', root):
        handoff_at(root)
        assert complete_command()[0] == 0
    assert {str(path) for path in (*root.rglob('*'), *outside.rglob('*'))} == before
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ['{"journal":"complete"}']
    assert 'Removed' not in captured.err and 'ops-alert' not in captured.err
    assert f'Kept {len(list(root.iterdir())) - 1} other entries' in captured.err


@pytest.mark.parametrize('case', ['missing', 'elsewhere', 'link', 'no manifest', 'another operation'])
def test_complete_upgrade_prunes_nothing_without_its_own_valid_point(tmp_path, capsys, case):
    root = tmp_path / 'rollback'
    older = upgrade_point(root, 'run-0', 100)
    point = root / 'run-1'
    if case == 'elsewhere':
        point = upgrade_point(tmp_path / 'elsewhere', 'run-1', 0)
    elif case == 'link':
        point.symlink_to(upgrade_point(tmp_path / 'elsewhere', 'run-1', 0))
    elif case == 'no manifest':
        (upgrade_point(root, 'run-1', 0) / 'rollback.json').unlink()
    elif case == 'another operation':
        upgrade_point(root, 'run-1', 0, operation={**HANDOFF, 'operation_id': 'f' * 64})
    with patch.object(c, 'ROLLBACK_ROOT', root):
        c.journal('healthy-awaiting-handoff', **{**HANDOFF, 'rollback_point': str(point)})
        assert complete_command()[0] == 0
    assert (older / 'database.dump').exists()
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ['{"journal":"complete"}']
    assert 'Warning: older rollback points were not pruned' in captured.err and 'ops-alert' not in captured.err
    assert json.loads((c.STATE / 'last-op.json').read_text())['phase'] == 'complete'


@pytest.mark.parametrize('stuck', ['database.dump', 'home.tar'])
def test_complete_upgrade_survives_and_retries_a_failed_deletion(tmp_path, capsys, stuck):
    root = tmp_path / 'rollback'
    older = upgrade_point(root, 'run-0', 100)
    upgrade_point(root, 'run-1', 0)
    unlink, scandir = os.unlink, os.scandir

    def busy(path, *args, **kwargs):
        if Path(path).name == stuck:
            raise OSError('busy')
        return unlink(path, *args, **kwargs)

    @contextmanager
    def manifest_first(path):
        # The worst directory order: a plain rmtree would delete the manifest before the stuck file.
        with scandir(path) as entries:
            yield iter(sorted(entries, key=lambda entry: entry.name != 'rollback.json'))
    with patch.object(c, 'ROLLBACK_ROOT', root):
        handoff_at(root)
        with patch.object(os, 'unlink', busy), patch.object(os, 'scandir', manifest_first):
            assert complete_command()[0] == 0
        assert (older / 'rollback.json').exists() and (older / stuck).exists()
        captured = capsys.readouterr()
        assert captured.out.splitlines() == ['{"journal":"complete"}']
        assert 'Warning: older rollback points were not pruned: OSError' in captured.err
        # ph-deploy turns an ops-alert line into a rollback-failed issue.
        assert 'ops-alert' not in captured.err
        assert json.loads((c.STATE / 'last-op.json').read_text())['phase'] == 'complete'
        assert complete_command()[0] == 0
        assert {path.name for path in root.iterdir()} == {'run-1'}


def test_complete_upgrade_refusal_prunes_nothing(tmp_path):
    root = tmp_path / 'rollback'
    older = upgrade_point(root, 'run-0', 100)
    upgrade_point(root, 'run-1', 0)
    with patch.object(c, 'ROLLBACK_ROOT', root):
        handoff_at(root)
        with pytest.raises(r.RecoveryError):
            complete_command(healthy=False)
    assert (older / 'database.dump').exists()


def test_complete_upgrade_keeps_health_output_off_stdout(capsys):
    c.journal('healthy-awaiting-handoff', **HANDOFF)
    with patch.object(sys, 'argv', ['sfctl', 'complete-upgrade', 'b' * 40, '--operation-id', 'c' * 64]), \
         patch.object(r, 'locked', __import__('contextlib').nullcontext), patch.object(r.signal, 'signal'), \
         patch.object(r, 'kit_commit', return_value='b' * 40), patch.object(c, 'install_slices'), \
         patch.object(c, 'health', side_effect=lambda: print('{"healthy":true}') or True):
        assert c.main() == 0
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ['{"journal":"complete"}']
    assert '{"healthy":true}' in captured.err


@pytest.mark.parametrize('case', ['sha', 'operation', 'installing', 'rollback-failed', 'rolled-back', 'backup',
                                  'restore', 'unhealthy', 'other-commit', 'unknown-commit', 'modified',
                                  'modified-unknown', 'service-op', 'missing', 'complete-other', 'uppercase',
                                  'short-operation'])
def test_complete_upgrade_refusals_leave_journal_unchanged(case):
    arguments, options = {}, {}
    if case in ('installing', 'rollback-failed', 'rolled-back'):
        c.journal(case, **HANDOFF)
    elif case in ('backup', 'restore'):
        r.atomic_json(c.STATE / 'last-op.json', {'protocol': 1, 'operation': case, 'phase': 'complete',
                                                 'started_at': NOW.isoformat()})
    elif case == 'complete-other':
        c.journal('complete', **{**HANDOFF, 'operation_id': 'd' * 64})
    elif case != 'missing':
        c.journal('healthy-awaiting-handoff', **HANDOFF)
    if case == 'sha':
        arguments['sha'] = 'd' * 40
    elif case == 'operation':
        arguments['operation_id'] = 'e' * 64
    elif case == 'uppercase':
        arguments['sha'] = 'B' * 40
    elif case == 'short-operation':
        arguments['operation_id'] = 'c' * 63
    elif case == 'unhealthy':
        options['healthy'] = False
    elif case == 'other-commit':
        options['commit'] = 'd' * 40
    elif case == 'unknown-commit':
        options['commit'] = 'unknown'
    elif case == 'modified':
        options['modified'] = True
    elif case == 'modified-unknown':
        options['modified'] = 'unknown'
    elif case == 'service-op':
        r.atomic_json(c.STATE / 'service-op.json', {'protocol': 1, 'operation': 'backup', 'phase': 'running'})
    path = c.STATE / 'last-op.json'
    before = path.read_bytes() if path.exists() else None
    with pytest.raises(r.RecoveryError):
        complete_command(**arguments, **options)
    assert (path.read_bytes() if path.exists() else None) == before


def test_complete_upgrade_refuses_before_health_unless_identity_matches():
    for arguments in ({'sha': 'd' * 40}, {'operation_id': 'e' * 64}, {'commit': 'd' * 40}, {'modified': True}):
        c.journal('healthy-awaiting-handoff', **HANDOFF)
        with patch.object(c, 'health') as health, pytest.raises(r.RecoveryError):
            with patch.object(sys, 'argv', ['sfctl', 'complete-upgrade', arguments.get('sha', 'b' * 40),
                                            '--operation-id', arguments.get('operation_id', 'c' * 64)]), \
                 patch.object(r, 'locked', __import__('contextlib').nullcontext), patch.object(r.signal, 'signal'), \
                 patch.object(r, 'kit_commit', return_value=arguments.get('commit', 'b' * 40)), \
                 patch.object(r, 'kit_modified', return_value=arguments.get('modified', False)):
                c.main()
        health.assert_not_called()


@pytest.mark.parametrize('command', [['complete-upgrade', 'b' * 40, '--operation-id', 'c' * 64],
                                     ['join-receipt', '--policy-sha256', 'a' * 64, '--applied-policy-sha256',
                                      'a' * 64, '--run-id', 'run-1']])
def test_sfctl_completion_and_receipt_run_under_the_operation_lock(command):
    lock = MagicMock()
    entered = []
    target = 'complete_upgrade' if command[0] == 'complete-upgrade' else 'join_receipt'
    with patch.object(sys, 'argv', ['sfctl', *command]), patch.object(r, 'locked', lock), \
         patch.object(r.signal, 'signal'), \
         patch.object(c, target, side_effect=lambda *args: entered.append(lock.return_value.__enter__.called)):
        assert c.main() == 0
    assert entered == [True]
    assert lock.return_value.__exit__.called


def test_completed_upgrade_unblocks_upgrade_backup_and_startup(tmp_path):
    c.journal('healthy-awaiting-handoff', **HANDOFF)
    complete_command()

    class PastGuard(Exception):
        pass

    with patch.object(c, 'ROLLBACK_ROOT', tmp_path / 'points'), patch.object(r, 'Compose', side_effect=PastGuard):
        with pytest.raises(PastGuard):
            c.upgrade('d' * 40, 'run-2', 0)
    r.require_resolved_upgrade()
    c.require_resolved_upgrade_for_startup()
    with pytest.raises(r.RecoveryError, match='unresolved upgrade'):
        c.read_operation()


class ServeCli:
    """r.run for 'tailscale serve' of version 1.104.7; every other command prints nothing.

    https is 'on', or what happens while HTTPS certificates are off in the tailnet: 'wait' for them without a limit, print
    a 'link' and end with exit 0, or 'refuse'. Tailscale's control server chooses.
    https://github.com/tailscale/tailscale/blob/v1.104.7/cmd/tailscale/cli/serve_legacy.go (enableFeatureInteractive)
    """

    def __init__(self, https='on'):
        self.https, self.config, self.served = https, {}, []

    def __call__(self, args, **kwargs):
        limited = args[0] == 'timeout'
        if limited:
            args = args[args.index('tailscale'):]
        if args[:2] != ['tailscale', 'serve']:
            return ''
        if args[2:] == ['status', '--json']:
            return json.dumps(self.config)
        assert args[2] == '--bg'
        if self.https == 'wait':
            assert limited, 'tailscale serve waits without a limit'
            raise r.RecoveryError('Command failed: timeout (exit 124)')
        if self.https == 'refuse':
            raise r.RecoveryError('Command failed: tailscale (exit 1)')
        if self.https == 'link':
            return '\nServe is not enabled on your tailnet.\nTo enable, visit:\n'
        self.served.append(args[3:])
        port = args[3].removeprefix('--https=')
        self.config.setdefault('TCP', {})[port] = {'HTTPS': True}
        self.config.setdefault('Web', {})['demo.example.ts.net:' + port] = {'Handlers': {'/': {'Proxy': args[4]}}}
        return ''


# Issue 83 P-F: sfctl join-receipt issues the single-use join-tailnet receipt.
def receipt_command(policy='a' * 64, applied='a' * 64, run_id='run-1'):
    argv = ['sfctl', 'join-receipt', '--policy-sha256', policy, '--applied-policy-sha256', applied]
    if run_id is not None:
        argv += ['--run-id', run_id]
    with patch.object(sys, 'argv', argv), patch.object(r, 'locked', __import__('contextlib').nullcontext), \
         patch.object(r.signal, 'signal'):
        return c.main()


def test_join_receipt_round_trip_through_join_tailnet(capsys):
    policy = secrets.token_hex(32)
    assert receipt_command(policy, policy, 'run-77-1') == 0
    path = r.LOCK_DIR / 'join-policy.json'
    lines = capsys.readouterr().out.splitlines()
    assert [json.loads(line) for line in lines] == [{'path': str(path), 'policy_sha256': policy}]
    info = path.stat()
    assert info.st_uid == 0 and info.st_mode & 0o777 == 0o600
    record = json.loads(path.read_text())
    assert record == {'protocol': 1, 'mode': 'enforcing', 'passed': True, 'applied': True, 'reviewed': True,
                      'policy_sha256': policy, 'applied_policy_sha256': policy, 'run_id': 'run-77-1',
                      'issued_at': NOW.isoformat()}
    assert sorted(item.name for item in r.LOCK_DIR.iterdir()) == ['join-policy.json']
    stack = MagicMock(profiles=['--profile', 'paperclip'])
    with patch.object(c, 'decrypt_input', return_value=secrets.token_hex(32)), patch.object(r, 'run') as run, \
         patch.object(r, 'Compose', return_value=stack):
        run.side_effect = ServeCli()
        c.join_tailnet(path)
    assert run.call_args_list[0].args[0][:2] == ['tailscale', 'up']
    assert not path.exists()


def test_join_receipt_replaces_atomically():
    assert receipt_command('a' * 64, 'a' * 64, 'run-1') == 0
    assert receipt_command('b' * 64, 'b' * 64, 'run-2') == 0
    record = json.loads((r.LOCK_DIR / 'join-policy.json').read_text())
    assert record['policy_sha256'] == 'b' * 64 and record['run_id'] == 'run-2'
    assert sorted(item.name for item in r.LOCK_DIR.iterdir()) == ['join-policy.json']


@pytest.mark.parametrize('policy,applied,run_id', [
    ('A' * 64, 'A' * 64, 'run-1'), ('g' * 64, 'g' * 64, 'run-1'), ('a' * 63, 'a' * 63, 'run-1'),
    ('a' * 64, 'b' * 64, 'run-1'), ('a' * 64, 'a' * 64, None), ('a' * 64, 'a' * 64, 'a b'),
    ('a' * 64, 'a' * 64, ''), ('a' * 64, 'a' * 64, 'x' * 256), ('a' * 64 + '\n', 'a' * 64 + '\n', 'run-1')])
def test_join_receipt_refusals_write_nothing_and_keep_existing(policy, applied, run_id, capsys):
    path = r.LOCK_DIR / 'join-policy.json'
    with pytest.raises((r.RecoveryError, SystemExit)):
        receipt_command(policy, applied, run_id)
    assert not r.LOCK_DIR.exists() or not any(r.LOCK_DIR.iterdir())
    assert receipt_command() == 0
    existing = path.read_bytes()
    capsys.readouterr()
    with pytest.raises((r.RecoveryError, SystemExit)):
        receipt_command(policy, applied, run_id)
    assert path.read_bytes() == existing
    assert sorted(item.name for item in r.LOCK_DIR.iterdir()) == ['join-policy.json']
    assert capsys.readouterr().out == ''


def test_join_receipt_unequal_hashes_are_named():
    with pytest.raises(r.RecoveryError, match='applied policy does not match the linted policy'):
        receipt_command('a' * 64, 'b' * 64)


def test_join_tailnet_consumes_receipt_only_after_successful_join():
    receipt_command()
    path = r.LOCK_DIR / 'join-policy.json'
    stack = MagicMock(profiles=['--profile', 'hermes'])

    marker = c.STATE / 'join-started.json'
    assert not marker.exists()

    def failing(args, **kwargs):
        if args[:2] == ['tailscale', 'up']:
            # Issue 133: durable before the join, so a join that fails or is cut off still counts as started.
            assert json.loads(marker.read_text())['protocol'] == 1
            raise r.RecoveryError('tailscale up failed')
        return ''

    with patch.object(c, 'decrypt_input', return_value=secrets.token_hex(32)), \
         patch.object(r, 'run', side_effect=failing), patch.object(r, 'Compose', return_value=stack), \
         pytest.raises(r.RecoveryError, match='tailscale up failed'):
        c.join_tailnet(path)
    assert path.exists() and marker.exists()
    with patch.object(c, 'decrypt_input', return_value=secrets.token_hex(32)), \
         patch.object(r, 'run', side_effect=ServeCli()) as run, patch.object(r, 'Compose', return_value=stack):
        c.join_tailnet(path)
    assert [call.args[0][:2] for call in run.call_args_list] == [
        ['tailscale', 'up'], ['timeout', '--kill-after=5'], ['tailscale', 'serve'], ['tailscale', 'status']]
    assert not path.exists()
    with patch.object(c, 'decrypt_input') as decrypt, pytest.raises(r.RecoveryError):
        c.join_tailnet(path)
    decrypt.assert_not_called()


def test_join_works_on_a_prepared_host_without_compose_settings(tmp_path):
    # bootstrap.sh --prepare-only leaves only the mount marker in .secrets, so no Compose command can run.
    receipt_command()
    kit = tmp_path / 'kit'
    shutil.copytree(KIT, kit, ignore=shutil.ignore_patterns('.secrets'))
    (kit / '.secrets').mkdir(mode=0o700)
    (kit / '.secrets/bootstrap-mount').write_text('/data')

    cli = ServeCli()

    def execute(args, **kwargs):
        if args[0] == 'docker':
            raise r.RecoveryError('Command failed: docker (exit 1)')
        return cli(args)

    with patch.object(c, 'KIT', kit), patch.object(c, 'decrypt_input', return_value=secrets.token_hex(32)), \
         patch.object(r, 'run', side_effect=execute):
        c.join_tailnet(r.LOCK_DIR / 'join-policy.json')
    assert cli.served == [['--https=443', 'http://127.0.0.1:3100'], ['--https=9443', 'http://127.0.0.1:9119']]


@pytest.mark.parametrize('https', ['wait', 'link', 'refuse'])
def test_join_names_the_cause_when_https_certificates_are_off(https):
    receipt_command()
    path = r.LOCK_DIR / 'join-policy.json'
    stack = MagicMock(profiles=['--profile', 'paperclip', '--profile', 'hermes'])
    cli = ServeCli(https)
    with patch.object(c, 'decrypt_input', return_value=secrets.token_hex(32)), \
         patch.object(r, 'run', side_effect=cli), patch.object(r, 'Compose', return_value=stack), \
         pytest.raises(r.RecoveryError, match='HTTPS certificates are on'):
        c.join_tailnet(path)
    # The host has joined, so the next run stores the routes with configure-install. The receipt stays until then.
    assert path.exists() and cli.config == {}


@pytest.mark.parametrize('answer', ['', 'not json', '[]', '{"TCP":[]}', '{"Web":{"demo.example.ts.net:443":[]}}'])
def test_unusable_serve_status_never_counts_as_a_saved_route(answer):
    with patch.object(r, 'run', side_effect=lambda args, **kwargs: answer if args[0] == 'tailscale' else ''), \
         pytest.raises(r.RecoveryError, match='did not save the HTTPS routes'):
        c.serve_routes(['--profile', 'paperclip'])


def test_a_route_for_another_app_or_target_does_not_count():
    cli = ServeCli()
    cli(['tailscale', 'serve', '--bg', '--https=443', 'http://127.0.0.1:3100'])
    with patch.object(r, 'run', side_effect=cli):
        assert c.routes_saved(['paperclip']) and c.routes_saved(['paperclip'], 'demo.example.ts.net')
        assert not c.routes_saved(['paperclip'], 'other.example.ts.net')
        assert not c.routes_saved(['paperclip', 'hermes'])
        cli(['tailscale', 'serve', '--bg', '--https=443', 'http://127.0.0.1:9999'])
        assert not c.routes_saved(['paperclip'])


def test_join_refuses_a_bad_app_selection_before_it_joins(tmp_path):
    receipt_command()
    path = r.LOCK_DIR / 'join-policy.json'
    with patch.object(c, 'KIT', tmp_path), patch.object(c, 'decrypt_input', return_value=secrets.token_hex(32)), \
         patch.object(r, 'run', return_value='') as run:
        c.update_settings(COMPOSE_PROFILES='paperclip,other')
        with pytest.raises(r.RecoveryError, match='Select paperclip, hermes or both'):
            c.join_tailnet(path)
    assert not any(call.args[0][0] == 'tailscale' for call in run.call_args_list)
    assert path.exists() and not (c.STATE / 'join-started.json').exists()


# Issue 83 P-U: after a successful join the host reports its tailnet node, best effort.
def join_with_status(status, capsys):
    receipt_command()
    path = r.LOCK_DIR / 'join-policy.json'
    capsys.readouterr()
    stack = MagicMock(profiles=['--profile', 'paperclip'])
    cli = ServeCli()

    def fake(args, **kwargs):
        if args[:2] == ['tailscale', 'status']:
            assert args == ['tailscale', 'status', '--json']
            if isinstance(status, Exception):
                raise status
            return status
        return cli(args)

    with patch.object(c, 'decrypt_input', return_value=secrets.token_hex(32)), \
         patch.object(r, 'run', side_effect=fake) as run, patch.object(r, 'Compose', return_value=stack):
        c.join_tailnet(path)
    assert [call.args[0][:2] for call in run.call_args_list][-1] == ['tailscale', 'status']
    assert not path.exists()
    return capsys.readouterr().out


def test_join_tailnet_prints_the_node_line(capsys):
    status = json.dumps({'Self': {'ID': 'nExample1CNTRL', 'DNSName': 'example.example.ts.net.', 'HostName': 'example'}})
    out = join_with_status(status, capsys)
    assert [json.loads(line) for line in out.splitlines()] == [
        {'tailnet_node_id': 'nExample1CNTRL', 'dns_name': 'example.example.ts.net'}]


def test_tailnet_node_command_only_reads_the_status(capsys):
    status = json.dumps({'Self': {'ID': 'nExample1CNTRL', 'DNSName': 'example.example.ts.net.'}})
    with patch.object(sys, 'argv', ['sfctl', 'tailnet-node']), patch.object(r.signal, 'signal'), \
         patch.object(r, 'locked', __import__('contextlib').nullcontext), patch.object(r, 'run', return_value=status) as run:
        assert c.main() == 0
    assert [call.args[0] for call in run.call_args_list] == [['tailscale', 'status', '--json']]
    assert json.loads(capsys.readouterr().out) == {'tailnet_node_id': 'nExample1CNTRL', 'dns_name': 'example.example.ts.net'}


@pytest.mark.parametrize('status', [
    r.RecoveryError('Command failed: tailscale (exit 1)'), '', 'not json', '[]', json.dumps({}),
    json.dumps({'Self': None}), json.dumps({'Self': {'DNSName': 'example.example.ts.net.'}}),
    json.dumps({'Self': {'ID': '../x', 'DNSName': 'example.example.ts.net.'}}),
    json.dumps({'Self': {'ID': 7, 'DNSName': 'example.example.ts.net.'}}),
    json.dumps({'Self': {'ID': 'n' * 65, 'DNSName': 'example.example.ts.net.'}}),
    json.dumps({'Self': {'ID': 'nExample1CNTRL'}}),
    json.dumps({'Self': {'ID': 'nExample1CNTRL', 'DNSName': 'Example.example.ts.net.'}}),
    json.dumps({'Self': {'ID': 'nExample1CNTRL', 'DNSName': 'example.example.com.'}}),
    json.dumps({'Self': {'ID': 'nExample1CNTRL', 'DNSName': 'example.ts.net'}})])
def test_join_tailnet_node_line_is_best_effort(status, capsys):
    assert join_with_status(status, capsys) == ''


def abort_restore(tmp_path):
    with patch.object(sys, 'argv', ['sfctl', 'restore-abort']), patch.object(r, 'locked', __import__('contextlib').nullcontext), \
         patch.object(r.signal, 'signal'), patch.object(r, 'LOCK_DIR', tmp_path / 'run'), \
         patch.object(r, 'STAGED_DIR', tmp_path / 'staged'):
        return c.main()


def test_restore_abort_removes_the_key_and_staged_archives(tmp_path, capsys):
    for name in ('run', 'staged'):
        (tmp_path / name).mkdir(mode=0o700)
    (tmp_path / 'run/restore.key').write_text('identity')
    (tmp_path / 'run/op.lock').write_text('')
    (tmp_path / 'staged/demo-1-1.tar.age').write_text('archive')
    for _ in range(2):  # safe to repeat
        assert abort_restore(tmp_path) == 0
        assert {path.name for path in (tmp_path / 'run').iterdir()} == {'op.lock'}
        assert not any((tmp_path / 'staged').iterdir())
    assert capsys.readouterr().out.splitlines() == ['{"restore":"discarded"}'] * 2


def test_restore_abort_after_a_killed_restore_and_with_an_unexpected_entry(tmp_path):
    for name in ('run', 'staged'):
        (tmp_path / name).mkdir(mode=0o700)
    (tmp_path / 'run/restore.key').write_text('identity')
    (tmp_path / 'staged/demo-1-1.tar.age').write_text('archive')
    record = {'protocol': 1, 'operation': 'restore', 'phase': 'running', 'installed_kit': str(c.KIT.resolve())}
    r.atomic_json(c.STATE / 'service-op.json', record)
    # The lock proves that no restore uses them; an interrupted one is abandoned, so it never needs them again.
    with patch.object(r, 'remove_activation_copies') as copies:
        assert abort_restore(tmp_path) == 0
    copies.assert_not_called()  # recovery still needs the previous secrets
    assert not (tmp_path / 'run/restore.key').exists() and not any((tmp_path / 'staged').iterdir())
    assert json.loads((c.STATE / 'service-op.json').read_text()) == record
    (tmp_path / 'staged/directory').mkdir()
    with pytest.raises(r.RecoveryError, match='Unexpected entry'):
        abort_restore(tmp_path)


def test_activate_secrets_replaces_only_the_kit_secrets(tmp_path):
    kit, target = tmp_path / 'kit', tmp_path / 'target'
    for root, value in ((kit, 'prepared'), (target, 'restored')):
        (root / '.secrets').mkdir(parents=True, mode=0o700)
        for name, mode in (('compose.env', 0o600), ('postgres-password', 0o600), ('sandbox_ed25519.pub', 0o644)):
            (root / '.secrets' / name).write_text(value)
            (root / '.secrets' / name).chmod(mode)
    (kit / '.secrets/bootstrap-mount').write_text('/data')
    (kit / '.secrets/bootstrap-mount').chmod(0o600)
    (kit / 'compose.yaml').write_text('code')
    restoring = SimpleNamespace(name='fixture', files=['-f', 'compose.yaml', '-f', '/stage/override.json'])
    with patch.object(r, 'KIT', kit), patch.object(r, 'validate_config') as validate, patch.object(r, 'Compose') as compose:
        live = r.activate_secrets(target, restoring)
    validate.assert_called_once_with(kit)
    compose.assert_called_once_with(kit, 'fixture')
    assert live is compose.return_value and live.files == restoring.files
    assert {path.name: (path.read_text(), path.stat().st_mode & 0o777) for path in (kit / '.secrets').iterdir()} == {
        'bootstrap-mount': ('/data', 0o600),
        'compose.env': ('restored', 0o600), 'postgres-password': ('restored', 0o600), 'sandbox_ed25519.pub': ('restored', 0o644)}
    assert (kit / '.secrets').stat().st_mode & 0o777 == 0o700
    # The previous set stays until the restore is complete.
    assert (kit / '.secrets-previous/postgres-password').read_text() == 'prepared'
    assert (kit / 'compose.yaml').read_text() == 'code'
    (target / '.secrets/link').symlink_to(tmp_path / 'elsewhere')
    with patch.object(r, 'KIT', kit), pytest.raises(r.RecoveryError, match='unexpected entry'):
        r.activate_secrets(target, restoring)


def interrupted_activation(tmp_path):
    """A kit, a populated target and the running journal of an activated restore whose import is done."""
    kit, target = tmp_path / 'kit', tmp_path / 'target'
    for root, value in ((kit, 'prepared'), (target, 'restored')):
        (root / '.secrets').mkdir(parents=True, mode=0o700)
        root.chmod(0o700)
        for name in ('compose.env', 'postgres-password'):
            (root / '.secrets' / name).write_text(value)
    r.atomic_json(r.STATE_DIR / 'last-op.json', {'protocol': 1, 'operation': 'restore', 'phase': 'running'})
    r.atomic_json(r.STATE_DIR / 'last-restore.json', {'protocol': 1})
    r.atomic_json(r.STATE_DIR / 'service-op.json', {
        'protocol': 1, 'operation': 'restore', 'phase': 'running', 'run_id': 'c' * 32, 'kit_commit': 'a' * 40,
        'project': r.PROJECT, 'stage': None, 'step': 'import', 'target': str(target), 'installed_kit': str(kit.resolve())})
    return kit, target


def secret_values(kit):
    return {path.name: path.read_text() for path in (kit / '.secrets').iterdir()}


def test_a_crash_at_any_point_of_the_switch_never_mixes_secrets_and_recover_reverses_it(tmp_path):
    prepared, restored = ({name: value for name in ('compose.env', 'postgres-password')} for value in ('prepared', 'restored'))
    seen = []
    for step in range(1, 100):
        root = tmp_path / str(step)
        kit, target = interrupted_activation(root)
        calls = []

        def counted(function):
            # The process dies just before its nth change to the disk; os._exit skips every handler, like SIGKILL.
            def call(*args, **kwargs):
                calls.append(1)
                if len(calls) == step:
                    os._exit(73)
                return function(*args, **kwargs)
            return call

        restoring = SimpleNamespace(name=r.PROJECT, files=[])
        child = os.fork()
        if child == 0:
            with patch.object(r, 'KIT', kit), patch.object(r, 'validate_config'), patch.object(r, 'Compose'), \
                 patch.object(r.os, 'rename', counted(os.rename)), patch.object(r.os, 'fsync', counted(os.fsync)), \
                 patch.object(r, 'write_private', counted(r.write_private)):
                r.activate_secrets(target, restoring)
            os._exit(0)
        died = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 73
        state = secret_values(kit) if (kit / '.secrets').exists() else None
        assert state in (None, prepared, restored), (step, state)
        seen.append(state)
        with patch.object(r, 'KIT', kit), patch.object(c, 'KIT', kit), patch.object(r, 'run', return_value=''), \
             patch.object(r, 'kit_commit', return_value='a' * 40):
            assert c.recover_service_operation()
            assert not c.recover_service_operation()
        assert secret_values(kit) == prepared
        assert [path.name for path in kit.iterdir()] == ['.secrets']
        assert target.exists() and not any(target.iterdir())
        assert not (r.STATE_DIR / 'last-restore.json').exists()
        assert json.loads((r.STATE_DIR / 'last-op.json').read_text())['phase'] == 'failed'
        if not died:
            break
    assert None in seen and prepared in seen and seen[-1] == restored


def test_reversing_the_switch_can_itself_be_interrupted(tmp_path):
    for step in (1, 2):
        kit, target = interrupted_activation(tmp_path / str(step))
        rename, calls = os.rename, []

        def dies(*args):
            calls.append(args)
            if len(calls) == step:
                raise OSError('power lost')
            return rename(*args)

        with patch.object(r, 'KIT', kit), patch.object(r, 'validate_config'), patch.object(r, 'Compose'):
            r.activate_secrets(target, SimpleNamespace(name=r.PROJECT, files=[]))
            with patch.object(r.os, 'rename', dies), pytest.raises(OSError):
                r.reverse_secrets()
            r.reverse_secrets()
        assert set(secret_values(kit).values()) == {'prepared'}
        assert [path.name for path in kit.iterdir()] == ['.secrets']


class ActivatedHost:
    """A prepared host under /root, on which the real main() restores. Docker, age and the archive's content are fakes
    whose state lives on disk, so it survives a killed run."""
    BLOB = 'backups/paperclip-hermes-20261130T100000Z-' + '1' * 32 + '.tar.age'
    VM = '/subscriptions/' + str(uuid.UUID(int=1)) + '/resourceGroups/rg-example/providers/Microsoft.Compute/virtualMachines/example'
    RECORD = {'completed_at': NOW.isoformat(), 'images': {'postgres': {}, 'paperclip': {}}, 'image_pins': ['pin'],
              'paperclip_schema': {'applied': [1]}}

    def __init__(self, root):
        self.root, self.kit, self.target, self.state = root, root / 'kit', root / 'restored', root / 'state'
        for path in (self.kit / '.secrets', root / 'work', root / 'docker', root / 'volume', root / 'staged'):
            path.mkdir(parents=True, mode=0o700)
        for name in ('compose.env', 'postgres-password'):
            (self.kit / '.secrets' / name).write_text('prepared')
        self.key = Path('/run') / ('wp3-test-' + secrets.token_hex(8))
        self.archive = root / 'staged/demo-1-1.tar.age'
        self.changes, self.die_at = 0, None

    def step(self, function):
        # die_at n: the process is killed just before its nth change to the disk or to Docker.
        def call(*args, **kwargs):
            self.changes += 1
            if self.changes == self.die_at:
                os._exit(73)
            return function(*args, **kwargs)
        return call

    def docker(self, name):
        path = self.root / 'docker' / name
        return name + '\n' if path.exists() else ''

    def run(self, args, **kwargs):
        args = [str(arg) for arg in args]
        if args[0] == 'age':
            kwargs['output'].write(b'bundle')
        if args[:2] == ['docker', 'container'] and args[2] == 'rm':
            (self.root / 'docker/container').unlink()
        if args[0] == 'docker' and args[2] == 'ls':
            return self.docker(args[1])
        if args[:3] == ['docker', 'volume', 'inspect']:
            return json.dumps([{'Name': name, 'CreatedAt': (self.root / 'docker' / name).read_text()} for name in args[3:]])
        return ''

    def compose(self, kit, name):
        def call(*args, **kwargs):
            if args[0] == 'create':
                for item in ('container', 'volume', 'network'):
                    (self.root / 'docker' / item).write_text('2026-11-30T10:00:00Z')
            if args[0] == 'up':
                assert (kit / '.secrets/postgres-password').read_text() == 'restored'
            return ''
        stack = MagicMock(side_effect=self.step(call))
        stack.kit, stack.name, stack.files = kit, name, []
        stack.services.return_value = ['postgres', 'paperclip']
        stack.mount.return_value = self.root / 'volume'
        stack.remove_containers.side_effect = lambda *args: (self.root / 'docker/container').unlink(missing_ok=True)
        return stack

    def unpack(self, bundle, stage):
        for name in r.PAYLOADS:
            (stage / name).write_text('plaintext')
        return self.RECORD

    def restore_config(self, archive, destination, *args):
        (destination / '.secrets').mkdir(mode=0o700)
        for name in ('compose.env', 'postgres-password'):
            r.write_private(destination / '.secrets' / name, b'restored', 0o600)

    def restore(self, activate=True):
        for path in (self.key, self.archive):
            path.write_text('one use')
            path.chmod(0o600)
        self.changes, umask = 0, os.umask(0o077)
        patches = dict(KIT=self.kit, STATE_DIR=self.state, STAGED_DIR=self.root / 'staged', run=self.step(self.run),
                       Compose=self.compose, unpack_bundle=self.unpack, restore_config=self.restore_config,
                       image_pins=lambda kit: self.RECORD['image_pins'], validate_config=lambda kit: None,
                       schema_state=lambda compose: self.RECORD['paperclip_schema'], kit_commit=lambda *args: 'a' * 40,
                       atomic_json=self.step(r.atomic_json), write_private=self.step(r.write_private),
                       empty_target=self.step(r.empty_target), remove_tree=self.step(r.remove_tree),
                       restored_settings=lambda text, hostname: text, drop_restore_evidence=self.step(r.drop_restore_evidence))
        argv = ['restore', '--fenced', '--staged', *(['--activate'] if activate else []), '--archive', str(self.archive), '--identity', str(self.key),
                '--target', str(self.target), '--work-dir', str(self.root / 'work'), '--backup-id', '1' * 32,
                '--blob', self.BLOB, '--vm-id', self.VM]
        try:
            with patch.multiple(r, **patches), patch.object(r.os, 'rename', self.step(os.rename)), \
                 patch.object(r.signal, 'signal'):
                r.main(argv)
        finally:
            os.umask(umask)

    def sfctl(self, command):
        with patch.multiple(r, KIT=self.kit, STATE_DIR=self.state, STAGED_DIR=self.root / 'staged', LOCK_DIR=self.root, run=self.run,
                            locked=contextlib.nullcontext), patch.object(c, 'STATE', self.state), \
             patch.object(sys, 'argv', ['sfctl', command]), patch.object(r.signal, 'signal'), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            assert c.main() == 0
        return json.loads(output.getvalue())

    def killed_restore(self, die_at):
        """True when the run was killed, False when it ended before its die_at-th change."""
        child = os.fork()
        if child == 0:
            self.die_at = die_at
            try:
                self.restore()
            finally:
                os._exit(0)
        return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 73

    def read(self, name):
        path = self.state / (name + '.json')
        return json.loads(path.read_text()) if path.exists() else {}

    def secrets(self):
        return {path.read_text() for path in (self.kit / '.secrets').iterdir()}

    def leftovers(self):
        used = [path for path in (self.key, self.archive) if path.exists()]
        return used + [*self.kit.glob('.secrets-*'), *self.target.glob('*'), *(self.root / 'work').iterdir(),
                       *self.state.glob('restore-cleanup.json')]

    def assert_restored(self):
        assert self.secrets() == {'restored'}
        assert (self.read('last-op')['operation'], self.read('last-op')['phase']) == ('restore', 'complete')
        assert self.read('last-restore')['backup_id'] == '1' * 32
        assert self.read('service-op')['phase'] == 'complete'
        assert self.sfctl('restore-check') == {'restored': True}


@pytest.fixture
def activated_host(capsys):
    hosts = []
    with tempfile.TemporaryDirectory(dir='/root') as directory:
        def create(name):
            hosts.append(ActivatedHost(Path(directory) / name))
            return hosts[-1]
        yield create
    for host in hosts:
        host.key.unlink(missing_ok=True)


def test_activated_restore_completes_and_leaves_no_second_plaintext(activated_host):
    host = activated_host('host')
    host.restore()
    host.assert_restored()
    assert host.leftovers() == []


def test_a_deleted_restore_is_never_taken_for_the_restored_project(activated_host):
    host = activated_host('host')
    host.restore()
    proof = host.read('last-op'), host.read('last-restore')
    volume = host.root / 'docker/volume'
    for created, restored in (('2026-11-30T10:00:01Z', False), ('2026-11-30T12:00:00+02:00', True)):
        volume.write_text(created)  # an empty volume of the same name; the same volume in another time zone
        assert host.sfctl('restore-check') == {'restored': restored}
    # Cleared only when nothing of the project is left.
    for name in ('container', 'volume', 'network'):
        with pytest.raises(r.RecoveryError, match='nothing was cleared'):
            host.sfctl('restore-clear')
        assert (host.read('last-op'), host.read('last-restore')) == proof
        (host.root / 'docker' / name).unlink()
    assert host.sfctl('restore-check') == {'restored': False}
    for _ in range(2):  # safe to repeat
        assert host.sfctl('restore-clear') == {'restore': 'cleared'}
        assert not host.read('last-op') and not host.read('last-restore')
    host.restore()
    host.assert_restored()


def test_restore_clear_cut_off_between_its_steps_still_refuses_and_can_be_repeated(activated_host):
    host = activated_host('host')
    for name in ('last-op', 'last-restore'):
        r.atomic_json(host.state / (name + '.json'), {'protocol': 1, 'operation': 'restore', 'phase': 'complete'})
    with patch.object(Path, 'unlink', side_effect=[None, OSError('power lost')]), pytest.raises(OSError):
        host.sfctl('restore-clear')
    assert host.read('last-op')['phase'] == 'complete'
    host.sfctl('restore-clear')
    assert not host.read('last-op') and not host.read('last-restore')


def test_restore_clear_keeps_every_other_journal(activated_host):
    host = activated_host('host')
    upgrade = {'protocol': 1, 'operation': 'upgrade', 'phase': 'installing'}
    r.atomic_json(host.state / 'last-op.json', upgrade)
    r.atomic_json(host.state / 'last-restore.json', {'protocol': 1})
    with pytest.raises(r.RecoveryError, match='interrupted upgrade'):
        host.sfctl('restore-clear')
    assert host.read('last-op') == upgrade and host.read('last-restore')
    upgrade['phase'] = 'complete'
    r.atomic_json(host.state / 'last-op.json', upgrade)
    r.atomic_json(host.state / 'service-op.json', {'protocol': 1, 'operation': 'restore', 'phase': 'running'})
    with pytest.raises(r.RecoveryError, match='Recover the interrupted backup/restore'):
        host.sfctl('restore-clear')
    assert host.read('last-restore')
    (host.state / 'service-op.json').unlink()
    host.sfctl('restore-clear')
    assert host.read('last-op') == upgrade and not host.read('last-restore')


def interrupted_backup(host, **changes):
    """Issue 201: the host after a killed backup whose project the operator then deleted."""
    stage = host.root / 'work/paperclip-hermes-recovery-old'
    stage.mkdir(mode=0o700)
    (stage / 'database.dump').write_text('plaintext')
    r.atomic_json(host.state / 'last-op.json', {'protocol': 1, 'operation': 'backup', 'phase': 'running'})
    r.atomic_json(host.state / 'last-restore.json', {'protocol': 1})
    r.atomic_json(host.state / 'service-op.json', {
        'protocol': 1, 'operation': 'backup', 'phase': 'running', 'run_id': 'b' * 32, 'kit_commit': 'a' * 40,
        'kit_path': str(host.kit), 'project': r.PROJECT, 'previous_running': ['paperclip'],
        'containers': {'paperclip': 'gone'}, 'stage': str(stage), **changes})
    return stage


def clear_interrupted_backup(host):
    with patch.object(c, 'KIT', host.kit), patch.object(r, 'kit_commit', return_value='a' * 40):
        return host.sfctl('restore-clear')


def test_restore_clear_closes_the_backup_of_a_deleted_project_when_killed_at_any_change(activated_host):
    for die_at in range(1, 20):
        host = activated_host(str(die_at))
        stage = interrupted_backup(host)
        with pytest.raises(r.RecoveryError, match='Recover the interrupted backup/restore'):
            host.restore()
        child = os.fork()
        if child == 0:
            try:
                host.changes, host.die_at = 0, die_at
                with patch.multiple(r, atomic_json=host.step(r.atomic_json), drop_restore_evidence=host.step(r.drop_restore_evidence)), \
                     patch.object(shutil, 'rmtree', host.step(shutil.rmtree)):
                    clear_interrupted_backup(host)
            finally:
                os._exit(0)
        killed = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 73
        if host.read('service-op')['phase'] == 'complete':  # closed only after everything else
            assert not stage.exists() and host.read('last-op')['phase'] == 'failed', die_at
        assert clear_interrupted_backup(host) == {'restore': 'cleared'}
        assert not stage.exists() and not host.read('last-restore'), die_at
        assert (host.read('last-op')['phase'], host.read('service-op')['phase']) == ('failed', 'complete'), die_at
        host.restore()
        host.assert_restored()
        if not killed:
            break
    assert not killed and die_at == 5


def test_restore_clear_changes_nothing_when_an_interrupted_backup_is_not_proven_gone(activated_host):
    def left(name):
        return lambda host, stage: (host.root / 'docker' / name).write_text('2026-11-30T10:00:00Z')

    def linked(host, stage):
        stage.rename(host.root / 'elsewhere')
        stage.symlink_to(host.root / 'elsewhere')

    def upgrading(host, stage):
        r.atomic_json(host.state / 'last-op.json', {'protocol': 1, 'operation': 'upgrade', 'phase': 'installing'})

    cases = [
        ({}, left('container'), 'nothing was cleared'), ({}, left('volume'), 'nothing was cleared'),
        ({}, left('network'), 'nothing was cleared'), ({}, upgrading, 'interrupted upgrade'),
        ({}, linked, 'root-owned directory'), ({}, lambda host, stage: stage.chmod(0o755), 'root-owned directory'),
        ({'project': 'drill'}, None, 'another Compose project'), ({'kit_path': '/other'}, None, 'inventory mismatch'),
        ({'containers': {}}, None, 'inventory mismatch'), ({'kit_commit': 'c' * 40}, None, 'operation identity'),
        ({'run_id': 'short'}, None, 'operation identity'), ({'stage': '/data/other'}, None, 'staging identity'),
        ({'operation': 'restore'}, None, 'Recover the interrupted')]
    for number, (changes, prepare, message) in enumerate(cases):
        host = activated_host(str(number))
        stage = interrupted_backup(host, **changes)
        if prepare:
            prepare(host, stage)
        records = {path.name: path.read_text() for path in host.state.iterdir()}
        with pytest.raises(r.RecoveryError, match=message):
            clear_interrupted_backup(host)
        assert {path.name: path.read_text() for path in host.state.iterdir()} == records, number
        assert (stage / 'database.dump').read_text() == 'plaintext', number


@pytest.mark.parametrize('record', [
    None, {'protocol': 1}, {'protocol': 1, 'activated': False}, {'protocol': 1, 'activated': True},
    {'protocol': 1, 'activated': True, 'volumes_sha256': None}, {'protocol': 1, 'activated': False, 'volumes_sha256': 'same'}])
def test_restore_check_needs_the_record_of_an_activated_restore(activated_host, record):
    host = activated_host('host')
    if record is not None:
        r.atomic_json(host.state / 'last-restore.json', record)
    digest = 'same' if record and record.get('volumes_sha256') else None
    with patch.object(r, 'volumes_digest', return_value=digest):
        assert host.sfctl('restore-check') == {'restored': False}


def test_activated_restore_killed_at_any_change_is_settled_by_running_it_again(activated_host):
    """Every crash point of main(): the next run removes what the killed one left. It restores when the killed run made no
    volume; otherwise it refuses with the prepared secrets back in place, or with the proof of a complete restore intact."""
    outcomes = set()
    for die_at in range(1, 200):
        host = activated_host(str(die_at))
        killed = host.killed_restore(die_at)
        created, complete = bool(host.docker('volume')), host.read('service-op').get('phase') == 'complete'
        if created:
            proof = host.read('last-op'), host.read('last-restore')
            with pytest.raises(r.RecoveryError, match='fresh Compose project'):
                host.restore()
            if complete:
                outcomes.add('complete')
                host.assert_restored()
                assert (host.read('last-op'), host.read('last-restore')) == proof
                # The next backup replaces the journal; the copies can still be found and deleted.
                r.atomic_json(host.state / 'service-op.json', {'protocol': 1, 'operation': 'backup', 'phase': 'complete'})
                with patch.multiple(r, KIT=host.kit, STATE_DIR=host.state):
                    r.remove_activation_copies()
                assert host.secrets() == {'restored'} and not [p for p in host.leftovers() if p not in (host.key, host.archive)], die_at
                continue
            outcomes.add('reversed')
            assert host.secrets() == {'prepared'}, die_at
            assert host.leftovers() == [], die_at
            assert host.read('last-op')['phase'] == 'failed' and not host.read('last-restore')
            assert host.read('service-op')['phase'] == 'complete' and not host.docker('container')
            for name in ('volume', 'network'):  # the documented manual step
                (host.root / 'docker' / name).unlink()
        else:
            outcomes.add('unchanged')
        host.restore()
        host.assert_restored()
        assert host.leftovers() == [], die_at
        if not killed:
            break
    assert not killed and outcomes == {'unchanged', 'reversed', 'complete'}


@pytest.mark.parametrize('failing', ['up', 'activate', 'record'])
def test_activated_restore_that_fails_after_the_import_puts_the_previous_secrets_back(activated_host, failing):
    host = activated_host('host')
    atomic_json = r.atomic_json

    def fail_record(path, record):
        if failing == 'record' and path.name == 'service-op.json' and record['phase'] == 'complete' and not host.docker('failed'):
            (host.root / 'docker/failed').touch()
            raise OSError('disk full')
        return atomic_json(path, record)

    compose = host.compose

    def failing_compose(kit, name):
        stack = compose(kit, name)
        original = stack.side_effect
        stack.side_effect = lambda *args, **kwargs: (_ for _ in ()).throw(r.RecoveryError('up failed')) \
            if failing == 'up' and args[0] == 'up' and kit == host.kit else original(*args, **kwargs)
        return stack

    host.compose = failing_compose
    with patch.object(r, 'atomic_json', fail_record), \
         patch.object(r, 'activate_secrets', side_effect=OSError('disk full') if failing == 'activate' else r.activate_secrets), \
         pytest.raises((r.RecoveryError, OSError)):
        host.restore()
    assert host.secrets() == {'prepared'} and host.leftovers() == []
    assert host.read('last-op')['phase'] == 'failed' and not host.read('last-restore')
    assert host.read('service-op')['phase'] == 'running' and not host.docker('container')


def test_recover_refuses_the_restore_of_another_installed_kit(tmp_path):
    kit, target = interrupted_activation(tmp_path)
    with patch.object(r, 'run') as run, patch.object(r, 'kit_commit', return_value='a' * 40), \
         pytest.raises(r.RecoveryError, match='another installed kit'):
        c.recover_service_operation()
    run.assert_not_called()
    assert any(target.iterdir())


@pytest.mark.parametrize('journal', [
    {'phase': 'complete'}, {'operation': 'backup', 'phase': 'complete'}, {'operation': 'backup', 'phase': 'running'}])
@pytest.mark.parametrize('upgraded', [False, True])
def test_restore_abort_removes_leftover_copies_of_a_complete_activation(tmp_path, journal, upgraded):
    kit, target = interrupted_activation(tmp_path)
    (kit / '.secrets-previous').mkdir(mode=0o700)
    stage = tmp_path / 'paperclip-hermes-recovery-old'
    stage.mkdir(mode=0o700)
    (stage / 'bundle.tar').write_text('plaintext')
    r.atomic_json(c.STATE / 'restore-cleanup.json',
                  {'protocol': 1, 'installed_kit': str(kit), 'target': str(target), 'stage': str(stage)})
    # A later backup replaced the journal of the restore.
    r.atomic_json(c.STATE / 'service-op.json', {'protocol': 1, 'operation': 'restore', **journal})
    current = tmp_path / 'next-kit' if upgraded else kit
    current.mkdir(exist_ok=True)
    with patch.object(c, 'KIT', current), patch.object(r, 'KIT', current):
        assert abort_restore(tmp_path) == 0
    assert [entry.name for entry in kit.iterdir()] == ['.secrets'] and not any(target.iterdir())
    assert not stage.exists() and not (c.STATE / 'restore-cleanup.json').exists()


@pytest.mark.parametrize('record', [
    {}, {'installed_kit': '/kit', 'target': '/target'}, {'installed_kit': 'kit', 'target': '/target', 'stage': '/stage'}])
def test_restore_abort_refuses_an_invalid_cleanup_record(tmp_path, record):
    r.atomic_json(c.STATE / 'restore-cleanup.json', record)
    with patch.object(r, 'remove_tree') as remove, pytest.raises(r.RecoveryError, match='Invalid restore cleanup record'):
        abort_restore(tmp_path)
    remove.assert_not_called()
    assert (c.STATE / 'restore-cleanup.json').exists()


@pytest.mark.parametrize('cleared', [True, False])
def test_a_cut_off_cleanup_never_deletes_the_files_of_a_later_restore(activated_host, cleared):
    host = activated_host('host')
    with patch.object(r, 'drop_cleanup_record', side_effect=OSError('power lost')):
        host.restore()  # the target is empty again, and the record still names it
    assert host.read('restore-cleanup')['target'] == str(host.target)
    for name in ('container', 'volume', 'network'):
        (host.root / 'docker' / name).unlink()
    if cleared:
        host.sfctl('restore-clear')
        assert not host.read('restore-cleanup')
    host.restore(activate=False)  # this project runs from the target
    files = sorted(host.target.rglob('*'))
    assert host.target / '.secrets/postgres-password' in files
    assert host.sfctl('restore-abort') == {'restore': 'discarded'}
    assert sorted(host.target.rglob('*')) == files


@pytest.mark.parametrize('invalid', [False, True])
def test_the_next_backup_ends_a_cut_off_cleanup_and_never_fails_on_it(tmp_path, capsys, invalid):
    kit, target = interrupted_activation(tmp_path)
    (kit / '.secrets-previous').mkdir(mode=0o700)
    stage = tmp_path / 'stage'
    r.atomic_json(r.STATE_DIR / 'restore-cleanup.json', {} if invalid else {
        'protocol': 1, 'installed_kit': str(kit), 'target': str(target), 'stage': str(stage)})
    args = SimpleNamespace(local_dir=None, recipient=None, env_file=tmp_path / 'env', target='demo', vm_id='vm', project='fixture',
                           work_dir=tmp_path)
    with patch.multiple(r, KIT=kit, private_directory=MagicMock(), backup_settings=lambda *args: ('key', 'container'),
                        validate_config=MagicMock(), Compose=MagicMock(), wait_stack=MagicMock(), clear_stale=MagicMock(),
                        BACKUP_ENV_FILE=tmp_path / 'none/backup.env', staging=MagicMock(side_effect=r.RecoveryError('staging'))), \
         pytest.raises(r.RecoveryError, match='staging'):
        r.backup(args)  # it reaches its staging
    assert (kit / '.secrets-previous').exists() is invalid and any(target.iterdir()) is invalid
    assert ('ops-alert: plaintext copies' in capsys.readouterr().err) is invalid


@pytest.mark.parametrize('inside', ['', '.secrets-previous', '.secrets-restored', 'new'])
def test_restore_refuses_a_target_inside_the_installed_kit(activated_host, inside):
    host = activated_host('host')
    host.target = host.kit / inside
    for activate in (True, False):
        with pytest.raises(r.RecoveryError, match='outside the installed kit'):
            host.restore(activate)
    assert [path.name for path in host.kit.iterdir()] == ['.secrets'] and host.secrets() == {'prepared'}
    assert not host.read('service-op')


def test_restore_check_does_not_trust_a_restore_whose_journal_is_open(activated_host):
    host = activated_host('host')
    host.restore()
    journal = host.read('service-op')
    r.atomic_json(host.state / 'service-op.json', {**journal, 'phase': 'running'})
    assert host.sfctl('restore-check') == {'restored': False}
    r.atomic_json(host.state / 'service-op.json', {'protocol': 1, 'operation': 'backup', 'phase': 'running'})
    assert host.sfctl('restore-check') == {'restored': True}


@pytest.mark.parametrize('commit, modified, verify, project', [
    ('unknown', False, False, r.PROJECT), ('a' * 40, True, False, r.PROJECT), ('a' * 40, 'unknown', False, r.PROJECT),
    ('a' * 40, False, True, r.PROJECT), ('a' * 40, False, False, 'drill')])
def test_restore_activate_refuses_before_any_work(tmp_path, commit, modified, verify, project):
    identity = tmp_path / 'key'
    identity.write_text('identity')
    identity.chmod(0o600)
    args = SimpleNamespace(fenced=True, identity=identity, activate=True, verify_only=verify, project=project)
    with patch.object(r, 'kit_commit', return_value=commit), patch.object(r, 'kit_modified', return_value=modified), \
         patch.object(r, 'run') as run, pytest.raises(r.RecoveryError, match='activate'):
        r.restore(args)
    run.assert_not_called()


# Issue 83 P-S: sfctl fetch-staged places the staged archive from a SAS read only from stdin.
STAGED = ['fetch-staged', '--account', 'examplestaging', '--name', 'demo-100-1', '--sha256', 'a' * 64]


def staged_command(argv=STAGED, url='https://examplestaging.blob.core.windows.net/fixture'):
    placed = {'path': '/data/restore-staged/demo-100-1.tar.age', 'sha256': 'a' * 64, 'size': 10}
    with patch.object(sys, 'argv', ['sfctl', *argv]), patch.object(r, 'locked', __import__('contextlib').nullcontext), \
         patch.object(r.signal, 'signal'), patch.object(c, 'decrypt_input', return_value=url + '\n') as decrypt, \
         patch.object(r, 'read_sas_url', side_effect=lambda value, account, name: value) as check, \
         patch.object(r, 'download_staged', return_value=placed) as download:
        try:
            return c.main(), decrypt, check, download
        except (r.RecoveryError, SystemExit) as error:
            return error, decrypt, check, download


def test_fetch_staged_requires_the_staged_restore_identity(capsys):
    error, decrypt, _, download = staged_command()
    assert isinstance(error, r.RecoveryError)
    decrypt.assert_not_called()
    download.assert_not_called()
    assert capsys.readouterr().out == ''


def test_fetch_staged_reads_the_url_only_from_stdin(capsys):
    url = 'https://examplestaging.blob.core.windows.net/restore-staging/restore/demo-100-1?sig=' + secrets.token_hex(8)
    with patch.object(r, 'private_file') as private:
        code, decrypt, check, download = staged_command(url=url)
    assert code == 0
    assert private.call_args.args[0] == r.LOCK_DIR / 'restore.key'
    decrypt.assert_called_once_with()
    check.assert_called_once_with(url, 'examplestaging', 'demo-100-1')
    download.assert_called_once_with(url, 'demo-100-1', 'a' * 64)
    lines = capsys.readouterr().out.splitlines()
    assert [json.loads(line) for line in lines] == [{'path': '/data/restore-staged/demo-100-1.tar.age', 'sha256': 'a' * 64, 'size': 10}]
    assert url not in ' '.join(sys.argv)


@pytest.mark.parametrize('argv', [
    STAGED[:5] + ['--sha256', 'A' * 64], STAGED[:5] + ['--sha256', 'a' * 63], STAGED[:1] + ['--account', 'Example'] + STAGED[3:],
    STAGED[:3] + ['--name', 'Demo-100-1'] + STAGED[5:], STAGED[:3] + ['--name', 'demo-100'] + STAGED[5:], STAGED[:5]])
def test_fetch_staged_refuses_bad_arguments_before_reading_stdin(argv):
    with patch.object(r, 'private_file'):
        error, decrypt, _, download = staged_command(argv)
    assert isinstance(error, (r.RecoveryError, SystemExit))
    decrypt.assert_not_called()
    download.assert_not_called()


def test_fetch_staged_runs_under_the_operation_lock():
    lock = MagicMock()
    entered = []
    with patch.object(sys, 'argv', ['sfctl', *STAGED]), patch.object(r, 'locked', lock), patch.object(r.signal, 'signal'), \
         patch.object(c, 'fetch_staged', side_effect=lambda *args: entered.append(lock.return_value.__enter__.called)):
        assert c.main() == 0
    assert entered == [True]
    assert lock.return_value.__exit__.called


@pytest.mark.parametrize('answer, expected', [('', False), ('paperclip-hermes_postgres\n', True), ('0123abcd\n', True),
                                              (r.RecoveryError('no Docker'), None)])
def test_status_reports_docker_volumes(tmp_path, capsys, answer, expected):
    """Teardown destroys without a backup only at false: any volume is data, and null means that Docker did not answer."""
    with patch.object(c, 'STATE', tmp_path / 'state'), patch.object(r.signal, 'signal'), patch.object(sys, 'argv', ['sfctl', 'status']), \
         patch.object(r, 'run', side_effect=[answer, '', '']) as run:
        assert c.main() == 0
    assert run.call_args_list[0].args[0] == ['timeout', '30', 'docker', 'volume', 'ls', '--quiet']
    assert json.loads(capsys.readouterr().out)['docker-volumes'] is expected


def test_status_never_pairs_a_closed_journal_with_a_restore_that_recovery_undid(tmp_path, capsys):
    state, read, seen = tmp_path / 'state', r.read_private, []

    def write(result, journal):
        for name, phase in (('last-op', result), ('service-op', journal)):
            r.atomic_json(state / (name + '.json'), {'protocol': 1, 'operation': 'restore', 'phase': phase})

    def recovery_ends_after_the_first_read(path):
        content = read(path)
        if not seen:
            write('failed', 'complete')
        seen.append(path)
        return content

    write('complete', 'running')
    with patch.object(c, 'STATE', state), patch.object(r.signal, 'signal'), patch.object(sys, 'argv', ['sfctl', 'status']), \
         patch.object(r, 'run', return_value=''), patch.object(r, 'read_private', recovery_ends_after_the_first_read):
        assert c.main() == 0
    status = json.loads(capsys.readouterr().out)
    assert (status['last-op']['phase'], status['service-op']['phase']) == ('failed', 'running')


def test_status_reports_last_restore_key(tmp_path, capsys):
    """PR15 (issue 99): the last-restore key is always present, null when absent; its presence marks the capability."""
    state = tmp_path / 'state'
    with patch.object(c, 'STATE', state), patch.object(r.signal, 'signal'), patch.object(sys, 'argv', ['sfctl', 'status']):
        assert c.main() == 0
        first = json.loads(capsys.readouterr().out)
        record = {'protocol': 1, 'backup_id': '1' * 32, 'blob': 'backups/paperclip-hermes-20261130T100000Z-' + '1' * 32 + '.tar.age',
                  'vm_id': '/subscriptions/' + str(uuid.UUID(int=1)) + '/resourceGroups/rg-example/providers/'
                           'Microsoft.Compute/virtualMachines/example', 'completed_at': NOW.isoformat()}
        r.atomic_json(state / 'last-restore.json', record)
        assert c.main() == 0
        second = json.loads(capsys.readouterr().out)
    assert set(first) == {'last-op', 'last-backup', 'github-token', 'service-op', 'last-restore', 'join-started',
                              'restore-activate', 'docker-volumes', 'memory', 'updates'}
    assert first['restore-activate'] is True
    assert first['last-restore'] is None
    assert second['last-restore'] == record


# Issue 213: a memory limit for each application, only when both are installed.
def slice_units():
    return {path.name: re.findall(r'(?m)^(?:DefaultDependencies|MemoryMax)=.*$', path.read_text()) for path in c.UNITS.glob('*.slice')}


def slices(limit):
    keep = 'DefaultDependencies=no'
    return {'sfkit.slice': [keep], 'sfkit-paperclip.slice': [keep, 'MemoryMax=' + limit], 'sfkit-hermes.slice': [keep, 'MemoryMax=' + limit]}


# None: a host prepared for a restore. A file without the line means both applications, as in r.Compose and prepare_config.
@pytest.mark.parametrize('settings, limit', [
    ('COMPOSE_PROFILES=paperclip,hermes\n', '70%'), ('COMPOSE_PROFILES=hermes,paperclip\n', '70%'), ('HERMES_MODEL=example\n', '70%'),
    ('COMPOSE_PROFILES=paperclip\n', 'infinity'), ('COMPOSE_PROFILES=hermes\n', 'infinity'), (None, 'infinity')])
def test_configure_host_limits_memory_only_with_both_applications(tmp_path, settings, limit):
    kit = tmp_path / 'kit'
    shutil.copytree(KIT / 'systemd', kit / 'systemd')
    if settings:
        c.atomic_secret(kit / '.secrets/compose.env', settings.encode())
    c.HOST.mkdir()
    with patch.object(c, 'KIT', kit), patch.object(r, 'run') as run:
        c.configure_host(prepare_only=settings is None)
    assert slice_units() == slices(limit)
    assert {path.stat().st_mode & 0o777 for path in c.UNITS.iterdir()} == {0o644}
    assert [call.args[0] for call in run.call_args_list].count(['systemctl', 'daemon-reload']) == 1


def test_the_memory_limit_follows_a_change_of_the_applications(fresh_host):
    for apps, limit in (('paperclip', 'infinity'), ('paperclip,hermes', '70%'), ('hermes', 'infinity')):
        _, commands = fresh_host(apps=apps)
        assert slice_units() == slices(limit)
        assert ['systemctl', 'daemon-reload'] in commands


def test_complete_upgrade_installs_the_memory_limits_and_never_fails_for_them(capsys):
    # The old kit runs the upgrade, so only this step of the new kit can write the files.
    phases = []
    for failure in (None, r.RecoveryError('no systemd'), OSError('read-only')):
        c.journal('healthy-awaiting-handoff', **HANDOFF)

        def install():
            phases.append(json.loads((c.STATE / 'last-op.json').read_text())['phase'])
            if failure:
                raise failure
        assert complete_command(slices=install)[0] == 0
        assert json.loads((c.STATE / 'last-op.json').read_text())['phase'] == 'complete'
        captured = capsys.readouterr()
        assert captured.out.splitlines() == ['{"journal":"complete"}']
        assert ('Warning: the memory limits were not installed: ' + type(failure).__name__ in captured.err) == bool(failure)
    assert phases == ['healthy-awaiting-handoff'] * 3


def test_a_signal_ends_the_command_also_while_it_handles_the_memory_limits():
    stop = r.Interrupted('stopped')
    with patch.object(c, 'install_slices', side_effect=stop), pytest.raises(r.Interrupted):
        c.try_install_slices()
    with patch.object(r, 'run', side_effect=stop), pytest.raises(r.Interrupted):
        c.memory_status()


def test_compose_puts_only_the_applications_into_the_slices_of_the_kit():
    services = yaml.safe_load((KIT / 'compose.yaml').read_text())['services']
    parents = {name: service['cgroup_parent'] for name, service in services.items() if 'cgroup_parent' in service}
    assert parents == {'paperclip': 'sfkit-paperclip.slice', 'hermes': 'sfkit-hermes.slice', 'sandbox': 'sfkit-hermes.slice'}
    # systemd puts sfkit-<name>.slice under sfkit.slice. All three need their file, or systemd stops them at shutdown.
    assert {path.name for path in (KIT / 'systemd').glob('*.slice')} == {'sfkit.slice', *parents.values()}


OOM = ('oom-kill:constraint=CONSTRAINT_{0},nodemask=(null),cpuset=docker-0a.scope,mems_allowed=0,{1},'
       'task_memcg={2}/docker-0a.scope,task=node,pid=7,uid=1000\n')
PAPERCLIP_KILL = OOM.format('MEMCG', 'oom_memcg=/sfkit.slice/sfkit-paperclip.slice', '/sfkit.slice/sfkit-paperclip.slice')
HERMES_KILL = OOM.format('NONE', 'global_oom', '/sfkit.slice/sfkit-hermes.slice')
OTHER_KILL = OOM.format('NONE', 'global_oom', '/system.slice')
# The slice whose limit was reached is not the place of the process that was killed.
FOREIGN_KILL = OOM.format('MEMCG', 'oom_memcg=/sfkit.slice/sfkit-hermes.slice', '/sfkit.slice/other.slice')
NOISE = 'node invoked oom-killer: gfp_mask=0xcc0\nMemory cgroup out of memory: Killed process 7 (node) task_memcg=/sfkit.slice/sfkit-hermes.slice/\n'


@pytest.mark.parametrize('journal, counts', [
    ('', (0, 0, 0)), (NOISE, (0, 0, 0)), (NOISE + PAPERCLIP_KILL * 2 + HERMES_KILL + OTHER_KILL + FOREIGN_KILL + NOISE, (2, 1, 2)),
    # The kernel prints the name of a process as it is, so a line need not be UTF-8.
    (PAPERCLIP_KILL.replace('node', '\udcff'), (1, 0, 0)), (None, (None, None, None))])
def test_status_counts_the_processes_stopped_for_memory(journal, counts):
    def run(args, output=None, **kwargs):
        assert args[:4] == ['timeout', '10', 'journalctl', '_TRANSPORT=kernel'] and '--since=-7d' in args
        # -k and -b read only the current boot: a kill just before the nightly stop would never be seen.
        assert not {'-k', '--dmesg', '-b', '--boot'} & set(args)
        if journal is None:
            raise r.RecoveryError('no journal')
        output.write(journal.encode('utf-8', 'surrogateescape'))
    for name, value in (('paperclip', '5822283776\n'), ('hermes', 'max\n')):
        path = c.CGROUP / f'sfkit.slice/sfkit-{name}.slice/memory.max'
        path.parent.mkdir(parents=True)
        path.write_text(value)
    with patch.object(r, 'run', side_effect=run):
        status = c.memory_status()
        shutil.rmtree(c.CGROUP)  # no container runs
        assert c.memory_status()['paperclip']['limit_mib'] is None
    assert status == {'paperclip': {'killed_7d': counts[0], 'limit_mib': 5552}, 'hermes': {'killed_7d': counts[1], 'limit_mib': None},
                      'other': {'killed_7d': counts[2]}}


def test_the_largest_status_fits_into_the_answer_of_azure(capsys):
    # Azure returns the last 4096 bytes of the output (tools/sfwf/runcmd.py OUTPUT_LIMIT, which refuses from 4080).
    # The longest names that Azure allows: 90 characters for a resource group and 64 for a Linux VM.
    vm = '/subscriptions/' + str(uuid.UUID(int=1)) + '/resourceGroups/' + 'g' * 90 + '/providers/Microsoft.Compute/virtualMachines/' + 'v' * 64
    run_id, now, services = '9' * 20 + '-' + '9' * 6, NOW.replace(microsecond=1).isoformat(), ['postgres', *r.SERVICES]
    c.atomic_secret(c.STATE / 'archive', b'x')
    args = SimpleNamespace(reason='pre-stop', stop_operation_id=run_id, target='t' * 31, vm_id=vm)
    with patch.object(r, 'upload', return_value={'etag': '"0x' + 'F' * 16 + '"', 'service_encrypted': True}), patch.object(r, 'utc', return_value=now), \
         patch.object(r, 'kit_commit', return_value='a' * 40), patch.object(r.tempfile, 'TemporaryDirectory', lambda dir: contextlib.nullcontext(str(dir))):
        r.publish_backup(args, 'age1example', object(), c.STATE / 'archive', 'paperclip-hermes-20261130T100000Z-' + 'a' * 32 + '.tar.age',
                         {'paperclip_schema': {'applied': ['x'] * 999}})
        c.journal('healthy-awaiting-handoff', previous_sha='a' * 40, candidate_sha='b' * 40, rollback_point='/data/rollback/' + run_id,
                  run_id=run_id, previous_running=services, operation_id='c' * 64, completed_at=now)
    for name, record in {
            'service-op': {'protocol': 1, 'operation': 'backup', 'phase': 'complete', 'run_id': 'a' * 32, 'kit_commit': 'a' * 40,
                           'kit_path': '/opt/software-factory/kit-' + 'a' * 40 + '/hosting/paperclip-hermes/kit', 'project': 'paperclip-hermes',
                           'previous_running': services, 'containers': dict.fromkeys(services, 'a' * 64),
                           'stage': '/var/tmp/paperclip-hermes-recovery-abcdefgh'},
            'github-token': {'expires_at': '2026-12-30 12:00:00 UTC', 'token_sha256': 'a' * 64},
            'last-restore': {'protocol': 1, 'backup_id': 'a' * 32, 'blob': 'backups/migrated/' + 'a' * 64 + '.age', 'vm_id': vm,
                             'activated': True, 'volumes_sha256': 'a' * 64, 'completed_at': now},
            'last-update': {'result': 'postponed', 'at': now, 'current_at': now, 'first_at': now, 'held': 6},
            'join-started': {'protocol': 1, 'started_at': now}}.items():
        r.atomic_json(c.STATE / (name + '.json'), record)
    memory = {name: {'killed_7d': 9999999, 'limit_mib': 9999999} for name in ('paperclip', 'hermes', 'other')}
    with patch.object(sys, 'argv', ['sfctl', 'status']), patch.object(r.signal, 'signal'), patch.object(r, 'run', return_value='volume'), \
         patch.object(c, 'github_token_matches', return_value=True), patch.object(c, 'memory_status', return_value=memory):
        assert c.main() == 0
    output = capsys.readouterr().out
    assert all(value is not None for value in json.loads(output).values())
    assert len(output.encode()) < 4096 - 16


# sfctl configure-install: the settings of a first install, written before bootstrap.sh.
INSTALL = {'--target': 'demo', '--vm-id': '/subscriptions/' + str(uuid.UUID(int=1)) + '/resourceGroups/rg-demo/providers/'
           'Microsoft.Compute/virtualMachines/demo', '--timezone': 'Europe/London', '--shutdown-time': '23:00',
           '--apps': 'paperclip,hermes', '--fixture-repository': 'example/fixture', '--hermes-model': 'example-model'}
JOINED = {'BackendState': 'Running', 'Self': {'ID': 'nExample1CNTRL', 'DNSName': 'demo.example.ts.net.', 'Tags': ['tag:pcpilot']}}

LOGGED_OUT = {'BackendState': 'NeedsLogin', 'Self': {'ID': '', 'DNSName': ''}}


@pytest.fixture
def fresh_host(tmp_path, monkeypatch, capsys):
    """A fetched kit on a new host. Returns a function that runs configure-install: (its JSON output, the commands)."""
    kit = tmp_path / 'kit'
    shutil.copytree(KIT, kit, ignore=shutil.ignore_patterns('.secrets'))
    (tmp_path / 'units').mkdir()
    monkeypatch.setattr(c, 'KIT', kit)
    monkeypatch.setattr(c, 'UNITS', tmp_path / 'units')

    def configure(*statuses, https='on', **changes):
        # Each entry is one answer of tailscale status --json, None for a failed command; the last one repeats.
        cli = ServeCli(https)
        statuses = list(statuses or [LOGGED_OUT])
        options = {**INSTALL, **{'--' + name.replace('_', '-'): value for name, value in changes.items()}}
        def run(args, **kwargs):
            if args[0] == 'tailscale' and args[1] == 'status':
                status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
                if status is None:
                    raise r.RecoveryError('Command failed: tailscale (exit 1)')
                return json.dumps(status)
            return cli([str(arg) for arg in args])
        capsys.readouterr()
        with patch.object(sys, 'argv', ['sfctl', 'configure-install', *(item for pair in options.items() for item in pair)]), \
             patch.object(r.signal, 'signal'), patch.object(r.time, 'sleep'), patch.object(r, 'run', side_effect=run) as commands:
            assert c.main() == 0
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1
        return json.loads(lines[0]), [[str(arg) for arg in call.args[0]] for call in commands.call_args_list]
    return configure


def install_files():
    return {path: (path.read_bytes(), path.stat().st_mode & 0o777) for path in (c.HOST / 'config.json', c.KIT / '.secrets/compose.env')}


def test_configure_install_writes_the_settings_and_is_repeatable(fresh_host):
    c.update_settings(KIT_MESSAGING_OFF='1', HERMES_MODEL='old-model')
    result, commands = fresh_host()
    assert result == {'hostname': None, 'missing': ['github-token', 'openai-api-key']}
    assert json.loads((c.HOST / 'config.json').read_text()) == {
        'target': 'demo', 'vm_id': INSTALL['--vm-id'], 'timezone': 'Europe/London', 'shutdown_time': '23:00'}
    assert c.settings() == {'KIT_MESSAGING_OFF': '1', 'COMPOSE_PROFILES': 'paperclip,hermes',
                            'FIXTURE_REPOSITORY': 'example/fixture', 'HERMES_MODEL': 'example-model'}
    assert ['timedatectl', 'set-timezone', 'Europe/London'] in commands
    assert not any('serve' in command for command in commands)
    assert '22:15:00 Europe/London' in (c.UNITS / 'paperclip-hermes-backup.timer').read_text()
    files = install_files()
    assert {mode for _, mode in files.values()} == {0o600}
    assert fresh_host() == (result, commands)
    assert install_files() == files
    c.write_host_config(c.host_config() | {'docker_updates': False})
    fresh_host()
    assert c.host_config()['docker_updates'] is False


def test_configure_install_writes_a_provider_only_when_it_is_not_openai(fresh_host):
    assert c.INSTALL_PROVIDER_SETTINGS == {
        'hermes_provider': '|'.join(r.providers.PROVIDERS), 'hermes_azure_resource': r.providers.AZURE_RESOURCE}
    fresh_host()
    files = install_files()
    good = {'azure-openai-api-key': secrets.token_hex(32), 'anthropic-api-key': anthropic_key()}
    for changes, name in (({'hermes_provider': 'azure-openai', 'hermes_azure_resource': 'demo'}, 'azure-openai-api-key'),
                          ({'hermes_provider': 'anthropic'}, 'anthropic-api-key')):
        assert fresh_host(**changes)[0]['missing'] == ['github-token', name]
        assert {key: value for key, value in c.settings().items() if key in ('HERMES_PROVIDER', 'HERMES_AZURE_RESOURCE')} == {
            key.upper(): value for key, value in changes.items()}
        assert fresh_host(apps='paperclip', **changes)[0]['missing'] == ['github-token']
        c.atomic_secret(c.KIT / '.secrets' / name, anthropic_key('oat01-').encode())
        assert fresh_host(**changes)[0]['missing'] == ['github-token', name]
        c.atomic_secret(c.KIT / '.secrets' / name, good[name].encode())
        assert fresh_host(**changes)[0]['missing'] == ['github-token']
    # Back to OpenAI: both names go, and the file is the same as without the two flags.
    fresh_host(hermes_provider='openai')
    assert install_files() == files


def test_configure_install_refuses_while_a_backup_waits_for_recovery(fresh_host, monkeypatch, capsys):
    monkeypatch.setattr(c.r, 'interrupted_operation', lambda path: {'operation': 'backup'} if path == c.STATE / 'service-op.json' else None)
    with pytest.raises(r.RecoveryError, match='sfctl recover'):
        fresh_host()
    assert not (c.HOST / 'config.json').exists()


def test_configure_install_never_switches_the_backup_timer(fresh_host):
    # Before bootstrap.sh the timer is off and the applications do not run, also when the storage token is on the host.
    # After it the timer is on, and a resumed run that stops early must leave it on.
    fresh_host()
    c.atomic_secret(c.HOST / 'backup.env', b'BACKUP_ENV=fixture\n')
    with patch.object(r, 'backup_settings'):
        _, commands = fresh_host(JOINED)
    assert ['systemctl', 'daemon-reload'] in commands
    assert not any('paperclip-hermes-backup.timer' in command for command in commands)


def test_configure_install_reports_missing_secrets_by_name_only(fresh_host):
    values = {name: secrets.token_hex(32) for name in ('github-token', 'openai-api-key')}
    for name, value in values.items():
        c.atomic_secret(c.KIT / '.secrets' / name, value.encode() + b'\n')
    result, _ = fresh_host()
    assert result['missing'] == []
    assert not any(value in repr(result) for value in values.values())
    c.STATE.mkdir(mode=0o700, exist_ok=True)
    for damaged in ('{', '[]'):
        r.write_private(c.STATE / 'github-token.json', damaged.encode(), 0o600)
        assert fresh_host()[0]['missing'] == ['github-token']
        (c.STATE / 'github-token.json').unlink()
    os.chmod(c.KIT / '.secrets/github-token', 0o644)
    c.atomic_secret(c.KIT / '.secrets/openai-api-key', b'')
    assert fresh_host()[0]['missing'] == ['github-token', 'openai-api-key']
    assert fresh_host(apps='paperclip')[0]['missing'] == ['github-token']


@pytest.mark.parametrize('apps,ports', [('paperclip', ['443']), ('hermes', ['9443']), ('paperclip,hermes', ['443', '9443'])])
def test_configure_install_on_a_joined_host(fresh_host, apps, ports):
    receipt_command()
    result, commands = fresh_host(JOINED, apps=apps)
    assert result['hostname'] == 'demo.example.ts.net'
    assert c.settings()['TAILSCALE_HOSTNAME'] == 'demo.example.ts.net'
    assert [command[-2] for command in commands if '--bg' in command] == ['--https=' + port for port in ports]
    assert not (r.LOCK_DIR / 'join-policy.json').exists()


@pytest.mark.parametrize('https', ['wait', 'link', 'refuse'])
def test_configure_install_names_the_cause_when_https_certificates_are_off(fresh_host, https):
    receipt_command()
    with pytest.raises(r.RecoveryError, match='HTTPS certificates are on'):
        fresh_host(JOINED, https=https)
    assert (r.LOCK_DIR / 'join-policy.json').exists() and 'TAILSCALE_HOSTNAME' not in c.settings()


def test_configure_install_reports_a_logged_out_host(fresh_host):
    receipt_command()
    result, commands = fresh_host()
    assert result['hostname'] is None
    assert 'TAILSCALE_HOSTNAME' not in c.settings()
    assert not any('serve' in command for command in commands)
    assert (r.LOCK_DIR / 'join-policy.json').exists()


@pytest.mark.parametrize('status', [
    None, [], {}, *({**JOINED, 'BackendState': state} for state in (None, 'NoState', 'Starting', 'Stopped', 'NeedsMachineAuth', 'InUseOtherUser')),
    {**JOINED, 'Self': {**JOINED['Self'], 'Tags': ['tag:other']}}, {**JOINED, 'Self': {**JOINED['Self'], 'Tags': None}},
    {**JOINED, 'Self': {**JOINED['Self'], 'Tags': 'tag:pcpilot'}},
    {**JOINED, 'Self': {'ID': 'nExample1CNTRL', 'DNSName': 'demo.example.ts.net.'}},
    {**JOINED, 'Self': {**JOINED['Self'], 'DNSName': 'demo.example.com.'}}, {**JOINED, 'Self': {**JOINED['Self'], 'DNSName': ''}}])
def test_configure_install_refuses_an_inconclusive_tailnet_status(fresh_host, status, capsys):
    # Reporting "not joined" here would make ph-deploy mint a second join key.
    receipt_command()
    with pytest.raises(r.RecoveryError, match='neither a logged-out host nor a running node'):
        fresh_host(status)
    assert capsys.readouterr().out == ''
    assert 'TAILSCALE_HOSTNAME' not in c.settings()
    assert (r.LOCK_DIR / 'join-policy.json').exists()


@pytest.mark.parametrize('status,hostname', [(JOINED, 'demo.example.ts.net'), (LOGGED_OUT, None)])
def test_configure_install_waits_for_a_starting_tailscaled(fresh_host, status, hostname):
    result, _ = fresh_host(None, {'BackendState': 'NoState'}, {**JOINED, 'BackendState': 'Starting'}, status)
    assert result['hostname'] == hostname


@pytest.mark.parametrize('change,missing', [
    (None, []), ({}, []), ({'expires_at': None}, []), ({'expires_at': '2026-01-01 00:00:00 UTC'}, ['github-token']),
    ({'expires_at': 'soon'}, ['github-token']), ({'token_sha256': '0' * 64}, ['github-token']),
    ({'token_sha256': '0' * 64, 'expires_at': None}, ['github-token'])])
def test_configure_install_asks_again_for_an_unusable_github_token(fresh_host, change, missing):
    fresh_host()
    token = secrets.token_hex(32).encode()
    c.atomic_secret(c.KIT / '.secrets/github-token', token + b'\n')
    if change is not None:  # None: a token that secret_set did not record
        c.STATE.mkdir(parents=True, exist_ok=True)
        r.atomic_json(c.STATE / 'github-token.json', {
            'expires_at': '2099-01-01 00:00:00 UTC', 'token_sha256': r.hashlib.sha256(token).hexdigest(), **change})
    assert fresh_host(apps='paperclip')[0]['missing'] == missing


def test_configure_install_completes_what_bootstrap_validates(fresh_host, monkeypatch):
    # The real validate_env, on the files that configure-install, prepare-config and the operator's two secrets leave.
    spec = importlib.util.spec_from_file_location('install_host_config', KIT / 'host-config.py')
    host = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host)
    monkeypatch.chdir(c.KIT)
    fresh_host(JOINED)
    c.prepare_config()
    for name in ('github-token', 'openai-api-key'):
        with pytest.raises((SystemExit, FileNotFoundError)):
            host.validate_env()
        c.atomic_secret(c.KIT / '.secrets' / name, secrets.token_hex(32).encode() + b'\n')
    host.validate_env()
    assert fresh_host(JOINED)[0]['missing'] == []
    host.validate_env()


def test_backup_without_arguments_reads_the_configured_identity(fresh_host, monkeypatch):
    fresh_host()
    monkeypatch.setattr(r, 'BACKUP_ENV_FILE', c.HOST / 'backup.env')
    args = SimpleNamespace(local_dir=None, recipient=None, env_file=c.HOST / 'backup.env', canary=True)
    with patch.object(r, 'backup_settings', return_value=('recipient', 'container')), patch.object(r, 'canary') as canary:
        r.data_backup(args)
    canary.assert_called_once_with(args, 'recipient', 'container')
    assert (args.target, args.vm_id) == ('demo', INSTALL['--vm-id'])


@pytest.mark.parametrize('option,value', [
    ('target', 'Demo'), ('target', ''), ('vm_id', 'demo'), ('vm_id', INSTALL['--vm-id'] + '/x'), ('vm_id', INSTALL['--vm-id'] + 'x' * 512),
    ('vm_id', INSTALL['--vm-id'].replace('rg-demo', 'rg-(demo)')),
    ('timezone', '../etc/passwd'), ('timezone', 'Europe/London '), ('shutdown_time', '24:00'), ('shutdown_time', '2300'),
    ('apps', 'hermes,paperclip'), ('apps', ''), ('fixture_repository', 'owner/fixture-repository'),
    ('fixture_repository', 'example/..'), ('fixture_repository', 'example'), ('hermes_model', 'a model'),
    ('hermes_model', '$MODEL'), ('hermes_model', 'model\nTAILSCALE_HOSTNAME=x'), ('hermes_model', "'model'")])
def test_configure_install_refuses_before_it_writes(fresh_host, option, value):
    with pytest.raises(r.RecoveryError, match='Invalid --' + option.replace('_', '-')):
        fresh_host(**{option: value})
    assert not c.HOST.exists() and not (c.KIT / '.secrets').exists() and not any(c.UNITS.iterdir())


@pytest.mark.parametrize('changes,text', [
    ({'hermes_provider': ''}, 'Invalid --hermes-provider'), ({'hermes_provider': 'openrouter'}, 'Invalid --hermes-provider'),
    ({'hermes_provider': 'anthropic\nX=y'}, 'Invalid --hermes-provider'),
    ({'hermes_provider': 'azure-openai', 'hermes_azure_resource': 'https://demo.evil.example'}, 'Invalid --hermes-azure-resource'),
    ({'hermes_provider': 'azure-openai', 'hermes_azure_resource': ''}, 'Invalid --hermes-azure-resource'),
    ({'hermes_provider': 'azure-openai'}, 'HERMES_AZURE_RESOURCE: use only'),
    ({'hermes_provider': 'anthropic', 'hermes_azure_resource': 'demo'}, 'HERMES_AZURE_RESOURCE: only for'),
    ({'hermes_azure_resource': 'demo'}, 'HERMES_AZURE_RESOURCE: only for')])
def test_configure_install_refuses_a_bad_provider_before_it_writes(fresh_host, changes, text):
    with pytest.raises(r.RecoveryError, match=text):
        fresh_host(**changes)
    assert not c.HOST.exists() and not (c.KIT / '.secrets').exists() and not any(c.UNITS.iterdir())


# Ubuntu's own timers can hold the apt locks when bootstrap.sh runs on a new host.
def run_apt_get(tmp_path, stub):
    text = (KIT / 'bootstrap.sh').read_text()
    function = re.search(r'(?ms)^apt_get\(\) \{\n.*?^\}\n', text).group()
    assert 'apt-get' not in re.sub('(?m)^#.*', '', text.replace(function, ''))
    (tmp_path / 'apt-get').write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> calls\n' + stub)
    (tmp_path / 'apt-get').chmod(0o755)
    clock = 'sleep() { SECONDS=$((SECONDS + $1)); }\n'  # the wait passes at once
    result = subprocess.run(['bash', '-euc', clock + function + 'apt_get update\necho after'], cwd=tmp_path, capture_output=True, text=True,
                            env={**os.environ, 'PATH': str(tmp_path) + ':' + os.environ['PATH']}, timeout=60)
    return result, (tmp_path / 'calls').read_text().splitlines()


def test_bootstrap_waits_for_the_apt_locks(tmp_path):
    result, calls = run_apt_get(tmp_path, '[ "$(wc -l < calls)" -ge 3 ] && exit 0\n'
                                'echo "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 1 (apt-get)" >&2\nexit 100\n')
    assert (result.returncode, result.stdout, result.stderr) == (0, 'after\n', '')
    assert calls == ['-o DPkg::Lock::Timeout=600 update'] * 3


def test_bootstrap_stops_waiting_for_the_apt_locks_after_ten_minutes(tmp_path):
    error = 'E: Could not get lock /var/lib/apt/lists/lock. It is held by process 1 (apt-get)\n'
    result, calls = run_apt_get(tmp_path, "echo '" + error.strip() + "' >&2\nexit 100\n")
    assert (result.returncode, result.stdout, result.stderr) == (100, '', error)
    assert 50 < len(calls) <= 61  # one try every 10 seconds


def test_bootstrap_does_not_repeat_another_apt_failure(tmp_path):
    result, calls = run_apt_get(tmp_path, 'echo "E: Unable to fetch some archives" >&2\nexit 100\n')
    assert (result.returncode, result.stdout, result.stderr) == (100, '', 'E: Unable to fetch some archives\n')
    assert len(calls) == 1


# Issue 237: bootstrap.sh creates the link of the backup timer when no host agent did.
def run_bootstrap_end(tmp_path, prepare_only='no', age=True):
    """Run bootstrap.sh from configure-host to the start of the applications, with /opt moved below tmp_path."""
    text = (KIT / 'bootstrap.sh').read_text()
    function = re.search(r'(?ms)^link_current\(\) \{\n.*?^\}\n', text).group()
    end = re.search(r'(?ms)^if \[\[ \$prepare_only == yes \]\]; then\n    python3 kit-control.py.*?(?=^# This SSH identity)', text).group()
    kit, tools = tmp_path / 'kit', tmp_path / 'tools'
    for directory in (kit, tools, tmp_path / 'opt'):
        directory.mkdir(exist_ok=True)
    for name in ('install', 'ln', 'readlink', *(['age'] if age else [])):
        if not (tools / name).is_symlink():
            (tools / name).symlink_to('/bin/true' if name == 'age' else shutil.which(name))
    stubs = f'umask 077\nkit={kit}\nmount=/data\nprepare_only={prepare_only}\npython3() {{ :; }}\napt_get() {{ return 100; }}\n'
    return subprocess.run([shutil.which('bash'), '-euc', stubs + function.replace('/opt/', f'{tmp_path}/opt/') + end], cwd=kit,
                          env={'PATH': str(tools)}, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize('prepare_only', ['no', 'yes'])
def test_bootstrap_creates_the_missing_link_to_its_own_kit(tmp_path, prepare_only):
    link = tmp_path / 'opt/software-factory/current'
    for _ in range(2):  # a second run keeps it
        result = run_bootstrap_end(tmp_path, prepare_only)
        assert result.returncode == 0, result.stderr
        assert result.stderr == ''
        assert os.readlink(link) == str(tmp_path / 'kit')
    # The host agent and sfctl upgrade refuse a directory that others can write.
    assert link.parent.stat().st_mode & 0o777 == 0o755 and link.parent.stat().st_uid == 0


@pytest.mark.parametrize('prepare_only', ['no', 'yes'])
@pytest.mark.parametrize('other', ['other-kit', 'deleted-kit', None], ids=['another checkout', 'deleted checkout', 'directory'])
def test_bootstrap_never_changes_an_existing_link(tmp_path, prepare_only, other):
    link = tmp_path / 'opt/software-factory/current'
    link.parent.mkdir(parents=True)
    (tmp_path / 'other-kit').mkdir()
    if other:
        link.symlink_to(tmp_path / other)
    else:
        link.mkdir()
    result = run_bootstrap_end(tmp_path, prepare_only)
    assert result.returncode == 0, result.stderr
    # The nightly backup would use the other kit, or fail. So the installer must say it.
    assert result.stderr.startswith(f'Warning: {link} does not point to this kit ') and result.stderr.count('\n') == 1
    assert link.is_symlink() == bool(other)
    if other:
        assert os.readlink(link) == str(tmp_path / other)
    assert not any((tmp_path / 'other-kit').iterdir())


def test_a_failed_preparation_leaves_no_link(tmp_path):
    # The host agent reports the link as the active kit, and ph-move then skips the preparation.
    result = run_bootstrap_end(tmp_path, 'yes', age=False)
    assert result.returncode == 100
    assert not (tmp_path / 'opt/software-factory').exists()


# A rebuilt host: a new OS disk, and a data disk that still holds the old host's Docker state.
@pytest.fixture
def rebuilt(tmp_path):
    root = tmp_path / 'host'
    data = root / 'data'
    for path, text in (('docker/volumes/db/_data/row', 'old data'), ('containerd/meta', 'old image'), ('rollback/point/file', 'kept')):
        (data / path).parent.mkdir(parents=True)
        (data / path).write_text(text)
    state = data / 'paperclip-hermes'
    state.mkdir(mode=0o700)
    for name in ('service-op', 'last-op', 'join-started', 'last-backup', 'last-restore'):
        (state / (name + '.json')).write_text(name)
    kit = root / 'kit'
    kit.mkdir()
    # The real script with its system paths moved below the test's root.
    text = (KIT / 'host-config.py').read_text()
    for path in ('/etc/docker/', '/etc/containerd/', '/var/lib/docker', '/var/lib/containerd'):
        assert path in text
        text = text.replace(path, str(root) + path)
    (kit / 'host-config.py').write_text(text)

    def prepare(prepare_only='yes', dockerd=False):
        script = (KIT / 'bootstrap.sh').read_text()
        block = re.search(r'(?ms)^config_state=.*?^    restart=yes\nfi\n', script).group()
        # A tool directory without dockerd, whatever this machine has installed.
        tools = root / 'tools'
        shutil.rmtree(tools, ignore_errors=True)
        tools.mkdir()
        for name in ('python3', 'find', 'install', *(['dockerd'] if dockerd else [])):
            (tools / name).symlink_to(shutil.which(name) or '/bin/true')
        stubs = ('set -euo pipefail\ndie() { printf "%s\\n" "$*" >&2; exit 1; }\nsystemctl() { return 1; }\nrsync() { echo "rsync $*"; }\n'
                 f'mount={data}\nprepare_only={prepare_only}\n')
        return subprocess.run([shutil.which('bash'), '-c', stubs + block], cwd=kit, env={'PATH': str(tools)}, capture_output=True,
                              text=True, timeout=60)

    return SimpleNamespace(root=root, data=data, state=state, prepare=prepare,
                           retained=lambda: sorted(data.glob('retained-*')),
                           tree=lambda: {str(p.relative_to(data)): p.read_text() for p in data.rglob('*') if p.is_file()})


def test_prepare_sets_the_old_docker_state_of_a_retained_disk_aside(rebuilt):
    before = rebuilt.tree()
    result = rebuilt.prepare()
    assert result.returncode == 0, result.stderr
    (retained,) = rebuilt.retained()
    assert re.fullmatch(r'retained-\d{8}T\d{6}Z', retained.name) and retained.lstat().st_mode & 0o777 == 0o700
    assert str(retained) in result.stdout and 'Remove it by hand' in result.stdout
    # Every file still exists: only these four entries moved.
    moved = {'docker': 'docker', 'containerd': 'containerd', 'paperclip-hermes/service-op.json': 'service-op.json',
             'paperclip-hermes/last-op.json': 'last-op.json'}

    def new_place(path):
        for old, new in moved.items():
            if path == old or path.startswith(old + '/'):
                return retained.name + '/' + new + path[len(old):]
        return path
    assert rebuilt.tree() == {new_place(path): text for path, text in before.items()}
    assert {'paperclip-hermes/' + name + '.json' for name in ('join-started', 'last-backup', 'last-restore')} <= set(rebuilt.tree())
    # The restore starts with an empty Docker that is already configured, so the next preparation changes nothing.
    assert not any((rebuilt.data / 'docker').iterdir()) and not any((rebuilt.data / 'containerd').iterdir())
    after = rebuilt.tree()
    (rebuilt.data / 'docker/new').write_text('restored data')
    assert rebuilt.prepare().returncode == 0
    assert rebuilt.tree() == {**after, 'docker/new': 'restored data'} and rebuilt.retained() == [retained]


def make_file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('x')


def replace_with_link(path):
    path.rename(path.with_name(path.name + '-real'))
    path.symlink_to(path.with_name(path.name + '-real'))


@pytest.mark.parametrize('change,options', [
    (lambda h: None, {'prepare_only': 'no'}),
    (lambda h: None, {'dockerd': True}),
    # A migration of this host's own state that was cut off.
    (lambda h: make_file(h.root / 'var/lib/docker/volumes/x'), {}),
    (lambda h: make_file(h.root / 'var/lib/containerd/x'), {}),
    # No proof that the disk is this kit's.
    (lambda h: shutil.rmtree(h.state), {}),
    (lambda h: h.state.chmod(0o755), {}),
    (lambda h: os.chown(h.state, 1000, 1000), {}),
    (lambda h: replace_with_link(h.state), {}),
    (lambda h: replace_with_link(h.data / 'docker'), {}),
    (lambda h: [replace_with_link(h.data / name) for name in ('docker', 'containerd')], {}),
    (lambda h: os.chown(h.data / 'containerd', 1000, 1000), {}),
], ids=['normal bootstrap', 'docker installed', 'docker state here', 'containerd state here', 'no state directory', 'open state directory',
        'state directory of a user', 'linked state directory', 'linked docker', 'linked docker and containerd', 'containerd of a user'])
def test_prepare_still_refuses_a_nonempty_destination(rebuilt, change, options):
    change(rebuilt)
    before = rebuilt.tree()
    result = rebuilt.prepare(**options)
    assert result.returncode == 1 and 'is nonempty; reconcile any interrupted migration first.' in result.stderr
    assert rebuilt.tree() == before and not rebuilt.retained()


def test_prepare_never_sets_aside_state_that_docker_uses(rebuilt):
    # A later release changes a Docker setting: the configured root is the data disk, so its state is this host's own.
    make_file(rebuilt.root / 'etc/docker/daemon.json')
    (rebuilt.root / 'etc/docker/daemon.json').write_text(json.dumps({'data-root': str(rebuilt.data / 'docker')}))
    make_file(rebuilt.root / 'etc/containerd/config.toml')
    (rebuilt.root / 'etc/containerd/config.toml').write_text(f'root = "{rebuilt.data}/containerd"\n')
    before = rebuilt.tree()
    assert rebuilt.prepare().returncode == 0
    assert rebuilt.tree() == before and not rebuilt.retained()


def test_prepare_of_a_new_disk_sets_nothing_aside(rebuilt):
    for name in ('docker', 'containerd'):
        shutil.rmtree(rebuilt.data / name)
    before = rebuilt.tree()
    result = rebuilt.prepare()
    assert (result.returncode, result.stdout) == (0, '')
    assert rebuilt.tree() == before and not rebuilt.retained()


def load_host_config(rebuilt):
    spec = importlib.util.spec_from_file_location('rebuilt_host_config', rebuilt.root / 'kit/host-config.py')
    host = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host)
    return host


def test_the_renames_are_on_disk_before_docker_gets_its_new_settings(rebuilt, monkeypatch):
    # The settings are on the OS disk: after a power loss they must not point Docker at the old state.
    host, synced = load_host_config(rebuilt), []
    monkeypatch.setattr(host.os, 'sync', lambda: synced.append(rebuilt.tree()))
    host.set_aside(str(rebuilt.data))
    monkeypatch.undo()
    assert synced == [rebuilt.tree()]


@pytest.mark.parametrize('renames', [1, 2, 3])
def test_setting_aside_can_be_repeated_after_it_was_cut_off(rebuilt, monkeypatch, renames):
    host = load_host_config(rebuilt)
    real, done = os.rename, []

    def rename(*args):
        if len(done) == renames:
            raise KeyboardInterrupt
        done.append(args)
        real(*args)
    monkeypatch.setattr(host.os, 'rename', rename)
    with pytest.raises(KeyboardInterrupt):
        host.set_aside(str(rebuilt.data))
    monkeypatch.undo()
    (first,) = rebuilt.retained()
    first.rename(first.with_name('retained-20260101T000000Z'))  # the second run is later than the first one
    result = rebuilt.prepare()
    assert result.returncode == 0, result.stderr
    assert len(rebuilt.retained()) == 2
    kept = {path.split('/', 1)[1] for path in rebuilt.tree() if path.startswith('retained-')}
    assert kept == {'docker/volumes/db/_data/row', 'containerd/meta', 'service-op.json', 'last-op.json'}
    assert not any((rebuilt.data / 'docker').iterdir()) and not any((rebuilt.data / 'containerd').iterdir())

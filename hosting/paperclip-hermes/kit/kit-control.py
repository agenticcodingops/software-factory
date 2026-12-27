#!/usr/bin/env python3
"""Root host commands. Journals contain protocol version 1 and no credentials."""
import argparse
import getpass
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import redirect_stdout, suppress

sys.dont_write_bytecode = True
KIT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('recovery', KIT / 'backup-restore.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)
INSTALL = Path('/opt/software-factory')
HOST = Path('/etc/paperclip-hermes')
STATE = r.STATE_DIR
ROLLBACK_ROOT = Path('/data/rollback')
UNITS = Path('/etc/systemd/system')
CGROUP = Path('/sys/fs/cgroup')
# apt reads this directory in the order of the names, and a later value wins: https://manpages.ubuntu.com/manpages/noble/en/man5/apt.conf.5.html
APT_CONF = Path('/etc/apt/apt.conf.d')
REBOOT_CONF = '52paperclip-hermes-reboot'
# Ubuntu writes this file when an installed update needs a reboot. /run is empty after it.
REBOOT_REQUIRED = Path('/run/reboot-required')
SBIN = Path('/usr/local/sbin')
DOCKER_DAEMON = Path('/etc/docker/daemon.json')
# The host agent reads the same file with the same checks (terraform/modules/host/bootstrap/sf-host-agent).
SOURCE_FILE = Path('/etc/software-factory-source')
SOURCE_PATTERN = r'(?!\.+/)[A-Za-z0-9_.-]{1,39}/(?!\.+\n)[A-Za-z0-9_.-]{1,100}\n'
# Issue 55: Claude subscription credentials must never enter any backup.
# Capture excludes this volume; rollback leaves it as it is.
UNCAPTURED_VOLUMES = frozenset({'claude_auth'})
RESOLVED_PHASES = ('complete', 'rolled-back', 'prepare-failed')
NO_REPLAY_PHASES = (*RESOLVED_PHASES, 'restored-services-started', 'preparation-restarting')
JOIN_RECEIPT = 'join-policy.json'
# The Tailscale Serve route of each app: the HTTPS port and what it forwards to.
SERVE_ROUTES = {'paperclip': ('443', 'http://127.0.0.1:3100'), 'hermes': ('9443', 'http://127.0.0.1:9119')}
# sfctl configure-install repeats the checks that the workflow's command allowlist makes.
INSTALL_SETTINGS = {
    'target': r'[a-z0-9][a-z0-9-]{0,30}',
    'vm_id': r'(?ai:(?=.{1,512}$)/subscriptions/[0-9a-f-]{36}/resourceGroups/[a-z0-9_.-]+'
             r'/providers/Microsoft\.Compute/virtualMachines/[a-z0-9_.-]+)',
    'timezone': r'[A-Za-z][A-Za-z0-9_+-]{0,31}(?:/[A-Za-z0-9_+-]{1,32}){0,2}',
    'shutdown_time': r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',
    'apps': r'paperclip|hermes|paperclip,hermes',
    'fixture_repository': r'(?!owner/fixture-repository$)[A-Za-z0-9][A-Za-z0-9_-]{0,38}/(?!\.{1,2}$)[A-Za-z0-9_.-]{1,100}',
    'hermes_model': r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}',
}
# Two optional settings beside them. Without --hermes-provider, Hermes uses OpenAI.
INSTALL_PROVIDER_SETTINGS = {
    'hermes_provider': r'openai|azure-openai|anthropic',
    'hermes_azure_resource': r'[a-z0-9][a-z0-9-]{0,61}[a-z0-9]',
}
RECOVERY_PHASES = ('installing', 'healthy-awaiting-handoff', 'rollback-failed', 'creating-rollback-point', 'restored-services-started', 'preparation-restarting')


def operation_fields(record):
    return {key: record[key] for key in
            ('previous_sha', 'candidate_sha', 'rollback_point', 'run_id', 'previous_running', 'operation_id') if key in record}


def settings(kit=None):
    path = (kit or KIT) / '.secrets/compose.env'
    return dict(line.split('=', 1) for line in path.read_text().splitlines()
                if line and not line.startswith('#') and '=' in line) if path.exists() else {}


def atomic_secret(path, data, mode=0o600):
    r.durable_private_directory(path.parent)
    atomic_write(path, data, mode)


def atomic_write(path, data, mode):
    # The dot hides the temporary file from apt, which reads every other file name in its directory.
    descriptor, temporary = tempfile.mkstemp(prefix='.tmp', dir=path.parent)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        r.sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def journal(phase, **fields):
    record = {'protocol': 1, 'operation': 'upgrade', 'phase': phase, 'updated_at': r.utc(), **fields}
    r.atomic_json(STATE / 'last-op.json', record)
    return record


def volume_map(compose, recorded=None):
    # Resolve names from this model at capture, and exact physical identities
    # from the manifest at restore. Labels alone are ambiguous after upgrades.
    if recorded is None:
        model = json.loads(compose('config', '--format', 'json'))['volumes']
        available = r.run(['docker', 'volume', 'ls', '--quiet', '--filter',
                           'label=com.docker.compose.project=' + compose.name]).split()
        names = {logical: item['name'] for logical, item in model.items() if logical not in UNCAPTURED_VOLUMES and item['name'] in available}
    else:
        names = {logical: item['name'] for logical, item in recorded.items()}
    result = {}
    for logical, name in names.items():
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]+', name):
            r.fail('Invalid physical volume name')
        info = json.loads(r.run(['docker', 'volume', 'inspect', name]))[0]
        labels = info.get('Labels') or {}
        if (not re.fullmatch(r'[a-z_]+', logical)
                or labels.get('com.docker.compose.project') != compose.name
                or labels.get('com.docker.compose.volume') != logical
                or info['Name'] != name or not Path(info['Mountpoint']).is_absolute()
                or not info.get('CreatedAt')):
            r.fail('Rollback volume identity mismatch')
        mount = Path(info['Mountpoint'])
        rinfo = mount.stat()
        if mount.is_symlink() or not mount.is_dir():
            r.fail('Invalid physical volume directory')
        result[logical] = {'name': name, 'mountpoint': str(mount), 'created_at': info['CreatedAt'],
                           'device': rinfo.st_dev, 'inode': rinfo.st_ino}
    if not result or (recorded is not None and result != recorded):
        r.fail('Rollback volume inventory changed')
    return result


def required_space(compose):
    volumes = volume_map(compose)
    size = sum(p.stat().st_size for item in volumes.values() for p in Path(item['mountpoint']).rglob('*') if p.is_file())
    dump = 0
    if 'postgres' in compose.services():
        dump = int(compose('exec', '-T', 'postgres', 'psql', '-XAt', '-U', 'paperclip', '-d',
                           'paperclip', '-c', "SELECT pg_database_size('paperclip')").strip())
    return math.ceil((size + dump) * 2.2)


def fence_project(compose):
    # Compose's old model omits candidate-only services. Remove every project
    # container before touching shared data, without deleting any volumes.
    containers = r.run(['docker', 'container', 'ls', '--all', '--quiet', '--filter',
                        'label=com.docker.compose.project=' + compose.name]).split()
    if containers:
        r.run(['docker', 'container', 'stop', '--time', '90', *containers])
        r.run(['docker', 'container', 'rm', *containers])


def rollback_point(action, path, compose, operation=None):
    path = Path(path)
    if action == 'create':
        r.durable_private_directory(path.parent)
        path.mkdir(mode=0o700, exist_ok=False)
        r.private_directory(path)
        r.sync_directory(path.parent)
        running = (operation['previous_running'] if operation is not None else
                   compose('ps', '--services', '--status', 'running').split())
        installed = compose.services()
        writers = [s for s in r.SERVICES if s in installed]
        record = {'protocol': 1, 'kit_commit': r.kit_commit(), 'image_pins': r.image_pins(compose.kit),
                  'running': running, 'project': compose.name, 'images': compose.images(), 'volumes': {}, 'files': {},
                  'operation': operation_fields(operation) if operation is not None else None}
        manifest_attempted = False
        try:
            r.stop_services(compose, writers)
            if 'postgres' in installed:
                with (path / 'database.dump').open('xb') as dump:
                    compose('exec', '-T', 'postgres', 'pg_dump', '-U', 'paperclip', '-d', 'paperclip',
                            '--format=custom', '--no-owner', '--no-acl', output=dump)
                # This must never happen until pg_dump has completed successfully.
                r.stop_services(compose, ['postgres'])
            for name, identity in volume_map(compose).items():
                source = Path(identity['mountpoint'])
                destination = path / (name + '.tar')
                r.run(['tar', '--numeric-owner', '--acls', '--xattrs', '-cf', destination, '-C', source, '.'])
                record['volumes'][name] = identity
                record['files'][destination.name] = r.digest(destination)
            if 'postgres' in installed:
                record['files']['database.dump'] = r.digest(path / 'database.dump')
            for name in record['files']:
                with (path / name).open('rb') as stream:
                    os.fsync(stream.fileno())
            manifest_attempted = True
            r.atomic_json(path / 'rollback.json', record)
        except BaseException:
            r.hold_signals()
            # If publication was attempted, invalidate it durably before any
            # writer restarts. An uncertain fsync must leave writers fenced.
            if manifest_attempted:
                try:
                    (path / 'rollback.json').unlink(missing_ok=True)
                    r.sync_directory(path)
                except BaseException:
                    print('ops-alert: rollback point invalidation failed; writers remain stopped', file=sys.stderr)
                    raise
            try:
                shutil.rmtree(path)
                r.sync_directory(path.parent)
            except BaseException:
                print('ops-alert: rollback point cleanup failed', file=sys.stderr)
            if operation is not None:
                try:
                    journal('preparation-restarting', **operation_fields(operation))
                except BaseException:
                    # No manifest exists, or its invalidation is already durable.
                    # A state write failure cannot prevent this safe restart.
                    print('ops-alert: preparation restart journal failed', file=sys.stderr)
            try:
                if running:
                    r.restart_services(compose, running)
            except BaseException:
                print('ops-alert: previous stack restart failed after rollback-point failure', file=sys.stderr)
                raise
            if operation is not None:
                try:
                    journal('prepare-failed', **operation_fields(operation))
                except BaseException:
                    print('ops-alert: preparation completion journal failed', file=sys.stderr)
            raise
        return record
    r.private_directory(path)
    record = read_point(path, operation, compose.name)
    if operation is None and record.get('operation') is not None:
        r.fail('Operation-bound points require sfctl recover')
    if record['kit_commit'] != r.kit_commit() or record['image_pins'] != r.image_pins(compose.kit):
        r.fail('Check out the previous kit before restoring its rollback point')
    if any(r.digest(path / name) != value for name, value in record['files'].items()):
        r.fail('Rollback checksum mismatch')
    current = volume_map(compose, record['volumes'])
    if any(current.get(name) != item for name, item in record['volumes'].items()):
        r.fail('Rollback volume inventory changed')
    fence_project(compose)
    # Candidate-only volumes are outside the recorded recovery inventory.
    for name in record['volumes']:
        destination = Path(current[name]['mountpoint'])
        for entry in destination.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        # Archives are local, private, hashed files generated by this kit.
        r.run(['tar', '--extract', '--file', path / (name + '.tar'), '--directory', destination,
               '--numeric-owner', '--same-owner', '--acls', '--xattrs'])
    for identity in current.values():
        r.run(['sync', '-f', identity['mountpoint']])
    if 'database.dump' in record['files']:
        compose('up', '-d', '--no-deps', '--wait', '--wait-timeout', '180', 'postgres')
        # Paperclip's schema exceeds PostgreSQL's default lock budget when
        # cleaned and recreated in one transaction. Writers stay stopped;
        # any restore error leaves the stack stopped for operator recovery.
        with (path / 'database.dump').open('rb') as dump:
            compose('exec', '-T', 'postgres', 'pg_restore', '--clean', '--if-exists',
                    '--exit-on-error', '--no-owner', '--no-acl',
                    '-U', 'paperclip', '-d', 'paperclip', input_file=dump)
    if 'database.dump' in record['files']:
        compose('exec', '-T', 'postgres', 'psql', '-X', '-v', 'ON_ERROR_STOP=1', '-U', 'paperclip',
                '-d', 'paperclip', '-c', 'CHECKPOINT')
    if 'database.dump' in record['files'] and 'postgres' not in record['running']:
        compose('stop', '--timeout', '90', 'postgres')
    if operation is not None:
        # This is durable before application writers can accept new data. Even
        # if the child/parent dies or health fails, never replay these archives.
        journal('restored-services-started', **operation_fields(operation))
    if record['running']:
        compose('up', '-d', '--build', '--no-deps', '--wait', '--wait-timeout', '300', *record['running'])
    return record


def read_point(point, operation=None, project=None):
    record = json.loads(r.read_private(Path(point) / 'rollback.json'))
    if (not isinstance(record, dict) or record.get('protocol') != 1 or not isinstance(record.get('files'), dict)
            or not isinstance(record.get('volumes'), dict) or not record['volumes']
            or not isinstance(record.get('running'), list)
            or any(not isinstance(service, str) for service in record['running'])
            or len(set(record['running'])) != len(record['running'])
            or not set(record['running']) <= {'postgres', *r.SERVICES}
            or (project is not None and record.get('project') != project)):
        r.fail('Invalid rollback manifest')
    expected = {name + '.tar' for name in record['volumes']}
    if 'database.dump' in record['files']:
        expected.add('database.dump')
    if (set(record['files']) != expected
            or any(not re.fullmatch(r'[a-z_]+', name) for name in record['volumes'])
            or any(not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{64}', value)
                   for value in record['files'].values())):
        r.fail('Invalid rollback file inventory')
    if operation is not None:
        # Path relocation is allowed; the operation identity must remain exact.
        binding = record.get('operation')
        keys = ('previous_sha', 'candidate_sha', 'run_id', 'operation_id', 'previous_running')
        if (not isinstance(binding, dict) or any(key not in operation or binding.get(key) != operation[key] for key in keys)
                or record['running'] != operation['previous_running']
                or record.get('kit_commit') != operation['previous_sha']):
            r.fail('Rollback point does not belong to this operation')
    return record


def validate_point(point, operation, project=None):
    if operation['phase'] in ('restored-services-started', 'preparation-restarting'):
        # Only inventory is needed past the barrier; archives may be unavailable.
        if Path(point).resolve() != Path(operation['rollback_point']).resolve():
            r.fail('Cannot change rollback point after the no-replay barrier')
        return
    if operation['phase'] == 'creating-rollback-point' and not (Path(point) / 'rollback.json').exists():
        if Path(point).absolute() != Path(operation['rollback_point']).absolute():
            r.fail('Cannot relocate an incomplete rollback point')
        return
    read_point(point, operation, project)


def read_operation():
    operation = json.loads(r.read_private(STATE / 'last-op.json'))
    if operation.get('operation') != 'upgrade' or operation.get('phase') not in RECOVERY_PHASES:
        r.fail('Recovery requires an unresolved upgrade')
    if (operation.get('protocol') != 1
            or any(not isinstance(operation.get(key), str) or not re.fullmatch(pattern, operation[key])
                   for key, pattern in (('previous_sha', r'[a-f0-9]{40}'), ('candidate_sha', r'[a-f0-9]{40}'),
                                        ('run_id', r'[A-Za-z0-9_-]{1,255}'), ('operation_id', r'[a-f0-9]{64}')))
            or not isinstance(operation.get('rollback_point'), str)
            or not Path(operation['rollback_point']).is_absolute()
            or not isinstance(operation.get('previous_running'), list)
            or any(not isinstance(service, str) or service not in ('postgres', *r.SERVICES)
                   for service in operation['previous_running'])
            or len(set(operation['previous_running'])) != len(operation['previous_running'])):
        r.fail('Invalid upgrade journal identity or inventory')
    return operation


def recover_point(point, compose):
    operation = read_operation()
    validate_point(point, operation, compose.name)
    if operation['phase'] in ('restored-services-started', 'preparation-restarting'):
        journal(operation['phase'], **operation_fields(operation))
        if operation['previous_running']:
            r.restart_services(compose, operation['previous_running'])
        if operation['phase'] == 'preparation-restarting':
            journal('prepare-failed', **operation_fields(operation))
            return None
        return operation
    operation['rollback_point'] = str(point)
    if operation['phase'] == 'creating-rollback-point' and not (Path(point) / 'rollback.json').exists():
        if 'previous_running' not in operation:
            r.fail('Interrupted preparation has no previous running-service inventory')
        journal('preparation-restarting', **operation_fields(operation))
        if operation['previous_running']:
            r.restart_services(compose, operation['previous_running'])
        journal('prepare-failed', **operation_fields(operation))
        return
    return rollback_point('restore', point, compose, operation=operation)


def require_resolved_upgrade_for_startup():
    r.require_no_service_operation()
    path = STATE / 'last-op.json'
    if path.exists():
        record = json.loads(r.read_private(path))
        if record.get('operation') == 'upgrade' and record.get('phase') not in RESOLVED_PHASES:
            r.fail('Recover the interrupted upgrade before changing service startup')


def check_interrupted_backup(record):
    if (record.get('kit_path') != str(KIT.resolve())
            or not isinstance(record.get('previous_running'), list)
            or any(service not in ('postgres', *r.SERVICES) for service in record['previous_running'])
            or set(record.get('containers', {})) != set(record['previous_running'])):
        r.fail('Interrupted backup inventory mismatch')


def recover_service_operation():
    path = STATE / 'service-op.json'
    record = r.interrupted_operation(path)
    if record is None:
        return False
    if record['operation'] == 'backup':
        check_interrupted_backup(record)
        compose = r.Compose(KIT, record['project'])
        for service, container in record['containers'].items():
            if compose.container(service) != container:
                r.fail('Interrupted backup container generation changed')
        # A killed Compose client may leave its backup CLI writing the home.
        # Remove only this generation's one-offs before application startup.
        ids = r.run(['docker', 'container', 'ls', '--all', '--quiet', '--filter',
                     'label=com.docker.compose.project=' + record['project'], '--filter',
                     'label=com.docker.compose.oneoff=True', '--filter',
                     'label=org.software-factory.recovery-run=' + record['run_id']]).split()
        if ids:
            r.run(['docker', 'rm', '--force', '--volumes', *ids])
        try:
            r.remove_interrupted_stage(record)
        except BaseException:
            print('ops-alert: interrupted backup plaintext cleanup failed', file=sys.stderr)
            # Cleanup cannot skip the required restart once one-offs are gone.
            r.restart_services(compose, record['previous_running'])
            raise
        r.restart_services(compose, record['previous_running'])
    else:
        r.recover_restore(record)
        return True
    r.atomic_json(path, {**record, 'phase': 'complete'})
    return True


def source_remote():
    """The repository to fetch the kit from. A kit installed by hand has no file and uses upstream."""
    try:
        descriptor = os.open(SOURCE_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        stream = os.fdopen(descriptor, 'rb')  # refuses a directory
    except FileNotFoundError:
        return 'https://github.com/agenticcodingops/software-factory.git'
    except OSError:
        r.fail(f'{SOURCE_FILE} cannot be read safely')
    with stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            r.fail(f'{SOURCE_FILE} must be a root-owned file that others cannot write')
        value = stream.read(256).decode('ascii', 'replace')
    if not re.fullmatch(SOURCE_PATTERN, value):
        r.fail(f'{SOURCE_FILE} must hold one line with a repository as owner/name')
    return 'https://github.com/' + value.rstrip('\n') + '.git'


def fetch_checkout(temporary, sha):
    remote = source_remote()
    r.run(['git', 'init', temporary])
    r.run(['git', '-C', temporary, 'fetch', '--depth=1', remote, sha])
    r.run(['git', '-C', temporary, 'checkout', '--detach', 'FETCH_HEAD'])
    if r.run(['git', '-C', temporary, 'rev-parse', 'HEAD']).strip() != sha:
        r.fail('Fetched kit SHA mismatch')


def checkout(sha):
    if not re.fullmatch(r'[a-f0-9]{40}', sha):
        r.fail('Require a full kit commit SHA')
    INSTALL.mkdir(mode=0o755, parents=True, exist_ok=True)
    if INSTALL.stat().st_uid != 0 or INSTALL.stat().st_mode & 0o022:
        r.fail('Installation directory must be root-owned and not writable by others')
    destination = INSTALL / ('kit-' + sha)
    if not destination.exists():
        temporary = Path(tempfile.mkdtemp(prefix='.kit-', dir=INSTALL))
        try:
            # Code is bind-mounted into containers with unprivileged users.
            # Keep the host's private umask for secrets and operation state.
            private_umask = os.umask(0o022)
            try:
                fetch_checkout(temporary, sha)
            finally:
                os.umask(private_umask)
            os.chmod(temporary, 0o755)
            os.rename(temporary, destination)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    kit = destination / 'hosting/paperclip-hermes/kit'
    if r.run(['git', '-C', destination, 'rev-parse', 'HEAD']).strip() != sha:
        r.fail('Existing checkout SHA mismatch')
    if r.run(['git', '-C', destination, 'status', '--porcelain', '--untracked-files=no']).strip():
        r.fail('Existing checkout has modified tracked files')
    return kit


def copy_secrets(source, destination):
    if source.resolve() != destination.resolve():
        r.private_directory(source / '.secrets')
        for path in (source / '.secrets').iterdir():
            if path.is_symlink() or not path.is_file():
                r.fail('Secrets transfer requires regular files')
            atomic_secret(destination / '.secrets' / path.name, path.read_bytes(),
                          mode=0o644 if path.name.endswith('.pub') else 0o600)
        values = settings(destination)
        values['KIT_IMAGE_TAG'] = r.kit_image_tag(destination)
        atomic_secret(destination / '.secrets/compose.env', ''.join(f'{k}={v}\n' for k, v in values.items()).encode())


def activate(kit):
    temporary = INSTALL / '.current'
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(kit)
    os.replace(temporary, INSTALL / 'current')
    r.sync_directory(INSTALL)


def require_recovery_support(kit):
    try:
        help_text = r.run(['python3', kit / 'kit-control.py', 'recover-locked', '--help'], cwd=kit)
        if '--lock-fd' not in help_text or '--point' not in help_text:
            r.fail('Locked recovery command is unavailable')
    except (r.RecoveryError, OSError):
        r.fail('Previous kit cannot run recover-locked; pre-WP3 upgrades are unsupported. '
               'Follow the pre-WP3 migration in the kit README before upgrading')


def names_provider():
    # v0.10.1 and older kits refuse these names in compose.env, so they are there only for another provider than OpenAI.
    return any(name.strip() in ('HERMES_PROVIDER', 'HERMES_AZURE_RESOURCE') for name in settings())


def require_provider_support(kit, start=''):
    if names_provider() and not (kit / 'container/hermes-providers.py').is_file():
        r.fail('That release supports only OpenAI for Hermes, and this host uses another provider. Remove HERMES_PROVIDER '
               'and HERMES_AZURE_RESOURCE from .secrets/compose.env, set HERMES_MODEL to an OpenAI model, run '
               'sfctl secret set openai-api-key, ' + start + 'then repeat')


def upgrade(sha, run_id, lock_fd):
    r.require_no_service_operation()
    if not re.fullmatch(r'[a-f0-9]{40}', sha):
        r.fail('Require a full candidate kit commit SHA')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,255}', run_id):
        r.fail('Invalid operation ID')
    source_remote()  # refuse a bad source file here: the fetch comes only after the stack has stopped
    point = ROLLBACK_ROOT / run_id
    # Retained snapshots belong to earlier operations, even after rollback.
    # Check before replacing the journal; include dangling symlinks.
    if os.path.lexists(point):
        r.fail('Rollback path already exists; choose a new operation ID')
    if (STATE / 'last-op.json').exists():
        prior = json.loads(r.read_private(STATE / 'last-op.json'))
        if prior.get('operation') == 'upgrade' and prior.get('phase') not in RESOLVED_PHASES:
            r.fail('Resolve the previous upgrade/handoff before another upgrade')
    compose = r.Compose(KIT, 'paperclip-hermes')
    r.durable_private_directory(point.parent)
    if shutil.disk_usage(point.parent).free < required_space(compose):
        r.fail('Insufficient free space: require twice volumes plus dump estimate, plus 10 percent')
    previous = r.kit_commit()
    if previous == 'unknown':
        r.fail('Previous kit commit is unknown')
    if r.kit_modified() is not False:
        r.fail('Previous kit must match its recorded commit before upgrade')
    previous_kit = checkout(previous)
    require_recovery_support(previous_kit)
    if names_provider():
        # Here nothing has stopped yet. Only this kit can remove the old key: a rollback restores a home without it instead.
        require_provider_support(checkout(sha), 'run sudo ./bootstrap.sh /data (this start removes the old key from the '
                                 'Hermes home), ')
    compose.preserve_build_images()
    fields = {'previous_sha': previous, 'candidate_sha': sha, 'rollback_point': str(point), 'run_id': run_id,
              'previous_running': compose('ps', '--services', '--status', 'running').split(),
              'operation_id': secrets.token_hex(32)}
    journal('creating-rollback-point', **fields)
    rollback_point('create', point, compose, operation=fields)
    journal('installing', **fields)
    try:
        candidate = checkout(sha)
        copy_secrets(KIT, candidate)
        # The project remains stable across checkout directory names.
        candidate_compose = r.Compose(candidate, compose.name)
        candidate_compose('pull', '--ignore-buildable')
        candidate_compose('up', '-d', '--build', '--wait', '--wait-timeout', '300')
        r.run(['bash', candidate / 'health.sh'], cwd=candidate)
        activate(candidate)
        journal('healthy-awaiting-handoff', **fields)
    except BaseException:
        try:
            # Already hold op.lock: the child inherits only this explicit fd.
            previous_kit = checkout(previous)
            copy_secrets(KIT, previous_kit)
            activate(previous_kit)
            r.run(['python3', previous_kit / 'kit-control.py', 'recover-locked', '--point', point, '--lock-fd', str(lock_fd)], cwd=previous_kit, pass_fds=(lock_fd,))
            journal('rolled-back', **fields)
        except BaseException:
            # A child can fail after restarting writers (including its health
            # check). Preserve its durable barrier against replaying old data.
            current = json.loads(r.read_private(STATE / 'last-op.json'))
            if current.get('phase') not in NO_REPLAY_PHASES:
                with suppress(Exception):
                    fence_project(compose)
                journal('rollback-failed', **fields)
            print('ops-alert: rollback failed; use the off-site blob in last-backup.json for approved ph-restore', file=sys.stderr)
            raise
        r.fail('Candidate failed health; previous kit and data restored')


def start_services():
    # Docker does not start an 'unless-stopped' container after a reboot when
    # 'compose stop' stopped it, and a successful pre-stop backup leaves the
    # writers stopped that way. Start only what that backup stopped: a final
    # backup, a restore or an operator's own stop stays as it is. One backup
    # allows one start, so a service stopped by hand afterwards stays stopped.
    compose = r.Compose(KIT, 'paperclip-hermes')
    proof = r.pre_stop_services(compose)
    used = STATE / 'services-started.json'
    if set(compose('ps', '--services', '--status', 'running').split()) >= set(compose.services()):
        if proof is not None:
            r.atomic_json(used, proof[0])
        print('All services already run')
        return
    if proof is None or used.exists() and json.loads(r.read_private(used)) == proof[0]:
        print('No pre-stop backup stopped these services; nothing started')
        return
    require_resolved_upgrade_for_startup()
    if 'KIT_MESSAGING_OFF' in settings():
        # Also the state a ph-move fence leaves: its source must not run beside the destination.
        r.fail('Messaging is off (restore or move fence); the services stay stopped')
    r.restart_services(compose, proof[1])
    r.atomic_json(used, proof[0])
    print('Started the services that the last pre-stop backup stopped')


def probe(command):
    try:
        return r.run(command).strip()
    except (r.RecoveryError, ValueError):
        return None


def health(expected=None):
    checks = {}
    installed = []
    try:
        compose = r.Compose(KIT, 'paperclip-hermes')
        rows = compose('ps', '--format', 'json').strip()
        data = json.loads(rows) if rows.startswith('[') else [json.loads(line) for line in rows.splitlines()]
        installed = compose.services() if expected is None else expected
        observed = [row.get('Service') for row in data]
        checks['compose'] = (len(observed) == len(installed)
                             and len(observed) == len(set(observed))
                             and set(observed) == set(installed)
                             and all(row.get('Health') == 'healthy' for row in data)
                             and (bool(installed) or expected == []))
        if expected == []:
            # A stopped recovery inventory has no application routes to probe.
            result = {'healthy': checks['compose'], 'checks': checks}
            print(json.dumps(result, separators=(',', ':')))
            return checks['compose']
        if 'paperclip' in installed:
            health_url = ('fetch("http://127.0.0.1:3100/api/health", {headers: {host: process.env.PAPERCLIP_ALLOWED_HOSTNAMES}})'
                          if expected is not None and 'caddy' not in installed else 'fetch("https://paperclip.caddy/api/health")')
            checks['paperclip'] = compose('exec', '-T', 'paperclip', 'node', '-e',
                health_url + '.then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))') == ''
            checks['migration_journal'] = bool(r.schema_state(compose).get('applied'))
        if 'hermes' in installed and (expected is None or 'caddy' in installed):
            status = compose('exec', '-T', 'caddy', 'curl', '--silent', '--show-error',
                             '--resolve', 'caddy:443:127.0.0.1',
                             '--cacert', '/public-ca/root.crt', '--output', '/dev/null',
                             '--write-out', '%{http_code}', 'https://caddy/health/detailed')
            checks['hermes_tls_401'] = status.strip() == '401'
    except (r.RecoveryError, ValueError, KeyError, TypeError, AttributeError):
        checks['application'] = False
    counters = probe(['iptables', '-w', '-L', 'DOCKER-USER', '-v', '-n', '-x'])
    drops = [line for line in (counters or '').splitlines() if ' DROP ' in line]
    checks['metadata_rules'] = (any('169.254.169.254' in line for line in drops)
        and all(any('168.63.129.16' in line and 'dpt:' + port in line for line in drops)
                for port in ('80', '32526')))
    checks['metadata_drop_counters'] = [line.split()[:2] for line in (counters or '').splitlines() if 'DROP' in line][:3]
    daemon = DOCKER_DAEMON
    try:
        checks['docker_ipv6_off'] = json.loads(daemon.read_text()).get('ipv6') is False
    except (OSError, ValueError, AttributeError):
        checks['docker_ipv6_off'] = False
    hostname = settings().get('TAILSCALE_HOSTNAME')
    checks['tailscale_serve'] = bool(hostname) and bool(installed) and routes_saved(installed, hostname)
    # Only shown: a setting of Ubuntu must not refuse an upgrade.
    checks['security_updates'] = security_updates()
    ok = all(value for key, value in checks.items() if key not in ('metadata_drop_counters', 'security_updates'))
    result = {'healthy': ok, 'checks': checks}
    encoded = json.dumps(result, separators=(',', ':'))
    if len(encoded.encode()) >= 4096:
        r.fail('Health output exceeded 4 KB')
    print(encoded)
    return ok


def secret_set(name, stdin=False):
    provider = next((key for key, item in r.providers.PROVIDERS.items() if item['secret'] == name), None)
    if name not in (*r.SECRET_NAMES, *r.providers.EXTRA_SECRETS, 'github-token'):
        r.fail('Unknown secret name')
    if not stdin and not sys.stdin.isatty():
        r.fail('Non-TTY stdin requires --stdin')
    if name in r.SECRET_NAMES and not provider:
        # Rollback data remains tied to the installed application key material.
        require_resolved_upgrade_for_startup()
    value = sys.stdin.buffer.read().rstrip(b'\n') if stdin else getpass.getpass('Secret: ').encode()
    if not value or b'\n' in value or b'\x00' in value:
        r.fail('Secret must be a nonempty single line')
    if name in r.SECRET_NAMES and not provider and not re.fullmatch(rb'[a-fA-F0-9]{64}', value):
        r.fail('Application secrets require a 32-byte hexadecimal value')
    if provider:
        problem = r.providers.key_problem(provider, value.decode(errors='replace'))
        if problem:
            r.fail(problem)
    if name == 'github-token':
        request = urllib.request.Request('https://api.github.com/', headers={
            'Authorization': 'Bearer ' + value.decode(), 'User-Agent': 'software-factory'})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                expiry = response.headers.get('github-authentication-token-expiration')
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise r.RecoveryError('GitHub rejected this token; nothing was stored') from None
            raise r.RecoveryError(f'GitHub answered with HTTP status {error.code}; nothing was stored, try again') from None
        except OSError:
            raise r.RecoveryError('The host cannot reach api.github.com; nothing was stored') from None
        if not expiry:
            r.fail('GitHub token has no real expiration header; use a fine-grained expiring token')
        try:
            # A numeric offset is valid too. The workflows read only the UTC form, so store that one.
            expires = r.datetime.strptime(re.sub(' UTC$', ' +0000', expiry), '%Y-%m-%d %H:%M:%S %z').astimezone(r.timezone.utc)
            if expires <= r._utcnow():
                r.fail('GitHub token is expired')
        except (ValueError, OverflowError):
            r.fail('Invalid GitHub token expiration header')
        expiry = expires.strftime('%Y-%m-%d %H:%M:%S UTC')
        r.atomic_json(STATE / 'github-token.json', {
            'expires_at': expiry, 'token_sha256': r.hashlib.sha256(value).hexdigest()})
    atomic_secret(KIT / '.secrets' / name, value + b'\n')


def github_token_matches(receipt):
    try:
        installed = r.read_private(KIT / '.secrets/github-token').rstrip(b'\n')
        return receipt.get('token_sha256') == r.hashlib.sha256(installed).hexdigest()
    except (OSError, r.RecoveryError):
        return False


def github_token_usable():
    # False when the receipt of secret_set names another token or a past expiry. A token without a receipt, or one whose
    # receipt has no expiry, proves nothing: it counts as set.
    path = STATE / 'github-token.json'
    if not path.exists():
        return True
    try:
        receipt = json.loads(r.read_private(path))
        expiry = receipt.get('expires_at')
        return github_token_matches(receipt) and (expiry is None or r.datetime.strptime(
            expiry, '%Y-%m-%d %H:%M:%S UTC').replace(tzinfo=r.timezone.utc) > r._utcnow())
    except (AttributeError, TypeError, ValueError):
        return False


def update_settings(**changes):
    values = settings()
    for key, value in changes.items():
        if value is None:
            values.pop(key, None)
        else:
            values[key] = value
    atomic_secret(KIT / '.secrets/compose.env', ''.join(f'{k}={v}\n' for k, v in values.items()).encode())


def decrypt_input():
    # Only ciphertext arrives on this path. No inherited environment or argv secret.
    r.private_file(HOST / 'delivery.key')
    with tempfile.TemporaryFile() as incoming:
        shutil.copyfileobj(sys.stdin.buffer, incoming)
        incoming.seek(0)
        return r.run(['age', '--decrypt', '--identity', HOST / 'delivery.key'], input_file=incoming)


def join_tailnet(receipt):
    evidence = json.loads(r.read_private(receipt))
    if (evidence.get('mode') != 'enforcing' or evidence.get('passed') is not True
            or evidence.get('applied') is not True or evidence.get('reviewed') is not True
            or not re.fullmatch(r'[a-f0-9]{64}', evidence.get('policy_sha256', ''))
            or evidence.get('applied_policy_sha256') != evidence['policy_sha256']):
        r.fail('Join requires reviewed, enforcing hardening with matching applied policy evidence')
    # The selected profiles, not the Compose model: a host prepared for a restore has no compose.env yet. Then both
    # apps get a route, and one that is not restored has nothing behind it. A bad selection fails before the join.
    profiles = r.Compose(KIT, 'paperclip-hermes').profiles
    key = decrypt_input().strip()
    # Issue 133: durable, on the data disk and before the join. From here on people can reach this host, so teardown
    # treats the disk as empty only when the receipts of a first install show this join and the host answers that no
    # application was ever started (issue 159). A join by any other workflow has no such receipts.
    r.atomic_json(STATE / 'join-started.json', {'protocol': 1, 'started_at': r.utc()})
    with tempfile.TemporaryDirectory(dir='/run') as directory:
        path = Path(directory) / 'join.key'
        atomic_secret(path, key.encode())
        r.run(['tailscale', 'up', '--auth-key=file:' + str(path), '--ssh', '--advertise-tags=tag:pcpilot'])
    serve_routes(profiles)
    # Issue 83 P-F: a receipt is single use. A failed join leaves it for the
    # rerun; a successful one consumes it, so a later join needs a new receipt.
    Path(receipt).unlink(missing_ok=True)
    print_tailnet_node()


def serve_routes(profiles):
    # While HTTPS certificates are off in the tailnet, 'tailscale serve' waits for them without a limit, or it prints a
    # link, saves no route and ends with exit 0. So limit the time and read the routes back.
    # https://github.com/tailscale/tailscale/blob/v1.104.7/cmd/tailscale/cli/serve_legacy.go (enableFeatureInteractive)
    if not (all(probe(['timeout', '--kill-after=5', '60', 'tailscale', 'serve', '--bg', '--https=' + port, target]) is not None
                for service, (port, target) in SERVE_ROUTES.items() if service in profiles) and routes_saved(profiles)):
        r.fail('Tailscale did not save the HTTPS routes; check that HTTPS certificates are on, on the DNS page of the '
               'Tailscale admin console, then repeat this step')


def routes_saved(services, hostname=None):
    # True when Tailscale serves every app of `services`. Without a hostname, any name of this host counts.
    try:
        config = json.loads(probe(['tailscale', 'serve', 'status', '--json']) or '{}')
        return all(config.get('TCP', {}).get(port, {}).get('HTTPS') is True
                   and any(site.get('Handlers', {}).get('/', {}).get('Proxy') == target
                           for name, site in config.get('Web', {}).items()
                           if (name == hostname + ':' + port if hostname else name.endswith(':' + port)))
                   for service, (port, target) in SERVE_ROUTES.items() if service in services)
    except (ValueError, TypeError, AttributeError):
        return False


def tailnet_status():
    try:
        return json.loads(r.run(['tailscale', 'status', '--json']))
    except Exception:
        return None


def tailnet_node(status, joined=False):
    # (node ID, DNS name), or None for a missing or malformed value: the status
    # field names are unverified (live probe Q-F). With joined, only a node that
    # runs with this kit's tag counts.
    try:
        node = status['Self']['ID']
        name = status['Self']['DNSName']
        if not isinstance(node, str) or not isinstance(name, str):
            return None
        name = name[:-1] if name.endswith('.') else name
        if (not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', node)
                or not re.fullmatch(r'[a-z0-9-]+\.[a-z0-9.-]+\.ts\.net', name)
                or joined and (status['BackendState'] != 'Running' or 'tag:pcpilot' not in list(status['Self']['Tags']))):
            return None
    except Exception:
        return None
    return node, name


def joined_node():
    # The joined node, or None only when tailscaled itself reports that this host is not logged in: ph-deploy then makes
    # a join key. NeedsLogin is also the state of a new installation. NoState and Starting pass, so ask again for a while;
    # every other answer, or none, proves nothing and must not lead to a second key.
    # https://github.com/tailscale/tailscale/blob/main/ipn/backend.go (State)
    for attempt in range(7):
        if attempt:
            time.sleep(5)
        status = tailnet_status()
        found = tailnet_node(status, joined=True)
        if found or isinstance(status, dict) and status.get('BackendState') == 'NeedsLogin':
            return found
    r.fail('Tailscale reports neither a logged-out host nor a running node with tag:pcpilot; check tailscale status')


def print_tailnet_node():
    # Issue 83 P-U: best effort. The workflow records this node so a destroy
    # can delete exactly this device. An unusable status prints nothing and
    # never fails the join; no record simply means no automatic delete.
    found = tailnet_node(tailnet_status())
    if found:
        print(json.dumps({'tailnet_node_id': found[0], 'dns_name': found[1]}, separators=(',', ':')))


def join_receipt(policy_sha256, applied_policy_sha256, run_id):
    # Issue 83 P-F: the approved workflow's attestation that the policy it
    # linted is the policy it applied and read back. The host cannot verify the
    # tailnet policy before it joins; this is a procedural interlock, not a
    # boundary against root. /run is tmpfs: never in a backup, gone at reboot.
    if (not isinstance(policy_sha256, str) or not re.fullmatch(r'[a-f0-9]{64}', policy_sha256)
            or not isinstance(applied_policy_sha256, str)
            or not re.fullmatch(r'[a-f0-9]{64}', applied_policy_sha256)):
        r.fail('Require lowercase SHA-256 policy hashes')
    if not isinstance(run_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,255}', run_id):
        r.fail('Invalid operation ID')
    if policy_sha256 != applied_policy_sha256:
        r.fail('The applied policy does not match the linted policy')
    record = {'protocol': 1, 'mode': 'enforcing', 'passed': True, 'applied': True, 'reviewed': True,
              'policy_sha256': policy_sha256, 'applied_policy_sha256': applied_policy_sha256,
              'run_id': run_id, 'issued_at': r.utc()}
    path = r.LOCK_DIR / JOIN_RECEIPT
    atomic_secret(path, json.dumps(record, separators=(',', ':')).encode(), mode=0o600)
    print(json.dumps({'path': str(path), 'policy_sha256': policy_sha256}, separators=(',', ':')))
    return record


def fetch_staged(account, name, sha256):
    # Issue 83 P-S: only inside a staged restore, whose ephemeral identity
    # (restore-key-ephemeral) decrypts the staged archive. The read SAS arrives
    # only on stdin, encrypted to the delivery key; never on argv, env or logs.
    if (not re.fullmatch(r'[a-z0-9]{3,24}', account) or not re.fullmatch(r.STAGED_NAME, name)
            or not re.fullmatch(r'[0-9a-f]{64}', sha256)):
        r.fail('Invalid staged archive arguments')
    r.private_file(r.LOCK_DIR / 'restore.key')
    url = r.read_sas_url(decrypt_input().strip(), account, name)
    result = r.download_staged(url, name, sha256)
    print(json.dumps(result, separators=(',', ':')))
    return result


def superseded_point(path, completed, before):
    # Issue 126: true only when the point's own manifest binds it to another
    # upgrade of this project and was written before the completed one's.
    try:
        r.private_directory(path)
        record = read_point(path, project='paperclip-hermes')
        binding = record['operation']
        return (binding['run_id'] == path.name and re.fullmatch(r'[A-Za-z0-9_-]{1,255}', path.name) is not None
                and all(re.fullmatch(r'[a-f0-9]{40}', binding[key]) for key in ('previous_sha', 'candidate_sha'))
                and re.fullmatch(r'[a-f0-9]{64}', binding['operation_id']) is not None
                and binding['operation_id'] != completed['operation_id']
                and record['kit_commit'] == binding['previous_sha']
                and record['running'] == binding['previous_running']
                and (path / 'rollback.json').lstat().st_mtime_ns < before)
    except Exception:
        return False


def remove_point(path):
    # The manifest goes last, so a retry still recognises a half-deleted point.
    for entry in path.iterdir():
        if entry.name == 'rollback.json':
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    r.sync_directory(path)
    shutil.rmtree(path)


def restore_abort():
    # Issue 123: a restore that was cut off leaves its one-use key next to the archive that key decrypts.
    # Runs under the operation lock, so no restore is using them, and an interrupted one is never replayed with them.
    # Safe to repeat.
    (r.LOCK_DIR / 'restore.key').unlink(missing_ok=True)
    if r.STAGED_DIR.exists():
        r.private_directory(r.STAGED_DIR)
        for path in r.STAGED_DIR.iterdir():
            if not stat.S_ISREG(path.lstat().st_mode):
                r.fail('Unexpected entry in the staged restore directory')
            path.unlink()
        r.sync_directory(r.STAGED_DIR)
    path = STATE / 'service-op.json'
    record = json.loads(r.read_private(path)) if path.exists() else {}
    # Recovery of an unresolved restore still needs the previous secrets, and removes the copies itself.
    if record.get('operation') != 'restore' or record.get('phase') == 'complete':
        r.remove_activation_copies()
    print(json.dumps({'restore': 'discarded'}, separators=(',', ':')))


def restore_check():
    # Read-only. ph-restore asks before it continues after an import: starting services without the restored volumes
    # would create empty ones. The records are written just before the journal completes; until then recovery still
    # undoes the restore.
    path = STATE / 'service-op.json'
    service = json.loads(r.read_private(path)) if path.exists() else {}
    settled = service.get('operation') != 'restore' or service.get('phase') == 'complete'
    path = STATE / 'last-restore.json'
    record = json.loads(r.read_private(path)) if path.exists() else {}
    recorded = record.get('volumes_sha256')
    restored = settled and record.get('activated') is True and recorded is not None and recorded == r.volumes_digest(r.PROJECT)
    print(json.dumps({'restored': restored}, separators=(',', ':')))


def restore_clear():
    # The operator deleted the restored project: its records must not refuse the next restore, or stand for its data.
    # Safe to repeat; after a crash between two steps, the record that is left still refuses.
    path = STATE / 'service-op.json'
    if not path.exists() or json.loads(r.read_private(path)).get('operation') != 'backup':
        r.require_no_service_operation()
    # Issue 201: sfctl recover needs the containers of an interrupted backup. With the whole project gone there is no
    # service left to start, so only its private staging and its open records remain.
    interrupted = r.interrupted_operation(path)
    if interrupted is not None:
        check_interrupted_backup(interrupted)
        if interrupted['project'] != r.PROJECT:
            r.fail('The interrupted backup belongs to another Compose project; nothing was cleared')
    path = STATE / 'last-op.json'
    last = json.loads(r.read_private(path)) if path.exists() else {}
    if last.get('operation') == 'upgrade' and last.get('phase') not in RESOLVED_PHASES:
        r.fail('Recover the interrupted upgrade before clearing a restore')
    if r.project_exists(r.PROJECT):
        r.fail('The project ' + r.PROJECT + ' still has containers, volumes or networks; nothing was cleared')
    if interrupted is not None:
        r.remove_interrupted_stage(interrupted)
        r.fail_last_operation('backup')
        r.atomic_json(STATE / 'service-op.json', {**interrupted, 'phase': 'complete'})
        print('The interrupted backup is closed as failed; its private staging is deleted.', file=sys.stderr)
    r.remove_activation_copies()
    r.drop_restore_evidence()
    if last.get('operation') == 'restore':
        path.unlink()
        r.sync_directory(STATE)
    print(json.dumps({'restore': 'cleared'}, separators=(',', ':')))


def prune_rollback_points(record):
    # The completed upgrade's own point stays until the next upgrade completes.
    # Never fails the completion; the next completed upgrade retries. No ops-alert
    # line: ph-deploy would open a rollback-failed issue for a healthy host.
    try:
        keep = Path(record['rollback_point'])
        if keep.parent != ROLLBACK_ROOT:
            r.fail('the completed upgrade has no rollback point')
        r.private_directory(ROLLBACK_ROOT)
        r.private_directory(keep)
        read_point(keep, record, 'paperclip-hermes')
        before = (keep / 'rollback.json').lstat().st_mtime_ns
        unproven = 0
        for path in sorted(ROLLBACK_ROOT.iterdir()):
            if path.name == keep.name:
                continue
            if superseded_point(path, record, before):
                remove_point(path)
                print('Removed older rollback point ' + path.name, file=sys.stderr)
            else:
                unproven += 1
        r.sync_directory(ROLLBACK_ROOT)
        if unproven:
            print(f'Kept {unproven} other entries in {ROLLBACK_ROOT}: not proven to belong to an older upgrade', file=sys.stderr)
    except Exception as failure:
        print('Warning: older rollback points were not pruned: ' + type(failure).__name__, file=sys.stderr)


def complete_upgrade(sha, operation_id):
    # Issue 83 P-E: end the rollback window of a healthy, handed-off upgrade.
    r.require_no_service_operation()
    if not isinstance(sha, str) or not re.fullmatch(r'[a-f0-9]{40}', sha):
        r.fail('Require a full candidate kit commit SHA')
    if not isinstance(operation_id, str) or not re.fullmatch(r'[a-f0-9]{64}', operation_id):
        r.fail('Invalid upgrade operation ID')
    path = STATE / 'last-op.json'
    if not path.exists():
        r.fail('No upgrade journal to complete')
    record = json.loads(r.read_private(path))
    if (record.get('operation') == 'upgrade' and record.get('phase') == 'complete'
            and record.get('candidate_sha') == sha and record.get('operation_id') == operation_id):
        prune_rollback_points(record)
        print(json.dumps({'journal': 'complete'}, separators=(',', ':')))
        return record
    if record.get('operation') != 'upgrade' or record.get('phase') != 'healthy-awaiting-handoff':
        r.fail('Completion requires an upgrade awaiting handoff')
    record = read_operation()
    if record['candidate_sha'] != sha or record['operation_id'] != operation_id:
        r.fail('Completion does not match the recorded upgrade')
    if r.kit_commit() != sha or r.kit_modified() is not False:
        r.fail('Completion requires the installed kit at the candidate commit, unmodified')
    # Health prints its own JSON line; keep stdout to the one completion line.
    with redirect_stdout(sys.stderr):
        healthy = health()
    if not healthy:
        r.fail('Completion requires a healthy stack')
    # Here and not in upgrade(): the kit before this one runs that. Never fails the completion.
    try_install_slices()
    completed = journal('complete', **operation_fields(record), completed_at=r.utc())
    prune_rollback_points(completed)
    print(json.dumps({'journal': 'complete'}, separators=(',', ':')))
    return completed


def prepare_config():
    values = settings()
    values['KIT_IMAGE_TAG'] = r.kit_image_tag(KIT)
    profiles = values.setdefault('COMPOSE_PROFILES', 'paperclip,hermes').split(',')
    if not profiles or not set(profiles) <= {'paperclip', 'hermes'}:
        r.fail('Invalid COMPOSE_PROFILES')
    for name, key in r.SECRET_NAMES.items():
        path = KIT / '.secrets' / name
        legacy = 'HERMES_GATEWAY_KEY' if key == 'API_SERVER_KEY' else key
        if not path.exists():
            value = values.get(legacy) or ('' if name == 'openai-api-key' else secrets.token_hex(32))
            if value:
                atomic_secret(path, value.encode() + b'\n')
        values.pop(legacy, None)
    # An older kit refuses this name, so OpenAI stays without it.
    if values.get('HERMES_PROVIDER') == 'openai':
        del values['HERMES_PROVIDER']
    provider = r.providers.PROVIDERS.get(values.get('HERMES_PROVIDER', 'openai'))  # validate-env refuses another name
    # Missing optional service credentials still need files for Compose config.
    # They remain empty until sfctl delivers the human secret for that service.
    for name in (*r.SECRET_NAMES, *([provider['secret']] if provider else [])):
        path = KIT / '.secrets' / name
        if not path.exists():
            atomic_secret(path, b'')
    atomic_secret(KIT / '.secrets/compose.env', ''.join(f'{k}={v}\n' for k, v in values.items()).encode())


# Security updates install by themselves, but by default Ubuntu does not reboot for them:
# https://documentation.ubuntu.com/server/how-to/software/automatic-updates/#reboots
# Its own reboot goes through shutdown(8) of root, which ignores the block inhibitors of systemd, so it can cut off a backup,
# a restore or an upgrade (issue 222). paperclip-hermes-reboot.timer reboots instead. This file replaces the one of v0.11.0.
REBOOT_SETTINGS = b'''// Written by sfctl configure-host. paperclip-hermes-reboot.timer reboots instead.
Unattended-Upgrade::Automatic-Reboot "false";
'''


def reboot_minute(backup_minute):
    # A nightly backup may run for 2 hours and 15 minutes (its service unit), and its timer does not catch up when the host
    # is just starting. So a reboot at most 15 minutes before or 3 hours after the start of the backup moves to 3 hours
    # after that start. Without this, a backup that always runs at 04:00 would stop every reboot.
    minute = 4 * 60
    if (minute + 15 - backup_minute) % 1440 < 195:
        minute = (backup_minute + 180) % 1440
    return minute


def install_slices():
    # Issue 213: with both applications, each one may use at most the share of the memory in its slice file. One application
    # has no other one to protect, so it gets no limit. A host prepared for a restore has no compose.env yet and gets none
    # either; the workflow runs 'sfctl messaging' after the restore, which sets it. Containers that run keep running.
    # systemd turns the share into bytes at each load, so it follows the size of the VM.
    values = settings()
    both = bool(values) and {'paperclip', 'hermes'} <= set(values.get('COMPOSE_PROFILES', 'paperclip,hermes').split(','))
    for path in sorted((KIT / 'systemd').glob('sfkit*.slice')):
        text = path.read_text()
        if not both:
            text = re.sub(r'(?m)^MemoryMax=.*$', 'MemoryMax=infinity', text)
        atomic_write(UNITS / path.name, text.encode(), 0o644)
    r.run(['systemctl', 'daemon-reload'])


def try_install_slices():
    # For commands whose own result must not depend on the limits. 'sfctl configure-host' tries again.
    try:
        install_slices()
    except r.Interrupted:
        raise
    except Exception as failure:
        print('Warning: the memory limits were not installed: ' + type(failure).__name__, file=sys.stderr)


def memory_status():
    # limit_mib is null while a slice has no limit or no container, and when the file cannot be read. The counts are null when the journal cannot be read.
    # 'journalctl -k' reads only the current boot, and most hosts are off at night. The kernel prints at most 10 of these
    # lines in 5 seconds, so a count can be too low.
    kills = {'paperclip': 0, 'hermes': 0, 'other': 0}
    try:
        with tempfile.TemporaryFile() as lines:
            r.run(['timeout', '10', 'journalctl', '_TRANSPORT=kernel', '--since=-7d', '--output=cat', '--no-pager'], output=lines)
            lines.seek(0)
            for line in lines:
                if line.startswith(b'oom-kill:'):
                    found = re.search(rb'task_memcg=/sfkit\.slice/sfkit-(paperclip|hermes)\.slice/', line)
                    kills[found.group(1).decode() if found else 'other'] += 1
    except r.Interrupted:
        raise
    except (r.RecoveryError, OSError):
        kills = dict.fromkeys(kills)
    result = {name: {'killed_7d': count} for name, count in kills.items()}
    for name in ('paperclip', 'hermes'):
        try:
            limit = int((CGROUP / f'sfkit.slice/sfkit-{name}.slice/memory.max').read_text()) // 1048576
        except (OSError, ValueError):
            limit = None
        result[name]['limit_mib'] = limit
    return result


def security_updates():
    # Ubuntu installs its security updates when the setting and the main switch are on, the package is there and its timer
    # runs. A main switch without a value is on.
    value = probe(['apt-config', 'dump', '--format', '%v%n', 'APT::Periodic::Unattended-Upgrade'])
    return (value not in (None, '', '0') and probe(['apt-config', 'dump', '--format', '%v%n', 'APT::Periodic::Enable']) not in (None, '0')
            and probe(['systemctl', 'is-enabled', 'apt-daily-upgrade.timer']) == 'enabled'
            and probe(['dpkg-query', '--show', '--showformat=${db:Status-Status}', 'unattended-upgrades']) == 'installed')


def host_config():
    return json.loads((HOST / 'config.json').read_text()) if (HOST / 'config.json').exists() else {}


def write_host_config(config):
    atomic_secret(HOST / 'config.json', json.dumps(config, separators=(',', ':')).encode() + b'\n')


def update_status():
    # The record of paperclip-hermes-update.service: how its last run ended, when, when a run was last complete, when the first run
    # was, and how many packages it left out because they are held.
    try:
        record = json.loads(r.read_private(STATE / 'last-update.json'))
    except (r.RecoveryError, OSError, ValueError):
        record = {}
    try:
        docker = host_config().get('docker_updates', True)
    except (OSError, ValueError):
        docker = None  # status must still report
    return {**{key: record.get(key) for key in ('result', 'at', 'current_at', 'first_at', 'held')}, 'docker': docker,
            'security_updates': security_updates(), 'reboot_waits': REBOOT_REQUIRED.exists()}


def configure_host(prepare_only=False, keep_timer=False):
    config = host_config()
    zone = config.get('timezone', 'Etc/UTC')
    if not re.fullmatch(r'[A-Za-z0-9_+/-]+', zone) or '..' in zone:
        r.fail('Invalid timezone')
    r.run(['timedatectl', 'set-timezone', zone])
    shutdown = config.get('shutdown_time', '22:00')
    if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', shutdown):
        r.fail('Invalid shutdown_time')
    hours, minutes = map(int, shutdown.split(':'))
    backup_minute = (hours * 60 + minutes - 45) % 1440
    reboot = reboot_minute(backup_minute)
    # The update of Docker and Tailscale comes one hour before the reboot. At its next start, a server that was off does it.
    atomic_write(SBIN / 'paperclip-hermes-update', (KIT / 'systemd/paperclip-hermes-update.py').read_bytes(), 0o755)
    for unit, minute in (('paperclip-hermes-backup', backup_minute), ('paperclip-hermes-reboot', reboot),
                         ('paperclip-hermes-update', (reboot - 60) % 1440)):
        timer = (KIT / f'systemd/{unit}.timer').read_text()
        timer = re.sub(r'OnCalendar=.*', f'OnCalendar=*-*-* {minute//60:02}:{minute%60:02}:00 {zone}', timer)
        for name, text in ((unit + '.timer', timer), (unit + '.service', (KIT / f'systemd/{unit}.service').read_text())):
            destination = UNITS / name
            destination.write_text(text)
            destination.chmod(0o644)
    install_slices()  # also loads the units above
    # The timer comes first: a run that stops in between leaves both ways to reboot, never none.
    r.run(['systemctl', 'enable', '--now', 'paperclip-hermes-reboot.timer'])
    atomic_write(APT_CONF / REBOOT_CONF, REBOOT_SETTINGS, 0o644)
    # This does not start an update now: a timer with Persistent=true counts from the first time that it is on.
    r.run(['systemctl', 'enable', '--now', 'paperclip-hermes-update.timer'])
    if not security_updates():
        print('Warning: the automatic security updates of Ubuntu are off', file=sys.stderr)
    if keep_timer:
        return
    if not prepare_only and (HOST / 'backup.env').exists():
        r.backup_settings(HOST / 'backup.env', KIT)
        r.run(['systemctl', 'enable', '--now', 'paperclip-hermes-backup.timer'])
    else:
        r.run(['systemctl', 'disable', '--now', 'paperclip-hermes-backup.timer'])


def configure_install(args):
    # The settings of a first install, before bootstrap.sh. Safe to repeat: ph-deploy runs it in every first-install run
    # and once more after the join. It reports only the names of the secrets that a person still has to set.
    values = {name: getattr(args, name) for name in INSTALL_SETTINGS}
    for name, pattern in INSTALL_SETTINGS.items():
        if not re.fullmatch(pattern, values[name]):
            r.fail('Invalid --' + name.replace('_', '-'))
    chosen = {name: getattr(args, name) for name in INSTALL_PROVIDER_SETTINGS}
    for name, pattern in INSTALL_PROVIDER_SETTINGS.items():
        if chosen[name] is not None and not re.fullmatch(pattern, chosen[name]):
            r.fail('Invalid --' + name.replace('_', '-'))
    provider = chosen['hermes_provider'] or 'openai'
    problem = r.providers.problem(provider, chosen['hermes_azure_resource'] or '')
    if problem:
        r.fail(problem)
    # bootstrap.sh follows and starts the applications: 'sfctl recover' needs the containers of a backup that was cut off.
    if r.interrupted_operation(STATE / 'service-op.json') is not None:
        r.fail('A backup or restore was cut off; run sfctl recover first')
    write_host_config({name: value for name, value in host_config().items() if name == 'docker_updates'}
                      | {name: values[name] for name in ('target', 'vm_id', 'timezone', 'shutdown_time')})
    update_settings(COMPOSE_PROFILES=values['apps'], FIXTURE_REPOSITORY=values['fixture_repository'],
                    HERMES_MODEL=values['hermes_model'], HERMES_PROVIDER=provider if provider != 'openai' else None,
                    HERMES_AZURE_RESOURCE=chosen['hermes_azure_resource'])
    # Proves the time zone. bootstrap.sh turns the backup timer on; on a host where it already did, the timer stays on,
    # because this run can still stop before it reaches bootstrap.sh.
    configure_host(keep_timer=True)
    found = joined_node()
    if found:
        serve_routes(r.Compose(KIT, 'paperclip-hermes').profiles)
        update_settings(TAILSCALE_HOSTNAME=found[1])
        # A join that was cut off after 'tailscale up' leaves its single-use receipt.
        (r.LOCK_DIR / JOIN_RECEIPT).unlink(missing_ok=True)
    missing = []
    api_key = r.providers.PROVIDERS[provider]['secret']
    for name in ('github-token', *([api_key] if 'hermes' in values['apps'] else [])):
        try:
            value = r.read_private(KIT / '.secrets' / name).decode(errors='replace').strip()
        except r.RecoveryError:
            missing.append(name)
            continue
        # bootstrap.sh refuses such a key as well, but not for OpenAI.
        if name == api_key and provider != 'openai' and r.providers.key_problem(provider, value):
            missing.append(name)
    if 'github-token' not in missing and not github_token_usable():
        missing.insert(0, 'github-token')
    print(json.dumps({'hostname': found[1] if found else None, 'missing': missing}, separators=(',', ':')))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('prepare-config')
    cmd = sub.add_parser('configure-host')
    cmd.add_argument('--prepare-only', action='store_true')
    sub.add_parser('health')
    sub.add_parser('status')
    for name in ('upgrade',):
        cmd = sub.add_parser(name)
        cmd.add_argument('sha')
        cmd.add_argument('--run-id', required=True)
    cmd = sub.add_parser('complete-upgrade')
    cmd.add_argument('sha')
    cmd.add_argument('--operation-id', required=True)
    cmd = sub.add_parser('fetch-staged')
    cmd.add_argument('--account', required=True)
    cmd.add_argument('--name', required=True)
    cmd.add_argument('--sha256', required=True)
    cmd = sub.add_parser('join-receipt')
    cmd.add_argument('--policy-sha256', required=True)
    cmd.add_argument('--applied-policy-sha256', required=True)
    cmd.add_argument('--run-id', required=True)
    for name in ('rollback', 'recover', 'recover-locked'):
        cmd = sub.add_parser(name)
        cmd.add_argument('--point', type=Path)
        if name == 'recover-locked':
            cmd.add_argument('--lock-fd', type=int, required=True)
    cmd = sub.add_parser('secret')
    cmd.add_argument('action', choices=['set'])
    cmd.add_argument('name')
    cmd.add_argument('--stdin', action='store_true')
    sub.add_parser('start-services')
    cmd = sub.add_parser('docker-updates')
    cmd.add_argument('mode', choices=['on', 'off'])
    sub.add_parser('claim-url')
    sub.add_parser('set-backup-credential')
    sub.add_parser('delivery-recipient')
    sub.add_parser('tailnet-node')
    sub.add_parser('restore-key-ephemeral')
    sub.add_parser('restore-abort')
    sub.add_parser('restore-check')
    sub.add_parser('restore-clear')
    cmd = sub.add_parser('set-hostname')
    cmd.add_argument('hostname')
    cmd = sub.add_parser('messaging')
    cmd.add_argument('mode', choices=['on', 'off'])
    cmd = sub.add_parser('configure-install')
    for name in INSTALL_SETTINGS:
        cmd.add_argument('--' + name.replace('_', '-'), required=True)
    for name in INSTALL_PROVIDER_SETTINGS:
        cmd.add_argument('--' + name.replace('_', '-'))
    cmd = sub.add_parser('join-tailnet')
    cmd.add_argument('--policy-receipt', type=Path, required=True)
    args = parser.parse_args()
    if os.geteuid() != 0:
        r.fail('Run sfctl as root')
    os.umask(0o077)
    for number in r.SIGNALS:
        r.signal.signal(number, r.interrupted)
    if args.command == 'health':
        return 0 if health() else 1
    if args.command == 'status':
        result = {}
        # last-restore (the restore evidence) is always a key, null when absent: its presence marks a kit that records it.
        # The same holds for join-started (issue 133).
        # service-op comes first. A recovery that runs meanwhile marks last-op failed before it closes the journal, so a
        # closed journal here never goes with the result of a restore that was undone.
        for name in ('service-op', 'last-op', 'last-backup', 'github-token', 'last-restore', 'join-started'):
            path = STATE / (name + '.json')
            result[name] = json.loads(r.read_private(path)) if path.exists() else None
        # Teardown treats any Docker volume as application data, also when the stack was started by hand and left no
        # record. null means that Docker did not answer; status must still report then, so the call is bounded.
        volumes = probe(['timeout', '30', 'docker', 'volume', 'ls', '--quiet'])
        result['docker-volumes'] = None if volumes is None else bool(volumes)
        receipt = result['github-token']
        if receipt is not None:
            result['github-token'] = {'expires_at': receipt.get('expires_at') if github_token_matches(receipt) else None}
        # Issue 127: the workflow checks this key before it asks this kit for restore.sh --activate and restore-abort.
        result['restore-activate'] = True
        result['memory'] = memory_status()
        result['updates'] = update_status()
        # Compact: Azure returns only 4 KB of the output.
        print(json.dumps(result, separators=(',', ':')))
        return 0
    # Every mutation shares the operation lock. recover-locked is internal:
    # parent retains the lock while synchronously invoking previous code.
    if args.command == 'recover-locked':
        import fcntl
        info = os.fstat(args.lock_fd)
        expected = (r.LOCK_DIR / 'op.lock').stat()
        if (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
            r.fail('Recovery requires the inherited operation lock')
        fcntl.flock(args.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        operation = read_operation()
        restored = recover_point(args.point, r.Compose(KIT, 'paperclip-hermes'))
        if restored is not None:
            if not health(operation['previous_running']):
                r.fail('Restored stack is unhealthy')
            journal('rolled-back', **operation_fields(read_operation()))
        return 0
    if args.command == 'start-services':
        r.wait_for_update()
    with r.locked() as lock_fd:
        if args.command == 'prepare-config':
            prepare_config()
        elif args.command == 'configure-host':
            configure_host(args.prepare_only)
        elif args.command == 'configure-install':
            configure_install(args)
        elif args.command == 'secret':
            secret_set(args.name, args.stdin)
        elif args.command == 'upgrade':
            upgrade(args.sha, args.run_id, lock_fd)
        elif args.command in ('rollback', 'recover'):
            if args.command == 'recover' and recover_service_operation():
                return 0
            record = read_operation()
            point = (args.point or Path(record['rollback_point'])).resolve()
            validate_point(point, record, 'paperclip-hermes')
            record['rollback_point'] = str(point)
            previous = checkout(record['previous_sha'])
            require_provider_support(previous)
            copy_secrets(KIT, previous)
            activate(previous)
            r.run(['python3', previous / 'kit-control.py', 'recover-locked', '--point', record['rollback_point'], '--lock-fd', str(lock_fd)], pass_fds=(lock_fd,))
            current = json.loads(r.read_private(STATE / 'last-op.json'))
            if current.get('phase') != 'prepare-failed':
                journal('rolled-back', **operation_fields(record))
        elif args.command == 'set-backup-credential':
            text = decrypt_input()
            # Validate before replacing an existing usable credential.
            with tempfile.TemporaryDirectory(dir=HOST) as directory:
                path = Path(directory) / 'backup.env'
                atomic_secret(path, text.encode())
                public_key, _ = r.backup_settings(path, KIT)
                # Shape alone does not validate an age recipient's checksum or
                # X25519 point. Encrypt an empty payload before replacement.
                with tempfile.TemporaryFile() as encrypted:
                    r.run(['age', '--encrypt', '--recipient', public_key], output=encrypted)
                atomic_secret(HOST / 'backup.env', text.encode())
        elif args.command == 'tailnet-node':
            print_tailnet_node()
        elif args.command == 'delivery-recipient':
            r.private_file(HOST / 'delivery.key')
            print(r.run(['age-keygen', '-y', HOST / 'delivery.key']).strip())
        elif args.command == 'restore-abort':
            restore_abort()
        elif args.command == 'restore-check':
            restore_check()
        elif args.command == 'restore-clear':
            restore_clear()
        elif args.command == 'restore-key-ephemeral':
            directory = Path('/run/paperclip-hermes')
            directory.mkdir(mode=0o700, exist_ok=True)
            path = directory / 'restore.key'
            if path.exists():
                r.fail('A restore identity already exists')
            r.run(['age-keygen', '-o', path])
            os.chmod(path, 0o600)
            print(r.run(['age-keygen', '-y', path]).strip())
        elif args.command == 'set-hostname':
            require_resolved_upgrade_for_startup()
            if not re.fullmatch(r'[a-z0-9-]+\.[a-z0-9.-]+\.ts\.net', args.hostname):
                r.fail('Require a MagicDNS FQDN')
            update_settings(TAILSCALE_HOSTNAME=args.hostname)
            r.Compose(KIT, 'paperclip-hermes')('up', '-d', '--wait')
        elif args.command == 'messaging':
            require_resolved_upgrade_for_startup()
            update_settings(KIT_MESSAGING_OFF='1' if args.mode == 'off' else None)
            try_install_slices()  # a restore can bring other applications than the host was prepared for
            r.Compose(KIT, 'paperclip-hermes')('up', '-d', '--wait')
        elif args.command == 'docker-updates':
            write_host_config(host_config() | {'docker_updates': args.mode == 'on'})
        elif args.command == 'start-services':
            start_services()
        elif args.command == 'claim-url':
            text = r.Compose(KIT, 'paperclip-hermes')('logs', '--no-color', 'paperclip')
            urls = re.findall(r'https?://[^\s]+/[^\s]*claim[^\s]*', text)
            if not urls:
                r.fail('No claim URL available')
            print(urls[-1])
        elif args.command == 'join-tailnet':
            join_tailnet(args.policy_receipt)
        elif args.command == 'complete-upgrade':
            complete_upgrade(args.sha, args.operation_id)
        elif args.command == 'join-receipt':
            join_receipt(args.policy_sha256, args.applied_policy_sha256, args.run_id)
        elif args.command == 'fetch-staged':
            fetch_staged(args.account, args.name, args.sha256)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:
        print(*r.report_failure(error), sep='\n', file=sys.stderr)
        sys.exit(1)

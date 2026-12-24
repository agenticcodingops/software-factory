"""Container acceptance: real pinned Paperclip/PostgreSQL/Caddy, tar, age, OpenSSL and Git.

Run through ci/kit-e2e.sh on a Docker-capable root Linux runner. No cloud,
GitHub credential, tailnet or model API call is used. The two fixture commits
use the source commit's identity, without changing any Git configuration.
"""
import importlib.util
import json
import os
import re
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch
import warnings

import pytest
import yaml

SOURCE = Path(__file__).resolve().parents[1]
REPO = SOURCE.parents[2]


def run(*args, **kwargs):
    if str(args[0]) == 'git' and 'env' not in kwargs:
        kwargs['env'] = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        kwargs['env'].update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    return subprocess.run(list(map(str,args)), check=True, capture_output=True, text=True, **kwargs).stdout.strip()


def load(kit):
    spec=importlib.util.spec_from_file_location('e2e_control', kit/'kit-control.py')
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def installation():
    # Restore's root-owned-parent contract deliberately excludes /tmp.
    with tempfile.TemporaryDirectory(prefix='sf-kit-e2e-',dir='/root') as directory:
        root=Path(directory)
        old=root/'previous'
        shutil.copytree(SOURCE,old)
        # A local auth boundary for the TLS client regression; no Hermes API call.
        caddyfile = old / 'Caddyfile'
        caddyfile.write_text(caddyfile.read_text().replace('https://caddy {',
                             'https://caddy {\n\trespond /health/detailed 401'))
        run('git','init',old)
        author=run('git','-C',REPO,'log','-1','--format=%an%n%ae').splitlines()
        env={**{key: value for key, value in os.environ.items() if not key.startswith('GIT_')},
             'GIT_CONFIG_GLOBAL':os.devnull,'GIT_CONFIG_NOSYSTEM':'1','GIT_AUTHOR_NAME':author[0],'GIT_AUTHOR_EMAIL':author[1],
             'GIT_COMMITTER_NAME':author[0],'GIT_COMMITTER_EMAIL':author[1]}
        run('git','-C',old,'add','.')
        run('git','-C',old,'commit','-m','test: previous kit fixture',env=env)
        previous=run('git','-C',old,'rev-parse','HEAD')
        candidate=root/'candidate'
        run('git','clone','--no-hardlinks',old,candidate)
        # A real code/config delta: restoring under this commit must fail its
        # byte comparison, whereas the original commit succeeds.
        with (candidate/'Caddyfile').open('a') as stream:
            stream.write('\n# Candidate release fixture.\n')
        config = yaml.safe_load((candidate / 'compose.yaml').read_text())
        config['volumes']['candidate_only'] = {}
        config['services']['candidate_writer'] = {
            'image': config['services']['postgres']['image'],
            'entrypoint': ['/bin/sh', '-c'],
            'command': ['while true; do echo candidate >> /shared/candidate-writes; sleep 0.1; done'],
            'volumes': ['paperclip:/shared'], 'network_mode': 'none',
        }
        config['services']['caddy']['volumes'].append('candidate_only:/candidate-only')
        (candidate / 'compose.yaml').write_text(yaml.safe_dump(config))
        run('git','-C',candidate,'add','Caddyfile','compose.yaml')
        run('git','-C',candidate,'commit','-m','test: candidate kit fixture',env=env)
        candidate_sha=run('git','-C',candidate,'rev-parse','HEAD')
        (root/'installation').mkdir()
        control=load(old)
        r=control.r
        (old/'.secrets').mkdir(mode=0o700)
        (old/'.secrets/compose.env').write_text('COMPOSE_PROFILES=paperclip\nTAILSCALE_HOSTNAME=fixture.example.ts.net\nFIXTURE_REPOSITORY=fixture-owner/fixture\nHERMES_MODEL=fixture-model\n')
        (old/'.secrets/compose.env').chmod(0o600)
        with patch.object(control,'KIT',old):
            control.prepare_config()
        for name in ('github-token','sandbox_ed25519','sandbox_ed25519.pub'):
            control.atomic_secret(old/'.secrets'/name,secrets.token_hex(32).encode())
        compose=r.Compose(old,'paperclip-hermes')
        with patch.object(r,'STATE_DIR',root/'state'),patch.object(control,'STATE',root/'state'),patch.object(control,'ROLLBACK_ROOT',root/'rollback'):
            try:
                compose('up','-d','--wait','--wait-timeout','300')
                compose('exec','-T','postgres','psql','-U','paperclip','-d','paperclip','-c',
                        "CREATE TABLE wp3_sentinel (value text); INSERT INTO wp3_sentinel VALUES ('previous');")
                yield root,old,candidate,previous,candidate_sha,control,compose
            finally:
                for name in ('paperclip-hermes','sf-e2e-restored','sf-e2e-wrong'):
                    with patch.object(compose,'name',name):
                        try:
                            compose('down','--volumes','--remove-orphans')
                        except r.RecoveryError:
                            pass
                # The previous Compose file cannot remove the candidate-only volume.
                for project in ('paperclip-hermes', 'sf-e2e-restored', 'sf-e2e-wrong'):
                    candidate_volume = project + '_candidate_only'
                    if run('docker', 'volume', 'ls', '--quiet', '--filter', 'name=^' + candidate_volume + '$'):
                        run('docker', 'volume', 'rm', candidate_volume)


def sentinel(compose):
    return compose('exec','-T','postgres','psql','-XAt','-U','paperclip','-d','paperclip','-c','SELECT value FROM wp3_sentinel').strip()


def container_status(compose):
    raw = compose('ps', '--format', 'json').strip()
    # Compose releases emit either a JSON array or one JSON object per line.
    return json.loads(raw) if raw.startswith('[') else [json.loads(line) for line in raw.splitlines()]


def test_caddy_tls_probe_supports_private_ca_and_rejects_untrusted_ca(installation):
    root,old,candidate,previous,candidate_sha,c,compose=installation
    # Exercise the exact health() command in the pinned Alpine image.
    probe = ['exec', '-T', 'caddy', 'curl', '--silent', '--show-error',
             '--resolve', 'caddy:443:127.0.0.1',
             '--cacert', '/public-ca/root.crt', '--output', '/dev/null',
             '--write-out', '%{http_code}', 'https://caddy/health/detailed']
    assert compose(*probe) == '401'
    # Caddy installs its own root into the system trust store at startup.
    # Use an independent CA and an empty CA directory for the negative probe.
    run('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
        '-keyout', root / 'untrusted.key', '-out', root / 'untrusted.crt',
        '-subj', '/CN=untrusted-e2e', '-days', '1')
    with (root / 'untrusted.crt').open('rb') as cert:
        compose('exec', '-T', 'caddy', 'sh', '-c', 'cat > /tmp/untrusted.crt', input_file=cert)
    compose('exec', '-T', 'caddy', 'mkdir', '/tmp/empty-ca')
    probe[probe.index('/public-ca/root.crt')] = '/tmp/untrusted.crt'
    probe[4:4] = ['--capath', '/tmp/empty-ca']
    with pytest.raises(c.r.RecoveryError):
        compose(*probe)


def test_caddy_sites_reject_hermes_and_sandbox_sni_host_requests(installation):
    root,old,candidate,previous,candidate_sha,c,compose=installation
    # Build the real Hermes/sandbox images and retain their production networks,
    # users and mounts. Idle entrypoints keep this network test off provider APIs.
    override = root / 'containment.yaml'
    override.write_text(yaml.safe_dump({'services': {
        service: {'init': True, 'entrypoint': ['/bin/sleep', 'infinity'], 'command': [],
                  'healthcheck': {'test': ['CMD', '/bin/true'], 'interval': '1s'}}
        for service in ('hermes', 'sandbox')
    }}))
    c.atomic_secret(old / '.secrets/openai-api-key', secrets.token_hex(32).encode())
    clients = c.r.Compose(old, compose.name)
    clients.profiles = ['--profile', 'paperclip', '--profile', 'hermes']
    clients.files = ['-f', 'compose.yaml', '-f', str(override)]
    clients('up', '-d', '--build', '--wait', '--wait-timeout', '300', 'hermes', 'sandbox')
    networks = json.loads(run('docker', 'inspect', '--format',
                             '{{json .NetworkSettings.Networks}}', compose.container('caddy')))
    assert set(networks) == {compose.name + '_tls', compose.name + '_gateway'}
    # Intended Paperclip client: verify TLS for both sites, including the Host
    # rewrite required by Paperclip's allowlist and the Hermes health auth boundary.
    compose('exec', '-T', 'paperclip', 'node', '-e', '''
        (async () => {
            for (const [url, status] of [
                ["https://paperclip.caddy/api/health", 200],
                ["https://caddy/health/detailed", 401]
            ]) {
                const response = await fetch(url);
                if (response.status !== status) throw Error(url + ": " + response.status);
            }
        })().catch(e => { console.error(e); process.exit(1); });
    ''')
    attack = '''
import socket, ssl, sys
ip, sni, host = sys.argv[1:]
try:
    with socket.create_connection((ip, 443), timeout=2) as connection:
        with ssl._create_unverified_context().wrap_socket(connection, server_hostname=sni) as tls:
            tls.sendall(("GET /api/health HTTP/1.1\\r\\nHost: " + host +
                         "\\r\\nConnection: close\\r\\n\\r\\n").encode())
            response = tls.recv(4096)
except OSError:
    print("blocked")
else:
    print("reachable: " + repr(response.split(b"\\r\\n", 1)[0]))
'''
    # Use explicit addresses: DNS failure must not masquerade as containment.
    # Forge SNI and Host independently on every non-loopback Caddy interface.
    for service in ('hermes', 'sandbox'):
        for network in networks.values():
            for sni in ('paperclip.caddy', 'caddy'):
                for host in ('paperclip.caddy', 'caddy'):
                    result = clients('exec', '-T', '--user', '10000:10000', service,
                                     '/opt/hermes/.venv/bin/python', '-c', attack,
                                     network['IPAddress'], sni, host).strip()
                    assert result == 'blocked', (service, network['IPAddress'], sni, host, result)


def test_upgrade_rollback(installation):
    root,old,candidate,previous,candidate_sha,c,compose=installation
    commands=[]
    original,details=c.r.run,c.r.running_details
    def still_running(compose,service):
        # Issue 168: a second stop hides the cause, so show it in the summary of a passing run too.
        text=details(compose,service)
        warnings.warn('issue 168: '+service+' ran after compose stop: '+text)
        return text
    def execute(args,**kwargs):
        commands.append(list(map(str,args)))
        if 'pg_dump' in args:
            assert set(compose('ps','--services','--status','running').split()) == {'postgres'}
        if str(args[0])=='bash' and str(args[1])==str(candidate/'health.sh'):
            compose('exec','-T','postgres','psql','-U','paperclip','-d','paperclip','-c',"UPDATE wp3_sentinel SET value='candidate-migration';")
            raise c.r.RecoveryError('Injected candidate health failure')
        if str(args[0]) == 'tar' and '--extract' in args:
            assert not original(['docker', 'container', 'ls', '--all', '--quiet', '--filter',
                                 'label=com.docker.compose.project=paperclip-hermes']).strip()
        if 'recover-locked' in args and '--help' not in args:
            # Invoke the previous checkout's actual restore implementation,
            # while the caller retains the real host operation lock.
            c.recover_point(Path(args[args.index('--point')+1]), compose)
            return ''
        return original(args,**kwargs)
    with patch.object(c,'checkout',side_effect=lambda sha: old if sha==previous else candidate), \
         patch.object(c,'INSTALL',root/'installation'),patch.object(c.r,'run',side_effect=execute), \
         patch.object(c.r,'running_details',side_effect=still_running), \
         c.r.locked() as lock_fd,pytest.raises(c.r.RecoveryError,match='previous kit and data restored'):
        c.upgrade(candidate_sha,'e2e-upgrade',lock_fd)
    assert run('docker', 'volume', 'ls', '--quiet', '--filter', 'name=^paperclip-hermes_candidate_only$')
    assert not run('docker', 'container', 'ls', '--all', '--quiet', '--filter',
                   'label=com.docker.compose.project=paperclip-hermes', '--filter',
                   'label=com.docker.compose.service=candidate_writer')
    assert sentinel(compose)=='previous'
    rows=container_status(compose)
    assert all(row['Health']=='healthy' for row in rows)
    assert json.loads((root/'state/last-op.json').read_text())['phase']=='rolled-back'
    dump=next(i for i,cmd in enumerate(commands) if 'pg_dump' in cmd)
    stop_db=next(i for i,cmd in enumerate(commands) if cmd[-4:]==['stop','--timeout','90','postgres'])
    archive=next(i for i,cmd in enumerate(commands) if cmd[0]=='tar' and '-cf' in cmd)
    assert dump<stop_db<archive
    compose('exec', '-T', 'postgres', 'psql', '-U', 'paperclip', '-d', 'paperclip', '-c',
            "UPDATE wp3_sentinel SET value='post-rollback-write';")
    before = (root / 'state/last-op.json').read_bytes()
    with patch.object(sys, 'argv', ['sfctl', 'upgrade', candidate_sha, '--run-id', 'e2e-upgrade']), \
         patch.object(c.os, 'umask'), patch.object(c.r.signal, 'signal'), \
         pytest.raises(c.r.RecoveryError, match='Rollback path already exists'):
        c.main()
    assert (root / 'state/last-op.json').read_bytes() == before
    assert sentinel(compose) == 'post-rollback-write'
    for command in ('rollback', 'recover'):
        with patch.object(sys, 'argv', ['sfctl', command]), \
             patch.object(c.os, 'umask'), patch.object(c.r.signal, 'signal'), \
             pytest.raises(c.r.RecoveryError, match='unresolved upgrade'):
            c.main()
        assert sentinel(compose) == 'post-rollback-write'


def test_dump_failure_keeps_old_stack_healthy(installation):
    root,old,candidate,previous,candidate_sha,c,compose=installation
    containers = {service: compose.container(service) for service in compose.services()}
    original=c.r.run
    def execute(args,**kwargs):
        if 'pg_dump' in args:
            raise c.r.RecoveryError('Injected pg_dump failure')
        assert not (str(args[0])=='tar' and '-cf' in args)
        return original(args,**kwargs)
    with patch.object(c.r,'run',side_effect=execute),pytest.raises(c.r.RecoveryError,match='pg_dump failure'):
        c.rollback_point('create',root/'failed-point',compose)
    assert sentinel(compose)=='previous'
    assert all(row['Health']=='healthy' for row in container_status(compose))
    assert not (root/'failed-point').exists()
    assert containers == {service: compose.container(service) for service in compose.services()}


def test_cross_version_restore(installation):
    root,old,candidate,previous,candidate_sha,c,compose=installation
    identity=root/'key'
    run('age-keygen','-o',identity)
    identity.chmod(0o600)
    recipient=run('age-keygen','-y',identity)
    uploads=root/'uploads';uploads.mkdir(mode=0o700)
    r=c.r
    backup_args = r.parser().parse_args(['backup','--local-dir',str(uploads),'--recipient',recipient,'--work-dir',str(root)])
    backup_args._track_service_operation = True
    r.backup(backup_args)
    archive=next(uploads.glob('*.age'))
    candidate_control=load(candidate)
    args=candidate_control.r.parser().parse_args(['restore','--fenced','--archive',str(archive),'--identity',str(identity),'--target',str(root/'wrong'),'--project','sf-e2e-wrong','--work-dir',str(root)])
    with pytest.raises(candidate_control.r.RecoveryError,match='different kit code'):
        candidate_control.r.restore(args)
    args=r.parser().parse_args(['restore','--fenced','--archive',str(archive),'--identity',str(identity),'--target',str(root/'restored'),'--project','sf-e2e-restored','--work-dir',str(root)])
    compose('stop','--timeout','90')
    args._track_service_operation = True
    r.restore(args)  # The backup's own commit, not the candidate's code.
    restored=r.Compose(root/'restored','sf-e2e-restored')
    assert sentinel(restored)=='previous'
    intent = json.loads((root / 'state/service-op.json').read_text())
    assert intent['phase'] == 'complete'
    for service in restored.services():
        assert run('docker', 'inspect', '--format', '{{index .Config.Labels "org.software-factory.recovery-run"}}',
                   restored.container(service)) == intent['run_id']
    assert 'KIT_MESSAGING_OFF=1' in (root/'restored/.secrets/compose.env').read_text()
    assert r.image_pins(root/'restored')==r.image_pins(old)

    restored_control = load(root / 'restored')
    assert restored_control.r.kit_commit() == previous
    assert restored_control.r.kit_modified() is False
    # Upgrade the restored installation and fail candidate health. Roll back
    # through a fresh checkout, which has no secrets until upgrade copies them.
    rollback_kit = root / 'rollback-kit'
    run('git', 'clone', '--no-hardlinks', old, rollback_kit)
    assert not (rollback_kit / '.secrets').exists()
    commands = restored_control.r.run
    compose_type = restored_control.r.Compose
    def execute(args, **kwargs):
        if str(args[0]) == 'bash' and str(args[1]) == str(candidate / 'health.sh'):
            restored('exec', '-T', 'postgres', 'psql', '-U', 'paperclip', '-d', 'paperclip',
                     '-c', "UPDATE wp3_sentinel SET value='restored-candidate';")
            raise restored_control.r.RecoveryError('Injected restored candidate health failure')
        if 'recover-locked' in args and '--help' not in args:
            previous_control = load(rollback_kit)
            with patch.object(previous_control, 'STATE', root / 'restored-state'):
                previous_control.recover_point(Path(args[args.index('--point') + 1]),
                                               compose_type(rollback_kit, 'sf-e2e-restored'))
            return ''
        return commands(args, **kwargs)
    with patch.object(restored_control, 'STATE', root / 'restored-state'), \
         patch.object(restored_control.r, 'STATE_DIR', root / 'restored-state'), \
         patch.object(restored_control, 'ROLLBACK_ROOT', root / 'restored-points'), \
         patch.object(restored_control, 'INSTALL', root / 'installation'), \
         patch.object(restored_control, 'checkout', side_effect=lambda sha: rollback_kit if sha == previous else candidate), \
         patch.object(restored_control.r, 'Compose', side_effect=lambda kit, project: compose_type(kit, 'sf-e2e-restored')), \
         patch.object(restored_control.r, 'run', side_effect=execute), \
         restored_control.r.locked() as lock_fd, \
         pytest.raises(restored_control.r.RecoveryError, match='previous kit and data restored'):
        restored_control.upgrade(candidate_sha, 'restored-upgrade', lock_fd)
    assert sentinel(compose_type(rollback_kit, 'sf-e2e-restored')) == 'previous'
    assert (rollback_kit / '.secrets/compose.env').read_bytes() == (root / 'restored/.secrets/compose.env').read_bytes()


def test_activated_restore_runs_from_the_installed_kit(installation):
    # Issue 127: the workflow's path. The host was prepared with its own generated secrets before the restore.
    root,old,candidate,previous,candidate_sha,c,compose=installation
    r=c.r
    identity=root/'activate-key'
    run('age-keygen','-o',identity)
    identity.chmod(0o600)
    recipient=run('age-keygen','-y',identity)
    uploads=root/'activate-uploads';uploads.mkdir(mode=0o700)
    backup_args=r.parser().parse_args(['backup','--local-dir',str(uploads),'--recipient',recipient,'--work-dir',str(root)])
    backup_args._track_service_operation=True
    r.backup(backup_args)
    archive=next(uploads.glob('*.age'))
    compose('stop','--timeout','90')
    kit=root/'prepared-kit'
    run('git','clone','--no-hardlinks',old,kit)
    control=load(kit)
    (kit/'.secrets').mkdir(mode=0o700)
    for source in (old/'.secrets').iterdir():
        data=source.read_bytes()
        if source.name=='postgres-password':
            data=secrets.token_hex(32).encode()
        control.atomic_secret(kit/'.secrets'/source.name,data)
    args=control.r.parser().parse_args(['restore','--fenced','--archive',str(archive),'--identity',str(identity),'--target',
        str(root/'activated'),'--project','sf-e2e-restored','--work-dir',str(root),'--activate'])
    args._track_service_operation=True
    # The fixture's own stack holds the managed project name, so this restore's project stands in for it.
    with patch.object(control.r,'STATE_DIR',root/'state'):
        with pytest.raises(control.r.RecoveryError,match='only the managed project'):
            control.r.restore(args)
        with patch.object(control.r,'PROJECT','sf-e2e-restored'):
            control.r.restore(args)
    assert not any((root/'activated').iterdir())
    # The copies of the switch are gone and the kit is unmodified, so sfctl can upgrade it.
    assert not list(kit.glob('.secrets-*'))
    assert control.r.kit_modified() is False
    assert (kit/'.secrets/postgres-password').read_bytes()==(old/'.secrets/postgres-password').read_bytes()
    assert 'KIT_MESSAGING_OFF=1' in (kit/'.secrets/compose.env').read_text()
    live=control.r.Compose(kit,'sf-e2e-restored')
    assert sentinel(live)=='previous'
    # What sfctl messaging, backups and upgrades do next: recreate the services from the installed kit.
    live('up','-d','--force-recreate','--wait','--wait-timeout','300')
    assert sentinel(live)=='previous'
    # sfctl restore-check recognizes the restored volumes after that.
    assert args._activated=={'activated':True,'volumes_sha256':control.r.volumes_digest('sf-e2e-restored')}
    assert args._activated['volumes_sha256']
    assert all(row['Health']=='healthy' for row in container_status(live))


def test_paperclip_tini_forwards_sigterm(installation):
    root,old,candidate,previous,candidate_sha,c,compose=installation
    container = compose.container('paperclip')
    compose('stop', '--timeout', '90', 'paperclip')
    state = json.loads(run('docker', 'inspect', container))[0]['State']
    assert state['ExitCode'] in (0, 143)  # No EPERM or forced SIGKILL.
    assert 'Operation not permitted' not in compose('logs', '--no-color', 'paperclip')


def test_recovery_barrier_resumes_exact_inventory_and_preserves_new_writes(installation):
    root, old, candidate, previous, candidate_sha, c, compose = installation
    compose('stop', 'caddy')
    running = compose('ps', '--services', '--status', 'running').split()
    assert set(running) == {'paperclip', 'postgres'}
    point = root / 'barrier-point'
    fields = dict(previous_sha=previous, candidate_sha=candidate_sha, rollback_point=str(point),
                  run_id='barrier', operation_id=secrets.token_hex(32), previous_running=running)
    c.journal('creating-rollback-point', **fields)
    c.rollback_point('create', point, compose, operation=fields)
    c.journal('installing', **fields)
    original = c.journal
    def die_before_start(phase, **values):
        result = original(phase, **values)
        if phase == 'restored-services-started':
            raise RuntimeError('process died before startup')
        return result
    with patch.object(c, 'journal', side_effect=die_before_start), pytest.raises(RuntimeError):
        c.recover_point(point, compose)
    assert set(compose('ps', '--services', '--status', 'running').split()) <= {'postgres'}
    # The barrier can resume without archives; it must never replay data again.
    shutil.rmtree(point)
    c.recover_point(point, compose)
    assert set(compose('ps', '--services', '--status', 'running').split()) == set(running)
    compose('exec', '-T', 'postgres', 'psql', '-U', 'paperclip', '-d', 'paperclip', '-c',
            "UPDATE wp3_sentinel SET value='acknowledged-after-barrier';")
    with patch.object(c, 'fence_project', side_effect=AssertionError('must not fence after barrier')):
        c.recover_point(point, compose)
    assert sentinel(compose) == 'acknowledged-after-barrier'
    assert set(compose('ps', '--services', '--status', 'running').split()) == {'paperclip', 'postgres'}


def test_recovery_starts_previous_build_after_candidate_retags_its_image():
    # Cheap distinct builds exercise the same image naming and startup retry
    # as Hermes, without a provider call or a second upstream Hermes download.
    with tempfile.TemporaryDirectory(prefix='sf-build-recovery-', dir='/root') as directory:
        root = Path(directory)
        c = load(SOURCE)
        base = yaml.safe_load((SOURCE / 'compose.yaml').read_text())['services']['postgres']['image']
        build_id = secrets.token_hex(16)
        models = []
        for generation in ('previous', 'candidate'):
            kit = root / generation
            (kit / '.secrets').mkdir(parents=True, mode=0o700)
            (kit / '.secrets/compose.env').write_text('COMPOSE_PROFILES=hermes\n')
            (kit / 'Dockerfile.hermes').write_text(
                'FROM ' + base + '\nLABEL test-run=' + build_id + '\nRUN echo ' + generation + ' > /generation\n')
            (kit / 'compose.yaml').write_text(yaml.safe_dump({
                'services': {'hermes': {
                    'image': 'software-factory-hermes:${KIT_IMAGE_TAG:-local}',
                    'build': {'context': '.', 'dockerfile': 'Dockerfile.hermes'},
                    'entrypoint': ['/bin/sleep', 'infinity'],
                    'healthcheck': {'test': ['CMD', '/bin/true'], 'interval': '1s'},
                    'volumes': ['hermes:/opt/data'],
                }}, 'volumes': {'hermes': {}},
            }))
            models.append(c.r.Compose(kit, 'sf-e2e-build-recovery'))
        old, candidate = models
        try:
            # Model an older upgrader which did not set the derived image tag.
            run('docker', 'compose', '--project-name', old.name, '--env-file', '.secrets/compose.env',
                'up', '-d', '--build', '--wait', cwd=old.kit,
                env={key: value for key, value in os.environ.items() if key != 'KIT_IMAGE_TAG'})
            previous_image = run('docker', 'inspect', '--format', '{{.Image}}', old.container('hermes'))
            reference = 'software-factory-hermes:' + old.image_tag
            assert not run('docker', 'image', 'ls', '--quiet', '--filter', 'reference=' + reference)
            old.preserve_build_images()
            assert run('docker', 'image', 'inspect', '--format', '{{.Id}}', reference) == previous_image
            candidate('up', '-d', '--build', '--wait')
            candidate_image = run('docker', 'inspect', '--format', '{{.Image}}', candidate.container('hermes'))
            assert previous_image != candidate_image
            c.fence_project(candidate)
            point = root / 'unavailable-archives'
            with patch.object(c, 'STATE', root / 'state'):
                c.journal('restored-services-started', previous_sha='a' * 40, candidate_sha='b' * 40,
                          rollback_point=str(point), run_id='build-retry', operation_id=secrets.token_hex(32),
                          previous_running=['hermes'])
                c.recover_point(point, old)
            assert run('docker', 'inspect', '--format', '{{.Image}}', old.container('hermes')) == previous_image
            assert old('exec', '-T', 'hermes', 'cat', '/generation').strip() == 'previous'
        finally:
            old('down', '--volumes', '--remove-orphans')


def test_claude_bundled_version_and_wrapper_refusal():
    script = SOURCE / 'container/claude-subscription.sh'
    version = re.search(r'^CLAUDE_CODE_VERSION=(\d+\.\d+\.\d+)$', script.read_text(), re.M).group(1)
    binary = re.search(r'^CLAUDE_BIN=(/[^\n]+)$', script.read_text(), re.M).group(1)
    image = yaml.safe_load((SOURCE / 'compose.yaml').read_text())['services']['paperclip']['image']
    base = ['docker', 'run', '--rm', '--network', 'none', '--user', '1000:1000',
            '-e', 'DISABLE_AUTOUPDATER=1', '-e', 'DISABLE_UPDATES=1']
    assert run(*base, '--entrypoint', binary, image, '--version') == version + ' (Claude Code)'
    result = subprocess.run([*base, '-v', str(script) + ':/usr/local/bin/claude-subscription:ro',
                             '-e', 'ANTHROPIC_API_KEY=fixture-not-a-key-1',
                             '--entrypoint', '/usr/local/bin/claude-subscription', image, '--version'],
                            text=True, capture_output=True, check=False)
    assert result.returncode == 2
    assert result.stderr == ('claude-subscription: refused: ANTHROPIC_API_KEY is set; '
                             'the subscription agent runs only without API or ACP credentials '
                             '(see the kit README, "Billing path per agent")\n')
    assert 'fixture-not-a-key-1' not in result.stdout + result.stderr

"""Container acceptance: real pinned Paperclip/PostgreSQL/Caddy, tar, age, OpenSSL and Git.

Run through ci/kit-e2e.sh on a Docker-capable root Linux runner. No cloud,
GitHub credential, tailnet or model API call is used. The two fixture commits
use the source commit's identity, without changing any Git configuration.
"""
import json
import os
import random
import re
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
import warnings

import pytest
import yaml

# pytest puts this directory on sys.path: https://docs.pytest.org/en/stable/explanation/pythonpath.html
from conftest import SOURCE, container_status, load, run, sentinel

DATASET_MIB = 50
DATASET_ROWS = 400_000


def seed_dataset(compose):
    # The same data in every run, so that the times of two runs compare. Nothing can compress random bytes.
    data = random.Random(40)
    path = compose.mount('paperclip', '/paperclip') / 'e2e-dataset'
    with path.open('xb') as stream:
        for _ in range(DATASET_MIB):
            stream.write(data.randbytes(1024 * 1024))
    compose('exec', '-T', 'postgres', 'psql', '-v', 'ON_ERROR_STOP=1', '-U', 'paperclip', '-d', 'paperclip', '-c',
            f'CREATE TABLE e2e_dataset AS SELECT n, md5(n::text) AS value FROM generate_series(1, {DATASET_ROWS}) AS n')
    return path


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


# Runs in the sandbox and prints the status of each answer. With the right key it sends only an empty task, so there is no model call.
HERMES_PROBE = '''
import http.client, json, sys
key, password = sys.argv[1:]
UPGRADE = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "A" * 22 + "=="}

def ask(port, path, headers, body=None):
    connection = http.client.HTTPConnection("hermes", port, timeout=10)
    connection.request("GET" if body is None else "POST", path, body, {"Content-Type": "application/json", **headers})
    response = connection.getresponse()
    text = "" if response.status == 101 else response.read().decode()
    return response.status, [line.split(";")[0] for line in response.headers.get_all("Set-Cookie") or []], text

found = {}
for case, word in (("no key", None), ("wrong key", "0" * 64), ("right key", key)):
    headers = {"Authorization": "Bearer " + word} if word else {}
    found[case] = {path: ask(8642, path, headers)[0] for path in ("/health", "/health/detailed", "/v1/models", "/api/sessions")}
    found[case].update({path: ask(8642, path, headers, "{}")[0] for path in ("/v1/chat/completions", "/v1/runs")})
for case, word in (("no sign-in", None), ("wrong password", "0" * 64), ("right password", password)):
    found[case], cookies = {}, []
    if word:
        login = json.dumps({"provider": "basic", "username": "operator", "password": word})
        found[case]["login"], cookies, _ = ask(9119, "/auth/password-login", {}, login)
    session = {"Cookie": "; ".join(cookies)}
    found[case].update({path: ask(9119, path, session)[0] for path in ("/api/health", "/", "/api/sessions", "/api/config")})
    status, _, text = ask(9119, "/api/auth/ws-ticket", session, "{}")
    ticket = json.loads(text)["ticket"] if status == 200 else "0"
    found[case]["/api/ws"] = ask(9119, "/api/ws?ticket=" + ticket, {**session, **UPGRADE})[0]
print(json.dumps(found))
'''


def check_hermes_asks_for_a_key_or_a_sign_in(clients):
    # Issue 276: the sandbox reaches both ports of Hermes without Caddy, so the key and the sign-in are the only barrier.
    key, password = ((clients.kit / '.secrets' / name).read_text().strip()
                     for name in ('hermes-gateway-key', 'hermes-dashboard-basic-auth-password'))
    found = json.loads(clients('exec', '-T', '--user', '10000:10000', 'sandbox', '/opt/hermes/.venv/bin/python', '-c',
                               HERMES_PROBE, key, password))
    # Hermes answers a few paths to everybody by design: /health of the API, and the paths in
    # hermes_cli/dashboard_auth/public_paths.py of its source, for example /api/health.
    no_key = {'/health': 200, '/health/detailed': 401, '/v1/models': 401, '/api/sessions': 401,
              '/v1/chat/completions': 401, '/v1/runs': 401}
    # The page redirects to the sign-in. /api/ws is the connection that controls the agent: 403 is a refusal, 101 opens it.
    no_session = {'/api/health': 200, '/': 302, '/api/sessions': 401, '/api/config': 401, '/api/ws': 403}
    assert found == {
        'no key': no_key,
        'wrong key': no_key,
        # 400: the key is accepted, but the task is empty.
        'right key': {**dict.fromkeys(no_key, 200), '/v1/chat/completions': 400, '/v1/runs': 400},
        'no sign-in': no_session,
        'wrong password': {'login': 401, **no_session},
        'right password': {'login': 200, **dict.fromkeys(no_session, 200), '/api/ws': 101},
    }


def test_caddy_sites_reject_hermes_and_sandbox_sni_host_requests(installation):
    root,old,candidate,previous,candidate_sha,c,compose=installation
    # Build the real Hermes/sandbox images and retain their production networks,
    # users and mounts. The sandbox is idle. Hermes runs with fake keys, and it
    # finds only the names of containers, so it cannot call a provider API.
    override = root / 'containment.yaml'
    override.write_text(yaml.safe_dump({'services': {
        'hermes': {'dns': ['127.0.0.1']},
        'sandbox': {'init': True, 'entrypoint': ['/bin/sleep', 'infinity'], 'command': [],
                    'healthcheck': {'test': ['CMD', '/bin/true'], 'interval': '1s'}},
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
    check_hermes_asks_for_a_key_or_a_sign_in(clients)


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
    dataset=seed_dataset(compose)
    identity=root/'key'
    run('age-keygen','-o',identity)
    identity.chmod(0o600)
    recipient=run('age-keygen','-y',identity)
    uploads=root/'uploads';uploads.mkdir(mode=0o700)
    r=c.r
    backup_args = r.parser().parse_args(['backup','--local-dir',str(uploads),'--recipient',recipient,'--work-dir',str(root)])
    backup_args._track_service_operation = True
    started = time.monotonic()
    r.backup(backup_args)
    times = {'backup': time.monotonic() - started}
    archive=next(uploads.glob('*.age'))
    candidate_control=load(candidate)
    (candidate/'.secrets').mkdir(mode=0o700)  # as on a prepared host
    for extra in ([], ['--verify-only']):
        args=candidate_control.r.parser().parse_args(['restore','--fenced','--archive',str(archive),'--identity',str(identity),'--target',str(root/'wrong'),'--project','sf-e2e-wrong','--work-dir',str(root),*extra])
        with pytest.raises(candidate_control.r.RecoveryError,match='different kit code'):
            candidate_control.r.restore(args)
    # Issue 199: beside the running project, and it creates nothing.
    r.restore(r.parser().parse_args(['restore','--fenced','--verify-only','--archive',str(archive),'--identity',str(identity),'--target',str(root/'restored'),'--project','sf-e2e-restored','--work-dir',str(root)]))
    assert not (root/'restored').exists() and not r.project_exists('sf-e2e-restored') and sentinel(compose)=='previous'
    args=r.parser().parse_args(['restore','--fenced','--archive',str(archive),'--identity',str(identity),'--target',str(root/'restored'),'--project','sf-e2e-restored','--work-dir',str(root)])
    compose('stop','--timeout','90')
    args._track_service_operation = True
    started = time.monotonic()
    r.restore(args)  # The backup's own commit, not the candidate's code.
    times['restore'] = time.monotonic() - started
    # ci/kit-e2e.sh sets this path, and fails when the file is missing.
    if os.environ.get('SF_KIT_E2E_TIMES'):
        Path(os.environ['SF_KIT_E2E_TIMES']).write_text(json.dumps(times))
    restored=r.Compose(root/'restored','sf-e2e-restored')
    assert sentinel(restored)=='previous'
    assert r.digest(restored.mount('paperclip', '/paperclip') / dataset.name) == r.digest(dataset)
    assert restored('exec', '-T', 'postgres', 'psql', '-XAt', '-U', 'paperclip', '-d', 'paperclip', '-c',
                    'SELECT count(*) FROM e2e_dataset').strip() == str(DATASET_ROWS)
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


def test_memory_limit_stops_a_process_of_the_same_application_only(installation):
    # Issue 213, with real systemd slices. The fixture's containers run before the kit writes a slice file, as in an upgrade.
    root, old, candidate, previous, candidate_sha, c, compose = installation
    assert run('docker', 'info', '--format', '{{.CgroupDriver}} v{{.CgroupVersion}}') == 'systemd v2'
    names = ['sfkit.slice', 'sfkit-hermes.slice', 'sfkit-paperclip.slice']
    paperclip = names[2]
    group = c.CGROUP / 'sfkit.slice' / paperclip
    files = [c.UNITS / name for name in names]
    assert not any(path.exists() for path in files), 'only for a disposable host'

    def limit():
        return (group / 'memory.max').read_text().strip()

    def install(apps):
        with patch.object(c, 'settings', return_value={'COMPOSE_PROFILES': apps}):
            c.install_slices()

    def started():
        ids = [*(compose.container(service) for service in compose.services()), neighbour]
        return set(run('docker', 'inspect', '--format', '{{.Id}} {{.State.StartedAt}} {{.State.Running}}', *ids).splitlines())

    def kills():
        run('journalctl', '--sync')
        return {name: item['killed_7d'] for name, item in c.memory_status().items()}

    # A stand-in for the other application: the fixture runs only Paperclip.
    neighbour = run('docker', 'run', '--detach', '--init', '--network', 'none', '--cgroup-parent', names[1],
                    '--entrypoint', '/bin/sleep', yaml.safe_load((SOURCE / 'compose.yaml').read_text())['services']['postgres']['image'], 'infinity')
    try:
        before = started()
        assert limit() == 'max'
        install('paperclip')
        assert limit() == 'max'
        install('paperclip,hermes')
        memory = os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
        assert abs(int(limit()) - memory * 0.7) < 1024 * 1024
        # Docker, not systemd, stops the containers at shutdown.
        assert not run('systemctl', 'show', '--property=Conflicts', '--value', *names).split()
        assert started() == before

        # A small limit without swap for this slice only. The loop also ends by itself, at 2 GiB. The file cache does not count:
        # the kernel frees it before it stops a process.
        used = int(re.search(r'^anon (\d+)$', (group / 'memory.stat').read_text(), re.M).group(1))
        small = used + 512 * 1024 * 1024
        run('systemctl', 'set-property', '--runtime', paperclip, f'MemoryMax={small}', 'MemorySwapMax=0')
        assert abs(int(limit()) - small) < 1024 * 1024
        counted = kills()
        # The score makes the kernel take this process and not the Paperclip server.
        with pytest.raises(c.r.RecoveryError, match=r'exit 137\)'):
            compose('exec', '-T', 'paperclip', 'sh', '-c', 'echo 1000 > /proc/self/oom_score_adj && exec node -e '
                    + "'const kept = []; for (let i = 0; i < 32; i++) kept.push(Buffer.alloc(64 * 1024 * 1024, 1));'")
        for _ in range(20):  # The kernel line can reach the journal a moment later.
            if kills() != counted:
                break
            time.sleep(0.5)
        assert kills() == {**counted, 'paperclip': counted['paperclip'] + 1}
        assert sentinel(compose) == 'previous'
        assert started() == before
        assert all(row['Health'] == 'healthy' for row in container_status(compose))

        run('systemctl', 'revert', paperclip)
        install('paperclip')
        assert limit() == 'max'
        assert started() == before
    finally:
        run('docker', 'rm', '--force', neighbour)
        run('systemctl', 'revert', paperclip)
        for path in files:
            path.unlink(missing_ok=True)
        run('systemctl', 'daemon-reload')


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

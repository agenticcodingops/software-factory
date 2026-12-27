"""Issue 237: the whole bootstrap.sh on a new host. Run through ci/kit-bootstrap-e2e.sh on a disposable machine.

pytest does not collect this file name by itself, so the kit-e2e job does not run it: it needs a machine without Docker and an
empty disk at /data. The settings are test values. No tailnet, GitHub credential or model API is used.
"""
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess

from conftest import REPO, SOURCE, run

DATA = Path('/data')
LINK = Path('/opt/software-factory/current')
# What bootstrap.sh writes outside /data.
WRITTEN = ('/etc/apt', '/etc/containerd', '/etc/docker', '/etc/paperclip-hermes', '/etc/systemd/system', '/usr/local/sbin')
FIREWALL = ['-A DOCKER-USER -d 169.254.169.254/32 -j DROP',
            '-A DOCKER-USER -d 168.63.129.16/32 -p tcp -m tcp --dport 80 -j DROP',
            '-A DOCKER-USER -d 168.63.129.16/32 -p tcp -m tcp --dport 32526 -j DROP']
# A container tries the addresses behind the firewall rules. A connection of any kind fails the command.
CONNECT = '''
const net = require("net");
let open = [["169.254.169.254", 80], ["168.63.129.16", 80], ["168.63.129.16", 32526]].map(([host, port]) => new Promise(done => {
    const socket = net.connect({host, port, timeout: 3000});
    socket.on("connect", () => done(host + ":" + port)).on("timeout", () => { socket.destroy(); done(); }).on("error", () => done());
}));
Promise.all(open).then(found => { found = found.filter(Boolean); console.log(found.join(" ")); process.exit(found.length); });
'''


def install_kit():
    # Where and how the host agent installs it: a root-owned checkout of one commit.
    checkout = LINK.parent / ('kit-' + run('git', '-C', REPO, 'rev-parse', 'HEAD'))
    LINK.parent.mkdir(mode=0o755)
    run('git', 'clone', '--no-hardlinks', REPO, checkout)
    kit = checkout / SOURCE.relative_to(REPO)
    (kit / '.secrets').mkdir(mode=0o700)
    for name, text in (('compose.env', 'COMPOSE_PROFILES=paperclip\nTAILSCALE_HOSTNAME=fixture.example.ts.net\n'
                                       'FIXTURE_REPOSITORY=fixture-owner/fixture\nHERMES_MODEL=fixture-model\n'),
                       ('github-token', secrets.token_hex(32) + '\n')):
        (kit / '.secrets' / name).write_text(text)
        (kit / '.secrets' / name).chmod(0o600)
    return kit


def bootstrap(kit):
    # Only the tools of Ubuntu, not the Python of the CI job. The output goes to the job log.
    subprocess.run(['bash', kit / 'bootstrap.sh', '--non-interactive', DATA], check=True, stdin=subprocess.DEVNULL,
                   env={'HOME': '/root', 'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'})


def dropped():
    lines = run('iptables', '-w', '-L', 'DOCKER-USER', '-v', '-n', '-x').splitlines()
    return [int(line.split()[0]) for line in lines if ' DROP ' in line]


def problems(kit):
    """The name of each part of the host that is wrong."""
    found = []
    if (run('docker', 'info', '--format', '{{.DockerRootDir}}') != str(DATA / 'docker')
            or not (DATA / 'docker/volumes/paperclip-hermes_postgres/_data/PG_VERSION').is_file()
            or not any((DATA / 'containerd').glob('io.containerd.content.*/blobs/sha256/*'))
            or any(path.is_file() for old in ('docker', 'containerd') for path in Path('/var/lib', old).rglob('*'))):
        found.append('Docker data folder')
    if run('iptables', '-w', '-S', 'DOCKER-USER').splitlines()[1:4] != FIREWALL:
        found.append('firewall')
    if not LINK.is_symlink() or os.readlink(LINK) != str(kit):
        found.append('link')
    # The health command of the kit. It exits with an error here, because this host is not in a tailnet.
    checks = json.loads(subprocess.run(['bash', kit / 'health.sh'], capture_output=True, text=True).stdout)['checks']
    if not all(checks.get(name) is True for name in ('compose', 'paperclip', 'migration_journal', 'docker_ipv6_off')):
        print(checks)
        found.append('containers')
    return found


def state(kit):
    """Everything that a second run must keep. Times of files are left out, because it writes some of them again."""
    paths = [path for root in (*WRITTEN, LINK.parent, kit / '.secrets') for path in Path(root).glob('*' if root == LINK.parent else '**/*')]
    files = {}
    for path in paths:
        info = path.lstat()
        content = os.readlink(path) if path.is_symlink() else hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        files[str(path)] = (oct(info.st_mode), info.st_uid, info.st_gid, content)
    containers = run('docker', 'container', 'ls', '--all', '--quiet').split()
    return {
        'files': files,
        'packages': run('dpkg-query', '-W'),
        'daemons': run('systemctl', 'show', '--property=Id,MainPID,UnitFileState', 'docker.service', 'containerd.service',
                       'paperclip-hermes-reboot.timer', 'paperclip-hermes-update.timer', 'paperclip-hermes-backup.timer'),
        'containers': sorted(run('docker', 'container', 'inspect', '--format', '{{.Id}} {{.State.StartedAt}}', *containers).splitlines()),
        'networks': sorted(run('docker', 'network', 'ls', '--quiet').split()),
        'volumes': sorted(run('docker', 'volume', 'ls', '--quiet').split()),
        'firewall': run('iptables', '-w', '-S'),
    }


def test_bootstrap_on_a_new_host(tmp_path):
    kit = install_kit()
    assert not LINK.exists()
    bootstrap(kit)
    assert problems(kit) == []
    before = dropped()
    assert run('docker', 'exec', 'paperclip-hermes-paperclip-1', 'node', '-e', CONNECT) == ''
    after = dropped()
    assert len(after) == 3 and all(new > old for old, new in zip(before, after)), (before, after)

    kept = state(kit)
    bootstrap(kit)
    again = state(kit)
    for part, value in kept.items():
        assert again[part] == value, part + ' changed in the second run'

    # Planted failures: the checks above must see each of them, or this job proves nothing.
    run('iptables', '-w', '-D', 'DOCKER-USER', '1')
    assert problems(kit) == ['firewall']
    run('docker', 'stop', 'paperclip-hermes-caddy-1')
    assert problems(kit) == ['firewall', 'containers']
    LINK.unlink()
    LINK.symlink_to(tmp_path)
    assert problems(kit) == ['firewall', 'link', 'containers']
    # Another run repairs the host, but it never changes a link to another checkout.
    bootstrap(kit)
    assert problems(kit) == ['link']
    assert os.readlink(LINK) == str(tmp_path)

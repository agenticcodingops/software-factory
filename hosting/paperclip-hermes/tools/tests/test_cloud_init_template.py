"""Offline checks of the creation-only bootstrap payload and Terraform render."""

import ast
import base64
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

import yaml

BASE = Path(__file__).resolve().parents[2]
HOST = BASE / 'terraform/modules/host'
BOOT = HOST / 'bootstrap'
FIXTURE = Path(__file__).parent / 'fixtures/host-cloud-init.yaml'
AGE_FLOOR = '1.1.1-1ubuntu0.24.04.3'
AGE_INSTALLED = 'dpkg-query() { printf "age\\t' + AGE_FLOOR + '\\n"; }\n'
# Only a guard against a child process that hangs: the scripts under test have their own limits, and no test depends on
# this one. They end within a second, but took more than 60 s when other jobs kept every CPU busy.
HANG_SECONDS = 300


class CloudInitTemplateTests(unittest.TestCase):
    def setUp(self):
        self.text = (BOOT / 'cloud-init.yaml.tftpl').read_text()
        self.config = yaml.safe_load(self.text)
        self.agent = (BOOT / 'sf-host-agent').read_bytes()

    def test_template_shape(self):
        self.assertTrue(self.text.startswith('#cloud-config\n'))
        self.assertEqual(re.findall(r'(?<!\$)\$\{[^}]+\}', self.text), ['${agent_gz_b64}', '${source_repository}'])
        self.assertNotIn('%{', self.text)
        self.assertLessEqual(len(self.agent), 25 * 1024)
        entry, initializer, source = self.config['write_files']
        self.assertEqual(source, {'path': '/etc/software-factory-source', 'owner': 'root:root', 'permissions': '0644',
                                  'content': '${source_repository}\n'})
        self.assertEqual(initializer['path'], '/var/lib/cloud/scripts/per-boot/10-sf-data')
        self.assertEqual(initializer['owner'], 'root:root')
        self.assertEqual(initializer['permissions'], '0700')
        self.assertEqual(entry, {'path': '/usr/local/sbin/sf-host-agent', 'encoding': 'gz+b64',
                                 'content': '${agent_gz_b64}', 'owner': 'root:root', 'permissions': '0755'})
        self.assertTrue(self.agent.startswith(b'#!/usr/bin/python3 -I\n'))

    def test_admin_account_matches_the_tailnet_ssh_policy(self):
        # Exact entry: any password or key field added later must fail here.
        self.assertEqual(self.config['users'], ['default', {
            'name': 'admin', 'gecos': 'Tailscale SSH operator',
            # Ubuntu cloud images ship a group `admin`: without primary_group, useradd exits 9 and
            # cloud-init reports an error. `groups` makes cloud-init create it if an image lacks it.
            'primary_group': 'admin', 'groups': ['admin'], 'shell': '/bin/bash',
            'lock_passwd': True, 'sudo': 'ALL=(ALL) NOPASSWD:ALL'}])
        # A top-level group entry makes cloud-init warn that it exists, which the agent reads as an error.
        self.assertNotIn('groups', self.config)
        self.assertEqual(yaml.safe_load(FIXTURE.read_text())['users'], self.config['users'])
        tailnet = (BASE / 'terraform/modules/tailnet/main.tf').read_text()
        self.assertEqual(re.findall(r'dst = \["tag:pcpilot"\], (?:users|check) = \[([^]]*)\]', tailnet), ['"admin"'] * 2)

    def test_delivery_key_created_only_when_absent(self):
        script, = self.config['runcmd']
        for command in ('install -d -m 0700 -o root -g root /etc/paperclip-hermes',
                        'chown root:root /etc/paperclip-hermes', 'chmod 0700 /etc/paperclip-hermes'):
            with self.subTest(command=command):
                self.assertLess(script.index(command), script.index('if [ -e'))
        for part in ('[ -e /etc/paperclip-hermes/delivery.key ] || [ -L /etc/paperclip-hermes/delivery.key ]',
                     'umask 077', 'tmp=$(mktemp /etc/paperclip-hermes/.delivery.XXXXXX)',
                     'trap \'rm -f "$tmp"\' EXIT', "trap 'exit 1' HUP INT TERM",
                     '/usr/bin/age-keygen >"$tmp" 2>/dev/null', 'chmod 0600 "$tmp"',
                     'chown root:root "$tmp"', 'ln -T -- "$tmp" /etc/paperclip-hermes/delivery.key', 'rm -f "$tmp"'):
            with self.subTest(part=part):
                self.assertIn(part, script)
        self.assertIn('set -eu', script)
        self.assertNotIn('mv -n', script)
        self.assertNotIn('.new', script)
        self.assertLess(script.index('chmod 0600'), script.index('ln -T --'))

    def test_delivery_key_synced_before_publication(self):
        script, = self.config['runcmd']
        commands = ['chown root:root "$tmp"', 'sync "$tmp"',
                    'ln -T -- "$tmp" /etc/paperclip-hermes/delivery.key',
                    'sync /etc/paperclip-hermes', 'rm -f "$tmp"\n']
        positions = [script.index(command) for command in commands]
        self.assertEqual(positions, sorted(positions))
        # Execute the actual template shell against a private filesystem fixture.
        # Failure before publication leaves no key; failure after publication
        # leaves the already-synced key and cleans up the temporary in both cases.
        for failure in ('none', 'file', 'directory'):
            with self.subTest(sync_failure=failure), tempfile.TemporaryDirectory(prefix='sync fixture ') as temporary:
                root = Path(temporary)
                identity = root / 'identity'
                identity.mkdir(mode=0o700)
                calls = root / 'calls'
                rewritten = script.replace('/etc/paperclip-hermes', shlex.quote(str(identity)))
                rewritten = rewritten.replace('/usr/bin/age-keygen', 'printf fixture-identity')
                prefix = (AGE_INSTALLED + 'install() { :; }\nchown() { :; }\n'
                          'sync() { printf "%s\n" "$1" >> ' + shlex.quote(str(calls)) + '; '
                          'if [ "' + failure + '" = file ] && [ -f "$1" ]; then return 1; fi; '
                          'if [ "' + failure + '" = directory ] && [ -d "$1" ]; then return 1; fi; }\n')
                run = subprocess.run(['/usr/bin/bash', '-c', prefix + rewritten],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=HANG_SECONDS)
                self.assertEqual(run.returncode, 0 if failure == 'none' else 1)
                key = identity / 'delivery.key'
                self.assertEqual(key.exists(), failure != 'file')
                if key.exists():
                    self.assertEqual(key.read_text(), 'fixture-identity')
                self.assertEqual(list(identity.glob('.delivery.*')), [])
                self.assertEqual(len(calls.read_text().splitlines()), 1 if failure == 'file' else 2)

    def test_delivery_key_directory_race_fails_publication(self):
        script, = self.config['runcmd']
        with tempfile.TemporaryDirectory(prefix='key fixture ') as temporary:
            identity = Path(temporary) / 'identity'
            identity.mkdir(mode=0o700)
            rewritten = script.replace('/etc/paperclip-hermes', shlex.quote(str(identity)))
            rewritten = rewritten.replace('/usr/bin/age-keygen', 'printf fixture-identity')
            prefix = (AGE_INSTALLED + 'install() { :; }\nchown() { :; }\nsync() { :; }\n'
                      'ln() { mkdir -- ' + shlex.quote(str(identity / 'delivery.key')) + '; command ln "$@"; }\n')
            result = subprocess.run(['/usr/bin/bash', '-c', prefix + rewritten],
                                    capture_output=True, timeout=HANG_SECONDS)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue((identity / 'delivery.key').is_dir())
            self.assertEqual(list((identity / 'delivery.key').iterdir()), [])
            self.assertEqual(list(identity.glob('.delivery.*')), [])

    @unittest.skipUnless(shutil.which('dpkg'), 'dpkg version comparison')
    def test_delivery_key_needs_the_reviewed_age_or_a_later_one(self):
        # The Ubuntu index keeps only the newest update, so an exact version stops every new VM after the next update.
        script, = self.config['runcmd']
        for version, accepted in ((AGE_FLOOR, True), ('1.1.1-1ubuntu0.24.04.4', True), ('1.1.1-1ubuntu0.24.04.10', True),
                                  ('1.1.1-1ubuntu0.24.04.3+esm1', True), ('1.2.1-1~ubuntu24.04.1', True),
                                  ('1.1.1-1build1', False), ('1.1.1-1ubuntu0.24.04.2', False), ('', False)):
            with self.subTest(version=version), tempfile.TemporaryDirectory(prefix='age fixture ') as temporary:
                identity = Path(temporary) / 'identity'
                identity.mkdir(mode=0o700)
                rewritten = script.replace('/etc/paperclip-hermes', shlex.quote(str(identity)))
                rewritten = rewritten.replace('/usr/bin/age-keygen', 'printf fixture-identity')
                query = 'printf "age\\t' + version + '\\n"' if version else 'return 1'
                prefix = 'dpkg-query() { ' + query + '; }\ninstall() { :; }\nchown() { :; }\nsync() { :; }\n'
                run = subprocess.run(['/usr/bin/bash', '-c', prefix + rewritten], capture_output=True, text=True, timeout=HANG_SECONDS)
                self.assertEqual(run.returncode, 0 if accepted else 1, run.stderr)
                self.assertEqual((identity / 'delivery.key').exists(), accepted)
                self.assertEqual('age is missing or too old' in run.stderr, not accepted)

    def test_disk_scan_contract_and_label_scope(self):
        script = self.config['write_files'][1]['content']
        readme = (BOOT / 'README.md').read_text()
        contract = json.loads((BOOT / 'contract.json').read_text())['data_disk']
        self.assertEqual(contract['scan'], 'whole-device; first and last MiB first')
        self.assertEqual(contract['scan_timeout_seconds'], 45 * 60)
        self.assertEqual(contract['status_path'], '/var/lib/sf-host-agent/data-disk.json')
        self.assertEqual(contract['status_mode'], '0600')
        for text in (readme, contract['device_identity']):
            self.assertIn('removed on exit; leftovers from an interrupted boot are removed on the next boot',
                          ' '.join(text.split()))
        for phrase in ('whole device', 'first and last MiB', '45 minutes', '64 GiB',
                       'partial-init', 'device-changed', 'outside LUN 0'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, readme)
        self.assertIn('Labels are intentionally global', script)
        self.assertIn('outside LUN 0', script)
        self.assertIn('SCAN_SECONDS = 45 * 60', script)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux scan signal deadline')
    def test_disk_scan_reads_boundaries_then_entire_interior_with_deadline(self):
        import io
        from unittest import mock
        script = self.config['write_files'][1]['content']
        namespace = {}
        module = ast.parse(script)
        module.body = [node for node in module.body if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.FunctionDef, ast.ClassDef))]
        exec(compile(module, '<initializer>', 'exec'), namespace)
        mib = 1024 * 1024
        class Traced(io.BytesIO):
            def read(stream, count):
                reads.append((stream.tell(), count))
                return super().read(count)
        reads = []
        namespace['scan'](Traced(bytes(7 * mib)), 7 * mib)
        self.assertEqual(reads, [(0, mib), (6 * mib, mib), (mib, 4 * mib), (5 * mib, mib)])
        for point in ('before-read', 'after-read'):
            with self.subTest(point=point):
                clock = [0, 2700] if point == 'before-read' else [0, 0, 2700]
                with mock.patch.object(namespace['time'], 'monotonic', side_effect=clock), \
                        self.assertRaisesRegex(ValueError, '^scan-timeout$'):
                    namespace['scan'](io.BytesIO(bytes(7 * mib)), 7 * mib)
        # Signal interruption also bounds a blocked read; restore the prior timer handler.
        with mock.patch.object(namespace['signal'], 'setitimer') as timer:
            namespace['scan'](io.BytesIO(bytes(2 * mib)), 2 * mib)
        self.assertEqual([call.args for call in timer.call_args_list],
                         [(namespace['signal'].ITIMER_REAL, 2700), (namespace['signal'].ITIMER_REAL, 0)])

    def test_age_identity_forbidden_in_receipt_bytes(self):
        pattern = re.search(r'forbidden_pattern\s*=\s*"([^"\n]+)"', (HOST / 'bootstrap.tf').read_text()).group(1)
        prefix = '-'.join(('AGE', 'SECRET', 'KEY', '1'))
        for value in (prefix, prefix.lower(), prefix.title()):
            with self.subTest(case=value):
                self.assertIsNotNone(re.search(pattern, '#cloud-config\n' + value + 'Q' * 58))

    def test_retained_disk_rebuild_probe_documents_undetected_filesystem(self):
        readme = (BOOT / 'README.md').read_text()
        storage = readme.split('## Storage and package pins', 1)[1].split('The age pin', 1)[0]
        self.assertNotIn('can be reformatted', storage)
        for phrase in ('P19', 'blkid-undetected', 'backup superblock', 'NOT formatted',
                       'vm_size', 'NVMe', 'exit 6'):
            with self.subTest(requirement=phrase):
                self.assertIn(phrase, storage)

    def test_package_versions(self):
        # Exact only for Tailscale, whose repository keeps old versions. The Ubuntu index does not.
        self.assertEqual(self.config['packages'], ['age', ['tailscale', '1.104.7'], 'parted', 'e2fsprogs'])
        self.assertIn('dpkg --compare-versions "$version" ge ' + AGE_FLOOR + ' ||', self.config['runcmd'][0])
        self.assertIn('The age pin is a minimum: `' + AGE_FLOOR + '`', (BOOT / 'README.md').read_text())
        source = self.config['apt']['sources']['tailscale.list']
        self.assertEqual(source['source'], 'deb [signed-by=$KEY_FILE] https://pkgs.tailscale.com/stable/ubuntu noble main')
        readme = (BOOT / 'README.md').read_text()
        expected = re.search(r'armor has this SHA-256 checksum:\s*`([a-f0-9]{64})`', readme).group(1)
        self.assertEqual(hashlib.sha256(source['key'].encode()).hexdigest(), expected)
        self.assertNotIn('keyserver', source)
        self.assertNotIn('keyid', source)

    def test_no_fetch_or_kit_in_cloud_init(self):
        for value in ('sf-host-agent fetch', 'git ', 'sfctl', 'bootstrap.sh', 'tailscale up',
                      'kit_ref', 'kit_commit', 'tskey-', 'sig='):
            with self.subTest(value=value):
                self.assertNotIn(value, self.text)
        for config in (self.config, yaml.safe_load(FIXTURE.read_text())):
            with self.subTest(rendered=config is not self.config):
                self.assertNotIn('disk_setup', config)
                self.assertNotIn('fs_setup', config)
        for value in ('partition: any', 'partition: none'):
            with self.subTest(value=value):
                self.assertNotIn(value, self.text)
                self.assertNotIn(value, FIXTURE.read_text())
        self.assertEqual(self.config['mounts'], [['LABEL=sf-data', '/data', 'ext4', 'defaults,nofail', '0', '2']])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_data_initializer_fails_closed_and_is_idempotent(self):
        self.run_initializer_cases(('zero', 'gpt', 'ext4', 'backup-superblock', 'end', 'start', 'interior',
            'partition', 'blkid-signature', 'wipefs-signature', 'blkid-error',
            'wipefs-error', 'lsblk-error', 'not-whole', 'missing', 'label'))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_two_labelled_disks_refuse_before_any_mount_or_write(self):
        self.run_initializer_cases(('duplicate-label',))

    def test_every_refusal_reason_is_documented(self):
        readme = (BOOT / 'README.md').read_text()
        for reason in json.loads((BOOT / 'contract.json').read_text())['data_disk']['reasons']:
            with self.subTest(reason=reason):
                self.assertIn('`' + reason + '`', readme)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_data_initializer_allows_udev_shared_lock(self):
        self.run_initializer_cases(('udev-lock',))
        script = ast.parse(self.config['write_files'][1]['content'])
        settles = [node for node in ast.walk(script) if isinstance(node, ast.Call)
                   and isinstance(node.func, ast.Name) and node.func.id == 'run'
                   and len(node.args) >= 2 and all(isinstance(arg, ast.Constant) for arg in node.args[:2])
                   and [arg.value for arg in node.args[:2]] == ['udevadm', 'settle']]
        self.assertTrue(settles)
        for call in settles:
            with self.subTest(line=call.lineno):
                self.assertIn('--timeout=20', [arg.value for arg in call.args if isinstance(arg, ast.Constant)])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_data_initializer_waits_for_lingering_udev_lock(self):
        # udevd may keep its shared lock briefly after settle returns; a blank disk
        # must still be formatted rather than refused.
        self.run_initializer_cases(('udev-lag',))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_data_initializer_replaces_untrusted_status_and_logs(self):
        self.run_initializer_cases(('unsafe-status',))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_data_initializer_pins_device_identity(self):
        self.run_initializer_cases(('changed-before-parted', 'changed-before-mkfs'))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_data_initializer_reports_partial_init(self):
        self.run_initializer_cases(('partition-failure', 'mkfs-failure'))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_data_initializer_scan_timeout(self):
        self.run_initializer_cases(('scan-timeout',))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_private_nodes_bind_probes_and_writes(self):
        self.run_initializer_cases(('zero', 'node-mismatch', 'partition-node-mismatch',
                                    'changed-at-parted', 'changed-at-mkfs'))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_write_adjacent_identity_checks(self):
        self.run_initializer_cases(('parted-node-window', 'parted-lun-window', 'mkfs-node-window'))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_interrupted_boot_node_cleanup(self):
        self.run_initializer_cases(('leftover-safe', 'leftover-symlink', 'leftover-mode',
                                    'leftover-owner', 'leftover-extra', 'leftover-regular'))

    def test_partial_init_reset_requires_verified_blank_device(self):
        readme = (BOOT / 'README.md').read_text()
        for phrase in ('replacement blank disk', 'verified full-device zeroing',
                       'blkdiscard -z', 'dd if=/dev/zero', 'read-back check',
                       'whole device is all zero', 'wipefs -a` clears signatures only',
                       'mkfs.ext4 -L sf-data'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, readme)
        self.assertNotIn('wipe it (`wipefs -a` on the partition and then the disk)', readme)

    def initializer_namespace(self):
        module = ast.parse(self.config['write_files'][1]['content'])
        module.body.pop()  # Load definitions without invoking the initializer.
        namespace = {}
        exec(compile(module, '<initializer>', 'exec'), namespace)
        return namespace

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux flock fixture')
    def test_initializer_lock_validates_inode_and_holds_until_exit(self):
        from types import SimpleNamespace
        from unittest import mock
        namespace = self.initializer_namespace()
        real_fstat = os.fstat
        for case in ('regular', 'symlink', 'mode', 'owner', 'fifo'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                state = Path(directory)
                namespace['STATE'] = state
                path = state / 'data-disk.lock'
                outside = state / 'outside'
                outside.write_text('untouched')
                # A 0600 target passes the mode check, so only O_NOFOLLOW refuses the link.
                outside.chmod(0o600)
                if case == 'symlink':
                    path.symlink_to(outside)
                elif case == 'fifo':
                    os.mkfifo(path)
                    os.chmod(path, 0o600)
                else:
                    path.touch()
                    path.chmod(0o644 if case == 'mode' else 0o600)
                if case != 'symlink':
                    self.assertEqual(stat.S_IMODE(path.lstat().st_mode), 0o644 if case == 'mode' else 0o600)
                def metadata(fd):
                    info = real_fstat(fd)
                    return SimpleNamespace(st_mode=info.st_mode, st_uid=1 if case == 'owner' else 0)
                with mock.patch.object(os, 'fstat', side_effect=metadata):
                    if case == 'regular':
                        with namespace['initializer_lock']():
                            with path.open() as contender, self.assertRaises(BlockingIOError):
                                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        with path.open() as contender:
                            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    else:
                        with self.assertRaises((OSError, ValueError)):
                            with namespace['initializer_lock']():
                                self.fail('unsafe lock accepted')
                self.assertEqual(outside.read_text(), 'untouched')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux flock fixture')
    def test_initializer_failures_after_lock_propagate(self):
        from types import SimpleNamespace
        from unittest import mock
        namespace = self.initializer_namespace()
        real_fstat = os.fstat
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            lock_path = state / 'data-disk.lock'
            lock_path.touch()
            lock_path.chmod(0o600)
            namespace['STATE'] = state
            calls = []
            namespace['state_directory'] = lambda: None
            namespace['run'] = lambda *args, **kwargs: calls.append(args)
            def fail():
                raise OSError('status record unavailable')
            namespace['initialize_locked'] = fail
            def metadata(fd):
                info = real_fstat(fd)
                return SimpleNamespace(st_mode=info.st_mode, st_uid=0)
            with mock.patch.object(os, 'fstat', side_effect=metadata), self.assertRaises(OSError):
                namespace['initialize']()
            # Only lock failures are logged as probe-error; later failures fail the script.
            self.assertEqual(calls, [])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux flock fixture')
    def test_initializer_concurrent_holder_preserves_live_nodes(self):
        self.run_initializer_cases(('initializer-held',))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_existing_partial_marker_requires_directory_sync(self):
        self.run_initializer_cases(('partial-sync-failure',))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_foreign_data_mount_is_refused(self):
        self.run_initializer_cases(('label-foreign-mount', 'formatted-foreign-mount',
                                    'formatted-missing-label'))

    def test_p19_trace_includes_device_numbers(self):
        readme = (BOOT / 'README.md').read_text()
        self.assertIn('strace -f -yy -e trace=openat', readme)
        self.assertIn('lsblk -o NAME,MAJ:MIN', readme)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_scan_uses_held_device_size(self):
        self.run_initializer_cases(('size-disagreement',))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_mount_must_be_confirmed(self):
        self.run_initializer_cases(('label-mount-failure', 'formatted-mount-failure'))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux disk tooling fixture')
    def test_initializer_paths_with_apostrophe(self):
        with tempfile.TemporaryDirectory(prefix="disk-fixture's-") as directory:
            self.run_initializer_cases(('zero',), directory=directory)

    def test_label_scope_is_documented(self):
        for text in (self.config['write_files'][1]['content'], (BOOT / 'README.md').read_text()):
            with self.subTest(source='script' if 'Labels are intentionally global' in text else 'readme'):
                self.assertIn('outside LUN 0', text)

    def run_initializer_cases(self, cases, directory=None):
        # Execute the shipped control flow with fake block metadata and tooling.
        script = self.config['write_files'][1]['content']
        for case in cases:
            with self.subTest(case=case, directory=directory), tempfile.TemporaryDirectory(dir=directory) as temporary:
                root = Path(temporary)
                disk = root / 'disk'
                disk.write_bytes(bytes(4 * 1024 * 1024))
                offset, payload = {'gpt': (512, b'EFI PART'), 'ext4': (1080, b'\x53\xef'),
                                   'backup-superblock': (4 * 1024 * 1024 - 65536 + 56, b'\x53\xef'),
                                   'end': (4 * 1024 * 1024 - 1, b'x'),
                                   'start': (0, b'x'), 'interior': (2 * 1024 * 1024, b'x'),
                                   'size-disagreement': (4 * 1024 * 1024 - 1, b'x')}.get(case, (0, b''))
                with disk.open('r+b') as stream:
                    stream.seek(offset)
                    stream.write(payload)
                if case == 'missing':
                    disk.unlink()
                (root / 'disk1').touch()
                before = hashlib.sha256(disk.read_bytes()).hexdigest() if disk.exists() else None
                (root / 'case').write_text(case)
                if case in ('unsafe-status', 'partial-sync-failure', 'initializer-held'):
                    # A status left editable (0644) must not be trusted or block the refusal record.
                    (root / 'state').mkdir(mode=0o700)
                    untrusted = root / 'state/data-disk.json'
                    untrusted.write_text(json.dumps({'outcome': 'refused', 'reason': 'partial-init'}))
                    untrusted.chmod(0o644 if case == 'unsafe-status' else 0o600)
                leftover = root / 'state/.device-interrupted'
                if case.startswith('leftover-') or case == 'initializer-held':
                    leftover.parent.mkdir(mode=0o700, exist_ok=True)
                    outside = root / 'outside'
                    outside.mkdir(mode=0o700)
                    (outside / 'block').write_bytes(b'untouched')
                    if case == 'leftover-symlink':
                        leftover.symlink_to(outside, target_is_directory=True)
                    else:
                        leftover.mkdir()
                        # Set the mode explicitly so the umask cannot change the case.
                        leftover.chmod(0o755 if case == 'leftover-mode' else 0o700)
                        (leftover / 'block').write_bytes(b'untouched')
                        if case == 'leftover-extra':
                            (leftover / 'extra').write_bytes(b'untouched')
                stub = root / 'stub'
                stub.write_text('#!/usr/bin/python3\n' + r"""
import json
import os
from pathlib import Path
import sys
import time
root = Path(__file__).parent
case = (root / 'case').read_text()
name, args = Path(sys.argv[0]).name, sys.argv[1:]
with (root / 'calls').open('a') as stream:
    stream.write(json.dumps([name, *args]) + '\n')
# Assert tools receive stable nodes under fresh private state directories.
raw_args = args[:]
if name in ('parted', 'mkfs.ext4', 'wipefs') or (name == 'blkid' and args[0] == '-p'):
    target = Path(args[1] if name in ('parted', 'blkid') else args[-1])
    if not str(target).startswith('/proc/self/fd/'):
        assert target.parent.parent == root / 'state' and target.parent.name.startswith('.device-')
        assert target.parent.stat().st_mode & 0o777 == 0o700
        assert target.stat().st_mode & 0o777 == 0o600
        assert not target.is_symlink()
# The fixture nodes are hardlinks with fake block metadata, preserving realpath.
args = [str(root / ('disk1' if (root / 'disk1').exists() and arg_path.stat().st_ino == (root / 'disk1').stat().st_ino else 'disk'))
        if (arg_path := Path(arg)).name == 'block' else arg for arg in args]
# Also understand old inherited descriptors when checking regression failures.
args = [str(Path(arg).resolve()) if arg.startswith('/proc/self/fd/') else arg for arg in args]
disk = str(root / 'disk')
partitioned = (root / 'partitioned').exists()
if case == 'udev-lock' and name in ('parted', 'mkfs.ext4'):
    import fcntl
    with (root / 'disk').open() as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise AssertionError('write without whole-disk exclusive lock')
if name == 'blkid':
    if args in (['-L', 'sf-data'], ['-c', '/dev/null', '-t', 'LABEL=sf-data', '-o', 'device']):
        if case == 'duplicate-label':
            print(disk + '1' + ('\n' + disk + '2' if args[0] == '-c' else ''))
        elif case.startswith('leftover-') or case in ('label', 'label-mount-failure', 'label-foreign-mount', 'initializer-held') or ((root / 'labeled').exists() and case != 'formatted-missing-label'):
            print(disk + '1')
        else:
            sys.exit(2)
    else:
        assert args == ['-p', disk]
        if case == 'blkid-error':
            sys.exit(4)
        if case in ('blkid-signature', 'unsafe-status') or (partitioned and case == 'partition-failure'):
            print('PTTYPE="gpt"')
            sys.exit(0)
        sys.exit(2)
elif name == 'wipefs':
    assert args == ['-n', '--noheadings', '--output', 'TYPE,OFFSET', disk]
    if case == 'wipefs-error':
        sys.exit(1)
    if case == 'wipefs-signature':
        print('ext4 0x438')
elif name == 'lsblk':
    if case == 'lsblk-error':
        sys.exit(1)
    column = args[args.index('-o') + 1]
    if column == 'SIZE':
        print(2 * 1024 * 1024 if case == 'size-disagreement' else (root / 'disk').stat().st_size)
    elif column == 'PKNAME':
        print(disk)
    elif column == 'TYPE':
        print('part' if case == 'not-whole' else 'disk')
        if '-nr' in args and (case == 'partition' or partitioned):
            print('part')
    else:
        assert column in ('NAME,TYPE', 'NAME,TYPE,MAJ:MIN') and partitioned
        if case == 'partition-failure':
            sys.exit(1)
        if column == 'NAME,TYPE':
            print(disk + ' disk\n' + disk + '1 part')
        else:
            def number(path):
                device = Path(path).stat().st_ino
                return str(os.major(device)) + ':' + str(os.minor(device))
            # lsblk reports kernel names even when called with a private node.
            print(disk + ' disk ' + number(disk) + '\n' + disk + '1 part ' + number(disk + '1'))
        if case == 'changed-before-mkfs':
            replacement = root / 'replacement'
            replacement.write_bytes(b'x' + bytes(4 * 1024 * 1024 - 1))
            replacement.replace(root / 'disk')
elif name == 'parted':
    assert args == ['--script', disk, 'mklabel', 'gpt', 'mkpart', 'primary', 'ext4', '1MiB', '100%']
    if case in ('parted-node-window', 'parted-lun-window'):
        (root / 'parted-window').touch()
    (root / 'partitioned').touch()
    (root / 'disk1').touch()
    canonical_target = Path(raw_args[1]).resolve()
    if case == 'changed-at-parted':
        replacement = root / 'replacement'
        replacement.write_bytes(b'x' + bytes(4 * 1024 * 1024 - 1))
        replacement.replace(root / 'disk')
    with canonical_target.open('r+b') as stream:
        stream.seek(512)
        stream.write(b'EFI PART')
elif name == 'mkfs.ext4':
    assert args == ['-L', 'sf-data', disk + '1'] and partitioned
    if case == 'mkfs-failure':
        sys.exit(1)
    if case == 'changed-at-mkfs':
        replacement = root / 'replacement'
        replacement.write_bytes(b'x' + bytes(4 * 1024 * 1024 - 1))
        replacement.replace(root / 'disk1')
    with Path(raw_args[-1]).open('r+b') as stream:
        stream.write(b'EXT4')
    (root / 'labeled').touch()
    print('fixture mkfs progress', file=sys.stderr)
elif name == 'mount':
    assert args == ['-a']
elif name == 'udevadm':
    # Restore the transient identity before later post-settle checks can see it.
    (root / 'parted-window').unlink(missing_ok=True)
    assert args in (['settle'], ['settle', '--timeout=20'])
    if case == 'udev-lag':
        import subprocess
        held = root / 'udev-held'
        held.unlink(missing_ok=True)
        holder = 'import fcntl, sys, time; stream = open(sys.argv[1]); fcntl.flock(stream, fcntl.LOCK_SH); open(sys.argv[2], "w").close(); time.sleep(1.5)'
        subprocess.Popen([sys.executable, '-I', '-c', holder, str(root / 'disk'), str(held)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        deadline = time.monotonic() + 60  # a new Python process can start late on a busy machine
        while not held.exists():
            assert time.monotonic() < deadline, 'fixture holder never locked'
            time.sleep(0.02)
    if case == 'udev-lock':
        import fcntl
        with (root / 'disk').open() as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                sys.exit(1)  # udevd cannot process events while LOCK_EX is held.
elif name == 'logger':
    assert args[0:2] == ['-t', 'sf-data'] and len(args) == 3
else:
    raise AssertionError(name)
""")
                stub.chmod(0o755)
                for command in ('blkid', 'wipefs', 'lsblk', 'parted', 'mkfs.ext4',
                                'udevadm', 'mount', 'logger'):
                    (root / command).symlink_to(stub)
                program = root / 'initialize'
                # Only fake block metadata, clock and local paths; execute the shipped
                # control flow and real flock/read operations against regular files.
                harness = r"""
from types import SimpleNamespace
import os
import stat
real_fstat, real_stat = os.fstat, Path.stat
fixture_root = Path(DEVICE).parent
fixture_case = (fixture_root / 'case').read_text()
node_lstats = {}
real_os_stat = os.stat
def fixture_os_stat(path, *args, **kwargs):
    if str(path) == '/data':
        return SimpleNamespace(st_dev=real_stat(fixture_root / 'disk1').st_ino +
                               int(fixture_case in ('label-foreign-mount', 'formatted-foreign-mount')))
    if str(path) == str(fixture_root / 'disk1'):
        return block_info(real_os_stat(path, *args, **kwargs))
    return real_os_stat(path, *args, **kwargs)
os.stat = fixture_os_stat
def block_info(info):
    if stat.S_ISREG(info.st_mode):
        values = {key: getattr(info, key) for key in dir(info) if key.startswith('st_')}
        values.update(st_mode=stat.S_IFBLK | 0o600, st_rdev=info.st_ino)
        return SimpleNamespace(**values)
    return info
def fixture_stat(path, *args, **kwargs):
    info = real_stat(path, *args, **kwargs)
    info = block_info(info) if path.name in ('disk', 'disk1', 'block') else info
    if path == Path(DEVICE) and fixture_case == 'parted-lun-window' and (fixture_root / 'parted-window').exists():
        info.st_rdev += 1
    return info
Path.stat = fixture_stat
def fixture_lstat(path, *args, **kwargs):
    # Path.lstat delegates to Path.stat; bypass the patched block metadata.
    info = real_stat(path, follow_symlinks=False)
    if path.name in ('disk', 'disk1'):
        return block_info(info)
    if path.name == 'block':
        if path.parent.name == '.device-interrupted' and fixture_case == 'leftover-regular':
            return info
        info = block_info(info)
        node_lstats[path] = node_lstats.get(path, 0) + 1
        is_partition = real_stat(path).st_ino == real_stat(fixture_root / 'disk1').st_ino
        if (fixture_case == 'parted-node-window' and (fixture_root / 'parted-window').exists()
                or fixture_case == 'mkfs-node-window' and is_partition and node_lstats[path] == 2):
            info.st_rdev += 1
        if fixture_case == ('partition-node-mismatch' if real_stat(path).st_ino == real_stat(fixture_root / 'disk1').st_ino else 'node-mismatch'):
            info.st_rdev += 1
        return info
    if path == STATE or (path.parent == STATE and path.name.startswith('.device-')):
        values = {key: getattr(info, key) for key in dir(info) if key.startswith('st_')}
        values['st_uid'] = 1 if fixture_case == 'leftover-owner' and path != STATE else 0
        return SimpleNamespace(**values)
    return info
Path.lstat = fixture_lstat
def fixture_fstat(fd):
    info = real_fstat(fd)
    path = Path('/proc/self/fd/' + str(fd)).resolve()
    if path.name in ('disk', 'disk1'):
        return block_info(info)
    if path in (STATE / 'data-disk.json', STATE / 'data-disk.lock'):
        values = {key: getattr(info, key) for key in dir(info) if key.startswith('st_')}
        values['st_uid'] = 0
        return SimpleNamespace(**values)
    return info
os.fstat = fixture_fstat
if fixture_case == 'initializer-held':
    LOCK_SECONDS = 0.2
if fixture_case == 'partial-sync-failure':
    real_fsync = os.fsync
    sync_failed = False
    def fixture_fsync(fd):
        global sync_failed
        if Path('/proc/self/fd/' + str(fd)).resolve() == STATE and not sync_failed:
            sync_failed = True
            raise OSError('state directory sync unavailable')
        return real_fsync(fd)
    os.fsync = fixture_fsync
real_resolve = Path.resolve
sys_disk = fixture_root / 'sys/disk'
sys_part = sys_disk / 'disk1'
sys_part.mkdir(parents=True, exist_ok=True)
(sys_part / 'partition').touch()
if fixture_case == 'not-whole':
    (sys_disk / 'partition').touch()
def fixture_resolve(path, *args, **kwargs):
    if str(path).startswith('/sys/dev/block/'):
        device = os.makedev(*map(int, path.name.split(':')))
        return sys_part if device == real_stat(fixture_root / 'disk1').st_ino else sys_disk
    return real_resolve(path, *args, **kwargs)
Path.resolve = fixture_resolve
def fixture_mknod(node, mode, device):
    source = fixture_root / ('disk1' if device == real_stat(fixture_root / 'disk1').st_ino else 'disk')
    os.link(source, node)
    os.chmod(node, stat.S_IMODE(mode))
os.mknod = fixture_mknod
os.path.ismount = lambda path: fixture_case not in ('label-mount-failure', 'formatted-mount-failure')
if fixture_case == 'scan-timeout':
    SCAN_SECONDS = 0.000000001
if fixture_case == 'changed-before-parted':
    import builtins
    real_open, real_fdopen = builtins.open, os.fdopen
    def instrument(stream):
        real_read = stream.read
        def read(count):
            data = real_read(count)
            if stream.tell() == 3 * MIB:
                replacement = fixture_root / 'replacement'
                replacement.write_bytes(b'x' + bytes(4 * MIB - 1))
                replacement.replace(DEVICE)
            return data
        stream.read = read
        return stream
    def fixture_open(path, *args, **kwargs):
        stream = real_open(path, *args, **kwargs)
        return instrument(stream) if str(path) == DEVICE else stream
    def fixture_fdopen(fd, *args, **kwargs):
        stream = real_fdopen(fd, *args, **kwargs)
        return instrument(stream) if Path('/proc/self/fd/' + str(fd)).resolve().name == 'disk' else stream
    builtins.open, os.fdopen = fixture_open, fixture_fdopen
initialize()
"""
                module = ast.parse(script)
                execution = ast.unparse(module.body.pop())
                for node in module.body:
                    if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
                        if node.targets[0].id == 'DEVICE':
                            node.value = ast.Constant(str(disk))
                        elif node.targets[0].id == 'STATE':
                            node.value = ast.Call(func=ast.Name(id='Path', ctx=ast.Load()),
                                                  args=[ast.Constant(str(root / 'state'))], keywords=[])
                program.write_text(ast.unparse(ast.fix_missing_locations(module)) +
                                   harness.rsplit('initialize()', 1)[0] + '\n' + execution)
                env = dict(os.environ, PATH=str(root) + os.pathsep + os.defpath)
                for boot in range(2):
                    with self.subTest(boot=boot):
                        held_fd = None
                        try:
                            if case == 'initializer-held':
                                held_fd = os.open(root / 'state/data-disk.lock', os.O_CREAT | os.O_RDWR, 0o600)
                                fcntl.flock(held_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            result = subprocess.run(['/usr/bin/python3', '-I', str(program)], env=env,
                                                    capture_output=True, timeout=HANG_SECONDS)
                        finally:
                            if held_fd is not None:
                                os.close(held_fd)
                        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b'', b''))
                        calls = [json.loads(line) for line in (root / 'calls').read_text().splitlines()]
                        names = [call[0] for call in calls]
                        if case == 'initializer-held':
                            self.assertEqual(names, ['logger'] * (boot + 1))
                            self.assertIn('probe-error', calls[-1][-1])
                            self.assertEqual(json.loads((root / 'state/data-disk.json').read_text()),
                                             {'outcome': 'refused', 'reason': 'partial-init'})
                            self.assertEqual((leftover / 'block').read_bytes(), b'untouched')
                            self.assertEqual(hashlib.sha256(disk.read_bytes()).hexdigest(), before)
                            continue
                        self.assertEqual(names.count('parted'), int(case in ('zero', 'udev-lock', 'udev-lag', 'changed-before-mkfs', 'partition-failure', 'mkfs-failure', 'partition-node-mismatch', 'changed-at-parted', 'changed-at-mkfs', 'formatted-mount-failure', 'formatted-foreign-mount', 'formatted-missing-label', 'parted-node-window', 'parted-lun-window', 'mkfs-node-window')))
                        self.assertEqual(names.count('mkfs.ext4'), int(case in ('zero', 'udev-lock', 'udev-lag', 'mkfs-failure', 'changed-at-mkfs', 'formatted-mount-failure', 'formatted-foreign-mount', 'formatted-missing-label')))
                        self.assertEqual(names.count('mount'), boot + 1 if case.startswith('leftover-') or case in ('zero', 'udev-lock', 'udev-lag', 'label', 'label-mount-failure', 'label-foreign-mount', 'formatted-mount-failure', 'formatted-foreign-mount') else (1 if case == 'formatted-missing-label' else boot if case == 'changed-at-mkfs' else 0))
                        self.assertEqual(names.count('logger'), 1 if case == 'changed-at-mkfs' else 0 if case.startswith('leftover-') or case in ('zero', 'udev-lock', 'udev-lag', 'label') else boot + 1)
                        status = json.loads((root / 'state/data-disk.json').read_text())
                        self.assertEqual((root / 'state/data-disk.json').stat().st_mode & 0o777, 0o600)
                        for call in calls:
                            if call[0] in ('parted', 'mkfs.ext4'):
                                target = call[2] if call[0] == 'parted' else call[3]
                                self.assertEqual(Path(target).parent.parent, root / 'state')
                                self.assertTrue(Path(target).parent.name.startswith('.device-'), call)
                        self.assertEqual(list((root / 'state').glob('.device-*')),
                                         [leftover] if case.startswith('leftover-') and case != 'leftover-safe' else [])
                        if case.startswith('leftover-'):
                            self.assertEqual((outside / 'block').read_bytes(), b'untouched')
                            if case != 'leftover-safe':
                                self.assertEqual((leftover / 'block').read_bytes(), b'untouched')
                                if case == 'leftover-extra':
                                    self.assertEqual((leftover / 'extra').read_bytes(), b'untouched')
                        if case in ('parted-node-window', 'parted-lun-window', 'mkfs-node-window'):
                            self.assertEqual(status, {'outcome': 'refused', 'reason': 'partial-init'})
                            if boot == 0:
                                self.assertEqual(calls[-1], ['logger', '-t', 'sf-data',
                                    'Data disk refused: device-changed; inspect before recovery.'])
                                self.assertEqual(names[names.index('parted') + 1:],
                                                 ['logger'] if case != 'mkfs-node-window' else
                                                 ['udevadm', 'lsblk', 'logger'])
                        if case in ('changed-before-parted', 'changed-before-mkfs'):
                            self.assertEqual(disk.read_bytes(), b'x' + bytes(4 * 1024 * 1024 - 1),
                                             'replacement disk bytes changed')
                        if case in ('changed-at-parted', 'changed-at-mkfs'):
                            swapped = disk if case == 'changed-at-parted' else root / 'disk1'
                            self.assertEqual(swapped.read_bytes(), b'x' + bytes(4 * 1024 * 1024 - 1))
                        reasons = {'partition': 'partition', 'not-whole': 'not-whole-disk',
                                   'missing': 'missing-device', 'duplicate-label': 'duplicate-label', 'scan-timeout': 'scan-timeout',
                                   'changed-before-parted': 'device-changed', 'changed-before-mkfs': 'partial-init',
                                   'partition-failure': 'partial-init', 'mkfs-failure': 'partial-init',
                                   'blkid-signature': 'signature', 'wipefs-signature': 'signature',
                                   'unsafe-status': 'signature', 'size-disagreement': 'nonzero',
                                   'node-mismatch': 'device-changed', 'partition-node-mismatch': 'partial-init',
                                   'changed-at-parted': 'partial-init', 'changed-at-mkfs': 'partial-init',
                                   'label-mount-failure': 'mount-failed', 'formatted-mount-failure': 'partial-init',
                                   'label-foreign-mount': 'mount-failed', 'formatted-foreign-mount': 'partial-init',
                                   'formatted-missing-label': 'partial-init', 'partial-sync-failure': 'partial-init'}
                        if case in ('zero', 'udev-lock', 'udev-lag'):
                            self.assertEqual(status['outcome'], 'formatted' if boot == 0 else 'mounted-existing')
                        elif case.startswith('leftover-') or case == 'label' or (case == 'changed-at-mkfs' and boot == 1):
                            self.assertEqual(status['outcome'], 'mounted-existing')
                        else:
                            self.assertEqual(status['outcome'], 'refused')
                            if case in reasons and (boot == 0 or case in ('partition-failure', 'mkfs-failure')):
                                self.assertEqual(status['reason'], reasons[case])
                        if case == 'partial-sync-failure':
                            self.assertEqual(status, {'outcome': 'refused', 'reason': 'partial-init'})
                        if case in ('partition', 'blkid-signature', 'wipefs-signature'):
                            self.assertNotIn('SIZE', [arg for call in calls for arg in call])
                        if case not in ('zero', 'udev-lock', 'udev-lag', 'changed-before-parted', 'changed-before-mkfs', 'partition-failure', 'mkfs-failure', 'partition-node-mismatch', 'changed-at-parted', 'changed-at-mkfs', 'formatted-mount-failure', 'formatted-foreign-mount', 'formatted-missing-label', 'parted-node-window', 'parted-lun-window', 'mkfs-node-window'):
                            after = hashlib.sha256(disk.read_bytes()).hexdigest() if disk.exists() else None
                            self.assertEqual(before, after, 'retained disk bytes changed')

    def test_forbidden_patterns_match_module_regex(self):
        text = (HOST / 'bootstrap.tf').read_text()
        pattern = re.search(r'forbidden_pattern\s*=\s*"([^"]+)"', text).group(1)
        variables = (HOST / 'variables.tf').read_text()
        self.assertIn('regexall(local.forbidden_pattern, try(base64decode(local.bootstrap_custom_data)', variables)
        self.assertIn('regexall(local.forbidden_pattern, file(', variables)
        self.assertIn('regexall(local.forbidden_pattern, local.rendered_template)', variables)
        for value in (self.text, self.agent.decode()):
            with self.subTest(source='template' if value == self.text else 'agent'):
                self.assertIsNone(re.search(pattern, value))

    def test_python_render_matches_terraform(self):
        # Terraform uses Go gzip; Python/zlib does not emit identical deflate
        # streams. Reuse the Terraform-recorded encoding only after independently
        # verifying that it decompresses to the current agent source. Then render
        # the entire template in Python and compare every byte with the fixture.
        rendered = FIXTURE.read_text()
        compressed = yaml.safe_load(rendered)['write_files'][0]['content']
        self.assertEqual(gzip.decompress(base64.b64decode(compressed, validate=True)), self.agent)
        python_render = (self.text.replace('${agent_gz_b64}', compressed)
                         .replace('${source_repository}', 'agenticcodingops/software-factory'))
        self.assertEqual(python_render, rendered)
        self.assertLessEqual(len(base64.b64encode(python_render.encode())), 65536)
        contract = json.loads((BOOT / 'contract.json').read_text())
        self.assertEqual(contract['agent_sha256'], hashlib.sha256(self.agent).hexdigest())

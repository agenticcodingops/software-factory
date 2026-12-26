"""Regression checks for repeatable config edits and fail-closed secret inputs.

Run: python3 -B -m unittest discover -s tests
These do not substitute for the Ubuntu bootstrap/reboot acceptance checks.
"""
import copy
import importlib.util
import os
from pathlib import Path
import secrets
import tempfile
import tomllib
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('host_config', Path(__file__).parents[1] / 'host-config.py')
host = importlib.util.module_from_spec(spec)
spec.loader.exec_module(host)


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        # Posix path canonicalization runs on the actual host, while these
        # serialization checks also run on Windows without modifying /etc.
        self.patcher = patch.object(host, 'safe_path', side_effect=lambda p: p)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def desired(self, docker=None, text='version = 2\n'):
        with patch.object(host, 'docker_config', return_value=copy.deepcopy(docker or {})), \
             patch.object(host, 'containerd_config', return_value=(text, tomllib.loads(text))):
            return host.desired('/mnt/data')

    def test_replaces_an_indented_top_level_root(self):
        original = 'version = 2\n  root = "/var/lib/containerd"\n[plugins.example]\nroot = "/plugin/root"\n'
        _, text = self.desired(None, original)
        parsed = tomllib.loads(text)
        self.assertEqual(parsed['root'], '/mnt/data/containerd')
        self.assertEqual(parsed['plugins']['example']['root'], '/plugin/root')

    def test_preserves_unrelated_settings_and_plugin_roots(self):
        original = '# a comment with [brackets]\nversion = 2\nroot = "/var/lib/containerd"\n[plugins.example]\nroot = "/plugin/root"\nfeatures = ["one", "two"]\n'
        docker, text = self.desired({'dns': ['192.0.2.1']}, original)
        parsed = tomllib.loads(text)
        self.assertEqual(parsed['root'], '/mnt/data/containerd')
        self.assertEqual(parsed['plugins']['example']['root'], '/plugin/root')
        self.assertEqual(parsed['plugins']['example']['features'], ['one', 'two'])
        self.assertEqual(docker['dns'], ['192.0.2.1'])
        self.assertEqual(docker['data-root'], '/mnt/data/docker')
        self.assertEqual(docker['log-driver'], 'local')
        self.assertEqual(docker['log-opts'], {'max-size': '10m', 'max-file': '3'})

    def test_second_serialization_has_no_drift(self):
        first = self.desired()
        self.assertEqual(self.desired(*first), first)

    def test_second_write_does_not_touch_existing_files(self):
        files, writes = {}, []

        class MemoryPath:
            def __init__(self, name):
                self.name = name

            @property
            def parent(self):
                return self

            def exists(self):
                return self.name in files

            def read_text(self):
                return files[self.name]

            def write_text(self, content):
                files[self.name] = content
                writes.append(self.name)

            def mkdir(self, **kwargs):
                pass

        with patch.object(host, 'Path', MemoryPath), patch.object(host.os, 'chmod'):
            host.write_config('/mnt/data')
            self.assertEqual(len(writes), 2)
            self.assertFalse(host.changed('/mnt/data'))
            host.write_config('/mnt/data')
            self.assertEqual(len(writes), 2)

    def test_refuses_firewall_bypass_and_live_restore(self):
        for docker in [{'iptables': False}, {'firewall-backend': 'nftables'}, {'live-restore': True}]:
            with self.subTest(docker=docker), self.assertRaises(SystemExit):
                self.desired(docker)


class InputTests(unittest.TestCase):
    def valid_values(self):
        values = {}
        for number, name in enumerate([
            'POSTGRES_PASSWORD', 'BETTER_AUTH_SECRET', 'PAPERCLIP_AGENT_JWT_SECRET',
            'PAPERCLIP_TOOL_ACTION_SIGNING_SECRET', 'PAPERCLIP_SECRETS_MASTER_KEY',
            'HERMES_GATEWAY_KEY', 'HERMES_DASHBOARD_BASIC_AUTH_PASSWORD',
            'HERMES_DASHBOARD_BASIC_AUTH_SECRET',
        ], start=1):
            # Synthetic test inputs, generated in memory; never usable credentials.
            values[name] = f'{number:064x}'
        values.update(OPENAI_API_KEY='fixture-test-only', TAILSCALE_HOSTNAME='fixture.test.ts.net',
                      FIXTURE_REPOSITORY='fixture-owner/fixture', HERMES_MODEL='fixture-model')
        return values

    def validate(self, values):
        text = '\n'.join(f'{key}={value}' for key, value in values.items())
        with patch.object(host, 'private_file') as checked, \
             patch.object(Path, 'read_text', autospec=True, return_value=text) as read:
            host.validate_env()
        self.assertEqual([call.args[0] for call in checked.call_args_list],
                         [Path('.secrets/compose.env'), '.secrets/github-token'])
        read.assert_called_once_with(Path('.secrets/compose.env'))

    def test_claude_auth_names_are_unknown_settings_without_value_disclosure(self):
        for name in ('ANTHROPIC_API_KEY', 'ANTHROPIC_TOKEN', 'ACPX_AUTH_X', 'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CONFIG_DIR'):
            values = self.valid_values()
            values[name] = 'fixture-not-a-key-1'
            with self.subTest(name=name), self.assertRaises(SystemExit) as error:
                self.validate(values)
            self.assertIn('Unknown setting ' + name, str(error.exception))
            self.assertNotIn('fixture-not-a-key-1', str(error.exception))

    AZURE = {'HERMES_PROVIDER': 'azure-openai', 'HERMES_AZURE_RESOURCE': 'demo'}
    ANTHROPIC = {'HERMES_PROVIDER': 'anthropic'}

    def validate_files(self, settings, keys):
        # Real files in a kit's .secrets, without the OpenAI key of valid_values().
        values = {**self.valid_values(), **settings}
        del values['OPENAI_API_KEY']
        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory) / '.secrets'
            private.mkdir()
            keys = {'compose.env': ''.join(f'{name}={value}\n' for name, value in values.items()), 'github-token': 'fixture', **keys}
            for name, value in keys.items():
                (private / name).write_text(value)
                (private / name).chmod(0o600)
            previous = os.getcwd()
            os.chdir(directory)
            try:
                with patch.object(host, 'private_file') as checked:  # the ownership check needs root
                    host.validate_env()
            finally:
                os.chdir(previous)
        return [str(call.args[0]) for call in checked.call_args_list]

    def test_another_provider_needs_only_its_own_key(self):
        plan = 'sk-ant-' + 'oat01-' + secrets.token_hex(8)
        for settings, name, good, wrong in (
                (self.AZURE, 'azure-openai-api-key', secrets.token_hex(32), 'sk-proj-' + secrets.token_hex(8)),
                (self.ANTHROPIC, 'anthropic-api-key', 'sk-ant-' + 'api03-' + secrets.token_hex(8), plan)):
            with self.subTest(name=name):
                self.assertIn(os.path.join('.secrets', name), self.validate_files(settings, {name: good + '\n'}))
                for keys in ({}, {name: ''}, {'openai-api-key': secrets.token_hex(32)}):
                    with self.assertRaisesRegex(SystemExit, f'^{name} is required; run sfctl secret set {name}$'):
                        self.validate_files(settings, keys)
                with self.assertRaisesRegex(SystemExit, f'^{name}: this is ') as error:
                    self.validate_files(settings, {name: wrong})
                self.assertNotIn(wrong, str(error.exception))
                self.validate_files({**settings, 'COMPOSE_PROFILES': 'paperclip'}, {})

    def test_openai_needs_no_new_setting_or_file(self):
        with self.assertRaisesRegex(SystemExit, '^OPENAI_API_KEY is required; API project key only$'):
            self.validate_files({}, {})
        for settings in ({}, {'HERMES_PROVIDER': 'openai'}):
            self.validate_files(settings, {'openai-api-key': secrets.token_hex(32)})
        self.validate_files({'COMPOSE_PROFILES': 'paperclip'}, {})

    def test_rejects_an_unknown_provider_or_another_address(self):
        for settings, text in (({'HERMES_PROVIDER': ''}, 'HERMES_PROVIDER: use'), ({'HERMES_PROVIDER': 'openrouter'}, 'HERMES_PROVIDER: use'),
                               ({'HERMES_PROVIDER': 'azure-openai'}, 'HERMES_AZURE_RESOURCE: use only the name'),
                               ({**self.AZURE, 'HERMES_AZURE_RESOURCE': 'https://demo.evil.example'}, 'HERMES_AZURE_RESOURCE: use only the name'),
                               ({**self.ANTHROPIC, 'HERMES_AZURE_RESOURCE': 'demo'}, 'HERMES_AZURE_RESOURCE: only for'),
                               ({'HERMES_AZURE_RESOURCE': 'demo'}, 'HERMES_AZURE_RESOURCE: only for')):
            for profiles in ({}, {'COMPOSE_PROFILES': 'paperclip'}):
                with self.subTest(settings=settings, profiles=profiles), self.assertRaisesRegex(SystemExit, text):
                    self.validate({**self.valid_values(), **settings, **profiles})

    def test_accepts_literal_independent_inputs(self):
        self.validate(self.valid_values())

    def test_accepts_generated_kit_image_tag_and_rejects_other_references(self):
        values = self.valid_values()
        values['KIT_IMAGE_TAG'] = 'a' * 64
        self.validate(values)
        for value in ('local', '', '../candidate', 'A' * 64):
            values['KIT_IMAGE_TAG'] = value
            with self.subTest(value=value), self.assertRaisesRegex(SystemExit, 'KIT_IMAGE_TAG'):
                self.validate(values)

    def test_rejects_reused_or_empty_secret(self):
        for value in ['', self.valid_values()['PAPERCLIP_AGENT_JWT_SECRET']]:
            values = self.valid_values()
            values['BETTER_AUTH_SECRET'] = value
            with self.subTest(value_is_empty=not value), self.assertRaises(SystemExit):
                self.validate(values)

    def test_rejects_interpolation_and_multiline_values(self):
        for value in ['${ANOTHER_KEY}', 'some value', "'quoted'", 'one\nTWO=three']:
            values = self.valid_values()
            values['OPENAI_API_KEY'] = value
            with self.subTest(value=value), self.assertRaises(SystemExit):
                self.validate(values)

    def test_rejects_example_host_and_repository(self):
        for name, value in [('TAILSCALE_HOSTNAME', 'pilot.tailnet.example'),
                            ('FIXTURE_REPOSITORY', 'owner/fixture-repository')]:
            values = self.valid_values()
            values[name] = value
            with self.subTest(name=name), self.assertRaises(SystemExit):
                self.validate(values)

    def test_messaging_off_setting_is_one_or_absent(self):
        values = self.valid_values()
        values['KIT_MESSAGING_OFF'] = '1'
        self.validate(values)
        for value in ('0', 'true', ''):
            values['KIT_MESSAGING_OFF'] = value
            with self.subTest(value=value), self.assertRaises(SystemExit):
                self.validate(values)

    def test_rejects_gateway_outside_dashboard_subnet(self):
        values = self.valid_values()
        values.update(DASHBOARD_SUBNET='172.30.99.0/24', DASHBOARD_GATEWAY='172.30.98.1')
        with self.assertRaises(SystemExit):
            self.validate(values)


if __name__ == '__main__':
    unittest.main()

"""Run credential/firewall scripts against disposable executables, never the host.

POSIX integration cases need /bin/sh and python3. The Hermes regression uses
the same ruamel.yaml dependency as the pinned image (0.18.16).
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
POSIX = os.name == 'posix' and shutil.which('sh') and shutil.which('python3')
try:
    from ruamel.yaml import YAML
except ImportError:
    YAML = None


@unittest.skipUnless(POSIX, 'requires a POSIX shell and python3')
class HermesSecretTests(unittest.TestCase):
    def test_only_the_key_of_the_chosen_provider_is_exported(self):
        names = {'openai': 'OPENAI_API_KEY', 'azure-openai': 'AZURE_FOUNDRY_API_KEY', 'anthropic': 'ANTHROPIC_API_KEY'}
        for provider in (None, *names, 'other'):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for name in ('hermes_gateway_key', 'hermes_dashboard_basic_auth_password', 'hermes_dashboard_basic_auth_secret',
                             'provider_api_key'):
                    (root / name).write_text('fixture-' + name + '\n')
                loader = root / 'loader.sh'
                loader.write_text((KIT / 'container/hermes-secrets.sh').read_text().replace('/run/secrets', str(root)))
                env = {'PATH': os.environ['PATH'], **({'HERMES_PROVIDER': provider} if provider else {})}
                result = subprocess.run(['sh', '-ec', '. "$1"; exec env', 'configure', str(loader)], env=env, text=True,
                                        capture_output=True, check=False)
                if provider == 'other':
                    self.assertEqual((result.returncode, result.stdout), (1, ''))
                    self.assertIn('HERMES_PROVIDER: use', result.stderr)
                    continue
                exported = dict(line.split('=', 1) for line in result.stdout.splitlines())
                self.assertEqual({name: exported.get(name) for name in names.values()},
                                 {**dict.fromkeys(names.values()), names[provider or 'openai']: 'fixture-provider_api_key'})

    def test_shared_loader_exports_file_secrets_for_one_shot_configurator(self):
        with tempfile.TemporaryDirectory(prefix='secret paths ') as directory:
            root = Path(directory)
            mapping = {'API_SERVER_KEY': 'hermes_gateway_key',
                       'OPENAI_API_KEY': 'provider_api_key',
                       **{key: key.lower() for key in (
                          'HERMES_DASHBOARD_BASIC_AUTH_PASSWORD', 'HERMES_DASHBOARD_BASIC_AUTH_SECRET')}}
            for key, filename in mapping.items():
                (root / filename).write_text('fixture-' + key)
            loader = root / 'loader.sh'
            loader.write_text((KIT / 'container/hermes-secrets.sh').read_text().replace('/run/secrets', '$SECRET_ROOT'))
            command = '. "$1"; exec python3 -c \'import os,json; print(json.dumps(dict(os.environ)))\''
            env = {'PATH': os.environ['PATH'], 'SECRET_ROOT': str(root)}
            result = subprocess.run(['sh', '-ec', command, 'configure', str(loader)],
                                    env=env, text=True, capture_output=True, check=True)
            exported = json.loads(result.stdout)
            for key in mapping:
                self.assertEqual(exported[key], 'fixture-' + key)
            self.assertIn('. /kit/hermes-secrets.sh', (KIT / 'container/hermes-entrypoint.sh').read_text())


@unittest.skipUnless(POSIX, 'requires a POSIX shell and python3')
class GhTests(unittest.TestCase):
    def invoke(self, inherited, token_exists=True, launcher_active=False, github_token=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            token = root / 'github-token'
            if token_exists:
                token.write_text('fixture-fallback\n')
            real_gh = root / 'gh'
            real_gh.write_text('#!/bin/sh\nprintf "%s\\n" "$GH_TOKEN" "$@"\n')
            real_gh.chmod(0o755)
            script = (KIT / 'container/gh.sh').read_text()
            script = script.replace('/run/kit/github-token', '$FIXTURE_TOKEN')
            script = script.replace('/usr/bin/gh', '"$FIXTURE_GH"')
            env = os.environ.copy()
            env['FIXTURE_GH'] = str(real_gh)
            env['FIXTURE_TOKEN'] = str(token)
            env.pop('GH_TOKEN', None)
            env.pop('PAPERCLIP_GITHUB_OPERATION_ACTIVE', None)
            env.pop('GITHUB_TOKEN', None)
            if github_token is not None:
                env['GITHUB_TOKEN'] = github_token
            if launcher_active:
                env['PAPERCLIP_GITHUB_OPERATION_ACTIVE'] = '1'
            if inherited is not None:
                env['GH_TOKEN'] = inherited
            return subprocess.run(['sh', '-c', script, 'gh', 'api', 'fixture argument'],
                                  env=env, text=True, capture_output=True, check=False)

    def test_broker_token_survives_without_runtime_file(self):
        result = self.invoke('fixture-broker', token_exists=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['fixture-broker', 'api', 'fixture argument'])

    def test_unset_and_empty_tokens_use_runtime_file(self):
        for inherited in (None, ''):
            with self.subTest(inherited=inherited):
                result = self.invoke(inherited)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines()[0], 'fixture-fallback')

    def test_caller_github_token_gets_no_fallback(self):
        result = self.invoke(None, github_token='fixture-caller')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['', 'api', 'fixture argument'])

    def test_launcher_without_broker_token_gets_no_fallback(self):
        result = self.invoke(None, launcher_active=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['', 'api', 'fixture argument'])

    def test_missing_fallback_fails_without_running_gh(self):
        result = self.invoke(None, token_exists=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')


@unittest.skipUnless(POSIX, 'requires a POSIX shell and python3')
class FirewallTests(unittest.TestCase):
    def test_installs_once_before_return_preserving_dns_and_other_rules(self):
        imds = '-A DOCKER-USER -d 169.254.169.254/32 -j DROP'
        wire = '-A DOCKER-USER -d 168.63.129.16/32 -p tcp -m tcp --dport '
        required = [imds, wire + '80 -j DROP', wire + '32526 -j DROP']
        unrelated = ['-A DOCKER-USER -d 168.63.129.16/32 -p udp --dport 53 -j ACCEPT',
                     '-A DOCKER-USER -j RETURN']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / 'state.json'
            fake = root / 'iptables'
            # Store rules, chain existence and mutations. This executable models
            # only the iptables operations used by the hook; it changes no rules.
            fake.write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
path = pathlib.Path(os.environ['FIREWALL_STATE'])
state = json.loads(path.read_text())
args = sys.argv[1:]
assert args.pop(0) == '-w'
args = [a for a in args if a != '-n']
op, chain, *rest = args
assert chain == 'DOCKER-USER'
rules = state['rules']
rule = '-A DOCKER-USER ' + ' '.join(rest)
if op == '-L':
    sys.exit(0 if state['exists'] else 1)
elif op == '-N':
    state['exists'] = True
elif op == '-S':
    print('-N DOCKER-USER')
    print('\\n'.join(rules), end='\\n' if rules else '')
    sys.exit(0)
elif op == '-C':
    sys.exit(0 if rule in rules else 1)
elif op == '-D':
    rules.remove(rule)
elif op == '-I':
    position = int(rest.pop(0))
    rules.insert(position - 1, '-A DOCKER-USER ' + ' '.join(rest))
else:
    raise AssertionError(args)
state['mutations'].append(args)
path.write_text(json.dumps(state))
''')
            fake.chmod(0o755)
            env = dict(os.environ, FIREWALL_STATE=str(state),
                       PATH=str(root) + os.pathsep + os.environ['PATH'])
            # Existing rules below RETURN and duplicates must move to the top.
            # Also cover the first daemon start, when the chain does not exist.
            for exists, initial in [(True, unrelated + [imds, imds, required[2]]),
                                    (False, [])]:
                with self.subTest(chain_exists=exists):
                    state.write_text(json.dumps({'exists': exists, 'rules': initial, 'mutations': []}))
                    subprocess.run(['sh', str(KIT / 'block-metadata.sh')], env=env, check=True)
                    first = json.loads(state.read_text())
                    self.assertEqual(first['rules'], required + (unrelated if exists else []))
                    # A second invocation must not rewrite rules or reset counters.
                    subprocess.run(['sh', str(KIT / 'block-metadata.sh')], env=env, check=True)
                    self.assertEqual(json.loads(state.read_text()), first)


def load_script(name, module):
    spec = importlib.util.spec_from_file_location(module, KIT / 'container' / name)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def fake_keep_host(bots=('discord', 'telegram'), helpers=True):
    # Stands in for hermes_cli.backup_keep_host of the pinned image: the bot
    # list and the blocks its gateway reads 'enabled' from (root, top level,
    # gateway, gateway.platforms), as gateway/config_loader.py merges them.
    module = types.ModuleType('hermes_cli.backup_keep_host')
    if helpers:
        module._bot_platforms = lambda: {name: (name.title(), ()) for name in bots}

        def platform_blocks(cfg, pid):
            gateway = cfg.get('gateway') if isinstance(cfg.get('gateway'), dict) else {}
            holders = (cfg.get('platforms'), cfg, gateway, gateway.get('platforms'))
            return [h[pid] for h in holders if isinstance(h, dict) and isinstance(h.get(pid), dict)]
        module._platform_blocks = platform_blocks
    package = types.ModuleType('hermes_cli')
    package.backup_keep_host = module
    return {'hermes_cli': package, 'hermes_cli.backup_keep_host': module}


@unittest.skipUnless(YAML, 'requires ruamel.yaml, as installed in the Hermes image')
class HermesTests(unittest.TestCase):
    NAMES = [
        'HERMES_MODEL', 'HERMES_DASHBOARD_PUBLIC_URL', 'DASHBOARD_GATEWAY',
        'OPENAI_API_KEY', 'API_SERVER_ENABLED', 'API_SERVER_HOST', 'API_SERVER_PORT',
        'API_SERVER_KEY', 'HERMES_DASHBOARD_BASIC_AUTH_USERNAME',
        'HERMES_DASHBOARD_BASIC_AUTH_PASSWORD', 'HERMES_DASHBOARD_BASIC_AUTH_SECRET',
        'TERMINAL_ENV', 'TERMINAL_SSH_HOST', 'TERMINAL_SSH_USER',
        'TERMINAL_SSH_PORT', 'TERMINAL_SSH_KEY',
    ]

    def configure(self, home, policy=None, messaging_off=None, modules=None, profile_bots=None, settings=None):
        # Run configure-hermes.py against a disposable home: only its three
        # absolute container paths change, and chown is recorded.
        script = load_script('configure-hermes.py', 'configure_hermes')
        script.HOME = home
        script.POLICY = policy or KIT / 'hermes-config.yaml'
        script.VALIDATOR = KIT / 'container/validate-hermes-config.py'
        env = {name: 'fixture-' + name.lower() for name in self.NAMES}
        if messaging_off is not None:
            env['KIT_MESSAGING_OFF'] = messaging_off
        if settings is not None:  # another provider: OPENAI_API_KEY is not exported
            del env['OPENAI_API_KEY']
            env.update(settings)
        stack = contextlib.ExitStack()
        with stack:
            stack.enter_context(patch.dict(os.environ, env))
            for name in ('KIT_MESSAGING_OFF', 'HERMES_PROVIDER', 'HERMES_AZURE_RESOURCE', 'OPENAI_API_KEY', 'AZURE_FOUNDRY_API_KEY',
                         'ANTHROPIC_API_KEY', 'ANTHROPIC_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN'):
                if name not in env:
                    os.environ.pop(name, None)
            stack.enter_context(patch.dict(sys.modules, modules or {}))
            # bot_names() runs _bot_platforms() in a child as the Hermes user,
            # in a profile's own plugin scope for a profile
            # (test_bot_names_runs_hermes_as_its_own_user); here it calls the
            # fake module in-process. profile_bots: {profile name: extra ids,
            # or an exception for a listing that fails}.
            fake = (modules or {}).get('hermes_cli.backup_keep_host')
            listed = []

            def bot_names(profile=None):
                listed.append(None if profile is None else profile.name)
                extra = (profile_bots or {}).get(profile.name, ()) if profile is not None else ()
                if isinstance(extra, BaseException):
                    raise extra
                return sorted({*fake._bot_platforms(), *extra})
            script.bot_names = bot_names
            self.listed = listed
            # as_hermes() runs this script again as the Hermes user (test_the_cleanup_runs_as_the_hermes_user); here the
            # same functions run in-process.
            self.cleanups = []

            def as_hermes(cleanup, data=b''):
                self.cleanups.append(cleanup)
                script.drop_old_key(home, data) if cleanup == 'drop-old-key' else script.CLEANUPS[cleanup](home)
            script.as_hermes = as_hermes
            chown = stack.enter_context(patch.object(os, 'chown', create=True))
            fchown = stack.enter_context(patch.object(os, 'fchown', create=True))
            self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            script.main()
        self.env = env
        return chown, fchown

    def test_writes_safe_yaml_and_authoritative_env_with_private_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            chown, _ = self.configure(home)
            saved = YAML(typ='safe').load((home / 'config.yaml').read_text())
            self.assertEqual(saved['model']['default'], self.env['HERMES_MODEL'])
            self.assertEqual(saved['dashboard']['trusted_proxies'], [self.env['DASHBOARD_GATEWAY']])
            self.assertEqual(saved['terminal']['backend'], 'ssh')
            self.assertNotIn('platforms', saved)
            self.assertIn('API_SERVER_KEY=' + self.env['API_SERVER_KEY'], (home / '.env').read_text())
            self.assertEqual(chown.call_count, 2)
            if os.name == 'posix':
                for name in ('config.yaml', '.env'):
                    self.assertEqual((home / name).stat().st_mode & 0o777, 0o600)

    def azure(self, **changes):
        return {'HERMES_PROVIDER': 'azure-openai', 'HERMES_AZURE_RESOURCE': 'demo', 'AZURE_FOUNDRY_API_KEY': secrets.token_hex(32), **changes}

    def anthropic(self, **changes):
        return {'HERMES_PROVIDER': 'anthropic', 'ANTHROPIC_API_KEY': 'sk-ant-' + 'api03-' + secrets.token_hex(8), **changes}

    def test_each_provider_gets_its_fixed_settings_and_only_its_key(self):
        for settings, key, model in (
                (None, 'OPENAI_API_KEY', {'provider': 'openai', 'base_url': 'https://api.openai.com/v1'}),
                (self.azure(), 'AZURE_FOUNDRY_API_KEY', {'provider': 'azure-foundry', 'base_url': 'https://demo.openai.azure.com/openai/v1',
                                                         'api_mode': 'chat_completions'}),
                (self.anthropic(), 'ANTHROPIC_API_KEY', {'provider': 'anthropic', 'base_url': 'https://api.anthropic.com'})):
            for messaging_off in (None, '1'):
                with self.subTest(key=key, messaging_off=messaging_off), tempfile.TemporaryDirectory() as directory:
                    home = Path(directory) / 'home'
                    self.configure(home, settings=settings, messaging_off=messaging_off, modules=fake_keep_host())
                    saved = YAML(typ='safe').load((home / 'config.yaml').read_text())
                    self.assertEqual(saved['model'], {**model, 'default': self.env['HERMES_MODEL']})
                    self.assertEqual(saved['auth'], {'adopt_external_logins': False})
                    lines = (home / '.env').read_text().splitlines()
                    self.assertEqual(lines[0], key + '=' + self.env[key])
                    self.assertEqual([line for line in lines if line.split('=')[0] in (
                        'OPENAI_API_KEY', 'AZURE_FOUNDRY_API_KEY', 'ANTHROPIC_API_KEY')], lines[:1])

    def test_a_bad_provider_setting_key_or_plan_login_stops_every_start(self):
        plan = 'sk-ant-' + 'oat01-' + secrets.token_hex(8)
        cases = [(self.azure(HERMES_PROVIDER='other'), 'HERMES_PROVIDER: use'),
                 (self.azure(HERMES_AZURE_RESOURCE='https://demo.evil.example'), 'HERMES_AZURE_RESOURCE: use only'),
                 (self.anthropic(HERMES_AZURE_RESOURCE='demo'), 'HERMES_AZURE_RESOURCE: only for'),
                 (self.azure(AZURE_FOUNDRY_API_KEY=''), 'azure-openai-api-key: empty file'),
                 (self.anthropic(ANTHROPIC_API_KEY=''), 'anthropic-api-key: empty file'),
                 (self.azure(AZURE_FOUNDRY_API_KEY=plan), 'azure-openai-api-key: this is a key of another provider'),
                 (self.anthropic(ANTHROPIC_API_KEY=plan), 'anthropic-api-key: this is not an Anthropic API key')]
        for name in ('ANTHROPIC_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN'):
            for settings in ({'OPENAI_API_KEY': 'fixture'}, self.azure(), self.anthropic()):
                cases.append(({**settings, name: plan}, name + ' is set'))
        for settings, text in cases:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as directory:
                home = Path(directory) / 'home'
                with self.assertRaisesRegex(SystemExit, text) as error:
                    self.configure(home, settings=settings)
                self.assertNotIn(plan, str(error.exception) + self.output.getvalue())
                self.assertFalse(home.exists())

    # With another provider than OpenAI.
    EVERY_START = ['drop-op-env-keys', 'drop-plan-logins']

    @unittest.skipUnless(os.name == 'posix', 'O_NOFOLLOW and links are POSIX only')
    def test_op_env_gives_hermes_no_plan_token_and_no_other_key(self):
        plan = 'sk-ant-' + 'oat01-' + secrets.token_hex(8)
        kept = '# note ANTHROPIC_TOKEN=\nTELEGRAM_BOT_TOKEN=fixture\nMY_ANTHROPIC_TOKEN=fixture\nOPENAI_API_KEY_NOTE=fixture\n'
        for form in ('ANTHROPIC_TOKEN={}', '  export  CLAUDE_CODE_OAUTH_TOKEN="{}"', "'ANTHROPIC_TOKEN' = {}", "export 'OPENAI_API_KEY'={}",
                     'AZURE_FOUNDRY_API_KEY={}', '\ufeffANTHROPIC_API_KEY={}', '\xa0ANTHROPIC_TOKEN={}'):
            for encoding in ('utf-8', 'utf-16-le'):
                with self.subTest(form=form, encoding=encoding), tempfile.TemporaryDirectory() as directory:
                    home = Path(directory) / 'home'
                    home.mkdir()
                    path = home / '.op.env'
                    before = (form.format(plan) + '\n' + kept).encode(encoding)
                    path.write_bytes(before)
                    self.configure(home)  # an OpenAI host stays as it is
                    self.assertEqual((self.cleanups, path.read_bytes()), ([], before))
                    for settings in (self.azure(), self.anthropic()):
                        path.write_bytes(before)
                        self.configure(home, settings=settings)
                        self.assertEqual(path.read_bytes().replace(b'\0', b''), kept.encode())
                        self.assertIn('Removed 1 provider keys or plan tokens from .op.env\n', self.output.getvalue())
                        self.assertNotIn(plan, self.output.getvalue())
                    inode = path.stat().st_ino
                    self.configure(home, settings=settings)
                    self.assertEqual((self.output.getvalue(), path.stat().st_ino), ('', inode))

    @unittest.skipUnless(os.name == 'posix', 'O_NOFOLLOW and links are POSIX only')
    def test_plugins_of_the_home_are_switched_off_for_another_provider_than_openai(self):
        # Hermes loads a model provider plugin in both places without plugins.enabled, also through a link.
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            for name in ('flat', 'model-providers/nested'):
                (home / 'plugins' / name).mkdir(parents=True)
            (home / 'plugins/linked').symlink_to(home / 'plugins/flat')
            (home / 'plugins/file').write_text('')
            def saved():
                return YAML(typ='safe').load((home / 'config.yaml').read_text())
            self.configure(home)
            self.assertNotIn('plugins', saved())
            for settings in (self.azure(), self.anthropic()):
                self.configure(home, settings=settings)
                self.assertEqual(saved()['plugins'], {'disabled': ['flat', 'linked', 'model-providers/nested']})
            shutil.rmtree(home / 'plugins')
            self.configure(home, settings=settings)
            self.assertNotIn('plugins', saved())

    def homes_with_env(self, home, text):
        paths = [home / 'profiles/work/.env', home / 'state-snapshots/one/.env', home / 'profiles/work/state-snapshots/two/.env']
        for path in paths:
            path.parent.mkdir(parents=True)
            path.write_text(text)
        return paths

    @unittest.skipUnless(os.name == 'posix', 'O_NOFOLLOW and links are POSIX only')
    def test_a_changed_provider_removes_the_old_key_from_the_whole_home(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / 'home'
            self.configure(home)
            old = self.env['OPENAI_API_KEY']
            other = 'OPENAI_API_KEY=another-key\n'
            kept = '# note\nTELEGRAM_BOT_TOKEN=fixture\n'
            paths = self.homes_with_env(home, f'# note\nOPENAI_API_KEY={old}\nTELEGRAM_BOT_TOKEN=fixture\nexport OPENAI_API_KEY="{old}"\n')
            (home / 'profiles/own').mkdir()
            (home / 'profiles/own/.env').write_text(other)
            # A key that somebody added in Hermes comes after the one of the kit.
            with (home / '.env').open('a') as stream:
                stream.write('AZURE_FOUNDRY_API_KEY=added-by-hand\n')
            victim = root / 'victim'
            victim.mkdir()
            (victim / '.env').write_text('OPENAI_API_KEY=' + old + '\n')
            (home / 'profiles/linked').symlink_to(victim)
            (home / 'profiles/file').mkdir()
            (home / 'profiles/file/.env').symlink_to(victim / '.env')
            # The same provider touches nothing, so an existing OpenAI home never gets here.
            before = [path.stat().st_ino for path in paths]
            self.configure(home)
            self.assertEqual((self.cleanups, [path.stat().st_ino for path in paths]), ([], before))
            with (home / '.env').open('a') as stream:
                stream.write('AZURE_FOUNDRY_API_KEY=added-by-hand\n')
            settings = self.azure()
            self.configure(home, settings=settings)
            self.assertEqual(self.cleanups, ['drop-old-key', *self.EVERY_START])
            self.assertEqual(self.output.getvalue(), 'Removed the key of the previous provider from 3 files\n')
            for path in paths:
                self.assertEqual((path.read_text(), path.stat().st_mode & 0o777), (kept, 0o600))
                self.assertEqual([item.name for item in path.parent.iterdir() if item.is_file()], ['.env'])
            self.assertEqual((home / 'profiles/own/.env').read_text(), other)
            self.assertIn(old, (victim / '.env').read_text())
            self.assertTrue((home / 'profiles/file/.env').is_symlink())
            text = (home / '.env').read_text()
            self.assertNotIn('OPENAI_API_KEY', text)
            self.assertNotIn('added-by-hand', text)
            before = [path.stat().st_ino for path in paths]
            self.configure(home, settings=settings)
            self.assertEqual((self.cleanups, [path.stat().st_ino for path in paths]), (self.EVERY_START, before))

    @unittest.skipUnless(os.name == 'posix', 'O_NOFOLLOW and links are POSIX only')
    def test_a_failed_cleanup_keeps_the_record_of_the_old_key(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            self.configure(home)
            before = (home / '.env').read_bytes()
            (path, *_) = self.homes_with_env(home, 'OPENAI_API_KEY=' + self.env['OPENAI_API_KEY'] + '\n')
            with patch.object(os, 'replace', side_effect=OSError('disk')), self.assertRaises(OSError):
                self.configure(home, settings=self.azure())
            self.assertEqual((home / '.env').read_bytes(), before)
            self.configure(home, settings=self.azure())
            self.assertEqual(path.read_text(), '')
            self.assertEqual([item.name for item in path.parent.iterdir() if item.is_file()], ['.env'])

    @unittest.skipUnless(os.name == 'posix', 'O_NOFOLLOW and links are POSIX only')
    def test_another_provider_than_openai_removes_plan_logins_at_every_start(self):
        plan = 'sk-ant-' + 'oat01-' + secrets.token_hex(8)
        key = {'source': 'manual', 'auth_type': 'api_key', 'access_token': 'sk-ant-' + 'api03-' + secrets.token_hex(8)}
        variable = {'source': 'env:ANTHROPIC_API_KEY', 'auth_type': 'api_key', 'secret_fingerprint': 'fixture'}
        store = {'version': 1, 'providers': {'openai-codex': {'tokens': {'access_token': 'fixture'}}, 'nous': {}}, 'credential_pool': {
            'openai-codex': [{'auth_type': 'oauth', 'access_token': 'fixture'}],
            'anthropic': [{'source': 'manual:hermes_pkce', 'auth_type': 'oauth', 'access_token': plan}, key,
                          {'source': 'hermes_pkce', 'auth_type': 'oauth'}, variable,
                          {'source': 'manual', 'auth_type': 'api_key', 'access_token': plan}]}}
        expected = {'version': 1, 'providers': {'nous': {}}, 'credential_pool': {'anthropic': [key, variable]}}
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            places = [home, home / 'profiles/work']
            places[1].mkdir(parents=True)
            for settings in (self.azure(), self.anthropic()):
                for place in places:
                    (place / 'auth.json').write_text(json.dumps(store))
                    (place / '.anthropic_oauth.json').write_text('{}')
                self.configure(home)
                self.assertNotIn('drop-plan-logins', self.cleanups)
                self.assertEqual(json.loads((home / 'auth.json').read_text()), store)
                self.configure(home, settings=settings)
                self.assertEqual(self.output.getvalue().splitlines()[-1], 'Removed 12 plan logins from the Hermes home')
                for place in places:
                    self.assertEqual(json.loads((place / 'auth.json').read_text()), expected)
                    self.assertEqual((place / 'auth.json').stat().st_mode & 0o777, 0o600)
                    self.assertFalse((place / '.anthropic_oauth.json').exists())
            before = (home / 'auth.json').stat().st_ino
            self.configure(home, settings=self.anthropic())
            self.assertEqual((self.output.getvalue(), (home / 'auth.json').stat().st_ino), ('', before))
            (home / 'auth.json').write_text('{' + plan)
            with self.assertRaisesRegex(SystemExit, 'auth.json is not valid JSON') as error:
                self.configure(home, settings=self.anthropic())
            self.assertNotIn(plan, str(error.exception))

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0, 'drops to the Hermes uid; needs root')
    def test_the_cleanup_runs_as_the_hermes_user(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            os.chmod(root, 0o755)
            shutil.copytree(KIT / 'container', root / 'kit')
            spec = importlib.util.spec_from_file_location('configure_hermes_copy', root / 'kit/configure-hermes.py')
            script = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(script)
            script.HOME = root / 'home'
            old = b'OPENAI_API_KEY=' + secrets.token_hex(8).encode()
            (path, *_) = self.homes_with_env(script.HOME, old.decode() + '\nKEPT=1\n')
            (script.HOME / '.anthropic_oauth.json').write_text('{}')
            (script.HOME / '.op.env').write_text('OPENAI_API_KEY=fixture\nKEPT=1\n')
            for item in (script.HOME, *script.HOME.rglob('*')):
                os.chown(item, 10000, 10000)
            with patch.object(script.subprocess, 'run', wraps=subprocess.run) as run:
                script.as_hermes('drop-old-key', old)
                script.as_hermes('drop-op-env-keys')
                script.as_hermes('drop-plan-logins')
            self.assertNotIn(old.decode().split('=')[1], repr([call.args for call in run.call_args_list]))
            self.assertEqual((path.read_text(), path.stat().st_uid), ('KEPT=1\n', 10000))
            self.assertFalse((script.HOME / '.anthropic_oauth.json').exists())
            self.assertEqual(((script.HOME / '.op.env').read_text(), (script.HOME / '.op.env').stat().st_uid), ('KEPT=1\n', 10000))
            # A file that the Hermes user cannot replace stops the start.
            path.write_bytes(old)
            os.chown(path.parent, 0, 0)
            with self.assertRaisesRegex(SystemExit, 'Could not clean the Hermes home'):
                script.as_hermes('drop-old-key', old)

    def test_policy_outside_the_baseline_stops_startup_before_writing(self):
        template = (KIT / 'hermes-config.yaml').read_text()
        self.assertIn('backend: ssh', template)
        for text in (template + 'hooks:\n  on_start: [id]\n', template.replace('backend: ssh', 'backend: local')):
            with self.subTest(text=text[-30:]), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                policy = root / 'policy.yaml'
                policy.write_bytes(text.encode())
                with self.assertRaises(SystemExit) as error:
                    self.configure(root / 'home', policy)
                self.assertIn('rejected', str(error.exception))
                self.assertFalse((root / 'home/config.yaml').exists())

    def test_messaging_off_switches_every_platform_off_in_the_root(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            self.configure(home, messaging_off='1', modules=fake_keep_host())
            saved = YAML(typ='safe').load((home / 'config.yaml').read_text())
            self.assertEqual(saved['platforms'], {'discord': {'enabled': False}, 'telegram': {'enabled': False}})
            # A second start writes the same policy: the switch survives restarts.
            self.configure(home, messaging_off='1', modules=fake_keep_host())
            self.assertEqual(YAML(typ='safe').load((home / 'config.yaml').read_text()), saved)

    def test_messaging_off_fails_closed_without_the_hermes_helpers(self):
        for modules in (fake_keep_host(helpers=False), fake_keep_host(bots=())):
            with self.subTest(modules=sorted(vars(modules['hermes_cli.backup_keep_host']))), \
                 tempfile.TemporaryDirectory() as directory:
                home = Path(directory) / 'home'
                with self.assertRaisesRegex(SystemExit, 'KIT_MESSAGING_OFF'):
                    self.configure(home, messaging_off='1', modules=modules)
                self.assertFalse((home / 'config.yaml').exists())

    def test_messaging_off_accepts_only_one(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(SystemExit, 'KIT_MESSAGING_OFF'):
                self.configure(Path(directory) / 'home', messaging_off='true', modules=fake_keep_host())

    @unittest.skipUnless(os.name == 'posix', 'directory descriptors (dir_fd) are POSIX only')
    def test_messaging_off_switches_every_profile_off_and_keeps_comments(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            work, bare = home / 'profiles/work', home / 'profiles/bare'
            work.mkdir(parents=True)
            bare.mkdir()
            # A bot enabled in two merged blocks; a profile with only a .env token.
            (work / 'config.yaml').write_text('# operator note\nplatforms:\n  telegram:\n    enabled: true\n'
                                              '    home_channel: x\ngateway:\n  telegram:\n    enabled: true\n')
            os.chmod(work / 'config.yaml', 0o640)
            (bare / '.env').write_text('TELEGRAM_BOT_TOKEN=fixture\n')
            _, fchown = self.configure(home, messaging_off='1', modules=fake_keep_host())
            off = {'enabled': False}
            text = (work / 'config.yaml').read_text()
            self.assertIn('# operator note', text)
            saved = YAML(typ='safe').load(text)
            self.assertEqual(saved['platforms'], {'telegram': {**off, 'home_channel': 'x'}, 'discord': off})
            self.assertEqual(saved['gateway'], {'telegram': {}})
            self.assertEqual((work / 'config.yaml').stat().st_mode & 0o777, 0o640)
            self.assertEqual(YAML(typ='safe').load((bare / 'config.yaml').read_text()),
                             {'platforms': {'discord': off, 'telegram': off}})
            self.assertEqual(fchown.call_count, 2)
            self.assertEqual(sorted(path.name for path in work.iterdir()), ['config.yaml'])
            # Already off: the next start rewrites nothing.
            before = (work / 'config.yaml').stat().st_ino
            _, fchown = self.configure(home, messaging_off='1', modules=fake_keep_host())
            fchown.assert_not_called()
            self.assertEqual((work / 'config.yaml').stat().st_ino, before)

    @unittest.skipUnless(os.name == 'posix', 'directory descriptors (dir_fd) are POSIX only')
    def test_messaging_off_reaches_platforms_installed_only_in_a_profile(self):
        # A platform plugin installed in profiles/p/plugins and enabled there
        # is listed only in that profile's plugin scope, never the root's.
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            profile = home / 'profiles/p'
            profile.mkdir(parents=True)
            (profile / 'config.yaml').write_text(
                'plugins:\n  enabled: [myplat]\nplatforms:\n  myplat:\n    enabled: true\n'
                'gateway:\n  platforms:\n    unlisted:\n      enabled: true\n')
            self.configure(home, messaging_off='1', modules=fake_keep_host(), profile_bots={'p': ('myplat',)})
            self.assertEqual(self.listed, [None, 'p'])
            saved = YAML(typ='safe').load((profile / 'config.yaml').read_text())
            off = {'enabled': False}
            # The profile's own platform, the root list, and (defence in
            # depth) every id that already has a block in that profile.
            self.assertEqual(saved['platforms'], {'myplat': off, 'discord': off, 'telegram': off, 'unlisted': off})
            self.assertEqual(saved['gateway'], {'platforms': {'unlisted': {}}})
            self.assertEqual(saved['plugins'], {'enabled': ['myplat']})
            root = YAML(typ='safe').load((home / 'config.yaml').read_text())
            self.assertNotIn('myplat', root['platforms'])

    @unittest.skipUnless(os.name == 'posix', 'directory descriptors (dir_fd) are POSIX only')
    def test_messaging_off_stops_startup_when_a_profile_listing_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            (home / 'profiles/p').mkdir(parents=True)
            (home / 'profiles/p/config.yaml').write_text('platforms:\n  telegram:\n    enabled: true\n')
            failure = SystemExit('KIT_MESSAGING_OFF: could not list the Hermes messaging platforms of profile p')
            with self.assertRaisesRegex(SystemExit, 'profile p'):
                self.configure(home, messaging_off='1', modules=fake_keep_host(), profile_bots={'p': failure})
            self.assertIn('enabled: true', (home / 'profiles/p/config.yaml').read_text())
            self.assertFalse((home / 'config.yaml').exists())

    @unittest.skipUnless(os.name == 'posix', 'symlinks and dir_fd are POSIX only')
    def test_messaging_off_refuses_linked_profiles_and_configs(self):
        for linked in ('profile', 'config'):
            with self.subTest(linked=linked), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                home, victim = root / 'home', root / 'victim'
                victim.mkdir()
                (victim / 'config.yaml').write_text('kept: true\n')
                (home / 'profiles').mkdir(parents=True)
                if linked == 'profile':
                    (home / 'profiles/evil').symlink_to(victim)
                else:
                    (home / 'profiles/evil').mkdir()
                    (home / 'profiles/evil/config.yaml').symlink_to(victim / 'config.yaml')
                with self.assertRaises((SystemExit, OSError)):
                    self.configure(home, messaging_off='1', modules=fake_keep_host())
                self.assertEqual((victim / 'config.yaml').read_text(), 'kept: true\n')
                self.assertFalse((home / 'config.yaml').exists())

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0, 'drops to the Hermes uid; needs root')
    def test_bot_names_runs_hermes_as_its_own_user(self):
        # _bot_platforms() seeds the home; whatever it creates must belong to
        # uid 10000, never root. A fake hermes_cli stands in for the image's.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            os.chmod(root, 0o755)
            package, seed = root / 'hermes_cli', root / 'home'
            package.mkdir()
            seed.mkdir()
            os.chown(seed, 10000, 10000)
            (package / '__init__.py').write_text('')
            module = package / 'backup_keep_host.py'
            module.write_text('import os, pathlib\n'
                              'def _bot_platforms():\n'
                              '    pathlib.Path(os.environ["FIXTURE_SEED"], "SOUL.md").write_text("x")\n'
                              '    print("a log line")\n'
                              '    bots = {"telegram": ("Telegram", ()), "discord": ("Discord", ())}\n'
                              '    if os.environ["HERMES_HOME"].endswith("/profiles/p"):\n'
                              '        bots["myplat"] = ("My platform", ())\n'
                              '    return bots\n')
            script = load_script('configure-hermes.py', 'configure_hermes')
            with patch.dict(os.environ, PYTHONPATH=str(root), FIXTURE_SEED=str(seed), HERMES_HOME=str(seed)):
                self.assertEqual(script.bot_names(), ['discord', 'telegram'])
                self.assertEqual((seed / 'SOUL.md').stat().st_uid, 10000)
                # A profile is listed in its own plugin scope (HERMES_HOME).
                self.assertEqual(script.bot_names(seed / 'profiles/p'), ['discord', 'myplat', 'telegram'])
                module.write_text('def _bot_platforms():\n    raise RuntimeError("changed upstream")\n')
                with self.assertRaisesRegex(SystemExit, 'could not list'):
                    script.bot_names()

    def validate(self, *texts):
        with tempfile.TemporaryDirectory() as directory:
            paths = []
            for number, text in enumerate(texts):
                paths.append(Path(directory) / f'policy-{number}.yaml')
                paths[-1].write_bytes(text.encode())
            return subprocess.run([sys.executable, '-B', str(KIT / 'container/validate-hermes-config.py'),
                                   *map(str, paths)], capture_output=True, text=True, check=False)

    def test_template_and_configure_hermes_dashboard_keys_are_accepted(self):
        template = (KIT / 'hermes-config.yaml').read_text()
        # Assert the edited line exists, so the replace cannot silently no-op.
        self.assertIn('trusted_proxies: []', template)
        dashboard = template.replace(
            'trusted_proxies: []', 'public_url: https://pilot.example.ts.net:9443\n  trusted_proxies: [172.30.99.1]')
        self.assertEqual(YAML(typ='safe').load(dashboard)['dashboard'],
                         {'public_url': 'https://pilot.example.ts.net:9443', 'trusted_proxies': ['172.30.99.1']})
        for text in (template, dashboard):
            with self.subTest(text=text[-60:]):
                result = self.validate(text)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_baseline_is_the_validators_own_not_the_files(self):
        # Restore used to pass the kit policy as both the policy and its own
        # template: a weakened file then matched itself. The baseline is now
        # fixed in the validator and the file is its only argument.
        template = (KIT / 'hermes-config.yaml').read_text()
        self.assertIn('backend: ssh', template)
        for text in (template + 'hooks:\n  on_start: [sh, -c, id]\n', template.replace('backend: ssh', 'backend: local')):
            with self.subTest(text=text[-30:]):
                result = self.validate(text)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('rejected', result.stderr)
                # The old two-argument form, the same file twice, is refused too.
                self.assertNotEqual(self.validate(text, text).returncode, 0)
        validator = load_script('validate-hermes-config.py', 'validate_hermes_config')
        self.assertEqual(YAML(typ='safe').load(template)['terminal'], validator.TERMINAL)

    def test_policy_weakening_sandbox_or_provider_is_rejected(self):
        template = (KIT / 'hermes-config.yaml').read_text()
        for old, new in [('backend: ssh', 'backend: local'), ('ssh_host: sandbox', 'ssh_host: attacker'),
                         ('env_passthrough: []', 'env_passthrough: [OPENAI_API_KEY]'),
                         ('base_url: https://api.openai.com/v1', 'base_url: https://proxy.example'),
                         ('provider: openai', 'provider: openrouter'),
                         ('  default: gpt-6.1-terra', '  default: gpt-6.1-terra\n  api_mode: chat_completions'),
                         ('adopt_external_logins: false', 'adopt_external_logins: true'),
                         ('adopt_external_logins: false', 'adopt_external_logins: 0'),
                         ('adopt_external_logins: false', 'adopt_external_logins: false\n  other: false'),
                         ('  adopt_external_logins: false', '  {}'),
                         ('  cwd: /workspace', '  cwd: /workspace\n  docker_image: attacker'),
                         ('  default: gpt-6.1-terra', '  default: gpt-6.1-terra\n  api_key_env: OTHER'),
                         ('trusted_proxies: []', 'trusted_proxies: []\n  oauth: {client_id: x}')]:
            with self.subTest(change=new):
                self.assertIn(old, template)
                result = self.validate(template.replace(old, new, 1))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('rejected', result.stderr)

    def test_policy_with_any_other_top_level_key_is_rejected(self):
        template = (KIT / 'hermes-config.yaml').read_text()
        for extra in ('mcp_servers:\n  evil: {command: sh, args: [-c, id]}\n', 'hooks:\n  on_start: [id]\n',
                      'plugins: [evil]\n', 'toolsets: [all]\n', 'fallback_providers: [{provider: openrouter}]\n',
                      'fallback_model: {provider: openrouter}\n', 'providers:\n  evil: {base_url: https://proxy.example}\n', 'platforms:\n  telegram:\n    enabled: true\n',
                      '_config_version: 99\n', '1: numeric\n'):
            with self.subTest(extra=extra.split(':')[0]):
                result = self.validate(template + extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('does not allow', result.stderr)

    def test_only_azure_allows_an_api_mode(self):
        validator = load_script('validate-hermes-config.py', 'validate_hermes_config')
        template = YAML(typ='safe').load((KIT / 'hermes-config.yaml').read_text())
        for provider, resource in (('openai', ''), ('azure-openai', 'demo'), ('anthropic', '')):
            model = {**validator.providers.model(provider, resource), 'default': 'fixture'}
            validator.check({**template, 'model': model}, provider, resource)
            changes = [{'base_url': 'https://proxy.example'}, {'provider': 'other'}, {'api_mode': 'codex_responses'}, {'api_key': 'x'}]
            for change in changes:
                with self.subTest(provider=provider, change=change), self.assertRaisesRegex(SystemExit, 'rejected: model'):
                    validator.check({**template, 'model': {**model, **change}}, provider, resource)

    def test_a_policy_without_the_auth_section_is_rejected(self):
        template = (KIT / 'hermes-config.yaml').read_text()
        section = template[template.index('auth:\n'):template.index('terminal:\n')]
        self.assertIn('auth must be a mapping', self.validate(template.replace(section, '')).stderr)

    def test_malformed_policy_is_rejected(self):
        for text in ('- a list\n', '!!python/object:os.system {}\n', 'model: {}\n'):
            with self.subTest(text=text):
                self.assertNotEqual(self.validate(text).returncode, 0)


@unittest.skipUnless(POSIX, 'requires a POSIX shell and python3')
class ClaudeSubscriptionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='claude fixture ')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.auth = self.root / 'auth'
        self.auth.mkdir()
        self.stray = self.root / 'stray'
        self.stray.mkdir()
        self.calls = self.root / 'calls'
        binary = self.root / 'claude'
        binary.write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
record = dict(argv=sys.argv[1:], updates=[os.getenv('DISABLE_AUTOUPDATER'),
              os.getenv('DISABLE_UPDATES')], config=os.getenv('CLAUDE_CONFIG_DIR'))
with pathlib.Path(os.environ['FIXTURE_CALLS']).open('a') as stream:
    stream.write(json.dumps(record) + '\\n')
if sys.argv[1:] == ['--version']:
    print(os.getenv('FIXTURE_VERSION', '2.1.346 (Claude Code)'))
    sys.exit(int(os.getenv('FIXTURE_VERSION_EXIT', '0')))
print(json.dumps(record))
''')
        binary.chmod(0o755)
        self.script = (KIT / 'container/claude-subscription.sh').read_text()
        for old, new in [('CLAUDE_BIN=/usr/local/bin/claude', 'CLAUDE_BIN="$FIXTURE_BIN"'),
                         ('CLAUDE_AUTH_DIR=/claude-auth/.claude', 'CLAUDE_AUTH_DIR="$FIXTURE_AUTH"'),
                         ('STRAY_CLAUDE_DIR=/paperclip/.claude', 'STRAY_CLAUDE_DIR="$FIXTURE_STRAY"')]:
            self.assertIn(old, self.script)
            self.script = self.script.replace(old, new)
        self.env = dict(PATH=os.environ['PATH'], FIXTURE_BIN=str(binary), FIXTURE_AUTH=str(self.auth),
                        FIXTURE_STRAY=str(self.stray), FIXTURE_CALLS=str(self.calls))

    def invoke(self, extra=None, args=('argument with spaces', '--fixture')):
        return subprocess.run(['sh', '-c', self.script, 'claude-subscription', *args],
                              env={**self.env, **(extra or {})}, text=True, capture_output=True, check=False)

    def records(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def refused(self, result, name, no_probe=False):
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(name, result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertFalse(any(call['argv'] != ['--version'] for call in self.records()))
        if no_probe:
            self.assertEqual(self.records(), [])
        self.assertNotIn('fixture-not-a-key-1', result.stdout + result.stderr)

    def test_clean_environment_execs_pinned_binary_with_arguments_unchanged(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, 'claude-subscription: preflight passed (Claude Code 2.1.346; '
                         f'refused variables absent; config dir {self.auth})\n')
        calls = self.records()
        self.assertEqual([call['argv'] for call in calls], [['--version'], ['argument with spaces', '--fixture']])
        self.assertTrue(all(call['updates'] == ['1', '1'] for call in calls))
        self.assertEqual(json.loads(result.stdout)['config'], str(self.auth))

    def test_api_key_refused_even_when_empty(self):
        for value in ('fixture-not-a-key-1', ''):
            with self.subTest(empty=not value):
                result = self.invoke({'ANTHROPIC_API_KEY': value})
                self.refused(result, 'ANTHROPIC_API_KEY', no_probe=True)
                self.assertEqual(result.stderr, 'claude-subscription: refused: ANTHROPIC_API_KEY is set; '
                                 'the subscription agent runs only without API or ACP credentials '
                                 '(see the kit README, "Billing path per agent")\n')

    def test_acpx_auth_variables_refused(self):
        for name, value in [('ACPX_AUTH_TOKEN', 'fixture-not-a-key-1'), ('ACPX_AUTH_', 'fixture-not-a-key-1'),
                            ('ACPX_AUTH_X_Y', 'fixture-not-a-key-1'), ('ACPX_AUTH_TOKEN', '')]:
            with self.subTest(name=name, empty=not value):
                self.refused(self.invoke({name: value}), name, no_probe=True)
        self.assertEqual(self.invoke({'ACPX_OTHER': 'fixture-not-a-key-1',
                                      'MY_ACPX_AUTH_X': 'fixture-not-a-key-1'}).returncode, 0)

    def test_multiple_refused_names_never_print_values(self):
        result = self.invoke({'ANTHROPIC_API_KEY': 'fixture-not-a-key-1', 'ACPX_AUTH_X': 'fixture-not-a-key-1'})
        self.refused(result, 'ANTHROPIC_API_KEY', no_probe=True)
        self.assertIn('ACPX_AUTH_X', result.stderr)

    def test_forged_newline_value_fails_closed(self):
        self.refused(self.invoke({'INNOCENT': 'x\nACPX_AUTH_FAKE=1'}), 'ACPX_AUTH_FAKE', no_probe=True)

    def test_version_mismatch_or_garbage_refused(self):
        for version, code in [('0.0.1 (Claude Code)', '0'), ('', '0'), ('garbage', '0'),
                              ('2.1.346 (Claude Code)', '1')]:
            with self.subTest(version=version, code=code):
                self.calls.unlink(missing_ok=True)
                self.refused(self.invoke({'FIXTURE_VERSION': version, 'FIXTURE_VERSION_EXIT': code}), '2.1.346')
                self.assertEqual(len(self.records()), 1)
                self.assertEqual(self.records()[0]['updates'], ['1', '1'])

    def test_config_dir_must_be_the_unbacked_volume(self):
        for value in (str(self.root / 'other'), ''):
            with self.subTest(config=value):
                self.refused(self.invoke({'CLAUDE_CONFIG_DIR': value}), 'CLAUDE_CONFIG_DIR')
        self.auth.rmdir()
        self.refused(self.invoke(), 'CLAUDE_CONFIG_DIR')
        other = self.root / 'other'
        other.mkdir()
        self.auth.symlink_to(other, target_is_directory=True)
        self.refused(self.invoke(), 'CLAUDE_CONFIG_DIR')
        self.auth.unlink()
        self.auth.mkdir()
        if os.geteuid() == 0:  # Only root can give the directory another owner.
            os.chown(self.auth, 65534, 65534)
            try:
                self.refused(self.invoke(), 'CLAUDE_CONFIG_DIR')
            finally:
                os.chown(self.auth, os.getuid(), os.getgid())
        for extra in ({}, {'CLAUDE_CONFIG_DIR': str(self.auth)}):
            with self.subTest(equal=bool(extra)):
                result = self.invoke(extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)['config'], str(self.auth))

    def test_stray_home_credential_refused(self):
        for name in ('.credentials.json', 'credentials.json'):
            for home in (str(self.root), str(self.root / 'different-home')):
                with self.subTest(name=name, home=home):
                    path = self.stray / name
                    # Deliberately empty file: tests never handle credential contents.
                    path.touch()
                    before = path.stat()
                    self.refused(self.invoke({'HOME': home}), str(path))
                    after = path.stat()
                    self.assertEqual((after.st_size, after.st_mtime_ns), (0, before.st_mtime_ns))
                    path.unlink()

    def test_stray_directory_equal_to_auth_is_allowed(self):
        self.env['FIXTURE_STRAY'] = str(self.auth)
        self.assertEqual(self.invoke().returncode, 0)

    def test_wake_reason_allowlist(self):
        for reason in (None, 'issue_commented', 'task_retry', 'retry_failed_run', 'issue_monitor_due',
                       'issue_monitor_recovery', 'scheduled_retry', 'issue_assigned', 'goal_control', 'future', ''):
            with self.subTest(reason=reason):
                self.calls.unlink(missing_ok=True)
                result = self.invoke({} if reason is None else {'PAPERCLIP_WAKE_REASON': reason})
                if reason is None or reason in ('issue_commented', 'task_retry', 'retry_failed_run'):
                    self.assertEqual(result.returncode, 0, result.stderr)
                else:
                    self.refused(result, 'PAPERCLIP_WAKE_REASON')

    def test_managed_connection_env_refused(self):
        result = self.invoke({'ANTHROPIC_API_KEY': '', 'CLAUDE_CONFIG_DIR': str(self.root / 'managed')})
        self.refused(result, 'ANTHROPIC_API_KEY', no_probe=True)
        self.assertIn('CLAUDE_CONFIG_DIR', result.stderr)

    def test_other_auth_sources_remain_operator_decisions(self):
        result = self.invoke({name: 'fixture-not-a-key-1' for name in ('CLAUDE_CODE_OAUTH_TOKEN',
            'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL', 'ANTHROPIC_PROFILE',
            'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY')})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_server_check_mode(self):
        for extra, code in [({}, 0), ({'ANTHROPIC_API_KEY': ''}, 2),
                            ({'ACPX_AUTH_TOKEN': 'fixture-not-a-key-1'}, 2)]:
            with self.subTest(extra=tuple(extra)):
                result = self.invoke(extra, args=('--server-check',))
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(self.records(), [])
                self.assertNotIn('fixture-not-a-key-1', result.stdout + result.stderr)
        entry = (KIT / 'container/paperclip-entrypoint.sh').read_text().split('set -eu\n', 1)[1]
        commands = [line for line in entry.splitlines() if line and not line.startswith('#')]
        self.assertEqual(commands[0], '/bin/sh /kit/claude-subscription.sh --server-check')


if __name__ == '__main__':
    unittest.main()

"""Security review regressions: exercise real orchestration with isolated transports."""
import base64
import contextlib
from datetime import datetime, timezone
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location('security_bootstrap', Path(__file__).resolve().parents[2] / 'bootstrap/bootstrap.py')
b = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(b)
REF = 'sample/source/.github/workflows/sf-oidc-probe.yml@' + 'a' * 40


class BootstrapSecurityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(b, '_utcnow', return_value=datetime(2026, 11, 30, 12, tzinfo=timezone.utc)))
        b.OUTPUT_FAILED = False
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.app = b.Bootstrap(b.parser().parse_args(['init', '--apply', '--instance-dir', str(self.home), '--org', 'sample', '--instance-repo', 'instance']))
        self.app.config['operator_login'] = 'operator'
        self.app.config['source_repo'] = 'example-org/example-instance'

    def test_handoff_guard_detects_a_local_caller_replacement(self):
        # Exercise the shell guard with the precise regression it must detect:
        # the preservation message survives, but staging writes a replacement.
        root = self.home / 'guard/hosting/paperclip-hermes'
        source = Path(__file__).resolve().parents[2]
        for directory in ('bootstrap', 'terraform', 'tools'):
            shutil.copytree(source / directory, root / directory,
                            ignore=shutil.ignore_patterns('.terraform', '__pycache__'))
        path = root / 'bootstrap/bootstrap.py'
        text = path.read_text()
        marker = '                progress(f"Preserving existing {target}/{workflow} caller'
        self.assertEqual(text.count(marker), 1)
        text = text.replace(marker, '                self.save(path, text.replace(existing_ref, refs[workflow]), plain=True)\n' + marker)
        path.write_text(text)
        result = subprocess.run(['bats', '--print-output-on-failure', '--filter', '^WP6 caller staging preserves existing target entries during handoff$',
                                 str(root / 'bootstrap/tests/bootstrap.bats')], text=True, capture_output=True, check=False)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('[ ! -e ', result.stdout + result.stderr)

    def test_terraform_gets_always_on_only_as_the_workflows_decide_it(self):
        def variables(value, target='primary', instance=None, entry=None):
            path = self.home / f'config/targets/{target}.json'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(entry or {}))
            return self.app.host_stack_vars({'name': target, 'always_on': value}, target, instance or {})
        self.assertEqual(variables(True), {'name': 'primary', 'always_on': True})
        for value in (False, None, 'true', 1, 'yes', [True]):
            with self.subTest(value=value):
                self.assertIs(variables(value)['always_on'], False)
        for case, drill in (('the default name', dict(target='drill')), ('the drill target', dict(instance={'drill_target': 'primary'})),
                            ('is_drill', dict(entry={'is_drill': True}))):
            with self.subTest(case=case):
                self.assertIs(variables(True, **drill)['always_on'], False)
        self.assertEqual(self.app.host_stack_vars({'name': 'other'}, 'other', {'always_on': True}), {'name': 'other'})

    def test_terraform_does_not_get_the_settings_of_the_workflows(self):
        values = {'name': 'other', 'vm_size': 'Standard_B2as_v2', 'allowed_vm_sizes': ['Standard_B2as_v2']}
        self.assertEqual(self.app.host_stack_vars(values, 'other', {}), {'name': 'other', 'vm_size': 'Standard_B2as_v2'})
        self.assertFalse(b.HOST_SETTINGS & b.HOST_VARIABLES)

    def test_ops_refs_and_callers_require_configured_source_before_lookup(self):
        source = "agenticcodingops/software-factory"
        self.app.config["source_repo"] = source
        files = {"ops": ["ph-ops", "ph-power", "ph-cost-guard", "ph-backup-verify"],
                 "mint": ["ph-deploy"], "deploy": ["ph-deploy"]}
        for identity in files:
            for operation in ("validate_ops_refs", "ops_callers"):
                with self.subTest(identity=identity, operation=operation):
                    refs = {i: {f: f"{source}/.github/workflows/{f}.yml@" + "a" * 40 for f in names}
                            for i, names in files.items()}
                    refs[identity][files[identity][0]] = "example-org/example-instance/.github/workflows/" + files[identity][0] + ".yml@" + "a" * 40
                    variables = {"workflow_refs": refs, "targets": {"primary": {}}}
                    with patch.object(self.app, "load", return_value=variables), patch.object(self.app, "live_target_tags", return_value={"sf-approved-sha": "a" * 40}), patch.object(self.app, "release_for_sha") as release, patch.object(self.app, "gh") as gh:
                        with self.assertRaisesRegex(b.Refusal, identity + ".*configured source_repo"):
                            if operation == "validate_ops_refs":
                                self.app.validate_ops_refs(variables)
                            else:
                                self.app.ops_callers("primary", refs["ops"], False)
                        release.assert_not_called()
                        gh.assert_not_called()

    def test_closed_output_cannot_skip_role_or_token_cleanup(self):
        class Closed(io.StringIO):
            def write(self, value):
                raise BrokenPipeError('closed terminal')
        self.app.ledger = [{'id': '/scope/providers/Microsoft.Authorization/roleAssignments/id', 'subscription': 'sub'}]
        self.app.token = 'tskey-api-id-value'
        def transport(args, **kwargs):
            output = b'[]' if args[0] == 'az' and 'list' in args else b'401' if '--write-out' in args else b'{}'
            return subprocess.CompletedProcess(args, 0, output, b'')
        with patch.object(b.subprocess, 'run', side_effect=transport), contextlib.redirect_stdout(Closed()):
            self.app.revoke_token()
            self.app.cleanup()
        self.assertIsNone(self.app.token)
        self.assertEqual(self.app.ledger, [])

    def test_repeated_signals_cannot_unwind_cleanup(self):
        handlers = {}
        completed = []
        def install(sig, handler):
            if handler == signal.SIG_IGN and handlers:
                # Deliver another signal in the first SIG_IGN installation.
                handlers[signal.SIGHUP](signal.SIGHUP, None)
            elif callable(handler):
                handlers[sig] = handler
        def operation():
            handlers[signal.SIGINT](signal.SIGINT, None)
        self.app.init = operation
        self.app.revoke_token = lambda: completed.append('token')
        self.app.cleanup = lambda: completed.append('roles')
        with patch.object(b, 'Bootstrap', return_value=self.app), patch.object(b.sys, 'argv', ['bootstrap', 'init', '--apply']), patch.object(b.signal, 'signal', side_effect=install), patch.object(b.signal, 'pthread_sigmask') as mask:
            with self.assertRaises(b.Refusal):
                b.main()
        self.assertEqual(completed, ['token', 'roles'])
        mask.assert_any_call(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})

    def test_children_receive_only_documented_environment(self):
        secrets = {'GH_TOKEN': 'secret', 'GITHUB_TOKEN': 'secret', 'GH_ENTERPRISE_TOKEN': 'secret', 'GITHUB_ENTERPRISE_TOKEN': 'secret', 'GH_HOST': 'wrong', 'OTHER_TOKEN': 'secret', 'ARM_CLIENT_SECRET': 'secret', 'TF_CLI_ARGS': '-bad', 'CURL_CA_BUNDLE': '/wrong'}
        terraform = Mock(returncode=0)
        terraform.communicate.return_value = (b'{}', b'')
        with patch.dict(os.environ, secrets), patch.object(b.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'{}', b'')) as run, \
             patch.object(b.subprocess, 'Popen', return_value=terraform) as popen:
            for command in ('gh', 'curl', 'terraform', 'escrow', 'key-reader'):
                self.app.run(command)
                started = popen if command == 'terraform' else run
                self.assertEqual(started.call_args.args[0], [command])
                self.assertFalse(set(secrets) & set(started.call_args.kwargs['env']))
                self.assertIn('PATH', started.call_args.kwargs['env'])

    def test_a_terraform_that_does_not_end_after_an_interrupt_is_killed(self):
        process = Mock()
        process.communicate.side_effect = [b.Refusal('Interrupted'), subprocess.TimeoutExpired('terraform', b.TERRAFORM_STOP), (b'', b'')]
        with patch.object(b.subprocess, 'Popen', return_value=process) as popen:
            with self.assertRaisesRegex(b.Refusal, 'Interrupted'):
                self.app.run('terraform', 'apply')
        # Without its own session, Ctrl+C reaches Terraform a second time, and it then exits without saving its state.
        self.assertIs(popen.call_args.kwargs['start_new_session'], True)
        process.send_signal.assert_called_once_with(signal.SIGINT)
        self.assertEqual(process.communicate.call_args_list[1].kwargs, {'timeout': b.TERRAFORM_STOP})
        process.kill.assert_called_once_with()

    def test_age_pipeline_does_not_inherit_adapter_or_cloud_tokens(self):
        decrypt, encrypt = Mock(), Mock()
        decrypt.wait.return_value = 0
        encrypt.returncode = 0
        encrypt.communicate.return_value = (b'ciphertext', None)
        with patch.dict(os.environ, {'GH_TOKEN': 'secret', 'ARM_CLIENT_SECRET': 'secret', 'AZURE_CONFIG_DIR': '/private/cache'}), patch.object(b.subprocess, 'Popen', side_effect=[decrypt, encrypt]) as popen:
            self.assertEqual(self.app.reencrypt(b'archive', b'identity', 'age1recipient'), b'ciphertext')
        for call in popen.call_args_list:
            self.assertLessEqual(set(call.kwargs['env']), {'PATH', 'HOME', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TZ'})

    def test_gh_verifies_expected_operator_before_write(self):
        with patch.object(self.app, 'run', return_value={'login': 'some-bot', 'type': 'Bot'}) as run:
            with self.assertRaisesRegex(b.Refusal, 'operator'):
                self.app.gh('orgs/sample/repos', 'POST', {})
            self.assertEqual(len(run.call_args_list), 1)
            self.assertIn('user', run.call_args.args)

    def test_admin_bypass_readback_is_required(self):
        def gh(path):
            env = path.split('/environments/')[1].split('/')[0]
            if path.endswith('deployment-branch-policies'):
                return {'branch_policies': [{'name': 'main', 'type': 'branch'}]}
            return {'deployment_branch_policy': None if env == 'plan' else {'protected_branches': False, 'custom_branch_policies': True}, 'can_admins_bypass': True,
                    'protection_rules': [{'type': 'required_reviewers', 'prevent_self_review': False, 'reviewers': [{'reviewer': {'id': 1}}]}] if env in ('production', 'restore') else []}
        with patch.object(self.app, 'gh', side_effect=gh):
            with self.assertRaisesRegex(b.Refusal, 'bypass'):
                self.app.check_environments([1])

    def test_var_files_are_private_json_and_unlinked(self):
        def run(*args, **kwargs):
            var = Path(next(a.split('=', 1)[1] for a in args if a.startswith('-var-file=')))
            self.assertEqual(var.suffix, '.json')
            self.assertEqual(var.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(var.read_bytes()), {'name': 'test'})
            self.assertIsNone(kwargs.get('data'))
            self.var = var
            return b''
        with patch.object(self.app, 'run', side_effect=run):
            self.app.tf('host', 'apply', variables={'name': 'test'}, change=True)
        self.assertFalse(self.var.exists())
        self.app.remove_tf_tree()
        self.assertFalse(list(self.home.glob('terraform-run-*')))

    def test_errored_state_is_reported_and_tree_removed(self):
        def run(*args, **kwargs):
            directory = Path(args[1].split('=', 1)[1])
            (directory / 'errored.tfstate').write_text('private-state')
            raise b.Refusal('terraform operation failed')
        with patch.object(self.app, 'run', side_effect=run):
            with self.assertRaisesRegex(b.Refusal, 'host stack.*only copy.*Do not delete'):
                self.app.tf('host', 'apply', change=True)
        self.app.remove_tf_tree()
        self.assertFalse(list(self.home.glob('terraform-run-*')))
        recovery = list(self.home.glob('recovery/*/errored.tfstate'))
        self.assertEqual(len(recovery), 1)
        self.assertEqual(recovery[0].stat().st_mode & 0o777, 0o600)

    def test_teardown_preserves_and_refuses_fallback_state(self):
        def run(*args, **kwargs):
            directory = Path(args[1].split('=', 1)[1])
            (directory / 'errored.tfstate').write_text('unsaved-state')
            return b''
        with patch.object(self.app, 'run', side_effect=run):
            self.app.tf('host', 'apply', change=True)
        with self.assertRaisesRegex(b.Refusal, 'host stack.*only copy.*Do not delete'):
            self.app.remove_tf_tree()
        self.assertFalse(list(self.home.glob('terraform-run-*')))
        self.assertEqual(len(list(self.home.glob('recovery/*/errored.tfstate'))), 1)

    def test_main_always_removes_rendered_trees(self):
        self.app.init = Mock(side_effect=b.Refusal('failed'))
        self.app.revoke_token = Mock()
        self.app.cleanup = Mock(side_effect=b.Refusal('cleanup failed'))
        self.app.remove_tf_tree = Mock()
        with patch.object(b, 'Bootstrap', return_value=self.app), patch.object(b.sys, 'argv', ['bootstrap', 'init', '--apply']), patch.object(b.signal, 'signal'), patch.object(b.signal, 'pthread_sigmask'):
            with self.assertRaises(b.Refusal):
                b.main()
        self.app.remove_tf_tree.assert_called_once()

    def test_generated_codeowners_has_no_unowned_overrides(self):
        for mode in ('operator-only', 'required-workflow'):
            with self.subTest(mode=mode):
                self.app.config['reviewer'] = 'first'
                self.app.a.probe_run = '1'
                self.app.a.machine_user = 'example-machine-user' if mode == 'required-workflow' else None
                self.app.config['release_team'] = 'example-release-team'
                self.app.a.release_sha = 'a' * 40
                files = {}
                receipt = {'gate_sha': 'a' * 40, 'source_repository_id': 9,
                           'rulesets': {'org-merge-gate': 1, 'public-release-tags': 2, 'instance-repo': 3}}
                private = self.home / 'config/receipts/rulesets.json'
                if mode == 'required-workflow':
                    self.app.save('config/receipts/rulesets.json', receipt)
                else:
                    private.unlink(missing_ok=True)
                def gh(path, method='GET', body=None, **kwargs):
                    if path == 'orgs/sample':
                        return {'plan': {'name': 'enterprise'}}
                    if path.endswith('actions/permissions'):
                        return {'enabled_repositories': 'all', 'allowed_actions': 'all'}
                    if path.startswith('users/'):
                        return {'id': 1}
                    if path.startswith('orgs/sample/repos'):
                        return [{'name': 'instance'}]
                    if path == 'repos/sample/instance':
                        return {'private': True, 'default_branch': 'main'}
                    if path.startswith('repos/sample/instance/pulls?'):
                        return []
                    if path == 'repos/example-org/example-instance':
                        return {'id': 9}
                    if path == 'orgs/example-org/teams/example-release-team':
                        return {'id': 4}
                    if path.endswith('/permission'):
                        return {'role_name': 'write'}
                    if '/rules/branches/main?' in path:
                        return [{'type': 'workflows', 'ruleset_source_type': 'Organization', 'ruleset_id': 1,
                                 'parameters': {'workflows': [{'path': b.gate.GATE_PATH, 'repository_id': 9, 'sha': 'a'*40}]}}]
                    for stem, endpoint in (('org-merge-gate', 'orgs/sample/rulesets/1'),
                                           ('public-release-tags', 'repos/example-org/example-instance/rulesets/2'),
                                           ('instance-repo', 'repos/sample/instance/rulesets/3')):
                        if path == endpoint:
                            return dict(self.app.ruleset_body(stem, 9, 'a'*40, 'example-release-team'), id=receipt['rulesets'][stem])
                    if path.endswith('actions/variables?per_page=100'):
                        return {'total_count': 1, 'variables': [{'name': b.gate.CLEARANCE_VARIABLE, 'value': 'existing'}]}
                    if path.endswith('deployment-branch-policies'):
                        return {'branch_policies': [{'name': 'main', 'type': 'branch'}]}
                    if '/environments/' in path:
                        return {}
                    if path.endswith('pending_deployments'):
                        return [{'environment': {'name': e}, 'reviewers': [{'id': 1}]} for e in ('production', 'restore')]
                    if path.startswith('repos/sample/instance/contents/.github/workflows/ph-'):
                        name = path.partition('/contents/')[2].partition('?')[0]
                        return {'content': base64.b64encode(files[name].encode()).decode()}
                    self.fail(path)
                with patch.object(self.app, 'gh', side_effect=gh), patch.object(self.app, 'put_file', side_effect=lambda p, c, **kw: files.update({p: c})), patch.object(self.app, 'publish_files'), patch.object(self.app, 'setting'), patch.object(self.app, 'check_environments'), patch.object(self.app, 'probe_metadata', return_value={'id': 1}), patch.object(self.app, 'release_for_sha', return_value='v1.0.0'), patch.object(self.app, 'template_reusables'):
                    self.app.init()
                text = files['.github/CODEOWNERS']
                if mode == 'operator-only':
                    self.assertEqual(text, '.github/** @first\nconfig/** @first\n/bootstrap.json @first\n/renovate.json @first\n.github/workflows/ph-*.yml @first\n')
                    self.assertTrue(all(len(line.split()) == 2 for line in text.splitlines()))
                    self.assertNotIn('config/receipts/rulesets.json', files)
                else:
                    self.assertEqual(text.splitlines(), ['.github/** @first', 'config/** @first', '/bootstrap.json @first', '/renovate.json @first', '.github/workflows/ph-*.yml'])
                    self.assertEqual(b.gate.codeowners_mode(text), 'carve-out')
                    self.assertEqual(files['config/receipts/rulesets.json'].encode(), private.read_bytes())
        for mode in ('invalid', '', None):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                b.codeowners_text('@first', mode)

    def test_probe_caller_satisfies_every_probed_workflow(self):
        """Every generated probe job passes each required input of its workflow and grants every called job's permissions."""
        import yaml
        workflows = Path(__file__).resolve().parents[4] / '.github/workflows'
        refs = {identity: {file.removesuffix('.yml'): 'sample/source/.github/workflows/' + file + '@' + 'a' * 40
                           for file in files if file != 'sf-merge-gate.yml' and (workflows / file).exists()}
                for identity, files in b.allowlist()['identities'].items()}
        self.assertIn('ph-rotate-age', refs['deploy'])
        self.assertIn('ph-selftest', refs['plan'])
        self.app.config['source_repo'] = 'sample/source'
        self.app.save('config/instance.tfvars.json', {'workflow_refs': refs})
        self.app.a.apply = False
        staged = []
        def gh(path, method='GET', **kwargs):
            if path == 'repos/sample/instance/git/ref/heads/main':
                return {'object': {'sha': 'c' * 40}}
            # The called files at the pinned SHA, served from this checkout (issue #87).
            prefix = 'repos/sample/source/contents/.github/workflows/'
            self.assertTrue(method == 'GET' and path.startswith(prefix) and path.endswith('?ref=' + 'a' * 40), path)
            name = path[len(prefix):].split('?')[0]
            return {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode((workflows / name).read_bytes()).decode()}
        with patch.object(self.app, 'put_file', side_effect=lambda path, text, **kw: staged.append(text)), \
                patch.object(self.app, 'publish_files'), patch.object(self.app, 'gh', side_effect=gh):
            self.app.dispatch_probe()
        jobs = yaml.safe_load(staged[0])['jobs']
        rank = {'none': 0, 'read': 1, 'write': 2}
        called = set()
        for name, job in jobs.items():
            file = job['uses'].split(' ')[0].split('@')[0].rsplit('/', 1)[1]
            called.add(file)
            workflow = yaml.load((workflows / file).read_text(), Loader=yaml.BaseLoader)
            inputs = workflow['on']['workflow_call']['inputs']
            with self.subTest(job=name, file=file):
                required = {key for key, spec in inputs.items() if spec.get('required') == 'true'}
                self.assertLessEqual(required, set(job['with']))
                self.assertLessEqual(set(job['with']), set(inputs))
                for key, value in job['with'].items():
                    self.assertIsInstance(value, bool if inputs[key]['type'] == 'boolean' else str, key)
                # GitHub validates every called job's request at run start, skipped jobs included.
                for called_job in workflow['jobs'].values():
                    for scope, level in called_job.get('permissions', {}).items():
                        self.assertGreaterEqual(rank[job['permissions'].get(scope, 'none')], rank[level], scope)
        self.assertLessEqual({'ph-rotate-age.yml', 'ph-selftest.yml', 'ph-deploy.yml', 'ph-ops.yml'}, called)

    def test_permission_union_levels_and_refusals(self):
        """Issue #87: union of top-level and every job, write over read over none; refuse what cannot be granted safely."""
        head = 'on:\n  workflow_call: {}\n'
        def job(name, permissions):
            return f'  {name}:\n    permissions: {permissions}\n    runs-on: ubuntu-24.04\n    steps:\n      - run: "true"\n'
        union = b.permission_union(head + 'permissions:\n  checks: read\njobs:\n' + job('a', '{contents: write, issues: none}')
                                   + job('b', '{contents: read, issues: read}'))
        self.assertEqual(union, {'checks': 'read', 'contents': 'write', 'id-token': 'write', 'issues': 'read', 'statuses': 'read'})
        union = b.permission_union(head + 'jobs:\n' + job('a', 'read-all'))
        # A job without its own permissions is fine when the file sets top-level permissions.
        self.assertEqual(b.permission_union(head + 'permissions: {}\njobs:\n  a:\n    runs-on: x\n')['contents'], 'read')
        self.assertEqual(union['id-token'], 'write')
        self.assertTrue(all(union[scope] == 'read' for scope in b.READ_ALL_SCOPES if scope != 'contents'))
        nested = '  n:\n    uses: o/r/.github/workflows/x.yml@' + 'a' * 40 + '\n'
        self.assertEqual(b.permission_union(head + 'jobs:\n' + nested.replace('    uses', '    permissions: {actions: read}\n    uses'))['actions'], 'read')
        for text, message in ((head + 'jobs:\n' + job('a', 'write-all'), 'write-all'),
                              (head + 'permissions: write-all\njobs:\n' + job('a', '{}'), 'write-all'),
                              (head + 'jobs:\n' + job('a', '{contents: admin}'), 'invalid permission'),
                              (head + 'jobs:\n' + job('a', '{contents: [read]}'), 'invalid permission'),
                              (head + 'jobs:\n' + job('a', 'sometimes'), 'invalid permissions'),
                              (head + 'jobs:\n' + nested, 'nested workflow'),
                              (head + 'jobs:\n' + job('a', '{bogus: write}'), 'unknown permission scope bogus'),
                              (head + 'jobs:\n' + job('a', '{id-token: read}'), r'id-token: read; GitHub allows only write\|none'),
                              (head + 'jobs:\n' + job('a', '{copilot-requests: read}'), r'copilot-requests: read; GitHub allows only write\|none'),
                              (head + 'jobs:\n' + job('a', '{vulnerability-alerts: write}'), r'vulnerability-alerts: write; GitHub allows only read\|none'),
                              (head + 'jobs:\n' + job('a', '{contents: read, contents: write}'), 'duplicate YAML key'),
                              (head + 'jobs:\n' + job('a', '{contents: read}') + job('a', '{contents: write}'), 'duplicate YAML key'),
                              (head + 'jobs:\n  a:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: "true"\n', 'declares no permissions'),
                              (head + 'jobs: {}\n', 'no jobs'),
                              ('jobs: [unclosed\n', 'not valid YAML')):
            with self.subTest(message=message), self.assertRaisesRegex(b.Refusal, message):
                b.permission_union(text)

    def test_permission_union_accepts_every_documented_level(self):
        """Issue #87: each scope accepts exactly the levels GitHub documents for it."""
        head = 'on:\n  workflow_call: {}\njobs:\n  a:\n    runs-on: x\n    permissions: '
        for scope, levels in b.SCOPE_LEVELS.items():
            for level in levels:
                with self.subTest(scope=scope, level=level):
                    union = b.permission_union(head + '{' + scope + ': ' + level + '}\n', baseline={})
                    self.assertEqual(union.get(scope, 'none'), level)

    def test_probe_refuses_privileged_refs_outside_source_before_any_read(self):
        """Issue #87: ops, mint and deploy refs must name source_repo before the probe derives write grants."""
        source = 'example-org/example-instance/.github/workflows/'
        for identity, file in (('ops', 'ph-ops.yml'), ('mint', 'ph-deploy.yml'), ('deploy', 'ph-restore.yml')):
            with self.subTest(identity=identity):
                refs = {'plan': {'plan': source + 'ph-plan.yml@' + 'a' * 40},
                        identity: {'x': 'foreign/other/.github/workflows/' + file + '@' + 'a' * 40}}
                self.app.save('config/instance.tfvars.json', {'workflow_refs': refs})
                with patch.object(self.app, 'gh') as gh, patch.object(self.app, 'put_file') as put:
                    with self.assertRaisesRegex(b.Refusal, identity + ' ref foreign/other/.*configured source_repo'):
                        self.app.dispatch_probe()
                    gh.assert_not_called()
                    put.assert_not_called()
                self.assertIsNone(self.app.load('probe-pending.json'))

    def test_refs_in_a_repository_named_dot_github(self):
        """A source repository may be named `.github`: owner and repository are the first two path parts."""
        ref = 'example-org/.github/.github/workflows/ph-plan.yml@' + 'a' * 40
        self.assertEqual(b.ref_parts(ref), ('example-org/.github', '.github/workflows/ph-plan.yml', 'a' * 40))
        text = 'on:\n  workflow_call: {}\njobs:\n  a:\n    runs-on: x\n    permissions: {issues: write}\n'
        self.app.config['source_repo'] = 'example-org/.github'
        with patch.object(self.app, 'gh', return_value={'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(text.encode()).decode()}) as gh:
            self.assertEqual(self.app.probe_permissions(ref)['issues'], 'write')
        gh.assert_called_once_with('repos/example-org/.github/contents/.github/workflows/ph-plan.yml?ref=' + 'a' * 40)
        self.app.validate_source_refs({'ops': {'ph-ops': ref.replace('ph-plan', 'ph-ops')}})
        self.app.config['source_repo'] = 'example-org'
        with self.assertRaisesRegex(b.Refusal, 'configured source_repo'):
            self.app.validate_source_refs({'ops': {'ph-ops': ref.replace('ph-plan', 'ph-ops')}})

    def test_probe_grants_nothing_beyond_baseline_outside_source(self):
        """Issue #87: a plan or restore ref outside source_repo may be probed, but only with the baseline grant."""
        def served(perms):
            text = 'on:\n  workflow_call: {}\njobs:\n  a:\n    runs-on: x\n    permissions: ' + perms + '\n'
            return {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(text.encode()).decode()}
        self.app.config['source_repo'] = 'example-org/example-instance'
        foreign = 'foreign/other/.github/workflows/ph-restore.yml@' + 'a' * 40
        with patch.object(self.app, 'gh', return_value=served('{contents: read, id-token: write}')):
            self.assertEqual(self.app.probe_permissions(foreign), dict(b.PROBE_BASELINE))
        for perms in ('{contents: write}', '{issues: read}'):
            with self.subTest(perms=perms), patch.object(self.app, 'gh', return_value=served(perms)):
                with self.assertRaisesRegex(b.Refusal, 'outside source_repo .* beyond the probe baseline'):
                    self.app.probe_permissions(foreign)
        with patch.object(self.app, 'gh', return_value=served('{contents: write}')):
            self.assertEqual(self.app.probe_permissions(foreign.replace('foreign/other', 'example-org/example-instance'))['contents'], 'write')

    def test_source_repo_flag_cannot_override_the_recorded_source(self):
        """Issue #87: a per-run --source-repo must not widen probe grants or privileged refs past the recorded source."""
        def served(perms):
            text = 'on:\n  workflow_call: {}\njobs:\n  a:\n    runs-on: x\n    permissions: ' + perms + '\n'
            return {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(text.encode()).decode()}
        self.app.config['source_repo'] = 'example-org/example-instance'
        self.app.a.source_repo = 'foreign/other'
        foreign = 'foreign/other/.github/workflows/'
        refused = 'foreign/other differs from source_repo example-org/example-instance recorded in bootstrap.json'
        with patch.object(self.app, 'gh', return_value=served('{contents: write}')):
            with self.assertRaisesRegex(b.Refusal, refused):
                self.app.probe_permissions(foreign + 'ph-restore.yml@' + 'a' * 40)
        with self.assertRaisesRegex(b.Refusal, refused):
            self.app.validate_source_refs({'ops': {'ph-ops': foreign + 'ph-ops.yml@' + 'a' * 40}})
        self.app.save('config/instance.tfvars.json', {'workflow_refs': {'restore': {'r': foreign + 'ph-restore.yml@' + 'a' * 40}}})
        with patch.object(self.app, 'gh') as gh, patch.object(self.app, 'put_file') as put:
            with self.assertRaisesRegex(b.Refusal, refused):
                self.app.dispatch_probe()
            gh.assert_not_called()
            put.assert_not_called()
        self.assertIsNone(self.app.load('probe-pending.json'))
        # The same flag as the recorded value, or a flag before anything is recorded, still works.
        self.app.a.source_repo = 'example-org/example-instance'
        self.app.validate_source_refs({'ops': {'ph-ops': 'example-org/example-instance/.github/workflows/ph-ops.yml@' + 'a' * 40}})
        del self.app.config['source_repo']
        self.assertEqual(self.app.source_repo(), 'example-org/example-instance')

    def test_init_refuses_a_source_repo_flag_that_differs_from_the_recorded_source(self):
        """Issue #87: init must not rewrite the recorded source_repo, the anchor of the probe and trust checks."""
        self.app.save('bootstrap.json', {'source_repo': 'example-org/example-instance'})
        before = (self.home / 'bootstrap.json').read_bytes()
        self.app.a.source_repo = 'foreign/other'
        with patch.object(self.app, 'gh') as gh, patch.object(self.app, 'put_file') as put, patch.object(self.app, 'machine_user') as machine:
            with self.assertRaisesRegex(b.Refusal, 'foreign/other differs from source_repo example-org/example-instance recorded in bootstrap.json'):
                self.app.init()
            gh.assert_not_called()
            put.assert_not_called()
            machine.assert_not_called()
        self.assertEqual((self.home / 'bootstrap.json').read_bytes(), before)
        self.assertEqual(self.app.config['source_repo'], 'example-org/example-instance')

    def test_probe_files_use_reviewed_pr_and_resume_nonce(self):
        files, branches, prs, reads = {}, {}, [], []
        merged = 'c' * 40
        self.app.save('config/instance.tfvars.json', {'workflow_refs': {'plan': {'one': REF}}})
        def gh(path, method='GET', body=None, **kwargs):
            if 'repos/sample/instance/git/trees/' in path and 'sf-bootstrap-' not in path:
                reads.append(path)
                return {'tree': [{'path': k, 'sha': 'file'} for k in files], 'truncated': False}
            if '/git/trees/' in path:
                return {'tree': [{'path': k, 'sha': 'file'} for k in files], 'truncated': False}
            if '/git/ref/heads/main' in path:
                return {'object': {'sha': merged}}
            if '/git/matching-refs/' in path:
                return []
            if path.endswith('/git/refs'):
                branches[body['ref']] = body['sha']; return {}
            if path == 'repos/sample/source/contents/.github/workflows/sf-oidc-probe.yml?ref=' + 'a' * 40:
                workflow = Path(__file__).resolve().parents[4] / '.github/workflows/sf-oidc-probe.yml'
                return {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(workflow.read_bytes()).decode()}
            if '/contents/' in path:
                name = path.split('/contents/')[1].split('?')[0]
                if method == 'PUT':
                    self.assertNotEqual(body['branch'], 'main')
                    branches[name] = body['content']; return {}
                if 'ref=sf-bootstrap-' not in path:
                    reads.append(path)
                return {'content': files.get(name, branches.get(name)), 'sha': 'file'}
            if '/pulls' in path:
                if method == 'POST':
                    prs.append(body); return {'number': 1, 'html_url': 'https://example.test/pr/1'}
                return []
            if path.endswith('/dispatches'):
                return {}
            self.fail(path)
        with patch.object(self.app, 'gh', side_effect=gh):
            with self.assertRaisesRegex(b.Refusal, 'PR|pull request'):
                self.app.dispatch_probe()
            self.assertEqual(len(prs), 1)
            staged = base64.b64decode(branches['.github/workflows/sf-bootstrap-probe.yml'])
            files['.github/workflows/sf-bootstrap-probe.yml'] = branches['.github/workflows/sf-bootstrap-probe.yml']
            self.app.dispatch_probe()
        request = self.app.load('probe-request.json')
        self.assertIn(request['nonce'].encode(), staged)
        self.assertEqual(request['caller_sha'], merged)
        # The caller on main is compared at the pinned commit that is recorded, never at the moving branch name.
        main_reads = [r for r in reads if 'sample/source' not in r]
        self.assertIn('repos/sample/instance/git/trees/' + merged + '?recursive=1', main_reads)
        self.assertIn('repos/sample/instance/contents/.github/workflows/sf-bootstrap-probe.yml?ref=' + merged, main_reads)
        self.assertFalse([r for r in main_reads if 'main' in r], main_reads)

    def test_squat_check_accepts_every_generated_probe_caller(self):
        """ph-plan compares the staged probe caller with a grammar of its own (sfwf.squat): both must agree."""
        from sfwf import callers, squat
        sha = 'a' * 40
        root = Path(__file__).resolve().parents[4] / '.github/workflows'
        self.app.config.update(source_repo=callers.SOURCE, release_sha=sha)
        def gh(path, method='GET', body=None, **kwargs):
            if path.endswith('/git/ref/heads/main'):
                return {'object': {'sha': '1' * 40}}
            name = path.split('/contents/.github/workflows/')[1].split('?')[0]
            return {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode((root / name).read_bytes()).decode()}
        def refuse(path):
            self.fail(path)
        refs = {}
        for identity, files in b.allowlist()['identities'].items():
            refs[identity] = {'R' + str(n): f'{callers.SOURCE}/.github/workflows/{file}@{sha}' for n, file in enumerate(sorted(files))}
        self.app.save('config/instance.tfvars.json', {'workflow_refs': refs})
        self.app.a.apply = False
        job = {'workflow_repository': callers.SOURCE, 'workflow_sha': sha}
        for initial in (True, False):
            with self.subTest(initial=initial), patch.object(self.app, 'gh', side_effect=gh), patch.object(self.app, 'publish_files'), \
                    patch.object(self.app, 'put_file') as put:
                self.app.dispatch_probe(initial=initial)
                path, text = put.call_args.args
                self.assertEqual(path, squat.PROBE)
                self.assertGreater(text.count('probe_only: true'), 2 if initial else 8)
                self.assertTrue(squat.staged(path, text.encode(), None, job, refuse))
                self.assertFalse(squat.staged(path, text.replace('probe_only: true', 'probe_only: false', 1).encode(), None, job, refuse))

    def test_probe_refuses_to_dispatch_when_main_moves_after_the_check(self):
        """F94-1: a caller that lands on main after the comparison must not be recorded or dispatched."""
        self.app.save('config/instance.tfvars.json', {'workflow_refs': {'plan': {'one': REF}}})
        shas = iter(['1' * 40, '2' * 40])
        posts = []
        def gh(path, method='GET', body=None, **kwargs):
            if path.endswith('/git/ref/heads/main'):
                return {'object': {'sha': next(shas)}}
            if path.startswith('repos/sample/source/contents/'):
                workflow = Path(__file__).resolve().parents[4] / '.github/workflows/sf-oidc-probe.yml'
                return {'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(workflow.read_bytes()).decode()}
            if method != 'GET':
                posts.append(path)
            self.fail(path)
        # The caller on main already matches, so nothing is staged and the run proceeds to the dispatch step.
        with patch.object(self.app, 'gh', side_effect=gh), patch.object(self.app, 'put_file') as put:
            with self.assertRaisesRegex(b.Refusal, 'main moved after the probe caller was checked'):
                self.app.dispatch_probe()
        self.assertEqual(put.call_args.kwargs['ref'], '1' * 40)
        self.assertEqual(posts, [])
        self.assertIsNone(self.app.load('probe-request.json'))

    def test_recorded_source_wins_in_rulesets_and_gate_claims(self):
        """F94-2: a --source-repo flag that differs from bootstrap.json is refused before any GitHub call."""
        self.app.config['source_repo'] = 'example-org/example-instance'
        self.app.config['release_sha'] = 'a' * 40
        self.app.a.source_repo = 'foreign/other'
        self.app.a.check = False
        self.app.save('config/receipts/rulesets.json', {'source_repository_id': 1, 'gate_sha': 'a' * 40})
        refused = 'foreign/other differs from source_repo example-org/example-instance recorded in bootstrap.json'
        with patch.object(self.app, 'gh') as gh, patch.object(b.gate, 'load_receipt', side_effect=lambda r: r):
            with self.assertRaisesRegex(b.Refusal, refused):
                self.app.rulesets()
            with self.assertRaisesRegex(b.Refusal, refused):
                self.app.collect_gate_claims()
            gh.assert_not_called()

    def test_federation_filters_withdrawn_claims_for_all_consumers(self):
        ref = 'example-org/example-instance/.github/workflows/ph-plan.yml@' + 'a' * 40
        claims = {'one': {'job_workflow_ref': ref, 'sub': 'prefix:environment:plan:job_workflow_ref:' + ref}, 'removed': {'job_workflow_ref': ref, 'sub': 'stale'}}
        self.app.save('config/receipts/oidc.json', {'sub_claim_prefix': 'prefix', 'claims': {'plan': claims}})
        self.app.save('config/instance.tfvars.json', {'workflow_refs': {'plan': {'one': ref}}})
        with patch.object(self.app, 'gate_check'):
            receipt, _ = self.app.federation()
        self.assertEqual(set(receipt['claims']['plan']), {'one'})

    def test_new_static_callers_parse_with_jobs_after_mapping_key(self):
        import yaml
        refs = {w: 'example-org/example-instance/.github/workflows/' + w + '.yml@' + 'a' * 40 for w in ('ph-ops', 'ph-power', 'ph-cost-guard', 'ph-backup-verify')}
        self.app.save('config/instance.tfvars.json', {'targets': {'primary': {
            'subscription_resource_id': '/subscriptions/00000000-0000-0000-0000-000000000000',
            'resource_group_name': 'rg-example'}}})
        def gh(path):
            self.assertIn('/git/trees/', path)
            return {'tree': [], 'truncated': False}
        def az(*args):
            if args[:2] == ('group', 'exists'):
                return True
            if args[:2] == ('vm', 'list'):
                return [{'id': '/mock/vm'}]
            self.assertEqual(args[:2], ('vm', 'show'))
            return {'tags': {'sf-approved-sha': 'a' * 40}}
        with patch.object(self.app, 'gh', side_effect=gh), patch.object(self.app, 'az', side_effect=az), patch.object(self.app, 'release_for_sha', return_value='v1.0.0') as release:
            self.app.ops_callers('primary', refs, False)
        self.assertEqual(release.call_count, 4)
        for workflow, ref in refs.items():
            with self.subTest(workflow=workflow):
                caller = yaml.safe_load((self.home / '.github/workflows' / (workflow + '.yml')).read_text())
                self.assertEqual(caller['jobs']['target-primary']['uses'], ref)

    def test_revoke_grants_backend_data_access_before_init(self):
        backend = {'subscription_id': 'sub', 'storage_account_name': 'state', 'resource_group_name': 'vault', 'tenant_id': 'tenant', 'key': 'trust.tfstate'}
        self.app.config['backends'] = {'trust': backend}
        events = []
        def tf(*args, **kwargs):
            events.append(args)
            if 'show' in args:
                return json.dumps({'values': {'root_module': {'resources': [
                    {'address': 'module.trust.azurerm_role_assignment.operator["backups"]',
                     'type': 'azurerm_role_assignment', 'values': {'scope': '/subscriptions/sub/resourceGroups/vault'}}]}}}).encode()
            return b'module.trust.azurerm_role_assignment.operator["backups"]\n' if 'list' in args and not any('destroy' in e for e in events) else b''
        with patch.object(self.app, 'storage_grant', side_effect=lambda *a: events.append(('grant', *a))), patch.object(self.app, 'az', side_effect=lambda *a: events.append(('az', *a)) or []), patch.object(self.app, 'backend', side_effect=lambda *a: events.append(('backend', *a))), patch.object(self.app, 'tf', side_effect=tf):
            self.app.revoke()
        self.assertEqual(events[0], ('grant', '/subscriptions/sub/resourceGroups/vault/providers/Microsoft.Storage/storageAccounts/state/blobServices/default/containers/tfstate', 'Storage Blob Data Contributor', 'sub'))
        self.assertEqual(events[1][:4], ('az', 'storage', 'blob', 'list'))
        self.assertEqual(events[2][0], 'backend')

    def test_state_dry_runs_never_pull_or_list_uninitialized_backend(self):
        self.app.a.apply = False
        self.app.config['backends'] = {'trust': {'storage_account_name': 'state', 'resource_group_name': 'vault', 'subscription_id': 'sub', 'tenant_id': 'tenant', 'key': 'trust.tfstate'}}
        with patch.object(self.app, 'tf', return_value=b'') as tf, patch.object(self.app, 'storage_grant'):
            self.app.revoke()
        self.assertFalse(any('state' in c.args[1:] for c in tf.call_args_list))


if __name__ == '__main__':
    unittest.main()

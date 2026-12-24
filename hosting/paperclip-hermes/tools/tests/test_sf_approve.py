"""Machine-user approval acceptance through a loopback-only GitHub fake."""

import ast
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from test_ref_bump_check import BumpFixture, plain, OLD, NEW
from test_sfwf_gate import INSTANCE, BASE, HEAD, ANCHOR, PIN
from test_sfwf_stdlib import TOOLS
from sfwf import callers, gate

ROOT = TOOLS.parents[2]


class ApproveTestCase(BumpFixture, unittest.TestCase):
    def setUp(self):
        global approver
        spec = importlib.util.spec_from_file_location('sf_approve', TOOLS / 'sf-approve.py')
        approver = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(approver)
        super().setUp()
        self.pr['number'] = 7
        self.receipt['rulesets']['public-release-tags'] = 43
        self.put(BASE, 'config/receipts/rulesets.json', json.dumps(self.receipt))
        self.runs[0].update(status='completed', name='gate', run_attempt=1)
        self.runs[0]['referenced_workflows'][0]['sha'] = PIN
        self.token_headers = {}
        self.user_status = 200
        self.user = {'type': 'User', 'login': 'example-machine-user'}
        self.role = 'write'
        self.clearance_text = self.clearance(anchor=BASE)
        self.log_lines = ['SF_GATE_VERDICT=' + json.dumps(dict(verdict='bump-verified', head_sha=HEAD, self_sha=PIN, pr=7))]
        self.envs, self.env_variables = [], {}
        self.run_listing_reads = self.status_reads = 0
        self.on_runs = self.on_status = None
        self.run_total = None
        self.review_changes = {}
        self.respond = self.approval_serve
        outer = self

        class LocalClient:
            def request(self, method, path, body=None, *, headers=False, binary=False):
                url = outer.base + path
                outer.assertEqual(urllib.parse.urlsplit(url).hostname, '127.0.0.1')
                request = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
                with urllib.request.urlopen(request) as response:
                    data = response.read()
                if headers:
                    return outer.user_status, outer.token_headers, json.loads(data)
                return data if binary else json.loads(data)
        self.client = LocalClient()

    def approval_serve(self, method, path, body):
        route = urllib.parse.urlsplit(path).path
        if path in self.overrides or route in self.overrides:
            return self.serve(method, path, body)
        root = '/repos/' + INSTANCE
        if route == '/user': return 200, self.user
        if '/collaborators/' in route: return 200, {'role_name': self.role, 'permission': 'write'}
        if route == root + '/git/ref/heads/main': return 200, {'object': {'sha': BASE}}
        if route == root + '/actions/runs':
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            if 'event' not in query:
                self.run_listing_reads += 1
                if self.on_runs: self.on_runs(self.run_listing_reads)
                offset = (int(query['page'][0])-1)*100
                return 200, {'total_count': len(self.runs) if self.run_total is None else self.run_total,
                             'workflow_runs': self.runs[offset:offset+100]}
        if route.endswith('/logs'):
            data = io.BytesIO()
            with zipfile.ZipFile(data, 'w') as archive:
                archive.writestr('gate.txt', '\n'.join(self.log_lines))
                archive.writestr('duplicate.txt', '\n'.join(self.log_lines))
            return 200, data.getvalue()
        if route == root + '/actions/variables/' + gate.CLEARANCE_VARIABLE:
            return 200, {'value': self.clearance_text}
        if route == root + '/environments':
            return 200, {'total_count': len(self.envs), 'environments': [{'name': e} for e in self.envs]}
        if '/environments/' in route:
            values = self.env_variables.get(route.split('/environments/')[1].split('/')[0], [])
            return 200, {'total_count': len(values), 'variables': values}
        if route.endswith('/statuses'):
            self.status_reads += 1
            if self.on_status: self.on_status(self.status_reads)
        if method == 'POST' and route == root + '/pulls/7/reviews':
            return 201, dict({'id': 1, 'state': 'APPROVED', 'commit_id': body['commit_id']}, **self.review_changes)
        return self.bump_serve(method, path, body)

    def execute(self, *, apply=True, environ=None):
        output = io.StringIO()
        try:
            code = approver.approve(INSTANCE, 7, client=self.client, environ={} if environ is None else environ, apply=apply, out=output)
        except approver.Refusal as exc:
            return 1, 'REFUSED: ' + str(exc), output.getvalue()
        return code, '', output.getvalue()

    def refused(self, message, **kwargs):
        self.calls.clear()
        code, error, _ = self.execute(**kwargs)
        self.assertEqual((code, error), (1, 'REFUSED: ' + message))
        self.assertFalse(any(method != 'GET' for method, _, _, _ in self.calls))

    def accepted(self, **kwargs):
        code, error, output = self.execute(**kwargs)
        self.assertEqual((code, error), (0, ''), output + error)
        return output

    def test_refuses_inside_github_actions(self):
        for value in ('true', 'false', '0'):
            with self.subTest(value=value):
                self.refused('sf-approve runs only outside GitHub Actions', environ={'GITHUB_ACTIONS': value})

    def test_classic_token_refused(self):
        self.token_headers = {'X-OAuth-Scopes': ''}
        self.refused("classic token refused: use the machine user's fine-grained token (decision 12, P23)")

    def test_unreadable_authenticated_user_refused(self):
        for status, user in ((403, {}), (200, {'type': 'Bot', 'login': 'example-machine-user'}),
                             (200, {'type': 'User', 'login': 'bad/login'}), (200, [])):
            with self.subTest(status=status, user=user):
                self.user_status, self.user = status, user
                self.refused('authenticated user unreadable')

    def test_machine_role_must_be_below_maintain(self):
        for role in ('maintain', 'admin', None):
            with self.subTest(role=role):
                self.role = role
                self.refused('machine user role must be below maintain (decision 12)')
        self.overrides['/repos/' + INSTANCE + '/collaborators/example-machine-user/permission'] = (403, {})
        self.refused('machine user role must be below maintain (decision 12)')

    def test_rule_inactive_missing_or_other_ruleset_refused(self):
        initial = copy.deepcopy(self.rules)
        for variant in ('missing', 'id', 'sha', 'repository'):
            with self.subTest(variant=variant):
                self.rules = copy.deepcopy(initial)
                if variant == 'missing': self.rules = []
                if variant == 'id': self.rules[0]['ruleset_id'] = 99
                if variant == 'sha': self.rules[0]['parameters']['workflows'][0]['sha'] = OLD
                if variant == 'repository': self.rules[0]['parameters']['workflows'][0]['repository_id'] = 99
                self.refused("org merge-gate rule inactive or not the receipt's")

    def test_receipt_without_public_release_tags_refused(self):
        self.receipt['rulesets'].pop('public-release-tags')
        self.put(BASE, 'config/receipts/rulesets.json', json.dumps(self.receipt))
        self.refused('rulesets receipt lacks org-merge-gate or public-release-tags')

    def test_name_keyed_receipt_refused(self):
        self.receipt['rulesets'] = {'software-factory-instance-merge-gate': 42}
        self.put(BASE, 'config/receipts/rulesets.json', json.dumps(self.receipt))
        self.refused('rulesets receipt missing or invalid')

    def test_source_lookup_failure_refused(self):
        for response in ((404, {}), (200, {'full_name': 'example-org/example-instance'})):
            with self.subTest(response=response):
                self.overrides['/repositories/23'] = response
                self.refused('gate source repository unresolved')

    def test_operator_only_codeowners_refused(self):
        self.put(BASE, '.github/CODEOWNERS', '.github/** @owner\n')
        self.refused('CODEOWNERS is not in carve-out mode')

    def test_no_gate_run_refused(self):
        self.runs = []
        self.refused('no gate run on the head')

    def test_forged_same_named_gate_run_refused(self):
        for run in ({'path': gate.GATE_PATH}, {'name': 'sf-merge-gate'}):
            with self.subTest(run=run):
                self.runs = [dict(run, id=10, event='pull_request', head_sha=HEAD, status='completed', conclusion='success')]
                self.refused('suspect gate-named run on the head (P15)')

    def test_foreign_reusable_gate_refused(self):
        for ref in (f'example-org/example-instance/{gate.GATE_PATH}@{PIN}', f'{gate.SOURCE}/{gate.GATE_PATH}@{OLD}'):
            with self.subTest(ref=ref):
                self.runs[0]['referenced_workflows'] = [{'path': ref, 'sha': PIN}]
                self.refused('suspect gate-named run on the head (P15)')

    def test_real_gate_run_pending_refused(self):
        real = copy.deepcopy(self.runs[0])
        for status in ('queued', 'in_progress', 'waiting', 'pending', 'requested', 'unexpected', None):
            with self.subTest(status=status):
                self.runs = [dict(real, status=status), dict(real, id=10)]
                self.refused('gate run not completed')
        self.runs = [dict(real, status='queued'), dict(id=10, name='sf-merge-gate', status='completed')]
        self.refused('suspect gate-named run on the head (P15)')

    def test_gate_run_shape_path_or_referenced_accepted(self):
        real = copy.deepcopy(self.runs[0])
        for variant in ('path', 'referenced'):
            with self.subTest(variant=variant):
                self.runs = [copy.deepcopy(real)]
                if variant == 'path':
                    self.runs[0]['path'] = f'{gate.SOURCE}/{gate.GATE_PATH}@{PIN}'
                    self.runs[0]['referenced_workflows'] = []
                self.accepted()

    def test_newest_gate_run_decides(self):
        real = copy.deepcopy(self.runs[0])
        self.runs = [dict(real, id=8, conclusion='failure'), real]
        self.accepted()
        self.runs = [dict(real, id=8), dict(real, conclusion='failure')]
        self.refused('newest gate run did not succeed')

    def test_gate_run_not_success_refused(self):
        for conclusion in ('failure', 'cancelled', 'skipped', None):
            with self.subTest(conclusion=conclusion):
                self.runs[0]['conclusion'] = conclusion
                self.refused('newest gate run did not succeed')

    def test_gate_job_missing_or_failed_refused(self):
        for jobs in ([], [{'name': 'gate', 'conclusion': 'failure'}], [{'name': 'other', 'conclusion': 'success'}], self.jobs*2):
            with self.subTest(jobs=jobs):
                self.jobs = jobs
                self.refused('gate job missing or not successful')

    def test_incomplete_run_listing_refused(self):
        for total in (2, True, -1):
            with self.subTest(total=total):
                self.run_total = total
                self.refused('workflow run listing incomplete')

    def test_run_total_changing_between_pages_refused(self):
        real = copy.deepcopy(self.runs[0])
        self.runs = [dict(real, id=n+1) for n in range(101)]
        # The last page is consistent with what was read; only the change between pages is wrong.
        def change(count): self.run_total = 102 if count % 2 else 101
        self.on_runs = change
        self.refused('workflow run listing incomplete')

    def test_run_identity_refused(self):
        real = copy.deepcopy(self.runs[0])
        ref = f'{gate.SOURCE}/{gate.GATE_PATH}@{PIN}'
        for changes in ({'event': 'workflow_dispatch'}, {'head_sha': OLD},
                        {'referenced_workflows': [{'path': ref, 'sha': OLD}]}, {'referenced_workflows': [{'path': ref}]}):
            with self.subTest(changes=changes):
                self.runs = [dict(real, **changes)]
                self.refused('suspect gate-named run on the head (P15)')
        for changes in ({'id': 0}, {'id': True}, {'run_attempt': None}, {'run_attempt': 0}):
            with self.subTest(changes=changes):
                self.runs = [dict(real, **changes)]
                self.refused('workflow run listing incomplete')
        self.runs = [real, dict(real)]
        self.refused('workflow run listing incomplete')

    def test_run_listing_pull_requests_must_name_this_one(self):
        this, other = {'number': 7, 'base': {'ref': 'main'}}, {'number': 8, 'base': {'ref': 'main'}}
        for form in ('path', 'referenced'):
            if form == 'path':
                self.runs[0]['path'] = f'{gate.SOURCE}/{gate.GATE_PATH}@{PIN}'
            for listed in ([other], [{'number': 7, 'base': {'ref': 'other'}}], {}, [{}]):
                with self.subTest(form=form, listed=listed):
                    self.runs[0]['pull_requests'] = listed
                    self.refused('suspect gate-named run on the head (P15)')
            for listed in ([], None, [other, this]):
                with self.subTest(form=form, listed=listed):
                    self.runs[0]['pull_requests'] = listed
                    self.accepted()

    def test_rerun_during_evaluation_refused(self):
        real = copy.deepcopy(self.runs[0])
        for changes in ({'run_attempt': 2}, {'id': 10}):
            with self.subTest(changes=changes):
                self.runs = [copy.deepcopy(real)]
                self.run_listing_reads = self.pr_reads = 0
                def change(count):
                    if count == 2: self.runs[0].update(changes)
                self.on_runs = change
                self.refused('gate run changed during evaluation')

    def test_final_recheck_reapplies_run_rules(self):
        real = copy.deepcopy(self.runs[0])
        for variant in ('pending', 'suspect'):
            with self.subTest(variant=variant):
                self.pr_reads = self.run_listing_reads = 0
                self.runs = [copy.deepcopy(real)]
                def change(count):
                    if count == 2:
                        if variant == 'pending': self.runs[0]['status'] = 'in_progress'
                        else: self.runs.append({'name': 'sf-merge-gate'})
                self.on_runs = change
                self.refused('gate run not completed' if variant == 'pending' else 'suspect gate-named run on the head (P15)')

    def test_complete_paginated_run_listing_accepted(self):
        real = copy.deepcopy(self.runs[0])
        self.runs = [dict(real, id=n+1) for n in range(101)]
        self.accepted()
        self.assertEqual(self.run_listing_reads, 4)

    def test_verdict_must_be_bump_verified_for_head_and_gate(self):
        initial = json.loads(self.log_lines[0].split('=', 1)[1])
        cases = [dict(initial, verdict=v) for v in ('codeowner-approved', 'not-gated', 'blocked')]
        cases += [dict(initial, head_sha=OLD), dict(initial, self_sha=OLD), dict(initial, extra=True)]
        for value in cases:
            with self.subTest(value=value):
                self.log_lines = ['SF_GATE_VERDICT=' + json.dumps(value)]
                self.refused('gate verdict is not bump-verified for this head, PR and gate SHA')
        for lines in ([], ['SF_GATE_VERDICT='+json.dumps(initial), 'SF_GATE_VERDICT={}']):
            with self.subTest(lines=lines):
                self.log_lines = lines
                self.refused('expected exactly one SF_GATE_VERDICT')
        self.log_lines = ['print("SF_GATE_VERDICT=" + json.dumps(...', 'SF_GATE_VERDICT='+json.dumps(initial)]
        self.accepted()

    def test_bad_log_archive_refused(self):
        self.overrides['/repos/'+INSTANCE+'/actions/runs/9/logs'] = (200, b'not a zip')
        self.refused('gate verdict unreadable')

    def test_verdict_pr_mismatch_refused(self):
        for number in (8, True, '7'):
            with self.subTest(number=number):
                self.log_lines = ['SF_GATE_VERDICT='+json.dumps(dict(verdict='bump-verified', head_sha=HEAD, self_sha=PIN, pr=number))]
                self.refused('gate verdict is not bump-verified for this head, PR and gate SHA')

    def test_pr_files_not_only_modified_ph_refused(self):
        entry = copy.deepcopy(self.pr_files[0])
        for changes in ({'status': 'added'}, {'filename': 'config/example.json'}, {'previous_filename': '.github/workflows/ph-power.yml'}, {'count': 2}, {'empty': True}):
            with self.subTest(changes=changes):
                self.pr_files = [dict(entry, **{k: v for k, v in changes.items() if k not in ('count', 'empty')})]
                self.pr['changed_files'] = changes.get('count', 1)
                if changes.get('empty'): self.pr_files = []
                self.refused('PR files are not only modified ph-*.yml callers')

    def test_uses_line_context_refused(self):
        old, new = plain('ph-plan.yml'), plain('ph-plan.yml', NEW, 'v0.2.0')
        for variant in ('block', 'quoted', 'indent', 'non-job', 'retarget', 'same-line'):
            with self.subTest(variant=variant):
                a, b = old, new
                if variant == 'block': a, b = [v.replace('  call:', '  call:\n    run: |') for v in (a, b)]
                if variant == 'quoted': a, b = [v.replace('  call:', '  call: "')+'"\n' for v in (a, b)]
                if variant == 'indent': a, b = [v.replace('    uses:', '      uses:') for v in (a, b)]
                if variant == 'non-job': a, b = [v.replace('jobs:', 'other:') for v in (a, b)]
                if variant == 'retarget': b = b.replace('workflows/ph-plan.yml@', 'workflows/ph-ops.yml@')
                if variant == 'same-line': b = b.replace('# v0.2.0', '# v0.2.0 extra')
                self.put(BASE, self.pr_files[0]['filename'], a)
                self.put(HEAD, self.pr_files[0]['filename'], b)
                self.refused('changed line is not a job-level uses key')

    def test_uses_only_guards(self):
        old, new = plain('ph-plan.yml'), plain('ph-plan.yml', NEW, 'v0.2.0')
        uses = lambda a, b: callers.uses_only(a.encode(), b.encode(), '.github/workflows/ph-plan.yml')
        self.assertTrue(uses(old, new))
        self.assertFalse(uses(old, old))
        both = lambda change: (change(old), change(new))
        local = old.replace(old[old.index('uses: '):old.index('    with:')], 'uses: ./.github/workflows/ph-plan.yml\n')
        around = lambda opening, closing: lambda s: s.replace('    uses:', '    name: ' + opening + '\n    uses:') + '    x: ' + closing + '\n'
        for name, (a, b) in {
                'added line': (old.rstrip('\n'), new.rstrip('\n') + '\n    secrets: inherit'),
                'carriage return': both(lambda s: '# note\r\n' + s),
                'block mapping value': both(lambda s: s + '    x: |-\n      text\n'),
                'block list item': both(lambda s: s + '    x:\n      - >\n        text\n'),
                'double quotes': both(around('"', '"')), 'single quotes': both(around("'", "'")),
                'escaped quotes': both(around('"a \\"', 'b \\""')),
                'quote inside a key': both(around('x\n    a"b: "c', '" # "')),
                'tagged block': both(lambda s: s + '    x: !!str |\n      text\n'),
                'bracket closed in a comment': both(around('[ # ]', '] # [')),
                'bracket inside a key': both(around('x\n    a]: [', '] # [')),
                'braces': both(around('{a: b,', 'c}')), 'brackets': both(around('[a,', 'b]')),
                'old line unpinned': (local, new),
                'job key has a value': both(lambda s: s.replace('  call:', '  call: text')),
                'job key below another key': both(lambda s: s.replace('jobs:\n', 'jobs:\n x:\n')),
                'not under jobs': both(lambda s: s.replace('jobs:', 'other:'))}.items():
            with self.subTest(name=name):
                self.assertNotEqual(a, b)
                self.assertFalse(uses(a, b))
        for value in ("'*/15 * * * *'", '"text" # it\'s "open', '[main, dev]', "${{ inputs.a || 'b' }}", "inputs.a == '' || inputs.a == 'b'"):
            with self.subTest(value=value):
                self.assertTrue(uses(*both(lambda s: s.replace('    uses:', '    x: ' + value + '\n    uses:'))))

    def test_uses_only_accepts_ops_callers(self):
        for caller in callers.CALLERS:
            with self.subTest(caller=caller):
                text = (callers.header(caller) + "  target-demo:\n    if: inputs.target == '' || inputs.target == 'demo'\n"
                        + f"    permissions:\n      contents: read\n    uses: {callers.SOURCE}/.github/workflows/{caller}@{OLD} # v0.1.0\n"
                        + "    with:\n      target: demo\n" + ''.join(f'      {key}: {value}\n' for key, value in callers.WITH[caller]))
                self.assertTrue(callers.uses_only(text.encode(), text.replace(OLD, NEW).encode(), ".github/workflows/" + caller))

    def test_pr_identity_refused(self):
        for changes in ({'state': 'closed'}, {'base': {'ref': 'other', 'sha': BASE}}, {'number': 8}, {'number': True}):
            with self.subTest(changes=changes):
                pr = dict(self.pr)
                self.pr.update(changes)
                self.refused('pull request is not open against the default branch')
                self.pr = pr

    def test_final_recheck_ignores_unrelated_base_changes(self):
        # The first status read belongs to the login check just before the final PR read.
        pr = dict(self.pr)
        def change_to(value):
            def change(count):
                if count == 1: self.pr = dict(pr, **value)
            return change
        self.on_status = change_to({'base': {'ref': 'main', 'sha': ANCHOR, 'repo': {'pushed_at': '2026-01-03T00:00:00Z'}}})
        self.accepted()
        for value in ({'state': 'closed'}, {'base': {'ref': 'other', 'sha': BASE}}, {'head': {'sha': OLD}}):
            with self.subTest(value=value):
                self.pr, self.status_reads = dict(pr), 0
                self.on_status = change_to(value)
                self.refused('PR head moved during evaluation')

    def test_approval_readback_must_match(self):
        for changes in ({'state': 'PENDING'}, {'commit_id': OLD}, {'id': None}):
            with self.subTest(changes=changes):
                self.review_changes = changes
                code, error, output = self.execute()
                self.assertEqual((code, error), (1, 'REFUSED: approval POST or readback failed'))
                self.assertNotIn('APPROVED', output)

    def test_latched_clearance_refused(self):
        self.statuses[BASE] = [{'context': gate.LATCH_CONTEXT}]
        self.refused('login predicate refuses: merge-gate-missing')

    def test_clearance_unreadable_refused(self):
        self.overrides['/repos/'+INSTANCE+'/actions/variables/'+gate.CLEARANCE_VARIABLE] = (404, {})
        self.refused('merge-gate clearance unreadable')

    def test_environment_shadow_refused(self):
        self.envs = ['production']
        self.env_variables['production'] = [{'name': 'sf_merge_gate_clearance'}]
        self.refused('an environment defines SF_MERGE_GATE_CLEARANCE')

    def test_login_predicate_rechecked_immediately_before_post(self):
        def latch(count):
            if count == 2: self.statuses[BASE] = [{'context': gate.LATCH_CONTEXT}]
        self.on_status = latch
        self.refused('login predicate refuses: merge-gate-missing')
        self.assertEqual(self.status_reads, 2)

    def test_head_moved_between_check_and_approval_refused(self):
        self.move_head = True
        self.refused('PR head moved during evaluation')

    def test_approves_only_bump_verified_with_head_commit_id(self):
        output = self.accepted()
        posts = [(method, path, body) for method, path, body, _ in self.calls if method != 'GET']
        self.assertEqual(posts, [('POST', '/repos/'+INSTANCE+'/pulls/7/reviews', {'commit_id': HEAD, 'event': 'APPROVE', 'body': 'sf-approve: gate-verified mechanical bump'})])
        self.assertIn('APPROVED 7 at '+HEAD, output)
        self.assertEqual(output.splitlines()[-1], approver.BEFORE_MERGE)
        self.assertIn('fresh pull_request event', output)
        self.assertIn('close and reopen', output)
        checks = [line.split()[1] for line in output.splitlines() if line.startswith('CHECK ')]
        self.assertEqual(checks, ['actions','token','role','pr','receipt','source','rule','mode','runs','jobs','verdict','files','uses','login','head'])

    def test_dry_run_is_default_and_makes_no_post(self):
        for flag in ([], ['--dry-run']):
            with self.subTest(flag=flag), mock.patch.object(approver, 'GhClient', return_value=self.client), mock.patch.dict(os.environ, {}, clear=True), mock.patch('sys.stdout', new_callable=io.StringIO) as output:
                self.calls.clear()
                self.assertEqual(approver.main(['--repo', INSTANCE, '--pr', '7', *flag]), 0)
                self.assertIn('DRY-RUN: would approve', output.getvalue())
                self.assertTrue(all(method == 'GET' for method, _, _, _ in self.calls))

    def test_cli_transport_uses_gh_only(self):
        stub = self.directory/'gh'
        log = self.directory/'argv.jsonl'
        stub.write_text('#!'+sys.executable+'\n'+'''import json, os, sys, urllib.request
from pathlib import Path
args=sys.argv[1:]
with Path(LOG).open('a') as stream: stream.write(json.dumps({'argv':args, 'token_variables':[k for k in os.environ if 'TOKEN' in k]})+'\\n')
path=args[args.index('--method')+2]
method=args[args.index('--method')+1]
request=urllib.request.Request(BASE+'/'+path, method=method, data=sys.stdin.buffer.read() if '--input' in args else None)
assert request.host.startswith('127.0.0.1:')
with urllib.request.urlopen(request) as response: data=response.read()
if '--include' in args: sys.stdout.buffer.write(b'HTTP/2.0 200 OK\\r\\nContent-Type: application/json\\r\\n\\r\\n')
sys.stdout.buffer.write(data)
'''.replace('LOG', repr(str(log))).replace('BASE', repr(self.base)))
        stub.chmod(0o755)
        env = dict(os.environ, PATH=str(self.directory)+os.pathsep+os.environ['PATH'])
        env.pop('GITHUB_ACTIONS', None)
        result = subprocess.run([sys.executable, '-I', str(TOOLS/'sf-approve.py'), '--repo', INSTANCE, '--pr', '7', '--apply'], capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        posts = []
        for value in calls:
            args = value['argv']
            self.assertEqual(args[0], 'api')
            self.assertEqual(args[args.index('--hostname')+1], 'github.com')
            self.assertEqual(value['token_variables'], [])
            method = args[args.index('--method')+1]
            self.assertIn(method, ('GET','POST'))
            if method == 'POST': posts.append(args[args.index('--method')+2])
        self.assertEqual(posts, ['repos/'+INSTANCE+'/pulls/7/reviews'])
        self.token_headers = {'x-oauth-scopes': 'repo'}
        stub.write_text(stub.read_text().replace('Content-Type: application/json', 'X-OAuth-Scopes: repo'))
        result = subprocess.run([sys.executable, '-I', str(TOOLS/'sf-approve.py'), '--repo', INSTANCE, '--pr', '7'], capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 1)
        self.assertIn('classic token refused', result.stderr)
        empty = self.directory/'empty'; empty.mkdir()
        result = subprocess.run([sys.executable, '-I', str(TOOLS/'sf-approve.py'), '--help'], cwd=empty, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_sf_approve_is_stdlib_and_unreferenced(self):
        tree = ast.parse((TOOLS/'sf-approve.py').read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import): names = [a.name.split('.')[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom): names = [node.module.split('.')[0]]
            else: continue
            self.assertTrue(set(names) <= sys.stdlib_module_names | {'sfwf','gate_history'}, names)
        for directory in (ROOT/'.github/workflows', TOOLS.parent/'workflows', ROOT/'templates'):
            for path in directory.rglob('*'):
                # The tag name sf-approved-sha is not a reference to the script.
                if path.is_file(): self.assertNotRegex(path.read_text(), r'sf-approve(?!d-sha\b)', str(path))

    def test_docs_record_carveout_and_gate_window(self):
        adr = (ROOT/'docs/adr/0001-azure-deployment.md').read_text().split('**Two-bot rule in the instance repo.**',1)[1].split('    - **',1)[0]
        bootstrap = (TOOLS.parent/'bootstrap/README.md').read_text()
        rulesets = (TOOLS.parent/'rulesets/README.md').read_text()
        renovate = (ROOT/'renovate/README.md').read_text()
        for text in (adr, bootstrap):
            for word in ('advisory', 'latched', 'gate-clear'): self.assertIn(word,text)
            revert = text.index('revert')
            restore = text.index('restore the rule', revert)
            self.assertGreater(text.index('gate-clear --confirm', restore), restore)
        for word in ('advisory','latched','gate-clear'): self.assertIn(word,rulesets)
        for text in (adr,renovate): self.assertIn('sf-approve.py',text)
        for text in (renovate,bootstrap): self.assertIn('close and reopen',text)
        self.assertIn('A green gate from before a latch must not be relied on',rulesets)
        self.assertIn("PR5's sf-approve must re-evaluate refuses_login immediately before approving",rulesets)

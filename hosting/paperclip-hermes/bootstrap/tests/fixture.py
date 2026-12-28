#!/usr/bin/env python3
"""Fail-closed fake CLIs: unknown commands fail; secret bodies never reach logs/disk."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import zipfile
import uuid

# Test harness control data is outside the production child environment.
fixture_env = Path(sys.argv[0]).parent / 'fixture-environment.json'
if fixture_env.exists():
    os.environ.update(json.loads(fixture_env.read_text()))

HOME = Path(os.environ['SF_INSTANCE_DIR'])
DB = Path(os.environ['FAKE_DB'])
LOG = Path(os.environ['CALLS'])
SECRET = 'fixture-' + 'private-material'
RECIPIENT = 'age1' + 'q' * 58
FP = hashlib.sha256(RECIPIENT.encode()).hexdigest()
SHA = 'a' * 40
REF = 'sample/source/.github/workflows/sf-oidc-probe.yml@' + SHA
ENVS = {'plan': 'plan', 'deploy': 'production', 'ops': 'ops', 'restore': 'restore', 'mint': 'production'}
PREFIX = 'repo:sample@7/instance@8'
VAULT_SUB = str(uuid.uuid5(uuid.NAMESPACE_DNS, 'vault.example.test'))
TARGET_SUB = str(uuid.uuid5(uuid.NAMESPACE_DNS, 'target.example.test'))
DEALLOCATOR_ROLE = str(uuid.uuid5(uuid.NAMESPACE_DNS, 'deallocator.example.test'))


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.' + str(os.getpid()) + '.tmp')
    temporary.write_text(json.dumps(value))
    os.replace(temporary, path)


def initialize():
    files = {'plan': 'ph-plan', 'deploy': 'ph-deploy', 'restore': 'ph-restore', 'mint': 'ph-deploy'}
    refs = {i: {'bootstrap': 'example-org/example-instance/.github/workflows/' + f + '.yml@' + SHA} for i, f in files.items()}
    refs['ops'] = {}
    claims = {i: {'bootstrap': {'sub': PREFIX + ':environment:' + ENVS[i] + ':job_workflow_ref:' + entries['bootstrap'],
                              'job_workflow_ref': entries['bootstrap']}} for i, entries in refs.items() if entries}
    claims['ops'] = {}
    variables = {'prefix': 'example', 'state_account_name': 'examplestate', 'location': 'example-region', 'workflow_refs': refs,
                 'custody': 'vault', 'pilot_end_date': '2030-01-01T00:00:00Z', 'monthly_credit': 100, 'role_home_target': 'primary',
                 'targets': {'primary': {'subscription_resource_id': '/subscriptions/' + TARGET_SUB, 'resource_group_name': 'rg-example', 'location': 'example-region', 'rg_managed_by': 'trust'}}}
    write(HOME / 'bootstrap.json', {'source_repo': 'example-org/example-instance', 'org': 'sample', 'operator_login': 'operator', 'instance_repo': 'instance', 'subscription': VAULT_SUB, 'staging_account': 'examplestaging',
          'backends': {'trust': {'storage_account_name': 'examplestate', 'resource_group_name': 'rg-example-vault', 'subscription_id': VAULT_SUB, 'tenant_id': 'tenant-placeholder', 'key': 'trust.tfstate'}},
          'key_vault_id': f'/subscriptions/{VAULT_SUB}/resourceGroups/rg-example-vault/providers/Microsoft.KeyVault/vaults/examplevault',
          'key_vault_name': 'examplevault'})
    write(HOME / 'config/instance.tfvars.json', variables)
    write(HOME / 'config/receipts/bootstrap.json', {'gates_verified': True, 'reviewers': [1]})
    write(HOME / 'config/receipts/oidc.json', {'run_id': 1, 'sub_claim_prefix': PREFIX, 'claims': claims})
    write(HOME / 'probe-request.json', {'nonce': 'fixture-nonce', 'refs': refs, 'caller_sha': SHA})
    write(HOME / 'config/age-keys.json', {FP: {'recipient': RECIPIENT, 'version_uri': f'https://sourcevault.vault.azure.net/secrets/age-{FP}/version', 'enabled': True}})
    sides = {}
    for side in ('source', 'destination'):
        subscription = side + '-placeholder'
        base = f'/subscriptions/{subscription}/resourceGroups/rg-example-vault/providers/Microsoft.Storage/storageAccounts/{side}backups'
        sides[side] = {'prefix': 'example', 'subscription': subscription, 'state_account': side + 'state', 'backup_account': side + 'backups',
                       'state_scope': base.replace(side + 'backups', side + 'state') + '/blobServices/default/containers/tfstate', 'backups_scope': base + '/blobServices/default/containers/backups',
                       'key_vault_name': side + 'vault', 'key_vault_id': f'/subscriptions/{subscription}/resourceGroups/rg-example-vault/providers/Microsoft.KeyVault/vaults/{side}vault',
                       'backends': {s: {'storage_account_name': side + 'state', 'resource_group_name': 'rg-example-vault',
                                        'subscription_id': subscription, 'tenant_id': side + '-tenant-placeholder', 'key': s + '.tfstate'} for s in ('trust', 'host', 'tailnet')}}
    write(HOME / 'migration.json', dict(sides, paused=True, lock_id='fixture-lease'))
    envs = {}
    for env in ENVS.values():
        envs[env] = {'can_admins_bypass': False, 'deployment_branch_policy': None if env == 'plan' else {'protected_branches': False, 'custom_branch_policies': True},
                     'protection_rules': []}
        if env in ('production', 'restore'):
            envs[env]['protection_rules'] = [{'type': 'required_reviewers', 'prevent_self_review': False, 'reviewers': [{'reviewer': {'id': 1}}]}]
    write(DB, {'assignments': [], 'envs': envs, 'files': {}, 'variables': {}, 'rulesets': {}, 'federations': {}, 'blob_copies': {}, 'keys': [],
               'template': {'use_default': False, 'include_claim_keys': ['repo', 'context', 'job_workflow_ref'], 'use_immutable_subject': True}})


if sys.argv[1:] == ['init']:
    initialize()
    sys.exit(0)

state = json.loads(DB.read_text())
exe = Path(sys.argv[0]).name
args = sys.argv[1:]
command = exe + ' ' + ' '.join(args)
with LOG.open('a') as log:
    log.write(command + '\n')


def out(value=None, raw=False):
    write(DB, state)
    if value is not None:
        if raw:
            sys.stdout.buffer.write(value if isinstance(value, bytes) else value.encode())
        else:
            print(json.dumps(value))
    sys.exit(0)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def caller_text(file):
    """A caller file on main (the fake's contents store holds base64 text)."""
    value = state['files'].get('.github/workflows/' + file)
    return base64.b64decode(value).decode() if value else ''


def release_shas():
    """Opt-in tag flip (release_shas_after): served from the second tag listing on."""
    if 'release_shas_after' in state and state.get('tag_reads', 0) >= 2:
        return state['release_shas_after']
    return state.get('release_shas', [SHA])


def barrier_run(run_id):
    """Vault-move barrier runs created by the fake dispatch route; metadata and records follow env switches."""
    run = state['barrier_runs'][run_id]
    refs = re.findall(r'uses: (\S+@[0-9a-f]{40})', caller_text(run['file']))
    if run['file'] == 'ph-vault-move.yml':
        refs = [r for r in refs if '/ph-vault-move.yml@' in r]
    meta = {'id': int(run_id), 'run_attempt': run['attempt'], 'event': 'workflow_dispatch',
            'head_branch': os.environ.get('RUN_BRANCH', 'main'), 'head_sha': os.environ.get('RUN_SHA', run['head_sha']),
            'path': '.github/workflows/' + run['file'], 'status': 'completed', 'conclusion': os.environ.get('RUN_CONCLUSION', 'success'),
            'referenced_workflows': [{'path': r, 'sha': r.rsplit('@', 1)[1]} for r in sorted(set(refs))]}
    if os.environ.get('RUN_SHAPE') == 'bad':
        meta['referenced_workflows'] = sorted(set(refs))
    if run_id in state.get('waiting_runs', []):
        meta.update(status='waiting', conclusion=None)
    return meta, refs


def probe_lines(run_id):
    run = state['barrier_runs'][run_id]
    meta, refs = barrier_run(run_id)
    migration = json.loads((HOME / 'migration.json').read_text())
    variables = json.loads((HOME / 'config/instance.tfvars.json').read_text())
    identity = 'mint' if run['file'] == 'ph-vault-move.yml' else 'ops'
    targets = [run['inputs'].get('target')] if identity == 'mint' else re.findall(r'(?m)^      target: ([a-z0-9-]+)$', caller_text(run['file']))
    mode = os.environ.get('PROBE_MODE', '')
    lines = []
    for target in targets:
        path = HOME / ('config/targets/' + target + '.json')
        client = json.loads(path.read_text()).get('client_ids', {}).get('vault', {}).get(identity, '') if path.exists() else ''
        if mode == 'destination-client':
            client = variables['vault_move']['destination']['client_ids'][identity]
        if mode == 'other-client':
            client = str(uuid.UUID(int=99))
        record = {'account': migration['source']['backup_account'], 'at': '2026-11-30T12:00:00+00:00',
                  'attempt': str(run['attempt'] + (1 if mode == 'wrong-attempt' else 0)), 'client_id': client, 'identity': identity,
                  'result': os.environ.get('PROBE_RESULT', 'denied'), 'run_id': run_id, 'target': target,
                  'workflow_sha': refs[0].rsplit('@', 1)[1] if refs else SHA}
        if mode in ('missing', 'echoed'):
            continue
        lines.append('2026-11-30T12:00:00.0Z SF_BARRIER_PROBE=' + canonical(record))
        if mode == 'two-records':
            lines.append('2026-11-30T12:00:01.0Z SF_BARRIER_PROBE=' + canonical(dict(record, at='2026-11-30T12:00:01+00:00')))
        if mode == 'extra-allowed' and identity == 'ops':
            lines.append('SF_BARRIER_PROBE=' + canonical(dict(record, target='retired', result='allowed')))
    lines.append('    print("SF_BARRIER_PROBE=" + canonical(record))')  # an echoed script line is never evidence
    return lines


def source_objects():
    """The source backups container: the retained archive plus injected receipts and archives (server times, ETags)."""
    retained = {'name': 'backups/retained.age', 'versionId': 'historical-version',
                'properties': {'creationTime': '2026-11-01T00:00:00+00:00', 'lastModified': '2026-11-01T00:00:00+00:00', 'etag': '"0x1"'}}
    objects = [retained] + [dict(item, properties=dict(item['properties'])) for item in state.get('source_extra', [])]
    for item in objects:
        if item['name'] == os.environ.get('OVERWRITE_ETAG'):
            item['properties']['etag'] = '"0xoverwritten"'
    return objects


def no_vault_group():
    return bool(os.environ.get('VAULT_GROUP_MISSING')) and not state.get('vault_group')


def option(name, default=None):
    return args[args.index(name) + 1] if name in args else default


def body():
    return json.load(sys.stdin)


def listing_page(entries, path):
    """GitHub shows 30 entries a page unless per_page asks for more, at most 100."""
    query = dict(part.split('=', 1) for part in path.partition('?')[2].split('&') if part)
    size, page = min(int(query.get('per_page', 30)), 100), int(query.get('page', 1))
    return entries[(page - 1) * size:page * size]


def tailscale_credential(request):
    """A created federated identity as Tailscale shows it, or a refused request. Rules and scope names:
    https://tailscale.com/docs/reference/trust-credentials#scopes and https://api.tailscale.com/api/v2 (createKey)."""
    scopes, tags = request.get('scopes', []), request.get('tags', [])
    for scope in scopes:
        if scope.removesuffix(':read') not in ('policy_file', 'devices:core', 'devices:posture_attributes', 'auth_keys', 'dns',
                                               'feature_settings', 'networking_settings', 'logs:network'): sys.exit(22)
    for suffix in ('', ':read'):
        if 'policy_file' + suffix in scopes and not {'devices:posture_attributes' + suffix, 'devices:core:read'} <= set(scopes): sys.exit(22)
    if not scopes or not request.get('issuer') or not request.get('subject'): sys.exit(22)
    if not re.fullmatch(r'[A-Za-z0-9 -]{0,50}', request.get('description', '')): sys.exit(22)
    if not tags and {'devices:core', 'auth_keys'} & set(scopes): sys.exit(22)
    if os.environ.get('TS_EXTRA_TAG') and not tags: request['tags'] = ['tag:unexpected']
    if not request.get('tags'): request.pop('tags', None)  # The reference shows a credential without tags with no tags field.
    return request


def failure(label):
    if os.environ.get('FAIL') and os.environ['FAIL'] in label:
        print(SECRET, file=sys.stderr)  # An SDK can echo a secret on errors.
        sys.exit(42)


failure(command)
if exe in ('escrow', 'key-reader', 'age-keygen'):
    age14 = os.environ.get('AGE') == '1.4'  # Makes post-quantum keys unless it is told not to; older releases do not know -pq.
    if exe == 'age-keygen' and '-pq=false' in args and not age14:
        sys.exit(2)
    if exe == 'age-keygen' and not args and age14:
        out(SECRET + '-pq\n', raw=True)
    elif exe == 'key-reader' and os.environ.get('PQ_KEY'):
        out(SECRET + '-pq\n', raw=True)
    elif exe == 'key-reader' or (exe == 'age-keygen' and '-y' not in args):
        out(SECRET + '\n', raw=True)
    else:
        require_key = sys.stdin.read()
        if exe == 'age-keygen' and require_key.strip() == SECRET + '-pq':
            out('age1pq1' + 'q' * 1950 + '\n', raw=True)
        if require_key.strip() != SECRET:
            sys.exit(43)
        out(RECIPIENT + '\n', raw=True)
if exe == 'age':
    if '-d' in args:
        with open(option('-i')) as identity:
            if identity.read().strip() != SECRET:
                sys.exit(43)
        encrypted = sys.stdin.buffer.read()
        out(b'archive-plaintext', raw=True)
    else:
        plaintext = sys.stdin.buffer.read()
        if plaintext != b'archive-plaintext':
            sys.exit(44)
        out(b'reencrypted-ciphertext', raw=True)
if exe == 'tailscale':
    sys.exit(91)  # Bootstrap must never join the operator/CI device.
if exe == 'gh':
    method = option('--method', 'GET')
    path = args[args.index('--method') + 2] if '--method' in args else args[-1]
    value = body() if '--input' in args else None
    if value is not None:
        with LOG.open('a') as log:
            log.write('GH_BODY ' + json.dumps(value) + '\n')
    if method == 'GET' and any(path.startswith(prefix) for prefix in state.get('forbidden', [])):
        print('fixture forbidden GET', file=sys.stderr)
        sys.exit(1)
    interrupt = state.get('interrupt')
    if method == 'GET' and interrupt and path.startswith(interrupt['path']):
        # Read number interrupt['after'] of this path ends in a signal to bootstrap instead of an answer.
        interrupt['after'] -= 1
        if interrupt['after'] == 0: del state['interrupt']
        write(DB, state)
        if 'interrupt' not in state:
            os.kill(os.getppid(), signal.SIGTERM)
            sys.exit(1)
    if path == 'user': out({'login': os.environ.get('GH_LOGIN', 'operator'), 'type': 'User'})
    # The guide's login: gh adds repo, read:org and gist to the scopes that it is asked for.
    org_admin = 'admin:org' in os.environ.get('GH_SCOPES', 'workflow,admin:org').split(',')
    if path == 'orgs/sample': out({'login': 'sample', **({'plan': {'name': os.environ.get('PLAN', 'enterprise')}} if org_admin else {})})
    if path == 'user/memberships/orgs/sample':
        out({'state': os.environ.get('MEMBER_STATE', 'active'), 'role': os.environ.get('MEMBER_ROLE', 'admin'), 'user': {'login': os.environ.get('GH_LOGIN', 'operator')}})
    if path.startswith('orgs/sample/actions/') and not org_admin:
        print('gh: Forbidden (HTTP 403)', file=sys.stderr)
        sys.exit(1)
    if path == 'orgs/sample/actions/permissions':
        out({'enabled_repositories': 'selected' if 'enabled_repos' in state else 'all', 'allowed_actions': 'all' if not os.environ.get('BAD_ACTIONS') else 'selected'})
    if path == 'orgs/sample/actions/permissions/selected-actions':
        out({'github_owned_allowed': bool(os.environ.get('GITHUB_OWNED')), 'verified_allowed': False, 'patterns_allowed': json.loads(os.environ.get('ALLOWED_PATTERNS', '[]'))})
    if path.startswith('orgs/sample/actions/permissions/repositories?'):
        out({'total_count': len(state['enabled_repos']), 'repositories': listing_page(state['enabled_repos'], path)})
    if path.startswith('users/'): out({'id': state.get('user_id', 2 if path.endswith('second') else 1)})
    if path.startswith('orgs/sample/repos'):
        out(listing_page(state.get('org_repos', [{'name': 'instance'}]), path))
    if path.startswith('orgs/sample/teams/'):
        slug = path.rsplit('/', 1)[1]
        if slug not in state.get('teams', {}): sys.exit(4)
        out({'id': state['teams'][slug], 'slug': slug})
    if path == 'repos/example-org/example-instance': out({'id': 9})
    if '/commits?' in path and 'path=.github/workflows/release-notes-gate.yml' in path:
        out([{'sha': state.get('notes_commit', 'c' * 40)}])
    if '/contents/.github/workflows/release-notes-gate.yml?ref=' in path:
        pin = json.loads((Path(__file__).resolve().parents[2] / 'rulesets/org-release-notes-gate.pin.json').read_text())
        out({'sha': state.get('notes_blob', pin['blob_sha'])})
    if path == 'repos/sample/source': out({'id': 9})
    if path == 'repos/sample/instance': out({'private': True, 'default_branch': 'main', 'id': 8, 'name': 'instance', 'owner': {'login': 'sample', 'id': 7}, 'permissions': {'admin': state.get('instance_admin', True)}})
    if path == 'repos/sample/instance/actions/permissions/workflow':
        if method == 'PUT':
            if state.get('actions_workflow_put_fails'): sys.exit(1)
            state['actions_workflow'] = value
        out(dict(state.get('actions_workflow', {'default_workflow_permissions': 'write', 'can_approve_pull_request_reviews': True}), **state.get('actions_workflow_override', {})))
    if path.startswith('repos/sample/instance/rules/branches/main'):
        rules = []
        for r in state['rulesets'].get('orgs/sample/rulesets', {}).values():
            if r['name'] == 'software-factory-instance-merge-gate' and r['enforcement'] == 'active':
                rules.append({'type': 'workflows', 'ruleset_source_type': 'Organization', 'ruleset_id': r['id'], 'parameters': {'workflows': [r['rules'][0]['parameters']['workflows'][0]]}})
        out(state.get('branch_rules', rules))
    if path.startswith('repos/sample/instance/collaborators/') and path.endswith('/permission'):
        if state.get('no_collaborator'): sys.exit(4)
        role = state.get('roles', {}).get(path.split('/')[-2], 'write')
        out({'permission': 'write' if role == 'maintain' else role, 'role_name': role})
    if re.fullmatch(r'repos/sample/instance/commits/[^/]+/statuses.*', path):
        sha = path.split('/commits/')[1].split('/')[0]
        if state.get('status_sequence', {}).get(sha):
            state.setdefault('statuses', {})[sha] = state['status_sequence'][sha].pop(0)
        out(state.get('statuses', {}).get(sha, []))
    if method == 'POST' and re.fullmatch(r'repos/sample/instance/statuses/[0-9a-f]{40}', path) and state.get('accept_status_posts'):
        state.setdefault('statuses', {}).setdefault(path.rsplit('/', 1)[1], []).append(value)
        out({})
    if method == 'POST' and path.startswith('repos/sample/instance/statuses/') and 'status_post_race' in state:
        # The latch POST fails while another writer replaces the clearance.
        state['variables']['SF_MERGE_GATE_CLEARANCE']['value'] = state.pop('status_post_race')
        write(DB, state)
        sys.exit(1)
    if path.startswith('repos/sample/instance/commits?sha=main&path='):
        name = path.split('&path=')[1].split('&')[0]
        entries = state.get('history', {}).get(name, [])
        page = int(path.split('&page=')[1]) if '&page=' in path else 1
        out([{'sha': sha} for sha in entries[(page-1)*100:page*100]])
    if path.startswith('repos/sample/instance/compare/main...sf-bootstrap-'):
        # A bootstrap branch against main: its changes since the fork point (fork_files) that the branch was created at.
        branch = path.split('...')[1]
        if branch not in state.get('branches', {}): sys.exit(4)
        mine, fork = state['branches'][branch], state.get('fork_files', {}).get(branch, {})
        changed = [{'filename': k, 'status': 'added' if k not in fork else 'modified'} for k in sorted(mine) if fork.get(k) != mine[k]]
        out({'status': 'diverged', 'files': changed + [{'filename': k, 'status': 'removed'} for k in sorted(set(fork) - set(mine))]})
    if path.startswith('repos/sample/instance/compare/') and 'instance_compare' in state:
        key = path.split('/compare/')[1].split('?')[0]
        out(state['instance_compare'][key])
    if re.fullmatch(r'repos/sample/instance/commits/[^/?]+/pulls.*', path) and 'commit_pulls' in state:
        out(state['commit_pulls'][path.split('/commits/')[1].split('/')[0]])
    if re.fullmatch(r'repos/sample/instance/commits/[^/?]+(?:\?.*)?', path) and 'commit_files' in state:
        page = int(path.split('&page=')[1]) if '&page=' in path else 1
        out({'files': state['commit_files'][path.split('/commits/')[1].split('?')[0]][(page-1)*100:page*100]})
    if path.startswith('repos/sample/instance/actions/runs?head_sha=') and 'pr_runs' in state:
        out(state['pr_runs'][path.split('head_sha=')[1].split('&')[0]])
    if re.fullmatch(r'repos/sample/instance/actions/runs/[0-9]+/jobs.*', path) and 'run_jobs' in state:
        out({'jobs': state['run_jobs'][path.split('/runs/')[1].split('/')[0]]})
    if path.startswith('repos/sample/instance/environments?'):
        out({'total_count': len(state['envs']), 'environments': [{'name': e} for e in state['envs']]})
    if re.fullmatch(r'repos/sample/instance/environments/[^/]+/variables.*', path):
        env = path.split('/environments/')[1].split('/')[0]
        variables = state.get('env_variables', {}).get(env, [])
        out({'total_count': len(variables), 'variables': variables})
    if 'oidc/customization/sub' in path:
        if method == 'PUT': state['template'] = value
        result = dict(state['template'])
        if os.environ.get('BAD_TEMPLATE'): result['include_claim_keys'] = ['repo']
        out(result)
    if '/contents/hosting/paperclip-hermes/tools/sfwf/vaultmove.py?ref=' in path:
        if path.rsplit('=', 1)[1] in state.get('non_capable', []): sys.exit(4)  # GitHub 404: not selector-capable
        out({'sha': 'file-sha'})
    if re.search(r'/actions/workflows/ph-(?:vault-move|backup-verify)\.yml/dispatches$', path):
        file = path.split('/actions/workflows/')[1].split('/')[0]
        if os.environ.get('REJECT_DISPATCH') == file: sys.exit(1)  # GitHub 422: undeclared input
        for _ in range(2 if os.environ.get('DOUBLE_RUN') == file else 1):
            run_id = str(500 + len(state.setdefault('barrier_runs', {})))
            state['barrier_runs'][run_id] = {'file': file, 'attempt': 1, 'head_sha': state.get('main_sha', SHA), 'inputs': value['inputs'],
                                             'created_at': os.environ.get('SF_FAKE_NOW', '2026-11-30T12:00:00+00:00')}
        out({})
    if re.search(r'/actions/workflows/ph-(?:vault-move|backup-verify)\.yml/runs\?', path):
        file = path.split('/actions/workflows/')[1].split('/')[0]
        from datetime import datetime
        from urllib.parse import parse_qs, urlsplit
        since = datetime.fromisoformat(parse_qs(urlsplit(path).query)['created'][0].removeprefix('>=').replace('Z', '+00:00'))
        runs = [dict(barrier_run(i)[0]) for i, r in state.get('barrier_runs', {}).items() if r['file'] == file
                and datetime.fromisoformat(r['created_at'].replace('Z', '+00:00')) >= since and i not in state.get('hidden_runs', [])]
        out({'total_count': len(runs), 'workflow_runs': runs})
    if '/actions/runs/' in path and path.split('/actions/runs/')[1].split('/')[0] in state.get('barrier_runs', {}):
        run_id = path.split('/actions/runs/')[1].split('/')[0]
        if '/logs' in path:
            data = io.BytesIO()
            with zipfile.ZipFile(data, 'w') as archive:
                archive.writestr('1_job.txt', '\n'.join(probe_lines(run_id)))
            out(data.getvalue(), raw=True)
        out(barrier_run(run_id)[0])
    if '/git/matching-refs/' in path:
        branch = path.split('/heads/')[1]
        out([{'ref': 'refs/heads/' + branch}] if branch in state.get('branches', {}) else [])
    if path.endswith('/git/refs'):
        # A branch starts at the requested commit: main's head, or an older main commit (commits).
        if value['sha'] in state.get('commits', {}): base = state['commits'][value['sha']]
        elif value['sha'] == state.get('main_sha', SHA): base = state['files']
        else: sys.exit(4)  # GitHub 422: unknown commit
        state.setdefault('branches', {})[value['ref'].removeprefix('refs/heads/')] = dict(base)
        state.setdefault('branch_bases', {})[value['ref'].removeprefix('refs/heads/')] = value['sha']
        state.setdefault('fork_files', {})[value['ref'].removeprefix('refs/heads/')] = dict(base); out({})
    if '/git/trees/' in path:
        branch = path.split('/git/trees/')[1].split('?')[0]
        if branch in state.get('commits', {}):
            out({'tree': [{'path': k, 'sha': 'file-sha'} for k in state['commits'][branch]], 'truncated': False})
        if branch == state.get('main_sha', SHA): branch = 'main'  # staged files are compared at main's pinned SHA
        if branch != 'main' and branch not in state.get('branches', {}): sys.exit(4)  # GitHub 404
        files = state['files'] if branch == 'main' else state['branches'][branch]
        tree = {'tree': [{'path': k, 'sha': 'file-sha'} for k in files], 'truncated': False}
        race = state.pop('race_main', None) if branch == 'main' and path.startswith('repos/sample/instance/') else None
        if race:
            # Opt-in race (issue #108): just after this absence check is served, a commit lands on main.
            state.setdefault('commits', {})[state.get('main_sha', SHA)] = dict(files)
            files.update(race['files'])
            state['main_sha'] = race['sha']
        out(tree)
    if '/pulls' in path:
        if method == 'POST':
            state.setdefault('pulls', []).append(value)
            out({'number': len(state['pulls']), 'html_url': 'https://example.test/pull/1'})
        if 'head=' not in path:
            # The listing of all open pull requests. fork_pulls: numbers whose head branch is in a fork.
            out([{'number': n, 'base': {'ref': 'main', 'repo': {'id': 1}},
                  'head': {'ref': p.get('head'), 'repo': {'id': 2 if n in state.get('fork_pulls', []) else 1}}}
                 for n, p in enumerate(state.get('pulls', []), 1)])
        out([dict(p, number=n) for n, p in enumerate(state.get('pulls', []), 1) if p.get('head') in path])
    if '/git/ref/heads/main' in path: out({'object': {'sha': state.get('main_sha', SHA)}})
    if method == 'GET' and re.fullmatch(r'repos/(?!sample/instance/)[^/]+/[^/]+/contents/renovate/instance\.json\?ref=[0-9a-f]{40}', path):
        # The instance preset at a pinned release (init): this checkout's file, or a 404 when a test removes it.
        if state.get('preset_missing'): sys.exit(4)
        text = (Path(__file__).resolve().parents[4] / 'renovate/instance.json').read_bytes()
        out({'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(text).decode()})
    called = re.fullmatch(r'repos/(?!sample/instance/)[^/]+/[^/]+/contents/\.github/workflows/([^/?]+\.ya?ml)\?ref=[0-9a-f]{40}', path)
    if method == 'GET' and called and called[1] not in ('sf-merge-gate.yml', 'release-notes-gate.yml'):
        # Reusable workflows read at a pinned SHA: a test override (None = GitHub 404), else this
        # checkout's file, else a probe-only workflow for allowlisted files not yet in the tree.
        overrides = state.get('called_workflows', {})
        real = Path(__file__).resolve().parents[4] / '.github/workflows' / called[1]
        if called[1] in overrides:
            if overrides[called[1]] is None: sys.exit(4)
            text = overrides[called[1]].encode()
        elif real.is_file():
            text = real.read_bytes()
        else:
            text = b'on:\n  workflow_call: {}\npermissions: {}\njobs:\n  probe:\n    permissions:\n      contents: read\n      id-token: write\n    runs-on: ubuntu-24.04\n    steps:\n      - run: "true"\n'
        out({'type': 'file', 'encoding': 'base64', 'content': base64.b64encode(text).decode()})
    if method == 'GET' and path.startswith('repos/sample/instance/contents/') and re.search(r'\?ref=[0-9a-f]{40}$', path):
        name, ref = path.split('/contents/')[1].split('?ref=')
        files = state.get('commits', {}).get(ref, state['files'] if ref == state.get('main_sha', SHA) else {})
        if name not in files: sys.exit(4)
        out({'sha': 'file-sha', 'content': files[name]})
    if '/contents/' in path:
        name = path.split('/contents/')[1].split('?')[0]
        if 'sf-merge-gate.yml' in name: out({'content': base64.b64encode(b'implemented gate').decode()})
        branch = value['branch'] if method == 'PUT' else path.split('?ref=')[1]
        if method == 'PUT' and branch == 'main': sys.exit(97)
        if branch != 'main' and branch not in state.get('branches', {}): sys.exit(4)  # GitHub 404
        files = state['files'] if branch == 'main' else state['branches'][branch]
        if method == 'PUT': files[name] = value['content']
        out({'sha': 'file-sha', 'content': files[name]})
    if '/environments/' in path:
        env = path.split('/environments/')[1].split('/')[0]
        if path.endswith('/deployment-branch-policies'):
            out({'branch_policies': [{'name': 'main', 'type': 'branch'}]})
        if method == 'PUT':
            if not set(value) <= {'deployment_branch_policy', 'reviewers', 'prevent_self_review', 'wait_timer', 'can_admins_bypass'}: sys.exit(98)
            state['envs'][env] = {'can_admins_bypass': value.get('can_admins_bypass', True), 'deployment_branch_policy': value['deployment_branch_policy'], 'protection_rules': []}
            if 'reviewers' in value:
                state['envs'][env]['protection_rules'] = [{'type': 'required_reviewers', 'prevent_self_review': value['prevent_self_review'],
                    'reviewers': [{'reviewer': {'id': r['id']}} for r in value['reviewers']]}]
        result = dict(state['envs'][env])
        if os.environ.get('ADMIN_BYPASS'): result['can_admins_bypass'] = True
        if os.environ.get('ADMIN_BYPASS') == 'missing': result.pop('can_admins_bypass', None)
        if os.environ.get('BAD_GATE') and env == 'production': result['protection_rules'] = []
        out(result)
    if '/actions/variables' in path:
        name = path.rsplit('/', 1)[1]
        if method == 'GET' and '?' in path:
            listing = {'variables': list(state['variables'].values()), 'total_count': len(state['variables'])}
            race = state.get('clearance_race')
            if race:
                # Another writer sets the clearance just after listing number race['after'] is served.
                race['after'] -= 1
                if race['after'] == 0:
                    del state['clearance_race']
                    state['variables']['SF_MERGE_GATE_CLEARANCE'] = {'name': 'SF_MERGE_GATE_CLEARANCE', 'value': race['value']}
            out(listing)
        if method == 'POST' and value['name'] in state['variables']: sys.exit(1)  # GitHub creates, it never replaces
        fault = state['clearance_patches'].pop(0) if method == 'PATCH' and state.get('clearance_patches') else 'ok'
        if fault == 'fail': write(DB, state); sys.exit(1)
        if fault in ('signal', 'kill'):
            # The write lands and bootstrap is interrupted, or dies, before it can check it.
            state['variables'][value['name']] = value
            write(DB, state)
            os.kill(os.getppid(), signal.SIGTERM if fault == 'signal' else signal.SIGKILL)
            sys.exit(0)
        if method == 'DELETE': state['variables'].pop(name, None); out({})
        if method != 'GET': state['variables'][value['name']] = value; out({})
        out(state['variables'][name])
    if '/pending_deployments' in path:
        out([] if os.environ.get('NO_WAIT') else [{'environment': {'name': e}, 'reviewers': [{'id': 1}]} for e in ('production', 'restore')])
    if '/actions/runs/' in path:
        run_id = path.split('/actions/runs/')[1].split('/')[0]
        if run_id in state.get('gate_runs', {}):
            entry = state['gate_runs'][run_id]
            if path.endswith('/logs'):
                data = io.BytesIO()
                with zipfile.ZipFile(data, 'w') as archive:
                    for member in ('step.txt', 'job.txt'):
                        archive.writestr(member, '\n'.join(entry['lines']))
                out(data.getvalue(), raw=True)
            out(entry['run'])
        if path.endswith('/logs'):
            request = json.loads((HOME / 'probe-request.json').read_text())
            records, seen = [], set()
            for i, entries in request['refs'].items():
                for key, ref in entries.items():
                    file = ref.rsplit('/', 1)[1].split('@')[0]
                    if file == 'sf-merge-gate.yml': continue
                    envs = ['production', 'restore'] if i == 'deploy' and file in ('ph-move.yml', 'ph-restore.yml', 'ph-vault-move.yml') else [ENVS[i]]
                    for env in envs:
                        if (env, ref) in seen: continue
                        seen.add((env, ref))
                        c = {'environment': env, 'sub': PREFIX + ':environment:' + env + ':job_workflow_ref:' + ref,
                             'job_workflow_ref': ref, 'iss': 'https://token.actions.githubusercontent.com', 'aud': 'api://AzureADTokenExchange', 'nonce': request['nonce']}
                        if os.environ.get('BAD_CLAIM'): c[os.environ['BAD_CLAIM']] = 'wrong'
                        records.append(c)
            data = io.BytesIO()
            with zipfile.ZipFile(data, 'w') as z:
                z.writestr('probe.txt', '\n'.join('SF_OIDC_CLAIMS=' + json.dumps(c) for c in records))
            out(data.getvalue(), raw=True)
        request = json.loads((HOME / 'probe-request.json').read_text())
        out({'id': 1, 'event': 'workflow_dispatch', 'head_branch': 'main', 'head_sha': SHA,
             'referenced_workflows': [{'path': ref} for ref in sorted({r for entries in request['refs'].values() for r in entries.values() if 'sf-merge-gate.yml@' not in r})], 'path': '.github/workflows/sf-bootstrap-probe.yml', 'conclusion': 'success'})
    if path.endswith('/dispatches'): out({})
    if '/tags?' in path:
        if 'release_shas_after' in state: state['tag_reads'] = state.get('tag_reads', 0) + 1
        out([{'name': 'v1.0.' + str(n), 'commit': {'sha': sha}} for n, sha in enumerate(release_shas())])
    if '/git/ref/tags/' in path:
        n = int(path.rsplit('.', 1)[1]); sha = release_shas()[n]
        out({'object': {'type': 'tag' if state.get('annotated') else 'commit',
                        'sha': hashlib.sha1(('tag:' + sha).encode()).hexdigest() if state.get('annotated') else sha}})
    if '/git/tags/' in path:
        commits = {hashlib.sha1(('tag:' + sha).encode()).hexdigest(): sha for sha in release_shas()}
        out({'object': {'type': 'commit', 'sha': commits[path.rsplit('/', 1)[1]]}})
    if '/releases/tags/' in path:
        status = state.get('release_status', {}).get(path.rsplit('/', 1)[1], 200)
        if state.get('fail_release_after_apply') and state.get('applies'): status = 503
        if '--include' in args:
            print(f'HTTP/2.0 {status} Status\r\nContent-Type: application/json\r\n\r\n', end='')
        if status != 200:
            print(json.dumps({'message': 'fixture HTTP error'}))
            sys.exit(1)
        out(dict({'tag_name': path.rsplit('/', 1)[1], 'draft': False, 'prerelease': False, 'published_at': '2026-11-28T00:00:00Z'}, **state.get('release_overrides', {})))
    if '/compare/' in path:
        notes = path.split('/compare/')[1].startswith(state.get('notes_commit', 'c' * 40) + '...')
        out({'status': state.get('notes_compare', 'ahead') if notes else state.get('compare_status', 'ahead')})
    if path.startswith(('repos/sample/source/actions/policies', 'orgs/sample/actions/policies/')):
        store = state.get('actions_policies', {})
        tail = path.split('?')[0].rsplit('/', 1)[1]
        if tail.isdigit():
            # Each level returns only its own policies.
            level = 'Organization' if path.startswith('orgs/') else 'Repository'
            if store[tail]['source_type'] != level: print('Not Found', file=sys.stderr); sys.exit(1)
            if method == 'PUT': store[tail].update(value)
            out(dict(store[tail], **state.get('policy_readback', {})))
        if method == 'POST':
            key = str(len(store) + 1); store[key] = dict(value, id=int(key), source_type='Repository')
            state['actions_policies'] = store
            out(state.get('policy_post_response', store[key]))
        # The API documents conditions and rules as optional here.
        brief = [{k: v for k, v in p.items() if k not in ('conditions', 'rules')} for p in store.values()]
        out({'total_count': len(store), 'policies': list(store.values()) if state.get('full_policy_listing') else brief})
    if path.startswith('repos/sample/source/actions/workflows/release-notes-gate.yml/runs?'):
        out({'total_count': len(state.get('notes_runs', [])), 'workflow_runs': state.get('notes_runs', [])})
    if '/rulesets' in path:
        endpoint = path.split('?')[0]
        parts = endpoint.rsplit('/', 1)
        if parts[1].isdigit():
            store, key = parts[0], parts[1]
            if method == 'PUT': state['rulesets'][store][key] = dict(value, id=int(key))
            result = dict(state['rulesets'][store][key])
            result.update(state.get('readback_overrides', {}).get(endpoint, {}))
            if os.environ.get('BAD_RULESET'): result['enforcement'] = 'disabled'
            out(result)
        rules = state['rulesets'].setdefault(endpoint, {})
        if method == 'POST':
            key = str(len(rules) + 1); rules[key] = dict(value, id=int(key))
            out(state.get('ruleset_post_response', rules[key]))
        out(list(rules.values()))
if exe == 'az':
    # The parser of the real CLI comes first: tools/tests/fixtures/azure-cli.json is made from it.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tools/tests'))
    import azure_cli
    refused = azure_cli.problem(args)
    if refused: print('ERROR: ' + refused, file=sys.stderr); sys.exit(2)
    if args[:2] == ['group', 'exists']:
        out(option('--name') not in state.get('missing_rgs', []))
    if args[:2] == ['vm', 'list']:
        out([] if state.get('no_vm') or option('--resource-group') in state.get('empty_vm_rgs', []) else [{'id': state.get('vm_ids', {}).get(option('--resource-group'), '/mock/virtualMachines/target')}] * state.get('vm_count', 1))
    if args[:2] == ['vm', 'show']:
        out({'tags': state.get('vm_tags', {}).get(option('--ids'), state.get('target_tags', {'sf-approved-sha': SHA}))})
    if args[:2] == ['account', 'show']:
        # The local profile: it never holds subscriptionPolicies.
        out({'user': {'type': 'servicePrincipal' if os.environ.get('APP_LOGIN') else 'user'}, 'tenantId': 'target-tenant-placeholder' if os.environ.get('CROSS_TENANT') and option('--subscription') != VAULT_SUB else 'tenant-placeholder'})
    if args[:2] == ['account', 'get-access-token']: out({'accessToken': 'fixture-' + 'access-material'})
    if args[:2] == ['identity', 'show']: out({'clientId': 'client-' + option('--resource-group') + '-' + option('--name')})
    if args[:3] == ['role', 'definition', 'list']:
        # A role a test names in state['role_definitions'] (a built-in, say); otherwise the trust's SF VM Deallocator.
        name = option('--name')
        out(state.get('role_definitions', {}).get(name, [{
            'id': option('--scope') + '/providers/Microsoft.Authorization/roleDefinitions/' + name, 'name': name,
            'roleName': 'example SF VM Deallocator', 'roleType': 'CustomRole',
            'permissions': [{'actions': ['Microsoft.Compute/virtualMachines/read', 'Microsoft.Compute/virtualMachines/deallocate/action'],
                             'notActions': [], 'dataActions': [], 'notDataActions': []}]}]))
    if args[:2] == ['role', 'assignment']:
        action = args[2]
        if action == 'create':
            assignment = {'id': option('--scope') + '/providers/Microsoft.Authorization/roleAssignments/' + option('--name'),
                          'principalId': option('--assignee-object-id'), 'roleDefinitionName': option('--role'), 'scope': option('--scope'),
                          'roleDefinitionId': '/fixture/roleDefinitions/' + option('--role')}
            state['assignments'].append(assignment)
            write(DB, state)
            if os.environ.get('SIGNAL_GRANT'):
                os.kill(os.getppid(), signal.SIGHUP if os.environ['SIGNAL_GRANT'] == 'HUP' else signal.SIGTERM)
                print(json.dumps(assignment))
                sys.exit(0)
            if os.environ.get('LOST_GRANT_RESPONSE'): sys.exit(42)
            out(assignment)
        if action == 'delete':
            if os.environ.get('SIGNAL_GRANT'):
                os.kill(os.getppid(), signal.SIGINT)
                os.kill(os.getppid(), signal.SIGHUP)
            if not os.environ.get('STICKY_ROLE'):
                state['assignments'] = [r for r in state['assignments'] if r['id'] != option('--ids')]
            out({})
        if '--include-inherited' in args and 'storageAccounts' in (option('--scope') or '') and state.get('writer_grants'):
            out([{'roleDefinitionName': 'Owner'}, {'roleDefinitionName': 'example SF Backup Writer'}, {'roleDefinitionName': 'example SF Delegation Key'}])
        if option('--include-inherited', '') is not None and '--include-inherited' in args:
            out([] if os.environ.get('NO_OWNER') else [{'roleDefinitionName': 'Owner'}])
        out([dict(r, scope='wrong') for r in state['assignments']] if os.environ.get('BAD_ROLE') else state['assignments'])
    if args[:2] == ['feature', 'show']:
        out({'properties': {'state': 'NotRegistered' if os.environ.get('FEATURE_STUCK') or (os.environ.get('FEATURE_MISSING') and not state.get('feature_registered')) else 'Registered'}})
    if args[:2] == ['feature', 'register']: state['feature_registered'] = True; out({})
    if args[:2] == ['provider', 'register']: out({})
    if args[:2] == ['provider', 'show']: out({'registrationState': 'NotRegistered' if os.environ.get('PROVIDER_STUCK') else 'Registered'})
    if args[:2] == ['group', 'list']: out(([] if no_vault_group() else [{'name': 'rg-example-vault'}]) + ([] if os.environ.get('HOST_RG_MISSING') and not state.get('host_rg') else [{'name': 'rg-example'}]))
    if args[:2] == ['group', 'show']: out({'name': option('--name')})
    if args[:2] == ['group', 'create']: state['vault_group'] = True; out({})
    if args[:3] == ['storage', 'account', 'list']:
        if no_vault_group(): sys.exit(3)  # ResourceGroupNotFound, never an empty list.
        out([] if os.environ.get('STATE_MISSING') else [{'name': 'examplestate'}])
    if args[:3] == ['rest', '--method', 'post'] and option('--url').split('?')[0].endswith('/checkNameAvailability'):
        out({'nameAvailable': json.loads(option('--body'))['name'] not in os.environ.get('NAMES_TAKEN', '').split()})
    if args[:3] == ['rest', '--method', 'get'] and re.search('/(vaults|deletedVaults)[?]', option('--url')):
        own = os.environ.get('OWN_VAULT') == re.search('/(vaults|deletedVaults)[?]', option('--url'))[1]
        out({'value': [{'name': 'kv-example', 'properties': {'location': os.environ.get('OWN_VAULT_REGION', 'Example-Region')}}] if own else []})
    if args[:3] == ['storage', 'account', 'create']: state['oauth_default'] = None; out({})
    if args[:3] == ['storage', 'account', 'show']:
        out({'allowSharedKeyAccess': bool(os.environ.get('BAD_STORAGE')), 'allowBlobPublicAccess': False, 'enableHttpsTrafficOnly': True, 'minimumTlsVersion': 'TLS1_2', 'sku': {'name': 'Standard_GRS'}, 'publicNetworkAccess': 'Enabled', 'networkRuleSet': {'defaultAction': 'Allow'}, 'defaultToOAuthAuthentication': state.get('oauth_default', True)})
    if args[:3] == ['storage', 'account', 'blob-service-properties']:
        out({'isVersioningEnabled': True, 'deleteRetentionPolicy': {'enabled': True, 'days': 7}, 'containerDeleteRetentionPolicy': {'enabled': True, 'days': 7}})
    if args[:2] == ['resource', 'show']: out({'properties': {'publicAccess': 'None'}})
    if args[:2] == ['lock', 'create']: out({})
    if args[:2] == ['lock', 'list']:
        rg = f"/subscriptions/{option('--subscription')}/resourceGroups/rg-example-vault"
        locks = state.setdefault('storage_locks', {})
        if option('--subscription') not in locks:
            locks[option('--subscription')] = [
                {'name': name + '-cannot-delete', 'level': 'CanNotDelete', 'notes': 'retain ' + name,
                 'id': rg + '/providers/Microsoft.Storage/storageAccounts/example' + name + '/providers/Microsoft.Authorization/locks/' + name + '-cannot-delete'}
                for name in ('state', 'backups', 'staging')]
        out(locks[option('--subscription')] +
            ([{'id': rg + '/providers/Microsoft.Authorization/locks/parent-lock', 'level': 'CanNotDelete'}] if os.environ.get('PARENT_LOCK') else []))
    if args[:2] == ['lock', 'delete']:
        # Crash recovery must already be durable before the delete request.
        ledger = json.loads((HOME / 'locks.json').read_text())
        assert any(entry['id'] == option('--ids') for entry in ledger)
        locks = state['storage_locks'][option('--subscription')]
        locks[:] = [lock for lock in locks if lock['id'] != option('--ids')]
        out({})
    arm = (option('--url') or '').removeprefix('https://management.azure.com').split('?')[0]
    if args[:3] == ['rest', '--method', 'get'] and re.fullmatch('/subscriptions/[^/]+', arm):
        out({'subscriptionId': arm.rsplit('/', 1)[1], 'state': os.environ.get('SUB_STATE', 'Enabled'),
             'subscriptionPolicies': {'spendingLimit': os.environ.get('SPENDING', 'Off'), 'quotaId': os.environ.get('QUOTA_ID', 'Example_2014-09-01')}})
    if args[:3] == ['rest', '--method', 'get'] and arm.endswith('/providers/Microsoft.Compute/skus'):
        # https://learn.microsoft.com/en-us/rest/api/compute/resource-skus/list (the size is on the second page)
        if 'page=2' not in option('--url'):
            out({'value': [{'resourceType': 'disks', 'name': 'Standard_LRS'}], 'nextLink': option('--url') + '&page=2'})
        out({'value': [{'resourceType': 'virtualMachines', 'name': name, 'family': 'standardBasv2Family', 'capabilities': [{'name': 'vCPUs', 'value': '4'}],
                        'restrictions': [{'type': kind, 'reasonCode': 'NotAvailableForSubscription'} for kind in os.environ.get('SKU_RESTRICTED', '').split()]}
                       for name in os.environ.get('SKUS', 'Standard_B4as_v2').split()]})
    if args[:3] == ['rest', '--method', 'get'] and arm.endswith('/usages'):
        # https://learn.microsoft.com/en-us/rest/api/compute/usage/list
        out({'value': [{'name': {'value': 'cores'}, 'limit': 10, 'currentValue': int(os.environ.get('CORES_USED', 0))},
                       {'name': {'value': 'standardBASv2Family'}, 'limit': 10, 'currentValue': int(os.environ.get('FAMILY_USED', 0))}]})
    if args[:3] == ['rest', '--method', 'get'] and re.fullmatch('/subscriptions/[^/]+/locations', arm):
        # Microsoft documents pairedRegion as a list: https://learn.microsoft.com/en-us/rest/api/resources/subscriptions/list-locations
        pair = [] if os.environ.get('NO_PAIR') else [{'name': 'pair-region', 'id': arm + '/pair-region'}]
        out(json.loads(os.environ['REGIONS']) if 'REGIONS' in os.environ else {'value': [
            {'name': 'pair-region', 'type': 'Region', 'metadata': {'regionType': 'Physical', 'pairedRegion': [{'name': 'example-region'}]}},
            {'name': 'example-region', 'type': 'Region', 'metadata': {'regionType': 'Physical', 'pairedRegion': pair}}]})
    if args[:3] == ['rest', '--method', 'patch'] and re.search('/storageAccounts/[^/]+$', arm):
        state['oauth_default'] = json.loads(option('--body'))['properties']['defaultToOAuthAuthentication']; out({})
    if args[:3] == ['rest', '--method', 'put'] and arm.endswith('/containers/tfstate'):
        out({'properties': json.loads(option('--body'))['properties']})
    if args[:3] == ['rest', '--method', 'put']:
        lock_id = option('--url').removeprefix('https://management.azure.com').split('?')[0]
        subscription = lock_id.split('/')[2]
        lock = dict(json.loads(option('--body'))['properties'], id=lock_id, name=lock_id.rsplit('/', 1)[1])
        locks = state['storage_locks'][subscription]
        locks[:] = [old for old in locks if old['id'] != lock_id]
        locks.append(lock)
        if os.environ.get('BAD_LOCK_RESTORE'): locks[-1]['notes'] = 'wrong'
        out({})
    if args[:3] == ['keyvault', 'secret', 'list']: out([])
    if args[:3] == ['keyvault', 'secret', 'set']:
        value = sys.stdin.read()
        if value.strip() != SECRET: sys.exit(43)
        uri = f"https://{option('--vault-name')}.vault.azure.net/secrets/{option('--name')}/version"
        state['keys'].append(uri)
        out({'id': uri, 'enabled': True})
    if args[:3] == ['keyvault', 'secret', 'show']:
        out({'value': SECRET, 'attributes': {'enabled': not bool(os.environ.get('DISABLED_KEY'))}})
    if args[:3] == ['storage', 'account', 'revoke-delegation-keys']:
        state.setdefault('revocations', []).append(option('--name'))
        out({})
    if args[:3] == ['storage', 'blob', 'list']:
        # Azure needs time before a new data role works. ROLE_LAG is the number of reads that it refuses.
        lag = int(os.environ.get('ROLE_LAG', 0))
        if state.get('role_reads', 0) < lag:
            state['role_reads'] = state.get('role_reads', 0) + 1; write(DB, state)
            if os.environ.get('SIGNAL_ROLE'): os.kill(os.getppid(), signal.SIGTERM)
            sys.exit(1)
        if option('--account-name') == 'destinationbackups':
            from urllib.parse import urlsplit, unquote
            out([{'name': unquote(urlsplit(url).path.split('/backups/',1)[1])} for url in state['blob_copies'] if 'destinationbackups' in url])
        if '--include' in args:
            blobs = [blob for blob in source_objects() if blob['name'].startswith(option('--prefix', ''))]
            for blob in blobs:
                if blob['name'].startswith('backups/') and 'm' in option('--include') and not os.environ.get('MISSING_METADATA'): blob['metadata'] = {'recipient_fp': FP}
                # The CLI accepts the letter i and ignores it: a listing never has an immutability policy.
            if os.environ.get('DUPLICATE_VERSION'): blobs.append(dict(blobs[-1], versionId='second-version'))
            out(blobs)
        out([])
    if args[:4] == ['storage', 'blob', 'lease', 'renew']: out({'leaseId': option('--lease-id')})
    if args[:3] == ['storage', 'blob', 'show']:
        if os.environ.get('NO_FENCE_BLOB') and '/vault-fence-' in option('--name'): sys.exit(3)
        if option('--name') == 'migration.lock': out({'properties': {'lease': {'status': 'unlocked' if os.environ.get('NO_LEASE') else 'locked'}}})
        # The CLI keeps the policy at the top level, and the service returns its mode in lower case.
        out({'metadata': {'recipient_fp': 'unknown' if os.environ.get('UNKNOWN_FP') else FP}, 'versionId': 'copied-version', 'properties': {},
             'immutabilityPolicy': {'policyMode': None, 'expiryTime': None} if os.environ.get('NO_WORM') else
                 {'policyMode': os.environ.get('WORM_MODE', 'locked'), 'expiryTime': os.environ.get('WORM_EXPIRY', '2099-01-01T00:00:00+00:00')}})
    if args[:2] == ['vm', 'list-usage']: out([{'name': {'value': 'Total Regional vCPUs'}, 'limit': '20', 'currentValue': '4'}, {'name': {'value': 'standardBASv2Family'}, 'limit': '12', 'currentValue': '0'}])
    if args[:3] == ['rest', '--method', 'post'] and '/providers/Microsoft.CostManagement/' in arm:
        # COST_BUSY is the number of cost requests that Azure answers with 429, for each of the two kinds.
        kind = arm.rsplit('/', 1)[1]; busy = state.get('cost_busy', {})
        if busy.get(kind, 0) < int(os.environ.get('COST_BUSY', 0)):
            state['cost_busy'] = {**busy, kind: busy.get(kind, 0) + 1}; write(DB, state)
            if os.environ.get('SIGNAL_BUSY'):  # One second later, when bootstrap has this answer and waits.
                subprocess.Popen(['sh', '-c', f'sleep 1; kill -TERM {os.getppid()}'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            sys.exit('ERROR: Too Many Requests({"error":{"code":"429","message":"Too many requests. Please retry."}})')
    if args[:3] == ['rest', '--method', 'post'] and arm.endswith('/providers/Microsoft.CostManagement/query'):
        sys.stdin.read()
        if os.environ.get('NO_COST') == 'new': sys.exit('ERROR: Not Found({"error":{"code":"SubscriptionNotFound"}})')
        if os.environ.get('NO_COST') == 'refused': sys.exit('ERROR: Forbidden({"error":{"code":"RBACAccessDenied","message":"' + SECRET + '"}})')
        if os.environ.get('NO_COST') == 'offline': sys.exit("ERROR: HTTPSConnectionPool(host='management.azure.com', port=443): " + SECRET)
        out({'properties': {'rows': [], 'columns': [{'name': 'PreTaxCost', 'type': 'Number'}, {'name': 'Currency', 'type': 'String'}]}})
    if args[:3] == ['rest', '--method', 'post'] and arm.endswith('/forecast'):
        sys.stdin.read()
        if os.environ.get('NO_COST') == 'new': sys.exit('ERROR: Not Found({"error":{"code":"SubscriptionNotFound"}})')
        if os.environ.get('NO_COST') == 'actual':
            out({'properties': {'rows': [[10, 'Actual'], [5, 'Actual']], 'columns': [{'name': 'Cost', 'type': 'Number'}, {'name': 'CostStatus', 'type': 'String'}]}})
        if os.environ.get('NO_COST') == 'refused': sys.exit('ERROR: Forbidden({"error":{"code":"RBACAccessDenied","message":"' + SECRET + '"}})')
        if os.environ.get('NO_COST') == 'offline': sys.exit("ERROR: HTTPSConnectionPool(host='management.azure.com', port=443): " + SECRET)
        # Too little cost history. `az rest` prints the reason and then the body of the answer.
        if os.environ.get('NO_COST') == 'error': sys.exit('ERROR: Failed Dependency({"error":{"code":"FailedDependency"}})')
        if os.environ.get('NO_COST'): out(b'', raw=True)  # HTTP 204
        out({'properties': {'rows': [[10]], 'columns': [{'name': 'Cost', 'type': 'Number'}]}})
if exe == 'terraform':
    command_args = args[1:]
    if os.environ.get('TF_LOCKED') and command_args[0] == os.environ['TF_LOCKED']:
        # The words of Terraform 1.17.2 (backend/remote-state/azure/client.go and states/statemgr/locker.go), with its frame and
        # its colors, which it also writes to a pipe (command/format/diagnostic.go).
        print(SECRET + '\n' + '\n'.join('\x1b[31m│\x1b[0m \x1b[0m' + line for line in (
            '\x1b[1m\x1b[31mError: \x1b[0m\x1b[0m\x1b[1mError acquiring the state lock\x1b[0m', '', 'Error message: state blob is', 'already locked\x1b[0m', 'Lock Info:',
            '  ID:        00000000-0000-0000-0000-000000000000', '  Path:      tfstate/trust.tfstate', '  Who:       person@device')), file=sys.stderr)
        sys.exit(1)
    if os.environ.get('TF_SIGNAL') and command_args[0] == 'apply':
        # The real one ends in order at the first SIGINT, and at once at a second one.
        def stop(_signal, _frame):
            with LOG.open('a') as log: log.write('TF_STOPPED\n')
            (Path(args[0].split('=', 1)[1]) / 'errored.tfstate').write_text('{}')
            sys.exit(1)
        signal.signal(signal.SIGINT, stop)
        os.kill(os.getppid(), signal.SIGINT)
        os.kill(os.getppid(), signal.SIGINT)
        signal.pause()
    directory = args[0].split('=', 1)[1]
    root = Path(directory)
    rendered = {'directory': directory, 'host_prevent_destroy': (root.parents[1] / 'modules/host/main.tf').read_text().count('prevent_destroy = true')}
    for name in ('workload-subscriptions.tf.json', 'composition_override.tf.json'):
        if (root / name).exists(): rendered[name] = json.loads((root / name).read_text())
    with LOG.open('a') as log: log.write('TF_RENDER ' + json.dumps(rendered) + '\n')
    if command_args[0] == 'init':
        config = sys.stdin.read()
        backend = dict(re.findall(r'(\w+) = "([^"]+)"', config))
        # A host backend names the subscription of its target, but its state is in the vault subscription.
        owner = VAULT_SUB if backend['storage_account_name'] == 'examplestate' else backend['subscription_id']
        if not any(r['roleDefinitionName'] == 'Storage Blob Data Contributor' and r['scope'].startswith('/subscriptions/' + owner + '/') for r in state['assignments']): sys.exit(92)
        backend_key = backend['storage_account_name'] + '/' + backend['key']
        previous = state.setdefault('initialized', {}).get(directory)
        states = state.setdefault('backend_states', {})
        if '-migrate-state' in command_args:
            state['migrated'] = True
            if not previous: sys.exit(95)
            states[backend_key] = states.get(previous, {'lineage': 'fixture-lineage', 'serial': 9, 'resources': []})
        elif backend_key not in states:
            states[backend_key] = {'lineage': 'initialized-empty-lineage', 'serial': 0, 'resources': [], 'outputs': {}} if backend['storage_account_name'] == 'destinationstate' else {'lineage': 'fixture-lineage', 'serial': 9, 'resources': []}
        state['initialized'][directory] = backend_key
        with LOG.open('a') as log: log.write('TF_BACKEND ' + json.dumps(config) + '\n')
        out(b'', raw=True)
    if command_args[0] in ('apply', 'plan', 'destroy'):
        varfile = Path(next(a.split('=', 1)[1] for a in command_args if a.startswith('-var-file=')))
        if varfile.suffix != '.json' or varfile.stat().st_mode & 0o777 != 0o600: sys.exit(94)
        values = json.loads(varfile.read_bytes())
        with LOG.open('a') as log: log.write('TF_VARS ' + json.dumps(values) + '\n')
        state['tfvars'] = values
        if command_args[0] == 'apply': state['applies'] = state.get('applies', 0) + 1
        state.setdefault('tfvars_by_stack', {})[Path(args[0].split('=', 1)[1]).name] = values
        if '-target=module.host.module.workload_rg[0]' in command_args: state['host_rg'] = True
        if command_args[0] == 'plan' and os.environ.get('TF_DRIFT'): sys.exit(2)
        if (command_args[0] == 'apply' and values.get('backup_writers_enabled') is False and state.get('writer_grants')
                and not any(a.startswith('-target=') for a in command_args)):
            # The barrier apply deletes the ops/mint writer assignments on the backup account and its backups
            # container; Azure rejects that beneath the account's CanNotDelete lock (ScopeLocked).
            locks = state.get('storage_locks', {}).get(VAULT_SUB)
            if locks is None or any('/storageAccounts/examplebackups/' in lock['id'] for lock in locks): sys.exit(96)
            state['writer_grants'] = False
        if command_args[0] == 'destroy':
            # Azure rejects RBAC deletion beneath an account deletion lock.
            if any(state.get('storage_locks', {}).values()): sys.exit(96)
            state['revoked'] = True
        out(b'', raw=True)
    if command_args[0] == 'output':
        if command_args[-1] == 'deallocator_role_id': out('/subscriptions/' + TARGET_SUB + '/providers/Microsoft.Authorization/roleDefinitions/' + DEALLOCATOR_ROLE)
        vals = state['tfvars']
        claims = json.loads((HOME / 'config/receipts/oidc.json').read_text())['claims']
        out({'federations': {i: {k: {'name': 'github-' + k, 'subject': 'wrong' if os.environ.get('BAD_FEDERATION') else c['sub'], 'issuer': 'https://token.actions.githubusercontent.com', 'audience': ['api://AzureADTokenExchange']} for k, c in entries.items()} for i, entries in claims.items()},
             'target': {}, 'vault': {}, 'twins': []})
    if command_args[:1] == ['state'] and directory not in state.get('initialized', {}): sys.exit(93)
    if command_args[:2] == ['state', 'pull']:
        changed = os.environ.get('BAD_STATE') and state.get('migrated')
        state['pulled'] = True
        result = dict(state['backend_states'][state['initialized'][directory]])
        if changed: result['resources'] = [{'type': 'unexpected'}]
        out(result)
    if command_args[:2] == ['show', '-json']:
        roles = [{'address': f'module.trust.azurerm_role_assignment.operator["{name}"]', 'type': 'azurerm_role_assignment',
                  'values': {'scope': f'/subscriptions/{VAULT_SUB}/resourceGroups/rg-example-vault/providers/Microsoft.Storage/storageAccounts/example{name}/blobServices/default/containers/{name}'}}
                 for name in ('state', 'backups', 'staging')]
        for r in roles:
            r['values']['id'] = r['values']['scope'] + '/providers/Microsoft.Authorization/roleAssignments/' + str(uuid.uuid5(uuid.NAMESPACE_DNS, r['address']))
        roles[0]['values']['id'] += '|tenant-placeholder'
        out({'values': {'root_module': {'child_modules': [{'resources': roles}]}}})
    if command_args[:2] == ['state', 'list']:
        out('' if state.get('revoked') else 'module.trust.module.identities["ops"].azurerm_federated_identity_credential.this["github"]\nmodule.trust.azurerm_role_assignment.operator["state"]\nmodule.trust.azurerm_role_assignment.operator["backups"]\nmodule.trust.azurerm_role_assignment.operator["staging"]\nmodule.trust.azurerm_resource_group.vault\n', raw=True)
if exe == 'curl':
    config = sys.stdin.read()
    url = re.search(r'url = "(.*?)"', config)[1]
    method = re.search(r'request = "(.*?)"', config)[1]
    data_match = re.search(r'data-binary = "@(.*?)"', config)
    value = None
    if data_match:
        value = Path(data_match[1]).read_bytes()
    with LOG.open('a') as log:
        log.write('HTTP ' + method + ' ' + url + '\n')
    failure('HTTP ' + method + ' ' + url)
    if url == 'https://graph.microsoft.com/v1.0/me': out({'id': 'operator-placeholder'})
    if '--include' in args and state.get('source_account', 'sourcebackups') in url:
        rows = ''.join(f"<Blob><Name>{item['name']}</Name><VersionId>{item['versionId']}</VersionId><Properties>" + ('' if os.environ.get('NO_SOURCE_WORM') else
                       f"<ImmutabilityPolicyMode>unlocked</ImmutabilityPolicyMode><ImmutabilityPolicyUntilDate>{os.environ.get('SOURCE_WORM_EXPIRY', 'Thu, 01 Jan 2099 00:00:00 GMT')}</ImmutabilityPolicyUntilDate>")
                       + '</Properties></Blob>' for item in source_objects())
        out(f'HTTP/1.1 200 OK\r\n\r\n<EnumerationResults><Blobs>{rows}</Blobs><NextMarker/></EnumerationResults>'.encode(), raw=True)
    if '--include' in args:
        if method == 'PUT':
            if 'x-ms-immutability-policy-until-date: Thu, 01 Jan 2099 00:00:00 GMT' not in config: sys.exit(98)
            state['pilot_locked'] = True
            out(b'HTTP/1.1 200 OK\r\nx-ms-immutability-policy-mode: Locked\r\nx-ms-immutability-policy-until-date: Thu, 01 Jan 2099 00:00:00 GMT\r\n\r\n', raw=True)
        mode = 'Locked' if state.get('pilot_locked') and not os.environ.get('PILOT_STUCK') else 'Unlocked'
        xml = f'<EnumerationResults><Blobs><Blob><Name>backups/pilot.age</Name><VersionId>pilot-version</VersionId><Properties><ImmutabilityPolicyMode>{mode}</ImmutabilityPolicyMode><ImmutabilityPolicyUntilDate>2099-01-01T00:00:00Z</ImmutabilityPolicyUntilDate></Properties></Blob></Blobs><NextMarker/></EnumerationResults>'
        out(b'HTTP/1.1 200 OK\r\n\r\n' + xml.encode(), raw=True)
    if 'api.tailscale.com' in url:
        if '--write-out' in args: out('200' if os.environ.get('BAD_REVOKE') else '401', raw=True)
        if url.endswith('/settings'):
            if os.environ.get('SIGNAL_TS'):
                os.kill(os.getppid(), signal.SIGHUP)
            out({'httpsEnabled': not bool(os.environ.get('NO_HTTPS'))})
        if url.endswith('/dns/preferences'): out({'magicDNS': not bool(os.environ.get('NO_DNS'))})
        if method == 'POST':
            request = json.loads(value)
            with LOG.open('a') as log: log.write('TS_BODY ' + json.dumps(request) + '\n')
            key = 'federation' + uuid.uuid4().hex
            state['federations'][key] = dict(tailscale_credential(request), id=key, audience='fixture-audience')
            out(state['federations'][key])
        if method == 'DELETE':
            key = url.rsplit('/', 1)[1]
            if key in state['federations']: del state['federations'][key]
            else: state['token_revoked'] = True
            out({})
        if url.endswith('/keys'): out({'keys': [{'id': key} for key in state['federations']]})
        key = url.rsplit('/', 1)[1]
        out(state['federations'][key])
    if method == 'PUT':
        # Ciphertext only, never private material or decrypted archives.
        if value in (SECRET.encode(), b'archive-plaintext'): sys.exit(90)
        state['blob_copies'][url] = base64.b64encode(value).decode(); out(b'', raw=True)
    result = base64.b64decode(state['blob_copies'][url]) if url in state['blob_copies'] else b'fixture-ciphertext'
    if os.environ.get('BAD_HASH') and 'destinationbackups' in url: result = b'corrupted'
    out(result, raw=True)
print('UNIMPLEMENTED FAKE: ' + command, file=sys.stderr)
sys.exit(99)

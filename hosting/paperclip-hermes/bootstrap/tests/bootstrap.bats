#!/usr/bin/env bats
# Bats runs each test in its own subshell; exports are intentionally isolated.
# shellcheck disable=SC2030,SC2031

setup() {
  export WP6_CALLER_TOOLS="$BATS_TEST_DIRNAME/../../tools"
  export SF_INSTANCE_DIR="$BATS_TEST_TMPDIR/private"
  export FAKE_DB="$BATS_TEST_TMPDIR/cloud.json" CALLS="$BATS_TEST_TMPDIR/calls"
  # The clock shim runs under the interpreter the environment selected (a venv included).
  local selected_python
  selected_python=$(command -v python3)
  export PATH="$BATS_TEST_TMPDIR/bin:$PATH"
  bootstrap="$BATS_TEST_DIRNAME/../sf-bootstrap.sh"
  helper="$BATS_TEST_DIRNAME/../sf"
  mkdir -p "$BATS_TEST_TMPDIR/bin"
  for tool in az gh terraform tailscale curl age age-keygen escrow key-reader; do
    ln -s "$BATS_TEST_DIRNAME/fixture.py" "$BATS_TEST_TMPDIR/bin/$tool"
  done
  # shellcheck disable=SC2016 # "$@" belongs to the generated wrapper.
  printf '#!/usr/bin/env bash\nexec %q %q "$@"\n' "$selected_python" "$BATS_TEST_DIRNAME/python-clock.py" \
    > "$BATS_TEST_TMPDIR/bin/python3"
  chmod +x "$BATS_TEST_TMPDIR/bin/python3"
  export VAULT_SUB TARGET_SUB
  VAULT_SUB=$(python3 -c "import uuid; print(uuid.uuid5(uuid.NAMESPACE_DNS, 'vault.example.test'))")
  TARGET_SUB=$(python3 -c "import uuid; print(uuid.uuid5(uuid.NAMESPACE_DNS, 'target.example.test'))")
  python3 "$BATS_TEST_DIRNAME/fixture.py" init
  touch "$CALLS"
  # Capture fake CLI controls out of band; production children receive an allowlist.
  eval "$(declare -f run | sed '1s/run /bats_run /')"
  # shellcheck disable=SC2317 # Bats invokes this harness wrapper indirectly.
  run() {
    python3 - <<'PYENV'
import json, os
from pathlib import Path
(Path(os.environ['BATS_TEST_TMPDIR']) / 'bin/fixture-environment.json').write_text(json.dumps(dict(os.environ)))
PYENV
    bats_run "$@"
  }
}

boot_options=(--attempts 1 --retry-delay 0)
boot() { bash "$bootstrap" "$@" "${boot_options[@]}"; }
trust() { boot trust --target primary --vault-subscription "$VAULT_SUB" --subscription "$TARGET_SUB" --resource-group rg-example --location example-region "$@"; }
init() { reviewed_boot init --org sample --instance-repo instance --reviewer first --probe-run 1 "$@"; }
# init refuses without a published release (PR13); the fixture tags 'a'*40 as v1.0.0.
released_init() { init --release-sha "$(printf 'a%.0s' {1..40})" "$@"; }
# Simulate the operator's CODEOWNER-approved merge; bootstrap itself never merges.
merge_bootstrap_pr() {
  python3 - <<'PYMERGE'
import json, os
from pathlib import Path
p = Path(os.environ['FAKE_DB']); cloud = json.loads(p.read_text())
pr = cloud['pulls'][-1]
cloud['files'] = cloud['branches'][pr['head']]
cloud['pulls'].pop()
p.write_text(json.dumps(cloud))
PYMERGE
}
reviewed_boot() {
  local result code attempt
  for ((attempt=0; attempt<3; attempt++)); do
    if result=$(boot "$@" 2>&1); then
      printf '%s\n' "$result"
      return 0
    else
      code=$?
      printf '%s\n' "$result"
    fi
    if [[ "$result" != *'Merge bootstrap pull request'* ]]; then return "$code"; fi
    merge_bootstrap_pr
  done
  return 1
}
assert_clean() {
  python3 - <<'PY'
import json, os
from pathlib import Path
assert json.loads(Path(os.environ['FAKE_DB']).read_text())['assignments'] == []
p = Path(os.environ['SF_INSTANCE_DIR']) / 'assignments.json'
assert not p.exists() or json.loads(p.read_text()) == []
PY
}
refute_match() {
  if grep -E "$@"; then return 1; else [ "$?" -eq 1 ]; fi
}
# A first init: no source_repo recorded yet, so init records the --source-repo it is given.
# Rulesets tests also start here, so their --source-repo flag does not differ from a recorded source.
forget_source() {
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'bootstrap.json'; v=json.loads(p.read_text()); v.pop('source_repo', None); p.write_text(json.dumps(v))
PY
}
assert_no_secrets() {
  [[ "$output" != *'fixture-private-material'* ]]
  refute_match -rl --exclude-dir=bin 'fixture-private-material|archive-plaintext|tskey-api-fixture-secret' "$BATS_TEST_TMPDIR"
}

@test 'dry-run is default: no writes, secret generation, grants or Terraform apply' {
  run trust
  [ "$status" -eq 0 ]
  [[ "$output" == *'APPLY terraform'* ]]
  refute_match 'assignment create|terraform .* apply' "$CALLS"
  assert_clean
}

@test 'init refuses Free Pro Team and unknown capability without changing settings' {
  for plan in free pro team unknown; do
    export PLAN="$plan"
    run init --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'Enterprise required'* ]]
  done
  refute_match 'GH_BODY' "$CALLS"
}

@test 'init reports only the wrong org Actions setting' {
  export BAD_ACTIONS=1
  run init --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'allowed_actions'* ]]
  refute_match 'GH_BODY' "$CALLS"
}

@test 'init names the missing admin:org scope instead of the wrong plan or a hidden error' {
  export GH_SCOPES=workflow
  run released_init
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: GitHub did not show the plan of the organization: '*'--scopes admin:org'* ]]
  [[ "$output" != *'Enterprise required'* ]]
  unset GH_SCOPES
  json_edit "$FAKE_DB" "d['forbidden']=['orgs/sample/actions/permissions']"
  run released_init
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: GitHub did not show the Actions policy of the organization: '*'--scopes admin:org'* ]]
  refute_match 'GH_BODY' "$CALLS"
}

@test 'init reads every page of the organization repositories' {
  json_edit "$FAKE_DB" "d['org_repos']=[{'name': f'other-{i}'} for i in range(200)]+[{'name': 'instance'}]; d['enabled_repos']=[{'id': 100+i} for i in range(100)]+[{'id': 8}]"
  run released_init --apply
  [ "$status" -eq 0 ]
  refute_match -- '--method POST orgs/sample/repos' "$CALLS"
  json_edit "$FAKE_DB" "d['enabled_repos'].pop()"
  run released_init --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Change org Actions selected repositories to enable this instance'* ]]
}

@test 'single reviewer disables self-review prevention and Enterprise waits at both gates' {
  run released_init --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'Reviewer gates verified'* ]]
  grep -E '"prevent_self_review": false' "$CALLS"
  assert_no_secrets
}

@test 'two distinct reviewers enable self-review prevention' {
  run reviewed_boot init --org sample --instance-repo instance --reviewer first,second --probe-run 1 --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 0 ]
  grep -E '"prevent_self_review": true' "$CALLS"
}

@test 'init refuses failed protection readback and a probe that does not wait' {
  export BAD_GATE=1
  run released_init --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'readback mismatch'* ]]
  unset BAD_GATE
  export NO_WAIT=1
  run released_init --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'did not wait'* ]]
}

@test 'environment-scoped probe collects real sub and workflow claims' {
  run boot oidc-probe --probe-run 1 --apply
  [ "$status" -eq 0 ]
  run boot --print-subject
  [ "$status" -eq 0 ]
  [[ "$output" == *'repo:sample@7/instance@8:environment:production:job_workflow_ref:'* ]]
  [[ "$output" != *'repo:sample/instance:environment'* ]]
}

@test 'probe refuses wrong sub workflow nonce and issuer and never federates' {
  for claim in sub job_workflow_ref nonce iss aud environment; do
    export BAD_CLAIM="$claim"
    run boot oidc-probe --probe-run 1 --apply
    [ "$status" -eq 1 ]
  done
  refute_match 'terraform|federated-identity' "$CALLS"
}

@test 'trust refuses changed subject template and unprobed workflow SHA' {
  export BAD_TEMPLATE=1
  run trust --apply
  [ "$status" -eq 1 ]
  unset BAD_TEMPLATE
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'config/instance.tfvars.json'
x=json.loads(p.read_text());x['workflow_refs']['deploy']['bootstrap']+='bad';p.write_text(json.dumps(x))
PY
  run trust --apply
  [ "$status" -eq 1 ]
  refute_match 'assignment create' "$CALLS"
}

@test 'trust refuses non-Owner and service principal operator sessions' {
  export NO_OWNER=1
  run trust --apply
  [ "$status" -eq 1 ]
  unset NO_OWNER
  export APP_LOGIN=1
  run trust --apply
  [ "$status" -eq 1 ]
  refute_match 'assignment create' "$CALLS"
}

@test 'trust refuses a resource group name that the host workflows refuse, before any change' {
  local name
  for name in 'rg-(example)' 'rg-example.' "$(printf 'r%.0s' {1..91})"; do
    : > "$CALLS"
    run boot trust --target primary --vault-subscription "$VAULT_SUB" --subscription "$TARGET_SUB" --resource-group "$name" --location example-region --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'Invalid --resource-group'*'no parentheses'* ]]
    refute_match 'assignment create|^terraform ' "$CALLS"
  done
}

@test 'spending-limited same-subscription vault requires explicit risk acceptance' {
  export SPENDING=On
  python3 - <<'PYCODE'
import json,os
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'config/instance.tfvars.json'
v=json.loads(p.read_text()); v.pop('targets'); v.pop('role_home_target'); p.write_text(json.dumps(v))
PYCODE
  run boot trust --target primary --vault-subscription "$VAULT_SUB" --subscription "$VAULT_SUB" --resource-group rg-example --location example-region --vault-mode same-subscription
  [ "$status" -eq 1 ]
  [[ "$output" == *'--accept-vault-risk required'* ]]
  run boot trust --target primary --vault-subscription "$VAULT_SUB" --subscription "$VAULT_SUB" --resource-group rg-example --location example-region --vault-mode same-subscription --accept-vault-risk
  [ "$status" -eq 0 ]
  # Without a spending limit the mode needs no accepted risk; an absent value still refuses.
  export SPENDING=Off
  run boot trust --target primary --vault-subscription "$VAULT_SUB" --subscription "$VAULT_SUB" --resource-group rg-example --location example-region --vault-mode same-subscription
  [ "$status" -eq 0 ]
  # The value that `settings` writes in the file does the same as the option.
  json_edit "$SF_INSTANCE_DIR/config/instance.tfvars.json" "d['vault_mode']='same-subscription'"
  run boot trust --target primary --vault-subscription "$VAULT_SUB" --subscription "$VAULT_SUB" --resource-group rg-example --location example-region
  [ "$status" -eq 0 ]
  export SPENDING=
  run boot trust --target primary --vault-subscription "$VAULT_SUB" --subscription "$VAULT_SUB" --resource-group rg-example --location example-region --vault-mode same-subscription
  [ "$status" -eq 1 ]
  [[ "$output" == *'--accept-vault-risk required'* ]]
}

@test 'trust dry run and apply work in a vault subscription without the vault group' {
  export VAULT_GROUP_MISSING=1 STATE_MISSING=1
  run trust
  [ "$status" -eq 0 ]
  [[ "$output" == *'APPLY az group create'*'APPLY az storage account create'* ]]
  refute_match '^az storage account list' "$CALLS"
  run trust --apply
  [ "$status" -eq 0 ]
  grep -E '^az storage account list' "$CALLS"
  assert_clean
}

@test 'trust repairs a state account that lost its OAuth default to an interruption' {
  export STATE_MISSING=1 FAIL='rest --method patch'
  run trust --apply
  [ "$status" -eq 1 ]
  refute_match '^terraform ' "$CALLS"
  unset FAIL STATE_MISSING
  run trust --apply
  [ "$status" -eq 0 ]
  assert_clean
}

@test 'trust says how to go on when the target subscription has no cost forecast yet' {
  local answer
  for answer in error empty new actual; do
    export NO_COST="$answer"
    run trust
    [ "$status" -eq 1 ]
    [[ "$output" == *'Azure gave no forecast'*'The rest of this dry run is complete'* ]]
    run trust --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'Azure gave no forecast'*'configuration files are ready'* ]]
    [ -f "$SF_INSTANCE_DIR/config/targets/primary.json" ]
    assert_clean
  done
}

@test 'trust does not call a refused forecast request normal' {
  export NO_COST=refused
  run trust
  [ "$status" -eq 1 ]
  [[ "$output" == *'Azure refused the forecast request (403, RBACAccessDenied). This is not'* ]]
  [[ "$output" != *'Azure gave no forecast'* && "$output" != *private-material* && "$output" != *'"error"'* ]]
  NO_COST=offline run trust
  [ "$status" -eq 1 ]
  [[ "$output" == *'Azure refused the forecast request (no error code). This is not'* && "$output" != *private-material* && "$output" != *HTTPSConnectionPool* ]]
}

@test 'trust asks a busy Azure for the forecast again, and says so when it stays busy' {
  local args=(trust --target primary --vault-subscription "$VAULT_SUB" --subscription "$TARGET_SUB" --resource-group rg-example --location example-region)
  COST_BUSY=99 run bash "$bootstrap" "${args[@]}" --retry-delay 0
  [ "$status" -eq 1 ]
  [[ "$output" == *'WAITING: Azure is busy'*'cost headroom: Azure is busy. Wait a few minutes and run the same command again'* ]]
  [[ "$output" != *'Azure refused the forecast request'* && "$output" != *'Azure gave no forecast'* ]]
  json_edit "$FAKE_DB" "d.pop('cost_busy')"
  COST_BUSY=1 run bash "$bootstrap" "${args[@]}" --retry-delay 0
  [ "$status" -eq 0 ]
  [[ "$output" == *'WAITING: Azure is busy'* ]]
}

@test 'trust waits more than ten minutes for a new data role and stops at an interrupt' {
  local args=(trust --target primary --vault-subscription "$VAULT_SUB" --subscription "$TARGET_SUB" --resource-group rg-example --location example-region --apply)
  python3 - "$BATS_TEST_DIRNAME/../bootstrap.py" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location('bootstrap_waits', sys.argv[1])
module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
for attempts, delay in (module.ROLE_WAIT, module.FEATURE_WAIT): assert (attempts - 1) * delay > 600
PY
  export ROLE_LAG=40
  run bash "$bootstrap" "${args[@]}" --retry-delay 0
  [ "$status" -eq 0 ]
  [ "$(grep -c 'WAITING for the new Azure role' <<< "$output")" -eq 1 ]
  assert_clean
  ROLE_LAG=99 run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: A new Azure role does not work yet'* ]]
  assert_clean
  : > "$CALLS"
  ROLE_LAG=999 SIGNAL_ROLE=1 run bash "$bootstrap" "${args[@]}" --retry-delay 0
  [ "$status" -eq 1 ]
  [[ "$output" == *'Interrupted by signal'* ]]
  [ "$(grep -c '^az storage blob list' "$CALLS")" -eq 1 ]
  assert_clean
}

@test 'the operator is looked up in the tenant of each subscription' {
  run trust --apply
  [ "$status" -eq 0 ]
  local subscription
  for subscription in "$VAULT_SUB" "$TARGET_SUB"; do
    grep -E "^az account get-access-token --subscription $subscription --resource https://graph.microsoft.com/" "$CALLS"
    grep -E "^az role assignment list --assignee-object-id operator-placeholder --scope /subscriptions/$subscription --include-inherited --subscription $subscription" "$CALLS"
  done
}

@test 'trust applies WP4 variables, verifies no drift and removes temporary roles' {
  run trust --apply
  [ "$status" -eq 0 ]
  grep -E '"rg_managed_by": "trust"' "$CALLS"
  grep -E 'Storage Blob Data Contributor.*resourceGroups/rg-example-vault' "$CALLS"
  grep -E 'Key Vault Secrets Officer' "$CALLS"
  grep -E 'plan -input=false -detailed-exitcode' "$CALLS"
  assert_clean
  assert_no_secrets
  run trust --apply
  [ "$status" -eq 0 ]
  refute_match 'storage account create' "$CALLS"
  assert_clean
}

@test 'trust writes the tailnet and host backends once and never changes an existing one' {
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'bootstrap.json';c=json.loads(p.read_text());c.pop('backends',None);p.write_text(json.dumps(c))
PY
  run trust --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']);p=home/'bootstrap.json';c=json.loads(p.read_text());b=c['backends']
v=json.loads((home/'config/instance.tfvars.json').read_text())
assert set(b)=={'trust','tailnet','host-primary'}, sorted(b)
assert b['tailnet']==dict(b['trust'],key='tailnet.tfstate')
sub=v['targets']['primary']['subscription_resource_id'].split('/')[2]
assert b['host-primary']==dict(b['trust'],key='host-primary.tfstate',subscription_id=sub,tenant_id=v['target_tenant_id'])
b['tailnet']['key']='custom.tfstate';b['host-primary']['key']='older.tfstate';p.write_text(json.dumps(c))
PY
  run trust --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os
from pathlib import Path
b=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'bootstrap.json').read_text())['backends']
assert (b['tailnet']['key'],b['host-primary']['key'])==('custom.tfstate','older.tfstate')
PY
}

@test 'trust creates the missing tailnet and host states while it still has the data role' {
  state_keys() {
    python3 - <<'PY'
import json,os,re
from pathlib import Path
lines=Path(os.environ['CALLS']).read_text().splitlines()
start=next(i for i,l in enumerate(lines) if ' plan -input=false -detailed-exitcode' in l)
end=next(i for i,l in enumerate(lines) if l.startswith('az role assignment delete'))
print(*[re.search(r'\bkey = "([^"]+)"', json.loads(l[len('TF_BACKEND '):]))[1] for l in lines[start:end] if l.startswith('TF_BACKEND ')])
PY
  }
  vault_edit "c = load('bootstrap.json'); c.pop('backends', None); save('bootstrap.json', c)"
  run trust --apply
  [ "$status" -eq 0 ]
  [ "$(state_keys)" = 'tailnet.tfstate host-primary.tfstate' ]
  assert_clean
  # After a vault move a backend can be in another account, where this run has no role.
  vault_edit "c = load('bootstrap.json'); c['backends']['tailnet']['storage_account_name'] = 'destinationstate'; save('bootstrap.json', c)"
  : > "$CALLS"
  run trust --apply
  [ "$status" -eq 0 ]
  [ "$(state_keys)" = 'host-primary.tfstate' ]
}

@test 'trust refuses a name that is taken in Azure before it creates anything' {
  export VAULT_GROUP_MISSING=1 STATE_MISSING=1
  NAMES_TAKEN='examplestate examplebackups examplestaging kv-example' run trust
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: Azure cannot give you the name examplestate and the name examplebackups and the name examplestaging and the name kv-example: it is already taken'* ]]
  NAMES_TAKEN=kv-example run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: Azure cannot give you the name kv-example: it is already taken'* ]]
  # A deleted vault of this subscription in another region blocks the name too: the provider cannot recover it there.
  NAMES_TAKEN=kv-example OWN_VAULT=deletedVaults OWN_VAULT_REGION=other-region run trust
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: Azure cannot give you the name kv-example: it is already taken'* ]]
  refute_match 'group create|storage account create|assignment create|^terraform ' "$CALLS"
}

@test 'trust accepts a region with a paired region and refuses one without it before any change' {
  run trust
  [ "$status" -eq 0 ]
  grep -E "/subscriptions/$VAULT_SUB/locations[?]" "$CALLS"
  : > "$CALLS"
  local mode
  for mode in '' --apply; do
    NO_PAIR=1 run trust ${mode:+"$mode"}
    [ "$status" -eq 1 ]
    [[ "$output" == *'REFUSED: The region example-region has no paired region'*'location in config/instance.tfvars.json'* ]]
  done
  python3 - <<'PYCODE'
import json,os
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'config/instance.tfvars.json'
v=json.loads(p.read_text()); v['location']='example-regoin'; p.write_text(json.dumps(v))
PYCODE
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: Azure does not list the region example-regoin'* ]]
  refute_match '(provider|feature) register|(group|account|assignment) create|^terraform ' "$CALLS"
}

@test 'trust says that Azure gave no list of regions and does not guess' {
  FAIL=/locations run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: Azure did not give its list of regions'* ]]
  local answer
  for answer in '{}' '[]' '{"value": []}' '{"value": [{}]}'; do
    REGIONS="$answer" run trust --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'REFUSED: Azure did not give its list of regions'* ]]
    [[ "$output" != *'has no paired region'* ]]
  done
  refute_match '(provider|feature) register|(group|account|assignment) create|^terraform ' "$CALLS"
}

@test 'trust accepts its own names and checks none before the providers are registered' {
  NAMES_TAKEN='examplestate kv-example' OWN_VAULT=vaults run trust
  [ "$status" -eq 0 ]
  refute_match 'checkNameAvailability.*(examplestate|kv-example)' "$CALLS"
  # The azurerm provider recovers the deleted vault of this subscription.
  NAMES_TAKEN=kv-example OWN_VAULT=deletedVaults run trust
  [ "$status" -eq 0 ]
  : > "$CALLS"
  NAMES_TAKEN=kv-example PROVIDER_STUCK=1 run trust
  [ "$status" -eq 0 ]
  [[ "$output" == *'DRY-RUN: register the providers, then refuse if'* ]]
  refute_match checkNameAvailability "$CALLS"
}

@test 'an interrupted Terraform ends in order and its unsaved state is kept' {
  TF_SIGNAL=1 run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'INTERRUPTED: Terraform saves its state and releases the lock now'* ]]
  [ "$(grep -c '^TF_STOPPED' "$CALLS")" -eq 1 ]
  [[ "$output" == *'could not save the state of the trust stack'*'/recovery/trust-'*'Do not delete, share or commit it: stop and report'* ]]
  assert_clean
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'holds an errored.tfstate file'*'Do not delete, share or commit it'* ]]
}

@test 'a locked Terraform state is named without other output of Terraform' {
  local command
  for command in init apply; do
    TF_LOCKED="$command" run trust --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'REFUSED: The Terraform state tfstate/trust.tfstate is locked (lock ID 00000000-0000-0000-0000-000000000000)'*'step A8 says how to remove the lock'* ]]
    [[ "$output" != *'person@device'* ]]
    assert_no_secrets
    assert_clean
  done
}

@test 'a mistake in a file edited by hand is named with its file and place' {
  local file
  printf '{}\n' > "$SF_INSTANCE_DIR/cost-query.json"
  for file in config/instance.tfvars.json cost-query.json; do
    cp "$SF_INSTANCE_DIR/$file" "$BATS_TEST_TMPDIR/good.json"
    printf '{\n  "a": 1,\n}\n' > "$SF_INSTANCE_DIR/$file"
    run trust
    [ "$status" -eq 1 ]
    [[ "$output" == *"REFUSED: $file is not valid JSON: line "* ]]
    printf '{"workflow_refs": {"plan": 1}, "workflow_refs": {}}\n' > "$SF_INSTANCE_DIR/$file"
    run trust
    [ "$status" -eq 1 ]
    [[ "$output" == *"REFUSED: $file has the key \"workflow_refs\" twice"* ]]
    cp "$BATS_TEST_TMPDIR/good.json" "$SF_INSTANCE_DIR/$file"
  done
}

@test 'trust passes the hosts deallocator roles to the deploy condition and records them' {
  # Review 4830368629: after a vault move the destination deploy identity must delete or recreate a host's guardrail
  # assignment that uses the source trust's deallocator role.
  vault_edit "save('config/host-primary.tfvars.json', {'deallocator_role_id': '/subscriptions/' + os.environ['TARGET_SUB'] + '/providers/Microsoft.Authorization/roleDefinitions/' + g(50)})"
  run trust --apply
  [ "$status" -eq 0 ]
  grep -E "az role definition list --name $(python3 -c 'import uuid; print(uuid.UUID(int=50))') --scope /subscriptions/$TARGET_SUB" "$CALLS"
  vault_assert "
import uuid
g = lambda n: str(uuid.UUID(int=n))
role = '/subscriptions/' + os.environ['TARGET_SUB'] + '/providers/Microsoft.Authorization/roleDefinitions/' + g(50)
own = '/subscriptions/' + os.environ['TARGET_SUB'] + '/providers/Microsoft.Authorization/roleDefinitions/' + str(uuid.uuid5(uuid.NAMESPACE_DNS, 'deallocator.example.test'))
sent = [json.loads(line[8:]) for line in open(os.environ['CALLS']) if line.startswith('TF_VARS ')]
assert sent and all(values['host_deallocator_role_ids'] == [role] for values in sent), sent
assert load('config/instance.tfvars.json')['host_deallocator_role_ids'] == [role]
# The switch and old-trust-destroy read this trust's accepted roles from the receipt (keyed by its state account).
receipt = load('config/receipts/trust-deallocator-roles.json')
assert [id.count('/roleAssignments/') + id.count('|') for id in receipt['examplestate'].pop('role_assignment_ids')] == [1, 1, 1]
assert receipt == {'examplestate': {'vault_subscription_id': os.environ['VAULT_SUB'],
       'deallocator_role_id': own, 'accepted_role_ids': sorted([own, role])}}"
  vault_edit "save('config/host-primary.tfvars.json', {'deallocator_role_id': 'fixture'})"
  run trust --apply
  [ "$status" -eq 0 ]
  vault_assert "assert 'host_deallocator_role_ids' not in load('config/instance.tfvars.json')
assert len(load('config/receipts/trust-deallocator-roles.json')['examplestate']['accepted_role_ids']) == 1"
}

@test 'trust skips a decommissioned host whose deallocator role is deleted' {
  # Review: after old-trust-destroy deletes the source role, a decommissioned host's input still names it; the switch
  # and the old-trust gate skip decommissioned targets, so trust must too, or every later trust apply refuses.
  vault_edit "
v = load('config/instance.tfvars.json'); v['targets']['second'] = dict(v['targets']['primary']); save('config/instance.tfvars.json', v)
save('config/targets/second.json', {'status': 'active'})
cloud['role_definitions'] = {g(70): []}
save('config/host-second.tfvars.json', {'deallocator_role_id': '/subscriptions/' + os.environ['TARGET_SUB'] + '/providers/Microsoft.Authorization/roleDefinitions/' + g(70)})"
  run trust --apply
  [ "$status" -ne 0 ]
  [[ "$output" == *'is not an SF VM Deallocator custom role; refusing to let deploy assign it'* ]]
  vault_edit "save('config/targets/second.json', {'status': 'decommissioned'})"
  : > "$CALLS"
  run trust --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  refute_match "role definition list --name $(python3 -c 'import uuid; print(uuid.UUID(int=70))')" "$CALLS"
  vault_assert "assert 'host_deallocator_role_ids' not in load('config/instance.tfvars.json')"
}

@test 'trust refuses a host deallocator role that is not an SF VM Deallocator custom role' {
  # A host input naming a built-in role (Owner, User Access Administrator) or a widened custom role must never reach
  # the deploy identity's RBAC Administrator condition.
  owner=$(python3 -c 'import uuid; print(uuid.UUID(int=60))')  # stands in for a built-in role's GUID
  for case in builtin widened foreign; do
    vault_edit "
role = '/subscriptions/' + os.environ['TARGET_SUB'] + '/providers/Microsoft.Authorization/roleDefinitions/$owner'
deallocate = ['Microsoft.Compute/virtualMachines/read', 'Microsoft.Compute/virtualMachines/deallocate/action']
cloud['role_definitions'] = {'$owner': [{'id': role, 'name': '$owner', 'roleName': 'Owner', 'roleType': 'BuiltInRole',
                                         'permissions': [{'actions': ['*'], 'notActions': [], 'dataActions': [], 'notDataActions': []}]}]}
if '$case' == 'widened':
    cloud['role_definitions']['$owner'] = [{'id': role, 'name': '$owner', 'roleName': 'example SF VM Deallocator', 'roleType': 'CustomRole',
        'permissions': [{'actions': deallocate + ['Microsoft.Authorization/roleAssignments/write'], 'notActions': [], 'dataActions': [], 'notDataActions': []}]}]
if '$case' == 'foreign':
    cloud['role_definitions'] = {}
    role = '/subscriptions/' + g(1) + '/providers/Microsoft.Authorization/roleDefinitions/$owner'
save('config/host-primary.tfvars.json', {'deallocator_role_id': role})"
    : > "$CALLS"
    run trust --apply
    [ "$status" -ne 0 ]
    if [ "$case" = foreign ]; then
      [[ "$output" == *'is not a role definition in a registered target subscription'* ]]
    else
      [[ "$output" == *'is not an SF VM Deallocator custom role; refusing to let deploy assign it'* ]]
    fi
    refute_match 'TF_VARS |apply -input=false' "$CALLS"
    vault_assert "assert 'host_deallocator_role_ids' not in load('config/instance.tfvars.json')"
  done
}

@test 'subscription scope sets host RG ownership' {
  run trust --scope subscription --apply
  [ "$status" -eq 0 ]
  grep -E '"rg_managed_by": "host"' "$CALLS"
}

@test 'trust refuses unsafe storage, apply failure and drift with grant cleanup' {
  export BAD_STORAGE=1
  run trust --apply
  [ "$status" -eq 1 ]
  assert_clean
  unset BAD_STORAGE
  export FAIL='apply -input=false'
  run trust --apply
  [ "$status" -eq 1 ]
  assert_clean
  unset FAIL
  export TF_DRIFT=1
  run trust --apply
  [ "$status" -eq 1 ]
  assert_clean
}

@test 'age-key vault custody grants verifies writes via stdin and cleans on success' {
  run boot age-key --custody vault --escrow-cmd escrow --apply
  [ "$status" -eq 0 ]
  grep -E 'assignment create.*Key Vault Secrets Officer.*Microsoft.KeyVault/vaults/examplevault' "$CALLS"
  grep -E 'secret set.*--file /dev/stdin' "$CALLS"
  grep -E 'secret show --id' "$CALLS"
  refute_match -- '--value' "$CALLS"
  assert_clean
  assert_no_secrets
}

@test 'operator custody never writes vault or prints keys; helper delegates age-key' {
  run bash "$helper" age-key --custody operator --escrow-cmd escrow --apply
  [ "$status" -eq 0 ]
  refute_match 'keyvault|assignment create' "$CALLS"
  assert_no_secrets
}

@test 'key rotation preserves enabled historical map and dispatches rotate workflow' {
  run boot age-key --custody vault --escrow-cmd escrow --rotate --apply
  [ "$status" -eq 0 ]
  grep -E 'ph-rotate-age.yml/dispatches' "$CALLS"
  refute_match 'set-attributes|secret delete|secret purge' "$CALLS"
  assert_clean
}

rotate_dispatches() {
  python3 - <<'PYDISPATCH'
import json, os
bodies = [json.loads(line[8:]) for line in open(os.environ['CALLS']) if line.startswith('GH_BODY ')]
print(json.dumps([body for body in bodies if body.get('ref') == 'main'], sort_keys=True, separators=(',', ':')))
PYDISPATCH
}

@test 'age-key rotate dispatches ph-rotate-age once per active target' {
  wp6_second_target active
  python3 - <<'PYTARGETS'
import json, os
from pathlib import Path
home = Path(os.environ['SF_INSTANCE_DIR'])
p = home / 'config/instance.tfvars.json'; v = json.loads(p.read_text())
v['targets']['gamma'] = dict(v['targets']['primary'], resource_group_name='rg-removed')
p.write_text(json.dumps(v))
(home / 'config/targets/gamma.json').write_text(json.dumps({'status': 'removed'}))
PYTARGETS
  run boot age-key --custody vault --escrow-cmd escrow --rotate --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'NOTICE ph-rotate-age refuses until the instance configuration carrying this recipient is on main; dispatch it again after merging'* ]]
  run rotate_dispatches
  python3 - "$output" <<'PYCHECK'
import json, os, re, sys
from pathlib import Path
dispatches = json.loads(sys.argv[1])
fingerprint = json.loads((Path(os.environ['SF_INSTANCE_DIR']) / 'config/instance.tfvars.json').read_text())['age_fingerprint']
assert re.fullmatch('[0-9a-f]{64}', fingerprint)
assert dispatches == [{'ref': 'main', 'inputs': {'target': t, 'fingerprint': fingerprint}} for t in ('beta', 'primary')], dispatches
PYCHECK
  grep -c 'ph-rotate-age.yml/dispatches' "$CALLS" | grep -qx 2
  python3 - <<'PYNONE'
import json, os
from pathlib import Path
home = Path(os.environ['SF_INSTANCE_DIR'])
for name in ('primary', 'beta'):
    (home / 'config/targets' / (name + '.json')).write_text(json.dumps({'status': 'parked'}))
PYNONE
  : > "$CALLS"
  run boot age-key --custody vault --escrow-cmd escrow --rotate --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'NOTICE no active targets: no ph-rotate-age dispatch'* ]]
  refute_match 'ph-rotate-age.yml/dispatches' "$CALLS"
  assert_clean
}

@test 'age-key rotate after the vault-move switch writes to the destination vault and refuses a stale bootstrap.json' {
  # Review 4830368439: the restore identity reads only the destination vault after the switch.
  vault_edit "v = load('config/instance.tfvars.json'); v['vault_move'] = {'state': 'switched'}; v['vault_subscription_id'] = g(40); save('config/instance.tfvars.json', v)
save('config/receipts/vault-move.json', {'destination': {'key_vault_id': '/subscriptions/' + g(40) + '/resourceGroups/rg-example-vault/providers/Microsoft.KeyVault/vaults/destinationvault'}})"
  run boot age-key --custody vault --escrow-cmd escrow --rotate --apply
  [ "$status" -ne 0 ]
  [[ "$output" == *'bootstrap.json names a vault other than the switched destination vault; pull the merged sf/vault-switch branch first'* ]]
  refute_match 'assignment create|secret set|age-keygen' "$CALLS"
  # A destination in the source's subscription: the subscription matches but the vault is still the source's.
  vault_edit "b = load('bootstrap.json'); b.update(subscription=g(40), vault_subscription=g(40), key_vault_id='/subscriptions/' + g(40) + '/resourceGroups/rg-example-vault/providers/Microsoft.KeyVault/vaults/examplevault'); save('bootstrap.json', b)"
  run boot age-key --custody vault --escrow-cmd escrow --rotate --apply
  [ "$status" -ne 0 ]
  [[ "$output" == *'bootstrap.json names a vault other than the switched destination vault; pull the merged sf/vault-switch branch first'* ]]
  refute_match 'assignment create|secret set|age-keygen' "$CALLS"
  vault_edit "b = load('bootstrap.json'); b.update(subscription=g(40), vault_subscription=g(40), key_vault_name='destinationvault', key_vault_id='/subscriptions/' + g(40) + '/resourceGroups/rg-example-vault/providers/Microsoft.KeyVault/vaults/destinationvault'); save('bootstrap.json', b)"
  run boot age-key --custody vault --escrow-cmd escrow --rotate --apply
  [ "$status" -eq 0 ]
  grep -E 'assignment create.*Key Vault Secrets Officer.*Microsoft.KeyVault/vaults/destinationvault' "$CALLS"
  refute_match 'vaults/examplevault|vault-name examplevault' "$CALLS"
  vault_assert "fp = load('config/instance.tfvars.json')['age_fingerprint']; uri = load('config/age-keys.json')[fp]['version_uri']; assert uri.startswith('https://destinationvault.vault.azure.net/secrets/age-' + fp + '/'), uri"
  assert_clean
}

@test 'age-key refuses missing escrow, failed escrow, write and secret readback failures' {
  run boot age-key --apply
  [ "$status" -eq 1 ]
  for fail in escrow 'secret set' 'secret show'; do
    export FAIL="$fail"
    run boot age-key --custody vault --escrow-cmd escrow --apply
    [ "$status" -eq 1 ]
    assert_clean
    assert_no_secrets
  done
}

@test 'lost grant response and SIGTERM both clean assignments recorded before mutation' {
  export LOST_GRANT_RESPONSE=1
  run boot age-key --custody vault --escrow-cmd escrow --apply
  [ "$status" -eq 1 ]
  assert_clean
  unset LOST_GRANT_RESPONSE
  export SIGNAL_GRANT=1
  run boot age-key --custody vault --escrow-cmd escrow --apply
  [ "$status" -eq 1 ]
  assert_clean
}

@test 'cleanup failures retain crash ledger and block resumption until cleanup succeeds' {
  export STICKY_ROLE=1 FAIL='secret set'
  run boot age-key --custody vault --escrow-cmd escrow --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'CLEANUP FAILED'* ]]
  unset FAIL STICKY_ROLE
  run boot age-key --custody vault --escrow-cmd escrow --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Unfinished assignment ledger'* ]]
  run boot cleanup --apply
  [ "$status" -eq 0 ]
  assert_clean
}

@test 'tailscale fetches ID-only inventory details and publishes exact claims without policy writes or joining' {
  run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
  [ "$status" -eq 0 ]
  grep -E 'TS_BODY.*repo:sample@7/instance@8:environment:production:job_workflow_ref:' "$CALLS"
  grep -E 'HTTP DELETE.*/keys/fixture' "$CALLS"
  refute_match 'HTTP (PUT|PATCH).*policy|tagOwners|^tailscale ' "$CALLS"
  python3 - <<'PYTS'
import json, os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']); cloud=json.loads(Path(os.environ['FAKE_DB']).read_text())
receipt=json.loads((home/'config/tailnet/federation.json').read_text())
assert set(receipt)=={'sf-plan-bootstrap','sf-production-bootstrap'}
assert {v['client_id'] for v in receipt.values()}==set(cloud['federations'])
assert {'TAILSCALE_SF_PLAN_BOOTSTRAP','TAILSCALE_SF_PRODUCTION_BOOTSTRAP'}<=set(cloud['variables'])
PYTS
  assert_no_secrets
}

@test 'tailscale accepts a credential as Tailscale shows it and refuses other rights' {
  run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
  [ "$status" -eq 0 ]
  refute_match 'TS_BODY.*"tags": \[\]' "$CALLS"
  # A second run keeps both identities, also when a scope that another one includes is not shown.
  json_edit "$FAKE_DB" "[f['scopes'].remove('devices:core:read') for f in d['federations'].values() if 'devices:core' in f['scopes']]"
  : > "$CALLS"
  run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
  [ "$status" -eq 0 ]
  refute_match 'TS_BODY|HTTP DELETE.*/keys/federation' "$CALLS"
  # A tag on the plan identity and a missing scope are other rights: both identities are replaced.
  json_edit "$FAKE_DB" "[f.update(tags=['tag:unexpected']) if 'tags' not in f else f['scopes'].remove('dns:read') for f in d['federations'].values()]"
  run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
  [ "$status" -eq 0 ]
  [ "$(grep -c -E 'HTTP DELETE.*/keys/federation' "$CALLS")" -eq 2 ]
  json_edit "$FAKE_DB" "d['federations'].clear()"
  export TS_EXTRA_TAG=1
  run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: Tailscale federation readback mismatch in sf-plan-bootstrap: tags; '* ]]
}

@test 'tailscale names a workflow entry whose name Tailscale does not allow' {
  # https://tailscale.com/api, createKey: a description has at most 50 letters, digits, hyphens and spaces.
  for name in phPlan_R1 "phPlan$(printf 'x%.0s' {1..40})"; do
    NAME=$name python3 - <<'PY'
import json, os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR'])
for path, key in (('config/instance.tfvars.json', 'workflow_refs'), ('config/receipts/oidc.json', 'claims')):
    data=json.loads((home/path).read_text()); entries=data[key]['plan']
    data[key]['plan']={os.environ['NAME']: next(iter(entries.values()))}
    (home/path).write_text(json.dumps(data))
PY
    json_edit "$FAKE_DB" "d.pop('token_revoked', None)"
    : > "$CALLS"
    run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
    [ "$status" -eq 1 ]
    [[ "$output" == *"REFUSED: Tailscale does not allow the name sf-plan-$name: "*"rename the workflow_refs entry $name"* ]]
    refute_match 'TS_BODY' "$CALLS"
    python3 -c "import json,os; assert json.load(open(os.environ['FAKE_DB']))['token_revoked']"
  done
}

@test 'tailscale refuses missing HTTPS and DNS and revokes token on both failures' {
  for condition in NO_HTTPS NO_DNS; do
    export "$condition=1"
    run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
    [ "$status" -eq 1 ]
    grep -E 'HTTP DELETE.*/keys/fixture' "$CALLS"
    unset "$condition"
  done
  assert_no_secrets
}

@test 'tailscale creation failure revokes token and offers claim-only console fallback' {
  export FAIL='HTTP POST'
  run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
  [ "$status" -eq 1 ]
  grep -E 'HTTP DELETE.*/keys/fixture' "$CALLS"
  run boot tailscale --print-subject
  [ "$status" -eq 0 ]
  [[ "$output" == *'policy_file:read'* ]]
  assert_no_secrets
}

@test 'rulesets refuse unresolved SHA and full payload readback mismatch' {
  forget_source
  run boot rulesets --source-repo sample/source --release-sha 0000 --apply
  [ "$status" -eq 1 ]
  export BAD_RULESET=1
  sha=$(printf 'a%.0s' {1..40})
  run boot rulesets --source-repo sample/source --release-sha "$sha" --apply
  [ "$status" -eq 1 ]
}

@test 'restore-assist streams plaintext only between age processes and verifies staged hash' {
  run bash "$helper" restore-assist --backup-account sourcebackups --blob backups/retained.age --version historical-version --staging-blob restore/unique.age --ephemeral-recipient age1ephemeral --key-cmd key-reader --apply
  [ "$status" -eq 0 ]
  grep -E 'HTTP GET.*versionid=historical-version' "$CALLS"
  grep -E 'HTTP PUT.*/restore-staging/restore/unique.age' "$CALLS"
  assert_no_secrets
}

@test 'restore-assist refuses a backup version that does not exist' {
  run boot restore-assist --backup-account sourcebackups --blob backups/retained.age --version other-version --staging-blob restore/unique.age --ephemeral-recipient age1ephemeral --key-cmd key-reader --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'The backup version does not exist'* ]]
  refute_match '^key-reader' "$CALLS"
}

@test 'restore-assist refuses unknown fingerprint before retrieving any key' {
  export UNKNOWN_FP=1
  run boot restore-assist --backup-account sourcebackups --blob backups/retained.age --staging-blob restore/unique.age --ephemeral-recipient age1ephemeral --key-cmd key-reader --apply
  [ "$status" -eq 1 ]
  refute_match '^key-reader' "$CALLS"
}

@test 'vault state migration grants removable RG roles and records verified per-stack receipts' {
  run boot vault-move --phase state --apply
  [ "$status" -eq 0 ]
  grep -E 'init -migrate-state -force-copy' "$CALLS"
  [ -f "$SF_INSTANCE_DIR/config/receipts/vault-move.json" ]
  assert_clean
}

@test 'vault backups stream every version preserve metadata and verify hashes and retention' {
  run boot vault-move --phase backups --apply
  [ "$status" -eq 0 ]
  grep -E 'Storage Blob Data Reader.*resourceGroups/rg-example-vault' "$CALLS"
  grep -E 'example SF Backup Migration Writer.*resourceGroups/rg-example-vault' "$CALLS"
  grep -E 'versionid=historical-version' "$CALLS"
  assert_clean
  assert_no_secrets
}

@test 'vault keys copy enabled exact historical versions via stdin under temporary roles' {
  run boot vault-move --phase keys --apply
  [ "$status" -eq 0 ]
  grep -E 'Key Vault Secrets User.*secrets/age-' "$CALLS"
  grep -E 'Key Vault Secrets Officer.*destinationvault' "$CALLS"
  grep -E 'secret set.*destinationvault.*--file /dev/stdin' "$CALLS"
  assert_clean
  assert_no_secrets
}

@test 'every migration phase cleans temporary grants after injected copy failure' {
  for pair in 'state:state pull' 'backups:HTTP GET' 'keys:secret set'; do
    export FAIL="${pair#*:}"
    run boot vault-move --phase "${pair%%:*}" --apply
    [ "$status" -eq 1 ]
    assert_clean
    assert_no_secrets
  done
}

@test 'vault migration refuses lost lease, bad hash, missing retention and disabled historical keys' {
  export NO_LEASE=1
  run boot vault-move --phase backups --apply
  [ "$status" -eq 1 ]
  unset NO_LEASE
  export BAD_HASH=1
  run boot vault-move --phase backups --apply
  [ "$status" -eq 1 ]
  assert_clean
  unset BAD_HASH
  export NO_WORM=1
  run boot vault-move --phase backups --apply
  [ "$status" -eq 1 ]
  assert_clean
  unset NO_WORM
  # The copy must be kept at least as long as the original.
  WORM_EXPIRY=2098-12-31T00:00:00+00:00 run boot vault-move --phase backups --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Destination retention is shorter than required WORM'* ]]
  NO_SOURCE_WORM=1 run boot vault-move --phase backups --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Source retention missing'* ]]
  assert_clean
  WORM_MODE=unlocked run boot vault-move --phase backups --apply
  [ "$status" -eq 0 ]
  export DISABLED_KEY=1
  run boot vault-move --phase keys --apply
  [ "$status" -eq 1 ]
  assert_clean
}

@test 'revoke targets only authorization leaves and verifies removal' {
  run boot --revoke --apply
  [ "$status" -eq 0 ]
  grep -E -- '-target=module.trust.*azurerm_federated_identity_credential' "$CALLS"
  refute_match -- '-target=module.trust.azurerm_resource_group' "$CALLS"
}

@test 'trust home cannot be removed, and public checkout is never an instance directory' {
  run trust --remove-target --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'trust home must remain registered'* ]]
  run boot cleanup --instance-dir "$BATS_TEST_DIRNAME/.." --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'outside the public checkout'* ]]
}

@test 'all remaining modes default to dry-run without key generation or remote mutations' {
  run boot --revoke
  [ "$status" -eq 0 ]
  run boot age-key --custody vault --escrow-cmd escrow
  [ "$status" -eq 0 ]
  run boot tailscale --token-stdin
  [ "$status" -eq 0 ]
  for phase in state backups keys; do
    run boot vault-move --phase "$phase"
    [ "$status" -eq 0 ]
  done
  sha=$(printf 'a%.0s' {1..40})
  forget_source
  run boot rulesets --source-repo sample/source --release-sha "$sha"
  [ "$status" -eq 0 ]
  run boot restore-assist --backup-account sourcebackups --blob backups/retained.age --staging-blob restore/unique.age --ephemeral-recipient age1ephemeral --key-cmd key-reader
  [ "$status" -eq 0 ]
  refute_match 'assignment create|secret set|age-keygen|HTTP PUT|GH_BODY' "$CALLS"
  assert_clean
}

@test 'init dispatches pinned per-environment probe but leaves setup incomplete until reviewers wait' {
  forget_source
  run reviewed_boot init --org sample --instance-repo instance --reviewer first --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Setup incomplete'* ]]
  grep -E 'sf-bootstrap-probe.yml/dispatches' "$CALLS"
  python3 - <<'PY'
import base64,json,os
from pathlib import Path
x=json.loads(Path(os.environ['FAKE_DB']).read_text())
y=base64.b64decode(x['files']['.github/workflows/sf-bootstrap-probe.yml']).decode()
for env in ('plan','production','ops','restore'):
 assert 'environment: '+env in y
assert y.count('id-token: write') == 4
assert not json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/bootstrap.json').read_text())['gates_verified']
PY
}

@test 'init refuses a --source-repo that differs from the recorded source before any write' {
  forget_source
  run reviewed_boot init --org sample --instance-repo instance --reviewer first --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Setup incomplete'* ]]
  cp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/config-before"
  : > "$CALLS"
  run boot init --org sample --instance-repo instance --reviewer first --source-repo foreign/other --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'--source-repo foreign/other differs from source_repo sample/source recorded in bootstrap.json'* ]]
  cmp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/config-before"
  refute_match '^gh |GH_BODY' "$CALLS"
}

@test 'age-key cleans after failed grant propagation and key generation' {
  export BAD_ROLE=1
  run boot age-key --custody vault --escrow-cmd escrow --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'has not propagated'* ]]
  assert_clean
  unset BAD_ROLE
  export FAIL=age-keygen
  run boot age-key --custody vault --escrow-cmd escrow --apply
  [ "$status" -eq 1 ]
  assert_clean
}

@test 'tailscale reports token cleanup failure without disclosing the token' {
  export BAD_REVOKE=1
  run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
  [ "$status" -eq 1 ]
  [[ "$output" == *'TOKEN CLEANUP FAILED'* ]]
  assert_no_secrets
}

@test 'state migration inventory failure stays pending and resumes only against destination' {
  export BAD_STATE=1
  run boot vault-move --phase state --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'lineage/serial/inventory mismatch'* ]]
  assert_clean
  unset BAD_STATE
  : > "$CALLS"
  run boot vault-move --phase state --apply
  [ "$status" -eq 0 ]
  # The pending trust backend is inspected at destination before other stacks.
  python3 - <<'PY'
import os
from pathlib import Path
lines=Path(os.environ['CALLS']).read_text().splitlines()
first=next(x for x in lines if x.startswith('TF_BACKEND '))
assert 'destinationstate' in first
PY
  assert_clean
}

@test 'backend migration init failure and destination key readback failure both clean all grants' {
  export FAIL='init -migrate-state'
  run boot vault-move --phase state --apply
  [ "$status" -eq 1 ]
  assert_clean
  unset FAIL
  export FAIL='secret show --id https://destinationvault'
  run boot vault-move --phase keys --apply
  [ "$status" -eq 1 ]
  assert_clean
  assert_no_secrets
}

@test 'static target caller additions preserve other targets workflow refs and await review' {
  python3 - <<'PY'
import json,os,base64,sys
from pathlib import Path
sys.path.insert(0,str(Path(os.environ['WP6_CALLER_TOOLS']).resolve()))
from sfwf import callers
home=Path(os.environ['SF_INSTANCE_DIR']);db=Path(os.environ['FAKE_DB'])
v=json.loads((home/'config/instance.tfvars.json').read_text());c=json.loads((home/'config/receipts/oidc.json').read_text())
x=json.loads(db.read_text())
for w in ('ph-ops','ph-power','ph-cost-guard','ph-backup-verify'):
 ref='example-org/example-instance/.github/workflows/'+w+'.yml@'+'a'*40
 v['workflow_refs']['ops'][w]=ref
 c['claims']['ops'][w]={'job_workflow_ref':ref,'sub':'repo:sample@7/instance@8:environment:ops:job_workflow_ref:'+ref}
 text=callers.header(w+'.yml')+"  target-other:\n    if: inputs.target == '' || inputs.target == 'other'\n    permissions:\n      contents: read\n      id-token: write\n    uses: example-org/example-instance/.github/workflows/"+w+'.yml@'+'b'*40+' # v0.9.0\n    with:\n      target: other\n'+''.join(f'      {key}: {value}\n' for key,value in callers.WITH[w+'.yml'])
 x['files']['.github/workflows/'+w+'.yml']=base64.b64encode(text.encode()).decode()
(home/'config/instance.tfvars.json').write_text(json.dumps(v));(home/'config/receipts/oidc.json').write_text(json.dumps(c));db.write_text(json.dumps(x))
PY
  run trust --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'CODEOWNER review'* ]]
  for workflow in ph-ops ph-power ph-cost-guard ph-backup-verify; do
    grep -E 'target-primary:' "$SF_INSTANCE_DIR/.github/workflows/$workflow.yml"
    grep -E 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb # v0.9.0' "$SF_INSTANCE_DIR/.github/workflows/$workflow.yml"
  done
  refute_match 'PUT repos/sample/instance/contents/.github/workflows/ph-' "$CALLS"
  assert_clean
}

@test 'vault state migration isolates and verifies every named target backend' {
  python3 - <<'PY'
import json,os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']);p=home/'migration.json'
x=json.loads(p.read_text())
for side in ('source','destination'):
 base=x[side]['backends'].pop('host')
 for name in ('alpha','beta'):
  x[side]['backends']['host-'+name]=dict(base,key='host-'+name+'.tfstate')
p.write_text(json.dumps(x))
p=home/'config/instance.tfvars.json';v=json.loads(p.read_text());v['targets']={'alpha':dict(v['targets']['primary']), 'beta':dict(v['targets']['primary'], subscription_resource_id='/subscriptions/'+str(__import__('uuid').uuid5(__import__('uuid').NAMESPACE_DNS, 'second.example.test')))};p.write_text(json.dumps(v))
PY
  run boot vault-move --phase state --apply
  [ "$status" -eq 0 ]
  grep -E 'migration-host-alpha/stacks/host' "$CALLS"
  grep -E 'migration-host-beta/stacks/host' "$CALLS"
  python3 - <<'PY'
import json,os
from pathlib import Path
s=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/vault-move.json').read_text())['states']
assert set(s)=={'trust','host-alpha','host-beta','tailnet'}
assert all(v['status']=='verified' for v in s.values())
PY
  assert_clean
}

@test 'bootstrap calls and receipts match parsed WP4 imports variables and state settings' {
  export STATE_MISSING=1
  run trust --apply
  [ "$status" -eq 0 ]
  run python3 "$BATS_TEST_DIRNAME/verify_contracts.py"
  [ "$status" -eq 0 ]
  assert_clean
}

@test 'Owner registers all final namespaces and EncryptionAtHost before Terraform and fails closed while pending' {
  export FEATURE_MISSING=1
  run trust --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import os
from pathlib import Path
lines=Path(os.environ['CALLS']).read_text().splitlines()
feature=next(i for i,l in enumerate(lines) if 'feature register' in l)
registered=next(i for i,l in enumerate(lines) if i>feature and 'feature show' in l)
compute=next(i for i,l in enumerate(lines) if i>registered and 'provider register --namespace Microsoft.Compute' in l)
assert feature<registered<compute<next(i for i,l in enumerate(lines) if l.startswith('terraform '))
for namespace in ('Compute','Network','Logic','Insights','Consumption','DevTestLab','ManagedIdentity','Storage','KeyVault'):
 assert any('provider show --namespace Microsoft.'+namespace+' ' in l for l in lines)
PY
  : > "$CALLS"
  export FEATURE_STUCK=1
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'EncryptionAtHost registration has not completed'* ]]
  refute_match '^terraform ' "$CALLS"
  assert_clean
}

@test 'trust home survives a lexically earlier subscription and cross-tenant receipt selects real plan twins' {
  export CROSS_TENANT=1
  run trust --apply
  [ "$status" -eq 0 ]
  run boot trust --target a0 --vault-subscription "$VAULT_SUB" --subscription "$TARGET_SUB" --resource-group rg-new --location other-region --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']);v=json.loads((home/'config/instance.tfvars.json').read_text())
assert v['role_home_target']=='primary' and set(v['targets'])=={'primary','a0'}
r=json.loads((home/'config/targets/a0.json').read_text())
assert r['client_ids']['vault']['plan'] != r['client_ids']['target']['plan']
assert r['plan_inputs']['target']['target_client_id']==r['client_ids']['target']['plan']
assert r['plan_inputs']['vault']['client_id']==r['client_ids']['vault']['plan']
PY
  run trust --role-home-target a0 --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'immutable'* ]]
  run boot trust --target primary --vault-subscription "$VAULT_SUB" --subscription "$TARGET_SUB" --resource-group rg-example --location moved-region --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'immutable'* ]]
  assert_clean
}

@test 'host-owned RG initialization orders target roles then host RG then full trust preserving host receipt inputs' {
  export HOST_RG_MISSING=1
  python3 - <<'PY'
import base64,json,os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']);p=home/'bootstrap.json';v=json.loads(p.read_text())
v['backends']['host-primary']=dict(v['backends']['trust'],key='host-primary.tfstate');p.write_text(json.dumps(v))
# Supply every required host-root input, including values the RG-only apply
# must preserve from its receipt. No VM is planned/applied by this bootstrap.
root=Path.cwd()/'hosting/paperclip-hermes/terraform/stacks/host/variables.tf'
import re
v={k: 'fixture' for k,b in re.findall(r'^variable "([^"]+)" \{\n(.*?)^}',root.read_text(),re.M|re.S) if not re.search(r'^\s*default\s*=',b,re.M)}
v.update(budget_start='obsolete input', always_on='true', budget_webhook=False, allowed_vm_sizes=['Standard_B2as_v2','Standard_B4as_v2'], vm_size='Standard_B2as_v2', rg_managed_by='host',resource_group_name='rg-example',subscription_resource_id='/subscriptions/'+os.environ['TARGET_SUB'],protocol_tags={k:'original' for k in ('sf-approved-sha','sf-recovery-sha','sf-recovery-until','sf-delivery-recipient','sf-maintenance-until')},bootstrap_custom_data=base64.b64encode(b'original bootstrap').decode())
(home/'config/host-primary.tfvars.json').write_text(json.dumps(v))
PY
  run trust --scope subscription --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'NOTICE primary: budget_webhook is false: no Azure budget stops the server'* ]]
  python3 - <<'PY'
import json,os
from pathlib import Path
lines=Path(os.environ['CALLS']).read_text().splitlines()
roles=next(i for i,l in enumerate(lines) if '-target=module.trust.azurerm_role_definition.target' in l)
rg=next(i for i,l in enumerate(lines) if '-target=module.host.module.workload_rg[0]' in l)
full=next(i for i,l in enumerate(lines) if 'trust apply ' in l and '-target=' not in l)
assert roles<rg<full
v=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/host-primary.tfvars.json').read_text())
assert v['deallocator_role_id'].endswith('/roleDefinitions/' + str(__import__('uuid').uuid5(__import__('uuid').NAMESPACE_DNS, 'deallocator.example.test')))
assert 'budget_start' not in v
# Terraform would read the string "true" as true. It gets the decision of the workflows; the file keeps the operator's text.
applied=json.loads(next(l for l in lines[rg:] if l.startswith('TF_VARS ')).split(' ',1)[1])
assert applied['always_on'] is False and v['always_on']=='true'
# The webhook selects a module source: init of the host stack gets it too, and no other init does.
assert applied['budget_webhook'] is False
assert ['host init' in l for l in lines if '-var=budget_webhook=false' in l]==[True], [l for l in lines if ' init ' in l]
# The workflows read allowed_vm_sizes. Terraform has no such variable, so it does not get it, and the file keeps it.
assert 'allowed_vm_sizes' not in applied and v['allowed_vm_sizes']==['Standard_B2as_v2','Standard_B4as_v2']
assert len(v['protocol_tags'])==5 and v['protocol_tags']['sf-maintenance-until']=='original'
assert __import__('base64').b64decode(v['bootstrap_custom_data'])==b'original bootstrap'
PY
  run python3 "$BATS_TEST_DIRNAME/verify_contracts.py"
  [ "$status" -eq 0 ]
  assert_clean
}

@test 'prefix boundaries agree with Terraform and invalid prefixes fail before mutations' {
  for prefix in a abcdefghijklmnopq Upper bad-dash abcdefghijklmnopqr; do
    python3 - "$prefix" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'config/instance.tfvars.json';v=json.loads(p.read_text());v['prefix']=sys.argv[1];p.write_text(json.dumps(v))
PY
    : > "$CALLS"
    run trust
    if [[ $prefix == a || $prefix == abcdefghijklmnopq ]]; then
      [ "$status" -eq 0 ]
    else
      [ "$status" -eq 1 ]
      refute_match 'provider register|assignment create|group create|storage account create' "$CALLS"
    fi
  done
}

@test 'temporary storage roles refuse inherited RG locks without removing account locks' {
  export PARENT_LOCK=1
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'unlocked vault RG'* ]]
  refute_match 'assignment create|lock delete' "$CALLS"
  run boot vault-move --phase backups --apply
  [ "$status" -eq 1 ]
  refute_match 'assignment create|lock delete' "$CALLS"
  assert_clean
}

@test 'restore staging account and receipt match Terraform separate WORM-free staging' {
  run boot restore-assist --backup-account sourcebackups --blob backups/retained.age --staging-blob restore/unique.age --ephemeral-recipient age1ephemeral --key-cmd key-reader --apply
  [ "$status" -eq 0 ]
  grep -E 'HTTP PUT https://examplestaging.blob.core.windows.net/restore-staging/' "$CALLS"
  refute_match 'HTTP PUT https://sourcebackups' "$CALLS"
  python3 - <<'PY'
import json,os
from pathlib import Path
r=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/restore-assist.json').read_text())
assert r['staging_account']=='examplestaging' and r['staging_container']=='restore-staging'
PY
  run boot restore-assist --backup-account sourcebackups --staging-account sourcebackups --blob backups/retained.age --staging-blob restore/other.age --ephemeral-recipient age1ephemeral --key-cmd key-reader --apply
  [ "$status" -eq 1 ]
  assert_no_secrets
}

pilot_config() {
  python3 - <<'PY'
import json,os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']);p=home/'config/instance.tfvars.json';v=json.loads(p.read_text());v['pilot_end_date']='2000-01-01T00:00:00Z';p.write_text(json.dumps(v))
(home/'pilot-closure.json').write_text(json.dumps({'paused':True,'lock_id':'fixture-lease'}))
PY
}

@test 'pilot closure locks versions with unchanged expiry only after full trust and verifies cleanup before receipt' {
  pilot_config
  run trust --close-pilot --apply
  [ "$status" -eq 0 ]
  grep -E 'Storage Blob Data Owner.*resourceGroups/rg-example-vault' "$CALLS"
  grep -E 'HTTP PUT.*versionid=pilot-version' "$CALLS"
  python3 - <<'PY'
import json,os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']);r=json.loads((home/'config/receipts/pilot-closure.json').read_text())
assert r['versions_locked']==1 and r['inventory_verified'] and r['temporary_roles_removed']
assert r['account']=='examplebackups' and r['lock_id']=='fixture-lease'
lines=Path(os.environ['CALLS']).read_text().splitlines()
assert next(i for i,l in enumerate(lines) if 'trust apply ' in l)<next(i for i,l in enumerate(lines) if 'HTTP PUT' in l)
PY
  assert_clean
  run trust --close-pilot --apply
  [ "$status" -eq 0 ]
  assert_clean
  assert_no_secrets
}

@test 'pilot closure refuses missing pause lease early dates and incomplete locking and cleans failures' {
  run trust --close-pilot --apply
  [ "$status" -eq 1 ]
  pilot_config
  export NO_LEASE=1
  run trust --close-pilot --apply
  [ "$status" -eq 1 ]
  assert_clean
  unset NO_LEASE
  for fail in 'HTTP PUT' none; do
    export FAIL="$fail" PILOT_STUCK=1
    run trust --close-pilot --apply
    [ "$status" -eq 1 ]
    python3 - <<'PYCODE'
import json,os
from pathlib import Path
assert not json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/pilot-closure.json').read_text())['inventory_verified']
PYCODE
    assert_clean
    assert_no_secrets
  done
}

@test 'trust refuses Azure federation output differing from real probe claims' {
  export BAD_FEDERATION=1
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Azure federation differs from probe'* ]]
  assert_clean
}

@test 'target removal requires destruction receipt and retains removed subscription alias through the final apply' {
  export SECOND_SUB
  SECOND_SUB=$(python3 -c "import uuid; print(uuid.uuid5(uuid.NAMESPACE_DNS, 'removed.example.test'))")
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'config/instance.tfvars.json';v=json.loads(p.read_text());v['targets']['beta']=dict(v['targets']['primary'], subscription_resource_id='/subscriptions/'+os.environ['SECOND_SUB']);p.write_text(json.dumps(v))
PY
  run boot trust --target beta --vault-subscription "$VAULT_SUB" --subscription "$SECOND_SUB" --resource-group rg-example --location example-region --remove-target --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Verified destruction receipt'* ]]
  refute_match 'assignment create|^terraform ' "$CALLS"
  python3 - <<'PY'
import json,os
from pathlib import Path
(Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/destroy-beta.json').write_text(json.dumps({'target':'beta','destroyed':True}))
p=Path(os.environ['SF_INSTANCE_DIR'])/'config/instance.tfvars.json';v=json.loads(p.read_text());v['targets']['beta']['resource_group_name']='rg-second';p.write_text(json.dumps(v))
PY
  # Issue 133: the receipt names the target only, so a VM (a reinstalled host) stops the removal before any change.
  run boot trust --target beta --vault-subscription "$VAULT_SUB" --subscription "$SECOND_SUB" --resource-group rg-second --location example-region --remove-target --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'A VM exists in the target'* ]]
  refute_match 'assignment create|^terraform ' "$CALLS"
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']);v=json.loads(p.read_text());v['missing_rgs']=['rg-second'];p.write_text(json.dumps(v))
PY
  run boot trust --target beta --vault-subscription "$VAULT_SUB" --subscription "$SECOND_SUB" --resource-group rg-second --location example-region --remove-target --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os,shlex
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']);v=json.loads((home/'config/instance.tfvars.json').read_text())
assert set(v['targets'])=={'primary'} and v['role_home_target']=='primary'
r=json.loads((home/'config/targets/beta.json').read_text());assert r['status']=='removed'
# Issue 142: the VM check runs again as the last Azure call before the trust apply.
lines=[l for l in Path(os.environ['CALLS']).read_text().splitlines() if l.startswith(('az ','terraform '))]
apply=max(i for i,l in enumerate(lines) if l.startswith('terraform ') and ' apply ' in l)
assert [l for l in lines[:apply] if l.startswith('az ')][-1].startswith('az group exists --name rg-second'), lines[apply-3:apply+1]
line=next(l for l in Path(os.environ['CALLS']).read_text().splitlines() if l.startswith('terraform '))
root=Path(shlex.split(line)[1].split('=',1)[1]);assert not root.exists()
snapshots=[json.loads(l[len('TF_RENDER '):]) for l in Path(os.environ['CALLS']).read_text().splitlines() if l.startswith('TF_RENDER ')]
providers=next(s for s in snapshots if s['directory']==str(root))['workload-subscriptions.tf.json']['provider']['azapi']
assert {p['subscription_id'] for p in providers}=={os.environ['SECOND_SUB'],os.environ['TARGET_SUB']}
PY
  assert_clean
}

@test 'adopting existing targets requires an explicit trust home before any mutation' {
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'config/instance.tfvars.json';v=json.loads(p.read_text());v.pop('role_home_target');p.write_text(json.dumps(v))
PY
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'--role-home-target'* ]]
  refute_match 'provider register|assignment create|^terraform ' "$CALLS"
  run trust --role-home-target primary --apply
  [ "$status" -eq 0 ]
  assert_clean
}

@test 'admin bypass true or missing refuses init and federation' {
  for bypass in true missing; do
    export ADMIN_BYPASS="$bypass"
    run released_init --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'admin bypass must be disabled'* ]]
    run boot tailscale --print-subject
    [ "$status" -eq 1 ]
  done
}

template_branch() {
  python3 - "$BATS_TEST_DIRNAME/../../../../templates/instance" "$@" <<'PY'
import base64,json,os,sys
from pathlib import Path
template=Path(sys.argv[1]); d=json.loads(Path(os.environ['FAKE_DB']).read_text()); existing=sys.argv[2:]
branch={k:base64.b64decode(v).decode() for k,v in d['branches'][d['pulls'][-1]['head']].items()}
callers=sorted(p.name for p in (template/'.github/workflows').glob('ph-*.yml'))
assert len(callers)==10, callers
for name in callers:
 path='.github/workflows/'+name; text=branch[path]
 if path in existing:
  assert text==base64.b64decode(d['files'][path]).decode(), path
  continue
 line='    uses: sample/source/.github/workflows/'+name+'@'+'a'*40+' # v1.0.0'
 assert [l for l in text.splitlines() if l.lstrip().startswith('uses:')]==[line], text
 original=(template/'.github/workflows'/name).read_text()
 assert text==original.replace('    uses: agenticcodingops/software-factory/.github/workflows/'+name+'@'+'0'*40+' # v0.0.0',line), name
assert json.loads(branch['renovate.json'])['extends']==['github>sample/source//renovate/instance#v1.0.0']
assert branch['optional/claude.yml']==(template/'optional/claude.yml').read_text()
assert branch['README.md']==(template/'README.md').read_text()
# Everything in the template is staged, the dot directory for editors too.
staged={p.relative_to(template).as_posix() for p in template.rglob('*') if p.is_file()}
assert {'AGENTS.md','.vscode/settings.json','schemas/instance.tfvars.schema.json'}<=staged<=set(branch), staged-set(branch)
assert branch['.github/CODEOWNERS'].startswith('.github/** @first\n')
for path,text in branch.items():
 assert '0'*40 not in text and 'v0.0.0' not in text, path
PY
}
release_refusal_state() {
  python3 - "$1" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); s=sys.argv[1]
if s=='absent': d['release_shas']=['b'*40]
if s=='draft': d['release_overrides']={'draft':True}
if s=='prerelease': d['release_overrides']={'prerelease':True}
if s=='missing-release': d['release_status']={'v1.0.0':404}
if s=='diverged': d['compare_status']='diverged'
if s=='flip': d['release_shas_after']=['b'*40,'a'*40]
p.write_text(json.dumps(d))
PY
}
assert_no_init_write() {
  cmp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/bootstrap-before.json"
  refute_match -- '--method (POST|PUT|PATCH|DELETE)|GH_BODY' "$CALLS"
  python3 - <<'PY'
import json,os
from pathlib import Path
d=json.loads(Path(os.environ['FAKE_DB']).read_text()); assert not d.get('branches') and not d.get('pulls'), d.get('branches')
PY
}

@test 'init substitutes the release SHA, tag and source into the template callers and renovate.json' {
  forget_source
  rm "$SF_INSTANCE_DIR/config/instance.tfvars.json"
  run boot init --org sample --instance-repo instance --reviewer first --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Merge bootstrap pull request'* ]]
  # Reviewers are set and read back before the bootstrap branch (which stages ph-deploy) exists.
  env_put=$(grep -n -E -- '--method PUT repos/sample/instance/environments/production( |$)' "$CALLS" | head -1 | cut -d: -f1)
  env_get=$(grep -n -E -- '--method GET repos/sample/instance/environments/production( |$)' "$CALLS" | head -1 | cut -d: -f1)
  branch=$(grep -n -E -- '--method POST repos/sample/instance/git/refs( |$)' "$CALLS" | head -1 | cut -d: -f1)
  [ -n "$env_put" ] && [ -n "$env_get" ] && [ -n "$branch" ]
  [ "$env_put" -lt "$env_get" ] && [ "$env_get" -lt "$branch" ]
  template_branch
  # The operator's own copy keeps the key that names its schema.
  python3 - "$SF_INSTANCE_DIR/config/instance.tfvars.json" "$BATS_TEST_DIRNAME/../../../../templates/instance" <<'PY'
import json,sys
from pathlib import Path
value=json.loads(Path(sys.argv[1]).read_text()); template=Path(sys.argv[2])
assert value==json.loads((template/'config/instance.tfvars.json').read_text())
assert (template/'config'/value['$schema']).resolve()==(template/'schemas/instance.tfvars.schema.json').resolve()
PY
}

@test 'init refuses without a tagged release before any write' {
  local sha scenario mode
  sha=$(printf 'a%.0s' {1..40})
  for scenario in none absent draft prerelease missing-release diverged malformed; do
    for mode in --dry-run --apply; do
      python3 "$BATS_TEST_DIRNAME/fixture.py" init
      release_refusal_state "$scenario"
      cp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/bootstrap-before.json"
      : > "$CALLS"
      case "$scenario" in
        none) run boot init --org sample --instance-repo instance --reviewer first --probe-run 1 "$mode" ;;
        malformed) run boot init --org sample --instance-repo instance --reviewer first --probe-run 1 --release-sha "${sha:0:39}" "$mode" ;;
        *) run boot init --org sample --instance-repo instance --reviewer first --probe-run 1 --release-sha "$sha" "$mode" ;;
      esac
      [ "$status" -eq 1 ]
      case "$scenario" in
        none) [[ "$output" == *'REFUSED: init needs --source-repo and --release-sha naming a published vX.Y.Z release of the source repository'* ]] ;;
        malformed) [[ "$output" == *'REFUSED: Invalid --source-repo or --release-sha'* ]] ;;
        *) [[ "$output" == *"REFUSED: Release SHA $sha: no published non-prerelease vX.Y.Z release; init stages no template files"* ]] ;;
      esac
      refute_match 'users/first' "$CALLS"
      assert_no_init_write
    done
  done
}

@test 'init re-verifies the release tag immediately before staging the template' {
  local sha
  sha=$(printf 'a%.0s' {1..40})
  release_refusal_state flip
  cp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/bootstrap-before.json"
  run boot init --org sample --instance-repo instance --reviewer first --probe-run 1 --release-sha "$sha" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *"REFUSED: Release SHA $sha: release tag changed during init; rerun init"* ]]
  [ "$(grep -c 'tags?per_page=100' "$CALLS")" -eq 2 ]
  assert_no_init_write
}

set_preset_missing() {
  python3 - "$1" <<'PYPRESET'
import json, os, sys
from pathlib import Path
p = Path(os.environ['FAKE_DB']); d = json.loads(p.read_text())
if sys.argv[1] == 'yes': d['preset_missing'] = True
else: d.pop('preset_missing', None)
p.write_text(json.dumps(d))
PYPRESET
}

@test 'init refuses a release without a pinned reusable or the Renovate preset before any write' {
  local sha
  sha=$(printf 'a%.0s' {1..40})
  set_preset_missing yes
  cp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/bootstrap-before.json"
  : > "$CALLS"
  run boot init --org sample --instance-repo instance --reviewer first --probe-run 1 --release-sha "$sha" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *"REFUSED: Release SHA $sha: renovate/instance.json is missing or unreadable at that release; init stages no template files"* ]]
  assert_no_init_write
  set_preset_missing no
  called_workflow ph-move.yml missing
  for mode in --dry-run --apply; do
    cp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/bootstrap-before.json"
    : > "$CALLS"
    run boot init --org sample --instance-repo instance --reviewer first --probe-run 1 --release-sha "$sha" "$mode"
    [ "$status" -eq 1 ]
    [[ "$output" == *"REFUSED: Release SHA $sha: .github/workflows/ph-move.yml is missing or unreadable at that release; run init from a checkout of the release (or retry if GitHub failed); init stages no template files"* ]]
    refute_match 'users/first' "$CALLS"
    assert_no_init_write
  done
}

@test 'init refuses a selected Actions policy that allows only the probe of the pinned workflows' {
  local sha
  sha=$(printf 'a%.0s' {1..40})
  export BAD_ACTIONS=1
  cp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/bootstrap-before.json"
  export ALLOWED_PATTERNS='["example-org/example-instance/.github/workflows/sf-oidc-probe.yml@*"]'
  run boot init --org sample --instance-repo instance --reviewer first --probe-run 1 --release-sha "$sha" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: Change org Actions allowed_actions to explicitly allow the pinned source workflows'* ]]
  assert_no_init_write
  # The workflows themselves run actions/checkout, which a selected policy does not allow by itself.
  export ALLOWED_PATTERNS='["example-org/example-instance/.github/workflows/*@*"]'
  run boot init --org sample --instance-repo instance --reviewer first --probe-run 1 --release-sha "$sha" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: The organization allows only selected Actions, and not these that the pinned workflows use: actions/checkout@'*'Allow actions created by GitHub'* ]]
  assert_no_init_write
  export ALLOWED_PATTERNS='["example-org/example-instance/.github/workflows/*@*","actions/checkout@*"]'
  run boot init --org sample --instance-repo instance --reviewer first --probe-run 1 --release-sha "$sha" --dry-run
  [ "$status" -eq 0 ]
  export ALLOWED_PATTERNS='["example-org/example-instance/.github/workflows/*@*"]' GITHUB_OWNED=1
  run boot init --org sample --instance-repo instance --reviewer first --probe-run 1 --release-sha "$sha" --dry-run
  [ "$status" -eq 0 ]
  [[ "$output" != *'allowed_actions'* ]]
  grep -F 'selected-actions' "$CALLS"
  # An instance that already has every caller stages none, so only the probe must be allowed.
  TEMPLATE_WORKFLOWS="$BATS_TEST_DIRNAME/../../../../templates/instance/.github/workflows" python3 - <<'PY'
import base64,json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text())
callers=sorted(Path(os.environ['TEMPLATE_WORKFLOWS']).glob('ph-*.yml')); assert len(callers)==10, callers
for f in callers:
    d['files']['.github/workflows/'+f.name]=base64.b64encode(b'name: existing\n').decode()
p.write_text(json.dumps(d))
PY
  export ALLOWED_PATTERNS='["example-org/example-instance/.github/workflows/sf-oidc-probe.yml@*"]'
  run boot init --org sample --instance-repo instance --reviewer first --probe-run 1 --release-sha "$sha" --dry-run
  [[ "$output" != *'allowed_actions'* ]]
}

@test 'init opens no bootstrap PR when the production reviewer gate does not read back' {
  forget_source
  export BAD_GATE=1
  run boot init --org sample --instance-repo instance --reviewer first --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Reviewer protection-rule readback mismatch'* ]]
  refute_match -- '--method POST repos/sample/instance/(git/refs|pulls)' "$CALLS"
  refute_match -- '--method PUT repos/sample/instance/contents/' "$CALLS"
}

@test 'init keeps existing instance callers and still stages CODEOWNERS' {
  forget_source
  python3 - <<'PY'
import base64,json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text())
text='name: ph-deploy\n# existing caller\njobs:\n  run:\n    uses: sample/source/.github/workflows/ph-deploy.yml@'+'b'*40+' # v0.9.0\n'
d['files']['.github/workflows/ph-deploy.yml']=base64.b64encode(text.encode()).decode()
p.write_text(json.dumps(d))
PY
  run boot init --org sample --instance-repo instance --reviewer first --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Merge bootstrap pull request'* ]]
  refute_match -- '--method PUT repos/sample/instance/contents/\.github/workflows/ph-deploy\.yml' "$CALLS"
  grep -E -- '--method PUT repos/sample/instance/contents/\.github/workflows/ph-restore\.yml' "$CALLS"
  grep -E -- '--method PUT repos/sample/instance/contents/\.github/CODEOWNERS' "$CALLS"
  template_branch .github/workflows/ph-deploy.yml
  # The caller of the other release is named, and only that one.
  [[ "$output" == *"NOTICE init does not change these callers on main, and they do not call the release v1.0.0 ($(printf 'a%.0s' {1..40})): ph-deploy.yml. Azure"* ]]
}

@test 'init names no caller when all callers on main call the recorded release' {
  forget_source
  run reviewed_boot init --org sample --instance-repo instance --reviewer first --probe-run 1 --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'Reviewer gates verified'* ]]
  [[ "$output" != *'init does not change these callers'* ]]
}

# The first template file init checks; the race adds it to main just after that check is served.
RACE_CALLER=.github/workflows/ph-deploy.yml
race_caller_text() { printf 'name: ph-deploy\n# caller added on main during init\n'; }
assert_race_caller_kept() {
  python3 - "$RACE_CALLER" "$1" "$(race_caller_text)" <<'PY'
import base64,json,os,sys
from pathlib import Path
path,expect_base,race=sys.argv[1],sys.argv[2],sys.argv[3]+'\n'
d=json.loads(Path(os.environ['FAKE_DB']).read_text()); head=d['pulls'][-1]['head']
assert base64.b64decode(d['files'][path]).decode()==race, 'main caller changed'
# The calls log holds each gh command, then its body: no staged write may replace an existing file.
lines=Path(os.environ['CALLS']).read_text().splitlines()
for i,line in enumerate(lines):
 if line.endswith('--method PUT repos/sample/instance/contents/'+path+' --hostname github.com --input /dev/stdin'):
  assert 'sha' not in json.loads(lines[i+1].removeprefix('GH_BODY ')), 'create-only caller replaced on the branch'
assert d['branch_bases'][head]==expect_base, d['branch_bases']
PY
}

@test '#108 init bases the bootstrap branch on the commit it checked, so a caller added on main meanwhile is not replaced' {
  forget_source
  python3 - "$RACE_CALLER" "$(race_caller_text)" "$BATS_TEST_DIRNAME/../../../../templates/instance" <<'PY'
import base64,json,os,sys
from pathlib import Path
template=Path(sys.argv[3])
first=[p.relative_to(template).as_posix() for p in sorted(template.rglob('*')) if p.is_file()][0]
assert first==sys.argv[1], first
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text())
d['race_main']={'sha':'e'*40,'files':{sys.argv[1]:base64.b64encode((sys.argv[2]+'\n').encode()).decode()}}
p.write_text(json.dumps(d))
PY
  run boot init --org sample --instance-repo instance --reviewer first --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Merge bootstrap pull request'* ]]
  # The race fired: main moved to the new commit after the first absence check.
  python3 -c "import json,os; d=json.load(open(os.environ['FAKE_DB'])); assert d['main_sha']=='e'*40 and 'race_main' not in d"
  # The branch starts at the checked commit; the PR adds the caller on both sides and conflicts, never replaces it.
  assert_race_caller_kept "$(printf 'a%.0s' {1..40})"
  grep -E -- '--method PUT repos/sample/instance/contents/\.github/workflows/ph-restore\.yml' "$CALLS"
}

# A bootstrap branch left by an earlier run, then rerun: init must refuse and name the branch to delete.
stale_branch_init() {
  local stale_path=${2:-$RACE_CALLER}
  forget_source
  run boot init --org sample --instance-repo instance --reviewer first --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Merge bootstrap pull request'* ]]
  # A rerun on the branch it just made proposes the same files and refuses nothing.
  run boot init --org sample --instance-repo instance --reviewer first --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Merge bootstrap pull request'* ]]
  STALE_BRANCH=$(python3 - "$stale_path" "$(race_caller_text)" "$1" <<'PY'
import base64,json,os,sys
from pathlib import Path
path,race,kind=sys.argv[1],sys.argv[2]+'\n',sys.argv[3]
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); head=d['pulls'][-1]['head']
assert path not in d['files'] and path in d['branches'][head]
if kind=='differs':
 # The branch holds another caller, as one made by an earlier version from a later main would.
 d['branches'][head][path]=base64.b64encode(race.encode()).decode()
elif kind=='reverted':
 # The merge base already holds the desired copy and the branch changed it: the PUT would restore the base's copy.
 d['fork_files'][head][path]=d['branches'][head][path]
 d['branches'][head][path]=base64.b64encode(race.encode()).decode()
else:
 # The branch inherited the caller from the later main it forked from; main has since removed it.
 d['fork_files'][head][path]=d['branches'][head][path]
p.write_text(json.dumps(d))
print(head)
PY
)
  [[ "$STALE_BRANCH" == sf-bootstrap-* ]]
  : > "$CALLS"
  run boot init --org sample --instance-repo instance --reviewer first --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *"REFUSED: Bootstrap branch $STALE_BRANCH holds $stale_path without proposing the template file; delete branch $STALE_BRANCH (closing its pull request) and rerun the same command"* ]]
  if [[ $1 == reverted ]]; then
    # The write restored the merge base's copy; the final proposal check refuses before any pull request.
    grep -E -- "--method PUT repos/sample/instance/contents/${stale_path//./\\.}" "$CALLS"
  else
    refute_match -- "--method PUT repos/sample/instance/contents/" "$CALLS"
  fi
  refute_match -- "--method POST repos/sample/instance/pulls" "$CALLS"
}

@test '#108 init refuses an existing bootstrap branch whose create-only file differs from the template' {
  stale_branch_init differs
  python3 - "$RACE_CALLER" "$(race_caller_text)" <<'PY'
import base64,json,os,sys
from pathlib import Path
d=json.loads(Path(os.environ['FAKE_DB']).read_text()); head=d['pulls'][-1]['head']
assert base64.b64decode(d['branches'][head][sys.argv[1]]).decode()==sys.argv[2]+'\n'
PY
}

@test '#108 init refuses an existing bootstrap branch that inherits a create-only file instead of proposing it' {
  stale_branch_init inherited
}

@test '#108 init refuses an existing bootstrap branch that inherits an equal CODEOWNERS instead of proposing it' {
  stale_branch_init inherited .github/CODEOWNERS
}

@test '#108 init refuses when restoring CODEOWNERS on a reused branch would leave the pull request without it' {
  stale_branch_init reverted .github/CODEOWNERS
}

@test '#108 init revalidates a nothing-to-stage decision against the live main before writing the first clearance' {
  carveout_start
  carveout_main
  cp "$FAKE_DB" "$BATS_TEST_TMPDIR/merged-cloud"
  cp -a "$SF_INSTANCE_DIR" "$BATS_TEST_TMPDIR/merged-private"
  for scenario in codeowners receipt unrelated; do
    cp "$BATS_TEST_TMPDIR/merged-cloud" "$FAKE_DB"
    rm -rf "$SF_INSTANCE_DIR"
    cp -a "$BATS_TEST_TMPDIR/merged-private" "$SF_INSTANCE_DIR"
    # A reviewed commit lands on main just after init pins its snapshot; it changes a merge-control file, or not.
    python3 - "$scenario" <<'PY'
import base64,json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); s=sys.argv[1]
name={'codeowners':'.github/CODEOWNERS','receipt':'config/receipts/rulesets.json','unrelated':'docs/notes.md'}[s]
d['race_main']={'sha':'e'*40,'files':{name:base64.b64encode(b'changed on main during init\n').decode()}}
p.write_text(json.dumps(d))
PY
    : > "$CALLS"
    run carveout_boot --apply
    python3 -c "import json,os; d=json.load(open(os.environ['FAKE_DB'])); assert d['main_sha']=='e'*40 and 'race_main' not in d"
    refute_match -- "--method PUT repos/sample/instance/contents/" "$CALLS"
    if [ "$scenario" = unrelated ]; then
      [ "$status" -eq 0 ]
      [[ "$output" == *'CLEARANCE written '* ]]
      python3 -c "import json,os; d=json.load(open(os.environ['FAKE_DB'])); assert json.loads(d['variables']['SF_MERGE_GATE_CLEARANCE']['value'])['anchor']=='e'*40"
    else
      [ "$status" -eq 1 ]
      [[ "$output" == *'REFUSED: main changed a bootstrap-managed file after bootstrap checked it; rerun the same command'* ]]
      python3 -c "import json,os; assert not json.load(open(os.environ['FAKE_DB']))['variables']"
    fi
  done
}

@test 'init stages owned CODEOWNERS in a PR and preserves the previous gate receipt' {
  run boot init --org sample --instance-repo instance --reviewer first --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Merge bootstrap pull request'* ]]
  python3 - <<'PY'
import base64, json, os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']); x=json.loads(Path(os.environ['FAKE_DB']).read_text())
assert json.loads((home/'config/receipts/bootstrap.json').read_text())['gates_verified']
assert '.github/CODEOWNERS' not in x['files']
pr=x['pulls'][-1]
text=base64.b64decode(x['branches'][pr['head']]['.github/CODEOWNERS']).decode()
for line in text.splitlines():
 assert len(line.split()) >= 2 and all(owner.startswith('@') for owner in line.split()[1:])
assert text.splitlines()[-1] == '.github/workflows/ph-*.yml @first'
PY
}

@test 'org merge gate retains previously covered repositories and excludes source' {
  forget_source
  run boot rulesets --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 0 ]
  run boot rulesets --instance-repo instance-b --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json, os
from pathlib import Path
cloud=json.loads(Path(os.environ['FAKE_DB']).read_text())
r=next(iter(cloud['rulesets']['orgs/sample/rulesets'].values()))
assert set(r['conditions']['repository_name']['include']) == {'instance','instance-b'}
assert 'source' in r['conditions']['repository_name']['exclude']
PY
}

@test 'tailscale withdraws removed refs and replaces changed release claims' {
  run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json, os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']); v=json.loads((home/'config/instance.tfvars.json').read_text()); c=json.loads((home/'config/receipts/oidc.json').read_text())
v['workflow_refs']['plan']={}
ref=c['claims']['deploy']['bootstrap']['job_workflow_ref'].replace('a'*40,'b'*40)
v['workflow_refs']['deploy']['bootstrap']=ref
c['claims']['deploy']['bootstrap']={'job_workflow_ref':ref,'sub':c['sub_claim_prefix']+':environment:production:job_workflow_ref:'+ref}
(home/'config/instance.tfvars.json').write_text(json.dumps(v)); (home/'config/receipts/oidc.json').write_text(json.dumps(c))
PY
  run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
  [ "$status" -eq 0 ]
  run boot --print-subject
  [ "$status" -eq 0 ]
  [[ "$output" != *'environment:plan:'* ]]
  python3 - <<'PY'
import json, os
from pathlib import Path
x=json.loads(Path(os.environ['FAKE_DB']).read_text())
assert len(x['federations']) == 1
f=next(iter(x['federations'].values()))
assert f['description']=='sf-production-bootstrap' and f['subject'].endswith('b'*40)
assert 'TAILSCALE_SF_PLAN_BOOTSTRAP' not in x['variables']
PY
}

@test 'backup migration requests metadata and policy and refuses missing recipient fingerprint' {
  export MISSING_METADATA=1
  run boot vault-move --phase backups --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'missing recipient_fp metadata'* ]]
  grep -E -- '--include vm ' "$CALLS"
  refute_match 'HTTP PUT.*destinationbackups' "$CALLS"
  assert_clean
}

@test 'pending state migration retries empty destination and verifies source receipt' {
  export FAIL='init -migrate-state'
  run boot vault-move --phase state --apply
  [ "$status" -eq 1 ]
  assert_clean
  unset FAIL
  run boot vault-move --phase state --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json, os
from pathlib import Path
x=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/vault-move.json').read_text())
assert all(s['status']=='verified' for s in x['states'].values())
PY
  assert_clean
}

@test 'age publication resumes after variable failure without generating another key' {
  export FAIL='--method POST repos/sample/instance/actions/variables'
  run boot age-key --custody operator --escrow-cmd escrow --apply
  [ "$status" -eq 1 ]
  unset FAIL
  : > "$CALLS"
  run boot age-key --custody operator --escrow-cmd escrow --apply
  [ "$status" -eq 0 ]
  refute_match '^age-keygen|^escrow ' "$CALLS"
  grep -E 'AGE_RECIPIENT|AGE_FINGERPRINT' "$CALLS"
}

@test 'closed stdout plus HUP and repeated interruptions still revoke token and roles' {
  export SIGNAL_TS=1
  run python3 - "$bootstrap" <<'PYCLOSE'
import subprocess, sys
p=subprocess.Popen(['bash',sys.argv[1],'tailscale','--token-stdin','--apply'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
p.stdin.write(b'tskey-api-fixture-secret'); p.stdin.close(); p.stdin=None
for line in p.stdout:
 if line.startswith(b'READ curl '):
  p.stdout.close(); p.stdout=None; break
else:
 raise AssertionError('Never reached token-authenticated request')
p.communicate(timeout=300)  # only a guard against a hang: the cleanup starts many processes
assert p.returncode == 1
PYCLOSE
  [ "$status" -eq 0 ]
  grep -E 'HTTP DELETE.*/keys/fixture' "$CALLS"
  assert_clean
}

@test 'closed stdout plus repeated signals still removes recorded grants' {
  export SIGNAL_GRANT=HUP
  run python3 - "$bootstrap" <<'PYCLOSE'
import subprocess, sys
p=subprocess.Popen(['bash',sys.argv[1],'age-key','--custody','vault','--escrow-cmd','escrow','--apply'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
for line in p.stdout:
 if line.startswith(b'APPLY az role assignment create '):
  p.stdout.close(); p.stdout=None; break
else:
 raise AssertionError('Never reached temporary grant')
p.communicate(timeout=300)  # only a guard against a hang: the cleanup starts many processes
assert p.returncode == 1
PYCLOSE
  [ "$status" -eq 0 ]
  grep -E 'assignment delete' "$CALLS"
  assert_clean
}

@test 'age escrow pending fingerprint recovers the same key after a lost response' {
  export FAIL='secret set'
  run boot age-key --custody vault --escrow-cmd escrow --apply
  [ "$status" -eq 1 ]
  unset FAIL
  : > "$CALLS"
  run boot age-key --custody vault --escrow-cmd escrow --key-cmd key-reader --apply
  [ "$status" -eq 0 ]
  refute_match '^age-keygen[[:space:]]*$' "$CALLS"
  grep -E '^key-reader ' "$CALLS"
  assert_clean
}

@test 'age-key makes a classic key with age 1.4, which makes post-quantum keys by default' {
  export AGE=1.4
  run boot age-key --custody vault --escrow-cmd escrow --apply
  [ "$status" -eq 0 ]
  grep -E '^age-keygen -pq=false$' "$CALLS"
  jq -e '.age_recipient|test("^age1[02-9ac-hj-np-z]{58}$")' "$SF_INSTANCE_DIR/config/instance.tfvars.json"
  refute_match 'age1pq1' "$SF_INSTANCE_DIR/config/instance.tfvars.json"
  assert_no_secrets
}

@test 'age-key does not pass -pq to an older age, and refuses a post-quantum key from escrow' {
  export FAIL='secret set'
  run boot age-key --custody vault --escrow-cmd escrow --apply
  [ "$status" -eq 1 ]
  refute_match '^age-keygen -pq' "$CALLS"
  unset FAIL
  export PQ_KEY=1
  : > "$CALLS"
  run boot age-key --custody vault --escrow-cmd escrow --key-cmd key-reader --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'not a classic X25519 age key'* ]]
  refute_match '^escrow |secret set' "$CALLS"
  assert_clean
  assert_no_secrets
}

@test 'pending migration refuses changed source before retrying the copy' {
  export FAIL='init -migrate-state'
  run boot vault-move --phase state --apply
  [ "$status" -eq 1 ]
  unset FAIL
  python3 - <<'PYSTATE'
import json, os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); cloud=json.loads(p.read_text())
cloud['backend_states']['sourcestate/trust.tfstate']['serial'] += 1
p.write_text(json.dumps(cloud))
PYSTATE
  : > "$CALLS"
  run boot vault-move --phase state --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Source state changed since pending migration'* ]]
  refute_match 'init -migrate-state' "$CALLS"
  assert_clean
}

@test 'state migration copies a verified backend again when its source serial moved on, and only then' {
  # ph-vault-move switch refuses while a source state is newer than the verified copy; this rerun is its recovery.
  run boot vault-move --phase state --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); cloud=json.loads(p.read_text())
cloud['backend_states']['sourcestate/host.tfstate']['serial'] += 1
cloud['backend_states']['sourcestate/host.tfstate']['resources'] = [{'type': 'created-after-copy'}]
p.write_text(json.dumps(cloud))
PY
  export FAIL='init -migrate-state'
  : > "$CALLS"
  run boot vault-move --phase state --apply
  [ "$status" -eq 1 ]
  unset FAIL
  python3 - <<'PY'
import json, os
from pathlib import Path
s=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/vault-move.json').read_text())['states']
assert s['host']['status']=='pending' and s['host']['serial']==10 and s['host']['replaces']['serial']==9, s['host']
assert s['trust']['status']=='verified' and s['trust']['serial']==9, s['trust']
PY
  assert_clean
  : > "$CALLS"
  run boot vault-move --phase state --apply
  [ "$status" -eq 0 ]
  [ "$(grep -c 'init -migrate-state' "$CALLS")" -eq 1 ]
  python3 - <<'PY'
import json, os
from pathlib import Path
s=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/vault-move.json').read_text())['states']
assert all(v['status']=='verified' and 'replaces' not in v for v in s.values()), s
assert s['host']['serial']==10 and s['trust']['serial']==9 and s['tailnet']['serial']==9, s
cloud=json.loads(Path(os.environ['FAKE_DB']).read_text())
assert cloud['backend_states']['destinationstate/host.tfstate']==cloud['backend_states']['sourcestate/host.tfstate']
PY
  assert_clean
  : > "$CALLS"
  run boot vault-move --phase state --apply
  [ "$status" -eq 0 ]
  refute_match 'init -migrate-state' "$CALLS"
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); cloud=json.loads(p.read_text())
cloud['backend_states']['sourcestate/tailnet.tfstate']['lineage'] = 'recreated-lineage'
p.write_text(json.dumps(cloud))
PY
  : > "$CALLS"
  run boot vault-move --phase state --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Source state lineage changed or serial went back since the verified copy'* ]]
  refute_match 'init -migrate-state' "$CALLS"
  assert_clean
}

@test 'state migration refuses unrelated newer and divergent destinations before force-copy' {
  for kind in unrelated newer divergent malformed outputs; do
    python3 - "$kind" <<'PY'
import json, os, sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); cloud=json.loads(p.read_text())
original={'lineage':'fixture-lineage','serial':9,'resources':[]}
foreign=dict(original)
if sys.argv[1]=='unrelated': foreign['lineage']='foreign-lineage'
if sys.argv[1]=='newer': foreign['serial']=10
if sys.argv[1]=='divergent': foreign['resources']=[{'type':'foreign'}]
if sys.argv[1]=='malformed': foreign={'resources':[{'type':'foreign'}]}
if sys.argv[1]=='outputs': foreign={'lineage':'foreign-lineage','serial':0,'resources':[],'outputs':{'foreign':{'value':'retained'}}}
cloud['backend_states']={'destinationstate/trust.tfstate':foreign}
cloud['expected_destination']=foreign
p.write_text(json.dumps(cloud))
PY
    : > "$CALLS"
    run boot vault-move --phase state --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'Destination state is nonempty'* ]]
    refute_match 'init -migrate-state' "$CALLS"
    python3 - <<'PY'
import json, os
from pathlib import Path
cloud=json.loads(Path(os.environ['FAKE_DB']).read_text())
assert cloud['backend_states']['destinationstate/trust.tfstate']==cloud['expected_destination']
PY
    assert_clean
  done
}

@test 'state migration adopts identical destination without overwriting it' {
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); cloud=json.loads(p.read_text())
cloud['backend_states']={'destinationstate/'+stack+'.tfstate':{'lineage':'fixture-lineage','serial':9,'resources':[]} for stack in ('trust','host','tailnet')}
p.write_text(json.dumps(cloud))
PY
  run boot vault-move --phase state --apply
  [ "$status" -eq 0 ]
  refute_match 'init -migrate-state' "$CALLS"
  assert_clean
}

assert_locks_restored() {
  python3 - <<'PY'
import json, os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']); cloud=json.loads(Path(os.environ['FAKE_DB']).read_text())
locks=cloud['storage_locks'][os.environ['VAULT_SUB']]
assert len(locks)==3
assert {lock['notes'] for lock in locks}=={'retain state','retain backups','retain staging'}
assert all(lock['level']=='CanNotDelete' for lock in locks)
assert json.loads((home/'locks.json').read_text())==[]
PY
}

@test 'revoke removes and restores all storage locks with verified recovery ledgers' {
  run boot --revoke --apply
  [ "$status" -eq 0 ]
  assert_locks_restored
  assert_clean
  python3 - <<'PY'
import os
from pathlib import Path
lines=Path(os.environ['CALLS']).read_text().splitlines()
deletes=[i for i,l in enumerate(lines) if l.startswith('az lock delete ')]
restores=[i for i,l in enumerate(lines) if l.startswith('az rest --method put ')]
destroy=next(i for i,l in enumerate(lines) if ' destroy ' in l)
assert len(deletes)==len(restores)==3 and max(deletes)<destroy<min(restores)
PY
}

@test 'revoke restores locks after Terraform fails and can be retried' {
  export FAIL='destroy -input=false'
  run boot --revoke --apply
  [ "$status" -eq 1 ]
  assert_locks_restored
  assert_clean
  unset FAIL
  run boot --revoke --apply
  [ "$status" -eq 0 ]
  assert_locks_restored
  assert_clean
}

@test 'failed lock restore retains ledger and cleanup verifies restoration before resuming' {
  export BAD_LOCK_RESTORE=1
  run boot --revoke --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Storage lock restoration readback failed'* ]]
  assert_clean
  python3 - <<'PY'
import json, os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR'])
assert len(json.loads((home/'locks.json').read_text()))==3
assert not (home/'config/receipts/last-bootstrap-operation.json').exists()
PY
  run boot --revoke --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Unrestored storage locks'* ]]
  unset BAD_LOCK_RESTORE
  run boot cleanup --apply
  [ "$status" -eq 0 ]
  assert_locks_restored
  assert_clean
}

@test 'oidc-probe dry-run succeeds read-only for missing and existing PR branches' {
  python3 - <<'PY'
import hashlib, os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR'])
Path(os.environ['BATS_TEST_TMPDIR'],'before').write_text(repr(sorted((str(p.relative_to(home)),hashlib.sha256(p.read_bytes()).hexdigest()) for p in home.rglob('*') if p.is_file())))
PY
  for branch in missing existing; do
    if [ "$branch" = existing ]; then
      run boot oidc-probe --apply
      [ "$status" -eq 1 ]
      [[ "$output" == *'Merge bootstrap pull request'* ]]
    fi
    cp "$FAKE_DB" "$BATS_TEST_TMPDIR/cloud-before"
    : > "$CALLS"
    run boot oidc-probe
    [ "$status" -eq 0 ]
    [[ "$output" == *'DRY-RUN: stage '* ]]
    [[ "$output" == *'no receipt'* ]]
    cmp "$FAKE_DB" "$BATS_TEST_TMPDIR/cloud-before"
    refute_match 'GH_BODY|/git/trees/sf-bootstrap-|/contents/.*ref=sf-bootstrap-|/pulls\?' "$CALLS"
    if [ "$branch" = missing ]; then
      python3 - <<'PY'
import hashlib, os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR'])
assert Path(os.environ['BATS_TEST_TMPDIR'],'before').read_text()==repr(sorted((str(p.relative_to(home)),hashlib.sha256(p.read_bytes()).hexdigest()) for p in home.rglob('*') if p.is_file()))
PY
    fi
  done
}

@test 'revoke restores locks when a later unlock fails before Terraform destroy' {
  export FAIL="lock delete --ids /subscriptions/$VAULT_SUB/resourceGroups/rg-example-vault/providers/Microsoft.Storage/storageAccounts/examplebackups"
  run boot --revoke --apply
  [ "$status" -eq 1 ]
  refute_match ' destroy ' "$CALLS"
  assert_locks_restored
  assert_clean
}

wp6_config() {
  python3 - "$@" <<'PYWP6'
import json, os, sys
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']); db=Path(os.environ['FAKE_DB'])
v=json.loads((home/'config/instance.tfvars.json').read_text()); c=json.loads((home/'config/receipts/oidc.json').read_text()); cloud=json.loads(db.read_text())
mode=sys.argv[1]
source='example-org/example-instance/.github/workflows/'
def set_refs(identity, files, sha='a'*40, suffix=''):
 for file in files:
  key=file.removesuffix('.yml')+suffix
  ref=source+file+'@'+sha
  for previous, value in list(v['workflow_refs'].get(identity,{}).items()):
   if value==ref:
    v['workflow_refs'][identity].pop(previous)
    c['claims'].get(identity,{}).pop(previous,None)
  v['workflow_refs'].setdefault(identity,{})[key]=ref
  envs=['production','restore'] if identity=='deploy' and file in ('ph-move.yml','ph-restore.yml','ph-vault-move.yml') else [{'plan':'plan','deploy':'production','mint':'production','ops':'ops','restore':'restore'}[identity]]
  for n,env in enumerate(envs):
   c['claims'].setdefault(identity,{})[key if n==0 else key+'-'+env]={'job_workflow_ref':ref,'sub':c['sub_claim_prefix']+':environment:'+env+':job_workflow_ref:'+ref,'environment':env}
ops=['ph-ops.yml','ph-power.yml','ph-cost-guard.yml','ph-backup-verify.yml']
if mode in ('probe','tailscale','gate','prefix','missing-gate','gate-run','gate-empty'):
 set_refs('deploy',['ph-restore.yml','ph-vault-move.yml'])
 set_refs('restore',['ph-restore.yml'])
 set_refs('mint',['ph-vault-move.yml'])
 set_refs('plan',['sf-merge-gate.yml','ph-selftest.yml'])
 if mode=='prefix': c['sub_claim_prefix']='repo:foreign@3/foreign@4'
 if mode in ('missing-gate','gate-run','gate-empty'): c['claims']['plan'].pop('sf-merge-gate')
if mode=='probe-only':
 v['workflow_refs']['plan']['probe']=source+'sf-oidc-probe.yml@'+'a'*40
 c['claims']['plan']['probe']={'job_workflow_ref':v['workflow_refs']['plan']['probe'],'sub':c['sub_claim_prefix']+':environment:plan:job_workflow_ref:'+v['workflow_refs']['plan']['probe']}
if mode=='budget':
 v['workflow_refs']={'deploy':{}}; c['claims']={'deploy':{}}
 for n in range(11): set_refs('deploy',['ph-restore.yml'],sha=format(n+1,'040x'),suffix=str(n))
if mode in ('ops','recovery','finalized','expired','future','incomplete','unpublished','diverged','no-approved','handoff','annotated'):
 set_refs('ops',ops)
 if mode in ('recovery','finalized','expired','future'):
  from datetime import datetime, timezone, timedelta
  set_refs('ops',ops,'b'*40,'-old')
  hours={'recovery':12,'finalized':12,'expired':-1,'future':25}[mode]
  cloud['target_tags']={'sf-approved-sha':'a'*40,'sf-recovery-sha':'b'*40,'sf-recovery-until':(datetime(2026, 11, 30, 12, tzinfo=timezone.utc)+timedelta(hours=hours)).isoformat()}
  cloud['release_shas']=['a'*40,'b'*40]
  if mode=='finalized': cloud['target_tags']={'sf-approved-sha':'a'*40}
 if mode=='incomplete':
  v['workflow_refs']['ops'].pop('ph-power'); c['claims']['ops'].pop('ph-power')
 if mode=='unpublished': cloud['release_overrides']={'draft':True}
 if mode=='diverged': cloud['compare_status']='diverged'
 if mode=='no-approved': cloud['target_tags']={}
 if mode=='annotated': cloud['annotated']=True
 if mode=='handoff':
  import base64
  sys.path.insert(0,str(Path(os.environ['WP6_CALLER_TOOLS']).resolve()))
  from sfwf import callers
  for file in ops:
   workflow=file.removesuffix('.yml')
   text=callers.header(file)+"  target-primary:\n    if: inputs.target == '' || inputs.target == 'primary'\n    permissions:\n      contents: read\n      id-token: write\n    uses: "+source+file+'@'+'b'*40+' # v0.9.0\n    with:\n      target: primary\n'+''.join(f'      {key}: {value}\n' for key,value in callers.WITH[file])
   cloud['files']['.github/workflows/'+file]=base64.b64encode(text.encode()).decode()
(home/'config/instance.tfvars.json').write_text(json.dumps(v)); (home/'config/receipts/oidc.json').write_text(json.dumps(c))
(home/'probe-request.json').write_text(json.dumps({'nonce':'fixture-nonce','refs':v['workflow_refs'],'caller_sha':'a'*40}))
db.write_text(json.dumps(cloud))
PYWP6
}

@test 'WP6 probe expands environments deduplicates pairs and never calls merge gate' {
  wp6_config probe
  run reviewed_boot oidc-probe --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import base64, json, os, yaml
from pathlib import Path
cloud=json.loads(Path(os.environ['FAKE_DB']).read_text())
text=base64.b64decode(cloud['files']['.github/workflows/sf-bootstrap-probe.yml']).decode()
assert 'sf-merge-gate.yml@' not in text
jobs=yaml.safe_load(text)['jobs']; pairs=[(j['with']['environment'],j['uses']) for j in jobs.values()]
assert len(pairs)==len(set(pairs))
for env in ('production','restore'):
 assert any(e==env and '/ph-restore.yml@' in r for e,r in pairs)
PY
}

called_workflow() {
  python3 - "$@" <<'PYCALLED'
import json, os, sys
from pathlib import Path
db=Path(os.environ['FAKE_DB']); cloud=json.loads(db.read_text())
cloud.setdefault('called_workflows',{})[sys.argv[1]]=None if sys.argv[2]=='missing' else sys.argv[2]
db.write_text(json.dumps(cloud))
PYCALLED
}

@test '#87 probe caller grants the union of every called job permission, skipped jobs included' {
  wp6_config probe
  called_workflow ph-selftest.yml $'on:\n  workflow_call: {}\npermissions: {}\njobs:\n  probe:\n    if: inputs.probe_only\n    permissions:\n      contents: read\n      id-token: write\n    runs-on: ubuntu-24.04\n    steps:\n      - run: "true"\n  push:\n    if: ${{ !inputs.probe_only }}\n    permissions:\n      contents: write\n      pull-requests: read\n    runs-on: ubuntu-24.04\n    steps:\n      - run: "true"\n'
  run reviewed_boot oidc-probe --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import base64, json, os, yaml
from pathlib import Path
cloud=json.loads(Path(os.environ['FAKE_DB']).read_text())
jobs=yaml.safe_load(base64.b64decode(cloud['files']['.github/workflows/sf-bootstrap-probe.yml']).decode())['jobs']
selftest=[j for j in jobs.values() if '/ph-selftest.yml@' in j['uses']]
assert selftest and all(j['permissions']=={'contents':'write','id-token':'write','pull-requests':'read','statuses':'read'} for j in selftest), selftest
# Unmodified called files: every called job's request is granted by its caller job.
rank={'none':0,'read':1,'write':2}
root=Path(os.environ['WP6_CALLER_TOOLS']).resolve().parents[2]
for job in jobs.values():
 called=root/'.github/workflows'/job['uses'].split('/')[-1].split('@')[0]
 if '/ph-selftest.yml@' in job['uses'] or not called.is_file(): continue
 for name, spec in yaml.safe_load(called.read_text())['jobs'].items():
  for scope, level in (spec.get('permissions') or {}).items():
   assert rank[job['permissions'].get(scope,'none')]>=rank[level], (job['uses'], name, scope)
PY
}

@test '#87 probe refuses an unreadable, unparseable or write-all called workflow before writing the caller' {
  wp6_config probe
  for body in missing $'jobs: [unclosed\n' $'on: workflow_call\njobs:\n  probe:\n    permissions: write-all\n    runs-on: ubuntu-24.04\n    steps:\n      - run: "true"\n'; do
    called_workflow ph-selftest.yml "$body"
    : > "$CALLS"
    run boot oidc-probe --apply
    [ "$status" -eq 1 ]
    case "$body" in
      missing) [[ "$output" == *'Cannot read called workflow'*'ph-selftest.yml@'* ]] ;;
      *write-all*) [[ "$output" == *'Cannot derive probe permissions'*'write-all'* ]] ;;
      *) [[ "$output" == *'Cannot derive probe permissions'*'not valid YAML'* ]] ;;
    esac
    refute_match 'GH_BODY|/dispatches' "$CALLS"
  done
}

@test '#87 probe refuses a privileged ref outside source_repo, an undocumented level or a duplicate key before writing the caller' {
  wp6_config probe
  python3 - <<'PY'
import json, os
from pathlib import Path
path=Path(os.environ['SF_INSTANCE_DIR'])/'config/instance.tfvars.json'
v=json.loads(path.read_text())
v['workflow_refs']['mint']['ph-vault-move']='foreign/other/.github/workflows/ph-vault-move.yml@'+'a'*40
path.write_text(json.dumps(v))
PY
  : > "$CALLS"
  run boot oidc-probe --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Identity mint ref foreign/other/'*'must name configured source_repo'* ]]
  refute_match 'contents/|GH_BODY|/dispatches' "$CALLS"
  wp6_config probe
  job=$'    runs-on: ubuntu-24.04\n    steps:\n      - run: "true"\n'
  for body in $'on: workflow_call\njobs:\n  probe:\n    permissions:\n      id-token: read\n'"$job" \
              $'on: workflow_call\njobs:\n  probe:\n    permissions:\n      contents: read\n      contents: write\n'"$job"; do
    called_workflow ph-selftest.yml "$body"
    : > "$CALLS"
    run boot oidc-probe --apply
    [ "$status" -eq 1 ]
    case "$body" in
      *id-token:\ read*) [[ "$output" == *'Cannot derive probe permissions'*'id-token: read; GitHub allows only write|none'* ]] ;;
      *) [[ "$output" == *'Cannot derive probe permissions'*'duplicate YAML key'* ]] ;;
    esac
    refute_match 'GH_BODY|/dispatches' "$CALLS"
  done
}

@test 'WP6 probe retains real gate claim and federates expanded restore claim' {
  wp6_config gate
  run boot oidc-probe --probe-run 1 --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os
from pathlib import Path
c=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/oidc.json').read_text())
assert c['claims']['plan']['sf-merge-gate']['job_workflow_ref'].endswith('a'*40)
assert c['claims']['deploy']['ph-restore-restore']['environment']=='restore'
assert c['claims']['mint']['bootstrap']['environment']=='production'
PY
  run boot --print-subject
  [ "$status" -eq 0 ]
}

@test 'WP6 probe discards gate claims from a different immutable prefix' {
  wp6_config prefix
  run boot oidc-probe --probe-run 1 --apply
  [ "$status" -eq 0 ]
  run boot --print-subject
  [ "$status" -eq 1 ]
  [[ "$output" == *'oidc-probe --gate-run'* ]]
}

@test 'WP6 federation refuses gate with no real gate-run claim' {
  wp6_config missing-gate
  run boot --print-subject
  [ "$status" -eq 1 ]
  [[ "$output" == *'oidc-probe --gate-run'* ]]
  rm "$SF_INSTANCE_DIR/config/receipts/oidc.json"
  run boot --print-subject
  [ "$status" -eq 1 ]
  [[ "$output" == *'oidc-probe --gate-run'* ]]
}

@test 'WP6 probe workflow is never federated' {
  wp6_config probe-only
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'plan file sf-oidc-probe.yml is not allowlisted'* ]]
  refute_match 'assignment create|^terraform ' "$CALLS"
}

@test 'WP6 Tailscale only receives approved file and environment pairs' {
  wp6_config tailscale
  run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os
from pathlib import Path
cloud=json.loads(Path(os.environ['FAKE_DB']).read_text())
assert {v['description'] for v in cloud['federations'].values()} == {'sf-plan-bootstrap','sf-plan-ph-selftest','sf-production-bootstrap','sf-production-ph-restore'}
assert all(':environment:restore:' not in v['subject'] for v in cloud['federations'].values())
PY
}

@test 'WP6 budget counts expanded credentials prints totals and advises pruning' {
  wp6_config budget
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'deploy: 22 credential(s)'* ]]
  [[ "$output" == *'prune obsolete workflow_refs SHAs after handoff'* ]]
  refute_match 'assignment create|^terraform ' "$CALLS"
}

@test 'WP6 trust reads approved SHAs live and never looks up a mint twin' {
  wp6_config ops
  export CROSS_TENANT=1
  run trust --apply
  [ "$status" -eq 0 ]
  grep -E '^az vm show ' "$CALLS"
  grep -E '/releases/tags/v1.0.0|/compare/a{40}...main' "$CALLS"
  refute_match 'id-sf-mint --resource-group rg-example-trust' "$CALLS"
  python3 - <<'PY'
import json,os
from pathlib import Path
c=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/targets/primary.json').read_text())
assert 'mint' in c['client_ids']['vault'] and 'mint' not in c['client_ids']['target']
PY
}

@test 'WP6 trust allows approved and bounded recovery release groups with annotated tags' {
  wp6_config recovery
  wp6_config annotated
  run trust --apply
  [ "$status" -eq 0 ]
  grep -E '/git/tags/' "$CALLS"
  python3 - <<'PY'
import os
from pathlib import Path
for file in ('ph-ops','ph-power','ph-cost-guard','ph-backup-verify'):
 text=(Path(os.environ['SF_INSTANCE_DIR'])/'.github/workflows'/ (file+'.yml')).read_text()
 assert '@'+'a'*40 in text and '@'+'b'*40 not in text
PY
}

@test 'WP6 trust after finalize lists each stale SHA and exact entries to remove' {
  wp6_config finalized
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Stale ops SHAs'* ]]
  for workflow in ph-ops ph-power ph-cost-guard ph-backup-verify; do
    [[ "$output" == *"workflow_refs.ops.$workflow-old = \"example-org/example-instance/.github/workflows/$workflow.yml@bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\""* ]]
  done
  refute_match 'assignment create|^terraform ' "$CALLS"
}

@test 'WP6 trust refuses expired or over-24-hour recovery SHAs with pruning entries' {
  for mode in expired future; do
    wp6_config "$mode"
    run trust --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'Stale ops SHAs'* ]]
    [[ "$output" == *'workflow_refs.ops.ph-ops-old'* ]]
  done
  refute_match 'assignment create|^terraform ' "$CALLS"
}

@test 'WP6 trust requires all four ops files at every SHA' {
  wp6_config incomplete
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'register all four ops-plane files together'* ]]
  refute_match 'assignment create|^terraform ' "$CALLS"
}

@test 'WP6 trust refuses unpublished release and off-main SHA' {
  wp6_config unpublished
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'no published non-prerelease vX.Y.Z release'* ]]
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']);x=json.loads(p.read_text());x.pop('release_overrides');p.write_text(json.dumps(x))
PY
  wp6_config diverged
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'release is not on main'* ]]
  refute_match 'assignment create|^terraform ' "$CALLS"
}

@test 'WP6 caller staging preserves existing target entries during handoff' {
  wp6_config handoff
  run trust --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'Preserving existing primary/ph-ops caller'* ]]
  refute_match 'PUT repos/sample/instance/contents/.github/workflows/ph-' "$CALLS"
  for workflow in ph-ops ph-power ph-cost-guard ph-backup-verify; do
    [ ! -e "$SF_INSTANCE_DIR/.github/workflows/$workflow.yml" ]
  done
}

@test 'WP6 ops authorization refuses a target without an approved tag' {
  wp6_config no-approved
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Stale ops SHAs'* ]]
  refute_match 'assignment create|^terraform ' "$CALLS"
}

@test 'WP6 gate-run collects real PR gate evidence without a reusable caller' {
  wp6_config gate-run
  gate_run_fixture
  run boot oidc-probe --gate-run 41 --apply
  [ "$status" -eq 0 ]
  run boot --print-subject
  [ "$status" -eq 0 ]
  python3 - <<'PYTEST'
import json,os
from pathlib import Path
c=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/oidc.json').read_text())
assert c['gate_run_id']==41 and c['claims']['plan']['sf-merge-gate-aaaaaaaaaaaa']['environment']=='plan'
PYTEST
  refute_match 'GH_BODY|/dispatches' "$CALLS"
}

@test 'WP6 gate-run refuses missing producer claims without changing receipt' {
  wp6_config gate-empty
  gate_run_fixture
  python3 - <<'PYTEST'
import json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); d['gate_runs']['41']['lines']=['SF_JOB_CONTEXT={}']; p.write_text(json.dumps(d))
PYTEST
  cp "$SF_INSTANCE_DIR/config/receipts/oidc.json" "$BATS_TEST_TMPDIR/oidc-before"
  run boot oidc-probe --gate-run 41 --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'P2 expected exactly one distinct real gate claim'* ]]
  cmp "$SF_INSTANCE_DIR/config/receipts/oidc.json" "$BATS_TEST_TMPDIR/oidc-before"
}


wp6_second_target() {
  python3 - "$1" <<'PYSECOND'
import json, os, sys
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']); db=Path(os.environ['FAKE_DB'])
p=home/'config/instance.tfvars.json'; v=json.loads(p.read_text())
v['targets']['beta']=dict(v['targets']['primary'], resource_group_name='rg-second')
p.write_text(json.dumps(v))
mode=sys.argv[1]
(home/'config/targets').mkdir(exist_ok=True)
(home/'config/targets/beta.json').write_text(json.dumps({'status': mode if mode in ('parked','decommissioned','fenced') else 'active'}))
cloud=json.loads(db.read_text()); cloud['empty_vm_rgs']=['rg-second']; db.write_text(json.dumps(cloud))
if mode=='removed':
 (home/'config/receipts/destroy-beta.json').write_text(json.dumps({'target':'beta','destroyed':True}))
PYSECOND
}


@test 'WP6 fix2 parked target and active target without VM do not block trust' {
  wp6_config ops
  wp6_second_target parked
  python3 - <<'PYCASE'
import json, os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR'])
p=home/'config/instance.tfvars.json'; v=json.loads(p.read_text())
v['targets']['gamma']=dict(v['targets']['primary'], resource_group_name='rg-unbuilt'); p.write_text(json.dumps(v))
(home/'config/targets/gamma.json').write_text(json.dumps({'status':'active'}))
p=Path(os.environ['FAKE_DB']); v=json.loads(p.read_text()); v['empty_vm_rgs'].append('rg-unbuilt'); p.write_text(json.dumps(v))
PYCASE
  run trust --apply
  [ "$status" -eq 0 ]
  refute_match 'vm list --resource-group rg-second' "$CALLS"
  grep -F 'vm list --resource-group rg-unbuilt' "$CALLS"
  assert_clean
}

@test 'WP6 fix1 registered target with no VM does not block trust' {
  wp6_config ops
  wp6_second_target active
  run trust --apply
  [ "$status" -eq 0 ]
  grep -F 'vm list --resource-group rg-second' "$CALLS"
  assert_clean
}

@test 'trust keeps the status of a fenced target' {
  wp6_config ops
  wp6_second_target fenced
  run boot trust --target beta --vault-subscription "$VAULT_SUB" --subscription "$TARGET_SUB" --resource-group rg-second --location example-region --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json, os
from pathlib import Path
target=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/targets/beta.json').read_text())
assert target['status']=='fenced' and target['client_ids'], target  # the command wrote the file and kept the status
PY
  assert_clean
}

@test 'WP6 fix1 destroyed target removal keeps surviving ops refs' {
  wp6_config ops
  wp6_second_target removed
  run boot trust --target beta --vault-subscription "$VAULT_SUB" --subscription "$TARGET_SUB" --resource-group rg-second --location example-region --remove-target --apply
  [ "$status" -eq 0 ]
  # Read twice to prove that no VM is left: first, and again right before the apply. Never read for approval tags.
  [ "$(grep -cF 'vm list --resource-group rg-second' "$CALLS")" -eq 2 ]
  python3 - <<'PY'
import json, os
from pathlib import Path
v=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/instance.tfvars.json').read_text())
assert set(v['targets'])=={'primary'} and len(v['workflow_refs']['ops'])==4
PY
  assert_clean
}

@test 'WP6 fix1 new target without a VM finishes trust and stages no caller' {
  wp6_config ops
  wp6_second_target active
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'config/instance.tfvars.json'; v=json.loads(p.read_text()); del v['targets']['beta']; p.write_text(json.dumps(v))
PY
  run boot trust --target beta --vault-subscription "$VAULT_SUB" --subscription "$TARGET_SUB" --resource-group rg-second --location example-region --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'Target beta has no live sf-approved-sha; callers cannot be staged'* ]]
  [[ "$output" == *'vCPU headroom:'*'"available": 16'*'"available": 12'* && "$output" == *'Cost headroom:'* ]]
  [ ! -f "$SF_INSTANCE_DIR/.github/workflows/ph-ops.yml" ]
  run trust --apply
  [ "$status" -eq 0 ]
  assert_clean
}

@test 'WP6 fix1 ambiguous VM inventory still refuses before apply' {
  wp6_config ops
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); v=json.loads(p.read_text()); v['vm_count']=2; p.write_text(json.dumps(v))
PY
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Expected exactly one live target VM'* ]]
  refute_match 'assignment create|^terraform ' "$CALLS"
}

@test 'WP6 fix1 missing release on first matching tag checks next tag' {
  wp6_config ops
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); v=json.loads(p.read_text()); v['release_shas']=['a'*40,'a'*40]; v['release_status']={'v1.0.0':404}; p.write_text(json.dumps(v))
PY
  run trust --apply
  [ "$status" -eq 0 ]
  grep -F '/releases/tags/v1.0.1' "$CALLS"
  assert_clean
}

@test 'WP6 fix1 release lookup fails closed on HTTP errors other than 404' {
  wp6_config ops
  for code in 403 500; do
    python3 - "$code" <<'PY'
import json, os, sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); v=json.loads(p.read_text()); v['release_shas']=['a'*40,'a'*40]; v['release_status']={'v1.0.0':int(sys.argv[1])}; p.write_text(json.dumps(v))
PY
    run trust --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'release metadata read failed'* ]]
  done
  refute_match '/releases/tags/v1.0.1|assignment create|^terraform ' "$CALLS"
}

@test 'WP6 fix1 probe refuses job IDs colliding after environment expansion' {
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'config/instance.tfvars.json'; v=json.loads(p.read_text())
source='example-org/example-instance/.github/workflows/'
v['workflow_refs']={'deploy':{'a':source+'ph-move.yml@'+'a'*40,'a-restore':source+'ph-deploy.yml@'+'b'*40}}
p.write_text(json.dumps(v))
PY
  run boot oidc-probe --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Credential keys collide after environment expansion'* ]]
  refute_match 'GH_BODY|/git/trees/|/contents/|/pulls' "$CALLS"
}

@test 'WP6 fix1 target with no resource group approves nothing' {
  wp6_config ops
  wp6_second_target active
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); v=json.loads(p.read_text()); v['missing_rgs']=['rg-second']; p.write_text(json.dumps(v))
PY
  run trust --apply
  [ "$status" -eq 0 ]
  refute_match 'vm list --resource-group rg-second' "$CALLS"
  assert_clean
}

assert_no_trust_mutation() {
  refute_match '^terraform .* apply|^az .* (create|update|delete|register|set) |^az rest --method (post|put|patch|delete)' "$CALLS"
  cmp "$FAKE_DB" "$BATS_TEST_TMPDIR/cloud-before"
  cmp "$SF_INSTANCE_DIR/config/instance.tfvars.json" "$BATS_TEST_TMPDIR/vars-before"
}

@test 'WP6 fix2 new target VM without valid approval refuses before any mutation' {
  wp6_config ops
  wp6_second_target active
  python3 - <<'PY'
import json, os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR'])
p=home/'config/instance.tfvars.json'; v=json.loads(p.read_text()); del v['targets']['beta']; p.write_text(json.dumps(v))
p=Path(os.environ['FAKE_DB']); v=json.loads(p.read_text()); v['empty_vm_rgs']=[]
v['vm_ids']={'rg-second':'/mock/virtualMachines/beta'}; p.write_text(json.dumps(v))
PY
  for approval in missing invalid; do
    python3 - "$approval" <<'PY'
import json, os, sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); v=json.loads(p.read_text())
v['vm_tags']={'/mock/virtualMachines/beta': {} if sys.argv[1]=='missing' else {'sf-approved-sha':'invalid'}}
p.write_text(json.dumps(v))
PY
    cp "$FAKE_DB" "$BATS_TEST_TMPDIR/cloud-before"
    cp "$SF_INSTANCE_DIR/config/instance.tfvars.json" "$BATS_TEST_TMPDIR/vars-before"
    cp "$SF_INSTANCE_DIR/config/targets/beta.json" "$BATS_TEST_TMPDIR/target-before"
    : > "$CALLS"
    run boot trust --target beta --vault-subscription "$VAULT_SUB" --subscription "$TARGET_SUB" --resource-group rg-second --location example-region --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'Target beta has no live sf-approved-sha; callers cannot be staged'* ]]
    assert_no_trust_mutation
    cmp "$SF_INSTANCE_DIR/config/targets/beta.json" "$BATS_TEST_TMPDIR/target-before"
  done
}

@test 'WP6 fix2 removal of sole ops SHA approver refuses without mutation' {
  wp6_config ops
  wp6_second_target removed
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); v=json.loads(p.read_text())
v['empty_vm_rgs']=[]; v['target_tags']={}
v['vm_ids']={'rg-second':'/mock/virtualMachines/beta'}
v['vm_tags']={'/mock/virtualMachines/beta':{'sf-approved-sha':'a'*40}}
p.write_text(json.dumps(v))
PY
  cp "$FAKE_DB" "$BATS_TEST_TMPDIR/cloud-before"
  cp "$SF_INSTANCE_DIR/config/instance.tfvars.json" "$BATS_TEST_TMPDIR/vars-before"
  run boot trust --target beta --vault-subscription "$VAULT_SUB" --subscription "$TARGET_SUB" --resource-group rg-second --location example-region --remove-target --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Stale ops SHAs'* ]]
  for workflow in ph-ops ph-power ph-cost-guard ph-backup-verify; do
    [[ "$output" == *"workflow_refs.ops.$workflow = \"example-org/example-instance/.github/workflows/$workflow.yml@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\""* ]]
  done
  refute_match 'vm list --resource-group rg-second' "$CALLS"
  assert_no_trust_mutation
}

@test 'WP6 fix3 gate handoff collects one authorized pin per run and federation requires both' {
  wp6_config gate-run
  gate_run_fixture a 41
  run boot oidc-probe --gate-run 41 --apply
  [ "$status" -eq 0 ]
  python3 - <<'PYTEST'
import json,os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']); p=home/'config/instance.tfvars.json'; v=json.loads(p.read_text())
refs=v['workflow_refs']['plan']; refs['renamed-gate']=refs.pop('sf-merge-gate'); refs['sf-merge-gate']=refs['renamed-gate'].rsplit('@',1)[0]+'@'+'b'*40
p.write_text(json.dumps(v))
c=json.loads((home/'config/receipts/oidc.json').read_text())
assert {r['job_workflow_ref'] for r in c['claims']['plan'].values() if '/sf-merge-gate.yml@' in r['job_workflow_ref']}=={refs['renamed-gate']}
PYTEST
  run boot --print-subject
  [ "$status" -eq 1 ]
  [[ "$output" == *'has no recorded claim; run oidc-probe --gate-run'* ]]
  refute_match 'assignment create|^terraform |GH_BODY' "$CALLS"
  gate_run_fixture b 42
  run boot oidc-probe --gate-run 42 --apply
  [ "$status" -eq 0 ]
  run boot --print-subject
  [ "$status" -eq 0 ]
  python3 - <<'PYTEST'
import json,os
from pathlib import Path
c=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/oidc.json').read_text())
assert {r['job_workflow_ref'].rsplit('@',1)[1] for r in c['claims']['plan'].values() if '/sf-merge-gate.yml@' in r['job_workflow_ref']}=={'a'*40,'b'*40}
PYTEST
  refute_match 'assignment create|^terraform |GH_BODY' "$CALLS"
}

@test 'WP6 fix3 callers reuse preflight release after apply even if release reads fail' {
  wp6_config ops
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); cloud=json.loads(p.read_text()); cloud['fail_release_after_apply']=True; p.write_text(json.dumps(cloud))
PY
  run trust --apply
  [ "$status" -eq 0 ]
  [ "$(grep -c '/releases/tags/' "$CALLS")" -eq 1 ]
  python3 - <<'PY'
import json, os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR'])
assert json.loads((home/'config/targets/primary.json').read_text())['status']=='active'
assert json.loads(Path(os.environ['FAKE_DB']).read_text())['applies']>0
for workflow in ('ph-ops','ph-power','ph-cost-guard','ph-backup-verify'):
 text=(home/'.github/workflows'/(workflow+'.yml')).read_text()
 assert 'uses: example-org/example-instance/.github/workflows/'+workflow+'.yml@'+'a'*40+' # v1.0.0' in text
PY
  assert_clean
}

@test 'WP6 fix3 annotated tag fixture has a distinct object and peels to the approved commit' {
  wp6_config annotated
  run gh api repos/example-org/example-instance/git/ref/tags/v1.0.0
  [ "$status" -eq 0 ]
  local tag_sha
  tag_sha=$(python3 -c 'import json,sys; c=json.loads(sys.argv[1]); assert c["object"]["type"]=="tag"; assert c["object"]["sha"]!="a"*40; print(c["object"]["sha"])' "$output")
  run gh api "repos/example-org/example-instance/git/tags/$tag_sha"
  [ "$status" -eq 0 ]
  python3 -c 'import json,sys; assert json.loads(sys.argv[1])["object"]=={"type":"commit","sha":"a"*40}' "$output"
  run trust --apply
  [ "$status" -eq 0 ]
  grep -F "/git/tags/$tag_sha" "$CALLS"
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); cloud=json.loads(p.read_text()); cloud['annotated']=False; p.write_text(json.dumps(cloud))
PY
  run gh api repos/example-org/example-instance/git/ref/tags/v1.0.0
  [ "$status" -eq 0 ]
  python3 -c 'import json,sys; assert json.loads(sys.argv[1])["object"]=={"type":"commit","sha":"a"*40}' "$output"
}

# Canonical caller fixtures use the shared grammar; assertions retain literal
# byte spans so staging cannot rewrite an unrelated target during handoff.
wp6_caller_fixture() {
  python3 - "$1" <<'PYCALLER'
import base64, json, os, sys
from pathlib import Path
sys.path.insert(0,str(Path(os.environ['WP6_CALLER_TOOLS']).resolve()))
from sfwf import callers
mode=sys.argv[1]
p=Path(os.environ['FAKE_DB']); cloud=json.loads(p.read_text())
for file in callers.CALLERS:
 text=callers.header(file)
 entry=("  target-other:\n    if: inputs.target == '' || inputs.target == 'other'\n    permissions:\n"
        "      contents: read\n      id-token: write\n    uses: example-org/example-instance/.github/workflows/"
        +file+'@'+'b'*40+' # v0.9.0\n    with:\n      target: other\n'
        +''.join(f'      {key}: {value}\n' for key,value in callers.WITH[file]))
 if mode=='old-entry':entry=entry.replace("    if: inputs.target == '' || inputs.target == 'other'\n",'')
 if mode=='old-header':text='name: obsolete\non: workflow_dispatch\npermissions: {}\njobs:\n'
 cloud['files']['.github/workflows/'+file]=base64.b64encode((text+entry).encode()).decode()
 (Path(os.environ['BATS_TEST_TMPDIR'])/(file+'.entry')).write_text(entry)
p.write_text(json.dumps(cloud))
PYCALLER
}

@test 'WP6 ops callers stage the exact shared headers stanzas and configured fork source' {
  wp6_config ops
  run trust --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'CODEOWNER review'* ]]
  python3 - <<'PYCALLER'
import ast, json, os, sys
from pathlib import Path
root=Path(os.environ['WP6_CALLER_TOOLS']).resolve().parent
sys.path.insert(0,str(root/'tools'))
from sfwf import callers
nodes=ast.parse((root/'bootstrap/bootstrap.py').read_text()).body
permissions=ast.literal_eval(next(n.value for n in nodes if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='OPS_CALLER_PERMISSIONS' for t in n.targets)))
home=Path(os.environ['SF_INSTANCE_DIR']); source=json.loads((home/'bootstrap.json').read_text())['source_repo']
assert source=='example-org/example-instance'
for file in callers.CALLERS:
 expected=(callers.header(file)+"  target-primary:\n    if: inputs.target == '' || inputs.target == 'primary'\n    permissions:\n"
           +''.join(f'      {key}: {level}\n' for key,level in sorted(permissions[file].items()))
           +f'    uses: {source}/.github/workflows/{file}@'+ 'a'*40+' # v1.0.0\n    with:\n      target: primary\n'
           +''.join(f'      {key}: {value}\n' for key,value in callers.WITH[file]))
 text=(home/'.github/workflows'/file).read_text()
 assert text==expected,(file,text,expected)
 jobs=callers.parse(text,file,source=source)
 assert len(jobs)==1 and jobs[0].target=='primary'
 if file=='ph-power.yml':assert 'schedule:' not in text
 else:assert "cron: '"+callers.SCHEDULES[file]+"'" in text
PYCALLER
  refute_match 'PUT repos/sample/instance/contents/.github/workflows/ph-' "$CALLS"
  assert_clean
}

@test 'WP6 ops callers refuse an old entry with its file and name before staging' {
  wp6_config ops
  wp6_caller_fixture old-entry
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'ph-ops.yml entry target-other'* ]]
  for workflow in ph-ops ph-power ph-cost-guard ph-backup-verify; do
    [ ! -e "$SF_INSTANCE_DIR/.github/workflows/$workflow.yml" ]
  done
  refute_match 'PUT repos/sample/instance/contents/.github/workflows/ph-' "$CALLS"
  assert_clean
}

@test 'WP6 ops callers restage outdated headers and preserve other entry bytes' {
  wp6_config ops
  wp6_caller_fixture old-header
  run trust --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'header restaged for CODEOWNER review'* ]]
  python3 - <<'PYCALLER'
import os,sys
from pathlib import Path
sys.path.insert(0,str(Path(os.environ['WP6_CALLER_TOOLS']).resolve()))
from sfwf import callers
for file in callers.CALLERS:
 text=(Path(os.environ['SF_INSTANCE_DIR'])/'.github/workflows'/file).read_text()
 jobs=callers.parse(text,file,source='example-org/example-instance')
 other=next(job for job in jobs if job.target=='other')
 assert ''.join(text.splitlines(keepends=True)[other.start:other.end])==(Path(os.environ['BATS_TEST_TMPDIR'])/(file+'.entry')).read_text()
 assert text.startswith(callers.header(file))
 assert {job.target for job in jobs}=={'primary','other'}
PYCALLER
  refute_match 'PUT repos/sample/instance/contents/.github/workflows/ph-' "$CALLS"
  assert_clean
}

@test 'WP6 ops caller source and release refusals name the file and target before writes' {
  wp6_config ops
  python3 - <<'PYCALLER'
import copy, importlib.util, os
from pathlib import Path
from unittest import mock
root=Path(os.environ['WP6_CALLER_TOOLS']).resolve().parent
spec=importlib.util.spec_from_file_location('caller_bootstrap',root/'bootstrap/bootstrap.py')
b=importlib.util.module_from_spec(spec);spec.loader.exec_module(b)
app=b.Bootstrap(b.parser().parse_args(['init','--apply','--instance-dir',os.environ['SF_INSTANCE_DIR'],'--org','example-org','--instance-repo','example-instance']))
refs={w:'example-org/example-instance/.github/workflows/'+w+'.yml@'+'a'*40 for w in ('ph-ops','ph-power','ph-cost-guard','ph-backup-verify')}
for case in ('source','release','release-null','release-error'):
 selected=copy.deepcopy(refs)
 if case=='source':selected['ph-ops']=selected['ph-ops'].replace('example-org/example-instance','agenticcodingops/software-factory')
 with mock.patch.object(app,'ops_caller_refs',return_value=selected),mock.patch.object(app,'release_for_sha',return_value=None if case=='release-null' else 'v1.0.0-rc.1',side_effect=b.Refusal('no published release') if case=='release-error' else None) as release,mock.patch.object(app,'gh') as gh,mock.patch.object(app,'save') as save:
  try:app.ops_callers('primary',selected,False)
  except b.Refusal as exc:
   assert 'ph-ops.yml' in str(exc) and 'target-primary' in str(exc),str(exc)
  else:raise AssertionError('invalid caller accepted: '+case)
  if case=='source':release.assert_not_called()
  gh.assert_not_called();save.assert_not_called()
PYCALLER
}

@test 'WP6 ops caller removal deletes exactly the shared parser span' {
  wp6_config ops
  wp6_caller_fixture old-header
  python3 - <<'PYCALLER'
import base64, importlib.util, json, os, sys
from pathlib import Path
from unittest import mock
root=Path(os.environ['WP6_CALLER_TOOLS']).resolve().parent
sys.path.insert(0,str(root/'tools'))
from sfwf import callers
spec=importlib.util.spec_from_file_location('caller_bootstrap',root/'bootstrap/bootstrap.py')
b=importlib.util.module_from_spec(spec);spec.loader.exec_module(b)
app=b.Bootstrap(b.parser().parse_args(['init','--apply','--instance-dir',os.environ['SF_INSTANCE_DIR'],'--org','example-org','--instance-repo','example-instance']))
texts={}
for file in callers.CALLERS:
 other=(Path(os.environ['BATS_TEST_TMPDIR'])/(file+'.entry')).read_text()
 primary=other.replace('target-other:','target-primary:').replace("inputs.target == 'other'","inputs.target == 'primary'").replace('target: other','target: primary')
 texts['.github/workflows/'+file]=callers.header(file)+primary+other
 def gh(path):
  if '/git/trees/' in path:return {'tree':[{'path':p} for p in texts],'truncated':False}
  key=path.split('/contents/',1)[1].split('?',1)[0]
  return {'content':base64.b64encode(texts[key].encode()).decode()}
with mock.patch.object(app,'gh',side_effect=gh),mock.patch.object(app,'release_for_sha') as release:
 app.ops_callers('primary',{},True)
 release.assert_not_called()
for file in callers.CALLERS:
 other=(Path(os.environ['BATS_TEST_TMPDIR'])/(file+'.entry')).read_text()
 text=(Path(os.environ['SF_INSTANCE_DIR'])/'.github/workflows'/file).read_text()
 assert text==callers.header(file)+other
 assert [job.target for job in callers.parse(text,file,source='example-org/example-instance')]==['other']
PYCALLER
}

# Shared setup for ruleset acceptance; all API calls remain fixture-only.
ruleset_team() {
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text())
d['teams']={'example-release-team': 3}; p.write_text(json.dumps(d))
PY
}
ruleset_boot() {
  forget_source
  boot rulesets --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" "$@"
}
no_ruleset_write() {
  refute_match -- '--method (POST|PUT|PATCH|DELETE)|GH_BODY' "$CALLS"
  [ ! -f "$SF_INSTANCE_DIR/config/receipts/rulesets.json" ]
}

@test 'rulesets apply all five payloads in order and write the stem-keyed receipt' {
  ruleset_team
  run ruleset_boot --release-team example-release-team --apply
  [ "$status" -eq 0 ]
  [[ "$output" != *'NOT APPLIED'* ]]
  python3 -I - "$WP6_CALLER_TOOLS" <<'PY'
import json, os, sys
from pathlib import Path
sys.path.insert(0,sys.argv[1]); from sfwf import gate
home=Path(os.environ['SF_INSTANCE_DIR']); d=json.loads(Path(os.environ['FAKE_DB']).read_text())
r=gate.load_receipt(json.loads((home/'config/receipts/rulesets.json').read_text()))
stems=['public-repo','org-merge-gate','instance-repo','org-release-notes-gate','public-release-tags']
assert r['rulesets']==dict(zip(stems,[1,1,1,2,2]))
lines=Path(os.environ['CALLS']).read_text().splitlines()
bodies=[json.loads(line.removeprefix('GH_BODY ')) for line in lines if line.startswith('GH_BODY ')]
assert [b['name'] for b in bodies]==['software-factory-main','software-factory-instance-merge-gate','software-factory-instance-main','software-factory-release-notes-gate','software-factory-release-tags']
for endpoint,store in d['rulesets'].items():
 for key in store:
  assert any('--method GET '+endpoint+'/'+key+' ' in line for line in lines)
for line in lines:
 if '--method GET repos/' in line and '/rulesets?' in line: assert 'includes_parents=false' in line
body=d['rulesets']['orgs/sample/rulesets']['1']
rule=dict(body['rules'][0],ruleset_source_type='Organization',ruleset_id=body['id'])
def get(path):
 if path=='/repos/sample/instance': return {'default_branch':'main'}
 assert path=='/repos/sample/instance/rules/branches/main?per_page=100&page=1', path
 return [rule]
assert gate.rule_active('sample/instance',r,get)
rule['ruleset_id']+=1
assert not gate.rule_active('sample/instance',r,get)
assert json.loads((home/'bootstrap.json').read_text())['release_team']=='example-release-team'
PY
  : > "$CALLS"
  run ruleset_boot --release-team example-release-team --apply
  [ "$status" -eq 0 ]
  refute_match -- '--method POST' "$CALLS"
  : > "$CALLS"
  run ruleset_boot --apply
  [ "$status" -eq 0 ]
  [[ "$output" != *'SKIPPED'* ]]
  grep -F -- '--method GET repos/sample/source/rulesets/2 ' "$CALLS"
  refute_match -- '--method POST' "$CALLS"
}

@test 'rulesets --external-source manages only the instance repository of someone who does not own the source' {
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text())
# No rights on the source repository's rulesets or on any organization's rulesets.
d['forbidden']=['repos/sample/source/rulesets','orgs/']; p.write_text(json.dumps(d))
PY
  run ruleset_boot --external-source --release-team example-release-team --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'takes no release team'* ]]
  run ruleset_boot --external-source
  [ "$status" -eq 0 ]
  [ "$(printf '%s\n' "$output" | grep -c 'APPLY gh api --method POST')" -eq 1 ]
  [[ "$output" != *'NOTICE the merge gate accepts only'* ]]
  no_ruleset_write
  run ruleset_boot --external-source --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'EXTERNAL SOURCE: only instance-repo is managed'* ]]
  refute_match -- '--method (POST|PUT|PATCH|DELETE) (orgs/|repos/sample/source)' "$CALLS"
  python3 -I - "$WP6_CALLER_TOOLS" <<'PY'
import json, os, sys
from pathlib import Path
sys.path.insert(0,sys.argv[1]); from sfwf import gate
home=Path(os.environ['SF_INSTANCE_DIR'])
r=gate.load_receipt(json.loads((home/'config/receipts/rulesets.json').read_text()))
assert set(r['rulesets'])=={'instance-repo'} and 'solo_operator' not in r
assert json.loads((home/'bootstrap.json').read_text())['external_source'] is True
assert json.loads(Path(os.environ['FAKE_DB']).read_text())['rulesets']['repos/sample/instance/rulesets']['1']['bypass_actors']==[]
PY
  # The choice is recorded, so the check needs no flag.
  run ruleset_boot --check
  [ "$status" -eq 0 ]
  [ "$(printf '%s\n' "$output" | grep -c ': match$')" -eq 1 ]
}

# json_edit FILE CODE: run CODE with the parsed file as d and save it.
json_edit() {
  python3 - "$1" "$2" <<'PY'
import json,sys
from pathlib import Path
p=Path(sys.argv[1]); d=json.loads(p.read_text()); exec(sys.argv[2]); p.write_text(json.dumps(d))
PY
}
solo_reviewer() { json_edit "$SF_INSTANCE_DIR/bootstrap.json" "d['reviewer']='$1'"; }
solo_start() {
  solo_reviewer operator
  run ruleset_boot --external-source --solo-operator --apply
  [ "$status" -eq 0 ]
}
solo_assert() {
  python3 -I - "$1" "$BATS_TEST_DIRNAME/../../rulesets/instance-repo.json" <<'PY'
import json, os, sys
from pathlib import Path
solo=sys.argv[1]=='on'; home=Path(os.environ['SF_INSTANCE_DIR'])
store=json.loads(Path(os.environ['FAKE_DB']).read_text())['rulesets']
assert set(k for k,v in store.items() if v)=={'repos/sample/instance/rulesets'}, store
body=store['repos/sample/instance/rulesets']['1']
want=dict(json.loads(Path(sys.argv[2]).read_text()),enforcement='active',id=1)
if solo: want['bypass_actors']=[{'actor_id':1,'actor_type':'User','bypass_mode':'pull_request'}]
assert body==want, body
assert json.loads((home/'bootstrap.json').read_text()).get('solo_operator')==(True if solo else None)
assert json.loads((home/'config/receipts/rulesets.json').read_text()).get('solo_operator')==(1 if solo else None)
PY
}

@test 'rulesets --solo-operator adds only the operator as a pull request bypass and records the choice' {
  solo_reviewer Operator
  cp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/config-before"
  run ruleset_boot --external-source
  [ "$status" -eq 0 ]
  [[ "$output" == *"NOTICE nobody can approve the operator's own pull requests"* ]]
  run ruleset_boot --external-source --solo-operator
  [ "$status" -eq 0 ]
  [[ "$output" == *'SOLO OPERATOR: operator can merge pull requests in sample/instance without an approval; nobody else can'* ]]
  [[ "$output" != *'NOTICE nobody can approve'* ]]
  no_ruleset_write
  refute_match solo_operator "$SF_INSTANCE_DIR/bootstrap.json"
  run ruleset_boot --external-source --solo-operator --apply
  [ "$status" -eq 0 ]
  solo_assert on
  # The choice is recorded: later runs need no flag and change nothing.
  : > "$CALLS"
  run ruleset_boot --apply
  [ "$status" -eq 0 ]
  refute_match -- '--method (POST|PUT|PATCH|DELETE)' "$CALLS"
  solo_assert on
  run ruleset_boot --check
  [ "$status" -eq 0 ]
  [[ "$output" == *'instance-repo: match'* && "$output" == *'solo-operator: match'* ]]
}

@test 'rulesets --check reports solo operator drift in either direction' {
  local config="$SF_INSTANCE_DIR/bootstrap.json" receipt="$SF_INSTANCE_DIR/config/receipts/rulesets.json" scenario line
  local actors="d['rulesets']['repos/sample/instance/rulesets']['1']['bypass_actors']"
  solo_start
  cp "$FAKE_DB" "$BATS_TEST_TMPDIR/applied"
  cp "$config" "$BATS_TEST_TMPDIR/solo-config"
  cp "$receipt" "$BATS_TEST_TMPDIR/solo-receipt"
  for scenario in none removed account mode extra unrecorded receipt-only strict-with-bypass; do
    cp "$BATS_TEST_TMPDIR/applied" "$FAKE_DB"
    cp "$BATS_TEST_TMPDIR/solo-config" "$config"
    cp "$BATS_TEST_TMPDIR/solo-receipt" "$receipt"
    line='instance-repo: drift'
    case "$scenario" in
      removed) json_edit "$FAKE_DB" "$actors=[]" ;;
      account) json_edit "$FAKE_DB" "${actors}[0]['actor_id']=9" ;;
      mode) json_edit "$FAKE_DB" "${actors}[0]['bypass_mode']='always'" ;;
      extra) json_edit "$FAKE_DB" "$actors.append({'actor_id':None,'actor_type':'OrganizationAdmin','bypass_mode':'pull_request'})" ;;
      unrecorded) json_edit "$config" "d.pop('solo_operator')"; line='solo-operator: drift' ;;
      receipt-only) json_edit "$receipt" "d.pop('solo_operator')"; line='solo-operator: drift' ;;
      strict-with-bypass) json_edit "$config" "d.pop('solo_operator')"; json_edit "$receipt" "d.pop('solo_operator')" ;;
    esac
    : > "$CALLS"
    run ruleset_boot --check
    if [ "$scenario" = none ]; then [ "$status" -eq 0 ]; else
      [ "$status" -eq 1 ]
      [[ "$output" == *"$line"* ]]
    fi
    refute_match -- '--method (POST|PUT|PATCH|DELETE)' "$CALLS"
  done
  # Without the recorded choice, the next apply removes the bypass.
  run ruleset_boot --apply
  [ "$status" -eq 0 ]
  solo_assert off
}

@test 'rulesets --apply needs a flag when the two records of the solo operator choice differ' {
  local config="$SF_INSTANCE_DIR/bootstrap.json" receipt="$SF_INSTANCE_DIR/config/receipts/rulesets.json" mode
  solo_differs() {
    : > "$CALLS"
    for mode in '' --apply; do
      run ruleset_boot $mode
      [ "$status" -eq 1 ]
      [[ "$output" == *'record different solo operator choices'* ]]
    done
    refute_match -- '--method (POST|PUT|PATCH|DELETE)' "$CALLS"
  }
  # A merged pull request can change bootstrap.json without a CODEOWNER, so it must not turn the bypass on.
  solo_reviewer operator
  run ruleset_boot --external-source --apply
  [ "$status" -eq 0 ]
  json_edit "$config" "d['solo_operator']=True"
  solo_differs
  run ruleset_boot --no-solo-operator --apply
  [ "$status" -eq 0 ]
  solo_assert off
  # Nor may a later run silently drop the choice or move it to another account.
  solo_start
  json_edit "$config" "d.pop('solo_operator')"
  solo_differs
  json_edit "$config" "d['solo_operator']=True"
  json_edit "$receipt" "d['solo_operator']=9"
  solo_differs
  run ruleset_boot --solo-operator --apply
  [ "$status" -eq 0 ]
  solo_assert on
}

@test 'rulesets --solo-operator refuses other setups before any write' {
  local config="$SF_INSTANCE_DIR/bootstrap.json" reviewer
  solo_refused() {
    local message="$1"; shift
    : > "$CALLS"
    run ruleset_boot "$@"
    [ "$status" -eq 1 ]
    [[ "$output" == *"$message"* ]]
    refute_match -- '--method (POST|PUT|PATCH|DELETE)' "$CALLS"
    refute_match '"solo_operator"' "$config"
  }
  # A flag cannot stand in for the reviewers that init recorded and wrote to CODEOWNERS.
  solo_refused 'the only recorded reviewer' --external-source --solo-operator --reviewer operator --apply
  for reviewer in first operator,second first,second ''; do
    solo_reviewer "$reviewer"
    solo_refused 'the only recorded reviewer' --external-source --solo-operator --apply
  done
  solo_reviewer operator
  solo_refused '--solo-operator needs --external-source' --solo-operator --apply
  solo_refused 'takes no release team' --external-source --solo-operator --release-team example-release-team --apply
  solo_refused 'leave out --solo-operator' --external-source --solo-operator --check
  json_edit "$FAKE_DB" "d['user_id']=None"
  solo_refused 'Operator account ID is unresolved' --external-source --solo-operator --apply
  json_edit "$FAKE_DB" "d.pop('user_id')"
  [ ! -f "$SF_INSTANCE_DIR/config/receipts/rulesets.json" ]
  run boot init --solo-operator
  [ "$status" -eq 1 ]
  [[ "$output" == *'--solo-operator applies to rulesets mode only'* ]]
  # The merge gate has no bypass, so an instance that uses it cannot opt in.
  ruleset_team
  run ruleset_boot --release-team example-release-team --apply
  [ "$status" -eq 0 ]
  json_edit "$config" "d.pop('release_team')"
  solo_refused 'already manages source-side rulesets' --external-source --solo-operator --apply
}

@test 'rulesets --no-solo-operator restores the strict ruleset when a second person joins' {
  local config="$SF_INSTANCE_DIR/bootstrap.json"
  solo_start
  run carveout_boot --reviewer operator,second
  [ "$status" -eq 0 ]
  [[ "$output" == *'then run rulesets --no-solo-operator --apply'* ]]
  solo_reviewer operator,second
  : > "$CALLS"
  for mode in --check --apply; do
    run ruleset_boot "$mode"
    [ "$status" -eq 1 ]
    [[ "$output" == *'rulesets --no-solo-operator --apply if a second person reviews now'* ]]
  done
  refute_match -- '--method (POST|PUT|PATCH|DELETE)' "$CALLS"
  # An interrupted opt-out leaves the strict choice on record, so no later run adds the bypass again.
  export BAD_RULESET=1
  run ruleset_boot --no-solo-operator --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Full ruleset readback mismatch'* ]]
  refute_match '"solo_operator"' "$config"
  unset BAD_RULESET
  run ruleset_boot --check
  [ "$status" -eq 1 ]
  [[ "$output" == *'solo-operator: drift'* ]]
  run ruleset_boot --no-solo-operator --apply
  [ "$status" -eq 0 ]
  solo_assert off
  run ruleset_boot --check
  [ "$status" -eq 0 ]
  [[ "$output" != *'solo-operator'* ]]
}

@test 'rulesets --external-source refuses an instance that already manages source rulesets' {
  ruleset_team
  run ruleset_boot --release-team example-release-team --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'bootstrap.json'; c=json.loads(p.read_text()); c.pop('release_team'); p.write_text(json.dumps(c))
PY
  cp "$SF_INSTANCE_DIR/config/receipts/rulesets.json" "$BATS_TEST_TMPDIR/receipt-before"
  : > "$CALLS"
  run ruleset_boot --external-source --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'already manages source-side rulesets'* ]]
  refute_match -- '--method (POST|PUT|PATCH|DELETE)' "$CALLS"
  cmp "$SF_INSTANCE_DIR/config/receipts/rulesets.json" "$BATS_TEST_TMPDIR/receipt-before"
  run boot init --external-source
  [ "$status" -eq 1 ]
  [[ "$output" == *'applies to rulesets mode only'* ]]
}

@test 'rulesets dry-run renders all five payloads and writes nothing' {
  ruleset_team
  forget_source  # ruleset_boot forgets the source too; compare against that file
  cp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/config-before"
  run ruleset_boot --release-team example-release-team
  [ "$status" -eq 0 ]
  [ "$(printf '%s\n' "$output" | grep -c 'APPLY gh api --method POST')" -eq 5 ]
  # The fixture's source is not upstream, so its merge gate would refuse every pull request.
  [[ "$output" == *'NOTICE the merge gate accepts only agenticcodingops/software-factory'*'use --external-source'* ]]
  no_ruleset_write
  cmp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/config-before"
}

@test 'rulesets notes gate refuses a blob mismatch and a non-ancestor commit' {
  for scenario in blob behind diverged unresolved; do
    ruleset_reset
    ruleset_team
    python3 - "$scenario" <<'PY'
import json, os, sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); scenario=sys.argv[1]
if scenario=='blob': d['notes_blob']='b'*40
elif scenario=='unresolved': d['notes_commit']='bad'
else: d['notes_compare']=scenario
p.write_text(json.dumps(d))
PY
    : > "$CALLS"
    run ruleset_boot --release-team example-release-team --apply
    [ "$status" -eq 1 ]
    case "$scenario" in
      blob) [[ "$output" == *'release-notes workflow at main differs from the reviewed pin'* ]] ;;
      unresolved) [[ "$output" == *'release-notes workflow commit is unresolved'* ]] ;;
      *) [[ "$output" == *'release-notes workflow changed after the release tag; cut a new release'* ]] ;;
    esac
    no_ruleset_write
  done
  ruleset_reset
  ruleset_team
  python3 - <<'PY'
import json, os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); d['notes_compare']='identical'; p.write_text(json.dumps(d))
PY
  run ruleset_boot --release-team example-release-team --apply
  [ "$status" -eq 0 ]
  # Isolate malformed pins from the working tree and other Bats tests.
  python3 - "$BATS_TEST_DIRNAME/../.." "$BATS_TEST_TMPDIR/checkout/hosting/paperclip-hermes" <<'PY'
import shutil,sys
from pathlib import Path
source,dest=map(Path,sys.argv[1:])
for name in ('bootstrap','rulesets','tools/sfwf'):
 shutil.copytree(source/name,dest/name,ignore=shutil.ignore_patterns('__pycache__'))
p=dest/'terraform/modules/trust'; p.mkdir(parents=True)
shutil.copy(source/'terraform/modules/trust/federation-allowlist.json',p)
PY
  bootstrap="$BATS_TEST_TMPDIR/checkout/hosting/paperclip-hermes/bootstrap/sf-bootstrap.sh"
  for scenario in blob empty path; do
    ruleset_reset
    ruleset_team
    python3 - "$scenario" "$BATS_TEST_TMPDIR/checkout/hosting/paperclip-hermes/rulesets/org-release-notes-gate.pin.json" <<'PY'
import json,sys
from pathlib import Path
p=Path(sys.argv[2]); d=json.loads(p.read_text())
d.update(blob_sha='a'*40,path='.github/workflows/release-notes-gate.yml')
if sys.argv[1]=='blob': d['blob_sha']='bad'
else: d['path']='' if sys.argv[1]=='empty' else '.github/workflows/other.yml'
p.write_text(json.dumps(d))
PY
    : > "$CALLS"
    run ruleset_boot --release-team example-release-team --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'release-notes workflow pin is unresolved'* ]]
    no_ruleset_write
  done
}

@test 'rulesets notes gate renders the resolved commit, source ID and selector union' {
  ruleset_team
  run ruleset_boot --release-team example-release-team --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text())
r=d['rulesets']['orgs/sample/rulesets']['2']
assert r['rules'][0]['parameters']['workflows'][0]['sha']=='c'*40
assert r['rules'][0]['parameters']['workflows'][0]['repository_id']==9
assert r['enforcement']=='active'
assert r['conditions']['repository_name']['include']==['source']
r['conditions']['repository_name']['include']=['other']
p.write_text(json.dumps(d))
PY
  run ruleset_boot --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); r=d['rulesets']['orgs/sample/rulesets']['2']
assert r['conditions']['repository_name']['include']==['other','source']
r['conditions']['repository_name']['exclude']=['source']; p.write_text(json.dumps(d))
PY
  rm "$SF_INSTANCE_DIR/config/receipts/rulesets.json"
  : > "$CALLS"
  run ruleset_boot --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'source repository is excluded'* ]]
  no_ruleset_write
}

@test 'rulesets release tags are skipped without a team and require a resolvable nonzero team' {
  run ruleset_boot --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'SKIPPED public-release-tags: no release team configured (pass --release-team SLUG once the dedicated release team exists; see rulesets/README.md)'* ]]
  python3 -I - "$WP6_CALLER_TOOLS" <<'PY'
import json,os,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1]); from sfwf import gate
home=Path(os.environ['SF_INSTANCE_DIR']); r=gate.load_receipt(json.loads((home/'config/receipts/rulesets.json').read_text()))
assert set(r['rulesets'])==gate.RULESET_STEMS-{'public-release-tags'}
d=json.loads(Path(os.environ['FAKE_DB']).read_text())
assert not any(r['target']=='tag' for store in d['rulesets'].values() for r in store.values())
PY
  for scenario in malformed unknown zero bool; do
    ruleset_reset
    python3 - "$scenario" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text())
d['teams']={} if sys.argv[1]=='unknown' else {'example-release-team': True if sys.argv[1]=='bool' else 0}
p.write_text(json.dumps(d))
PY
    slug=example-release-team
    if [ "$scenario" = malformed ]; then slug='bad/team'; fi
    : > "$CALLS"
    run ruleset_boot --release-team "$slug" --apply
    [ "$status" -eq 1 ]
    if [ "$scenario" = malformed ]; then
      [ ! -s "$CALLS" ]
    elif [ "$scenario" = unknown ]; then
      [[ "$output" == *'release team example-release-team lookup failed'* ]]
    else
      [[ "$output" == *'release team example-release-team is unresolved'* ]]
    fi
    no_ruleset_write
  done
  for scenario in team-null admin-null wrong-id bool-id; do
    ruleset_reset
    ruleset_team
    run ruleset_boot --release-team example-release-team --apply
    [ "$status" -eq 0 ]
    python3 - "$scenario" <<'PY'
import json,os,sys,copy
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); r=copy.deepcopy(d['rulesets']['repos/sample/source/rulesets']['2'])
assert next(a['actor_id'] for a in r['bypass_actors'] if a['actor_type']=='Team')==3
if sys.argv[1].endswith('null'):
 for a in r['bypass_actors']:
  if a['actor_type']==('Team' if sys.argv[1]=='team-null' else 'OrganizationAdmin'): a['actor_id']=None
else: r['id']=True if sys.argv[1]=='bool-id' else 42
d['readback_overrides']={'repos/sample/source/rulesets/2':r}; p.write_text(json.dumps(d))
PY
    rm "$SF_INSTANCE_DIR/config/receipts/rulesets.json"
    run ruleset_boot --apply
    if [ "$scenario" = admin-null ]; then
      [ "$status" -eq 0 ]
    else
      [ "$status" -eq 1 ]
      [[ "$output" == *'Full ruleset readback mismatch'* ]]
      [ ! -f "$SF_INSTANCE_DIR/config/receipts/rulesets.json" ]
    fi
  done
}

@test 'rulesets manage every committed payload and announce none as not applied' {
  ruleset_team
  for mode in --dry-run --apply; do
    run ruleset_boot --release-team example-release-team "$mode"
    [ "$status" -eq 0 ]
    [[ "$output" != *'NOT APPLIED'* && "$output" != *'.pin.json'* ]]
  done
  python3 - "$BATS_TEST_DIRNAME/../../rulesets" <<'PY'
import json,os,sys
from pathlib import Path
d=json.loads(Path(os.environ['FAKE_DB']).read_text())
assert {r['name'] for store in d['rulesets'].values() for r in store.values()}=={json.loads(p.read_text())['name'] for p in Path(sys.argv[1]).glob('*.json') if not p.name.endswith('.pin.json')}
PY
}

@test 'rulesets check is read-only and reports match, drift, disabled and unreadable' {
  ruleset_team
  run ruleset_boot --release-team example-release-team --apply
  [ "$status" -eq 0 ]
  cp "$FAKE_DB" "$BATS_TEST_TMPDIR/applied"
  cp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/config-before"
  cp "$SF_INSTANCE_DIR/config/receipts/rulesets.json" "$BATS_TEST_TMPDIR/receipt-before"
  for scenario in match drift disabled unreadable unreadable-full hundred skipped recreated receipt-lacks receipt-invalid receipt-text receipt-list no-receipt; do
    cp "$BATS_TEST_TMPDIR/applied" "$FAKE_DB"
    cp "$BATS_TEST_TMPDIR/config-before" "$SF_INSTANCE_DIR/bootstrap.json"
    cp "$BATS_TEST_TMPDIR/receipt-before" "$SF_INSTANCE_DIR/config/receipts/rulesets.json"
    python3 - "$scenario" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); scenario=sys.argv[1]
if scenario=='drift': d['rulesets']['orgs/sample/rulesets']['1']['rules'][0]['parameters']['workflows'][0]['sha']='b'*40
if scenario=='disabled': d['rulesets']['repos/sample/instance/rulesets']['1']['enforcement']='disabled'
if scenario.startswith('unreadable'): d['forbidden']=['repos/sample/instance/rulesets' + ('/1' if scenario=='unreadable-full' else '?')]
rules=d['rulesets']['repos/sample/instance/rulesets']
if scenario=='hundred': d['rulesets']['repos/sample/instance/rulesets']={str(i):dict(rules['1'],id=i) for i in range(1,101)}
if scenario=='recreated': rules['5']=dict(rules.pop('1'),id=5)
p.write_text(json.dumps(d))
rp=Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/rulesets.json'; r=json.loads(rp.read_text())
if scenario=='receipt-lacks': r['rulesets'].pop('instance-repo')
if scenario=='receipt-invalid': r['rulesets']['instance-repo']=0
if scenario.startswith('receipt-'): rp.write_text({'receipt-text':'not JSON','receipt-list':'[]'}.get(scenario) or json.dumps(r))
if scenario=='no-receipt': rp.unlink()
if scenario=='skipped':
 p=Path(os.environ['SF_INSTANCE_DIR'])/'bootstrap.json'; c=json.loads(p.read_text()); c.pop('release_team'); p.write_text(json.dumps(c))
PY
    forget_source  # ruleset_boot forgets the source too; compare against that file
    cp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/check-config"
    rm -rf "$BATS_TEST_TMPDIR/check-receipts"
    cp -a "$SF_INSTANCE_DIR/config/receipts" "$BATS_TEST_TMPDIR/check-receipts"
    : > "$CALLS"
    run ruleset_boot --check
    if [[ "$scenario" == match || "$scenario" == no-receipt ]]; then
      [ "$status" -eq 0 ]
      [ "$(printf '%s\n' "$output" | grep -c ': match$')" -eq 5 ]
      if [ "$scenario" = no-receipt ]; then [[ "$output" == *'NOTICE no rulesets receipt: live ruleset IDs are not compared'* ]]; fi
    else
      [ "$status" -eq 1 ]
      case "$scenario" in
        drift) [[ "$output" == *'org-merge-gate: drift'* ]] ;;
        disabled) [[ "$output" == *'instance-repo: disabled'* ]] ;;
        unreadable*) [[ "$output" == *'instance-repo: unreadable'* && "$output" == *'public-release-tags: match'* ]] ;;
        hundred) [[ "$output" == *'NOTICE instance-repo is unreadable: Ruleset listing needs pagination: repos/sample/instance/rulesets'* && "$output" == *'instance-repo: unreadable'* ]] ;;
        skipped) [[ "$output" == *'public-release-tags: skipped'* && "$output" == *'did not match all five payloads; pass --release-team SLUG to check public-release-tags'* ]] ;;
        recreated|receipt-lacks) [[ "$output" == *'instance-repo: receipt-id-mismatch'* && "$output" == *'public-repo: match'* && "$output" == *'rerun rulesets --apply to record the live ruleset IDs'* ]] ;;
        receipt-invalid|receipt-text|receipt-list) [ "$(printf '%s\n' "$output" | grep -c ': receipt-id-mismatch$')" -eq 5 ] ;;
      esac
    fi
    refute_match -- '--method (POST|PUT|PATCH|DELETE)|GH_BODY|github.com user' "$CALLS"
    cmp "$SF_INSTANCE_DIR/bootstrap.json" "$BATS_TEST_TMPDIR/check-config"
    diff -r "$SF_INSTANCE_DIR/config/receipts" "$BATS_TEST_TMPDIR/check-receipts"
  done
  : > "$CALLS"
  run ruleset_boot --check --apply
  [ "$status" -eq 1 ]
  [ ! -s "$CALLS" ]
}

# policy_state SCENARIO...: change the fake source repository's Actions policies and gate runs.
policy_state() {
  python3 - "$BATS_TEST_DIRNAME/../../actions-policies/release-notes-gate-pull-request-target.json" "$@" <<'PY'
import copy,json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); body=json.loads(Path(sys.argv[1]).read_text())
events=lambda policy: policy['rules'][0]['parameters']
gate='.github/workflows/release-notes-gate.yml'
only=lambda *include,exclude=(): {'workflow_path':{'include':list(include),'exclude':list(exclude)}}
runs=lambda *results: [{'status':s,'conclusion':c,'created_at':'2026-12-10T08:00:00Z','html_url':f'https://github.com/sample/source/actions/runs/{i}'} for i,(s,c) in enumerate(results,1)]
for scenario in sys.argv[2:]:
 policy=dict(copy.deepcopy(body),id=1,source_type='Repository',source='sample/source',target='actions',updated_at='2026-12-09T08:00:00Z')
 if scenario=='present': pass
 elif scenario=='changed-later': policy['updated_at']='2026-12-10T01:00:00-08:00'
 elif scenario=='drift': events(policy)['allowed_events'].append('push')
 elif scenario=='extra-rule': policy['rules'].append({'type':'require_lockfile'})
 elif scenario=='disabled': policy['enforcement']='disabled'
 elif scenario=='equivalent': policy.update(name='hand-made')
 elif scenario=='equivalent-disabled': policy.update(name='hand-made',enforcement='disabled')
 elif scenario=='inherited': policy.update(name='hand-made',source_type='Organization',source='sample')
 elif scenario=='inherited-name':
  policy.update(source_type='Organization',source='sample'); events(policy)['allowed_events']=['push']
 elif scenario=='broad':
  policy.update(name='hand-made',conditions={}); events(policy)['allowed_events']=['push','pull_request_target']
 elif scenario=='unrelated': policy.update(name='hand-made',rules=[{'type':'require_lockfile'}])
 elif scenario=='other-workflow': policy.update(name='hand-made',conditions=only('.github/workflows/other.yml'))
 elif scenario=='excluded': policy.update(name='hand-made',conditions=only(exclude=[gate]))
 else:
  policy=None
  if scenario=='forbidden': d['forbidden']=['repos/sample/source/actions/policies']
  elif scenario=='forbidden-full': d['forbidden']=['repos/sample/source/actions/policies/1']
  elif scenario=='forbidden-org': d['forbidden']=['orgs/sample/actions/policies/']
  elif scenario=='full-listing': d['full_policy_listing']=True
  elif scenario=='forbidden-runs': d['forbidden']=['repos/sample/source/actions/workflows/']
  elif scenario=='duplicate': d['actions_policies']['2']=dict(d['actions_policies']['1'],id=2)
  elif scenario.startswith('beside-'):
   # A second, organization-wide policy that omits the event.
   policies=d['actions_policies']; second=policies['2']=dict(copy.deepcopy(body),id=2,name='org-wide',source_type='Organization',source='sample')
   events(second)['allowed_events']=['push','pull_request']
   second['conditions']={'none':{},'all':only('~ALL'),'empty':only(),'exact':only(gate),'glob':only('.github/workflows/*.yml'),
                         'other':only('.github/workflows/other.yml'),'excluded':only('~ALL',exclude=[gate]),'evaluate':{},'allows':{},'enterprise':{}}[scenario[7:]]
   if scenario=='beside-enterprise': second.update(source_type='Enterprise',source='sample-enterprise')
   if scenario=='beside-evaluate': second['enforcement']='evaluate'
   if scenario=='beside-allows': events(second)['allowed_events'].append('pull_request_target')
  elif scenario=='hundred': d['actions_policies']={str(i):dict(body,id=i,name=f'other-{i}',source_type='Repository') for i in range(1,101)}
  elif scenario=='bad-readback': d['policy_readback']={'enforcement':'disabled'}
  elif scenario=='bad-id': d['policy_post_response']={'id':True}
  elif scenario=='runs-none': d['notes_runs']=runs(('in_progress',None))
  elif scenario=='runs-ok': d['notes_runs']=runs(('in_progress',None),('completed','failure'),('completed','startup_failure'))
  elif scenario=='runs-stopped': d['notes_runs']=runs(('queued',None),('completed','startup_failure'),('completed','success'))
  else: raise SystemExit('unknown scenario '+scenario)
 if policy: d['actions_policies']={'1':policy}
p.write_text(json.dumps(d))
PY
}
policy_boot() {
  forget_source
  boot actions-policies --source-repo sample/source "$@"
}

@test 'actions-policies dry-run writes nothing; apply creates the committed policy, reads it back and repeats without a write' {
  before=$(sha256sum "$FAKE_DB")
  run policy_boot
  [ "$status" -eq 0 ]
  [[ "$output" == *'APPLY gh api --method POST repos/sample/source/actions/policies '* ]]
  refute_match -- '--method (POST|PUT|PATCH|DELETE)|GH_BODY' "$CALLS"
  [ "$(sha256sum "$FAKE_DB")" = "$before" ]
  : > "$CALLS"
  run policy_boot --apply
  [ "$status" -eq 0 ]
  grep -F -- '--method GET repos/sample/source/actions/policies/1 ' "$CALLS"
  python3 - "$BATS_TEST_DIRNAME/../../actions-policies/release-notes-gate-pull-request-target.json" <<'PY'
import json,os,sys
from pathlib import Path
body=json.loads(Path(sys.argv[1]).read_text())
sent=[json.loads(l.removeprefix('GH_BODY ')) for l in Path(os.environ['CALLS']).read_text().splitlines() if l.startswith('GH_BODY ')]
assert sent==[body], sent
PY
  : > "$CALLS"
  run policy_boot --apply
  [ "$status" -eq 0 ]
  refute_match -- '--method (POST|PUT|PATCH|DELETE)|GH_BODY' "$CALLS"
}

@test 'actions-policies adopts an equivalent policy, repairs its own and adds the narrow one beside a broader one' {
  for scenario in equivalent inherited; do
    policy_state "$scenario"
    : > "$CALLS"
    run policy_boot --apply
    [ "$status" -eq 0 ]
    [[ "$output" == *'NOTICE software-factory-release-notes-gate-event: an equivalent active policy'* ]]
    refute_match -- '--method (POST|PUT|PATCH|DELETE)|GH_BODY' "$CALLS"
  done
  for scenario in drift extra-rule disabled; do
    policy_state "$scenario"
    : > "$CALLS"
    run policy_boot --apply
    [ "$status" -eq 0 ]
    grep -F -- '--method PUT repos/sample/source/actions/policies/1 ' "$CALLS"
    refute_match -- '--method POST' "$CALLS"
  done
  for scenario in broad unrelated other-workflow equivalent-disabled inherited-name; do
    policy_state "$scenario"
    python3 -c "import json,os; print(json.load(open(os.environ['FAKE_DB']))['actions_policies']['1'])" > "$BATS_TEST_TMPDIR/other-before"
    : > "$CALLS"
    run policy_boot --apply
    [ "$status" -eq 0 ]
    grep -F -- '--method POST repos/sample/source/actions/policies ' "$CALLS"
    refute_match -- '--method (PUT|PATCH|DELETE)' "$CALLS"
    python3 -c "import json,os; print(json.load(open(os.environ['FAKE_DB']))['actions_policies']['1'])" | cmp - "$BATS_TEST_TMPDIR/other-before"
  done
}

@test 'actions-policies apply refuses unreadable, duplicate and unpaged listings, a bad readback and an external source' {
  for scenario in forbidden forbidden-full duplicate hundred; do
    python3 "$BATS_TEST_DIRNAME/fixture.py" init
    policy_state drift "$scenario"
    : > "$CALLS"
    run policy_boot --apply
    [ "$status" -eq 1 ]
    case "$scenario" in
      duplicate) [[ "$output" == *'Duplicate managed Actions policy name'* ]] ;;
      hundred) [[ "$output" == *'Actions policy listing needs pagination'* ]] ;;
    esac
    refute_match -- '--method (POST|PUT|PATCH|DELETE)|GH_BODY' "$CALLS"
  done
  for scenario in bad-readback bad-id; do
    python3 "$BATS_TEST_DIRNAME/fixture.py" init
    policy_state "$scenario"
    run policy_boot --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'Actions policy readback mismatch'* ]]
  done
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'bootstrap.json'; c=json.loads(p.read_text()); c['external_source']=True; p.write_text(json.dumps(c))
PY
  for mode in --dry-run --apply --check; do
    : > "$CALLS"
    run policy_boot "$mode"
    [ "$status" -eq 1 ]
    [[ "$output" == *"The source repository's owner manages its Actions policy"* ]]
    [ ! -s "$CALLS" ]
  done
}

@test 'actions-policies check is read-only and reports match, drift, missing, unreadable and a gate that did not start' {
  policy='software-factory-release-notes-gate-event'
  while read -r state runs verdict startup code; do
    python3 "$BATS_TEST_DIRNAME/fixture.py" init
    read -ra states <<< "${state//,/ }"
    [ "${states[0]}" = none ] || policy_state "${states[@]}"
    policy_state "$runs"
    : > "$CALLS"
    run policy_boot --check
    [ "$status" -eq "$code" ]
    [[ "$output" == *"$policy: $verdict"* ]]
    [[ "$output" == *"release-notes-gate startup: ${startup//_-_/ }"* ]]
    refute_match -- '--method (POST|PUT|PATCH|DELETE)|GH_BODY|github.com user' "$CALLS"
  done <<'CASES'
present runs-ok match ok_-_(https://github.com/sample/source/actions/runs/2) 0
equivalent runs-ok match ok_-_(https://github.com/sample/source/actions/runs/2) 0
present runs-stopped match startup_failure_-_(https://github.com/sample/source/actions/runs/2) 1
present runs-none match no_-_completed_-_run 1
changed-later runs-ok match no_-_run_-_since_-_the_-_policy_-_changed 1
present,full-listing runs-ok match ok 0
present forbidden-runs match unreadable 1
drift runs-ok drift ok 1
broad runs-ok drift ok 1
none runs-ok missing ok 1
unrelated runs-ok missing ok 1
other-workflow runs-ok missing ok 1
excluded runs-ok missing ok 1
present,forbidden runs-ok unreadable ok 1
present,forbidden-full runs-stopped unreadable startup_failure 1
CASES
  : > "$CALLS"
  run policy_boot --check --apply
  [ "$status" -eq 1 ]
  [ ! -s "$CALLS" ]
}

@test 'actions-policies check fails when another active policy that covers the gate omits the event' {
  notice="NOTICE software-factory-release-notes-gate-event: blocked by the active policy 'org-wide' (Organization)"
  for scenario in none all empty exact glob; do
    policy_state present "beside-$scenario" runs-ok
    run policy_boot --check
    [ "$status" -eq 1 ]
    [[ "$output" == *"$notice"* ]]
    [[ "$output" == *'software-factory-release-notes-gate-event: match'* ]]
    [[ "$output" == *'release-notes-gate startup: ok'* ]]
  done
  for scenario in other excluded evaluate allows; do
    policy_state present "beside-$scenario" runs-ok
    run policy_boot --check
    [ "$status" -eq 0 ]
    [[ "$output" != *'blocked by'* ]]
  done
  # A policy that this login cannot read may block the event, so the check cannot pass.
  for scenario in beside-enterprise "beside-allows forbidden-org"; do
    # shellcheck disable=SC2086
    policy_state present $scenario runs-ok
    run policy_boot --check
    [ "$status" -eq 1 ]
    [[ "$output" == *"NOTICE software-factory-release-notes-gate-event: the active policy 'org-wide' ("*') is not readable with this login'* ]]
    [[ "$output" == *'software-factory-release-notes-gate-event: match'* ]]
  done
  python3 "$BATS_TEST_DIRNAME/fixture.py" init
  policy_state present beside-none
  : > "$CALLS"
  run policy_boot --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *"$notice"* ]]
  refute_match -- '--method (POST|PUT|PATCH|DELETE)|GH_BODY' "$CALLS"
}

@test 'rulesets port the by-hand apply safeguards' {
  for scenario in listing full duplicate hundred; do
    ruleset_reset
    ruleset_team
    python3 - "$scenario" "$BATS_TEST_DIRNAME/../../rulesets/org-release-notes-gate.json" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); scenario=sys.argv[1]
r=json.loads(Path(sys.argv[2]).read_text()); r['id']=1
if scenario=='listing': d['forbidden']=['orgs/sample/rulesets?']
else:
 d['rulesets']['orgs/sample/rulesets']={'1':r}
 if scenario=='full': d['forbidden']=['orgs/sample/rulesets/1']
 if scenario=='duplicate': d['rulesets']['orgs/sample/rulesets']['2']=dict(r,id=2)
 if scenario=='hundred': d['rulesets']['orgs/sample/rulesets']={str(i):dict(r,id=i) for i in range(1,101)}
p.write_text(json.dumps(d))
PY
    : > "$CALLS"
    run ruleset_boot --release-team example-release-team --apply
    [ "$status" -eq 1 ]
    if [ "$scenario" = duplicate ]; then [[ "$output" == *'Duplicate managed ruleset name'* ]]; fi
    if [ "$scenario" = hundred ]; then [[ "$output" == *'Ruleset listing needs pagination: orgs/sample/rulesets'* ]]; fi
    no_ruleset_write
  done
  for scenario in post-missing post-zero post-bool extra-rule removed-rule enforcement conditions extra-bypass changed-bypass last-push merge integration removed-parameter; do
    ruleset_reset
    ruleset_team
    python3 - "$scenario" "$BATS_TEST_DIRNAME/../../rulesets/public-repo.json" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); scenario=sys.argv[1]
r=json.loads(Path(sys.argv[2]).read_text()); r.update(id=1,enforcement='active')
if scenario.startswith('post-'): d['ruleset_post_response']={} if scenario=='post-missing' else {'id':0 if scenario=='post-zero' else True}
else:
 if scenario=='extra-rule': r['rules'].append({'type':'required_signatures'})
 if scenario=='removed-rule': r['rules'].pop()
 if scenario=='enforcement': r['enforcement']='disabled'
 if scenario=='conditions': r['conditions']['ref_name']['include'].append('refs/heads/other')
 if scenario=='extra-bypass': r['bypass_actors'].append({'actor_id':5,'actor_type':'RepositoryRole','bypass_mode':'always'})
 if scenario=='changed-bypass': r['bypass_actors'][0]['bypass_mode']='always'
 for rule in r['rules']:
  if rule['type']=='pull_request':
   if scenario=='last-push': rule['parameters']['require_last_push_approval']=False
   if scenario=='merge': rule['parameters']['allowed_merge_methods'].append('merge')
   if scenario=='removed-parameter': rule['parameters'].pop('require_code_owner_review')
  if rule['type']=='required_status_checks' and scenario=='integration': rule['parameters']['required_status_checks'][0]['integration_id']=42
 d['readback_overrides']={'repos/sample/source/rulesets/1':r}
p.write_text(json.dumps(d))
PY
    run ruleset_boot --release-team example-release-team --apply
    [ "$status" -eq 1 ]
    [[ "$output" == *'Full ruleset readback mismatch'* ]]
    [ ! -f "$SF_INSTANCE_DIR/config/receipts/rulesets.json" ]
  done
}

# Receipt-pinned gate run; SHA/ref may change independently of workflow_refs.
gate_run_fixture() {
  python3 - "${1:-a}" "${2:-41}" <<'PY'
import json,os,sys
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']); db=Path(os.environ['FAKE_DB']); d=json.loads(db.read_text())
sha=sys.argv[1]*40; run_id=int(sys.argv[2]); ref='example-org/example-instance/.github/workflows/sf-merge-gate.yml@'+sha
(home/'config/receipts/rulesets.json').write_text(json.dumps({'gate_sha':sha,'source_repository_id':9,'rulesets':{'org-merge-gate':1}}))
claim={'iss':'https://token.actions.githubusercontent.com','aud':'api://AzureADTokenExchange','sub':'repo:sample@7/instance@8:environment:plan:job_workflow_ref:'+ref,'job_workflow_ref':ref,'environment':'plan','nonce':''}
contexts=['{}','{"workflow_ref": "'+ref+'"}']
lines=['SF_OIDC_CLAIMS='+json.dumps(claim),'SF_JOB_CONTEXT='+contexts[1]+'  \r','SF_JOB_CONTEXT='+contexts[0],
 'print("SF_JOB_CONTEXT=" + json.dumps({key: job.get(key) for key in FIELDS}, separators=(",", ":")))',
 'print("SF_JOB_CONTEXT={}")','SF_JOB_CONTEXT=[1]','SF_JOB_CONTEXT={bad']
d.setdefault('gate_runs',{})[str(run_id)]={'run':{'id':run_id,'event':'pull_request','conclusion':'success','repository':{'full_name':'sample/instance'},'path':ref},'lines':lines}
db.write_text(json.dumps(d))
PY
}

@test 'WP6 gate-run accepts only the receipt-pinned gate claim' {
  gate_run_fixture
  cp "$FAKE_DB" "$BATS_TEST_TMPDIR/gate-baseline"
  cp "$SF_INSTANCE_DIR/config/receipts/rulesets.json" "$BATS_TEST_TMPDIR/rulesets-baseline"
  cp "$SF_INSTANCE_DIR/config/receipts/oidc.json" "$BATS_TEST_TMPDIR/oidc-before"
  run boot oidc-probe --gate-run 41
  [ "$status" -eq 0 ]
  [[ "$output" == *'sf-merge-gate-aaaaaaaaaaaa'* && "$output" == *'2 job context line(s)'* ]]
  cmp "$SF_INSTANCE_DIR/config/receipts/oidc.json" "$BATS_TEST_TMPDIR/oidc-before"
  for shape in path referenced; do
    python3 - "$shape" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); r=d['gate_runs']['41']['run']
if sys.argv[1]=='referenced':
 r['referenced_workflows']=[{'path':r.pop('path'),'sha':'a'*40}]
p.write_text(json.dumps(d))
PY
    run boot oidc-probe --gate-run 41 --apply
    [ "$status" -eq 0 ]
    python3 - "$BATS_TEST_TMPDIR/oidc-before" <<'PY'
import json,os,sys
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']); old=json.loads(Path(sys.argv[1]).read_text()); c=json.loads((home/'config/receipts/oidc.json').read_text())
ref='example-org/example-instance/.github/workflows/sf-merge-gate.yml@'+'a'*40
assert c['gate_run_id']==41
assert c['gate_job_context']==sorted(['{}','{"workflow_ref": "'+ref+'"}'])
assert c['claims']['plan'].pop('sf-merge-gate-aaaaaaaaaaaa')=={'sub':c['sub_claim_prefix']+':environment:plan:job_workflow_ref:'+ref,'job_workflow_ref':ref,'environment':'plan'}
assert c['claims']==old['claims']
assert {k:v for k,v in c.items() if k not in ('gate_run_id','gate_job_context')}==old
PY
  done
  for scenario in no-rules malformed-receipt source-id event conclusion repository malformed-run malformed-repository shape duplicate-reference referenced-sha run-id sha claim-repo file environment prefix suffix oidc-prefix issuer audience two extra missing invalid non-object no-context no-oidc collision; do
    cp "$BATS_TEST_TMPDIR/gate-baseline" "$FAKE_DB"
    cp "$BATS_TEST_TMPDIR/rulesets-baseline" "$SF_INSTANCE_DIR/config/receipts/rulesets.json"
    cp "$BATS_TEST_TMPDIR/oidc-before" "$SF_INSTANCE_DIR/config/receipts/oidc.json"
    python3 - "$scenario" <<'PY'
import json,os,sys
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']); db=Path(os.environ['FAKE_DB']); d=json.loads(db.read_text()); entry=d['gate_runs']['41']; r=entry['run']; case=sys.argv[1]
p=home/'config/receipts/rulesets.json'; receipt=json.loads(p.read_text())
if case=='no-rules': p.unlink()
if case=='malformed-receipt': receipt['gate_sha']='bad'
if case=='source-id': receipt['source_repository_id']=8
if case in ('malformed-receipt','source-id'): p.write_text(json.dumps(receipt))
if case=='event': r['event']='push'
if case=='conclusion': r['conclusion']='failure'
if case=='repository': r['repository']['full_name']='sample/source'
if case=='malformed-run': entry['run']=[]
if case=='malformed-repository': r['repository']=None
if case=='shape': r['path']='.github/workflows/other.yml'
if case in ('duplicate-reference','referenced-sha'):
 ref=r.pop('path'); r['referenced_workflows']=[{'path':ref,'sha':'b'*40}] if case=='referenced-sha' else [{'path':ref},{'path':ref}]
if case=='run-id': r['id']=42
claim=json.loads(entry['lines'][0].split('=',1)[1])
if case=='sha': claim['job_workflow_ref']=claim['job_workflow_ref'].rsplit('@',1)[0]+'@'+'b'*40
if case=='claim-repo': claim['job_workflow_ref']=claim['job_workflow_ref'].replace('example-org/example-instance','sample/source')
if case=='file': claim['job_workflow_ref']=claim['job_workflow_ref'].replace('sf-merge-gate','ph-plan')
if case=='environment': claim['environment']='production'
if case=='prefix': claim['sub']=claim['sub'].replace('repo:sample@7','repo:sample@6')
if case=='suffix': claim['sub']+=':other'
if case=='issuer': claim['iss']='other'
if case=='audience': claim['aud']='other'
entry['lines'][0]='SF_OIDC_CLAIMS='+json.dumps(claim)
if case in ('two','extra'):
 second=dict(claim,nonce='other') if case=='two' else dict(claim,job_workflow_ref='other')
 entry['lines'].append('SF_OIDC_CLAIMS='+json.dumps(second))
if case=='missing': entry['lines']=entry['lines'][1:]
if case=='invalid': entry['lines'][0]='SF_OIDC_CLAIMS={bad'
if case=='non-object': entry['lines'][0]='SF_OIDC_CLAIMS=[]'
if case=='no-context': entry['lines']=entry['lines'][:1]
p=home/'config/receipts/oidc.json'; c=json.loads(p.read_text())
if case=='oidc-prefix': c['sub_claim_prefix']='repo:sample@6/instance@8'; p.write_text(json.dumps(c))
if case=='collision':
 c['claims']['plan']['sf-merge-gate-aaaaaaaaaaaa']={'job_workflow_ref':'other'}; p.write_text(json.dumps(c))
if case=='no-oidc': p.unlink()
db.write_text(json.dumps(d))
PY
    if [ "$scenario" != no-oidc ]; then cp "$SF_INSTANCE_DIR/config/receipts/oidc.json" "$BATS_TEST_TMPDIR/refusal-before"; fi
    run boot oidc-probe --gate-run 41 --apply
    [ "$status" -eq 1 ]
    case "$scenario" in
      no-rules) [[ "$output" == *'run rulesets --apply first'* ]] ;;
      no-oidc) [[ "$output" == *'run oidc-probe --probe-run first'* ]] ;;
      malformed-receipt) [[ "$output" == *'REFUSED'* ]] ;;
      event|conclusion|repository|malformed-run|malformed-repository|shape|run-id|duplicate-reference|referenced-sha) [[ "$output" == *'P15'* ]] ;;
      no-context) [[ "$output" == *'P12'* ]] ;;
      *) [[ "$output" == *'P2'* ]] ;;
    esac
    if [ "$scenario" != no-oidc ]; then
      cmp "$SF_INSTANCE_DIR/config/receipts/oidc.json" "$BATS_TEST_TMPDIR/refusal-before"
    else
      [ ! -f "$SF_INSTANCE_DIR/config/receipts/oidc.json" ]
    fi
  done
  refute_match 'GH_BODY|/dispatches' "$CALLS"
}

@test 'WP6 gate-run then probe then trust keeps the gate claim without Tailscale' {
  wp6_config missing-gate
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['SF_INSTANCE_DIR'])/'config/instance.tfvars.json'; v=json.loads(p.read_text()); v['workflow_refs']['plan'].pop('sf-merge-gate'); p.write_text(json.dumps(v))
PY
  gate_run_fixture
  run boot oidc-probe --gate-run 41 --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os
from pathlib import Path
home=Path(os.environ['SF_INSTANCE_DIR']); p=home/'config/instance.tfvars.json'; v=json.loads(p.read_text())
v['workflow_refs']['plan']['renamed-gate']='example-org/example-instance/.github/workflows/sf-merge-gate.yml@'+'a'*40
p.write_text(json.dumps(v))
(home/'probe-request.json').write_text(json.dumps({'nonce':'fixture-nonce','caller_sha':'a'*40,'refs':v['workflow_refs']}))
PY
  run boot oidc-probe --probe-run 1 --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os
from pathlib import Path
c=json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'config/receipts/oidc.json').read_text())
assert c['claims']['plan']['renamed-gate']['job_workflow_ref'].endswith('@'+'a'*40)
assert c['gate_run_id']==41 and len(c['gate_job_context'])==2
PY
  run boot --print-subject
  [ "$status" -eq 0 ]
  run trust --apply
  [ "$status" -eq 0 ]
  run bash -c 'printf "%s" tskey-api-fixture-secret | bash "$1" tailscale --token-stdin --apply' _ "$bootstrap"
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os
from pathlib import Path
d=json.loads(Path(os.environ['FAKE_DB']).read_text())
assert d['federations'] and all('sf-merge-gate' not in r['subject'] for r in d['federations'].values())
assert {r['description'] for r in d['federations'].values()}=={'sf-plan-bootstrap','sf-plan-ph-selftest','sf-production-bootstrap','sf-production-ph-restore'}
PY
}

ruleset_reset() {
  python3 "$BATS_TEST_DIRNAME/fixture.py" init
  rm -f "$SF_INSTANCE_DIR/config/receipts/rulesets.json"
}

# PR5 scenarios reset to the same applied rulesets, without real GitHub access.
carveout_boot() { boot init --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --reviewer first --machine-user example-machine-user --probe-run 1 "$@"; }
carveout_start() {
  forget_source
  ruleset_team
  run ruleset_boot --release-team example-release-team --apply
  [ "$status" -eq 0 ]
  cp "$FAKE_DB" "$BATS_TEST_TMPDIR/carveout-cloud"
  cp -a "$SF_INSTANCE_DIR" "$BATS_TEST_TMPDIR/carveout-private"
}
carveout_reset() {
  cp "$BATS_TEST_TMPDIR/carveout-cloud" "$FAKE_DB"
  rm -rf "$SF_INSTANCE_DIR"
  cp -a "$BATS_TEST_TMPDIR/carveout-private" "$SF_INSTANCE_DIR"
  : > "$CALLS"
}
carveout_assert_branch() {
  python3 - "$1" <<'PY'
import base64,json,os,sys
from pathlib import Path
d=json.loads(Path(os.environ['FAKE_DB']).read_text()); branch=d['branches'][d['pulls'][-1]['head']]
text=base64.b64decode(branch['.github/CODEOWNERS']).decode()
assert text=='.github/** @first\nconfig/** @first\n/bootstrap.json @first\n/renovate.json @first\n.github/workflows/ph-*.yml'+('' if sys.argv[1]=='carve-out' else ' @first')+'\n', text
assert '.github/CODEOWNERS' not in d['files']
PY
}
clearance_snapshot() {
  cp -a "$SF_INSTANCE_DIR/config/receipts" "$BATS_TEST_TMPDIR/receipts-before"
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['BATS_TEST_TMPDIR'])/'variables-before'
p.write_text(json.dumps(json.loads(Path(os.environ['FAKE_DB']).read_text())['variables'],sort_keys=True))
PY
}
clearance_unchanged() {
  diff -r "$SF_INSTANCE_DIR/config/receipts" "$BATS_TEST_TMPDIR/receipts-before"
  python3 - <<'PY'
import json,os
from pathlib import Path
assert json.loads((Path(os.environ['BATS_TEST_TMPDIR'])/'variables-before').read_text())==json.loads(Path(os.environ['FAKE_DB']).read_text())['variables']
PY
  rm -rf "$BATS_TEST_TMPDIR/receipts-before"
}
carveout_main() {
  run carveout_boot --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Merge bootstrap pull request'* ]]
  merge_bootstrap_pr
}

@test 'init carve-out requires every readback and otherwise stages operator-only CODEOWNERS' {
  carveout_start
  for scenario in good missing invalid-json name-keyed no-org no-tags source-id evaluate path repository sha no-branch other-id bypass tag-disabled tag-rules tag-bypass instance-review no-machine maintain admin read triage no-collaborator; do
    carveout_reset
    python3 - "$scenario" <<'PY'
import copy,json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); h=Path(os.environ['SF_INSTANCE_DIR']); s=sys.argv[1]
rp=h/'config/receipts/rulesets.json'; receipt=json.loads(rp.read_text())
org=copy.deepcopy(d['rulesets']['orgs/sample/rulesets']['1'])
tag=copy.deepcopy(d['rulesets']['repos/sample/source/rulesets']['2'])
instance=copy.deepcopy(d['rulesets']['repos/sample/instance/rulesets']['1'])
if s=='missing': rp.unlink()
if s=='name-keyed': receipt['rulesets']={'software-factory-instance-merge-gate':1}
if s=='no-tags': receipt['rulesets'].pop('public-release-tags')
if s=='no-org': receipt['rulesets'].pop('org-merge-gate')
if s=='source-id': receipt['source_repository_id']=90
if s in ('name-keyed','no-org','no-tags','source-id'): rp.write_text(json.dumps(receipt))
if s=='invalid-json': rp.write_text('not JSON')
if s=='evaluate': org['enforcement']='evaluate'
if s in ('path','repository','sha'):
 w=org['rules'][0]['parameters']['workflows'][0]
 w[{'path':'path','repository':'repository_id','sha':'sha'}[s]]={'path':'.github/workflows/other.yml','repository':90,'sha':'b'*40}[s]
if s=='no-branch': d['branch_rules']=[]
if s=='other-id': d['branch_rules']=[{'type':'workflows','ruleset_source_type':'Organization','ruleset_id':99,'parameters':org['rules'][0]['parameters']}]
if s=='bypass': org['bypass_actors']=[{'actor_type':'OrganizationAdmin','bypass_mode':'always'}]
if s=='tag-disabled': tag['enforcement']='disabled'
if s=='tag-rules': tag['rules']=[]
if s=='tag-bypass': tag['bypass_actors'].append({'actor_type':'OrganizationAdmin','bypass_mode':'always'})
if s=='instance-review': instance['rules'][2]['parameters']['required_approving_review_count']=0
if s in ('maintain','admin','read','triage'): d['roles']={'example-machine-user':s}
if s=='no-collaborator': d['no_collaborator']=True
d['readback_overrides']={'orgs/sample/rulesets/1':org,'repos/sample/source/rulesets/2':tag,'repos/sample/instance/rulesets/1':instance}
p.write_text(json.dumps(d))
PY
    clearance_snapshot
    if [ "$scenario" = no-machine ]; then
      run boot init --source-repo sample/source --release-sha "$(printf 'a%.0s' {1..40})" --reviewer first --probe-run 1 --apply
    else
      run carveout_boot --apply
    fi
    [ "$status" -eq 1 ]
    [[ "$output" == *'Merge bootstrap pull request'* ]]
    if [ "$scenario" = good ]; then
      [[ "$output" == *'MERGE MODE required-workflow'* ]]
      carveout_assert_branch carve-out
    else
      case "$scenario" in
        missing) reason='no rulesets receipt' ;;
        name-keyed|invalid-json) reason='rulesets receipt invalid' ;;
        no-org) reason='receipt lacks org-merge-gate' ;;
        source-id) reason='source repository ID differs' ;;
        no-tags) reason='receipt lacks public-release-tags' ;;
        evaluate|path|repository|sha|bypass) reason='org merge-gate ruleset readback mismatch' ;;
        no-branch|other-id) reason="branch rules do not list the receipt's gate rule" ;;
        tag-disabled) reason='public-release-tags ruleset inactive' ;;
        tag-rules|tag-bypass) reason='public-release-tags ruleset readback mismatch' ;;
        instance-review) reason='instance ruleset readback mismatch' ;;
        no-machine) reason='no machine user configured' ;;
        read|triage) reason="machine user role $scenario cannot give a required approval; grant it the write role and rerun init" ;;
        *) reason='machine user role is not below maintain' ;;
      esac
      [[ "$output" == *"MERGE MODE operator-only: $reason"* ]]
      carveout_assert_branch operator-only
    fi
    clearance_unchanged
  done
  for login in first operator bad/login; do
    carveout_reset
    clearance_snapshot
    run carveout_boot --machine-user "$login" --apply
    [ "$status" -eq 1 ]
    if [ "$login" = bad/login ]; then
      [[ "$output" == *'Invalid machine user login'* ]]
    else
      [[ "$output" == *'Machine user must not be the operator or a reviewer'* ]]
    fi
    [ ! -s "$CALLS" ]
    clearance_unchanged
  done
}

@test 'init names an open carve-out pull request when its conditions no longer hold' {
  carveout_start
  run carveout_boot --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'MERGE MODE required-workflow'* ]]
  [[ "$output" != *'NOTICE do not merge pull request'* ]]
  # Beside pull request 1: the branch of a fork, another branch name, an inherited CODEOWNERS and one with an owner.
  python3 - <<'PY'
import base64,json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); first=d['pulls'][0]['head']; owners='.github/CODEOWNERS'
d['roles']={'example-machine-user':'read'}; d['fork_pulls']=[2]
for name in ('sf-bootstrap-'+'2'*20,'other','sf-bootstrap-'+'4'*20,'sf-bootstrap-'+'5'*20):
 d['pulls'].append({'head':name}); d['branches'][name]=dict(d['branches'][first]); d['fork_files'][name]=dict(d['fork_files'][first])
d['fork_files']['sf-bootstrap-'+'4'*20][owners]=d['branches'][first][owners]
d['branches']['sf-bootstrap-'+'5'*20][owners]=base64.b64encode(b'.github/workflows/ph-*.yml @first\n').decode()
p.write_text(json.dumps(d))
PY
  run carveout_boot --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'MERGE MODE operator-only: machine user role read cannot give a required approval'* ]]
  [ "$(grep -o 'NOTICE do not merge pull request [0-9]*' <<< "$output")" = 'NOTICE do not merge pull request 1' ]
  carveout_assert_branch operator-only
}

@test 'init computes merge mode before staging and stages the receipt and carve-out in one run' {
  carveout_start
  carveout_main
  python3 - <<'PY'
import base64,json,os
from pathlib import Path
d=json.loads(Path(os.environ['FAKE_DB']).read_text()); h=Path(os.environ['SF_INSTANCE_DIR'])
assert base64.b64decode(d['files']['config/receipts/rulesets.json'])==(h/'config/receipts/rulesets.json').read_bytes()
assert base64.b64decode(d['files']['.github/CODEOWNERS']).decode().endswith('.github/workflows/ph-*.yml\n')
assert len(d['branches'])==1
PY
  run carveout_boot --apply
  [ "$status" -eq 0 ]
  python3 - <<'PY'
import json,os
from pathlib import Path
h=Path(os.environ['SF_INSTANCE_DIR'])
for file in ('setup','bootstrap'): assert json.loads((h/f'config/receipts/{file}.json').read_text())['merge_mode']=='required-workflow'
PY
}

@test 'init sets Actions workflow permissions read without PR approval and refuses a mismatch' {
  for scenario in good override fail already dry; do
    python3 "$BATS_TEST_DIRNAME/fixture.py" init
    forget_source
    python3 - "$scenario" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); s=sys.argv[1]
if s=='override': d['actions_workflow_override']={'can_approve_pull_request_reviews':True}
if s=='fail': d['actions_workflow_put_fails']=True
if s=='already': d['actions_workflow']={'default_workflow_permissions':'read','can_approve_pull_request_reviews':False}
p.write_text(json.dumps(d))
PY
    : > "$CALLS"
    clearance_snapshot
    if [ "$scenario" = dry ]; then run carveout_boot; else run carveout_boot --apply; fi
    if [[ "$scenario" == override || "$scenario" == fail ]]; then
      [ "$status" -eq 1 ]
      [[ "$output" == *'Actions workflow permissions readback mismatch: set default_workflow_permissions read and can_approve_pull_request_reviews false (an organization or enterprise policy may prevent it)'* ]]
      python3 - <<'PY'
import json,os
from pathlib import Path
d=json.loads(Path(os.environ['FAKE_DB']).read_text()); assert not d.get('branches')
PY
    elif [[ "$scenario" == already || "$scenario" == dry ]]; then
      refute_match 'gh api --method PUT repos/sample/instance/actions/permissions/workflow' "$CALLS"
    else
      grep -F 'GH_BODY {"can_approve_pull_request_reviews": false, "default_workflow_permissions": "read"}' "$CALLS"
      python3 - <<'PY'
import json,os
from pathlib import Path
assert json.loads(Path(os.environ['FAKE_DB']).read_text())['actions_workflow']=={'default_workflow_permissions':'read','can_approve_pull_request_reviews':False}
PY
    fi
    clearance_unchanged
  done
}

@test 'init writes the first clearance only when absent' {
  carveout_start
  carveout_main
  cp "$FAKE_DB" "$BATS_TEST_TMPDIR/merged-cloud"
  cp -a "$SF_INSTANCE_DIR" "$BATS_TEST_TMPDIR/merged-private"
  for scenario in good shadow latch operator-only; do
    cp "$BATS_TEST_TMPDIR/merged-cloud" "$FAKE_DB"
    rm -rf "$SF_INSTANCE_DIR"
    cp -a "$BATS_TEST_TMPDIR/merged-private" "$SF_INSTANCE_DIR"
    python3 - "$scenario" <<'PY'
import base64,json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); s=sys.argv[1]
if s=='shadow': d['env_variables']={'production':[{'name':'SF_MERGE_GATE_CLEARANCE','value':'shadow'}]}
if s=='latch': d['statuses']={'a'*40:[{'context':'sf/merge-gate-latch'}]}
if s=='operator-only':
 d['branch_rules']=[]
 d['files']['.github/CODEOWNERS']=base64.b64encode(b'.github/** @first\nconfig/** @first\n/bootstrap.json @first\n/renovate.json @first\n.github/workflows/ph-*.yml @first\n').decode()
p.write_text(json.dumps(d))
PY
    run carveout_boot --apply
    if [[ "$scenario" == shadow || "$scenario" == latch ]]; then
      [ "$status" -eq 1 ]
      if [ "$scenario" = shadow ]; then
        [[ "$output" == *'an environment defines SF_MERGE_GATE_CLEARANCE'* ]]
      else
        [[ "$output" == *'the new anchor carries a latch status; wait for the next commit'* ]]
      fi
      python3 - <<'PY'
import json,os
from pathlib import Path
assert not json.loads(Path(os.environ['FAKE_DB']).read_text())['variables']
PY
    else
      [ "$status" -eq 0 ]
      [[ "$output" == *'CLEARANCE written '* ]]
      python3 - "$scenario" <<'PY'
import json,os,sys
from pathlib import Path
d=json.loads(Path(os.environ['FAKE_DB']).read_text()); h=Path(os.environ['SF_INSTANCE_DIR']); mode='operator-only' if sys.argv[1]=='operator-only' else 'carve-out'
expected=dict(v=1,mode=mode,anchor='a'*40,ruleset_id=None if mode=='operator-only' else 1,gate_sha=None if mode=='operator-only' else 'a'*40,cleared_at='2026-11-30T12:00:00Z')
assert d['variables']['SF_MERGE_GATE_CLEARANCE']['value']==json.dumps(expected,separators=(',',':'))
assert json.loads((h/'bootstrap.json').read_text())['clearance_initialized'] is True
PY
      : > "$CALLS"
      run carveout_boot --apply
      [ "$status" -eq 0 ]
      [[ "$output" == *'NOTICE SF_MERGE_GATE_CLEARANCE exists; replace it only with sf-bootstrap.sh gate-clear'* ]]
      refute_match 'GH_BODY .*SF_MERGE_GATE_CLEARANCE' "$CALLS"
      python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); d['variables']={}; p.write_text(json.dumps(d))
PY
      run carveout_boot --apply
      [ "$status" -eq 0 ]
      [[ "$output" == *'NOTICE SF_MERGE_GATE_CLEARANCE missing; restore it only with sf-bootstrap.sh gate-clear'* ]]
      python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); d['variables']={'SF_MERGE_GATE_CLEARANCE':{'name':'SF_MERGE_GATE_CLEARANCE','value':'noncanonical'}}; p.write_text(json.dumps(d))
PY
      run carveout_boot --apply
      [ "$status" -eq 0 ]
      [[ "$output" == *'NOTICE clearance mode differs from CODEOWNERS mode or is not canonical: logins refuse until sf-bootstrap.sh gate-clear'* ]]
    fi
  done
}

@test 'init interrupted while it reads the merge mode stages no operator-only CODEOWNERS' {
  carveout_start
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text())
d['interrupt']={'path':'orgs/sample/rulesets/1','after':1}; p.write_text(json.dumps(d))
PY
  : > "$CALLS"
  run carveout_boot --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: Interrupted while reading the merge mode; no CODEOWNERS was staged'* ]]
  [[ "$output" != *'MERGE MODE'* ]]
  refute_match -- '--method (POST|PUT) repos/sample/instance/(git|contents|pulls)' "$CALLS"
  run carveout_boot --apply
  [[ "$output" == *'MERGE MODE required-workflow'* ]]
}

@test 'init never repeats an interrupted first clearance or replaces one written meanwhile' {
  carveout_start
  carveout_main
  cp "$FAKE_DB" "$BATS_TEST_TMPDIR/carveout-cloud"
  rm -rf "$BATS_TEST_TMPDIR/carveout-private"
  cp -a "$SF_INSTANCE_DIR" "$BATS_TEST_TMPDIR/carveout-private"
  for scenario in interrupted existing meanwhile; do
    carveout_reset
    python3 - "$scenario" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); s=sys.argv[1]
assert 'clearance_initialized' not in json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'bootstrap.json').read_text())
if s=='existing': d['variables']['SF_MERGE_GATE_CLEARANCE']={'name':'SF_MERGE_GATE_CLEARANCE','value':'another writer'}
if s=='meanwhile': d['clearance_race']={'after':1,'value':'another writer'}
p.write_text(json.dumps(d))
PY
    if [ "$scenario" = interrupted ]; then export FAIL='--method POST repos/sample/instance/actions/variables'; fi
    run carveout_boot --apply
    unset FAIL
    if [ "$scenario" = existing ]; then [ "$status" -eq 0 ]; else [ "$status" -eq 1 ]; fi
    [[ "$output" != *'CLEARANCE written '* ]]
    python3 - "$scenario" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text())
assert json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'bootstrap.json').read_text())['clearance_initialized'] is True
assert [v['value'] for v in d['variables'].values()]==([] if sys.argv[1]=='interrupted' else ['another writer'])
d['variables']={}; p.write_text(json.dumps(d))
PY
    : > "$CALLS"
    run carveout_boot --apply
    [ "$status" -eq 0 ]
    [[ "$output" == *'NOTICE SF_MERGE_GATE_CLEARANCE missing; restore it only with sf-bootstrap.sh gate-clear'* ]]
    refute_match 'GH_BODY .*SF_MERGE_GATE_CLEARANCE' "$CALLS"
  done
}

@test 'init publishes no receipt and names step A11 without a rulesets receipt' {
  forget_source
  clearance_snapshot
  run carveout_boot --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'NOTICE no valid rulesets receipt: instance Azure logins refuse with merge-gate-missing until rulesets --apply and init --apply publish one (first-install.md, step A11)'* ]]
  carveout_assert_branch operator-only
  python3 - <<'PY'
import json,os
from pathlib import Path
d=json.loads(Path(os.environ['FAKE_DB']).read_text()); assert all('config/receipts/rulesets.json' not in files for files in d['branches'].values())
PY
  clearance_unchanged
}

clear_start() {
  carveout_start
  carveout_main
  cp "$FAKE_DB" "$BATS_TEST_TMPDIR/carveout-cloud"
  rm -rf "$BATS_TEST_TMPDIR/carveout-private"
  cp -a "$SF_INSTANCE_DIR" "$BATS_TEST_TMPDIR/carveout-private"
}
clear_boot() { boot gate-clear "$@"; }

@test 'gate-clear refuses unsafe operators, windows, shadows and anchors' {
  clear_start
  for scenario in nonadmin machine reviewer maintain admin no-machine window shadow confirm no-confirm latch invalid-head no-receipt; do
    carveout_reset
    python3 - "$scenario" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); h=Path(os.environ['SF_INSTANCE_DIR']); c=json.loads((h/'bootstrap.json').read_text()); s=sys.argv[1]
if s=='nonadmin': d['instance_admin']=False
if s=='reviewer': c['machine_user']='first'
if s in ('maintain','admin'): d['roles']={'example-machine-user':s}
if s=='no-machine': c.pop('machine_user')
if s=='window': d['branch_rules']=[]
if s=='shadow': d['env_variables']={'production':[{'name':'sf_merge_gate_clearance'}]}
if s=='latch': d['statuses']={'a'*40:[{'context':'sf/merge-gate-latch'}]}
if s=='invalid-head': d['main_sha']='invalid'
if s=='no-receipt': d['files'].pop('config/receipts/rulesets.json')
p.write_text(json.dumps(d)); (h/'bootstrap.json').write_text(json.dumps(c))
PY
    clearance_snapshot
    if [ "$scenario" = machine ]; then export GH_LOGIN=example-machine-user; fi
    if [ "$scenario" = no-confirm ]; then
      run clear_boot --apply
    elif [ "$scenario" = confirm ]; then
      run clear_boot --confirm "$(printf 'b%.0s' {1..40})" --apply
    else
      run clear_boot --confirm "$(printf 'a%.0s' {1..40})" --apply
    fi
    unset GH_LOGIN
    [ "$status" -eq 1 ]
    case "$scenario" in
      nonadmin) reason='gate-clear requires an instance admin login' ;;
      machine) reason='gate-clear must not run as the machine user' ;;
      reviewer) reason='Machine user must not be the operator or a reviewer' ;;
      maintain|admin) reason='machine user role must be below maintain (decision 12)' ;;
      no-machine) reason='Missing --machine-user or bootstrap.json machine_user' ;;
      window) reason='merge gate window is open; restore the rule or re-run init --apply first' ;;
      shadow) reason='an environment defines SF_MERGE_GATE_CLEARANCE' ;;
      confirm) reason='--confirm must equal the default-branch head' ;;
      no-confirm) reason='--apply requires --confirm' ;;
      latch) reason='the new anchor carries a latch status; wait for the next commit' ;;
      invalid-head) reason='clearance value invalid' ;;
      no-receipt) reason='rulesets receipt missing or invalid in the instance repository' ;;
    esac
    [[ "$output" == *"$reason"* ]]
    clearance_unchanged
  done
}

@test 'gate-clear writes the exact clearance and reads it back' {
  clear_start
  python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text())
old=dict(v=1,mode='carve-out',anchor='b'*40,ruleset_id=1,gate_sha='a'*40,cleared_at='2026-11-30T12:00:00Z')
d['variables']['SF_MERGE_GATE_CLEARANCE']={'name':'SF_MERGE_GATE_CLEARANCE','value':json.dumps(old,separators=(',',':'))}
d['instance_compare']={'b'*40+'...'+'a'*40:{'status':'ahead','ahead_by':1,'behind_by':0,'merge_base_commit':{'sha':'b'*40},'commits':[{'sha':'a'*40}]}}
d['commit_files']={'a'*40:[{'filename':'.github/workflows/ph-plan.yml'}]}
s=dict(context='sf/merge-gate-latch',creator={'login':'operator'},created_at='2026-11-30T12:00:00Z',state='failure',target_url='https://github.com/sample/instance/actions/runs/1',description='merge gate missing')
d['statuses']={'b'*40:[s,dict(s,description='bad\ntext')]}
p.write_text(json.dumps(d))
PY
  clearance_snapshot
  run clear_boot
  [ "$status" -eq 0 ]
  [[ "$output" == *"REVIEW commit $(printf 'a%.0s' {1..40})"* ]]
  [[ "$output" == *'REVIEW latch operator 2026-11-30T12:00:00Z failure https://github.com/sample/instance/actions/runs/1 merge gate missing'* ]]
  [[ "$output" == *'<unprintable>'* && "$output" == *'REVIEW the API does not show who last wrote SF_MERGE_GATE_CLEARANCE; confirm you wrote the old value'* ]]
  [[ "$output" == *'DRY-RUN: confirm with --confirm '* ]]
  clearance_unchanged
  for mode in patch post operator-only; do
    if [ "$mode" != patch ]; then
      python3 - "$mode" <<'PY'
import base64,json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); d['variables']={}
if sys.argv[1]=='operator-only': d['files']['.github/CODEOWNERS']=base64.b64encode(b'.github/** @first\nconfig/** @first\n/bootstrap.json @first\n/renovate.json @first\n.github/workflows/ph-*.yml @first\n').decode()
p.write_text(json.dumps(d))
PY
    fi
    : > "$CALLS"
    run clear_boot --confirm "$(printf 'a%.0s' {1..40})" --apply
    [ "$status" -eq 0 ]
    [[ "$output" == *'CLEARANCE '* && "$output" == *'NEXT: the monitor resolves the merge-gate-missing alert on its next clean run'* ]]
    if [ "$mode" = patch ]; then grep -F -- '--method PATCH repos/sample/instance/actions/variables/SF_MERGE_GATE_CLEARANCE' "$CALLS"; else grep -F -- '--method POST repos/sample/instance/actions/variables' "$CALLS"; fi
    grep -F -- '--method GET repos/sample/instance/actions/variables/SF_MERGE_GATE_CLEARANCE' "$CALLS"
    python3 - "$mode" <<'PY'
import json,os,sys
from pathlib import Path
d=json.loads(Path(os.environ['FAKE_DB']).read_text()); mode='operator-only' if sys.argv[1]=='operator-only' else 'carve-out'
expected=dict(v=1,mode=mode,anchor='a'*40,ruleset_id=1 if mode=='carve-out' else None,gate_sha='a'*40 if mode=='carve-out' else None,cleared_at='2026-11-30T12:00:00Z')
assert d['variables']['SF_MERGE_GATE_CLEARANCE']['value']==json.dumps(expected,separators=(',',':'))
PY
  done
}

@test 'gate-clear works without a machine user in operator-only mode alone' {
  clear_start
  for scenario in carve-out nonadmin other-login no-receipt shadow latch confirm maintain good; do
    carveout_reset
    python3 - "$scenario" <<'PY'
import base64,json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); h=Path(os.environ['SF_INSTANCE_DIR']); c=json.loads((h/'bootstrap.json').read_text()); s=sys.argv[1]
if s!='carve-out': d['files']['.github/CODEOWNERS']=base64.b64encode(b'.github/** @first\nconfig/** @first\n.github/workflows/ph-*.yml @first\n').decode()
if s=='maintain': d['roles']={'example-machine-user':s}
else: c.pop('machine_user')
if s=='nonadmin': d['instance_admin']=False
if s=='no-receipt': d['files'].pop('config/receipts/rulesets.json')
if s=='shadow': d['env_variables']={'production':[{'name':'SF_MERGE_GATE_CLEARANCE'}]}
if s=='latch': d['statuses']={'a'*40:[{'context':'sf/merge-gate-latch'}]}
p.write_text(json.dumps(d)); (h/'bootstrap.json').write_text(json.dumps(c))
PY
    clearance_snapshot
    if [ "$scenario" = other-login ]; then export GH_LOGIN=someone-else; fi
    if [ "$scenario" = confirm ]; then
      run clear_boot --confirm "$(printf 'b%.0s' {1..40})" --apply
    else
      run clear_boot --confirm "$(printf 'a%.0s' {1..40})" --apply
    fi
    unset GH_LOGIN
    if [ "$scenario" = good ]; then
      [ "$status" -eq 0 ]
      python3 - <<'PY'
import json,os
from pathlib import Path
value=json.loads(Path(os.environ['FAKE_DB']).read_text())['variables']['SF_MERGE_GATE_CLEARANCE']['value']
assert value==json.dumps(dict(v=1,mode='operator-only',anchor='a'*40,ruleset_id=None,gate_sha=None,cleared_at='2026-11-30T12:00:00Z'),separators=(',',':'))
PY
      rm -rf "$BATS_TEST_TMPDIR/receipts-before"
      continue
    fi
    [ "$status" -eq 1 ]
    case "$scenario" in
      carve-out) reason='Missing --machine-user or bootstrap.json machine_user' ;;
      nonadmin) reason='gate-clear requires an instance admin login' ;;
      other-login) reason='GitHub operator login mismatch' ;;
      no-receipt) reason='rulesets receipt missing or invalid in the instance repository' ;;
      shadow) reason='an environment defines SF_MERGE_GATE_CLEARANCE' ;;
      latch) reason='the new anchor carries a latch status; wait for the next commit' ;;
      confirm) reason='--confirm must equal the default-branch head' ;;
      maintain) reason='machine user role must be below maintain (decision 12)' ;;
    esac
    [[ "$output" == *"$reason"* ]]
    clearance_unchanged
  done
}

@test 'gate-clear lists every touching commit since the old anchor and refuses an incomplete list' {
  clear_start
  for scenario in good window short malformed-files long-files diverged unreadable changed interrupted; do
    carveout_reset
    python3 - "$scenario" <<'PY'
import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); s=sys.argv[1]
old,config,caller,moved,owners,head='b'*40,'1'*40,'2'*40,'3'*40,'4'*40,'a'*40
clear=dict(v=1,mode='carve-out',anchor=old,ruleset_id=1,gate_sha=head,cleared_at='2026-11-30T12:00:00Z')
d['variables']['SF_MERGE_GATE_CLEARANCE']={'name':'SF_MERGE_GATE_CLEARANCE','value':json.dumps(clear,separators=(',',':'))}
interval=[config,caller,moved,owners,head]
# The old anchor touches none of the reviewed paths, so it is in no path history.
d['history']={'.github/workflows':[caller,'9'*40]}
d['instance_compare']={old+'...'+head:{'status':'diverged' if s=='diverged' else 'ahead','ahead_by':6 if s=='short' else 5,'behind_by':0,'merge_base_commit':{'sha':old},'commits':[{'sha':c} for c in interval]}}
if s=='unreadable': d['forbidden']=['repos/sample/instance/compare/']
if s=='interrupted': d['interrupt']={'path':'repos/sample/instance/compare/','after':1}
d['commit_files']={config:[{'filename':'config/instance.tfvars.json'}],caller:[{'filename':'.github/workflows/other.yml'}],
 moved:[{'filename':'notes.txt','previous_filename':'.github/workflows/ph-plan.yml'}],owners:[{'filename':'docs/CODEOWNERS'}],head:[{'filename':'README.md'}]}
if s=='window': d['branch_rules']=[]
if s=='malformed-files': d['commit_files'][config]=[{}]
if s=='long-files': d['commit_files'][config]=[{'filename':'config/'+str(i)} for i in range(3000)]
if s=='changed': d['clearance_race']={'after':1,'value':'another writer'}
p.write_text(json.dumps(d))
PY
    clearance_snapshot
    run clear_boot --confirm "$(printf 'a%.0s' {1..40})" --apply
    listed=$(printf '%s\n' "$output" | sed -n 's/^REVIEW commit \(.\).*/\1/p' | tr -d '\n')
    case "$scenario" in
      good|window|changed) [ "$listed" = 432 ] ;;
      long-files) [ "$listed" = 4321 ] ;;
      short|malformed-files|interrupted) [ -z "$listed" ] ;;
      diverged|unreadable)
        [ "$(printf '%s' "$listed" | fold -w1 | sort | tr -d '\n')" = 29 ]
        why="the old anchor $(printf 'b%.0s' {1..40}) is not on main"
        if [ "$scenario" = unreadable ]; then why="GitHub could not compare the old anchor $(printf 'b%.0s' {1..40}) with main"; fi
        [[ "$output" == *"NOTICE $why: the review list covers the whole history"* ]] ;;
    esac
    case "$scenario" in
      good|long-files|diverged|unreadable) [ "$status" -eq 0 ]; rm -rf "$BATS_TEST_TMPDIR/receipts-before"; continue ;;
      window) reason='merge gate window is open; restore the rule or re-run init --apply first' ;;
      short|malformed-files) reason='Commit review listing incomplete' ;;
      changed) reason='SF_MERGE_GATE_CLEARANCE changed during the review; run gate-clear again and review the new value' ;;
      interrupted) reason='REFUSED: Interrupted by signal 15; running cleanup' ;;
    esac
    [ "$status" -eq 1 ]
    [[ "$output" == *"$reason"* ]]
    refute_match -- '--method (POST|PATCH) repos/sample/instance/actions/variables' "$CALLS"
    if [ "$scenario" != changed ]; then clearance_unchanged; fi
    rm -rf "$BATS_TEST_TMPDIR/receipts-before"
  done
}

@test 'rulesets apply rewrites the clearance after a re-pin only at a clean anchor' {
  clear_start
  for scenario in good old-latch head-latch owned uncovered diverged external noncanonical operator-clearance absent unchanged dry check; do
    carveout_reset
    python3 - "$scenario" <<'PY'
import base64,json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); s=sys.argv[1]; old='b'*40; head='a'*40; pin='d'*40
clear=dict(v=1,mode='carve-out',anchor=old,ruleset_id=1,gate_sha=head,cleared_at='2026-11-30T12:00:00Z')
if s=='operator-clearance': clear.update(mode='operator-only',ruleset_id=None,gate_sha=None)
if s=='unchanged': clear.update(gate_sha=pin)
d['variables']['SF_MERGE_GATE_CLEARANCE']={'name':'SF_MERGE_GATE_CLEARANCE','value':json.dumps(clear,separators=(',',':')) if s!='noncanonical' else 'invalid'}
if s=='absent': d['variables']={}
if s in ('old-latch','head-latch'): d['statuses']={old if s=='old-latch' else head:[{'context':'sf/merge-gate-latch'}]}
if s=='owned': d['files']['.github/CODEOWNERS']=base64.b64encode(b'.github/** @first\n').decode()
if s=='external':
 # The private receipt is lost and the operator now treats the source as someone else's.
 h=Path(os.environ['SF_INSTANCE_DIR']); (h/'config/receipts/rulesets.json').unlink()
 c=json.loads((h/'bootstrap.json').read_text()); c.pop('release_team'); (h/'bootstrap.json').write_text(json.dumps(c))
d['release_shas']=[head,pin]
d['instance_compare']={old+'...'+head:{'status':'diverged' if s=='diverged' else 'ahead','ahead_by':1,'behind_by':0,'merge_base_commit':{'sha':old},'commits':[{'sha':head}]}}
d['commit_files']={head:[{'filename':'.github/workflows/ph-plan.yml','status':'modified'}]}
d['commit_pulls']={head:[{'merged_at':'2026-11-30T12:00:00Z','base':{'ref':'main'},'merge_commit_sha':head,'head':{'sha':'e'*40}}]}
run={'id':9,'head_sha':'e'*40,'event':'pull_request','conclusion':'failure' if s=='uncovered' else 'success','referenced_workflows':[{'path':'agenticcodingops/software-factory/.github/workflows/sf-merge-gate.yml@'+head}]}
d['pr_runs']={'e'*40:{'total_count':1,'workflow_runs':[run]}}
d['run_jobs']={'9':[{'name':'gate','conclusion':'success'}]}
p.write_text(json.dumps(d))
PY
    : > "$CALLS"
    if [ "$scenario" = dry ]; then
      run ruleset_boot --release-sha "$(printf 'd%.0s' {1..40})"
    elif [ "$scenario" = check ]; then
      run ruleset_boot --release-sha "$(printf 'd%.0s' {1..40})" --check
    elif [ "$scenario" = external ]; then
      run ruleset_boot --release-sha "$(printf 'd%.0s' {1..40})" --external-source --apply
    else
      run ruleset_boot --release-sha "$(printf 'd%.0s' {1..40})" --apply
    fi
    if [ "$scenario" != check ]; then [ "$status" -eq 0 ]; else [ "$status" -eq 1 ]; fi
    if [ "$scenario" = good ]; then
      [[ "$output" == *'NOTICE org-merge-gate re-pinned from '* && "$output" == *'CLEARANCE refreshed '* ]]
      grep -F -- '--method PUT orgs/sample/rulesets/1' "$CALLS"
      python3 - <<'PY'
import json,os
from pathlib import Path
d=json.loads(Path(os.environ['FAKE_DB']).read_text()); c=json.loads(d['variables']['SF_MERGE_GATE_CLEARANCE']['value'])
assert c==dict(v=1,mode='carve-out',anchor='a'*40,ruleset_id=1,gate_sha='d'*40,cleared_at='2026-11-30T12:00:00Z')
PY
    else
      refute_match 'GH_BODY .*SF_MERGE_GATE_CLEARANCE' "$CALLS"
      case "$scenario" in
        old-latch|head-latch|owned|uncovered|diverged|external) [[ "$output" == *'NOTICE org-merge-gate re-pinned: the clearance was not refreshed; run sf-bootstrap.sh gate-clear'* ]] ;;
        noncanonical) [[ "$output" == *'NOTICE merge-gate clearance is not canonical; run sf-bootstrap.sh gate-clear'* ]] ;;
      esac
    fi
  done
}

@test 'rulesets apply keeps logins refused when a latch lands on the old anchor during the clearance refresh' {
  clear_start
  for scenario in posted post-fails post-fails-changed restore-retry restore-fails interrupted interrupted-check write-fails changed-before killed killed-clear; do
    carveout_reset
    python3 - "$scenario" <<'PY'
import base64,json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text()); s=sys.argv[1]; old='b'*40; head='a'*40; pin='d'*40
clear=dict(v=1,mode='carve-out',anchor=old,ruleset_id=1,gate_sha=head,cleared_at='2026-11-30T12:00:00Z')
d['variables']['SF_MERGE_GATE_CLEARANCE']={'name':'SF_MERGE_GATE_CLEARANCE','value':json.dumps(clear,separators=(',',':'))}
if s in ('killed','killed-clear'): d['clearance_patches']=['kill']
if s=='killed-clear':
 # The re-pinned receipt is published already, so gate-clear can run (and the unchecked value would be accepted).
 receipt=json.loads(base64.b64decode(d['files']['config/receipts/rulesets.json'])); receipt['gate_sha']=pin
 d['files']['config/receipts/rulesets.json']=base64.b64encode(json.dumps(receipt).encode()).decode()
if s not in ('interrupted','write-fails'): d['status_sequence']={old:[[],[{'context':'sf/merge-gate-latch','state':'failure'}]]}
d['accept_status_posts']=s=='posted'
if s=='post-fails-changed': d['status_post_race']='another writer'
if s=='restore-retry': d['clearance_patches']=['ok','fail']
if s=='restore-fails': d['clearance_patches']=['ok','fail','fail']
if s=='interrupted': d['clearance_patches']=['signal']
if s=='interrupted-check': d['interrupt']={'path':'repos/sample/instance/commits/'+old+'/statuses','after':2}
if s=='write-fails': d['clearance_patches']=['fail']
if s=='changed-before': d['clearance_race']={'after':1,'value':'another writer'}
d['release_shas']=[head,pin]
d['instance_compare']={old+'...'+head:{'status':'ahead','ahead_by':1,'behind_by':0,'merge_base_commit':{'sha':old},'commits':[{'sha':head}]}}
d['commit_files']={head:[{'filename':'.github/workflows/ph-plan.yml','status':'modified'}]}
d['commit_pulls']={head:[{'merged_at':'2026-11-30T12:00:00Z','base':{'ref':'main'},'merge_commit_sha':head,'head':{'sha':'e'*40}}]}
run={'id':9,'head_sha':'e'*40,'event':'pull_request','conclusion':'success','referenced_workflows':[{'path':'agenticcodingops/software-factory/.github/workflows/sf-merge-gate.yml@'+head}]}
d['pr_runs']={'e'*40:{'total_count':1,'workflow_runs':[run]}}
d['run_jobs']={'9':[{'name':'gate','conclusion':'success'}]}
p.write_text(json.dumps(d))
PY
    : > "$CALLS"
    run ruleset_boot --release-sha "$(printf 'd%.0s' {1..40})" --apply
    [[ "$output" != *'CLEARANCE refreshed '* ]]
    if [[ "$scenario" == killed* ]]; then
      # Nothing ran after the write, so the unchecked value is live. init must not publish the receipt that would arm it.
      [ "$status" -ne 0 ]
      python3 - <<'PY'
import json,os
from pathlib import Path
assert json.loads(json.loads(Path(os.environ['FAKE_DB']).read_text())['variables']['SF_MERGE_GATE_CLEARANCE']['value'])['anchor']=='a'*40
PY
      run carveout_boot --apply
      [ "$status" -eq 1 ]
      [[ "$output" == *'An interrupted clearance refresh was not checked for latches: rerun rulesets --apply or run gate-clear first'* ]]
      if [ "$scenario" = killed-clear ]; then
        # A latch job that read the unchecked value posted at its anchor: the review shows that latch too.
        cp "$FAKE_DB" "$BATS_TEST_TMPDIR/killed-cloud"
        python3 - <<'PY'
import json,os
from pathlib import Path
p=Path(os.environ['FAKE_DB']); d=json.loads(p.read_text())
d['statuses']['a'*40]=[{'context':'sf/merge-gate-latch','state':'failure','description':'posted at the unchecked anchor'}]
p.write_text(json.dumps(d))
PY
        run clear_boot
        [ "$status" -eq 0 ]
        [ "$(printf '%s\n' "$output" | grep -c '^REVIEW latch ')" -eq 2 ]
        [[ "$output" == *'REVIEW latch '*'posted at the unchecked anchor'* ]]
        cp "$BATS_TEST_TMPDIR/killed-cloud" "$FAKE_DB"
        # The Owner reviews from the replaced clearance, not from the unchecked one.
        run clear_boot --confirm "$(printf 'a%.0s' {1..40})" --apply
        [ "$status" -eq 0 ]
        [[ "$output" == *"REVIEW commit $(printf 'a%.0s' {1..40})"* && "$output" == *'REVIEW latch '*' failure '* ]]
      fi
      run ruleset_boot --release-sha "$(printf 'd%.0s' {1..40})" --apply
      if [ "$scenario" = killed-clear ]; then
        [ "$status" -eq 0 ]
        python3 -c "import json,os; assert json.load(open(os.environ['SF_INSTANCE_DIR']+'/bootstrap.json'))['clearance_refresh'] is None"
        continue
      fi
    fi
    case "$scenario" in
      interrupted*|write-fails|changed-before) refute_match "method POST .*statuses/" "$CALLS" ;;
      *) grep -F -- "--method POST repos/sample/instance/statuses/$(printf 'a%.0s' {1..40})" "$CALLS" ;;
    esac
    if [ "$scenario" = changed-before ]; then
      [ "$status" -eq 0 ]
      [[ "$output" == *'NOTICE SF_MERGE_GATE_CLEARANCE changed during the refresh and was left as it is; review it with sf-bootstrap.sh gate-clear'* ]]
      refute_match -- '--method PATCH repos/sample/instance/actions/variables' "$CALLS"
    elif [ "$scenario" = posted ]; then
      [ "$status" -eq 0 ]
      [[ "$output" == *'NOTICE a latch status appeared during the clearance refresh; logins stay refused; run sf-bootstrap.sh gate-clear'* ]]
      python3 - <<'PY'
import json,os
from pathlib import Path
d=json.loads(Path(os.environ['FAKE_DB']).read_text())
assert [s['context'] for s in d['statuses']['a'*40]]==['sf/merge-gate-latch']
assert 'gate-clear' in d['statuses']['a'*40][0]['description']
PY
    else
      [ "$status" -ne 0 ]
      [[ "$output" != *'logins stay refused'* ]]
      case "$scenario" in
        post-fails|restore-retry|killed) reason='latch status could not be posted at the new anchor; the previous clearance was restored; run sf-bootstrap.sh gate-clear' ;;
        post-fails-changed) reason='latch status could not be posted at the new anchor; another writer changed the clearance and it was left as it is; run sf-bootstrap.sh gate-clear' ;;
        restore-fails) reason='the previous clearance could not be restored; logins may accept the new clearance; run sf-bootstrap.sh gate-clear now' ;;
        interrupted) reason='the clearance refresh did not finish (Interrupted by signal 15; running cleanup); the previous clearance was restored; run sf-bootstrap.sh gate-clear' ;;
        interrupted-check) reason='the clearance refresh was interrupted during its latch check; the previous clearance was restored; run sf-bootstrap.sh gate-clear' ;;
        write-fails) reason='the previous clearance is still in place; run sf-bootstrap.sh gate-clear' ;;
      esac
      [[ "$output" == *"$reason"* ]]
    fi
    python3 - "$scenario" <<'PY'
import json,os,sys
from pathlib import Path
s=sys.argv[1]; value=json.loads(Path(os.environ['FAKE_DB']).read_text())['variables']['SF_MERGE_GATE_CLEARANCE']['value']
if s in ('post-fails-changed','changed-before'): assert value=='another writer', value
else: assert json.loads(value)['anchor']==('a' if s in ('posted','restore-fails') else 'b')*40, value
assert bool(json.loads((Path(os.environ['SF_INSTANCE_DIR'])/'bootstrap.json').read_text()).get('clearance_refresh'))==(s=='restore-fails')
PY
  done
}

# ---------------------------------------------------------------- vault move: prepare, barrier and backups (ADR 0001 "Moving the vault")

# A fencing-ready world: migration endpoints that agree with the private vault_move block, selector-capable callers on
# main, per-target vault client IDs and a valid fence manifest for each named target.
vault_world() {
  python3 - "${1:-fencing}" "${2:-primary}" <<'PYVW'
import base64, importlib.util, json, os, sys, uuid
from pathlib import Path
home = Path(os.environ['SF_INSTANCE_DIR']); db = Path(os.environ['FAKE_DB'])
g = lambda n: str(uuid.UUID(int=n))
names = sys.argv[2].split()
m = json.loads((home / 'migration.json').read_text())
m['source'] = json.loads(json.dumps(m['source']).replace('source-placeholder', os.environ['VAULT_SUB']).replace('sourcebackups', 'examplebackups'))
m['destination'] = json.loads(json.dumps(m['destination']).replace('destination-placeholder', g(40)))
(home / 'migration.json').write_text(json.dumps(m))
v = json.loads((home / 'config/instance.tfvars.json').read_text())
v['vault_tenant_id'] = g(21)
v['vault_move'] = {'state': sys.argv[1], 'barrier_probe_limit_hours': 24, 'destination': {
    'subscription_id': g(40), 'tenant_id': g(21), 'account': 'destinationbackups', 'container': 'backups',
    'state_account_name': 'destinationstate', 'staging_account': 'destinationstaging',
    'client_ids': {k: g(n) for k, n in (('plan', 22), ('ops', 23), ('deploy', 24), ('restore', 25), ('mint', 26))}}}
v['backup_writers_enabled'] = False
(home / 'config/targets').mkdir(parents=True, exist_ok=True)
for n, name in enumerate(names):
    v['targets'].setdefault(name, {'subscription_resource_id': '/subscriptions/' + os.environ['TARGET_SUB'], 'resource_group_name': 'rg-' + name,
                                   'location': 'example-region', 'rg_managed_by': 'trust'})
    (home / f'config/targets/{name}.json').write_text(json.dumps({'status': 'active', 'client_ids': {'vault': {
        k: g(i) for k, i in (('plan', 3), ('ops', 4), ('deploy', 5), ('restore', 6), ('mint', 7))}}}))
    (home / f'config/receipts/vault-fence-{name}.json').write_text(json.dumps({
        'target': name, 'destination_account': 'destinationbackups', 'blob': f'receipts/{name}/vault-fence-30{n}-1.json',
        'fenced_at': '2026-11-30T10:00:00+00:00', 'run_id': f'30{n}', 'attempt': '1', 'workflow_sha': 'b' * 40,
        'vm_id': f'/subscriptions/{g(1)}/resourceGroups/rg-{name}/providers/Microsoft.Compute/virtualMachines/example'}))
(home / 'config/instance.tfvars.json').write_text(json.dumps(v))
here = Path(os.environ['WP6_CALLER_TOOLS'])
spec = importlib.util.spec_from_file_location('vw_callers', here / 'sfwf/callers.py')
callers = importlib.util.module_from_spec(spec); sys.modules[spec.name] = callers; spec.loader.exec_module(callers)
spec = importlib.util.spec_from_file_location('vw_bootstrap', here.parent / 'bootstrap/bootstrap.py')
boot = importlib.util.module_from_spec(spec); spec.loader.exec_module(boot)
source = 'example-org/example-instance'
cloud = json.loads(db.read_text())
def stanza(caller, target):
    return (f"  target-{target}:\n    if: inputs.target == '' || inputs.target == '{target}'\n    permissions:\n"
            + "".join(f"      {k}: {level}\n" for k, level in sorted(boot.OPS_CALLER_PERMISSIONS[caller].items()))
            + f"    uses: {source}/.github/workflows/{caller}@{'a' * 40} # v1.0.0\n    with:\n      target: {target}\n"
            + "".join(f"      {k}: {value}\n" for k, value in callers.WITH[caller]))
for caller in callers.CALLERS:
    text = callers.header(caller) + ''.join(stanza(caller, t) for t in names)
    assert len(callers.parse(text, caller, source=source)) == len(names)
    cloud['files']['.github/workflows/' + caller] = base64.b64encode(text.encode()).decode()
plane = (f"name: ph-vault-move\non: workflow_dispatch\npermissions: {{}}\njobs:\n  move:\n"
         f"    uses: {source}/.github/workflows/ph-vault-move.yml@{'c' * 40} # v1.0.0\n")
cloud['files']['.github/workflows/ph-vault-move.yml'] = base64.b64encode(plane.encode()).decode()
cloud['source_account'] = 'examplebackups'
db.write_text(json.dumps(cloud))
PYVW
}
# Run Python statements against the private instance directory (home) and the fake cloud (cloud), then save the cloud.
vault_edit() {
  python3 - "$1" <<'PYVE'
import base64, json, os, sys, uuid
from pathlib import Path
home = Path(os.environ['SF_INSTANCE_DIR']); db = Path(os.environ['FAKE_DB'])
def load(p): return json.loads((home / p).read_text())
def save(p, v): (home / p).parent.mkdir(parents=True, exist_ok=True); (home / p).write_text(json.dumps(v))
g = lambda n: str(uuid.UUID(int=n))
cloud = json.loads(db.read_text())
exec(sys.argv[1])
db.write_text(json.dumps(cloud))
PYVE
}
vault_assert() {
  python3 - "$1" <<'PYVA'
import base64, json, os, sys
from pathlib import Path
sys.path.insert(0, os.environ['WP6_CALLER_TOOLS'])
home = Path(os.environ['SF_INSTANCE_DIR'])
def load(p): return json.loads((home / p).read_text())
cloud = json.loads(Path(os.environ['FAKE_DB']).read_text())
exec(sys.argv[1])
PYVA
}
vault_state() {
  vault_edit "v = load('config/instance.tfvars.json'); v['vault_move']['state'] = '$1'; save('config/instance.tfvars.json', v)"
}
barrier() { boot vault-move --phase barrier "$@"; }
assert_nothing_barrier() {
  refute_match '/dispatches|revoke-delegation-keys' "$CALLS"
  vault_assert "r = home / 'config/receipts/vault-move.json'; assert not r.exists() or not json.loads(r.read_text()).get('barrier'), r.read_text()"
}
# The destination dead-man input: the source name resolves through the committed map to an object in the destination.
assert_destination_resolves() {
  vault_assert "
from sfwf import receipts
entries = load('config/migration/map.json')['entries']
copies = {url.split('.blob.core.windows.net/backups/', 1)[1] for url in cloud['blob_copies'] if url.startswith('https://destinationbackups.')}
resolved = receipts.resolve('$1', entries)
assert resolved in copies, (resolved, sorted(copies))
assert resolved.startswith('backups/migrated/') if '$1'.startswith('backups/') else resolved == '$1'
vm = '/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-example/providers/Microsoft.Compute/virtualMachines/example'
backup = {'target': 'primary', 'vm_id': vm, 'stop_operation_id': 'op-1', 'success': True, 'data_backup': True, 'pre_stop': 'true',
          'completed_at': '2026-11-30T10:55:00+00:00', 'blob': resolved}
stop = {'target': 'primary', 'vm_id': vm, 'stop_operation_id': 'op-1', 'stopped_at': '2026-11-30T11:00:00+00:00'}
result = receipts.dead_man([backup], [stop], [])
assert result['unmatched_stops'] == [] and result['invalid_backups'] == [] and not result['runtime_exceeded'], result"
}
# Every emitted recovery line is one of the fixed strings; the bootstrap lines parse with bootstrap.parser().
assert_recovery_lines() {
  python3 - "$output" <<'PYRL'
import importlib.util, os, re, shlex, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('rl_bootstrap', Path(os.environ['WP6_CALLER_TOOLS']).parent / 'bootstrap/bootstrap.py')
boot = importlib.util.module_from_spec(spec); spec.loader.exec_module(boot)
lines = [l for l in sys.argv[1].splitlines() if l.startswith(('sf-bootstrap.sh vault-move', 'dispatch ph-vault-move'))]
assert len(lines) == 3, lines
for line in lines:
    assert (line in ('sf-bootstrap.sh vault-move --phase barrier --apply', 'sf-bootstrap.sh vault-move --phase backups --apply')
            or re.fullmatch(r'dispatch ph-vault-move phase=switch target=[a-z0-9][a-z0-9-]{0,30}', line)), line
    if line.startswith('sf-bootstrap.sh'):
        boot.parser().parse_args(shlex.split(line)[1:])
PYRL
}
# One evidence-backed barrier: round 1 dispatched at $1, denied and revoked at $2 (round 2 dispatched), complete at $3.
barrier_sequence() {
  SF_FAKE_NOW="$1" run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  SF_FAKE_NOW="$2" run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  SF_FAKE_NOW="$3" run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *"BARRIER COMPLETE barrier_at=${2%Z}+00:00"* ]]
}

@test 'prepare and barrier refuse non-selector recovery, handoff and caller SHAs' {
  vault_world fencing
  recovery=$(printf 'd%.0s' {1..40}); ops=$(printf 'a%.0s' {1..40}); plane=$(printf 'c%.0s' {1..40})
  for case in "recovery|cloud['target_tags'] = {'sf-approved-sha': 'a' * 40, 'sf-recovery-sha': 'd' * 40, 'sf-recovery-until': '2026-12-01T00:00:00Z'}; cloud['non_capable'] = ['d' * 40]|sf-recovery-sha entry primary SHA $recovery is not selector-capable" \
              "handoff|cloud['target_tags'] = {'sf-approved-sha': 'e' * 40}|handoff unresolved for primary" \
              "ops|cloud['non_capable'] = ['a' * 40]|ph-ops.yml entry primary SHA $ops is not selector-capable" \
              "plane|cloud['non_capable'] = ['c' * 40]|ph-vault-move.yml entry main SHA $plane is not selector-capable"; do
    IFS='|' read -r name statement message <<<"$case"
    vault_edit "cloud.pop('target_tags', None); cloud.pop('non_capable', None); $statement"
    for phase in prepare barrier; do
      run boot vault-move --phase "$phase" --apply
      [ "$status" -eq 1 ] || { echo "$name $phase: $output"; false; }
      [[ "$output" == *"Barrier refused: $message"* ]] || { echo "$name $phase: $output"; false; }
    done
  done
  vault_assert "assert load('config/instance.tfvars.json')['vault_move']['state'] == 'fencing'"
  assert_nothing_barrier
}

@test 'barrier refuses an active target without a fence receipt' {
  vault_world fencing "primary second"
  vault_edit "(home / 'config/receipts/vault-fence-second.json').unlink()"
  run barrier --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Barrier refused: active target second has no fence receipt'* ]]
  # A decommissioning target whose VM still runs needs its fence too.
  vault_edit "t = load('config/targets/second.json'); t['status'] = 'decommissioning'; save('config/targets/second.json', t)"
  run barrier --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Barrier refused: active target second has no fence receipt'* ]]
  assert_nothing_barrier
  # A decommissioned target is ignored.
  vault_edit "t = load('config/targets/second.json'); t['status'] = 'decommissioned'; save('config/targets/second.json', t)"
  run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  # A parked target (no VM) is writer-absent and needs no fence.
  vault_edit "cloud['empty_vm_rgs'] = ['rg-example']; (home / 'config/receipts/vault-fence-primary.json').unlink()"
  SF_FAKE_NOW=2026-11-30T13:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  vault_assert "b = load('config/receipts/vault-move.json')['barrier']; assert b['writer_absent'] == ['primary'], b"
  # The fence manifest alone is not enough: its blob must exist in the destination.
  vault_edit "cloud.pop('empty_vm_rgs')"
  vault_world fencing
  export NO_FENCE_BLOB=1
  run barrier --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Barrier refused: active target primary has no fence receipt'* ]]
}

@test "prepare, trust and barrier refuse before any grant removal when main's ph-backup-verify caller lacks the input" {
  vault_world none
  vault_edit "p = '.github/workflows/ph-backup-verify.yml'; t = base64.b64decode(cloud['files'][p]).decode().replace('      delegation_probe:\n        required: false\n        type: boolean\n        default: false\n', ''); cloud['files'][p] = base64.b64encode(t.encode()).decode()"
  run boot vault-move --phase prepare --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Barrier refused: ph-backup-verify caller on main lacks the delegation_probe input'* ]]
  vault_assert "assert load('config/instance.tfvars.json')['vault_move']['state'] == 'none'"
  vault_state fencing
  : > "$CALLS"
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Barrier refused: ph-backup-verify caller on main lacks the delegation_probe input'* ]]
  refute_match '^terraform' "$CALLS"
  run barrier
  [ "$status" -eq 1 ]
  [[ "$output" == *'lacks the delegation_probe input'* ]]
  run barrier --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'lacks the delegation_probe input'* ]]
  assert_nothing_barrier
  vault_world fencing
  vault_edit "cloud['writer_grants'] = True"
  run barrier
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'PRECONDITIONS PASSED; source writer grants still present: the Owner applies the source trust with backup_writers_enabled=false next'* ]]
  destination=$(python3 -c 'import uuid; print(uuid.UUID(int=40))')
  : > "$CALLS"
  run boot trust --target primary --vault-subscription "$destination" --subscription "$TARGET_SUB" --resource-group rg-example --location example-region --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'backup_writers_enabled=false applies to the source trust only'* ]]
  refute_match '^terraform' "$CALLS"
  assert_nothing_barrier
}

@test 'source barrier trust lifts only the backup account lock around the writer delete and restores it' {
  vault_world fencing
  vault_edit "cloud['writer_grants'] = True"
  export FAIL='apply -input=false -auto-approve'
  run trust --apply
  [ "$status" -eq 1 ]
  assert_locks_restored
  assert_clean
  vault_assert "assert cloud['writer_grants'] is True"
  unset FAIL
  : > "$CALLS"
  run trust --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  assert_locks_restored
  assert_clean
  vault_assert "assert cloud['writer_grants'] is False"
  python3 - <<'PY'
import os
from pathlib import Path
lines=Path(os.environ['CALLS']).read_text().splitlines()
deletes=[i for i,l in enumerate(lines) if l.startswith('az lock delete ')]
restores=[i for i,l in enumerate(lines) if l.startswith('az rest --method put ') and '/locks/' in l]
apply=[i for i,l in enumerate(lines) if l.startswith('terraform ') and ' apply ' in l]
assert len(deletes)==len(restores)==1 and len(apply)==1, (deletes, restores, apply)
assert '/storageAccounts/examplebackups/providers/Microsoft.Authorization/locks/' in lines[deletes[0]], lines[deletes[0]]
assert deletes[0]<apply[0]<restores[0]
assert lines[apply[0]].endswith(' -refresh=false') or ' -refresh=false ' in lines[apply[0]], lines[apply[0]]
PY
}

@test 'source barrier trust keeps the backup account lock when no writer grant is left' {
  vault_world fencing
  run trust
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" != *'lift the backup account CanNotDelete lock'* ]]
  run trust --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  refute_match '^az lock delete ' "$CALLS"
  refute_match 'refresh=false' "$CALLS"
  grep -E '^terraform .* apply ' "$CALLS"
  [ ! -e "$SF_INSTANCE_DIR/locks.json" ]
  assert_clean
  # The dry run still names the lock while a grant is there.
  vault_edit "cloud['writer_grants'] = True"
  run trust
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'lift the backup account CanNotDelete lock'* ]]
}

@test 'trust and barrier refuse a backup_writers_enabled that is not a JSON boolean' {
  vault_world fencing
  vault_edit "p = '.github/workflows/ph-backup-verify.yml'; t = base64.b64decode(cloud['files'][p]).decode().replace('      delegation_probe:\n        required: false\n        type: boolean\n        default: false\n', ''); cloud['files'][p] = base64.b64encode(t.encode()).decode()"
  vault_edit "v = load('config/instance.tfvars.json'); v['backup_writers_enabled'] = 'false'; save('config/instance.tfvars.json', v)"
  : > "$CALLS"
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'backup_writers_enabled must be the JSON boolean true or false'* ]]
  refute_match '^terraform' "$CALLS"
  vault_world fencing
  vault_edit "cloud['writer_grants'] = True"
  vault_edit "v = load('config/instance.tfvars.json'); v['backup_writers_enabled'] = 'false'; save('config/instance.tfvars.json', v)"
  run barrier
  [ "$status" -eq 1 ]
  [[ "$output" == *'backup_writers_enabled must be the JSON boolean true or false'* ]]
  [[ "$output" != *'PRECONDITIONS PASSED'* ]]
  assert_nothing_barrier
}

@test 'barrier refuses while source writer grants are still present' {
  vault_world fencing
  vault_edit "cloud['writer_grants'] = True"
  run barrier --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Barrier refused: source writer grants still present'* ]]
  grep -E 'role assignment list --scope /subscriptions/.*/storageAccounts/examplebackups/blobServices/default/containers/backups --include-inherited' "$CALLS"
  assert_nothing_barrier
}

@test 'barrier evidence accepts only denied runs from main at the expected SHA' {
  vault_world fencing
  SF_FAKE_NOW=2026-11-30T12:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'NEXT approve the ph-vault-move barrier-check run and the ph-backup-verify run, then rerun sf-bootstrap.sh vault-move --phase barrier --apply'* ]]
  grep -F 'GH_BODY {"inputs": {"phase": "barrier-check", "target": "primary"}, "ref": "main"}' "$CALLS"
  grep -F 'GH_BODY {"inputs": {"delegation_probe": "true", "target": ""}, "ref": "main"}' "$CALLS"
  refute_match 'revoke-delegation-keys' "$CALLS"
  SF_FAKE_NOW=2026-11-30T13:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [ "$(grep -c 'storage account revoke-delegation-keys --name examplebackups --resource-group rg-example-vault' "$CALLS")" -eq 1 ]
  SF_FAKE_NOW=2026-11-30T14:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'BARRIER COMPLETE barrier_at=2026-11-30T13:00:00+00:00'* ]]
  [ "$(grep -c 'revoke-delegation-keys' "$CALLS")" -eq 1 ]
  vault_assert "
b = load('config/receipts/vault-move.json')['barrier']
assert b['stage'] == 'complete' and b['barrier_at'] == b['revocations'][-1]['revoked_at'] == '2026-11-30T13:00:00+00:00', b
runs = [(r['workflow'], r['run_id'], r['run_attempt']) for e in b['evidence'] for r in e['runs']]
assert runs == [('ph-vault-move.yml', 500, 1), ('ph-backup-verify.yml', 501, 1), ('ph-vault-move.yml', 502, 1), ('ph-backup-verify.yml', 503, 1)], runs
assert [e['verdict'] for e in b['evidence']] == ['denied', 'denied'], b['evidence']"
}

@test 'a barrier round without a run is replaced after one hour, not at the evidence limit' {
  vault_world fencing
  # The process stopped between the save of the round and the dispatch of both runs.
  SF_FAKE_NOW=2026-11-30T12:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  vault_edit "cloud['hidden_runs'] = ['500', '501']"
  SF_FAKE_NOW=2026-11-30T12:59:59Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'NOT DENIED ph-vault-move.yml run - attempt - - -: pending'* ]]
  vault_assert "b = load('config/receipts/vault-move.json')['barrier']; assert len(b['rounds']) == 1 and b['rounds'][0]['verdict'] is None, b"
  SF_FAKE_NOW=2026-11-30T13:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'NOT DENIED ph-vault-move.yml run - attempt - - -: no run found'* ]]
  [[ "$output" == *'NEXT rerun sf-bootstrap.sh vault-move --phase barrier --apply for a new probe round'* ]]
  vault_assert "b = load('config/receipts/vault-move.json')['barrier']; assert b['rounds'][0]['verdict'] == 'not-denied' and b['stage'] == 'probe-before-revoke', b"
  barrier_sequence 2026-11-30T14:00:00Z 2026-11-30T15:00:00Z 2026-11-30T16:00:00Z
}

@test 'a barrier round stays open while one of its runs still waits' {
  vault_world fencing
  # The process stopped between the two dispatches: run 500 waits for approval, and 501 does not exist.
  SF_FAKE_NOW=2026-11-30T12:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  vault_edit "cloud['hidden_runs'] = ['501']; cloud['waiting_runs'] = ['500']"
  SF_FAKE_NOW=2026-11-30T14:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'NOT DENIED ph-vault-move.yml run 500 attempt 1 - -: pending'* ]]
  [[ "$output" == *'NOT DENIED ph-backup-verify.yml run - attempt - - -: no run found'* ]]
  [[ "$output" != *'for a new probe round'* ]]
  vault_assert "b = load('config/receipts/vault-move.json')['barrier']; assert len(b['rounds']) == 1 and b['rounds'][0]['verdict'] is None, b"
  # The operator rejects or approves it, and the round can close.
  vault_edit "cloud['waiting_runs'] = []"
  SF_FAKE_NOW=2026-11-30T15:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  vault_assert "b = load('config/receipts/vault-move.json')['barrier']; assert b['rounds'][0]['verdict'] == 'not-denied', b"
}

@test 'barrier repeats probing while a run reports allowed and fails at 24 h' {
  vault_world fencing
  SF_FAKE_NOW=2026-11-30T12:00:00Z run barrier --apply
  [ "$status" -eq 0 ]
  export PROBE_RESULT=allowed
  SF_FAKE_NOW=2026-11-30T13:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'NOT DENIED ph-vault-move.yml run 500 attempt 1 mint primary: delegation key allowed'* ]]
  SF_FAKE_NOW=2026-11-30T14:00:00Z run barrier --apply
  [ "$status" -eq 0 ]
  SF_FAKE_NOW=2026-11-30T15:00:00Z run barrier --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'NOT DENIED ph-vault-move.yml run 502 attempt 1 mint primary: delegation key allowed'* ]]
  vault_assert "b = load('config/receipts/vault-move.json')['barrier']; assert b['stage'] == 'probe-before-revoke' and len(b['rounds']) == 2 and not b['revocations'], b"
  SF_FAKE_NOW=2026-12-01T12:00:00Z run barrier --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Barrier evidence limit reached; rerun sf-bootstrap.sh vault-move --phase barrier --apply for a fresh 24 h limit'* ]]
  refute_match 'revoke-delegation-keys' "$CALLS"
}

@test 'a key issued after revocation triggers another revocation' {
  vault_world fencing
  SF_FAKE_NOW=2026-11-30T12:00:00Z run barrier --apply
  SF_FAKE_NOW=2026-11-30T13:00:00Z run barrier --apply
  [ "$status" -eq 0 ]
  PROBE_RESULT=allowed SF_FAKE_NOW=2026-11-30T14:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [ "$(grep -c 'revoke-delegation-keys' "$CALLS")" -eq 2 ]
  SF_FAKE_NOW=2026-11-30T15:00:00Z run barrier --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'BARRIER COMPLETE barrier_at=2026-11-30T14:00:00+00:00'* ]]
  vault_assert "b = load('config/receipts/vault-move.json')['barrier']; assert [r['revoked_at'] for r in b['revocations']] == ['2026-11-30T13:00:00+00:00', '2026-11-30T14:00:00+00:00'], b"
}

@test 'a round after the revocation that proves nothing triggers another revocation' {
  # A failed run is refused before its records are read, so an allowed record in it is never seen.
  for setting in RUN_CONCLUSION=failure RUN_CONCLUSION=cancelled PROBE_MODE=missing; do
    rm -rf "$SF_INSTANCE_DIR"
    python3 "$BATS_TEST_DIRNAME/fixture.py" init
    vault_world fencing
    : > "$CALLS"
    SF_FAKE_NOW=2026-11-30T12:00:00Z run barrier --apply
    SF_FAKE_NOW=2026-11-30T13:00:00Z run barrier --apply
    [ "$status" -eq 0 ] || { echo "$setting: $output"; false; }
    export PROBE_RESULT=allowed "${setting?}"
    SF_FAKE_NOW=2026-11-30T14:00:00Z run barrier --apply
    [ "$status" -eq 0 ] || { echo "$setting: $output"; false; }
    [[ "$output" == *'NOT DENIED ph-vault-move.yml run 502 attempt 1 '* ]] || { echo "$setting: $output"; false; }
    [ "$(grep -c 'revoke-delegation-keys' "$CALLS")" -eq 2 ] || { echo "$setting"; false; }
    unset PROBE_RESULT "${setting%%=*}"
    SF_FAKE_NOW=2026-11-30T15:00:00Z run barrier --apply
    [ "$status" -eq 0 ] || { echo "$setting: $output"; false; }
    [[ "$output" == *'BARRIER COMPLETE barrier_at=2026-11-30T14:00:00+00:00'* ]] || { echo "$setting: $output"; false; }
  done
}

@test 'an allowed post-revoke verdict is saved with the revoke stage, so a restart revokes again' {
  vault_world fencing
  SF_FAKE_NOW=2026-11-30T12:00:00Z run barrier --apply
  SF_FAKE_NOW=2026-11-30T13:00:00Z run barrier --apply
  [ "$status" -eq 0 ]
  # SIGTERM right after the save that records the allowed verdict: the process stops before any later save.
  crash=$(cat <<'PYCRASH'
import importlib.util, os, signal, sys
from datetime import datetime
from unittest.mock import patch
script = sys.argv.pop(1); sys.argv[0] = script
spec = importlib.util.spec_from_file_location('crash_bootstrap', script)
boot = importlib.util.module_from_spec(spec); spec.loader.exec_module(boot)
save = boot.Bootstrap.save
def crashing(self, name, value, plain=False):
    save(self, name, value, plain)
    rounds = (value.get('barrier') or {}).get('rounds', []) if name == 'config/receipts/vault-move.json' else []
    if rounds and rounds[-1].get('verdict') == 'not-denied':
        os.kill(os.getpid(), signal.SIGTERM)
now = datetime.fromisoformat(os.environ['SF_FAKE_NOW'].replace('Z', '+00:00'))
with patch.object(boot, '_utcnow', return_value=now), patch.object(boot.Bootstrap, 'save', crashing):
    boot.cli()
PYCRASH
)
  PROBE_RESULT=allowed SF_FAKE_NOW=2026-11-30T14:00:00Z run python3 -c "$crash" "$BATS_TEST_DIRNAME/../bootstrap.py"     vault-move --phase barrier --apply --attempts 1 --retry-delay 0
  [ "$status" -ne 0 ]
  [[ "$output" == *'Interrupted by signal'* ]] || { echo "$output"; false; }
  [ "$(grep -c 'revoke-delegation-keys' "$CALLS")" -eq 1 ]
  vault_assert "b = load('config/receipts/vault-move.json')['barrier']; assert b['rounds'][-1]['verdict'] == 'not-denied' and b['stage'] == 'revoke', b"
  SF_FAKE_NOW=2026-11-30T15:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [ "$(grep -c 'revoke-delegation-keys' "$CALLS")" -eq 2 ]
}

@test 'a source object newer than the last revocation sends the rerun back to revoke for a later barrier_at' {
  vault_world fencing
  SF_FAKE_NOW=2026-11-30T12:00:00Z run barrier --apply
  SF_FAKE_NOW=2026-11-30T13:00:00Z run barrier --apply
  [ "$status" -eq 0 ]
  vault_edit "cloud['source_extra'] = [
  {'name': 'backups/late.age', 'versionId': 'late-version', 'properties': {'creationTime': '2026-11-30T13:30:00+00:00', 'etag': '\"0x4\"'}}]"
  SF_FAKE_NOW=2026-11-30T14:00:00Z run barrier --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Source object backups/late.age created at 2026-11-30T13:30:00+00:00 after the final revocation; rerun the barrier'* ]]
  vault_assert "b = load('config/receipts/vault-move.json')['barrier']; assert b['stage'] == 'revoke' and b['barrier_at'] is None, b"
  SF_FAKE_NOW=2026-11-30T15:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [ "$(grep -c 'revoke-delegation-keys' "$CALLS")" -eq 2 ]
  SF_FAKE_NOW=2026-11-30T16:00:00Z run barrier --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'BARRIER COMPLETE barrier_at=2026-11-30T15:00:00+00:00'* ]]
}

@test 'stub probe runs that are not evidence are rejected as not denied' {
  for mode in PROBE_MODE=missing PROBE_MODE=two-records PROBE_MODE=echoed PROBE_MODE=wrong-attempt RUN_BRANCH=other \
              RUN_SHA=ffffffffffffffffffffffffffffffffffffffff DISPATCH:REJECT_DISPATCH=ph-backup-verify.yml DISPATCH:DOUBLE_RUN=ph-vault-move.yml \
              PROBE_MODE=destination-client PROBE_MODE=other-client PROBE_MODE=extra-allowed RUN_SHAPE=bad; do
    rm -rf "$SF_INSTANCE_DIR"
    python3 "$BATS_TEST_DIRNAME/fixture.py" init
    vault_world fencing
    setting=${mode#DISPATCH:}
    if [[ "$mode" == DISPATCH:* ]]; then export "${setting?}"; fi
    SF_FAKE_NOW=2026-11-30T12:00:00Z run barrier --apply
    [ "$status" -eq 0 ] || { echo "$mode: $output"; false; }
    export "${setting?}"
    SF_FAKE_NOW=2026-11-30T13:00:00Z run barrier --apply
    [ "$status" -eq 0 ] || { echo "$mode: $output"; false; }
    [[ "$output" == *'NOT DENIED '* ]] || { echo "$mode: $output"; false; }
    if [ "$mode" = RUN_SHAPE=bad ]; then [[ "$output" == *'untrusted run metadata (live probe P15)'* ]]; fi
    vault_assert "b = load('config/receipts/vault-move.json')['barrier']; assert b['stage'] == 'probe-before-revoke' and not b['revocations'], b"
    unset "${setting%%=*}"
  done
  refute_match 'revoke-delegation-keys' "$CALLS"
}

@test 'revoke refuses a revocation target other than the source backup account' {
  vault_world fencing
  SF_FAKE_NOW=2026-11-30T12:00:00Z run barrier --apply
  [ "$status" -eq 0 ]
  vault_edit "
m = load('migration.json')
m['source']['backup_account'] = 'destinationbackups'
m['source']['backups_scope'] = m['source']['backups_scope'].replace('/storageAccounts/examplebackups/', '/storageAccounts/destinationbackups/')
save('migration.json', m)"
  before=$(cat "$SF_INSTANCE_DIR/config/receipts/vault-move.json")
  SF_FAKE_NOW=2026-11-30T13:00:00Z run barrier --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Barrier refused: revocation target is not the source backup account'* ]]
  refute_match 'revoke-delegation-keys' "$CALLS"
  [ "$(cat "$SF_INSTANCE_DIR/config/receipts/vault-move.json")" = "$before" ]
}

@test 'race: a pre-stop backup injected before the barrier appears in the destination' {
  vault_world fencing
  run boot vault-move --phase backups --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  receipt="receipts/primary/backup-90-1-$(printf 'f%.0s' {1..32}).json"
  vault_edit "cloud['source_extra'] = [
  {'name': 'backups/prestop.age', 'versionId': 'prestop-version', 'properties': {'creationTime': '2026-11-30T11:00:00+00:00', 'etag': '\"0x2\"'}},
  {'name': '$receipt', 'versionId': 'receipt-version', 'properties': {'creationTime': '2026-11-30T11:00:00+00:00', 'etag': '\"0x3\"'}}]"
  barrier_sequence 2026-11-30T12:00:00Z 2026-11-30T13:00:00Z 2026-11-30T14:00:00Z
  SF_FAKE_NOW=2026-11-30T15:00:00Z run boot vault-move --phase backups --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  grep -E 'HTTP PUT https://destinationbackups.blob.core.windows.net/backups/backups/migrated/[0-9a-f]{64}.age' "$CALLS"
  grep -F "HTTP PUT https://destinationbackups.blob.core.windows.net/backups/$receipt" "$CALLS"
  vault_assert "
m = load('config/migration/map.json'); r = load('config/receipts/vault-move.json')
assert m['barrier_at'] == r['barrier']['barrier_at'] == '2026-11-30T13:00:00+00:00', (m, r['barrier'])
assert set(m['entries']) == set(m['source_etags']) == {'backups/retained.age', 'backups/prestop.age', '$receipt'}, m
assert r['backups']['complete'] is True and r['backups']['post_barrier'] == [] and r['backups']['objects'] == 3, r['backups']"
  assert_destination_resolves backups/prestop.age
  assert_destination_resolves "$receipt"
  assert_clean
}

@test 'backups copies receipts and records post-barrier writes' {
  vault_world fencing
  barrier_sequence 2026-11-30T12:00:00Z 2026-11-30T13:00:00Z 2026-11-30T14:00:00Z
  vault_edit "cloud['source_extra'] = [{'name': 'receipts/primary/stop-91-1.json', 'versionId': 'late-version', 'properties': {'creationTime': '2026-11-30T13:30:00+00:00', 'lastModified': '2026-11-30T13:30:00+00:00', 'etag': '\"0x4\"'}}]"
  SF_FAKE_NOW=2026-11-30T15:00:00Z run boot vault-move --phase backups --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'POST-BARRIER receipts/primary/stop-91-1.json 2026-11-30T13:30:00+00:00'* ]]
  assert_recovery_lines
  [[ "$output" == *'dispatch ph-vault-move phase=switch target=primary'* ]]
  grep -F 'HTTP PUT https://destinationbackups.blob.core.windows.net/backups/receipts/primary/stop-91-1.json' "$CALLS"
  vault_assert "
r = load('config/receipts/vault-move.json')
assert r['backups']['post_barrier'] == [{'name': 'receipts/primary/stop-91-1.json', 'server_time': '2026-11-30T13:30:00+00:00'}], r['backups']
assert load('config/migration/map.json')['entries']['receipts/primary/stop-91-1.json'] == 'receipts/primary/stop-91-1.json'"
}

@test 'barrier rerun after post-barrier write' {
  vault_world fencing
  barrier_sequence 2026-11-30T12:00:00Z 2026-11-30T13:00:00Z 2026-11-30T14:00:00Z
  vault_edit "cloud['source_extra'] = [{'name': 'receipts/primary/stop-92-1.json', 'versionId': 'late-version', 'properties': {'creationTime': '2026-11-30T13:30:00+00:00', 'etag': '\"0x5\"'}}]"
  SF_FAKE_NOW=2026-11-30T15:00:00Z run boot vault-move --phase backups --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'POST-BARRIER receipts/primary/stop-92-1.json 2026-11-30T13:30:00+00:00'* ]]
  # The re-list check refuses while a write after barrier_at stands.
  vault_state switched
  SF_FAKE_NOW=2026-11-30T15:30:00Z run boot vault-move --phase backups
  [ "$status" -eq 1 ]
  [[ "$output" == *'POST-BARRIER receipts/primary/stop-92-1.json'* ]]
  vault_state fencing
  # The rerun re-evaluates every precondition: an injected non-selector caller SHA refuses, then is removed.
  vault_edit "cloud['non_capable'] = ['c' * 40]"
  SF_FAKE_NOW=2026-11-30T16:00:00Z run barrier --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'is not selector-capable'* ]]
  vault_edit "cloud['non_capable'] = []"
  barrier_sequence 2026-11-30T16:00:00Z 2026-11-30T17:00:00Z 2026-11-30T18:00:00Z
  SF_FAKE_NOW=2026-11-30T19:00:00Z run boot vault-move --phase backups --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" != *'POST-BARRIER'* ]]
  vault_assert "
r = load('config/receipts/vault-move.json'); m = load('config/migration/map.json')
assert r['barrier']['barrier_at'] == '2026-11-30T17:00:00+00:00' and r['barrier_history'][0]['barrier_at'] == '2026-11-30T13:00:00+00:00', r
assert r['barrier_history'][0]['evidence'] and r['barrier']['evidence']
assert r['backups']['post_barrier'] == [] and m['barrier_at'] == '2026-11-30T17:00:00+00:00' and 'receipts/primary/stop-92-1.json' in m['entries'], (r, m)"
  assert_destination_resolves receipts/primary/stop-92-1.json
  vault_state switched
  SF_FAKE_NOW=2026-11-30T20:00:00Z run boot vault-move --phase backups
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'SOURCE QUIESCENT barrier_at=2026-11-30T17:00:00+00:00 objects=2'* ]]
}

@test 'pause applies only to state and keys' {
  vault_world none
  vault_edit "m = load('migration.json'); m['paused'] = False; save('migration.json', m)"
  for phase in state keys; do
    run boot vault-move --phase "$phase"
    [ "$status" -eq 1 ]
    [[ "$output" == *'Pause state-changing workflows and acquire migration lock first'* ]]
  done
  run boot vault-move --phase prepare
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'DRY-RUN: stage vault_move.state=fencing for review'* ]]
  [[ "$output" == *'NEXT review and merge config/instance.tfvars.json; then approve ph-vault-move phase=fence for each active target'* ]]
  vault_assert "assert load('config/instance.tfvars.json')['vault_move']['state'] == 'none'"
  vault_state fencing
  run barrier
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  run boot vault-move --phase backups
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  refute_match 'GH_BODY|HTTP PUT|revoke-delegation-keys' "$CALLS"
}

@test 'backups refuses unexpected objects, receipt collisions and ambiguous versions' {
  vault_world fencing
  vault_edit "cloud['source_extra'] = [{'name': 'other/object.bin', 'versionId': 'v', 'properties': {'creationTime': '2026-11-01T00:00:00+00:00', 'etag': '\"0x6\"'}}]"
  run boot vault-move --phase backups --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Unexpected source object other/object.bin'* ]]
  assert_clean
  vault_edit "cloud['source_extra'] = [{'name': 'receipts/primary/sas-1-1.json', 'versionId': 'v', 'properties': {'creationTime': '2026-11-01T00:00:00+00:00', 'etag': '\"0x7\"'}}]
cloud['blob_copies']['https://destinationbackups.blob.core.windows.net/backups/receipts/primary/sas-1-1.json'] = base64.b64encode(b'different').decode()"
  run boot vault-move --phase backups --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Receipt name collision: receipts/primary/sas-1-1.json'* ]]
  refute_match 'HTTP PUT .*receipts/primary/sas-1-1.json' "$CALLS"
  assert_clean
  vault_edit "cloud['source_extra'] = []; cloud['blob_copies'] = {}"
  DUPLICATE_VERSION=1 run boot vault-move --phase backups --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Ambiguous source versions for backups/retained.age'* ]]
  assert_clean
}

@test 'backups and the post-switch check skip ph-selftest objects and still refuse other unknown names' {
  vault_world fencing
  vault_edit "cloud['source_extra'] = [{'name': 'selftest/primary-77-1.bin', 'versionId': 'v', 'properties': {'creationTime': '2026-11-01T00:00:00+00:00', 'etag': '\"0x6\"'}}]"
  run boot vault-move --phase backups --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  refute_match 'HTTP PUT .*selftest/' "$CALLS"
  vault_assert "
m = load('config/migration/map.json'); r = load('config/receipts/vault-move.json')
assert set(m['entries']) == set(m['source_etags']) == {'backups/retained.age'}, m
assert r['backups']['complete'] is True and r['backups']['objects'] == 1 and r['backups']['selftest'] == ['selftest/primary-77-1.bin'], r['backups']"
  vault_state switched
  vault_edit "save('config/migration/map.json', {'barrier_at': '2026-11-30T10:00:00+00:00', 'entries': {'backups/retained.age': 'backups/migrated/' + '0' * 64 + '.age'}, 'source_etags': {'backups/retained.age': '\"0x1\"'}})"
  run boot vault-move --phase backups
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'SOURCE QUIESCENT barrier_at=2026-11-30T10:00:00+00:00 objects=1'* ]]
  vault_state fencing
  vault_edit "cloud['source_extra'] = [{'name': 'selftest/other.bin', 'versionId': 'v', 'properties': {'creationTime': '2026-11-01T00:00:00+00:00', 'etag': '\"0x7\"'}}]"
  run boot vault-move --phase backups --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Unexpected source object selftest/other.bin'* ]]
}

@test 'post-switch source check' {
  vault_world switched
  vault_edit "save('config/migration/map.json', {'barrier_at': '2026-11-30T10:00:00+00:00', 'entries': {'backups/retained.age': 'backups/migrated/' + '0' * 64 + '.age'}, 'source_etags': {'backups/retained.age': '\"0x1\"'}})"
  run boot vault-move --phase backups
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'SOURCE QUIESCENT barrier_at=2026-11-30T10:00:00+00:00 objects=1'* ]]
  vault_edit "cloud['source_extra'] = [{'name': 'receipts/primary/stop-93-1.json', 'versionId': 'v', 'properties': {'creationTime': '2026-11-30T11:00:00+00:00', 'etag': '\"0x8\"'}}]"
  run boot vault-move --phase backups
  [ "$status" -eq 1 ]
  [[ "$output" == *'POST-BARRIER receipts/primary/stop-93-1.json 2026-11-30T11:00:00+00:00'* ]]
  vault_edit "cloud['source_extra'] = [{'name': 'receipts/primary/stop-94-1.json', 'versionId': 'v', 'properties': {'creationTime': '2026-11-30T09:00:00+00:00', 'etag': '\"0x9\"'}}]"
  run boot vault-move --phase backups
  [ "$status" -eq 1 ]
  [[ "$output" == *'UNCOPIED receipts/primary/stop-94-1.json 2026-11-30T09:00:00+00:00'* ]]
  vault_edit "cloud['source_extra'] = []"
  OVERWRITE_ETAG=backups/retained.age run boot vault-move --phase backups
  [ "$status" -eq 1 ]
  [[ "$output" == *'POST-BARRIER backups/retained.age'* ]]
  refute_match 'HTTP PUT' "$CALLS"
  vault_assert "assert not (home / 'config/receipts/vault-move.json').exists()"
}

@test 'prepare refuses placeholder destination client IDs' {
  vault_world none
  vault_edit "v = load('config/instance.tfvars.json'); v['vault_move']['destination']['client_ids']['mint'] = '0' * 8 + '-0000-0000-0000-' + '0' * 12; save('config/instance.tfvars.json', v)"
  run boot vault-move --phase prepare --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'vault_move destination client IDs are placeholders; apply trust on the destination and fill them first'* ]]
  vault_assert "assert load('config/instance.tfvars.json')['vault_move']['state'] == 'none'"
  vault_edit "v = load('config/instance.tfvars.json'); v['vault_move']['destination']['client_ids']['mint'] = g(26); save('config/instance.tfvars.json', v)"
  run boot vault-move --phase prepare --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  vault_assert "assert load('config/instance.tfvars.json')['vault_move']['state'] == 'fencing'"
}

# PR12: config-only drill targets (target --drill) and the single-foreign-tenant guard.
drill_edit() {
  python3 - "$1" <<'PYDRILL'
import json, os, sys
from pathlib import Path
home = Path(os.environ['SF_INSTANCE_DIR']); db = Path(os.environ['FAKE_DB'])
def load(name): return json.loads((home / name).read_text())
def save(name, value):
    (home / name).parent.mkdir(parents=True, exist_ok=True)
    (home / name).write_text(json.dumps(value))
cloud = json.loads(db.read_text())
exec(sys.argv[1])
db.write_text(json.dumps(cloud))
PYDRILL
}
drill_snapshot() {
  rm -rf "${BATS_TEST_TMPDIR:?}/${1:?}" && cp -a "$SF_INSTANCE_DIR" "$BATS_TEST_TMPDIR/$1"
}
# Prints every path that differs between the snapshot and the instance directory (added, removed or changed).
drill_changed() {
  python3 - "$BATS_TEST_TMPDIR/$1" "$SF_INSTANCE_DIR" <<'PYCHANGED'
import sys
from pathlib import Path
before, after = Path(sys.argv[1]), Path(sys.argv[2])
def files(root): return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file()}
a, b = files(before), files(after)
for name in sorted(set(a) | set(b)):
    if a.get(name) != b.get(name): print(name)
PYCHANGED
}
drill_refs() {
  wp6_config ops
  drill_edit "
source = 'example-org/example-instance/.github/workflows/'
v = load('config/instance.tfvars.json'); c = load('config/receipts/oidc.json')
for file in ('ph-ops', 'ph-power', 'ph-cost-guard', 'ph-backup-verify'):
    ref = source + file + '.yml@' + 'c' * 40
    v['workflow_refs']['ops'][file + '-drill'] = ref
    c['claims']['ops'][file + '-drill'] = {'job_workflow_ref': ref, 'sub': c['sub_claim_prefix'] + ':environment:ops:job_workflow_ref:' + ref, 'environment': 'ops'}
save('config/instance.tfvars.json', v); save('config/receipts/oidc.json', c)
save('probe-request.json', {'nonce': 'fixture-nonce', 'refs': v['workflow_refs'], 'caller_sha': 'a' * 40})
cloud['release_shas'] = ['a' * 40, 'c' * 40]
cloud['vm_ids'] = {'rg-example-drill': '/mock/virtualMachines/drill'}
cloud['vm_tags'] = {'/mock/virtualMachines/drill': {'sf-approved-sha': 'c' * 40}}
"
}

@test 'PR12 E.4 target --drill drill --apply writes only the drill target file' {
  run trust --apply
  [ "$status" -eq 0 ]
  drill_snapshot before
  : > "$CALLS"
  run boot target --drill drill
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'DRY-RUN: write config/targets/drill.json (drill target; config only, no trust or Terraform change)'* ]]
  [ -z "$(drill_changed before)" ]
  run boot target --drill drill --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [ "$(drill_changed before | tr '\n' ' ')" = "config/receipts/last-bootstrap-operation.json config/targets/drill.json " ]
  cmp "$BATS_TEST_TMPDIR/before/config/instance.tfvars.json" "$SF_INSTANCE_DIR/config/instance.tfvars.json"
  cmp "$BATS_TEST_TMPDIR/before/bootstrap.json" "$SF_INSTANCE_DIR/bootstrap.json"
  refute_match '^terraform |^gh |assignment create|group create' "$CALLS"
  drill_edit "
d = load('config/targets/drill.json'); trusted = load('config/targets/primary.json')
assert set(d) == {'subscription_resource_id', 'resource_group_name', 'location', 'rg_managed_by', 'status', 'is_drill', 'tenant', 'client_ids',
                  'role_home_target', 'plan_inputs', 'ops_workflow_refs'}, sorted(d)
assert d['subscription_resource_id'] == '/subscriptions/' + os.environ['VAULT_SUB'] and d['resource_group_name'] == 'rg-example-drill'
assert d['location'] == 'example-region' and d['rg_managed_by'] == 'trust' and d['status'] == 'active' and d['is_drill'] is True
assert d['tenant'] == 'tenant-placeholder' and d['role_home_target'] == 'primary' and d['ops_workflow_refs'] == {}
assert d['client_ids']['vault'] == trusted['client_ids']['vault']
assert d['client_ids']['target'] == {k: v for k, v in trusted['client_ids']['vault'].items() if k != 'mint'}
assert d['plan_inputs'] == {'vault': {'client_id': d['client_ids']['vault']['plan']}, 'target': {'target_client_id': d['client_ids']['vault']['plan']}}
assert load('config/receipts/last-bootstrap-operation.json')['mode'] == 'target'
"
}

@test 'PR12 E.4 target --drill gives a cross-tenant instance vault-tenant IDs' {
  export CROSS_TENANT=1
  run trust --apply
  [ "$status" -eq 0 ]
  : > "$CALLS"
  run boot target --drill drill --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  refute_match 'rg-example-trust|^terraform ' "$CALLS"
  drill_edit "
d = load('config/targets/drill.json'); trusted = load('config/targets/primary.json')
assert trusted['tenant'] == 'target-tenant-placeholder' and d['tenant'] == 'tenant-placeholder'
assert d['client_ids']['target']['plan'] == trusted['client_ids']['vault']['plan'] != trusted['client_ids']['target']['plan']
assert all(value.startswith('client-rg-example-vault-') for value in d['client_ids']['target'].values())
"
}

@test 'PR12 E.4 target --drill refusals write nothing' {
  run boot target --drill drill --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'run sf-bootstrap.sh trust first'* ]]
  run trust --apply
  [ "$status" -eq 0 ]
  drill_snapshot before
  : > "$CALLS"
  run boot target --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'target mode needs --drill NAME'* ]]
  run boot target --drill sample --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'set drill_target to sample in config/instance.tfvars.json through review first'* ]]
  run boot target --drill drill --location other-region --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'the drill resource group is in example-region'* ]]
  refute_match '^az ' "$CALLS"
  [ -z "$(drill_changed before)" ]
  drill_edit "h = load('config/targets/primary.json'); h['client_ids']['vault']['plan'] = 'client-stale'; save('config/targets/primary.json', h)"
  run boot target --drill drill --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Live vault-tenant client IDs differ from config/targets/primary.json'* ]]
  drill_edit "h = load('config/targets/primary.json'); h['client_ids']['vault']['plan'] = 'client-rg-example-vault-id-sf-plan'; save('config/targets/primary.json', h)"
  drill_edit "v = load('config/instance.tfvars.json'); v['drill_target'] = 'primary'; save('config/instance.tfvars.json', v)"
  run boot target --drill primary --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Target primary is a trust target; drill targets are config only'* ]]
  drill_edit "v = load('config/instance.tfvars.json'); v.pop('drill_target'); v.pop('location'); save('config/instance.tfvars.json', v)"
  run boot target --drill drill --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'run sf-bootstrap.sh trust first'* ]]
  [ ! -e "$SF_INSTANCE_DIR/config/targets/drill.json" ]
  refute_match '^terraform ' "$CALLS"
}

@test 'PR12 E.5 target --drill stages the drill callers from its live approved SHA' {
  run trust --apply
  [ "$status" -eq 0 ]
  drill_refs
  : > "$CALLS"
  run boot target --drill drill --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'Static caller changes staged'* ]]
  refute_match '^terraform |assignment create|PUT repos/' "$CALLS"
  python3 - <<'PYSTAGED'
import os
from pathlib import Path
home = Path(os.environ['SF_INSTANCE_DIR'])
for file in ('ph-ops', 'ph-power', 'ph-cost-guard', 'ph-backup-verify'):
    text = (home / '.github/workflows' / (file + '.yml')).read_text()
    assert '  target-drill:\n' in text and file + '.yml@' + 'c' * 40 + ' # v1.0.1' in text, text
    assert 'target-primary' not in text
PYSTAGED
  drill_edit "cloud['vm_tags'] = {'/mock/virtualMachines/drill': {}}"
  rm -r "$SF_INSTANCE_DIR/.github"
  run boot target --drill drill --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'Target drill has no live sf-approved-sha; callers cannot be staged'* ]]
  [ ! -e "$SF_INSTANCE_DIR/.github" ]
}

@test 'PR12 E.5 trust accepts an ops SHA approved only on the drill and still refuses a stale one' {
  run trust --apply
  [ "$status" -eq 0 ]
  run boot target --drill drill --apply
  [ "$status" -eq 0 ]
  drill_refs
  run trust --apply
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  grep -E '^az vm show --ids /mock/virtualMachines/drill ' "$CALLS"
  drill_edit "cloud['vm_tags'] = {'/mock/virtualMachines/drill': {'sf-approved-sha': 'd' * 40}}"
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Stale ops SHAs'* ]]
  [[ "$output" == *"workflow_refs.ops.ph-ops-drill"* ]]
}

@test 'PR12 E.5 trust refuses a drill target before any Azure call' {
  : > "$CALLS"
  run boot trust --target drill --vault-subscription "$VAULT_SUB" --subscription "$VAULT_SUB" --resource-group rg-example-drill --location example-region --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'drill targets are config only: use sf-bootstrap.sh target --drill NAME'* ]]
  drill_edit "save('config/targets/sample.json', {'is_drill': True})"
  run boot trust --target sample --vault-subscription "$VAULT_SUB" --subscription "$VAULT_SUB" --resource-group rg-example-drill --location example-region --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'drill targets are config only: use sf-bootstrap.sh target --drill NAME'* ]]
  refute_match '^az |^terraform ' "$CALLS"
}

@test 'PR12 E.6 a second foreign target tenant refuses before any grant' {
  drill_edit "v = load('config/instance.tfvars.json'); v['target_tenant_id'] = 'second-tenant-placeholder'; save('config/instance.tfvars.json', v)"
  export CROSS_TENANT=1
  run trust --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'Multiple foreign target tenants require an Owner-reviewed root composition'* ]]
  refute_match 'assignment create|^terraform ' "$CALLS"
  assert_clean
}

# The values of the operator before the first command of the guide that creates something. The private directory does not exist yet.
check_setup() {
  boot check --instance-dir "$BATS_TEST_TMPDIR/new" --org sample --operator-login operator --vault-subscription "$VAULT_SUB" \
    --subscription "$TARGET_SUB" --location exampleregion --prefix example --state-account examplestate --currency GBP \
    --hours 8 --monthly-credit 150 --headroom 80 --pilot-monthly-cap 80 "$@"
}
# checked OK FAILED UNKNOWN [option...]: every run reports every point, also after a failure.
checked() {
  local ok="$1" failed="$2" unknown="$3"
  export REGIONS="${REGIONS:-$PAIRED}"
  run check_setup "${@:4}"
  [ "$(grep -c '^OK: ' <<<"$output")" -eq "$ok" ]
  [ "$(grep -c '^FAILED: ' <<<"$output")" -eq "$failed" ]
  [ "$(grep -c '^NOT KNOWN: ' <<<"$output")" -eq "$unknown" ]
  [[ "$output" == *"CHECK: $ok OK, $failed FAILED, $unknown NOT KNOWN."* ]]
  [ "$status" -eq "$((failed > 0))" ]
}
PAIRED='{"value": [{"name": "exampleregion", "metadata": {"pairedRegion": [{"name": "pair-region"}]}}]}'

@test 'check reports every point as OK, and changes and writes nothing' {
  local before
  before=$(sha256sum "$FAKE_DB")
  checked 13 0 0
  [[ "$output" == *'OK: vCPU quota: Standard_B4as_v2 needs 4 vCPUs. Free: 10 in the region, 10 in the family'* ]]
  [[ "$output" == *'OK: Budget: Standard_B4as_v2 costs GBP 48.00 for 30 days with 8 hours a day'* ]]
  # A run after the vault exists: its names are the operator's own.
  NAMES_TAKEN='examplestate kv-example' OWN_VAULT=vaults checked 13 0 0
  [ "$(sha256sum "$FAKE_DB")" = "$before" ]
  [ ! -e "$BATS_TEST_TMPDIR/new" ]
  [[ "$output" != *$'\nAPPLY '* ]]
  # Every call is one of these reads. `az vm` and the like are not here: they register a missing provider.
  refute_match -v "^(az account (show|get-access-token) |az (role assignment|group|storage account) list |az provider show |az rest --method get --url https://management.azure.com/|az rest --method post --url https://management.azure.com/[^ ]*/(checkNameAvailability|Microsoft.CostManagement/(query|forecast))[?]|gh api --method GET |curl |HTTP GET https://(graph.microsoft.com/v1.0/me$|prices.azure.com/api/retail/prices[?]))" "$CALLS"
}

@test 'check uses no command that registers Microsoft.Storage while it is not registered' {
  PROVIDER_STUCK=1 checked 13 0 0
  refute_match '^az storage |provider register' "$CALLS"
}

@test 'check fails for an organization that is not on GitHub Enterprise and still reads the rest' {
  PLAN=team checked 12 1 0
  [[ "$output" == *'FAILED: GitHub plan: Verified GitHub Enterprise required'*'Use an organization on GitHub Enterprise'* ]]
}

@test 'check fails for a login that is not an owner of the organization' {
  MEMBER_ROLE=member checked 12 1 0
  [[ "$output" == *'FAILED: GitHub organization owner: your login is not an owner'* ]]
  MEMBER_STATE=pending checked 12 1 0
  GH_LOGIN=other checked 12 1 0
  [[ "$output" == *'FAILED: GitHub organization owner: gh is signed in as another user'* ]]
}

@test 'check fails without the Azure Owner role on each subscription' {
  NO_OWNER=1 checked 11 2 0
  [[ "$output" == *'FAILED: Azure Owner role, vault subscription: Operator must be Owner: give the Owner role'* ]]
  [[ "$output" == *'FAILED: Azure Owner role, target subscription: Operator must be Owner: give the Owner role'* ]]
}

@test 'check fails for a subscription type without cost data and for a subscription that is not active' {
  QUOTA_ID=AzureForStudents_2018-01-01 checked 12 1 0
  [[ "$output" == *'FAILED: Azure subscription type, target subscription: Azure gives no cost data'* ]]
  SUB_STATE=Warned checked 11 2 0
  [[ "$output" == *'FAILED: Azure subscription type, vault subscription: the state of the subscription is Warned'* ]]
  SUB_STATE=PastDue checked 13 0 0
}

@test 'check fails for one subscription with a spending limit until the risk is accepted' {
  SPENDING=On checked 13 0 0
  SPENDING=On checked 10 1 0 --subscription "$VAULT_SUB"
  [[ "$output" == *'FAILED: Azure subscription type, vault and target subscription: Spending-limited same-subscription vault refused'* ]]
  SPENDING=On checked 11 0 0 --subscription "$VAULT_SUB" --accept-vault-risk
}

@test 'check fails when Azure refuses the cost data or the forecast' {
  NO_COST=refused checked 11 2 0
  [[ "$output" == *'FAILED: Azure cost data: Azure refused the request or did not answer (403, RBACAccessDenied). Run'*'FAILED: Azure cost forecast: Azure refused the request or did not answer (403, RBACAccessDenied). Run'* ]]
  [[ "$output" != *private-material* && "$output" != *'"error"'* ]]
  NO_COST=offline checked 11 2 0
  [[ "$output" == *'FAILED: Azure cost data: Azure refused the request or did not answer (no error code). Run'* && "$output" != *private-material* && "$output" != *HTTPSConnectionPool* ]]
}

@test 'the cause of a refused cost request is only a status and an error code' {
  python3 - "$BATS_TEST_DIRNAME/../bootstrap.py" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location('bootstrap_cause', sys.argv[1])
module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
for text, cause in (
        ('ERROR: Too Many Requests({"error":{"code":"429","message":"Too many requests. Please retry."}})', '429'),
        ('ERROR: Forbidden({"error": {"code": "AuthorizationFailed", "message": "The client example-client"}})', '403, AuthorizationFailed'),
        ('WARNING: other text\nERROR: Bad Request({"error":{"code":"BadRequest","details":[{"code":"Other"}]}})', '400, BadRequest'),
        ('ERROR: Not Found({"error":{"code":"Example2NotFound"}})', '404, Example2NotFound'),
        ('ERROR: Service Unavailable(<html>example</html>)', '503'),
        ('ERROR: Forbidden({"error":{"code":"eyJ0eXAiOiJKV1Qi.example-token"}})', '403'),
        ('ERROR: Example Secret({"error":{"code":"' + 'x' * 61 + '"}})', 'no error code'),
        ('ERROR: Please run az login (example-login)', 'no error code'),
        ('', 'no error code')):
    assert module.azure_cause(text.encode()) == cause, (text, module.azure_cause(text.encode()))
PY
}

@test 'check asks a busy Azure for the cost data again' {
  boot_options=(--retry-delay 0)  # as many attempts as the operator gets, without the seconds between them
  COST_BUSY=2 checked 13 0 0
  [ "$(grep -c '^WAITING: Azure is busy. The read is repeated for up to 60 seconds' <<<"$output")" -eq 4 ]
  [ "$(grep -c 'CostManagement/query' "$CALLS")" -eq 3 ]
  python3 - "$BATS_TEST_DIRNAME/../bootstrap.py" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location('bootstrap_waits', sys.argv[1])
module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
attempts, delay = module.BUSY_WAIT
assert (attempts - 1) * delay == 60  # as the text says
PY
}

@test 'check says NOT KNOWN when Azure stays busy' {
  boot_options=(--retry-delay 0)
  COST_BUSY=99 checked 11 0 2
  [[ "$output" == *'NOT KNOWN: Azure cost data: Azure is busy (429). Wait a few minutes and run check again'*'NOT KNOWN: Azure cost forecast: Azure is busy (429). Wait a few minutes and run check again'* ]]
  [[ "$output" != *REFUSED* && "$output" != *'Enterprise Agreement'* && "$output" != *'Too Many Requests'* ]]
  # Only the first read waits, so that check takes one minute longer and not two.
  [ "$(grep -c '^WAITING' <<<"$output")" -eq 2 ]
  [ "$(grep -c 'CostManagement/query' "$CALLS")" -eq 3 ]
  [ "$(grep -c 'CostManagement/forecast' "$CALLS")" -eq 1 ]
}

@test 'check does not repeat a refused cost request' {
  boot_options=(--retry-delay 0)
  NO_COST=refused checked 11 2 0
  [[ "$output" == *'FAILED: Azure cost data: Azure refused the request'*'Enterprise Agreement'* && "$output" != *WAITING* ]]
  [ "$(grep -c 'CostManagement/query' "$CALLS")" -eq 1 ]
}

@test 'an interrupt ends the wait of check for a busy Azure' {
  boot_options=(--retry-delay 5)
  COST_BUSY=99 SIGNAL_BUSY=1 run check_setup
  [ "$status" -eq 1 ]
  [[ "$output" == *'WAITING: Azure is busy'*'REFUSED: Interrupted by signal'* && "$output" != *'CHECK: '* ]]
  [ "$(grep -c 'CostManagement/' "$CALLS")" -eq 1 ]
}

@test 'check fails for a VM size that Azure or the product does not offer' {
  SKUS=Standard_B2as_v2 checked 11 1 1
  [[ "$output" == *'FAILED: VM size: Azure does not offer Standard_B4as_v2 in exampleregion'*'NOT KNOWN: vCPU quota: the vCPUs of the size are not known'* ]]
  SKU_RESTRICTED='Zone Location' checked 12 1 0
  [[ "$output" == *'FAILED: VM size: Azure restricts Standard_B4as_v2'* ]]
  # The host uses no availability zone.
  SKU_RESTRICTED=Zone checked 13 0 0
  [[ "$output" == *'OK: VM size: Standard_B4as_v2 is offered in exampleregion. Azure restricts only its zones'* ]]
  checked 11 1 1 --vm-size Standard_A1
  [[ "$output" == *'FAILED: VM size: this product cannot use Standard_A1: allowed are the families'* ]]
}

@test 'check fails when the vCPU quota of the region or of the family is too low' {
  CORES_USED=6 checked 13 0 0
  CORES_USED=7 checked 12 1 0
  [[ "$output" == *'FAILED: vCPU quota: Standard_B4as_v2 needs 4 vCPUs. Free: 3 in the region, 10 in the family'*'Ask for more'* ]]
  FAMILY_USED=7 checked 12 1 0
  [[ "$output" == *'Free: 10 in the region, 3 in the family'* ]]
}

@test 'check fails for a region without a paired region' {
  REGIONS='{"value": [{"name": "exampleregion", "metadata": {}}]}' checked 12 1 0
  [[ "$output" == *'FAILED: Paired region: The region exampleregion has no paired region'*'If you have no config/instance.tfvars.json yet, change --location and your list of values'* ]]
}

@test 'check fails for a name that is taken in Azure or has a wrong form' {
  VAULT_GROUP_MISSING=1 NAMES_TAKEN='examplebackups kv-example' checked 12 1 0
  [[ "$output" == *'FAILED: Names of the storage accounts and the key vault: Azure cannot give you the name examplebackups and the name kv-example'*'If you have no config/instance.tfvars.json yet, change --prefix or --state-account and your list of values'* ]]
  checked 12 1 0 --prefix Example-1
  [[ "$output" == *'FAILED: Names of the storage accounts and the key vault: Supply a 1-17 lowercase'* ]]
}

@test 'check fails when the budget is too low for the planned hours a day' {
  # 14 hours at 0.2 are 84 for 30 days and 98 for 35 days: above 80 % of the budget of 80. 150 - 84 is below the headroom of 80.
  checked 12 1 0 --hours 14
  [[ "$output" == *'FAILED: Budget: Standard_B4as_v2 costs GBP 84.00 for 30 days with 14 hours a day'*'35 days cost more than 80 % of the budget of the host, and less than headroom is left of monthly_credit. Change these numbers or plan fewer hours'* ]]
  # The two examples for always_on in docs/operator/cost.md, and a cap that is too low.
  PRICE=0.1296 checked 13 0 0 --hours 24 --monthly-credit 160 --headroom 20 --pilot-monthly-cap 160 --currency gbp
  [[ "$output" == *'OK: Budget: Standard_B4as_v2 costs GBP 93.31'*'needs override_cost true in its host file'* ]]
  PRICE=0.0648 SKUS=Standard_B2as_v2 checked 13 0 0 --hours 24 --monthly-credit 100 --headroom 20 --pilot-monthly-cap 90 --vm-size Standard_B2as_v2
  PRICE=0.1296 checked 12 1 0 --hours 24 --monthly-credit 160 --headroom 20 --pilot-monthly-cap 90
}

@test 'check counts with override_cost for a small credit' {
  local numbers=(--monthly-credit 100 --headroom 20 --pilot-monthly-cap 80)
  checked 12 1 0 "${numbers[@]}"
  [[ "$output" == *'FAILED: Budget: '* && "$output" != *override_cost* ]]
  checked 13 0 0 "${numbers[@]}" --override-cost
  [[ "$output" == *'OK: Budget: Standard_B4as_v2 costs GBP 48.00'*'This line counts with override_cost true: write it in the host file too'* ]]
  # The cap itself still counts: 35 days cost 56, more than 80 % of 60.
  checked 12 1 0 --monthly-credit 100 --headroom 20 --pilot-monthly-cap 60 --override-cost
  # Azure gets a budget of 70, not 70.9: 35 days cost 56.28, more than 80 % of 70 and less than 80 % of 70.9.
  PRICE=0.201 checked 12 1 0 --monthly-credit 100 --headroom 20 --pilot-monthly-cap 70.9 --override-cost
  run trust --override-cost
  [ "$status" -eq 1 ]
  [[ "$output" == *'--override-cost applies to check mode only'* ]]
}

@test 'check without the budget webhook says which protection is missing, and refuses 24 hours a day' {
  checked 13 0 0
  [[ "$output" != *budget_webhook* ]]
  checked 13 0 0 --no-budget-webhook
  [[ "$output" == *'NOTICE budget_webhook is false: no Azure budget stops the server, the budgets only send mails. A stop because of cost then depends on GitHub Actions alone'* ]]
  run check_setup --hours 24 --no-budget-webhook
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: --no-budget-webhook: a server that runs 24 hours a day needs the budget webhook'* ]]
  run trust --no-budget-webhook
  [ "$status" -eq 1 ]
  [[ "$output" == *'--no-budget-webhook applies to check mode only'* ]]
}

@test 'check never reports a point that it could not read as OK' {
  local case unknown failed fail
  # The points that are not known, the points that failed, and the read that gets no answer (the first: every az command).
  for case in '8 2 --only-show-errors' '1 0 user/memberships' '2 0 /skus' '1 0 /usages' '1 0 /locations?' '1 0 checkNameAvailability'; do
    read -r unknown failed fail <<<"$case"
    FAIL="$fail" checked "$((13 - unknown - failed))" "$failed" "$unknown"
    # The region cannot change after step A8, so the line says how to get the answer before it.
    [ "$fail" != /skus ] || [[ "$output" == *"NOT KNOWN: VM size: "*"before step A8"*"run az vm list-skus --location exampleregion --size Standard_B4as_v2 --subscription $TARGET_SUB -o table"* ]]
  done
  GH_SCOPES=workflow NO_COST=new NO_PRICE=1 checked 9 0 4
  [[ "$output" == *'NOT KNOWN: GitHub plan: GitHub did not show the plan'*'--scopes admin:org'* ]]
  [[ "$output" == *'NOT KNOWN: Azure cost data: Azure has none yet'*'NOT KNOWN: Azure cost forecast: Azure has none yet'* ]]
  [[ "$output" == *'NOT KNOWN: Budget: no price for Standard_B4as_v2'* ]]
  NO_COST=error checked 12 0 1
  NO_COST=actual checked 12 0 1
}

@test 'check needs all its values, refuses --apply, and stops at an interrupt' {
  run boot check --org sample --location exampleregion --hours 8
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: check needs --operator-login, --vault-subscription, --subscription, --prefix, --state-account, --currency, --monthly-credit, --headroom, --pilot-monthly-cap'* ]]
  run check_setup --hours 20
  [[ "$output" == *'REFUSED: --hours: a server runs at most 14 hours'* ]]
  run check_setup --headroom nan
  [[ "$output" == *'REFUSED: The numbers for check must be greater than 0'* ]]
  run check_setup --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: check only reads: leave out --apply'* ]]
  [ ! -e "$BATS_TEST_TMPDIR/new" ]
  run trust --prefix other
  [ "$status" -eq 1 ]
  [[ "$output" == *'apply to check mode only'* ]]
  [ ! -s "$CALLS" ]
  json_edit "$FAKE_DB" "d['interrupt']={'path': 'user/memberships', 'after': 1}"
  run check_setup
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: Interrupted by signal'* && "$output" != *'CHECK: '* ]]
}

# A new instance after init and step A5 of docs/operator/first-install.md. Its billing period starts on the 20th.
new_instance() {
  vault_edit "
v = json.loads((Path(os.environ['WP6_CALLER_TOOLS']) / '../../../templates/instance/config/instance.tfvars.json').read_text())
save('config/instance.tfvars.json', dict(v, prefix='example', state_account_name='examplestate', monthly_credit=150, headroom=80, billing_period_start_day=20))
save('bootstrap.json', dict(load('bootstrap.json'), release_sha='a' * 40))"
}
# What trust --apply leaves behind for the host file.
trusted_instance() {
  new_instance
  vault_edit "
host = {'subscription_resource_id': '/subscriptions/' + os.environ['TARGET_SUB'], 'resource_group_name': 'rg-example', 'location': 'exampleregion', 'rg_managed_by': 'trust'}
save('config/instance.tfvars.json', dict(load('config/instance.tfvars.json'), targets={'primary': host}))
save('config/targets/primary.json', dict(host, status='active', tenant='example-tenant'))
save('config/receipts/trust-deallocator-roles.json', {'examplestate': {'deallocator_role_id': 'example-role'}})"
}
settings() { boot settings --vault-subscription "$VAULT_SUB" --subscription "$TARGET_SUB" "$@"; }
private_sum() { find "$SF_INSTANCE_DIR" -type f ! -name .bootstrap.lock ! -name last-bootstrap-operation.json -exec sha256sum {} + | sort; }

@test 'settings shows the refs and the cost query first, writes them with --apply, and changes nothing on a repeat' {
  local before
  export SF_FAKE_NOW=2027-01-15T12:00:00Z
  new_instance
  before=$(private_sum)
  run settings
  [ "$status" -eq 0 ]
  [ "$(grep -c '^SET config/instance.tfvars.json: workflow_refs\..* = "example-org/example-instance/.github/workflows/ph-.*@a\{40\}"$' <<<"$output")" -eq 6 ]
  [[ "$output" == *'SET cost-query.json: timePeriod.from = "2026-12-20T00:00:00+00:00"'*'SET cost-query.json: timePeriod.to = "2027-01-19T23:59:59+00:00"'* ]]
  [[ "$output" == *'DRY-RUN: nothing was written. Add --apply to write the SET lines'* && "$output" != *vault_mode* ]]
  [ "$(private_sum)" = "$before" ]
  run settings --apply
  [ "$status" -eq 0 ]
  [[ "$output" != *DRY-RUN* ]]
  vault_assert "
v = load('config/instance.tfvars.json')
assert {i: sorted(e) for i, e in v['workflow_refs'].items()} == {'plan': ['phPlanR1', 'phTailnetImportR1'], 'deploy': ['phDeployR1', 'phTeardownR1'], 'mint': ['phDeployR1', 'phTeardownR1']}
assert (v['vault_mode'], v['prefix'], v['shutdown_time']) == ('separate-subscription', 'example', '2200')
assert load('cost-query.json')['timePeriod'] == {'from': '2026-12-20T00:00:00+00:00', 'to': '2027-01-19T23:59:59+00:00'}"
  before=$(private_sum)
  run settings --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'Nothing to write: '* && "$output" != *'SET '* ]]
  [ "$(private_sum)" = "$before" ]
  [ ! -s "$CALLS" ]
}

@test 'settings takes vault_mode from the two subscriptions, and refuses a mode that does not fit them' {
  new_instance
  run boot settings --vault-subscription "$VAULT_SUB" --subscription "$VAULT_SUB" --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'NOTICE both subscriptions are the same'*'SET config/instance.tfvars.json: vault_mode = "same-subscription"'* ]]
  vault_assert "assert load('config/instance.tfvars.json')['vault_mode'] == 'same-subscription'"
  run settings --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'config/instance.tfvars.json: vault_mode is "same-subscription", expected "separate-subscription"'* ]]
  run boot settings --vault-subscription "${VAULT_SUB^^}" --subscription "$TARGET_SUB"
  [ "$status" -eq 1 ]
  [[ "$output" == *'must be subscription IDs in lowercase'* ]]
}

@test 'settings refuses every value that differs, names both values and writes nothing' {
  local before
  new_instance
  vault_edit "
save('config/instance.tfvars.json', dict(load('config/instance.tfvars.json'), workflow_refs={'plan': {'phPlanR1': 'other-ref'}}))
save('cost-query.json', {'timePeriod': {'from': '2026-10-20T00:00:00+00:00'}})"
  before=$(private_sum)
  run settings --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'REFUSED: Nothing was written, '*'workflow_refs.plan.phPlanR1 is "other-ref", expected "example-org/'*'cost-query.json: timePeriod.from is "2026-10-20T00:00:00+00:00", expected "2026-11-20T00:00:00+00:00"'* ]]
  [[ "$output" != *'SET '* ]]
  [ "$(private_sum)" = "$before" ]
}

@test 'settings leaves the refs and the vault mode alone after trust, and still writes the cost query' {
  trusted_instance
  vault_edit "save('config/instance.tfvars.json', dict(load('config/instance.tfvars.json'), workflow_refs={'plan': {'phPlanR2': 'later-ref'}}))"
  run boot settings --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'KEEP config/instance.tfvars.json: '*'SET cost-query.json: '* ]]
  vault_assert "assert load('config/instance.tfvars.json')['workflow_refs'] == {'plan': {'phPlanR2': 'later-ref'}}; assert load('cost-query.json')['type'] == 'Usage'"
  # An install with v0.11.0 or earlier and one subscription still has the vault mode of the template.
  run boot settings --vault-subscription "$VAULT_SUB" --subscription "$VAULT_SUB" --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'NOTICE config/instance.tfvars.json: vault_mode is "separate-subscription", but these two subscriptions need "same-subscription". '*'Nothing to write: '* ]]
  [[ "$output" != *'SET '* && "$output" != *'every value'* ]]
  vault_assert "assert load('config/instance.tfvars.json')['vault_mode'] == 'separate-subscription'"
  run settings
  [[ "$output" == *'KEEP '* && "$output" != *NOTICE* ]]
}

@test 'settings says what to fill in when it does not know a value' {
  new_instance
  json_edit "$SF_INSTANCE_DIR/config/instance.tfvars.json" "del d['billing_period_start_day']"
  run boot settings --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'FILL IN config/instance.tfvars.json: vault_mode: not compared. '*'FILL IN config/instance.tfvars.json: billing_period_start_day: '* ]]
  [ ! -e "$SF_INSTANCE_DIR/cost-query.json" ]
  json_edit "$SF_INSTANCE_DIR/config/instance.tfvars.json" "d['billing_period_start_day']=31"
  run settings
  [ "$status" -eq 1 ]
  [[ "$output" == *'billing_period_start_day must be a whole number from 1 to 28'* ]]
  json_edit "$SF_INSTANCE_DIR/bootstrap.json" "del d['release_sha']"
  run settings
  [ "$status" -eq 1 ]
  [[ "$output" == *'bootstrap.json has no source_repo or no release_sha: run init first'* ]]
}

@test 'settings --target writes the host file and the receipt account only with --apply, and never guesses' {
  local before
  trusted_instance
  before=$(private_sum)
  run boot settings --target primary
  [ "$status" -eq 0 ]
  [[ "$output" == *'SET config/host-primary.tfvars.json: headroom = 80'*'SET repository variable SF_RECEIPT_ACCOUNT = "examplebackups"'*'DRY-RUN: nothing was written'* ]]
  [ "$(private_sum)" = "$before" ]
  refute_match 'GH_BODY|--method POST' "$CALLS"
  # The operator chose another backup time. It need not equal anything, so it stays.
  vault_edit "save('config/host-primary.tfvars.json', {'operator_email': 'an-inbox', 'backup_time': '2000', 'budget_webhook': False})"
  run boot settings --target primary --apply
  [ "$status" -eq 0 ]
  [ "$(grep -o '^FILL IN config/host-primary.tfvars.json: [a-z_]*' <<<"$output" | sed 's/.* //' | sort | tr '\n' ' ')" = 'pilot_monthly_cap ssh_public_key timezone ' ]
  vault_assert "
assert load('config/host-primary.tfvars.json') == {'operator_email': 'an-inbox', 'backup_time': '2000', 'budget_webhook': False,
    '\$schema': '../schemas/host.tfvars.schema.json', 'name': 'primary', 'resource_group_name': 'rg-example', 'location': 'exampleregion',
    'subscription_resource_id': '/subscriptions/' + os.environ['TARGET_SUB'], 'rg_managed_by': 'trust', 'deallocator_role_id': 'example-role',
    'tenant_id': 'example-tenant', 'headroom': 80, 'monthly_credit': 150, 'shutdown_time': '2200'}
assert cloud['variables']['SF_RECEIPT_ACCOUNT']['value'] == 'examplebackups'"
  run boot settings --target primary --apply
  [ "$status" -eq 0 ]
  [[ "$output" == *'Nothing to write: '* ]]
  # The backup starts 45 minutes before the stop, also when the stop is just after midnight.
  vault_edit "
(home / 'config/host-primary.tfvars.json').unlink()
save('config/instance.tfvars.json', dict(load('config/instance.tfvars.json'), shutdown_time='0030'))"
  run boot settings --target primary
  [[ "$output" == *'backup_time = "2345"'* ]]
}

@test 'settings --target replaces no value of the host file or of GitHub' {
  local before
  trusted_instance
  vault_edit "
save('config/host-primary.tfvars.json', {'headroom': 90})
cloud['variables']['SF_RECEIPT_ACCOUNT'] = {'name': 'SF_RECEIPT_ACCOUNT', 'value': 'otherbackups'}"
  before=$(private_sum)
  run boot settings --target primary --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'config/host-primary.tfvars.json: headroom is 90, expected 80; repository variable SF_RECEIPT_ACCOUNT is "otherbackups", expected "examplebackups"'* ]]
  [ "$(private_sum)" = "$before" ]
  refute_match 'GH_BODY|--method (POST|PATCH)' "$CALLS"
  # After the switch of a vault move, the receipts are in the other account.
  vault_edit "
v = load('config/instance.tfvars.json'); v['vault_move']['state'] = 'switched'; v['vault_move']['destination']['account'] = 'otherbackups'
save('config/instance.tfvars.json', v); save('config/host-primary.tfvars.json', {})"
  run boot settings --target primary
  [ "$status" -eq 0 ]
  [[ "$output" != *SF_RECEIPT_ACCOUNT* ]]
}

@test 'settings --target refuses before trust, for a drill, and together with the subscriptions' {
  new_instance
  run boot settings --target primary --apply
  [ "$status" -eq 1 ]
  [[ "$output" == *'config/targets/primary.json names no active host: run trust --apply'* ]]
  vault_edit "save('config/targets/drill.json', {'status': 'active', 'is_drill': True})"
  run boot settings --target drill --apply
  [ "$status" -eq 1 ]
  run boot settings --target ../primary
  [[ "$output" == *'REFUSED: Invalid target name'* ]]
  run settings --target primary
  [[ "$output" == *'REFUSED: settings takes --target alone'* ]]
  [ ! -s "$CALLS" ]
}

@test 'audit accepts exactly the roles that trust --apply recorded, and changes nothing' {
  local before
  run boot audit
  [ "$status" -eq 1 ]
  [[ "$output" == *'Run trust --apply with this release, then run audit again'* ]]
  run trust --apply
  [ "$status" -eq 0 ]
  vault_edit "
ids = load('config/receipts/trust-deallocator-roles.json')['examplestate']['role_assignment_ids']
cloud['assignments'] = [{'id': i, 'scope': i.split('/providers/Microsoft.Authorization')[0], 'principalId': 'operator-placeholder',
                         'roleDefinitionId': '/x/reader', 'roleDefinitionName': 'Reader'} for i in ids]"
  before=$(sha256sum "$FAKE_DB")
  : > "$CALLS"
  run boot audit
  [ "$status" -eq 0 ] || { echo "$output"; false; }
  [[ "$output" == *'AUDIT: 3 CLEAN, 0 FOUND, 0 NOT KNOWN.'* ]]
  [ "$(sha256sum "$FAKE_DB")" = "$before" ]
  refute_match -v '^az (role assignment list|group exists|vm list|vm show) ' "$CALLS"
  # A run that was killed: its temporary role is still there, and only its own list knows it.
  STICKY_ROLE=1 run trust --apply
  [ "$status" -eq 1 ]
  run boot audit
  [ "$status" -eq 1 ]
  [[ "$output" == *'FOUND: Interrupted bootstrap runs: '*'sf-bootstrap.sh cleanup --apply'* ]]
  [[ "$output" == *'AUDIT: 2 CLEAN, 1 FOUND, 0 NOT KNOWN.'* ]]
  # The same role without the list, as after a run on another computer.
  rm "$SF_INSTANCE_DIR/assignments.json"
  run boot audit
  [ "$status" -eq 1 ]
  [[ "$output" == *'FOUND: Roles, subscription '*' for your own user on /subscriptions/'*'az role assignment delete --ids '* ]]
}

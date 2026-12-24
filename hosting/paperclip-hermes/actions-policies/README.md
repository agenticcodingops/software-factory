# Actions policies

GitHub [blocks `pull_request_target` in public repositories by default](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#default-policy-for-pull_request_target).
The [release-notes gate](../../../.github/workflows/release-notes-gate.yml) uses that event, so in a
public source repository it ends in `startup_failure`, with no job and no log, until an
[Actions policy](https://docs.github.com/en/actions/concepts/about-actions-policies) allows it.

`release-notes-gate-pull-request-target.json` is that policy. It is the request body for the
[repository Actions policies API](https://docs.github.com/en/rest/actions/policies#create-a-repository-actions-policy),
so it applies to one repository. It targets one workflow and allows it one event. Committing it changes
no GitHub setting. An admin of the source repository applies and checks it with
[bootstrap](../bootstrap/README.md):

```sh
sf-bootstrap.sh actions-policies           # dry-run
sf-bootstrap.sh actions-policies --apply
sf-bootstrap.sh actions-policies --check   # read-only
```

Do this before you activate `org-release-notes-gate` (`rulesets --apply`): that ruleset makes the gate
required, and a required gate that cannot start blocks every merge.

`--check` prints one line for the policy and one for the gate. It fails unless the first is `match`,
the second is `ok` and no other policy blocks the event:

- `software-factory-release-notes-gate-event: match|drift|missing|unreadable`. `drift` also means that a
  wider policy allows the event for the gate; `--apply` then adds this one and leaves the wider one alone.
  `unreadable` usually means that your login is not an admin of the repository.
- `release-notes-gate startup: ok|startup_failure (<run URL>)`, from the newest completed run. The API
  does not return the reason for a `startup_failure`: open the URL and read the annotation. After you fix
  the policy, only a new run changes this line. `no run since the policy changed`, `no completed run` and
  `unreadable` also fail. `ok` proves that an ordinary run starts. It does not prove that the run of a
  required-workflow ruleset starts: check that on the first pull request after `rulesets --apply`.
- `NOTICE ... the active policy '<name>' (<level>) is not readable with this login`: that policy may block the
  event, so `--check` fails. Ask an owner at that level.
- `NOTICE ... blocked by the active policy '<name>' (<level>)`: another repository, organization or
  enterprise policy covers the gate and does not allow the event. Policies
  [layer like rulesets](https://docs.github.com/en/actions/how-tos/administer/control-workflow-execution#preparing-to-add-protections),
  so `--apply` cannot fix this: an owner at that level must allow the event or exclude the gate. The
  startup line shows such a policy only after a new run. The command does not judge actor or lockfile
  rules, which can also stop the gate.

An instance whose source repository belongs to someone else does not need this: the owner of the source
manages it, and the command refuses when `bootstrap.json` records an external source.

A workflow that starts to use `pull_request_target` needs a policy here;
`tools/tests/test_actions_policies.py` fails until it has one, and also when a policy names a workflow
that does not use the event.

## Not verified on live GitHub

Nobody has applied this file yet, and the GitHub documentation does not spell out these points:

- `workflow_path` takes the path from the repository root, such as
  `.github/workflows/release-notes-gate.yml`.
- "Layer" means that every event policy that covers a workflow must allow the event. `--check` assumes so.
- `*` in a workflow pattern also matches `/`. `--check` assumes so when it reads other policies.
- The policy also covers the run that a required-workflow ruleset starts.

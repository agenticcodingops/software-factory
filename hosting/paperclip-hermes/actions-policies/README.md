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

`--check` prints one line for the policy and one for the gate, and fails unless the first is `match`
and the second is `ok`:

- `software-factory-release-notes-gate-event: match|drift|missing|unreadable`. `drift` also means that a
  wider policy allows the event; `--apply` then adds this one and leaves the wider one alone.
  `unreadable` usually means that your login is not an admin of the repository.
- `release-notes-gate startup: ok|startup_failure (<run URL>)`, from the newest completed run. The API
  does not return the reason for a `startup_failure`: open the URL and read the annotation. After you fix
  the policy, only a new run changes this line. `no completed run` and `unreadable` also fail.

An instance whose source repository belongs to someone else does not need this: the owner of the source
manages it, and the command refuses when `bootstrap.json` records an external source.

A workflow that starts to use `pull_request_target` needs a policy here;
`tools/tests/test_actions_policies.py` fails until it has one, and also when a policy names a workflow
that does not use the event.

## Not verified on live GitHub

The GitHub documentation does not state these points, and nobody has applied this file yet:

- `workflow_path` takes the path from the repository root, such as
  `.github/workflows/release-notes-gate.yml`.
- When several policies apply to one workflow, each of them must allow the event. If so, an organization
  or enterprise policy that does not allow `pull_request_target` still stops the gate, although this
  policy reports `match`. The startup line shows that.
- The policy also covers the run that a required-workflow ruleset starts.

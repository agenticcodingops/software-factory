# Risk map

Use a risk map to decide which tests a change needs. It is a JSON file, committed in a repository, that gives each path a risk tier from T0
to T3. The checker [risk_map.py](risk_map.py) reads the paths that a change touches, and prints the tier of the change and the test
evidence it owes. [ADR 0002](../docs/adr/0002-change-risk-tiers.md) defines the tiers and the evidence.
[risk-map.json](../risk-map.json) is the map of this repository.

The checker only reports. It blocks no merge, and it does not check that the evidence exists.

## Example

This map gives documentation the lowest tier, tests the next one and source code a higher one:

```json
{
  "version": 1,
  "tiers": {
    "T0": {"description": "Documentation", "evidence": ["required-aggregate"]},
    "T1": {"description": "Tests", "evidence": ["required-aggregate", "zero-test-guard"]},
    "T2": {
      "description": "Source code",
      "evidence": ["required-aggregate", "zero-test-guard", "red-green", "diff-mutation", "review-coverage"]
    },
    "T3": {
      "description": "Deployment and security",
      "evidence": ["required-aggregate", "zero-test-guard", "red-green", "diff-mutation", "review-coverage"]
    }
  },
  "rules": [
    {"paths": ["docs/**"], "tier": "T0"},
    {"paths": ["tests/**"], "tier": "T1"},
    {"paths": ["src/**"], "tier": "T2", "evidence": ["property-tests"]}
  ]
}
```

With it, a change of `docs/guide.md` and `src/price.py` is T2, because the highest tier wins.

## Map format

[risk-map.schema.json](risk-map.schema.json) is the schema for editors. The checker applies the same rules with the
Python standard library, and also rejects expired waivers and duplicates. An unknown key is an error.

| Key | Content |
| --- | --- |
| `version` | `1` |
| `tiers` | `T0`, `T1`, `T2` and `T3`, each with `description` and `evidence`: what every change of the tier owes. ADR 0002 sets the least that each list can hold. You can add ids, not remove them. |
| `rules` | A list of `paths` (globs) and `tier`. Optional: `evidence` that these paths also owe, `note`, and `refactor_allowed`. |
| `exclusions` | Optional. `paths`, `evidence` and `reason`: evidence that does not fit these paths. Only `zero-test-guard`, `red-green` and `diff-mutation` can be excluded. |
| `dependency_files` | Optional. Globs of the files that hold dependency versions. A change to one is at least T2. |
| `waivers` | Optional. `paths`, `evidence`, `reason` and `expires` (`YYYY-MM-DD`): evidence that fits these paths but is not owed until that date. |
| `$schema` | Optional. The path of the schema, for editors. |

- The evidence ids are the eleven of ADR 0002, Decision 3: `required-aggregate`, `zero-test-guard`, `red-green`, `diff-mutation`,
  `property-tests`, `contract-tests`, `iac-plan`, `artifact-verify`, `post-deploy-smoke`, `review-coverage` and `gate-self-test`. Any
  other id is an error.
- A `reason` is one line of at least 20 characters.
- A waiver counts up to and including its `expires` date in UTC. After that the map is invalid, and the checker fails.
- `refactor_allowed` and `dependency_files` are for checks that come later. This checker only repeats them in its result.

### Globs

A glob is a path from the repository root. Upper and lower case differ.

| Pattern | Matches | Does not match |
| --- | --- | --- |
| `docs/*` | `docs/a.md` | `docs/b/a.md` |
| `docs/**` | `docs/a.md`, `docs/b/a.md` | `src/docs/a.md` |
| `**/*.tf` | `main.tf`, `a/b/main.tf` | `main.tfvars` |
| `a?.py` | `ab.py` | `a.py` |

`*` and `?` stay inside one part of a path. `**` stands for zero or more whole parts, and must be a part on its own.
These are errors: `./` or `/` at the start, `/` at the end, `..`, a leading `!`, and any of `[ ] { } \`.

## How a change is classed

- The highest tier wins. It wins between the rules that match one path, and between the paths of a change.
- A path owes the evidence of its tier, and the extra evidence of every rule that matches it.
- **A path that no rule matches is T3**, and is reported as `NO RULE`. It owes everything that T3 owes: no exclusion or
  waiver counts for it.
- Exclusions and waivers never lower a tier. An evidence id is still owed while one path of the change owes it.
- These paths are T3 whatever the map says: the map, `risk-map/**`, `.github/actions/risk-map/**`, every `.claude` folder,
  and every `AGENTS.md`, `AGENTS.override.md`, `CLAUDE.md`, `CLAUDE.local.md` and `CODEOWNERS`. For these names, upper
  and lower case do not differ.
- A deleted file counts, and so do both names of a renamed file. A change with no paths is an error, not T0.

## Commands

Run them from the repository root.

```sh
python3 risk-map/risk_map.py --base HEAD^1 --head HEAD          # on a pull request's merge commit
python3 risk-map/risk_map.py --paths-file FILE --json           # paths separated by NUL or newline
python3 risk-map/risk_map.py --check-map --require-full-cover   # compare the map with the tracked files
```

- With `--base`, the map comes from the base commit. A change that edits the map is classed by the old map. The
  repository must therefore merge its map before it can use this command.
- With `--paths-file` and `--check-map`, the map comes from the working tree. `--map` names another map.
- `--check-map` fails when a glob matches no tracked file. With `--require-full-cover` it also fails when a file has no
  rule. It prints a line for each problem, and says what to add or remove.

| Exit status | Meaning |
| --- | --- |
| 0 | The change is classed (T3 included), or the map is good |
| 1 | The map is invalid, the change has no paths, or git failed. Treat the change as T3 |
| 2 | Usage error |

### JSON result

`--json` prints one object. Its shape is a contract: a change that breaks readers gets a new `schema_version`.

| Key | Content |
| --- | --- |
| `schema_version` | `1` |
| `effective_tier` | The tier of the change |
| `paths[]` | `path`, `tier`, `rules` (the numbers of the matching rules; the first rule is 1), `no_rule`, `always_t3`, `dependency_file`, `refactor_allowed` (every matching rule allows it) and `evidence` |
| `evidence_owed[]` | The ids that at least one path owes |
| `exclusions_applied[]` | `exclusion` (its number), `evidence` (one id), `paths`, `reason` and `still_owed_by` (the paths that still owe the id) |
| `waivers_applied[]` | The same, with `waiver` for the number, and `expires` |
| `counts` | `paths`, `classified` and `no_rule` |

## Use it in a workflow

The action runs the checker from the commit that you pin. Use the full commit SHA, so that a change cannot pick its own
checker.

```yaml
risk-map:
  runs-on: ubuntu-24.04
  permissions:
    contents: read
  steps:
    - uses: actions/checkout@<40-character SHA> # vX.Y.Z
      with:
        persist-credentials: false
        fetch-depth: 2
    - id: risk
      uses: agenticcodingops/software-factory/.github/actions/risk-map@<40-character SHA> # vX.Y.Z
      with:
        base: HEAD^1
        head: HEAD
    - run: echo "$TIER"
      env:
        TIER: ${{ steps.risk.outputs.effective-tier }}
```

- This works on `pull_request`, where the checkout is GitHub's merge commit and its first parent is the base branch.
  With `fetch-depth: 2`, both commits are present. Do not use `github.event.pull_request.base.sha`: it does not move
  when the base branch moves, so it can be missing from the checkout.
- The outputs are `effective-tier`, `evidence` (a JSON list) and `result` (the path of a file with the JSON result).
- The action needs Python 3 and `jq` on the runner. GitHub-hosted Ubuntu runners have both.
- When the step fails there are no outputs. Do not read an empty tier as a low one.

## Change the map of this repository

CI runs `--check-map --require-full-cover`, so a new file outside every rule fails `Repository checks`. The log prints the
path or glob to add, for example:

```text
NO RULE docs/images/a.png: add "docs/images/a.png" or "docs/images/*" to "paths" of the rule with the right tier in risk-map.json
```

Take the tier from [ADR 0002](../docs/adr/0002-change-risk-tiers.md). A new file inside a folder that has a rule needs no
change here, but check that the tier of the folder fits it. Do not add a rule for `**`: it would give every unknown path
a tier, and nothing would be `NO RULE`. Remove a glob together with the last file it matches.

**Next:** [Fail when tests did not run](../docs/test-count-guard.md)

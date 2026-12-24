# Guard mutation testing

Mutation testing changes a guard script in many small ways and runs its tests against each change. A change
that no test notices is a survivor: the tests do not check that part of the guard.

Run `bash ci/check.sh --mutation` after installing `ci/requirements-mutation.txt`. It tests three guards in
`hosting/paperclip-hermes/tools`, one after the other: `plan-guard.py`, `policy-lint.py` and `deny-list.py`.
The score of each guard is the number of killed mutants divided by the number generated.
The weekly workflow includes equivalent survivors in that denominator so the raw score is reproducible.

`ci/mutation.toml` has one section for each guard, with its tests, the accepted survivor IDs and their one-line
reasons. The check fails for any unexpected survivor, any mutant with no tests, any accepted
ID that no longer survives, or any other unresolved outcome. Update the list and
this document together after reviewing an equivalent mutant; a score alone does
not allow a regression through. The numbers change when the function changes, so check each reason again then.

## Add a test

mutmut finds the tests of a function by its module name. Load the guard with `module("<name>")` from
`test_terraform_guards.py`, and call it in process. A test that starts the script as a separate process kills no
mutants. The workflow installs neither Terraform nor Hypothesis, so do not select tests that need them.

## Not covered

`check-mock-plans.py` is not part of this run. It has 2970 mutants, more than the other three guards together
(1887). A trial with the tests of December 2026 stopped after 440 seconds with 775 mutants done: 391 were killed,
139 survived, and 245 had no test that calls the function in process. Nobody has judged those survivors, so the
script has no list of accepted ones and no score. Its coverage floor in `ci/coverage-floors.json` still applies.
`backup-restore.py` in the kit is not part of this run either.

mutmut 3 changes only code inside functions, and it skips a function that has a decorator. A score therefore says
nothing about the constants at the top of a guard: the protected types in `plan-guard.py`, the networks in
`policy-lint.py` and the patterns in `deny-list.py`. Unit tests check them. When you change one of them, add a test
that fails with the old value.

## Equivalent survivors

These IDs refer to mutmut 3.9.0. For each guard, function and number below, the full ID is
`hosting.paperclip-hermes.tools.<guard>.x_<function>__mutmut_<number>`.

### plan-guard

| Function | Numbers | Reason |
| --- | --- | --- |
| `unknown_at` | 8, 10 | A missing key yields `None` instead of `False`. Both stop further traversal or yield a false result at the leaf. |
| `azapi_kind` | 9 | The alternate missing resource type also lacks the `azapi_` prefix. |
| `azapi_kind` | 12 | The alternate non-AzAPI sentinel matches none of the ARM resource kinds used by the guard. |
| `azapi_kind` | 17, 32 | Changing the split limit leaves the first segment before `@` unchanged. |
| `azapi_kind` | 18 | Right-splitting gives the same first segment for provider-emitted ARM types, which have at most one `@` separator. |
| `unknown_disk_deletion` | 18, 20 | For a missing key, both defaults are non-mappings, non-lists and distinct from `True`. |
| `guard` | 85 | The alternate missing resource type matches no guarded family and produces no finding. |
| `guard` | 185, 187, 190, 191 | Each missing `when` default differs from `destroy`, so the action is still treated as state-only removal. |
| `guard` | 231, 233, 236, 237 | Each missing `when` default differs from `destroy`, so an action is still skipped on delete-only state removal. |
| `guard` | 253 | The default HTTP method is uppercased, so `post` and `POST` become the same value. |
| `guard` | 308, 310, 311 | Each missing resource ID default becomes text that lacks the VM resource path. |

### policy-lint

| Function | Numbers | Reason |
| --- | --- | --- |
| `load_policy` | 25, 30 | The default for a comma with nothing after it only has to differ from `}` and `]`. |
| `selectors` | 75 | `ip_network` reads `strict` only as true or false, and `None` is false. |
| `covers_pilot` | 7 | `ip_network` reads `strict` only as true or false, and `None` is false. |
| `findings` | 60, 62, 130, 132 | `normalize_policy` always sets this section, so the default is never used. |
| `findings` | 64 | `normalize_policy` has already refused a section that is not a list, so this message is never raised. |

### deny-list

| Function | Numbers | Reason |
| --- | --- | --- |
| `decode_text` | 6, 12, 29, 44, 54, 63, 70 | Python looks up encoding names without regard to case. |
| `decode_text` | 17, 32 | This slice only tells whether the data has a byte at offset `i`, which its step does not change. |
| `line_findings` | 18, 19, 21 | The e-mail pattern matches exactly one `@`, so every way to split at it gives the same domain. |

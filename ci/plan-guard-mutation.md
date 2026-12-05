# Plan guard mutation testing

Run `bash ci/check.sh --mutation` after installing `ci/requirements-mutation.txt`.
The reported score is the number of killed mutants divided by the number generated.
The weekly workflow includes equivalent survivors in that denominator so the raw score is reproducible.
`ci/mutation.toml` records the accepted survivor IDs and their one-line reasons.
The check fails for any unexpected survivor, any mutant with no tests, any accepted
ID that no longer survives, or any other unresolved outcome. Update the list and
this document together after reviewing an equivalent mutant; a score alone does
not allow a regression through.

## Equivalent survivors

These IDs refer to mutmut 3.9.0 on `hosting/paperclip-hermes/tools/plan-guard.py`.
For each function and number below, the full ID is
`hosting.paperclip-hermes.tools.plan-guard.x_<function>__mutmut_<number>`.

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

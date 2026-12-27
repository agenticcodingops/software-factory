# Guard mutation testing

Mutation testing changes a guard script in many small ways and runs its tests against each change. A change
that no test notices is a survivor: the tests do not check that part of the guard.

Run `bash ci/check.sh --mutation` after installing `ci/requirements-mutation.txt`. It tests four guards in
`hosting/paperclip-hermes/tools`, one after the other: `plan-guard.py`, `policy-lint.py`, `deny-list.py` and
`check-mock-plans.py`.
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

mutmut runs every selected test that calls the function, the fastest first, until one fails. `check-mock-plans.py` has
more mutants than the other three guards together, so its section selects only fast tests:
[test_check_mock_plans.py](../hosting/paperclip-hermes/tools/tests/test_check_mock_plans.py) and a few tests of
`test_terraform_contract.py`. Test a new rule in the first file, on a small plan, and compare the whole list of findings.

## Not covered

`backup-restore.py` in the kit is not part of this run.

The run of `check-mock-plans.py` uses small plans that the tests write themselves. It does not show that the script
accepts the plans of the real modules. `ci/check-terraform.sh` checks that with the output of `terraform test`.

mutmut 3 changes only code inside functions, and it skips a function that has a decorator. A score therefore says
nothing about the constants at the top of a guard: the protected types in `plan-guard.py`, the networks in
`policy-lint.py`, the patterns in `deny-list.py`, and the inventory and the role tables in `check-mock-plans.py`. Unit
tests check them. When you change one of them, add a test that fails with the old value.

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

### check-mock-plans

| Function | Numbers | Reason |
| --- | --- | --- |
| `indirect_resource_findings` | 15 | The default for a missing type is not a type that the rule looks for. |
| `indirect_resource_findings` | 47, 50 | A larger or no split limit leaves the part before the first `@` unchanged. |
| `indirect_resource_findings` | 118, 121 | The default replaces a missing path or action, and neither text names Microsoft.ManagedIdentity. |
| `indirect_resource_findings` | 123, 126 | Each part of the joined path is also a part of one of the selectors, which the rule checks alone. |
| `trust_resource_findings` | 46, 49 | A larger or no split limit leaves the part before the first `@` unchanged. |
| `trust_grant_findings` | 231, 234, 252, 256 | The part after the last `/` stays the same with a larger or no split limit. |
| `trust_grant_findings` | 235 | An Azure role ID has a `/`, so the second of the two parts is also the last one. |
| `trust_grant_findings` | 237 | Without the deallocator role, only a condition that names the role `XXXX` could pass. |
| `trust_grant_findings` | 320, 322, 325 | The default for a missing scope does not name Microsoft.ManagedIdentity. |
| `trust_grant_findings` | 346, 347 | The rule reads this start value only as true or false, and both values are false. |
| `trust_grant_findings` | 483 | Without a role ID the rule does not read this list. |
| `trust_grant_findings` | 542 | The default for a missing condition also differs from the reviewed condition. |
| `role_definition_findings` | 51 | This default replaces a missing address, and neither text is an address that the rule looks for. |
| `is_federated_credential` | 8, 33, 35, 38, 52, 54, 57, 74, 76, 79 | The default for a missing type or action names no credential. |
| `is_federated_credential` | 48, 59 | A larger or no split limit leaves the part before the first `@` unchanged. |
| `federated_credential_values` | 51, 52 | The pattern ignores case. |
| `tool_addresses` | 3, 5 | Python looks up encoding names without regard to case, and the runner reads UTF-8 by default. |
| `host_reader_checks` | 162 | `stored_custom_data` reads `vm_required` only as true or false, and `None` is false. |
| `trust_reader_checks` | 5, 11 | Python looks up encoding names without regard to case, and the runner reads UTF-8 by default. |
| `reader_findings` | 18 | No tool names a stack without a name, so an empty name in the set adds no finding. |
| `credential_findings` | 29, 31, 34 | The default for a missing action is not an action that lists keys. |
| `mint_boundary_findings` | 21 | This default replaces a missing address, and neither text is an address that the rule looks for. |
| `mint_boundary_findings` | 91, 116 | The default for a missing name or scope does not match the pattern either. |
| `mint_boundary_findings` | 304, 305 | The pattern ignores case. |
| `mint_boundary_findings` | 348 | The default for a missing subject does not match the pattern either. |
| `mint_boundary_findings` | 359, 361 | The allowlist has an entry for each of the five identities, so the default is never used. |
| `mint_boundary_findings` | 464, 466, 469 | The default for a missing scope also differs from the expected scope. |
| `inspect_plan` | 11, 155 | This default replaces a missing address, and neither text is an address that the rule looks for. |
| `inspect_plan` | 130 | The default for a missing subject does not match the pattern and names no environment either. |
| `inspect_plan` | 160 | The default for a missing scope is not in a storage account either. |
| `inspect_plan` | 231, 240 | A larger or no split limit leaves the part before the first `@` unchanged. |
| `inspect_plan` | 238 | The default for a missing type is not a type that the rule looks for. |
| `trust_read_findings` | 16 | This default replaces a missing address, and neither text is an address that the rule looks for. |
| `trust_read_findings` | 47 | No resource has a scope that starts with this default for a missing scope. |
| `trust_read_findings` | 95 | The default for a missing type does not start with `azurerm_` or `azapi_` either. |
| `trust_read_findings` | 140, 142, 145 | The default for a missing type is not the type of a resource group. |
| `main` | 2 | This text is only the description in `--help`. |
| `main` | 116 | The default for a missing file name is not the name of the trust test file. |
| `main` | 152, 153 | Nothing looks up the loaded plan guard by its module name. |

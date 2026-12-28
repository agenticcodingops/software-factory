# Evidence for a change

Quote the risk tier and link the CI run for the exact head SHA. Never write “tests pass” without the CI numbers.

| Tier | Evidence to record |
| --- | --- |
| T0 | Link the green required aggregate. |
| T1 | Add the test-count guard result for each suite. Quote N passed / N total / N skipped. |
| T2 | Include the T1 evidence. For a bug fix or behaviour change, link the red-green job and name the test. Give the mutation score, its seed and the 70% floor. Link reviews by two different reviewers of this head. |
| T3 | Include the T2 evidence. The mutation floor is 85%. Explain each accepted survivor. The operator merges unless a written delegation covers the change. |

A path with no rule is T3. Report every path-specific item the base map requires.
Link the reason from the gate for any evidence marked not applicable.
For a text-only process change, cite the base map exclusion and the two gate verdicts.
For a gate change, show a planted failure and the passing check after repair.

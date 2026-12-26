# Contributing

Thank you for your interest. This project is a pilot with one maintainer, and it handles credentials, network access
and cloud infrastructure. So every change from outside starts with an issue.

## Start with an issue

Open an issue with the [bug, feature or question form](https://github.com/agenticcodingops/software-factory/issues/new/choose).
Before you do, look at the [open issues](https://github.com/agenticcodingops/software-factory/issues) and the
[known limits](docs/site/limits.md).

Issues are public. Never post credentials, subscription or tenant IDs, personal e-mail addresses or real tailnet names.
Use the placeholders in [deny-list/README.md](deny-list/README.md).

Do not open an issue for a vulnerability. [SECURITY.md](SECURITY.md) says how to report it in private.

## When a pull request is welcome

1. The maintainer has agreed the change in an issue, and said there that a pull request is welcome.
2. The pull request does what the issue agreed, and nothing else.

A pull request without an agreed issue may be closed without a review, however small it is. An agreed issue is not a
promise to merge: the maintainer decides that after the review.

## Make the change

- **Branch:** work on a branch of your fork, and open the pull request against `main`.
- **Commits and title:** use [conventional commits](https://www.conventionalcommits.org/), such as `fix(kit): explain a refused login`.
  Releases and the changelog are built from them.
- **Tests:** add or change a test for each change in behaviour. A test for a fix must fail without the fix.
- **Documents:** update the pages that describe what you changed. Say what was tested and what was not. Do not describe an
  offline test as a live one.
- **New files:** a file that no rule in [risk-map.json](risk-map.json) matches fails CI. The [risk map guide](risk-map/README.md)
  explains the tiers.
- **Do not edit** `CHANGELOG.md` or `version.txt`. Release Please writes them.

## Check it

Run the same checks as CI before you push:

```sh
bash ci/check.sh
```

[Local checks](docs/ci.md#local-checks) lists the tools to install first. The checks also run on pull requests from forks,
with read-only access and no secrets. The required `checks` status must pass.

To see the risk tier of your change, and the evidence it owes, after you commit:

```sh
python3 risk-map/risk_map.py --base origin/main --head HEAD
```

## Licence

The project is under the [MIT License](LICENSE). By sending a pull request, you agree that your contribution is under the
same licence, and you confirm that you have the right to give it.

## Conduct

The [code of conduct](CODE_OF_CONDUCT.md) applies to issues, pull requests and reviews.

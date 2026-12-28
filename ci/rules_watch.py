"""Compare the live rules for main and for the v* tags with what this repository expects, and keep one ops-alert issue.

It only reads the rules. An answer that is refused, missing or not understood is reported as such: it never counts as
"the rules are fine", and never as "a rule is missing". docs/ci.md, "Watch the rules", explains the job.
"""

import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hosting/paperclip-hermes/tools"))
from sfwf import alerts, context

ALERT = ("repository-rules", "all", "weekly")
# The status that main requires, and the app that must set it: GitHub Actions.
STATUS = ("checks", 15368)
STATUS_GUIDE = 'Turn the rule on: docs/ci.md, "Require green checks before a merge".'
MAIN_GUIDE = "Turn the rule on in the ruleset `Branch Protection`, under Settings > Rules > Rulesets."
MAIN = {
    "pull_request": "`main` does not require a pull request (rule `pull_request`). " + MAIN_GUIDE,
    "deletion": "`main` can be deleted (rule `deletion`). " + MAIN_GUIDE,
    "non_fast_forward": "`main` can be force-pushed (rule `non_fast_forward`). " + MAIN_GUIDE,
}
TAG_GUIDE = 'Turn the rule on: docs/ci.md, "Block moving and deleting release tags".'
TAGS = {
    "update": "A `v*` tag can be moved (rule `update`). " + TAG_GUIDE,
    "deletion": "A `v*` tag can be deleted (rule `deletion`). " + TAG_GUIDE,
}
# Each of these alone covers every v* tag. A ruleset with another pattern, or with an exclusion, does not count.
TAG_PATTERNS = {"refs/tags/v*", "~ALL"}
NOT_SEEN = ("This job cannot see who may bypass a rule: GitHub shows `bypass_actors` only to an account that can change the "
            "ruleset. An administrator can look: docs/ci.md, \"Watch the rules\".")


def listing(read, path):
    """Return the entries of all pages. https://docs.github.com/en/rest/using-the-rest-api/using-pagination-in-the-rest-api"""
    entries = []
    for page in range(1, 101):
        batch = read(f"{path}?per_page=100&page={page}")
        if not isinstance(batch, list):
            raise ValueError("the answer is not a list")
        entries += batch
        if len(batch) < 100:
            return entries
    raise ValueError("the list does not end")


def main_problems(read, repository):
    """GitHub returns only active rules here, from every ruleset that applies: also from the organization's.

    https://docs.github.com/en/rest/repos/rules#get-rules-for-a-branch
    """
    rules = listing(read, repository + "/rules/branches/main")
    active = {rule["type"] for rule in rules}
    problems = [text for kind, text in MAIN.items() if kind not in active]
    # The app is absent when any app may set the status.
    required = [(status["context"], status.get("integration_id")) for rule in rules if rule["type"] == "required_status_checks"
                for status in rule["parameters"]["required_status_checks"]]
    name, app = STATUS
    if name not in dict(required):
        problems.append(f"`main` does not require the status `{name}`. " + STATUS_GUIDE)
    elif STATUS not in required:
        problems.append(f"`main` requires the status `{name}`, but not from GitHub Actions (app {app}), so another app can set it. "
                        + STATUS_GUIDE)
    return problems


def tag_problems(read, repository):
    """GitHub has no "rules for a tag" endpoint, so read each tag ruleset. The list has no rules in it.

    https://docs.github.com/en/rest/repos/rules#get-a-repository-ruleset
    """
    active = set()
    for entry in listing(read, repository + "/rulesets"):
        if entry["target"] != "tag":
            continue
        ruleset = read(f"{repository}/rulesets/{entry['id']:d}")
        kinds, names = {rule["type"] for rule in ruleset["rules"]}, ruleset["conditions"]["ref_name"]
        if ruleset["enforcement"] == "active" and TAG_PATTERNS & set(names["include"]) and not names["exclude"]:
            active |= kinds
    return [text for kind, text in TAGS.items() if kind not in active]


def compare(read, repository):
    """Return the rules that are missing, and the answers that could not be read."""
    missing, unreadable = [], []
    for name, problems in (("the rules for `main`", main_problems), ("the rules for `v*` tags", tag_problems)):
        try:
            missing += problems(read, repository)
        except Exception as error:  # Whatever went wrong, the rules were not read.
            unreadable.append(f"GitHub gave no usable answer for {name}: {type(error).__name__}: {error}")
    return missing, unreadable


def report(missing, unreadable):
    """Return the title and the text of the alert."""
    title = "A rule that protects main or the v* tags is not active" if missing else "The rules of this repository could not be read"
    parts = []
    if missing:
        parts.append("These rules are missing:\n\n" + "\n".join("- " + line for line in missing))
    if unreadable:
        parts.append("These rules could not be read, so nobody knows if they are active:\n\n" + "\n".join("- " + line for line in unreadable)
                     + "\n\nStart the workflow `Rules watch` again. If it fails again, look at the rules yourself: docs/ci.md, \"Watch the rules\".")
    return title, "\n\n".join(parts)


def main():
    missing, unreadable = compare(context.github, context.repo_path())
    run = "/".join((os.environ["GITHUB_SERVER_URL"], os.environ["GITHUB_REPOSITORY"], "actions/runs", os.environ["GITHUB_RUN_ID"]))
    if missing or unreadable:
        title, text = report(missing, unreadable)
        print(f"{title}\n\n{text}\n\n{NOT_SEEN}", flush=True)
        alerts.open_or_update(*ALERT, title, f"{text}\n\n{NOT_SEEN}\n\nRun: {run}")
        return 1
    text = "All expected rules for `main` and for `v*` tags are active."
    print(f"{text}\n\n{NOT_SEEN}", flush=True)
    alerts.resolve(*ALERT, f"{text} {NOT_SEEN}\n\nRun: {run}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

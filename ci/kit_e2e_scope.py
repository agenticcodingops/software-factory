"""Choose when the kit end-to-end suite must pass, and judge its result for the checks status.

The default is "required". A pull request is exempt only when every changed path is
on the short exempt list below, so a new or unknown path always runs the suite.
"""

import os
import re

from ci.vulnerability_scope import pull_request_paths

# Prose that no host, test or workflow reads.
EXEMPT = re.compile(r"docs/.+|[^/]+\.md")


def exempt(path):
    return EXEMPT.fullmatch(path) is not None and ".." not in path.split("/")


def e2e_required(event_name, ref, paths):
    if event_name == "push":
        return ref == "refs/heads/main"
    if event_name == "schedule":
        return False
    if event_name == "pull_request":
        paths = [path for path in paths if path]
        return not paths or not all(map(exempt, paths))
    return True


def e2e_pass(scope, result, required):
    """Only the literal output "false" from a successful scope job waives the suite."""
    return scope == "success" and (result == "success" or required == "false")


def main():
    if os.environ.get("KIT_E2E_CHECK_RESULTS") == "1":
        scope, result, required = (os.environ[name] for name in
                                   ("KIT_E2E_SCOPE_RESULT", "KIT_E2E_RESULT", "KIT_E2E_REQUIRED"))
        print(f"Kit end-to-end: scope={scope}, result={result}, required={required}")
        return int(not e2e_pass(scope, result, required))
    event_name = os.environ["GITHUB_EVENT_NAME"]
    paths = pull_request_paths(os.environ["GITHUB_SHA"]) if event_name == "pull_request" else []
    required = e2e_required(event_name, os.environ["GITHUB_REF"], paths)
    run = required or event_name == "schedule"
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"required={str(required).lower()}\nrun={str(run).lower()}\n")
    print(f"Kit end-to-end: run={run}, required={required}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

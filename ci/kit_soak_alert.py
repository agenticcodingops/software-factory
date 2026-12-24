"""Open the ops-alert issue of the weekly soak run after a failure, and close it after a success.

GitHub mails a failed scheduled run only to the account that created the workflow or last changed its schedule,
which can be a machine user. So this uses the same kind of issue as the other scheduled workflows of the product:
https://docs.github.com/en/actions/concepts/workflows-and-actions/notifications-for-workflow-runs
"""

import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hosting/paperclip-hermes/tools"))
from sfwf import alerts

ALERT = ("kit-soak-failed", "all", "weekly")


def main(result):
    run = "/".join((os.environ["GITHUB_SERVER_URL"], os.environ["GITHUB_REPOSITORY"],
                    "actions/runs", os.environ["GITHUB_RUN_ID"]))
    if result == "success":
        alerts.resolve(*ALERT, "The last soak run passed: " + run)
    else:
        # Everything but a success, also a run that was cancelled or timed out.
        alerts.open_or_update(*ALERT, "The weekly soak run of the kit's backup failed",
                              f"The soak run ended with the result '{result}': {run}\n\n"
                              "The job summary has the disk and memory use of each cycle. See docs/ci.md, \"Weekly soak run\".")


if __name__ == "__main__":
    main(*sys.argv[1:])

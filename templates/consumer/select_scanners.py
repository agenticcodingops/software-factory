"""Print the caller for the scanner profile selected at adoption."""

import argparse
from pathlib import Path
import re


def select(workflow, profile):
    for job in ("iac", "app"):
        if profile in (job, "both"):
            continue
        workflow = re.sub(rf"^  {job}:\n.*?(?=^  [\w-]+:)", "", workflow, flags=re.M | re.S)
        workflow = workflow.replace(f'"{job}", ', "")
    if profile == "app":
        workflow = workflow.replace("needs: [risk, iac]", "needs: risk")
    return workflow


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=("none", "iac", "app", "both"))
    args = parser.parse_args()
    source = Path(__file__).parent / "github/workflows/sf-ci.yml"
    print(select(source.read_text(), args.profile), end="")

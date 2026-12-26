#!/usr/bin/env python3
"""Mutate the code that a change touches in risk tiers T2 and T3, and compare the score with the tier's floor.

  python3 -I <gate checkout>/ci/diff-mutation.py --repo CHECKOUT --base REV --head REV --output-dir DIR

ci/diff-mutation.md documents the rules, the config file and the result. Exit status: 0 pass or not applicable,
1 fail (every error of the gate or of a tool included), 2 usage error.
"""

from pathlib import Path
import sys

# -I keeps the folder of this script off sys.path. Add it last, so that it can never replace a standard module.
sys.path.append(str(Path(__file__).resolve().parent))

from diff_mutation.cli import main

if __name__ == "__main__":
    raise SystemExit(main())

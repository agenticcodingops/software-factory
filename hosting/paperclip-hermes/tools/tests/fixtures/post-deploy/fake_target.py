"""Offline target. The rollback ledger is independent of the verifier."""
import os
from pathlib import Path
import sys
import time


def main(action, mode, state, threshold="1"):
    ledger = Path(state)
    if action == "rollback":
        with ledger.open("a") as stream:
            stream.write(os.environ["SF_PREVIOUS_DIGEST"] + "\n")
        return int(mode == "broken-rollback")
    if action != "smoke":
        raise ValueError("unknown action")
    if mode == "hang":
        time.sleep(60)
    if mode == "broken":
        return int(not ledger.exists())
    if mode == "flaky":
        return int(os.environ["SF_PHASE"] == "warmup" and int(os.environ["SF_ATTEMPT"]) <= int(threshold))
    if mode == "breaks-during-bake":
        return int(os.environ["SF_PHASE"] == "bake")
    return int(mode != "healthy")


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))

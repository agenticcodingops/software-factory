"""Check an `az` command line against a snapshot of the real Azure CLI, so that the fake CLIs refuse what the real one refuses.

`fixtures/azure-cli.json` is generated from a real Azure CLI by `azure_cli_snapshot.py`. The bootstrap tests load this
module for every fake `az` call: keep it small.
"""

import functools
import json
from pathlib import Path

SNAPSHOT = Path(__file__).resolve().parent / "fixtures/azure-cli.json"


def command(argv):
    """The command words: everything before the first option."""
    words = [str(word) for word in argv]
    end = next((i for i, word in enumerate(words) if word.startswith("-")), len(words))
    return " ".join(words[:end])


@functools.cache
def snapshot():
    return json.loads(SNAPSHOT.read_text(encoding="ascii"))


def problem(argv):
    """Why the real CLI would refuse this command line (the words after `az`), or None."""
    known = snapshot()
    entry = known["commands"].get(command(argv))
    if entry is None:
        return f"'{command(argv)}' is not in the snapshot of Azure CLI {known['version']}"
    names = {name.split("=", 1)[0] for name in map(str, argv) if name.startswith("--") or (len(name) == 2 and name[0] == "-")}
    accepted = {name for aliases in (*entry["options"], *known["global_options"]) for name in aliases}
    if names - accepted:
        return f"unrecognized arguments: {command(argv)} {' '.join(sorted(names - accepted))}"
    missing = [aliases[0] for aliases in entry["options"] if aliases[0] in entry["required"] and not names & set(aliases)]
    return f"the following arguments are required: {command(argv)} {' '.join(missing)}" if missing else None


def check(argv):
    """For the fakes: fail the test on a command line that the real CLI refuses."""
    reason = problem(argv)
    if reason:
        raise AssertionError("fake az: " + reason)

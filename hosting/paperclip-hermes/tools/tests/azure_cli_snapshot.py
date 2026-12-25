"""Write fixtures/azure-cli.json from the Azure CLI that is installed in this Python (tools/README.md has the command).

It reads the parsers that the real CLI builds, for the commands in use only. It signs in nowhere and calls no service.
"""

import contextlib
import json
from unittest import mock

from azure.cli.core import __version__ as VERSION, get_default_cli
from azure.cli.core.parser import AzCliCommandParser
from knack.arguments import IgnoreAction

import azure_cli
import azure_cli_calls


class Parsed(BaseException):
    """Ends the CLI after it has built its parser, before it runs the command."""


def parser(name):
    """The argument parser that `az NAME` really uses."""
    built = []

    def stop(self, args=None, namespace=None):
        built.append(self)
        raise Parsed

    with mock.patch.object(AzCliCommandParser, "parse_args", stop), contextlib.suppress(Parsed):
        get_default_cli().invoke(name.split())
    found = built[0]
    for word in name.split():
        found = next(a for a in found._actions if isinstance(a.choices, dict)).choices[word]
    return found


def main():
    names = sorted({azure_cli.command(words) for path in azure_cli_calls.SOURCES
                    for _, words in azure_cli_calls.calls(path.read_text(encoding="utf-8"))[0]})
    options = {}
    required = {}
    for name in names:
        # The CLI refuses an option that a command ignores, for example --subscription in `az ad`.
        actions = [action for action in parser(name)._actions if action.option_strings and not isinstance(action, IgnoreAction)]
        options[name] = sorted(sorted(map(str, action.option_strings), key=lambda text: (-len(text), text)) for action in actions)
        required[name] = sorted(sorted(map(str, action.option_strings), key=lambda text: (-len(text), text))[0]
                                for action in actions if action.required)
    shared = sorted(aliases for aliases in options[names[0]] if all(aliases in entry for entry in options.values()))
    lines = [json.dumps(name) + ": " + json.dumps({"options": [a for a in options[name] if a not in shared], "required": required[name]})
             for name in names]
    azure_cli.SNAPSHOT.write_text('{"version": ' + json.dumps(VERSION) + ',\n "global_options": ' + json.dumps(shared)
                                  + ',\n "commands": {\n  ' + ",\n  ".join(lines) + "\n }}\n", encoding="ascii", newline="\n")


if __name__ == "__main__":
    main()

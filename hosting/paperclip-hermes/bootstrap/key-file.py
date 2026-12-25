#!/usr/bin/env python3
"""Keep the backup key in a file that only a passphrase opens (docs/operator/first-install.md, step A9).

  key-file.py store FILE              for --escrow-cmd: takes the key on stdin, prints its public recipient
  key-file.py read FILE               for --key-cmd: prints the key, only into a pipe
  key-file.py check FILE [RECIPIENT]  opens FILE and prints the public recipient of the key in it

age asks for the passphrase on the terminal itself, also while stdin and stdout carry data:
https://github.com/FiloSottile/age/blob/v1.4.0/doc/age.1.ronn (--passphrase, EXAMPLES). The plain key stays in the
memory of these processes: it is never in a file, an argument, an environment variable or a message.
"""
import argparse
import contextlib
import ctypes
import os
from pathlib import Path
import re
import resource
import stat
import subprocess
import sys
import termios

RECIPIENT = re.compile(r"age1[02-9ac-hj-np-z]{58}")
ATTEMPTS = 3


class Stop(Exception):
    """Carries a fixed message of this file, never the output of a tool."""


def no_core_dump():
    """Keep the key out of a crash dump, for example after Ctrl-\\ at a question. A limit of 0 is not enough: Linux ignores
    it when a program takes the dumps, as in WSL, which writes them to the Windows disk. age gets the limit.
    https://man7.org/linux/man-pages/man5/core.5.html (Piping core dumps to a program)
    https://learn.microsoft.com/en-us/windows/wsl/wsl-config (crashDumpFolder)"""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE


def say(text):
    # bootstrap.py hides what its commands write to stderr, so the messages go to the terminal itself.
    try:
        with open("/dev/tty", "w", encoding="utf-8") as device:
            device.write(f"key-file: {text}\n")
    except OSError:
        print(f"key-file: {text}", file=sys.stderr)


@contextlib.contextmanager
def terminal():
    """age turns the echo off while it reads a passphrase, and Ctrl-C ends age before it turns the echo on again."""
    try:
        device = open("/dev/tty", "rb", buffering=0)
    except OSError as error:
        raise Stop("There is no terminal to ask for the passphrase. Run this command in a terminal window.") from error
    with device:
        saved = termios.tcgetattr(device)
        try:
            yield
        finally:
            with contextlib.suppress(termios.error):
                termios.tcsetattr(device, termios.TCSADRAIN, saved)


def tool(*args, data=None):
    try:
        return subprocess.run(args, input=data, stdin=subprocess.DEVNULL if data is None else None,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except FileNotFoundError as error:
        raise Stop(f"The program {args[0]} is not installed or not on PATH.") from error


def recipient(key):
    result = tool("age-keygen", "-y", data=key)
    value = result.stdout.decode("ascii", "replace").strip()
    if result.returncode or not RECIPIENT.fullmatch(value):
        raise Stop("This is not one classic age key (age1 and 58 more characters).")
    return value


def lock(key):
    say("Press Enter at the next question: age then makes a strong passphrase and shows it here. You can also type your own.")
    for _ in range(ATTEMPTS):
        result = tool("age", "--encrypt", "--passphrase", "--armor", data=key)
        if result.returncode == 0:
            return result.stdout
        if b"passphrases didn't match" not in result.stderr:
            break
        say("The two passphrases were not the same. Try again.")
    raise Stop("age did not encrypt the key. No file was written.")


def unlock(path):
    if not path.is_file():
        raise Stop(f"There is no file {path}.")
    for _ in range(ATTEMPTS):
        result = tool("age", "--decrypt", str(path))
        if result.returncode == 0:
            return result.stdout
        # An empty answer is a second press of Enter, not a damaged file.
        if b"incorrect passphrase" not in result.stderr and b"passphrase can't be empty" not in result.stderr:
            raise Stop(f"age cannot open {path}. It is damaged, or it is not a file that a passphrase opens.")
        say(f"This passphrase does not open {path}.")
    raise Stop(f"{path} was not opened. The file is unchanged.")


def check_folder(folder):
    if not folder.is_dir():
        raise Stop(f"There is no folder {folder}. Create it first.")
    if any((parent / ".git").exists() for parent in (folder.resolve(), *folder.resolve().parents)):
        raise Stop(f"The folder {folder} is in a Git repository. Choose a folder outside it.")


def create(path, data):
    # O_EXCL: never replace a file, because it can hold the only copy of an older key.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def store(path):
    if sys.stdin.isatty():
        raise Stop("store takes the key from sf-bootstrap.sh age-key. Give it as --escrow-cmd.")
    key = sys.stdin.buffer.read()
    expected = recipient(key)
    if os.path.lexists(path):
        # A second run for the same key (bootstrap resumes with --key-cmd) only proves that the file holds it.
        say(f"{path} exists and will not be changed. Enter its passphrase to check that it holds this key.")
    else:
        check_folder(path.parent)
        create(path, lock(key))
        say(f"Wrote {path}. Save the passphrase in your password manager now.")
        say("Then copy it from the password manager and enter it once more. This proves that the file opens.")
    if recipient(unlock(path)) != expected:
        raise Stop(f"{path} holds another key. Choose a new file name.")
    say("The file opens and holds the key. Save the file in your password manager too.")
    print(expected, flush=True)


def read(path):
    if not stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode):
        raise Stop("read never shows the key on the screen or writes it to a file. Give it to sf-bootstrap.sh as --key-cmd, or use check.")
    say(f"Enter the passphrase of {path}.")
    key = unlock(path)
    recipient(key)
    sys.stdout.buffer.write(key)
    sys.stdout.buffer.flush()


def check(path, expected):
    say(f"Enter the passphrase of {path}.")
    found = recipient(unlock(path))
    print(found, flush=True)
    if expected is not None and found != expected:
        raise Stop("The file opens, but it holds ANOTHER key than the one you named.")
    say("The file opens" + (" and holds the key you named." if expected is not None else "."))


class Parser(argparse.ArgumentParser):
    def error(self, message):
        say(f"STOPPED: {message}")
        sys.exit(2)


def main():
    parser = Parser(description="Keep the backup key in a file that only a passphrase opens.")
    parser.add_argument("action", choices=("store", "read", "check"))
    parser.add_argument("file", type=Path, help="absolute path of the encrypted key file")
    parser.add_argument("recipient", nargs="?", help="check only: the public recipient (age1...) that the file must hold")
    args = parser.parse_args()
    no_core_dump()
    try:
        if not args.file.is_absolute():
            raise Stop("Give the absolute path of the file, starting with /.")
        if args.recipient is not None and args.action != "check":
            raise Stop("Only check takes a recipient.")
        if args.recipient is not None and not RECIPIENT.fullmatch(args.recipient):
            raise Stop("The second value is not a public recipient (age1 and 58 more characters). Nothing was checked.")
        with terminal():
            if args.action == "check":
                check(args.file, args.recipient)
            else:
                {"store": store, "read": read}[args.action](args.file)
    except Stop as error:
        say(f"STOPPED: {error}")
    except OSError as error:
        say(f"STOPPED: {error.strerror or 'the system refused a file operation'} ({args.file}).")
    except KeyboardInterrupt:
        say("STOPPED: interrupted.")
    else:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Shared workflow entry points. All cloud access is selected by trusted job context."""

import argparse
import json
from pathlib import Path
import sys

# Isolated mode omits the script directory: https://docs.python.org/3/using/cmdline.html#cmdoption-I
sys.path.insert(0, str(Path(__file__).resolve().parent))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("self-verify", "print-context", "print-claims"):
        commands.add_parser(name)
    resolve = commands.add_parser("resolve")
    resolve.add_argument("--target", required=True)
    login = commands.add_parser("login")
    login.add_argument("identity", choices=("plan", "ops", "deploy", "restore", "mint"))
    login.add_argument("--side", choices=("vault", "target"), required=True)
    install = commands.add_parser("install")
    install.add_argument("tool", choices=("age", "terraform", "nmap"))
    install.add_argument("--destination", type=Path)
    push = commands.add_parser("push-branch")
    push.add_argument("--branch", required=True)
    push.add_argument("--files", required=True)
    push.add_argument("--refresh", action="store_true")
    for name in ("ops", "ops-decommission", "power", "cost-guard", "cost-dispatch",
                 "backup-verify-preflight", "backup-verify"):
        commands.add_parser(name)
    args = parser.parse_args(argv)
    try:
        if args.command in ("ops", "ops-decommission", "power", "cost-guard", "cost-dispatch"):
            from sfwf import ops
            getattr(ops, args.command.replace("-", "_"))()
        elif args.command in ("backup-verify-preflight", "backup-verify"):
            from sfwf import backupcheck
            (backupcheck.preflight if args.command.endswith("preflight") else backupcheck.verify)()
        elif args.command == "self-verify":
            from sfwf.selfref import verify
            verify()
        elif args.command == "print-context":
            from sfwf.selfref import print_context
            print_context()
        elif args.command == "print-claims":
            from sfwf.claims import print_claims
            print_claims()
        elif args.command == "resolve":
            from sfwf.resolve import resolve
            resolve(args.target)
        elif args.command == "login":
            from sfwf.azure import login
            login(args.identity, args.side)
        elif args.command == "install":
            from sfwf.install import install
            install(args.tool, args.destination)
        elif args.command == "push-branch":
            from sfwf.push import push_branch
            push_branch(args.branch, json.loads(args.files), refresh=args.refresh)
    except Exception as exc:
        from sfwf.context import WorkflowError
        # Arbitrary transport exceptions may contain bearer tokens or request data.
        print(str(exc) if isinstance(exc, WorkflowError) else "workflow request failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

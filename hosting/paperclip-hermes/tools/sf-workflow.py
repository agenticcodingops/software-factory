#!/usr/bin/env python3
"""Shared workflow entry points. All cloud access is selected by trusted job context."""

import argparse
import json
import os
from pathlib import Path
import sys

# Isolated mode omits the script directory: https://docs.python.org/3/using/cmdline.html#cmdoption-I
sys.path.insert(0, str(Path(__file__).resolve().parent))


def main(argv=None):
    import gate_history
    from sfwf import gate
    gate.register_history(gate_history.gate_runs_cover)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("self-verify", "print-context", "print-claims", "gate-latch"):
        commands.add_parser(name)
    post = commands.add_parser("post-deploy")
    post.add_argument("stage", choices=("smoke", "rollback", "record", "check", "alert"))
    post.add_argument("path", nargs="?")
    resolve = commands.add_parser("resolve")
    resolve.add_argument("--target")
    resolve.add_argument("--push", action="store_true")
    resolve.add_argument("--move", action="store_true")
    resolve.add_argument("--vm-size")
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
    for name in ("plan", "tailnet-import", "monitor"):
        commands.add_parser(name)
    for name in ("deploy-push-check", "deploy", "rotate-age", "rebuild", "restore", "teardown", "selftest-host", "selftest-production",
                 "selftest-plan", "selftest-push", "selftest-fail"):
        commands.add_parser(name)
    for name in ("vault-fence", "vault-barrier-check", "vault-switch", "vault-switch-push", "vault-verify"):
        commands.add_parser(name)
    for name in ("move-prepare", "move-fence", "move-restore", "move-authorize", "move-release-source", "move-cutover",
                 "move-decommission"):
        commands.add_parser(name)
    flip = commands.add_parser("selftest-flip")
    flip.add_argument("--test", type=int, choices=range(1, 10), required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "post-deploy":
            from sfwf import postdeploy
            return postdeploy.main(args.stage, args.path)
        if args.command == "gate-latch":
            from sfwf import context
            clearance = context.gate_clearance_text()
            parsed = gate.parse_clearance(clearance)
            valid = parsed is not None
            window, latched, posted, code = True, True, False, 0
            try:
                instance = os.environ["GITHUB_REPOSITORY"]
                ref = gate.trusted_base_sha()
                # Unlike window_open, this raises on read failure. Only a
                # completed read showing a missing/altered gate can append a latch.
                window = gate.gate_missing(instance, gate.rest_get, ref=ref)
                try:
                    receipt = gate.read_receipt(instance, ref, gate.rest_get)
                except Exception:
                    receipt = None
                latched = gate.latched_without_history(instance, clearance, receipt, gate.rest_get, ref=ref)
                if window and valid:
                    try:
                        posted = bool(gate.latch_statuses(instance, parsed["anchor"], gate.rest_get))
                    except Exception:
                        # Missing status evidence cannot undo the positive
                        # missing-gate evidence; attempting the append is safe.
                        posted = False
                    if not posted:
                        url = os.environ["GITHUB_SERVER_URL"] + "/" + instance + "/actions/runs/" + os.environ["GITHUB_RUN_ID"]
                        posted = gate.mark_latched(instance, clearance, url, lambda path, body: context.github(path, "POST", body))
                        code = int(not posted)
            except Exception:
                code = 2
            result = dict(window_open=window, clearance_valid=valid, latched=latched, posted=posted)
            print("SF_GATE_LATCH=" + json.dumps(result, separators=(",", ":")))
            try:
                with open(os.environ["GITHUB_OUTPUT"], "a", encoding="ascii") as stream:
                    for key, value in result.items():
                        stream.write(key + "=" + str(value).lower() + "\n")
            except Exception:
                if code != 1: code = 2
            if code == 2:
                print("gate-latch evaluation or output unavailable", file=sys.stderr)
            return code
        elif args.command in ("ops", "ops-decommission", "power", "cost-guard", "cost-dispatch"):
            from sfwf import ops
            getattr(ops, args.command.replace("-", "_"))()
        elif args.command in ("backup-verify-preflight", "backup-verify"):
            from sfwf import backupcheck
            (backupcheck.preflight if args.command.endswith("preflight") else backupcheck.verify)()
        elif args.command == "plan":
            from sfwf import plan
            plan.main()
        elif args.command == "tailnet-import":
            from sfwf import tailnet
            tailnet.main()
        elif args.command == "monitor":
            from sfwf import monitor
            monitor.main()
        elif args.command == "self-verify":
            from sfwf.selfref import verify
            verify()
        elif args.command == "print-context":
            from sfwf.selfref import print_context
            print_context()
        elif args.command == "print-claims":
            from sfwf.claims import print_claims
            try:
                print_claims()
            except Exception:
                if os.environ.get("SF_WORKFLOW") != "sf-merge-gate.yml":
                    raise
                # The next step still decides: CODEOWNER approval needs no OIDC token.
                print("::warning::OIDC claims unavailable; the gate continues without them")
        elif args.command == "resolve":
            from sfwf import resolve
            if args.move:
                from sfwf.context import WorkflowError
                if args.target is not None or args.push:
                    raise WorkflowError("refused", "invalid-input", "resolve --move takes no --target and no --push")
                from sfwf import move
                move.resolve_move()
            elif not args.push and args.target is None:
                from sfwf.context import WorkflowError
                raise WorkflowError("refused", "target-required", "dispatch with a target")
            elif not args.push:
                resolve.resolve(args.target)
            elif os.environ.get("GITHUB_EVENT_NAME") == "push":
                import sfwf.pushresolve  # noqa: F401 - registers the push resolver at import
                name = resolve.push()
                if args.target and args.target != name:
                    from sfwf.context import WorkflowError
                    raise WorkflowError("refused", "push-target-mismatch", "a push deploys only the target its files name")
                resolve.resolve(name)
            elif args.target:
                resolve.resolve(args.target)
            else:
                from sfwf.context import WorkflowError
                raise WorkflowError("refused", "target-required", "dispatch with a target, or push to the default branch")
            if args.vm_size is not None:
                # A refusal fails the resolve job, so nobody is asked to approve the deploy job.
                from sfwf import deploy
                deploy.resolve_size(args.target or name, args.vm_size)
        elif args.command == "deploy-push-check":
            from sfwf import pushresolve
            pushresolve.check()
        elif args.command in ("deploy", "rotate-age"):
            from sfwf import deploy
            (deploy.main if args.command == "deploy" else deploy.rotate_age)()
        elif args.command in ("rebuild", "restore"):
            from sfwf import restore
            getattr(restore, args.command)()
        elif args.command == "teardown":
            from sfwf import teardown
            teardown.main()
        elif args.command.startswith("vault-"):
            from sfwf import vaultmove
            {"vault-fence": vaultmove.fence, "vault-barrier-check": vaultmove.barrier_check, "vault-switch": vaultmove.switch,
             "vault-switch-push": vaultmove.switch_push, "vault-verify": vaultmove.verify}[args.command]()
        elif args.command.startswith("move-"):
            from sfwf import move
            {"move-prepare": move.prepare, "move-fence": move.fence, "move-restore": move.restore_phase,
             "move-authorize": move.authorize, "move-release-source": move.release_source, "move-cutover": move.cutover,
             "move-decommission": move.decommission}[args.command]()
        elif args.command.startswith("selftest-"):
            from sfwf import selftest
            if args.command == "selftest-flip":
                selftest.flip(args.test)
            else:
                getattr(selftest, args.command[len("selftest-"):])()
        elif args.command == "login":
            from sfwf.azure import login
            login(args.identity, args.side)
        elif args.command == "install":
            from sfwf.install import install
            try:
                install(args.tool, args.destination)
            except Exception:
                # Issue 58: age only renews the backup credential. Without it that duty fails and marks the run failed,
                # but a VM that is due to stop must still reach the stop.
                if args.tool != "age" or os.environ.get("SF_WORKFLOW") not in ("ph-ops.yml", "ph-power.yml"):
                    raise
                print("::warning::age could not be installed; the backup credential cannot be renewed in this run")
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

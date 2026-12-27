"""Managed run-command resource lifetime, command boundaries and host evidence."""

import ast
import base64
from datetime import datetime, timezone
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_sfwf_stdlib import TOOLS
from test_sfwf_config import guid, target_config
from test_sfwf_azure import RESOURCE, RECIPIENT, DIGEST, pristine
from sfwf import azure, config, context, envelope, runcmd, selfref

# PR15 (issue 99): the move restore's argv with the restore evidence flags.
BLOB = "backups/paperclip-hermes-20261130T100000Z-" + "1" * 32 + ".tar.age"
RESTORE = ["restore.sh", "--fenced", "--archive", "/run/archive.age", "--identity", "/run/restore.key", "--target", "/data/new"]
EVIDENCE = ["--backup-id", "1" * 32, "--blob", BLOB, "--vm-id", RESOURCE]


def protected_parameters(create):
    """The recorded --protected-parameters items as Azure CLI 2.93.0 reads them: name=value, else named argN."""
    rest = create[create.index("--protected-parameters") + 1:]
    items = rest[:next((index for index, value in enumerate(rest) if value.startswith("--")), len(rest))]
    return {(item.split("=", 1)[0] if "=" in item else "arg%d" % (index + 1)): item.split("=", 1)[-1] for index, item in enumerate(items)}


class RunCommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.log = self.root / "calls"
        self.log.touch()
        stub = self.root / "az"
        stub.write_text("#!" + sys.executable + "\n" + '''
import json, os, sys
with open(os.environ['STUB_LOG'], 'a') as stream:
    stream.write(json.dumps(sys.argv[1:]) + '\\n')
# Without --location the CLI reads the resource group, and the host operator roles have no right to that.
if sys.argv[1:4] == ['vm', 'run-command', 'create'] and (os.environ.get('CREATE_FAIL') or '--location' not in sys.argv):
    sys.exit(1)
if sys.argv[1:4] == ['vm', 'run-command', 'show']:
    if os.environ.get('NO_VIEW'):
        print('{}')
    else:
        print(json.dumps({'instanceView': {'executionState': 'Succeeded', 'startTime': '2026-11-30T12:00:00+00:00', 'exitCode': int(os.environ.get('EXIT_CODE', '0')), 'output': os.environ['COMMAND_OUTPUT']}}))
else:
    print('{}')
''')
        stub.chmod(0o755)
        patch = mock.patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"], STUB_LOG=str(self.log), SF_TARGET="demo", SF_JOB_KIND="host", COMMAND_OUTPUT=json.dumps(pristine()))
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(config, "target", return_value=target_config())
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(azure, "vm_show", return_value=dict(id=RESOURCE, location="uksouth"))
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(azure, "_login_entry", return_value={"directory": str(self.root)})
        patch.start()
        self.addCleanup(patch.stop)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_resource_deleted_on_success_and_exception(self):
        command = runcmd.RunCommand("demo", "sf-fixture", "normal")
        self.assertEqual(command.run(["sfctl", "status"]).exit_code, 0)
        self.assertEqual([call[2] for call in self.calls()], ["create", "show", "delete"])
        self.log.write_text("")
        with mock.patch.dict(os.environ, CREATE_FAIL="yes"), self.assertRaises(runcmd.RunCommandTransportError):
            command.run(["sfctl", "status"])
        self.assertEqual([call[2] for call in self.calls()], ["create", "show", "delete"])

    def test_a_result_that_azure_reports_late_is_kept(self):
        """Azure can end the create call minutes after the script, or the call can fail while the script still runs."""
        now = datetime(2026, 11, 30, 12, 0, 0, 500000, tzinfo=timezone.utc)
        done = {"executionState": "Succeeded", "startTime": "2026-11-30T12:00:00+00:00", "exitCode": 0, "output": "done"}
        failed, running = dict(done, executionState="Failed", exitCode=3), dict(done, executionState="Running", output="")
        earlier = dict(done, startTime="2026-11-30T11:59:59.9+00:00")
        # (does the create call end, the views in order, exit code or None for a refusal, waits)
        for ends, views, expected, waits in (
                (False, [done], 0, 0), (False, [failed], 3, 0), (False, [running, running, done], 0, 2), (False, [running] * 300, None, 260),
                (False, [earlier], None, 0), (False, [dict(running, startTime=earlier["startTime"])], None, 0),
                (False, [dict(done, startTime=None)], None, 0), (False, [None], None, 0),
                (False, [dict(done, executionState="TimedOut")], None, 0), (False, [dict(done, executionState="Pending")], None, 0),
                (True, [done], 0, 0), (True, [failed], 3, 0), (True, [running], None, 0), (True, [dict(done, executionState="Canceled")], None, 0)):
            calls, clock, views = [], [0.0], list(views)

            def az(*args, timeout=120, **kwargs):
                calls.append((args[2], timeout))
                if args[2] == "create" and not ends:
                    raise context.WorkflowError("azure-error", "CLI request failed")
                return {"instanceView": views.pop(0)} if args[2] == "show" else None

            def sleep(seconds):
                clock[0] += seconds
            with self.subTest(ends=ends, expected=expected, waits=waits), mock.patch.object(azure, "az", side_effect=az), \
                    mock.patch.object(azure, "_utcnow", return_value=now), mock.patch.object(runcmd, "time") as fake:
                fake.monotonic.side_effect, fake.sleep.side_effect = lambda: clock[0], sleep
                command = runcmd.RunCommand("demo", "sf-fixture")
                if expected is None:
                    self.assertRaises(runcmd.RunCommandTransportError, command.run, ["sfctl", "status"])
                else:
                    self.assertEqual((command.run(["sfctl", "status"]).exit_code, fake.sleep.call_count), (expected, waits))
                self.assertEqual(fake.sleep.call_count, waits)
                script = runcmd.validate(["sfctl", "status"])[1]
                # The report shows 308 seconds between the end of a script and the end of the operation.
                self.assertEqual(calls[0], ("create", script + runcmd.GRACE))
                self.assertGreaterEqual(runcmd.GRACE, 308 + 120)
                self.assertEqual(calls[-1], ("delete", runcmd.GRACE))

    def test_a_status_that_azure_cut_off_is_not_an_empty_status(self):
        text = json.dumps({"last-op": None, "secrets": ["x" * 40] * 200})
        for output, code, refused in ((text[-4096:], 0, True), (text[-4096:], 1, False), (text[:4000], 0, False), ("", 0, False), (text, 0, False)):
            with self.subTest(length=len(output), code=code), mock.patch.object(runcmd.RunCommand, "run", return_value=runcmd.CommandResult(code, output)):
                if refused:
                    with self.assertRaisesRegex(context.WorkflowError, "4 KB"):
                        runcmd.kit_status("demo")
                else:
                    self.assertEqual(runcmd.kit_status("demo"), json.loads(text) if output == text else None)

    def test_plaintext_and_disallowed_commands_before_az(self):
        for argv, protected in ((["sfctl", "set-backup-credential"], "plaintext"), (["rm", "-rf", "/"], None), (["sfctl", "delivery-recipient"], None), (["sf-host-agent", "fetch", "abc"], None), (["sf-host-agent", "fetch", "a" * 40 + "\n"], None)):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                runcmd.RunCommand("demo", "sf-fixture").run(argv, protected=protected)
        self.assertEqual(self.calls(), [])
        ciphertext = envelope.Ciphertext(b"age-encryption.org/v1\nfixture")
        runcmd.RunCommand("demo", "sf-fixture").run(["sfctl", "set-backup-credential"], protected=ciphertext)
        self.assertIn("--protected-parameters", self.calls()[0])

    def test_the_echo_check_is_one_fixed_script_and_keeps_the_answers(self):
        ciphertext, answers = envelope.Ciphertext(b"age-encryption.org/v1\nfixture"), []
        for argv, mode, protected in (([runcmd.ECHO_CHECK], "normal", None), ([runcmd.ECHO_CHECK, "/etc"], "normal", ciphertext),
                                      ([runcmd.ECHO_CHECK], "recovery", ciphertext)):
            with self.subTest(argv=argv, mode=mode), self.assertRaises(ValueError):
                runcmd.RunCommand("demo", "sf-fixture", mode).run(argv, protected=protected)
        self.assertEqual(self.calls(), [])
        runcmd.RunCommand("demo", "sf-fixture").run([runcmd.ECHO_CHECK], protected=ciphertext, answers=answers)
        create = self.calls()[0]
        self.assertEqual(create[create.index("--script") + 1], runcmd.ECHO_SCRIPT)
        self.assertEqual([sorted(answer) for answer in answers], [[], ["instanceView"]])  # create and show

    def test_protected_script_reads_named_environment_parameter(self):
        ciphertext = envelope.Ciphertext(b"age-encryption.org/v1\nfixture")
        kit = self.root / "kit"
        kit.mkdir()
        (kit / "sfctl").write_text("#!/bin/sh\ncat > received\n")
        (kit / "sfctl").chmod(0o755)
        (kit / "backup.sh").write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > canary\n")
        (kit / "backup.sh").chmod(0o755)
        cases = ((["sfctl", "set-backup-credential"], "normal", False),
                 (["sfctl", "join-tailnet", "--policy-receipt", "/run/policy.json"], "normal", False),
                 (["sfctl", "set-backup-credential"], "recovery", True))
        for argv, mode, canary in cases:
            with self.subTest(argv=argv, mode=mode):
                self.log.write_text("")
                runcmd.RunCommand("demo", "sf-fixture", mode).run(argv, protected=ciphertext, canary=canary)
                create = self.calls()[0]
                script = create[create.index("--script") + 1].replace(runcmd.KIT, str(kit))
                env = dict(os.environ, **protected_parameters(create))
                result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((kit / "received").read_bytes(), ciphertext.data)
                if canary:
                    # A host without a config.json yet cannot name itself.
                    self.assertEqual((kit / "canary").read_text().splitlines(), ["--canary", "--target", "demo", "--vm-id", RESOURCE])
        for size in range(3):  # 0, 1 and 2 base64 padding characters
            with self.subTest(size=size):
                self.log.write_text("")
                ciphertext = envelope.Ciphertext(b"age-encryption.org/v1\n" + bytes(range(250, 252 + size)))
                runcmd.RunCommand("demo", "sf-fixture").run(["sfctl", "set-backup-credential"], protected=ciphertext)
                create = self.calls()[0]
                self.assertEqual(protected_parameters(create), {"ciphertext": base64.b64encode(ciphertext.data).decode()})
                script = create[create.index("--script") + 1].replace(runcmd.KIT, str(kit))
                result = subprocess.run(["bash", "-c", script], env=dict(os.environ, **protected_parameters(create)),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((kit / "received").read_bytes(), ciphertext.data)

    def test_kit_scripts_run_from_the_link_the_agent_activates(self):
        loader = importlib.machinery.SourceFileLoader("host_agent", str(TOOLS.parent / "terraform/modules/host/bootstrap/sf-host-agent"))
        agent = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(agent)
        install = self.root.resolve() / "install"
        kit = install / ("kit-" + "a" * 40) / agent.KIT
        # copytree keeps the Git file modes: the workflows execute these scripts directly.
        shutil.copytree(TOOLS.parent / "kit", kit)
        agent.activate(install, kit)
        for name in ("sfctl", "bootstrap.sh", "backup.sh", "restore.sh"):
            self.assertTrue((install / "current" / name).is_file(), name)
        unit = (kit / "systemd/paperclip-hermes-backup.service").read_text()
        self.assertIn("WorkingDirectory=" + runcmd.KIT + "\n", unit)
        self.assertIn("ExecStart=/bin/bash " + runcmd.KIT + "/backup.sh\n", unit)
        # The wrappers end in `exec python3 <kit>/<file>.py ...`; record that call instead of running host code.
        python = self.root / "python3"
        python.write_text('#!/bin/sh\n[ -t 0 ] || cat > /dev/null\nprintf "%s\\n" "$1" >> "$PYTHON_LOG"\n')
        python.chmod(0o755)
        ciphertext = envelope.Ciphertext(b"age-encryption.org/v1\nfixture")
        versioned = "/opt/software-factory/kit-" + "a" * 40 + "/hosting/paperclip-hermes/kit/sfctl"
        staged = [versioned, "fetch-staged", "--account", "abc", "--name", "demo-1-1", "--sha256", "0" * 64]
        control, recovery = str(kit / "kit-control.py"), str(kit / "backup-restore.py")
        cases = ((["sfctl", "status"], "normal", None, False, [control]),
                 (["backup.sh", "--reason", "nightly"], "normal", None, False, [recovery]),
                 (RESTORE, "normal", None, False, [recovery]),
                 (["sfctl", "set-backup-credential"], "recovery", ciphertext, True, [control, recovery]),
                 (staged, "normal", ciphertext, False, [control]))
        for argv, mode, protected, canary, expected in cases:
            with self.subTest(argv=argv):
                self.log.write_text("")
                runcmd.RunCommand("demo", "sf-fixture", mode).run(argv, protected=protected, canary=canary)
                create = self.calls()[0]
                script = create[create.index("--script") + 1].replace("/opt/software-factory", str(install))
                log = self.root / "python-calls"
                log.write_text("")
                env = dict(os.environ, PYTHON_LOG=str(log), ciphertext="Zml4dHVyZQ==")
                result = subprocess.run(["bash", "-c", script], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(log.read_text().splitlines(), expected)

    def test_cleanup_failure_preserves_completed_result(self):
        def run(*args, **kwargs):
            if args[2] == "delete":
                raise RuntimeError("ARM unavailable")
            return {"instanceView": {"executionState": "Failed", "exitCode": 7, "output": "completed", "error": "command stderr"}}
        with mock.patch.object(azure, "az", side_effect=run) as transport:
            result = runcmd.RunCommand("demo", "sf-fixture").run(["sfctl", "status"])
        self.assertEqual((result.exit_code, result.stdout, result.stderr), (7, "completed", "command stderr"))
        self.assertTrue(result.cleanup_failed)
        self.assertEqual([call.args[2] for call in transport.call_args_list], ["create", "show", "delete"])
        with mock.patch.object(azure, "az", side_effect=RuntimeError("unavailable")), \
                self.assertRaisesRegex(runcmd.RunCommandTransportError, r"^managed run-command transport failed; cleanup also failed, the run-command resource may be left behind$"):
            runcmd.RunCommand("demo", "sf-fixture").run(["sfctl", "status"])
        def no_view(*args, **kwargs):
            if args[2] == "delete":
                raise RuntimeError("ARM unavailable")
            return {}
        with mock.patch.object(azure, "az", side_effect=no_view), \
                self.assertRaisesRegex(runcmd.RunCommandTransportError, r"^no instanceView result; cleanup also failed"):
            runcmd.RunCommand("demo", "sf-fixture").run(["sfctl", "status"])

    def test_agent_timeouts_and_outcomes(self):
        contract = runcmd.contract()
        for command, args in (("recipient", []), ("status", []), ("fetch", ["a" * 40])):
            with self.subTest(command=command):
                _, timeout, _ = runcmd.validate(["sf-host-agent", command, *args])
                self.assertGreater(timeout, contract["max_runtime_seconds"][command])
        for code in (*contract["exit"].values(), 127, 99):
            with self.subTest(code=code):
                self.assertEqual(runcmd.CommandResult(code, "").outcome, contract["runtime_outcome"].get(str(code), contract["runtime_outcome"]["unknown"]))

    def test_helpers_record_cleanup_failure_without_repeating_command(self):
        cases = ((lambda: runcmd.agent("demo", "recipient"), RECIPIENT, RECIPIENT, "sf-agent-recipient"),
                 (lambda: runcmd.agent("demo", "status"), json.dumps(pristine()), (pristine(), json.dumps(pristine())), "sf-agent-status"),
                 (lambda: runcmd.agent("demo", "fetch", "a" * 40), '{"fetched": true}', {"fetched": True}, "sf-agent-fetch"),
                 (lambda: runcmd.kit_status("demo"), '{"healthy": true}', {"healthy": True}, "sf-kit-status"),
                 (lambda: runcmd.health("demo"), '{"healthy": true}', {"healthy": True}, "sf-kit-health"))
        for call, output, expected, name in cases:
            for code in (0, 1):
                def transport(*args, **kwargs):
                    if args[2] == "delete":
                        raise RuntimeError("ARM unavailable")
                    return {"instanceView": {"executionState": "Failed" if code else "Succeeded", "exitCode": code, "output": output}}
                with self.subTest(name=name, code=code), mock.patch.object(azure, "az", side_effect=transport) as run, \
                        mock.patch.object(runcmd, "require_source"):
                    with self.assertLogs("sfwf.runcmd", level="ERROR") as logged:
                        if code and name.startswith("sf-agent-"):
                            with self.assertRaises(context.WorkflowError):
                                call()
                        else:
                            self.assertEqual(call(), None if code else expected)
                    self.assertEqual([call.args[2] for call in run.call_args_list], ["create", "show", "delete"])
                    self.assertEqual(len(logged.output), 1)
                    self.assertIn("cleanup failed", logged.output[0])
                    self.assertIn("demo/" + name, logged.output[0])
                    self.assertIn("do not repeat", logged.output[0])

    def test_agent_recipient_missing_key_refuses(self):
        with mock.patch.dict(os.environ, EXIT_CODE="3"), self.assertRaisesRegex(context.WorkflowError, "agent-unavailable"):
            runcmd.agent("demo", "recipient")
        self.assertFalse(any(call[0] == "tag" for call in self.calls()))

    def test_agent_commands_without_kit(self):
        for command, args, output in (("recipient", [], RECIPIENT), ("fetch", ["a" * 40], json.dumps({"fetched": "a" * 40, "path": "/opt/software-factory/kit-fixture"})), ("fetch", ["a" * 40, "--prepare-only"], json.dumps({"fetched": "a" * 40, "prepared": True})), ("status", [], json.dumps(pristine()))):
            with self.subTest(command=command, args=args), mock.patch.dict(os.environ, COMMAND_OUTPUT=output), \
                    mock.patch.object(runcmd, "require_source"):
                self.log.write_text("")
                value = runcmd.agent("demo", command, *args)
                self.assertIsNotNone(value)
                script = self.calls()[0][self.calls()[0].index("--script") + 1]
                self.assertNotIn("sfctl", script)
                self.assertNotIn(runcmd.KIT, script)
                self.assertIn("/usr/local/sbin/sf-host-agent", script)

    def test_fetch_requires_the_workflow_repository_as_source(self):
        upstream, fork = "agenticcodingops/software-factory", "example-fork/software-factory"
        cases = [(name, dict(pristine(), source=name), True) for name in (upstream, fork)]
        cases += [(fork, dict(pristine(), source=upstream), False), (upstream, dict(pristine(), source=fork), False),
                  (upstream, dict(pristine(), source=None), False), (upstream, pristine(), True), (fork, pristine(), False)]
        for workflow, status, accepted in cases:
            commands = []
            def transport(*args, **kwargs):
                if args[2] == "create":
                    commands.append(args[args.index("--name") + 1])
                output = status if commands[-1] == "sf-agent-status" else {"fetched": "a" * 40}
                return {"instanceView": {"executionState": "Succeeded", "exitCode": 0, "output": json.dumps(output)}}
            with self.subTest(workflow=workflow, source=status.get("source", "absent")), \
                    mock.patch.object(azure, "az", side_effect=transport), \
                    mock.patch.object(selfref, "verify", return_value={"workflow_repository": workflow}):
                if accepted:
                    self.assertEqual(runcmd.agent("demo", "fetch", "a" * 40), {"fetched": "a" * 40})
                    self.assertEqual(commands, ["sf-agent-status", "sf-agent-fetch"])
                else:
                    with self.assertRaises(context.WorkflowError) as failure:
                        runcmd.agent("demo", "fetch", "a" * 40)
                    self.assertEqual((failure.exception.outcome, failure.exception.reason), ("refused", "source-mismatch"))
                    self.assertEqual(commands, ["sf-agent-status"])

    def test_pin_activity_markers_use_deploy_and_unique_names(self):
        for command, output in (("recipient", RECIPIENT), ("status", json.dumps(pristine()))):
            with self.subTest(command=command), mock.patch.dict(os.environ, COMMAND_OUTPUT=output), mock.patch.object(azure, "az", wraps=azure.az) as run:
                self.log.write_text("")
                marker = "a" * 32
                runcmd.agent("demo", command, activity_id=marker)
                calls = self.calls()
                self.assertEqual([call[2] for call in calls], ["create", "show", "delete"])
                self.assertTrue(all(call[call.index("--name") + 1] == "sf-agent-" + command + "-" + marker for call in calls))
                self.assertTrue(all(call.kwargs.get("identity") == "deploy" for call in run.call_args_list))
        with self.assertRaises(ValueError):
            runcmd.agent("demo", "recipient", activity_id="bad")

    def test_require_agent(self):
        for code, outcome in ((127, "agent-unavailable"), (3, "agent-unavailable"), (1, "agent-unavailable"), (99, "agent-unavailable"), (8, "retry-later")):
            with self.subTest(code=code), mock.patch.dict(os.environ, EXIT_CODE=str(code)), self.assertRaisesRegex(context.WorkflowError, outcome):
                runcmd.require_agent("demo", DIGEST)
        for cloud, outcome in (("running", "retry-later"), ("unknown", "retry-later"), ("error", "agent-unavailable")):
            with self.subTest(cloud=cloud), mock.patch.dict(os.environ, COMMAND_OUTPUT=json.dumps(dict(pristine(), cloud_init=cloud))), self.assertRaisesRegex(context.WorkflowError, outcome):
                runcmd.require_agent("demo", DIGEST)
        with self.assertRaisesRegex(context.WorkflowError, "digest mismatch"):
            runcmd.require_agent("demo", "b" * 64)

    def test_recipient_and_status_stdout_refusals(self):
        for output in ("garbage", RECIPIENT + "extra", "", RECIPIENT + "\n\n"):
            with self.subTest(output=output), mock.patch.dict(os.environ, COMMAND_OUTPUT=output), self.assertRaisesRegex(context.WorkflowError, "agent-unavailable"):
                runcmd.agent("demo", "recipient")
        for output in ("[]", "{}\n{}", " " * (runcmd.contract()["status_max_bytes"] + 1)):
            with self.subTest(output=output[:20]), mock.patch.dict(os.environ, COMMAND_OUTPUT=output), self.assertRaises(context.WorkflowError):
                runcmd.agent("demo", "status")

    def test_kit_allowlist(self):
        initialize = ["bash", runcmd.KIT + "/bootstrap.sh", "--non-interactive", "/data"]
        configure = ["sfctl", "configure-host"]
        for argv in (initialize, configure):
            with self.subTest(argv=argv):
                runcmd.validate(argv)
                for mode, command in (("normal", argv + ["--prepare-only"]), ("recovery", argv)):
                    with self.assertRaises(ValueError):
                        runcmd.RunCommand("demo", "sf-fixture", mode).run(command)
        base = ["backup.sh", "--reason", "pre-stop", "--stop-operation-id", "stop_1"]
        for argv in (base, base + ["--target", "demo", "--vm-id", RESOURCE]):
            runcmd.validate(argv, "recovery")
        for argv in (["backup.sh", "--reason", "pre-stop"], base[:-1] + ["bad id"], base + ["--target", "demo"], base + ["--target", "demo", "--vm-id", guid(1)], ["sfctl", "configure-host", "--prepare-only"]):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                runcmd.RunCommand("demo", "sf-fixture", "recovery").run(argv)
        self.assertEqual(self.calls(), [])
        for argv, mode in ((["sfctl", "start-services"], "recovery"), (["sfctl", "start-services", "postgres"], "normal")):
            with self.subTest(argv=argv, mode=mode), self.assertRaises(ValueError):
                runcmd.validate(argv, mode)
        allowed = [["sfctl", "status"], ["sfctl", "health"], ["sfctl", "start-services"], ["sfctl", "upgrade", "a" * 40, "--run-id", "run_1"], ["sfctl", "rollback"], ["sfctl", "recover", "--point", "/data/point"], ["sfctl", "restore-key-ephemeral"], ["sfctl", "restore-check"], ["sfctl", "set-hostname", "host.example.ts.net"], ["sfctl", "messaging", "off"], ["sfctl", "join-tailnet", "--policy-receipt", "/run/policy.json"], ["backup.sh", "--canary"], ["restore.sh", "--fenced", "--archive", "/run/archive.age", "--identity", "/run/restore.key", "--target", "/data/new"],
                   RESTORE + EVIDENCE]
        for argv in allowed:
            with self.subTest(argv=argv):
                runcmd.validate(argv)
        with self.assertRaises(ValueError):
            runcmd.validate(["sfctl", "set-backup-credential"], "recovery")
        runcmd.validate(["sfctl", "set-backup-credential"], "recovery", canary=True)
        # Only a person on the host decides that a restore is cleared.
        with self.assertRaises(ValueError):
            runcmd.validate(["sfctl", "restore-clear"])

    def test_restore_evidence_flags_allowlist(self):
        """PR15 (issue 99): --backup-id, --blob and --vm-id together, with a backup's or a migrated archive's name only."""
        migrated = "backups/migrated/" + "a" * 64 + ".age"
        for argv in (RESTORE + EVIDENCE, RESTORE + [*EVIDENCE[:2], "--blob", migrated, *EVIDENCE[4:]], RESTORE + EVIDENCE[2:] + EVIDENCE[:2], RESTORE + ["--staged"] + EVIDENCE):
            with self.subTest(allowed=argv[len(RESTORE):]):
                command, timeout, kind = runcmd.validate(argv)
                self.assertEqual((command, timeout, kind), ([runcmd.KIT + "/restore.sh", *argv[1:]], 7200, "kit"))
        rejected = {
            "backup ID uppercase": ["--backup-id", "A" * 32, *EVIDENCE[2:]],
            "backup ID short": ["--backup-id", "1" * 31, *EVIDENCE[2:]],
            "blob of another shape": [*EVIDENCE[:2], "--blob", BLOB + ".x", *EVIDENCE[4:]],
            "migrated blob with a short digest": [*EVIDENCE[:2], "--blob", migrated.replace("a", "", 1), *EVIDENCE[4:]],
            "VM ID not an ARM ID": [*EVIDENCE[:4], "--vm-id", guid(1)],
            "duplicate flag": EVIDENCE + ["--backup-id", "1" * 32],
            "backup ID alone": EVIDENCE[:2],
            "blob alone": EVIDENCE[2:4],
            "VM ID alone": EVIDENCE[4:],
            "two of three": EVIDENCE[:4],
            "backup ID and VM ID": EVIDENCE[:2] + EVIDENCE[4:],
            "verify-only run": ["--verify-only"] + EVIDENCE,
        }
        for name, flags in rejected.items():
            with self.subTest(rejected=name), self.assertRaises(ValueError):
                runcmd.validate(RESTORE + flags)
        with self.assertRaises(ValueError):
            runcmd.validate(RESTORE + EVIDENCE, "recovery")

    def test_issue128_tailnet_node_allowlist(self):
        self.assertEqual(runcmd.validate(["sfctl", "tailnet-node"])[0], [runcmd.KIT + "/sfctl", "tailnet-node"])
        for args, mode in ((["tailnet-node", "--extra"], None), (["tailnet-node"], "recovery")):
            with self.subTest(args=args, mode=mode), self.assertRaises(ValueError):
                runcmd.validate(["sfctl", *args], *([mode] if mode else []))

    def test_issue83_complete_upgrade_and_join_receipt_allowlist(self):
        sha, op, digest, other = "a" * 40, "c" * 64, "d" * 64, "e" * 64
        complete = ["complete-upgrade", sha, "--operation-id", op]
        receipt = ["join-receipt", "--policy-sha256", digest, "--applied-policy-sha256", digest, "--run-id", "run_1"]
        for args in (complete, receipt, receipt[:4] + [other] + receipt[5:]):
            for head in ("sfctl", runcmd.KIT + "/sfctl"):
                with self.subTest(head=head, args=args):
                    command, timeout, kind = runcmd.validate([head, *args])
                    self.assertEqual((command, timeout, kind), ([runcmd.KIT + "/sfctl", *args], 7200, "kit"))
                    with self.assertRaises(ValueError):
                        runcmd.validate([head, *args], "recovery")
                    with self.assertRaises(ValueError):
                        runcmd.validate([head, *args], "recovery", canary=True)
        refused = [
            complete[:1], complete[:2], complete[:3], complete + ["--operation-id", op], complete + ["--extra"],
            ["complete-upgrade", "--operation-id", op, sha], ["complete-upgrade", sha, "--run-id", op],
            ["complete-upgrade", sha.upper(), "--operation-id", op], ["complete-upgrade", sha, "--operation-id", op.upper()],
            ["complete-upgrade", sha[:39], "--operation-id", op], ["complete-upgrade", sha, "--operation-id", op[:63]],
            ["complete-upgrade", "g" * 40, "--operation-id", op], ["complete-upgrade", sha + "\n", "--operation-id", op],
            ["complete-upgrade", sha, "--operation-id=" + op],
            receipt[:1], receipt[:5], receipt[:3] + receipt[5:], receipt[:5] + ["--run-id"], receipt + ["--run-id", "run_2"],
            receipt + ["--extra"], receipt[:1] + receipt[3:5] + receipt[1:3] + receipt[5:],
            receipt[:1] + receipt[5:] + receipt[1:5], receipt[:3] + ["--policy-sha256", digest] + receipt[5:],
            receipt[:2] + [digest.upper()] + receipt[3:], receipt[:4] + [digest.upper()] + receipt[5:],
            receipt[:2] + [digest[:63]] + receipt[3:], receipt[:4] + [digest[:63]] + receipt[5:],
            receipt[:2] + ["z" * 64] + receipt[3:], receipt[:6] + ["bad id"], receipt[:6] + [""], receipt[:6] + ["r" * 256],
            ["join-receipt", "--policy-receipt", "/run/paperclip-hermes/join-policy.json"],
        ]
        for args in refused:
            with self.subTest(args=args), self.assertRaises(ValueError):
                runcmd.validate(["sfctl", *args])
        ciphertext = envelope.Ciphertext(b"age-encryption.org/v1\nfixture")
        for args in (complete, receipt):
            with self.subTest(protected=args[0]), self.assertRaises(ValueError):
                runcmd.RunCommand("demo", "sf-fixture").run(["sfctl", *args], protected=ciphertext)
        self.assertEqual(self.calls(), [])
        for args in (complete, receipt):
            with self.subTest(script=args[0]):
                self.log.write_text("")
                self.assertEqual(runcmd.RunCommand("demo", "sf-fixture").run(["sfctl", *args]).exit_code, 0)
                create = self.calls()[0]
                self.assertNotIn("--protected-parameters", create)
                script = create[create.index("--script") + 1]
                self.assertTrue(script.endswith('cd "$KIT"\nexec ' + runcmd.shlex.join([runcmd.KIT + "/sfctl", *args]) + "\n"), script)

    CONFIGURE = ["configure-install", "--target", "demo", "--vm-id", RESOURCE, "--timezone", "Europe/London", "--shutdown-time", "22:00",
                 "--apps", "paperclip,hermes", "--fixture-repository", "example-org/fixture.repo", "--hermes-model", "example-model-1"]

    def configure(self, **changes):
        """The configure-install argv with some values changed: configure(vm_id=...)."""
        args = list(self.CONFIGURE)
        for name, value in changes.items():
            args[args.index("--" + name.replace("_", "-")) + 1] = value
        return args

    def test_configure_install_allowlist(self):
        accepted = [self.CONFIGURE, *(self.configure(apps=apps) for apps in ("paperclip", "hermes", "paperclip,hermes")),
                    *(self.configure(timezone=zone) for zone in ("UTC", "Etc/GMT+5", "America/Argentina/Buenos_Aires")),
                    self.configure(shutdown_time="00:00"), self.configure(shutdown_time="23:59")]
        for args in accepted:
            for head in ("sfctl", runcmd.KIT + "/sfctl"):
                with self.subTest(head=head, args=args):
                    self.assertEqual(runcmd.validate([head, *args]), ([runcmd.KIT + "/sfctl", *args], 7200, "kit"))
                    for canary in (False, True):
                        with self.assertRaises(ValueError):
                            runcmd.validate([head, *args], "recovery", canary=canary)
        base = self.CONFIGURE
        bad = {"target": ("Demo", "", "demo\n"), "vm_id": (guid(1), RESOURCE + "/extensions/x", RESOURCE + " x"),
               "timezone": ("../UTC", "Europe/../UTC", "/UTC", "Europe/", "UTC UTC", "UTC\n", "a/b/c/d", ""),
               "shutdown_time": ("24:00", "2200", "22:60", "9:00", "22:00\n"),
               "apps": ("hermes,paperclip", "paperclip,paperclip", "other", "paperclip ", ""),
               "fixture_repository": ("owner/fixture-repository", "example-org/.", "example-org/..", "example-org", "/repo", "example-org/a/b",
                                      "-org/repo", "example-org/a b", "example-org/$x", "example-org/repo\n"),
               "hermes_model": ("", "-model", "a b", "a'b", 'a"b', "$HOME", "`id`", "a;b", "model\n", "m" * 129)}
        refused = [base[:1], base[:13], base[:14], base + ["--extra"], base + ["--apps", "hermes"], base[:1] + base[3:5] + base[1:3] + base[5:],
                   base[:9] + base[7:9] + base[11:], ["configure-install", *(f"{k}={v}" for k, v in zip(base[1::2], base[2::2]))],
                   ["secret", "set", "github-token"], ["secret", "set", "github-token", "--stdin"],
                   *(self.configure(**{name: value}) for name, values in bad.items() for value in values)]
        for args in refused:
            with self.subTest(refused=args), self.assertRaises(ValueError):
                runcmd.validate(["sfctl", *args])

    def test_configure_install_provider_flags(self):
        def argv(provider=None, resource=None):
            return [*self.CONFIGURE, *(["--hermes-provider", provider] if provider else []),
                    *(["--hermes-azure-resource", resource] if resource else [])]
        for args in (argv("openai"), argv("anthropic"), argv("azure-openai", "example-ai"), argv("azure-openai", "a" * 63)):
            with self.subTest(accepted=args[15:]):
                self.assertEqual(runcmd.validate(["sfctl", *args]), ([runcmd.KIT + "/sfctl", *args], 7200, "kit"))
        address = "https://example-ai.openai.azure.com"
        refused = [argv("azure-openai"), argv("anthropic", "example-ai"), argv("openai", "example-ai"), argv(None, "example-ai"),
                   *(argv(name) for name in ("azure", "azure-foundry", "Anthropic", "anthropic\n", "openai|anthropic")),
                   *(argv("azure-openai", name) for name in (address, address[8:], "Example", "-example", "example-", "example\n", "a",
                                                             "a" * 64, "example/x", "example ai")),
                   [*self.CONFIGURE, "--hermes-provider"], [*argv("azure-openai"), "--hermes-azure-resource"],
                   [*argv("anthropic"), "--hermes-provider", "anthropic"], [*argv("azure-openai", "example-ai"), "--apps", "hermes"],
                   [*self.CONFIGURE, "--hermes-azure-resource", "example-ai", "--hermes-provider", "azure-openai"],
                   [*self.CONFIGURE[:13], "--hermes-provider", "anthropic", *self.CONFIGURE[13:]],
                   [*self.CONFIGURE[:13], "--hermes-provider", "anthropic"]]
        for args in refused:
            with self.subTest(refused=args[13:]), self.assertRaises(ValueError):
                runcmd.validate(["sfctl", *args])

    def test_configure_install_only_for_this_target_and_vm(self):
        ciphertext = envelope.Ciphertext(b"age-encryption.org/v1\nfixture")
        command = runcmd.RunCommand("demo", "sf-fixture")
        base = self.CONFIGURE
        for args, options in ((base, {"protected": ciphertext}), (self.configure(target="other"), {})):
            with self.subTest(args=args, options=options), self.assertRaises(ValueError):
                command.run(["sfctl", *args], **options)
        azure.vm_show.assert_not_called()  # refused before any Azure call
        with self.assertRaises(ValueError):
            command.run(["sfctl", *self.configure(vm_id=RESOURCE + "-2")])
        self.assertEqual(self.calls(), [])
        self.assertEqual(command.run(["sfctl", *base]).exit_code, 0)
        create = self.calls()[0]
        self.assertNotIn("--protected-parameters", create)
        script = create[create.index("--script") + 1]
        self.assertTrue(script.endswith('cd "$KIT"\nexec ' + runcmd.shlex.join([runcmd.KIT + "/sfctl", *base]) + "\n"), script)

    def test_configure_install_checks_equal_the_kits(self):
        tree = ast.parse((TOOLS.parent / "kit/kit-control.py").read_text())
        for name in ("INSTALL_PROVIDER_SETTINGS", "INSTALL_SETTINGS"):
            with self.subTest(name):
                kit = next(ast.literal_eval(node.value) for node in tree.body
                           if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == name)
                ours = {flag[2:].replace("-", "_"): pattern for flag, pattern in getattr(runcmd, name).items()}
                self.assertEqual(list(kit), list(ours))
                self.assertEqual(kit, ours)
        self.assertRegex(RESOURCE, "^" + kit["vm_id"] + "$")

    def test_issue83_fetch_staged_allowlist(self):
        sha, digest = "b" * 40, "d" * 64
        versioned = "/opt/software-factory/kit-" + sha + "/hosting/paperclip-hermes/kit/sfctl"
        staged = ["fetch-staged", "--account", "examplestaging", "--name", "demo-100-1", "--sha256", digest]
        for head, expected in (("sfctl", runcmd.KIT + "/sfctl"), (runcmd.KIT + "/sfctl", runcmd.KIT + "/sfctl"), (versioned, versioned)):
            with self.subTest(head=head):
                self.assertEqual(runcmd.validate([head, *staged]), ([expected, *staged], 7200, "kit"))
                for mode, canary in (("recovery", False), ("recovery", True)):
                    with self.assertRaises(ValueError):
                        runcmd.validate([head, *staged], mode, canary=canary)
        refused = [
            staged[:1], staged[:5], staged + ["--extra"], staged + ["--sha256", digest], staged[:1] + staged[3:5] + staged[1:3] + staged[5:],
            staged[:5] + staged[5:6] + [digest.upper()], staged[:6] + [digest[:63]], staged[:6] + ["z" * 64],
            staged[:2] + ["Examplestaging"] + staged[3:], staged[:2] + ["ab"] + staged[3:], staged[:2] + ["a" * 25] + staged[3:],
            staged[:4] + ["Demo-100-1"] + staged[5:], staged[:4] + ["demo-100"] + staged[5:], staged[:4] + ["demo-x-1"] + staged[5:],
            staged[:4] + ["../demo-100-1"] + staged[5:], staged[:4] + ["demo-100-1\n"] + staged[5:],
            staged[:3] + ["--name=demo-100-1"] + staged[5:],
        ]
        for args in refused:
            for head in ("sfctl", versioned):
                with self.subTest(head=head, args=args), self.assertRaises(ValueError):
                    runcmd.validate([head, *args])
        for head in ("/opt/software-factory/kit-" + sha.upper() + "/hosting/paperclip-hermes/kit/sfctl",
                     "/opt/software-factory/kit-" + sha[:39] + "/hosting/paperclip-hermes/kit/sfctl",
                     "/opt/software-factory/kit-" + sha + "/hosting/paperclip-hermes/kit/../kit/sfctl",
                     "/opt/software-factory/current/../kit-" + sha + "/hosting/paperclip-hermes/kit/sfctl",
                     "/opt/software-factory/kit-" + sha + "/hosting/paperclip-hermes/kit/restore.sh"):
            with self.subTest(head=head), self.assertRaises(ValueError):
                runcmd.validate([head, *staged])
        for args in (["status"], ["health"], ["restore-key-ephemeral"], ["upgrade", sha, "--run-id", "run_1"], ["messaging", "off"],
                     ["join-tailnet", "--policy-receipt", "/run/policy.json"], ["set-backup-credential"]):
            with self.subTest(versioned=args[0]), self.assertRaises(ValueError):
                runcmd.validate([versioned, *args])
        ciphertext = envelope.Ciphertext(b"age-encryption.org/v1\nfixture")
        for head in ("sfctl", versioned):
            with self.subTest(unprotected=head), self.assertRaises(ValueError):
                runcmd.RunCommand("demo", "sf-fixture").run([head, *staged])
        self.assertEqual(self.calls(), [])
        kit = self.root / "kit"
        kit.mkdir()
        (kit / "sfctl").write_text('#!/bin/sh\npwd > where\nprintf "%s\\n" "$@" > args\ncat > received\n')
        (kit / "sfctl").chmod(0o755)
        for head, home in (("sfctl", runcmd.KIT), (versioned, versioned.rsplit("/", 1)[0])):
            with self.subTest(script=head):
                self.log.write_text("")
                runcmd.RunCommand("demo", "sf-fixture").run([head, *staged], protected=ciphertext)
                create = self.calls()[0]
                script = create[create.index("--script") + 1]
                self.assertTrue(script.startswith("set -eu\nKIT=" + runcmd.shlex.quote(home) + '\ncd "$KIT"\n'), script)
                self.assertTrue(script.endswith(" | base64 --decode | " + runcmd.shlex.join([head if head != "sfctl" else runcmd.KIT + "/sfctl", *staged]) + "\n"), script)
                env = dict(os.environ, **protected_parameters(create))
                result = subprocess.run(["bash", "-c", script.replace(home, str(kit))], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((kit / "received").read_bytes(), ciphertext.data)
                self.assertEqual((kit / "where").read_text().strip(), str(kit))
                self.assertEqual((kit / "args").read_text().splitlines(), staged)

    def test_host_initialized(self):
        created = "2026-11-30T10:00:00Z"
        before, after = "2026-11-29T10:00:00Z", "2026-11-30T10:01:00Z"
        backup = dict(success=True, data_backup=True, vm_id=RESOURCE, completed_at=after)
        restore = dict(operation="restore", phase="complete", completed_at=after)
        cases = [(dict(**{"last-backup": backup}), created, "backup"), ({"last-backup": dict(backup, vm_id=RESOURCE.upper())}, created, "backup"), ({"last-op": restore}, created, "restore"),
                 ({"last-backup": dict(backup, completed_at=before)}, created, None), ({"last-backup": dict(backup, vm_id=RESOURCE + "-other")}, created, None), ({"last-op": dict(restore, completed_at=before)}, created, None),
                 ({"last-op": dict(restore, phase="failed")}, created, None), ({"last-op": dict(restore, phase="running")}, created, None), ({"last-op": dict(restore, operation="backup"), "last-backup": None}, created, None),
                 ({"last-op": dict(restore, operation="backup"), "last-backup": dict(backup, completed_at=before)}, created, None), ({"last-op": dict(restore, operation="upgrade"), "last-backup": dict(backup, completed_at=before)}, created, None),
                 (None, created, None), ("not json", created, None), ({"last-backup": backup}, None, None),
                 # Until its journal completes, recovery undoes a restore that is already recorded.
                 ({"last-op": restore, "service-op": dict(operation="restore", phase="running")}, created, None),
                 ({"last-op": restore, "service-op": dict(operation="restore", phase="complete")}, created, "restore"),
                 ({"last-op": restore, "service-op": dict(operation="backup", phase="running")}, created, "restore"),
                 ({"last-op": restore, "service-op": None}, created, "restore")]
        for status, timestamp, expected in cases:
            with self.subTest(status=status, timestamp=timestamp):
                self.assertEqual(runcmd.host_initialized(status, RESOURCE, timestamp), expected)
        for output, code in (("not JSON", "0"), ("{}", "1")):
            with self.subTest(output=output), mock.patch.dict(os.environ, COMMAND_OUTPUT=output, EXIT_CODE=code):
                self.assertIsNone(runcmd.kit_status("demo"))
        with mock.patch.dict(os.environ, NO_VIEW="yes"), self.assertRaises(runcmd.RunCommandTransportError):
            runcmd.kit_status("demo")

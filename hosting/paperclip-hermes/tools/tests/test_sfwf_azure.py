"""Azure transport stubs and exhaustive instance-bound pinning decisions."""

import ast
import base64
import contextlib
import copy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import traceback
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error
import urllib.parse

from test_sfwf_stdlib import TOOLS
from test_sfwf_config import FakeAPITestCase, guid, target_config
from sfwf import azure, claims, config, context, envelope, runcmd, terraform

REAL_AGENT = runcmd.agent
RECIPIENT = "age1" + "q" * 58
OTHER = "age1" + "p" * 58
DIGEST = runcmd.contract()["agent_sha256"]
CUSTOM = base64.b64encode((TOOLS / "tests/fixtures/host-cloud-init.yaml").read_bytes()).decode()
RESOURCE = "/subscriptions/" + guid(1) + "/resourceGroups/rg-demo/providers/Microsoft.Compute/virtualMachines/demo"


def pristine():
    return dict(agent="sf-host-agent", agent_sha256=DIGEST, cloud_init="done", delivery_key="ok", current=None, checkouts=[], last=None, truncated=False)


class PinRecipientTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, SF_JOB_KIND="host", SF_TARGET="demo", SF_IDENTITIES="deploy", SF_WORKFLOW="ph-deploy.yml", GITHUB_JOB="deploy", GITHUB_RUN_ID="100", GITHUB_RUN_ATTEMPT="1")
        self.env.start()
        self.addCleanup(self.env.stop)
        self.now = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
        # Pin the wall clock to the fixture time: a real clock makes lag windows depend on the run date.
        clock = mock.patch.object(azure, "_utcnow", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.vm = dict(id=RESOURCE, vmId=guid(10), timeCreated=(self.now - timedelta(hours=2)).isoformat(), tags={})
        self.status = pristine()
        self.recipient = RECIPIENT
        self.log = []
        self.workflow_job = ("ph-deploy.yml", "deploy", "production")
        self.result = terraform.HostApplyResult(None, True, True, self.vm["vmId"], DIGEST, "fresh-render", CUSTOM, context.stamp(), installation_complete=False, kit_commit="a" * 40)
        self.events = [self.event("write")]
        self.read_events = []
        self.include_watermarks = True
        self.patches = [mock.patch.object(context, "job", side_effect=lambda: self.workflow_job),
                        mock.patch.object(config, "target", side_effect=lambda target: target_config()),
                        mock.patch.object(azure, "vm_show", side_effect=self.read_vm),
                        mock.patch.object(azure, "_write_tags", side_effect=self.write_tags),
                        mock.patch.object(runcmd, "agent", side_effect=self.agent),
                        mock.patch.object(azure, "activity_log", side_effect=self.activity),
                        mock.patch.object(runcmd, "kit_status", return_value=None),
                        mock.patch.object(runcmd, "host_initialized", wraps=runcmd.host_initialized)]
        self.mocks = [patch.start() for patch in self.patches]
        for patch in self.patches:
            self.addCleanup(patch.stop)
        self.old_logins = copy.deepcopy(azure.LOGINS)
        self.addCleanup(lambda: (azure.LOGINS.clear(), azure.LOGINS.update(self.old_logins)))
        azure.LOGINS[("demo", "deploy", "target")] = {"client_id": guid(5), "directory": "/tmp/fixture-azure"}

    def read_vm(self, target):
        self.log.append(("vm", target))
        return copy.deepcopy(self.vm)

    def write_tags(self, target, tags):
        self.log.append(("write", target, tags))
        self.vm["tags"].update(tags)

    def agent(self, target, command, *args, activity_id=None):
        if activity_id:
            self.read_events.append(self.event("runCommands/write", caller=config.client_id(target, "deploy", "target"),
                resource=RESOURCE + "/runCommands/sf-agent-" + command + "-" + activity_id, timestamp=self.now.isoformat()))
        self.log.append((command, target))
        if command == "recipient":
            return self.recipient
        return copy.deepcopy(self.status), json.dumps(self.status)

    def activity(self, *args):
        self.log.append(("activity", args))
        return self.events + (self.read_events if self.include_watermarks else [])

    def event(self, operation, *, caller=None, category="Administrative", status="Succeeded", timestamp=None, resource=None):
        return {"operationName": {"value": operation if operation.startswith("Microsoft.") else "Microsoft.Compute/virtualMachines/" + operation},
                "status": {"value": status}, "category": {"value": category}, "resourceId": resource or RESOURCE,
                "eventTimestamp": timestamp or (datetime.fromisoformat(self.vm["timeCreated"]) + timedelta(minutes=4)).isoformat(),
                "claims": {"appid": caller or guid(5)}}

    def op(self, name):
        self.workflow_job = {"first-install": ("ph-deploy.yml", "deploy", "production"), "rebuild": ("ph-restore.yml", "rebuild", "production"), "move-prepare": ("ph-move.yml", "prepare", "production")}[name]

    def resume(self):
        self.result = replace(self.result, pre_vm_id=self.vm["vmId"], plan_creates_vm=False, custom_data_source="resume-render", rendered_agent_sha256=None)

    def current(self):
        self.vm["tags"]["sf-delivery-recipient"] = RECIPIENT + ";vm=" + self.vm["vmId"]

    def pin(self):
        return azure.pin_recipient("demo", self.result, now=self.now)

    def no_write(self):
        self.assertFalse(any(call[0] == "write" for call in self.log), self.log)

    def refuses(self, outcome, reason=None, guidance=None):
        with self.assertRaises(context.WorkflowError) as failure:
            self.pin()
        self.assertEqual(failure.exception.outcome, outcome, str(failure.exception))
        if reason:
            self.assertIn(reason, failure.exception.reason)
        if guidance:
            self.assertIn(guidance, failure.exception.guidance)
        self.no_write()
        return failure.exception

    def test_b1_first_install_new_vm(self):
        self.assertEqual(self.pin()["outcome"], "pinned-new")
        self.assertEqual(self.vm["tags"]["sf-delivery-recipient"], RECIPIENT + ";vm=" + guid(10))
        self.assertEqual(self.log[-1][0], "vm")

    def test_b1_rebuild_same_resource_id_new_vmid(self):
        self.op("rebuild")
        self.result = replace(self.result, pre_vm_id=guid(11))
        self.vm["tags"]["sf-delivery-recipient"] = RECIPIENT + ";vm=" + guid(11)
        self.assertEqual(self.pin()["outcome"], "pinned-new")

    def test_b1_requires_plan_create(self):
        self.result = replace(self.result, plan_creates_vm=False)
        self.events = [self.event("write", caller=guid(99))]
        self.refuses("recipient-unproven")
        self.assertTrue(any(call[0] == "activity" for call in self.log))

    def test_b1_rejects_foreign_host_apply_stamp(self):
        for stamp in (("100", "2", "deploy"), ("100", "1", "other")):
            with self.subTest(stamp=stamp):
                self.result = replace(self.result, stamp=stamp)
                self.refuses("invalid-request")
                self.assertEqual(self.log, [])

    def test_b2_resume_first_install_after_create(self):
        self.resume()
        self.assertEqual(self.pin()["outcome"], "pinned-resume")

    def test_b2_resume_rebuild_stale_tag(self):
        self.op("rebuild")
        self.resume()
        self.vm["tags"]["sf-delivery-recipient"] = RECIPIENT + ";vm=" + guid(11)
        self.assertEqual(self.pin()["outcome"], "pinned-resume")
        self.mocks[-1].assert_not_called()
        self.mocks[-2].assert_not_called()

    def test_b2_resume_move_prepare(self):
        self.op("move-prepare")
        self.resume()
        self.assertEqual(self.pin()["outcome"], "pinned-resume")

    def test_a_kept_per_op(self):
        for op, current in (("first-install", None), ("rebuild", None), ("rebuild", "a" * 40), ("move-prepare", None)):
            with self.subTest(op=op, current=current):
                self.mocks[-2].reset_mock()
                self.log.clear()
                self.op(op)
                self.current()
                self.status["current"] = current
                self.assertEqual(self.pin()["outcome"], "kept")
                self.assertFalse(any(call[0] == "activity" for call in self.log))
                self.no_write()
                if current is None:
                    self.mocks[-2].assert_not_called()

    def test_a_refused_when_phase_finished(self):
        cases = (("first-install", True, False, None, None, "upgrade path"), ("first-install", False, True, None, None, "upgrade path"),
                 ("rebuild", False, False, "a" * 40, "backup", "no rebuild needed"), ("rebuild", False, False, "a" * 40, "restore", "no rebuild needed"),
                 ("rebuild", False, False, "b" * 40, None, "no rebuild needed"), ("move-prepare", True, False, None, None, "destination already authorized"))
        for op, approved, completed, current, initialized, guidance in cases:
            with self.subTest(op=op, approved=approved, initialized=initialized):
                self.log.clear()
                self.vm["tags"] = {}
                self.current()
                if approved:
                    self.vm["tags"]["sf-approved-sha"] = "a" * 40
                self.op(op)
                self.status["current"] = current
                self.result = replace(self.result, installation_complete=completed)
                with mock.patch.object(runcmd, "host_initialized", return_value=initialized):
                    self.refuses("refused", guidance=guidance)

    def test_a_same_instance_mismatch_never_repins(self):
        for op in ("first-install", "rebuild", "move-prepare"):
            with self.subTest(op=op):
                self.op(op)
                self.current()
                self.recipient = OTHER
                self.refuses("recipient-mismatch")

    def test_b2_refused_foreign_creator(self):
        self.resume()
        self.events = [self.event("write", caller=guid(99))]
        self.refuses("recipient-unproven")

    def test_b2_refused_foreign_write_after_create(self):
        self.resume()
        for operation in ("write", "reimage/action"):
            with self.subTest(operation=operation):
                self.events = [self.event("write"), self.event(operation, caller=guid(99), status="Failed")]
                self.refuses("recipient-unproven")
        self.events = [self.event("write"), self.event("start/action", caller=guid(99)), self.event("deallocate/action", caller=guid(99))]
        self.assertEqual(self.pin()["outcome"], "pinned-resume")

    def test_b2_run_command_callers(self):
        self.resume()
        for op, caller, operation, passes in (("first-install", 99, "runCommands/write", False), ("first-install", 99, "runCommand/action", False), ("first-install", 4, "runCommands/write", False), ("rebuild", 4, "runCommands/write", True), ("move-prepare", 4, "runCommand/action", True), ("rebuild", 6, "runCommands/write", True), ("first-install", 5, "runCommands/write", True)):
            with self.subTest(op=op, caller=caller, operation=operation):
                self.vm["tags"] = {}
                self.log.clear()
                self.op(op)
                self.events = [self.event("write"), self.event(operation, caller=guid(caller), resource=RESOURCE + "/runCommands/sf-fixture")]
                if passes:
                    self.assertEqual(self.pin()["outcome"], "pinned-resume")
                else:
                    self.refuses("recipient-unproven")

    def test_b2_background_writers_refused(self):
        self.resume()
        for operation, category in (("extensions/write", "Administrative"), ("write", "Policy"), ("Microsoft.Maintenance/configurationAssignments/write", "Administrative"), ("assessPatches/action", "Administrative")):
            with self.subTest(operation=operation):
                self.events = [self.event("write"), self.event(operation, category=category, caller=guid(99), resource=RESOURCE + "/providers/Microsoft.Maintenance/configurationAssignments/fixture")]
                error = self.refuses("recipient-unproven")
                for name in ("Policy", "Defender", "AMA", "Update Manager"):
                    self.assertIn(name, error.guidance)

    def test_activity_log_query_shape(self):
        self.resume()
        self.events = [self.event("write"), self.event("runCommands/write", caller=guid(99), resource=RESOURCE.upper() + "/runCommands/x")]
        self.refuses("recipient-unproven")
        self.events[-1]["category"]["value"] = "ServiceHealth"
        self.assertEqual(self.pin()["outcome"], "pinned-resume")
        args = next(call[1] for call in self.log if call[0] == "activity")
        self.assertEqual(args[:2], (guid(1), "rg-demo"))
        self.assertEqual(args[2], datetime.fromisoformat(self.vm["timeCreated"]) - timedelta(minutes=5))

    def test_activity_log_failure_fails_closed(self):
        self.resume()
        for failure in (context.WorkflowError("recipient-unproven", "activity-log-unavailable"), ValueError("malformed")):
            with self.subTest(failure=str(failure)), mock.patch.object(azure, "activity_log", side_effect=failure):
                self.refuses("recipient-unproven", "activity-log-unavailable")
        self.events = [{"resourceId": RESOURCE}]
        self.refuses("recipient-unproven", "activity-log-unavailable")

    def test_b2_activity_log_lag(self):
        self.resume()
        self.events = []
        for minutes, outcome in ((10, "retry-later"), (120, "recipient-unproven")):
            with self.subTest(minutes=minutes):
                self.vm["timeCreated"] = (self.now - timedelta(minutes=minutes)).isoformat()
                self.refuses(outcome)

    def test_b2_requires_this_attempts_ingestion_watermarks(self):
        self.resume()
        self.include_watermarks = False
        self.events += [self.event("runCommands/write", resource=RESOURCE + "/runCommands/sf-agent-" + command + "-old") for command in ("recipient", "status")]
        for op in ("first-install", "rebuild", "move-prepare"):
            for minutes in (10, 120):
                with self.subTest(op=op, minutes=minutes), mock.patch.object(azure.time, "sleep"):
                    self.op(op)
                    self.vm["timeCreated"] = (self.now - timedelta(minutes=minutes)).isoformat()
                    self.events[0] = self.event("write")
                    with self.assertRaises(context.WorkflowError) as failure:
                        self.pin()
                    error = failure.exception
                    self.assertEqual(error.outcome, "refused")
                    self.assertEqual(error.reason, "read-watermark-missing")
                    self.assertIn("ingestion", error.guidance)
                    self.assertIn("L-pin", error.guidance)
                    for unsafe in ("override_replace", "rebuild", "teardown", "re-run", "retry"):
                        self.assertNotIn(unsafe, error.guidance)
                    self.no_write()

    def test_b2_watermark_requery_catches_late_foreign_event(self):
        self.resume()
        reads = 0
        def activity(*args):
            nonlocal reads
            reads += 1
            if reads == 1:
                return self.events
            return self.events + self.read_events + [self.event("runCommand/action", caller=guid(99))]
        with mock.patch.object(azure, "activity_log", side_effect=activity), mock.patch.object(azure.time, "sleep"):
            self.refuses("recipient-unproven", "foreign-event")
        self.assertEqual(reads, 2)

    def test_b2_waits_for_a_late_watermark(self):
        self.resume()
        for last, foreign, outcome in ((10, None, "pinned"), (azure.WATERMARK_READS, None, "pinned"), (azure.WATERMARK_READS + 1, None, "missing"),
                                       (azure.WATERMARK_READS, 10, "foreign")):
            with self.subTest(last=last, foreign=foreign), mock.patch.object(azure.time, "sleep") as sleep:
                self.vm["tags"] = {}
                self.log.clear()
                self.read_events.clear()
                reads = 0

                def activity(*args):
                    nonlocal reads
                    reads += 1
                    return (self.events + (self.read_events if reads >= last else [])
                            + ([self.event("runCommand/action", caller=guid(99))] if reads == foreign else []))
                with mock.patch.object(azure, "activity_log", side_effect=activity):
                    if outcome == "pinned":
                        self.assertEqual(self.pin()["outcome"], "pinned-resume")
                    else:
                        self.refuses(*(("recipient-unproven", "foreign-event") if outcome == "foreign" else ("refused", "read-watermark-missing")))
                expected = foreign or min(last, azure.WATERMARK_READS)
                self.assertEqual(reads, expected)
                self.assertEqual(sleep.call_args_list, [mock.call(azure.WATERMARK_INTERVAL)] * (expected - 1))

    def test_b2_watermarks_must_be_successful_deploy_reads(self):
        self.resume()
        for variant in ("caller", "status", "operation"):
            with self.subTest(variant=variant), mock.patch.object(azure.time, "sleep"):
                self.read_events.clear()
                def activity(*args):
                    watermarks = copy.deepcopy(self.read_events)
                    for event in watermarks:
                        if variant == "caller":
                            event["claims"]["appid"] = guid(99)
                        elif variant == "status":
                            event["status"]["value"] = "Failed"
                        else:
                            event["operationName"]["value"] = "Microsoft.Compute/virtualMachines/start/action"
                    return self.events + watermarks
                with mock.patch.object(azure, "activity_log", side_effect=activity):
                    self.refuses("recipient-unproven", "foreign-event") if variant == "caller" else self.refuses("refused", "read-watermark-missing")

    def test_b2_refused_too_old(self):
        self.resume()
        self.vm["timeCreated"] = (self.now - timedelta(hours=169)).isoformat()
        for op, guidance in (("first-install", "docs/operator/teardown.md"), ("rebuild", "phase=rebuild"), ("move-prepare", "ph-teardown")):
            with self.subTest(op=op):
                self.op(op)
                self.refuses("recipient-unproven", guidance=guidance)

    def test_b2_refused_wrong_phase(self):
        self.resume()
        self.vm["tags"]["sf-approved-sha"] = "a" * 40
        for op in ("first-install", "move-prepare"):
            with self.subTest(op=op):
                self.op(op)
                self.refuses("recipient-unproven")

    def test_p_not_pristine_refuses(self):
        for b1 in (True, False):
            if not b1:
                self.resume()
            for key, value in (("current", "a" * 40), ("checkouts", ["a" * 40]), ("truncated", True), ("last", {"command": "fetch"}), ("delivery_key", "unsafe"), ("agent_sha256", "b" * 64)):
                with self.subTest(b1=b1, key=key):
                    self.status = dict(pristine(), **{key: value})
                    self.refuses("recipient-unproven")

    def test_not_ready_is_retry_later(self):
        for b1 in (True, False):
            if not b1:
                self.resume()
            for cloud, key, outcome in (("running", "ok", "retry-later"), ("unknown", "ok", "retry-later"), ("error", "ok", "agent-unavailable"), ("done", "missing", "agent-unavailable")):
                with self.subTest(b1=b1, cloud=cloud, key=key):
                    self.status = dict(pristine(), cloud_init=cloud, delivery_key=key)
                    self.refuses(outcome)

    def test_status_recipient_status_order(self):
        self.assertEqual(self.pin()["outcome"], "pinned-new")
        self.assertEqual([call[0] for call in self.log if call[0] in ("status", "recipient")], ["status", "recipient", "status"])
        self.vm["tags"] = {}
        self.log.clear()
        original = self.agent
        count = 0
        def changing(target, command, **kwargs):
            nonlocal count
            value = original(target, command, **kwargs)
            if command == "status":
                count += 1
                if count == 2:
                    return value[0], value[1] + " "
            return value
        with mock.patch.object(runcmd, "agent", side_effect=changing):
            self.refuses("retry-later")

    def test_digest_source_per_branch(self):
        self.result = replace(self.result, rendered_agent_sha256="b" * 64)
        self.refuses("recipient-unproven")
        # Agreement between plan and host is insufficient without the contract.
        self.status["agent_sha256"] = "b" * 64
        self.refuses("recipient-unproven")
        self.status = pristine()
        self.resume()
        # Receipt/plan digest fields are irrelevant to the B2 digest.
        self.result = replace(self.result, rendered_agent_sha256="c" * 64, derived_agent_sha256="d" * 64)
        self.assertEqual(self.pin()["outcome"], "pinned-resume")

    def test_bad_resume_bytes_keep_operation_guidance(self):
        self.resume()
        self.result = replace(self.result, custom_data="malformed")
        for op, guidance in (("first-install", "docs/operator/teardown.md"), ("rebuild", "phase=rebuild"), ("move-prepare", "ph-teardown")):
            with self.subTest(op=op):
                self.op(op)
                self.refuses("recipient-unproven", guidance=guidance)

    def test_tenant_twin_deploy_appid(self):
        self.resume()
        twin = target_config()
        twin["client_ids"]["target"]["deploy"] = guid(55)
        twin["subscription_resource_id"] = "/subscriptions/" + guid(56)
        azure.LOGINS[("demo", "deploy", "target")]["client_id"] = guid(55)
        with mock.patch.object(config, "target", return_value=twin):
            self.events = [self.event("write", caller=guid(5))]
            self.refuses("recipient-unproven")
            self.events = [self.event("write", caller=guid(55))]
            self.assertEqual(self.pin()["outcome"], "pinned-resume")
            self.assertTrue(any(call[0] == "activity" and call[1][0] == guid(56) for call in self.log))

    def test_op_derived_from_job_context(self):
        for job in (("ph-restore.yml", "restore", "restore"), ("ph-move.yml", "restore", "restore"), ("ph-move.yml", "authorize", "production"), ("ph-deploy.yml", "host", "production"), ("ph-deploy.yml", "deploy", "ops")):
            with self.subTest(job=job):
                self.workflow_job = job
                self.refuses("invalid-request")
                self.assertEqual(self.log, [])

    def test_no_sfctl_before_fetch(self):
        for op in ("first-install", "rebuild", "move-prepare"):
            for branch in ("A", "B1", "B2"):
                with self.subTest(op=op, branch=branch):
                    self.log.clear()
                    self.mocks[-2].reset_mock()
                    self.mocks[-1].reset_mock()
                    self.op(op)
                    self.vm["tags"] = {}
                    self.status = pristine()
                    self.result = replace(self.result, pre_vm_id=None, plan_creates_vm=True, rendered_agent_sha256=DIGEST)
                    if branch == "A":
                        self.current()
                    elif branch == "B2":
                        self.resume()
                    self.pin()
                    self.mocks[-2].assert_not_called()
                    self.mocks[-1].assert_not_called()

    def test_agent_unavailable_no_write(self):
        # Exercise the real agent's exit and stdout checks through pin_recipient.
        real_agent = REAL_AGENT
        for code, stdout in ((3, ""), (127, ""), (1, ""), (8, ""), (0, "garbage"), (0, RECIPIENT + "\nextra")):
            with self.subTest(code=code, stdout=stdout):
                self.log.clear()
                def run(command, argv):
                    if argv[1] == "status":
                        return runcmd.CommandResult(0, json.dumps(self.status), "")
                    return runcmd.CommandResult(code, stdout, "")
                with mock.patch.object(runcmd, "agent", real_agent), mock.patch.object(runcmd.RunCommand, "run", autospec=True, side_effect=run):
                    self.refuses("agent-unavailable")

    def test_vmid_not_apply_output_refuses(self):
        self.result = replace(self.result, apply_vm_id=guid(99))
        self.refuses("invalid-state")

    def test_missing_timecreated_refuses(self):
        del self.vm["timeCreated"]
        self.refuses("invalid-state")

    def test_deploy_login_config_mismatch_refuses(self):
        self.resume()
        azure.LOGINS[("demo", "deploy", "target")]["client_id"] = guid(99)
        self.refuses("invalid-state", "deploy login/config mismatch")

    def test_unparseable_tag_is_stale(self):
        self.resume()
        self.events = [self.event("write", caller=guid(99))]
        for tag in (RECIPIENT, "garbage"):
            with self.subTest(tag=tag):
                self.vm["tags"]["sf-delivery-recipient"] = tag
                self.refuses("recipient-unproven")

    def test_readback_mismatch_refuses(self):
        def write(target, tags):
            self.vm["tags"]["sf-delivery-recipient"] = "garbage"
        with mock.patch.object(azure, "_write_tags", side_effect=write), self.assertRaisesRegex(context.WorkflowError, "readback mismatch"):
            self.pin()

    def test_concurrent_pin_prewrite_current_equal_kept(self):
        reads = 0
        original = self.read_vm
        def read(target):
            nonlocal reads
            reads += 1
            if reads == 2:
                self.current()
            return original(target)
        with mock.patch.object(azure, "vm_show", side_effect=read):
            self.assertEqual(self.pin()["outcome"], "kept")
        self.no_write()

    def test_concurrent_pin_readback_current_equal_kept(self):
        def write(target, tags):
            self.write_tags(target, tags)
            # Same binding, different bytes: normalization must return through A.
            self.vm["tags"]["sf-delivery-recipient"] = RECIPIENT + ";vm=" + self.vm["vmId"].upper()
        # Ensure the generated GUID includes hex letters so upper() changes bytes.
        self.vm["vmId"] = guid(171)
        self.result = replace(self.result, apply_vm_id=self.vm["vmId"])
        with mock.patch.object(azure, "_write_tags", side_effect=write):
            self.assertEqual(self.pin()["outcome"], "kept")
        self.assertEqual(len([call for call in self.log if call[0] == "write"]), 1)
        self.assertEqual([call[0] for call in self.log].count("recipient"), 2)

    def test_concurrent_writer_reentries_bounded_with_fresh_watermarks(self):
        self.resume()
        for site in ("prewrite", "readback"):
            for races in (2, 3):
                with self.subTest(site=site, races=races):
                    self.log.clear()
                    self.read_events.clear()
                    reads = 0
                    per_attempt = 2 if site == "prewrite" else 3
                    def read(target):
                        nonlocal reads
                        if site == "prewrite" and races == 2 and reads == 6:
                            reads += 1
                            return self.read_vm(target)
                        attempt, phase = divmod(reads, per_attempt)
                        reads += 1
                        if attempt >= 3:
                            raise AssertionError("writer exceeded two pin re-entries")
                        if phase == 0:
                            self.vm["tags"].clear()
                        if attempt < races and phase == per_attempt - 1:
                            self.vm["tags"]["sf-delivery-recipient"] = OTHER + ";vm=" + self.vm["vmId"]
                        return self.read_vm(target)
                    with mock.patch.object(azure, "vm_show", side_effect=read):
                        if races == 2:
                            self.assertEqual(self.pin()["outcome"], "pinned-resume")
                        else:
                            with self.assertRaises(context.WorkflowError) as failure:
                                self.pin()
                            self.assertEqual(failure.exception.outcome, "recipient-unproven")
                    self.assertEqual(reads, 3 * per_attempt + (site == "prewrite" and races == 2))
                    resources = [event["resourceId"] for event in self.read_events]
                    self.assertEqual(len(resources), 6)
                    self.assertEqual(len(set(resources)), 6)
                    self.assertEqual(sum(call[0] == "activity" for call in self.log), 3)

    def test_provenance_documents_administrative_write_categories(self):
        import inspect
        source = inspect.getsource(azure.provenance)
        self.assertIn("https://learn.microsoft.com/en-us/azure/azure-monitor/essentials/activity-log-schema", source)
        self.assertIn("Tag, extension and run-command writes are all Administrative", source)

    def test_branch_a_reads_no_activity_log(self):
        self.current()
        self.pin()
        self.mocks[5].assert_not_called()

    def test_agent_digest_extraction(self):
        self.assertEqual(azure.agent_digest(CUSTOM), DIGEST)
        text = base64.b64decode(CUSTOM).decode()
        line = "  - path: /usr/local/sbin/sf-host-agent"
        bad = [text.replace(line, "  - path: /other"), text + "\n" + line, text.replace("    encoding: gz+b64", "    encoding: b64"), text.replace("    content: ", '    content: "', 1), text.replace("    content: ", "    content: \n      ", 1), text.replace("\n", "\r\n")]
        content_line = next(value for value in text.splitlines() if value.startswith("    content: "))
        bad += [text.replace(content_line, "    content: @@@@"), text.replace(content_line, "    content: " + base64.b64encode(b"not gzip").decode())]
        for value in bad:
            with self.subTest(value=value[:60]), self.assertRaises(context.WorkflowError):
                azure.agent_digest(base64.b64encode(value.encode()))
        with self.assertRaises(context.WorkflowError):
            azure.agent_digest("@@@@")


class AzureBaseTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(os.environ, SF_TARGET="demo", SF_JOB_KIND="host", SF_IDENTITIES="deploy ops", SF_WORKFLOW="ph-deploy.yml", GITHUB_RUN_ID="100", GITHUB_RUN_ATTEMPT="1", GITHUB_JOB="deploy")
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(config, "target", return_value=target_config())
        patch.start()
        self.addCleanup(patch.stop)
        self.old = copy.deepcopy(azure.LOGINS)
        self.addCleanup(lambda: (azure.LOGINS.clear(), azure.LOGINS.update(self.old)))

    def test_login_config_dirs_and_identity_refusal(self):
        with mock.patch.object(config, "instance", return_value={"vault_subscription_id": guid(1), "vault_tenant_id": guid(2)}), mock.patch.object(context, "trusted", return_value="a" * 40), mock.patch.object(claims, "request_token", return_value="fixture"), mock.patch.object(azure.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"", b"")):
            directories = [azure.login(identity, side) for identity, side in (("deploy", "target"), ("ops", "target"), ("deploy", "vault"))]
            self.assertEqual(len(set(directories)), 3)
            for call in azure.subprocess.run.call_args_list:
                argv = call.args[0]
                self.assertNotIn("fixture", argv)  # the assertion goes to stdin, never to the process list
                self.assertEqual(argv[argv.index("--federated-token") + 1], "@-")
                self.assertEqual(call.kwargs["input"], b"fixture")
            with self.assertRaises(context.WorkflowError):
                azure.login("mint", "vault")

    def test_a_cli_timeout_is_a_named_refusal_and_a_vm_start_gets_15_minutes(self):
        def run(argv, timeout, **kwargs):
            raise subprocess.TimeoutExpired(argv, timeout)
        with mock.patch.object(azure, "_login_entry", return_value={"directory": "/nonexistent"}), \
                mock.patch.object(azure, "vm_show", return_value={"id": RESOURCE}), mock.patch.object(azure.subprocess, "run", side_effect=run) as calls, \
                mock.patch.object(config, "status_on_main", return_value="active") as status:
            for call, seconds in ((azure.start, 900), (azure.deallocate, 120), (lambda t: azure.set_size(t, "Standard_B4as_v2"), 600)):
                with self.subTest(seconds), self.assertRaisesRegex(context.WorkflowError, "^azure-error: CLI request timed out$"):
                    call("demo")
                self.assertEqual(calls.call_args.kwargs["timeout"], seconds)
            calls.reset_mock()
            status.return_value = "fenced"
            with self.assertRaisesRegex(context.WorkflowError, "target-fenced"):
                azure.start("demo")
            calls.assert_not_called()

    def test_login_session_survives_cli_process(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "env"
            with mock.patch.dict(os.environ, RUNNER_TEMP=directory, GITHUB_ENV=str(output)), mock.patch.object(context, "trusted"), mock.patch.object(claims, "request_token", return_value="fixture"), mock.patch.object(azure.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"", b"")):
                session = azure.login("deploy", "target")
            variables = dict(line.split("=", 1) for line in output.read_text().splitlines())
            azure.LOGINS.clear()
            with mock.patch.dict(os.environ, variables):
                self.assertEqual(azure._login_entry("demo", "deploy")["directory"], session)

    @contextlib.contextmanager
    def sign_in(self, directory):
        """The Azure CLI after `az login --federated-token`, and GitHub's token endpoint, on one clock.

        As the CLI's identity.py does it: the login takes a token for Azure Resource Manager and stores the assertion. Any
        scope without a live token in this directory sends the stored assertion again, and Entra ID refuses it after 300
        seconds. A token lives 60 minutes at least.
        """
        cli = SimpleNamespace(now=1000000, refuse=False, issued=0, sessions={}, logins=[], used=[])

        def assertion():
            cli.issued += 1
            return "header.%d.signature-%d" % (cli.now, cli.issued)

        def run(argv, env, input=None, **kwargs):
            session = env["AZURE_CONFIG_DIR"]
            if argv[1] == "login":
                self.assertNotIn("signature", " ".join(argv))
                cli.logins.append((session, argv[argv.index("--username") + 1], argv[argv.index("--tenant") + 1]))
                if cli.refuse:
                    return subprocess.CompletedProcess(argv, 1, b"", b"AADSTS700024 " + input)
                cli.sessions[session] = {"assertion": int(input.split(b".")[1]), "arm": cli.now + 3600}
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            held, scope = cli.sessions[session], argv[1]
            if held.get(scope, 0) <= cli.now:
                if cli.now - held["assertion"] > 300:
                    return subprocess.CompletedProcess(argv, 1, b"", b"AADSTS700024: Client assertion is not within its valid time range")
                held[scope] = cli.now + 3600
            cli.used.append((scope, session, held[scope] - cli.now))
            return subprocess.CompletedProcess(argv, 0, b"{}", b"")

        with mock.patch.dict(os.environ, RUNNER_TEMP=directory, GITHUB_ENV=str(Path(directory) / "env")), mock.patch.object(context, "trusted"), \
                mock.patch.object(claims, "request_token", side_effect=assertion), mock.patch.object(azure.subprocess, "run", side_effect=run), \
                mock.patch.object(azure.time, "time", side_effect=lambda: cli.now), \
                mock.patch.object(config, "instance", return_value={"vault_subscription_id": guid(1), "vault_tenant_id": guid(2)}):
            yield cli

    def test_every_scope_gets_a_token_at_any_time_of_the_longest_job(self):
        with tempfile.TemporaryDirectory() as directory, self.sign_in(directory) as cli, contextlib.redirect_stdout(io.StringIO()) as output:
            azure.login("ops", "target")
            azure.login("ops", "vault")
            first = list(cli.logins)
            cli.now += azure.SESSION_SECONDS - 1
            azure.az("arm", target="demo", identity="ops")
            self.assertEqual(cli.logins, first)  # a young session is not signed in again
            for minutes in (6, 1, 100, 3, 220):  # 330 minutes in all
                cli.now += minutes * 60
                for scope, side in (("arm", "target"), ("costs", "target"), ("arm", "vault"), ("storage", "vault")):
                    with self.subTest(minutes=minutes, scope=scope, side=side):
                        azure.az(scope, target="demo", identity="ops", side=side)
                        self.assertGreaterEqual(cli.used[-1][2], 3600 - azure.SESSION_SECONDS)
            # The same identity on the same side each time, in a private directory of its own.
            self.assertEqual({login[1:] for login in cli.logins}, {login[1:] for login in first})
            self.assertEqual(len({login[0] for login in cli.logins}), len(cli.logins))
            for session in cli.sessions:
                self.assertEqual(stat.S_IMODE(os.stat(session).st_mode), 0o700)
                self.assertNotIn("signature", (Path(session) / azure.SESSION).read_text())
        self.assertEqual(output.getvalue(), "")

    def test_a_later_cli_process_renews_the_session_and_still_checks_its_client(self):
        with tempfile.TemporaryDirectory() as directory, self.sign_in(directory) as cli:
            azure.login("ops", "target")
            variables = dict(line.split("=", 1) for line in (Path(directory) / "env").read_text().splitlines())
            azure.LOGINS.clear()
            cli.now += 3600
            with mock.patch.dict(os.environ, variables):
                for scope in ("arm", "costs"):
                    azure.az(scope, target="demo", identity="ops")
                self.assertEqual(len(cli.logins), 2)
                with mock.patch.object(config, "client_id", return_value=guid(9)), self.assertRaises(context.WorkflowError):
                    azure.az("arm", target="demo", identity="ops")

    def test_a_refused_renewal_keeps_the_session_and_its_secret(self):
        with tempfile.TemporaryDirectory() as directory, self.sign_in(directory) as cli, contextlib.redirect_stdout(io.StringIO()) as output:
            session = azure.login("ops", "target")
            cli.now, cli.refuse = cli.now + 1800, True
            azure.az("arm", target="demo", identity="ops")
            self.assertEqual(cli.used[-1][1], session)
            with self.assertRaises(context.WorkflowError) as caught:
                azure.az("storage", target="demo", identity="ops")
        self.assertIn("not renewed", output.getvalue())
        self.assertNotIn("signature", output.getvalue() + str(caught.exception))

    def test_a_cancelled_step_does_not_sign_in_again(self):
        with tempfile.TemporaryDirectory() as directory, self.sign_in(directory) as cli:
            azure.login("ops", "target")
            cli.now += 1800
            try:
                raise SystemExit(143)
            except SystemExit:
                azure.az("arm", target="demo", identity="ops")
            self.assertEqual(len(cli.logins), 1)

    def test_delegation_probe_403(self):
        with mock.patch.dict(os.environ, SF_RECEIPT_ACCOUNT="exampleaccount"), mock.patch.object(azure, "_login_entry", return_value={}), mock.patch.object(azure, "az", return_value={"accessToken": "fixture"}) as az, mock.patch.object(azure.urllib.request, "urlopen", side_effect=urllib.error.HTTPError("fixture", 403, "denied", {}, None)) as urlopen:
            self.assertEqual(azure.delegation_key_probe(), "denied")
            probe = az.call_args, urlopen.call_args.args[0]
            now = datetime.now(timezone.utc)
            # The result speaks for the signer only when both ask for the key in the same form.
            with self.assertRaises(context.WorkflowError):
                azure._sign_delegation_sas("demo", "exampleaccount", "backups", None, "cw", now + timedelta(hours=1), now=now, identity="deploy")
            signer = az.call_args, urlopen.call_args.args[0]
        self.assertEqual(probe[0].args, signer[0].args)
        self.assertEqual(probe[1].full_url, signer[1].full_url)
        self.assertEqual(probe[1].get_header("X-ms-version"), signer[1].get_header("X-ms-version"))
        form = [re.sub(r"[0-9]", "0", request.data.decode()) for _, request in (probe, signer)]
        self.assertEqual(form[0], form[1])

    def test_blob_list_asks_for_every_blob(self):
        # Without --num-results the CLI returns at most 5000 blobs, with exit code 0.
        with mock.patch.object(azure, "_login_entry", return_value={"directory": "fixture"}) as login, mock.patch.object(azure.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, '[{"name": "receipts/demo/a.json"}]', "")) as run:
            self.assertEqual(azure.blob_list("demo", "exampleaccount", "backups", "receipts/demo/", identity="ops"), [{"name": "receipts/demo/a.json"}])
        self.assertEqual(run.call_args.args[0], ["az", "storage", "blob", "list", "--account-name", "exampleaccount", "--container-name", "backups",
                                                 "--prefix", "receipts/demo/", "--num-results", "*", "--auth-mode", "login", "--output", "json", "--only-show-errors"])
        login.assert_called_once_with("demo", "ops", "vault")

    def test_tag_allowlist_and_target_guard(self):
        for workflow, tags in (("ph-restore.yml", {"sf-approved-sha": "a" * 40}), ("ph-deploy.yml", {"sf-delivery-recipient": RECIPIENT})):
            with self.subTest(workflow=workflow), mock.patch.object(context, "job", return_value=(workflow, "host", "production")), mock.patch.object(azure, "az") as run, self.assertRaises(context.WorkflowError):
                azure.set_protocol_tags("demo", tags)
            run.assert_not_called()
        with mock.patch.object(azure, "az") as run, self.assertRaises(context.WorkflowError):
            azure.vm_show("other")
        run.assert_not_called()

    def test_expires_is_written_only_by_the_approved_deployment(self):
        now = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
        for job in (("ph-ops.yml", "ops", "ops"), ("ph-power.yml", "power", "ops"), ("ph-power.yml", "power", "production"),
                    ("ph-plan.yml", "plan", "plan"), ("ph-deploy.yml", "resolve", "plan"), ("ph-deploy.yml", "deploy", "ops"),
                    ("ph-rotate-age.yml", "rotate", "production"), ("ph-move.yml", "authorize", "production"),
                    ("ph-restore.yml", "rebuild", "production"), ("ph-teardown.yml", "host", "production"),
                    ("ph-selftest.yml", "host", "production")):
            with self.subTest(job=job), mock.patch.object(context, "job", return_value=job), \
                    mock.patch.object(azure, "_write_tags") as write, self.assertRaises(context.WorkflowError):
                azure.set_expires("demo", now=now)
            write.assert_not_called()
        with mock.patch.object(context, "job", return_value=("ph-deploy.yml", "deploy", "production")):
            with mock.patch.object(azure, "_write_tags") as write:
                self.assertEqual(azure.set_expires("demo", now=now), "2026-12-30T12:00:00+00:00")
                write.assert_called_once_with("demo", {"expires": "2026-12-30T12:00:00+00:00"})
            with mock.patch.object(azure, "az") as run, self.assertRaises(context.WorkflowError):
                azure.set_protocol_tags("demo", {"expires": "2099-01-01T00:00:00+00:00"})  # no caller picks a date
            run.assert_not_called()
        self.assertIn("expires", azure.PROTOCOL)
        self.assertIn("sf-public-ip", azure.PROTOCOL)  # else the next plan removes the tag

    def test_the_tags_of_the_tools_are_found_in_any_spelling(self):
        tags = {"Expires": "date", "SF-Approved-Sha": "sha", "owner": "me"}
        self.assertEqual(azure.live_tags(tags), {"Expires": "date", "SF-Approved-Sha": "sha"})
        self.assertEqual(azure.expires(tags), "date")
        self.assertIsNone(azure.expires({"owner": "me"}))
        self.assertIsNone(azure.expires({"Expires": "date", "expires": "date"}))

    def test_the_size_of_the_vm_is_read_and_written_alone(self):
        vm = dict(id=RESOURCE, location="uksouth", tags={}, vmId=guid(10), timeCreated="2026-11-30T10:00:00Z",
                  hardwareProfile={"vmSize": "Standard_B2as_v2"})
        with mock.patch.object(azure, "az", return_value=[vm]) as run:
            self.assertEqual(azure.vm_show("demo")["vm_size"], "Standard_B2as_v2")
            self.assertEqual(run.call_count, 1)
            for bad in (None, {}, {"vmSize": None}, {"vmSize": "a b"}, {"vmSize": 4}):
                run.return_value = [dict(vm, hardwareProfile=bad)]
                self.assertNotIn("vm_size", azure.vm_show("demo"))
        with mock.patch.object(azure, "vm_show", return_value={"id": RESOURCE}), mock.patch.object(azure, "az") as run:
            azure.set_size("demo", "Standard_B4as_v2")
            self.assertEqual(run.call_args.args, ("resource", "patch", "--ids", RESOURCE, "--api-version", "2024-07-01",
                                                  "--properties", '{"hardwareProfile": {"vmSize": "Standard_B4as_v2"}}'))
            run.return_value = [{"name": "Standard_B2as_v2"}, {"name": "Standard_D4as_v5"}]
            self.assertEqual(azure.resize_options("demo"), {"Standard_B2as_v2", "Standard_D4as_v5"})
            for bad in (None, {}, [{}], ["Standard_B2as_v2"]):
                run.return_value = bad
                with self.assertRaises(context.WorkflowError):
                    azure.resize_options("demo")
            with self.assertRaises(context.WorkflowError):
                azure.set_size("demo", "a b")

    def test_vm_show_zero_one_two_and_required_fields(self):
        vm = dict(id=RESOURCE, location="uksouth", properties={"vmId": guid(10).upper(), "timeCreated": "2026-11-30T10:00:00Z"}, tags={})
        with mock.patch.object(azure, "az", return_value=[]) as run:
            self.assertIsNone(azure.vm_show("demo"))
            run.return_value = [vm]
            self.assertEqual(azure.vm_show("demo")["vmId"], guid(10))
            self.assertEqual(azure.vm_show("demo")["location"], "uksouth")
            for values in ([vm, vm], [dict(vm, location=None)], [dict(vm, location="--debug")], [dict(vm, properties={"vmId": guid(10)})], [dict(vm, properties={"timeCreated": "2026-11-30T10:00:00Z"})]):
                with self.subTest(values=values), self.assertRaises(context.WorkflowError):
                    run.return_value = values
                    azure.vm_show("demo")

    # The fake key service: the signed fields of a user delegation key, by element name.
    DELEGATION_KEY = {"SignedOid": guid(7), "SignedTid": guid(2), "SignedStart": None, "SignedExpiry": None, "SignedService": "b",
                      "SignedVersion": "2023-11-03", "Value": base64.b64encode(bytes(range(32))).decode()}
    SAS_NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)

    @contextlib.contextmanager
    def delegation(self, answer=None, **changes):
        """Yield the recorded az calls and key requests; the service echoes the requested times unless changed."""
        requests = []

        def urlopen(request, timeout=None):
            requests.append(request)
            if isinstance(answer, Exception):
                raise answer
            times = dict(zip(("SignedStart", "SignedExpiry"), re.findall(r">([^<>]+Z)<", request.data.decode())))
            fields = {**self.DELEGATION_KEY, **times, **changes}
            return io.BytesIO(answer if answer is not None else ('<?xml version="1.0" encoding="utf-8"?><UserDelegationKey>' + "".join(
                "<%s>%s</%s>" % (name, value, name) for name, value in fields.items() if value is not None) + "</UserDelegationKey>").encode())

        with mock.patch.object(azure, "az", return_value={"accessToken": "fixture-token"}) as run, \
                mock.patch.object(azure.urllib.request, "urlopen", side_effect=urlopen):
            yield run, requests

    def test_sas_exact_permission_allowlist_includes_kit_cw(self):
        now = self.SAS_NOW
        for permissions in ("cw", "acw", "r", "rl"):
            with self.subTest(permissions=permissions), self.delegation() as (run, requests):
                sas = azure.user_delegation_sas("demo", "exampleaccount", "backups", expires=now + timedelta(days=7), now=now,
                                                permissions=permissions, identity="ops")
                query = urllib.parse.parse_qs(sas, strict_parsing=True)
                self.assertEqual((query["sp"], query["sr"], query["spr"]), ([permissions], ["c"], ["https"]))
                run.assert_called_once_with("account", "get-access-token", "--scope", "https://storage.azure.com/.default",
                                            target="demo", identity="ops", side="vault")
                self.assertEqual(len(requests), 1)
                self.assertEqual(requests[0].full_url, "https://exampleaccount.blob.core.windows.net/?restype=service&comp=userdelegationkey")
                self.assertEqual(requests[0].get_method(), "POST")
                self.assertEqual(requests[0].headers["X-ms-version"], "2023-11-03")
        for permissions in ("", "w", "c", "wc", "rcw", "acwr", "cwl", "CW", "cw ", None):
            with self.subTest(permissions=permissions), self.delegation() as (run, requests):
                with self.assertRaises(ValueError):
                    azure.user_delegation_sas("demo", "exampleaccount", "backups", expires=now + timedelta(days=1),
                                              now=now, permissions=permissions)
                run.assert_not_called()
                self.assertEqual(requests, [])

    def test_sas_expiry_has_seconds(self):
        now = datetime(2026, 11, 30, 10, tzinfo=timezone.utc)
        expires = datetime(2026, 12, 1, 14, 35, 49, 700, tzinfo=timezone(timedelta(hours=2)))
        with self.delegation() as (_, requests):
            sas = azure.user_delegation_sas("demo", "exampleaccount", "backups", expires=expires, now=now)
        self.assertEqual(urllib.parse.parse_qs(sas)["se"], ["2026-12-01T12:35:49Z"])
        self.assertEqual(azure.sas_expiry(sas), datetime(2026, 12, 1, 12, 35, 49, tzinfo=timezone.utc))
        with self.delegation():
            longest = azure.user_delegation_sas("demo", "exampleaccount", "backups", expires=now + timedelta(days=7), now=now)
        self.assertEqual(azure.sas_expiry(longest), now + timedelta(days=7) - timedelta(minutes=5))
        self.assertEqual(requests[0].data, b"<KeyInfo><Start>2026-11-30T09:55:00Z</Start><Expiry>2026-12-01T12:35:49Z</Expiry></KeyInfo>")
        with mock.patch.object(azure, "_write_tags") as write:
            azure.set_maintenance("demo", now + timedelta(hours=1), now=now)
        self.assertEqual(write.call_args.args[1]["sf-maintenance-until"], "2026-11-30T11:00:00+00:00")

    def test_sas_and_maintenance_caps(self):
        now = self.SAS_NOW
        with self.delegation() as (run, requests), self.assertRaises(ValueError):
            azure.user_delegation_sas("demo", "exampleaccount", "backups", expires=now + timedelta(days=8), now=now)
        run.assert_not_called()
        self.assertEqual(requests, [])
        with self.assertRaises(ValueError):
            azure.set_maintenance("demo", now + timedelta(hours=3), now=now)

    def test_blob_read_sas_is_one_staging_blob_read_only(self):
        # Issue 83 P-S: a read SAS for exactly one restore-staging blob, at most 1 h.
        now = self.SAS_NOW
        with self.delegation() as (run, _):
            sas = azure.blob_read_sas("demo", "examplestaging", "restore/demo-100-1", expires=now + timedelta(hours=1),
                                      now=now, identity="restore")
        query = urllib.parse.parse_qs(sas, strict_parsing=True)
        self.assertEqual((query["sp"], query["sr"], query["se"]), (["r"], ["b"], ["2026-11-30T13:00:00Z"]))
        self.assertEqual(run.call_args.kwargs, {"target": "demo", "identity": "restore", "side": "vault"})
        refused = {
            "over 1 h": ("examplestaging", "restore/demo-100-1", now + timedelta(hours=1, seconds=1)),
            "past": ("examplestaging", "restore/demo-100-1", now),
            "account": ("Examplestaging", "restore/demo-100-1", now + timedelta(hours=1)),
            "short account": ("ab", "restore/demo-100-1", now + timedelta(hours=1)),
            "other prefix": ("examplestaging", "backups/demo-100-1", now + timedelta(hours=1)),
            "no prefix": ("examplestaging", "demo-100-1", now + timedelta(hours=1)),
            "container scope": ("examplestaging", "", now + timedelta(hours=1)),
            "wildcard": ("examplestaging", "restore/*", now + timedelta(hours=1)),
            "uppercase name": ("examplestaging", "restore/Demo-100-1", now + timedelta(hours=1)),
            "nested": ("examplestaging", "restore/demo-100-1/x", now + timedelta(hours=1)),
            "traversal": ("examplestaging", "restore/../demo-100-1", now + timedelta(hours=1)),
            "not a string": ("examplestaging", None, now + timedelta(hours=1)),
        }
        for case, (account, blob, expires) in refused.items():
            with self.subTest(case=case), self.delegation() as (run, requests), self.assertRaises(ValueError):
                azure.blob_read_sas("demo", account, blob, expires=expires, now=now, identity="restore")
            run.assert_not_called()
            self.assertEqual(requests, [])

    def test_sas_signature_vectors(self):
        # Computed with azure-storage-blob 12.19.1 from the same fields and key.
        now = self.SAS_NOW
        with self.delegation():
            container = azure.user_delegation_sas("demo", "exampleaccount", "backups", expires=now + timedelta(days=7), now=now,
                                                  permissions="cw", identity="mint")
            blob = azure.blob_read_sas("demo", "examplestaging", "restore/demo-100-1", expires=now + timedelta(hours=1), now=now,
                                       identity="restore")
        for name, sas, end, signature in (
                ("container", container, "2026-12-07T11:55:00Z", "s3nLuPyZHkJN1FF6ikUVI6iqjgVx2P9CowR/XrxI1+A="),
                ("blob", blob, "2026-11-30T13:00:00Z", "vQQflOu5ne9X0VmqtBj5VRS9LdnYnDBxSGmzo/ql7+Y=")):
            with self.subTest(name=name):
                query = dict(urllib.parse.parse_qsl(sas, strict_parsing=True))
                self.assertEqual(query, dict(sv="2023-11-03", sr=name[0], sp="cw" if name == "container" else "r", se=end, spr="https",
                                             skoid=guid(7), sktid=guid(2), skt="2026-11-30T11:55:00Z", ske=end, sks="b",
                                             skv="2023-11-03", sig=signature))

    def test_the_kit_accepts_both_signed_urls(self):
        spec = importlib.util.spec_from_file_location("sas_kit_recovery", TOOLS.parent / "kit/backup-restore.py")
        kit = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "dont_write_bytecode", True):
            spec.loader.exec_module(kit)
        now = self.SAS_NOW + timedelta(microseconds=5)
        with self.delegation(Value=base64.b64encode(os.urandom(32)).decode()):
            container = "https://exampleaccount.blob.core.windows.net/backups?" + azure.user_delegation_sas(
                "demo", "exampleaccount", "backups", expires=now + timedelta(days=7), now=now, permissions="cw", identity="mint")
            blob = "https://examplestaging.blob.core.windows.net/restore-staging/restore/demo-100-1?" + azure.blob_read_sas(
                "demo", "examplestaging", "restore/demo-100-1", expires=now + timedelta(hours=1), now=now, identity="restore")
        for minutes in (-4, 0, 4):  # the host's clock against the runner's
            with self.subTest(minutes=minutes), mock.patch.object(kit, "_utcnow", return_value=now + timedelta(minutes=minutes)):
                self.assertEqual(kit.sas_url(container).geturl(), container)
                self.assertEqual(kit.read_sas_url(blob, "examplestaging", "demo-100-1"), blob)

    def test_sas_key_failures_name_no_token_key_or_signature(self):
        cases = {"denied": dict(answer=urllib.error.HTTPError("fixture", 403, "denied", {}, None)),
                 "unreachable": dict(answer=urllib.error.URLError("fixture")),
                 "malformed": dict(answer=b"<UserDelegationKey>"), "empty": dict(answer=b""),
                 "service": dict(SignedService="f"), "version": dict(SignedVersion="2099-01-01"), "key": dict(Value="not base64"),
                 **{"no " + name: {name: None} for name in self.DELEGATION_KEY}}
        for case, change in cases.items():
            with self.subTest(case=case), self.delegation(**change) as (run, requests), self.assertNoLogs(level="DEBUG"), \
                    self.assertRaises(context.WorkflowError) as error:
                azure.user_delegation_sas("demo", "exampleaccount", "backups", expires=self.SAS_NOW + timedelta(days=1), now=self.SAS_NOW)
            self.assertEqual(error.exception.outcome, "azure-error")
            shown = "".join(traceback.format_exception(error.exception)) + repr(run.call_args_list) + requests[0].full_url
            for secret in ("fixture-token", self.DELEGATION_KEY["Value"], "sig="):
                self.assertNotIn(secret, shown)


class ClearRecoveryTagsTests(unittest.TestCase):
    """Issue 83 P-L: the writer-checked recovery-tag remover over a stubbed Azure CLI."""

    APPROVED, RECOVERY, OTHER_SHA = "a" * 40, "b" * 40, "c" * 40
    UNTIL = "2026-12-01T12:00:00+00:00"

    def setUp(self):
        patch = mock.patch.dict(os.environ, SF_TARGET="demo", SF_JOB_KIND="host", SF_IDENTITIES="deploy", SF_WORKFLOW="ph-deploy.yml",
                                GITHUB_RUN_ID="100", GITHUB_RUN_ATTEMPT="1", GITHUB_JOB="deploy")
        patch.start()
        self.addCleanup(patch.stop)
        self.workflow_job = ("ph-deploy.yml", "deploy", "production")
        self.reset()
        for patch in (mock.patch.object(config, "target", return_value=target_config()),
                      mock.patch.object(context, "job", side_effect=lambda: self.workflow_job),
                      mock.patch.object(azure, "az", side_effect=self.az)):
            patch.start()
            self.addCleanup(patch.stop)
        self.old = copy.deepcopy(azure.LOGINS)
        self.addCleanup(lambda: (azure.LOGINS.clear(), azure.LOGINS.update(self.old)))
        azure.LOGINS[("demo", "deploy", "target")] = {"client_id": guid(5), "directory": "/tmp/fixture-azure"}

    def reset(self):
        self.vms = [dict(id=RESOURCE, location="uksouth", properties={"vmId": guid(10), "timeCreated": "2026-11-30T10:00:00Z"},
                         tags={"sf-approved-sha": self.APPROVED, "sf-recovery-sha": self.RECOVERY,
                               "sf-recovery-until": self.UNTIL, "sf-delivery-recipient": RECIPIENT + ";vm=" + guid(10)})]
        self.calls = []
        self.on_delete = None

    def az(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if args[:2] == ("vm", "list"):
            return copy.deepcopy(self.vms)
        if args[:2] == ("tag", "update"):
            index = args.index("--tags")
            tags = self.vms[0]["tags"]
            for pair in args[index + 1:]:
                key, value = pair.split("=", 1)
                if tags.get(key) == value:
                    del tags[key]
            if self.on_delete:
                self.on_delete()
            return {}
        raise AssertionError("unexpected az call " + " ".join(args[:2]))

    def tag_calls(self):
        return [call for call in self.calls if call[0][0] == "tag"]

    def clear(self, approved=None, recovery_sha=None, recovery_until=None):
        return azure.clear_recovery_tags("demo", approved=approved or self.APPROVED, recovery_sha=recovery_sha or self.RECOVERY,
                                         recovery_until=recovery_until or self.UNTIL)

    def refuses(self, outcome, reason, **values):
        with self.assertRaises(context.WorkflowError) as failure:
            self.clear(**values)
        self.assertEqual((failure.exception.outcome, failure.exception.reason), (outcome, reason), str(failure.exception))
        self.assertEqual(self.tag_calls(), [])

    def test_happy_path_deletes_name_value_pairs_and_reads_back(self):
        self.assertEqual(self.clear(), "removed")
        self.assertEqual(self.tag_calls(), [(("tag", "update", "--resource-id", RESOURCE, "--operation", "Delete", "--tags",
                                              "sf-recovery-sha=" + self.RECOVERY, "sf-recovery-until=" + self.UNTIL),
                                             {"target": "demo", "identity": "deploy"})])
        self.assertEqual(self.vms[0]["tags"], {"sf-approved-sha": self.APPROVED, "sf-delivery-recipient": RECIPIENT + ";vm=" + guid(10)})
        self.assertEqual([call[0][0] for call in self.calls], ["vm", "vm", "tag", "vm"])

    def test_expired_and_future_until_are_accepted(self):
        for until in ("2020-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00", "2026-12-01T12:00:00Z"):
            with self.subTest(until=until):
                self.calls.clear()
                self.vms[0]["tags"].update({"sf-recovery-sha": self.RECOVERY, "sf-recovery-until": until})
                self.assertEqual(self.clear(recovery_until=until), "removed")
                self.assertEqual(len(self.tag_calls()), 1)

    def test_wrong_job_or_target_refuses_before_any_az_call(self):
        jobs = (("ph-move.yml", "prepare", "production"), ("ph-move.yml", "deploy", "production"), ("ph-ops.yml", "ops", "production"),
                ("ph-deploy.yml", "deploy", "staging"), ("ph-deploy.yml", "deploy", "Production"), ("ph-deploy.yml", "resolve", "production"),
                ("ph-deploy.yml", "host", "production"), ("ph-restore.yml", "rebuild", "production"), ("ph-teardown.yml", "deploy", "production"))
        for job in jobs:
            with self.subTest(job=job):
                self.calls.clear()
                self.workflow_job = job
                with self.assertRaises(context.WorkflowError) as failure:
                    self.clear()
                self.assertEqual(failure.exception.outcome, "invalid-request")
                self.assertEqual(self.calls, [])
        self.workflow_job = ("ph-deploy.yml", "deploy", "production")
        for env in ({"SF_JOB_KIND": "plan"}, {"SF_JOB_KIND": "host", "SF_TARGET": "other"}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env), mock.patch.object(context, "job") as job:
                self.calls.clear()
                with self.assertRaises(context.WorkflowError) as failure:
                    self.clear()
                self.assertEqual(failure.exception.outcome, "invalid-request")
                self.assertEqual(self.calls, [])
                job.assert_not_called()

    def test_malformed_values_refuse_before_any_az_call(self):
        cases = [dict(approved="A" * 40), dict(approved="a" * 39), dict(approved="a" * 40 + "\n"), dict(approved=40 * "g"),
                 dict(recovery_sha="B" * 40), dict(recovery_sha="b" * 41), dict(recovery_sha=b"b" * 40),
                 dict(recovery_until="not-a-time"), dict(recovery_until="2026-12-01T12:00:00"),
                 dict(recovery_until=datetime(2026, 12, 1, tzinfo=timezone.utc)), dict(recovery_until=12)]
        for values in cases:
            with self.subTest(values=values):
                self.calls.clear()
                arguments = dict(approved=self.APPROVED, recovery_sha=self.RECOVERY, recovery_until=self.UNTIL)
                arguments.update(values)
                with self.assertRaises(context.WorkflowError) as failure:
                    azure.clear_recovery_tags("demo", **arguments)
                self.assertEqual(failure.exception.outcome, "invalid-request")
                self.assertEqual(self.calls, [])

    def test_compare_refusals_delete_nothing(self):
        tags = self.vms[0]["tags"]
        self.refuses("refused", "tags-changed", approved=self.OTHER_SHA)
        self.refuses("refused", "tags-changed", recovery_sha=self.OTHER_SHA)
        self.refuses("refused", "tags-changed", recovery_until="2026-12-01T12:00:01+00:00")
        # The same instant written differently is still a different tag value.
        self.refuses("refused", "tags-changed", recovery_until="2026-12-01T12:00:00Z")
        del tags["sf-approved-sha"]
        self.refuses("refused", "tags-changed")
        tags["sf-approved-sha"] = self.APPROVED
        tags["sf-recovery-sha"] = self.OTHER_SHA
        del tags["sf-recovery-until"]
        self.refuses("refused", "tags-changed")
        self.assertEqual(tags["sf-recovery-sha"], self.OTHER_SHA)
        self.vms = []
        self.refuses("invalid-state", "VM absent")

    def test_login_client_mismatch_refuses_before_delete(self):
        azure.LOGINS[("demo", "deploy", "target")] = {"client_id": guid(9), "directory": "/tmp/fixture-azure"}
        self.refuses("invalid-state", "deploy login/config mismatch")
        self.assertIn("sf-recovery-sha", self.vms[0]["tags"])

    def test_both_absent_returns_absent_without_tag_call(self):
        for key in azure.RECOVERY_TAGS:
            del self.vms[0]["tags"][key]
        self.assertEqual(self.clear(), "absent")
        self.assertEqual(self.tag_calls(), [])
        self.assertEqual([call[0][0] for call in self.calls], ["vm"])

    def test_partial_state_deletes_only_the_present_key(self):
        for present in azure.RECOVERY_TAGS:
            with self.subTest(present=present):
                self.calls.clear()
                tags = self.vms[0]["tags"]
                tags.update({"sf-recovery-sha": self.RECOVERY, "sf-recovery-until": self.UNTIL})
                del tags[next(key for key in azure.RECOVERY_TAGS if key != present)]
                self.assertEqual(self.clear(), "removed")
                (args, _), = self.tag_calls()
                self.assertEqual(args[args.index("--tags") + 1:], (present + "=" + {"sf-recovery-sha": self.RECOVERY, "sf-recovery-until": self.UNTIL}[present],))
                self.assertNotIn(present, tags)

    def test_readback_refusals(self):
        def keep():
            self.vms[0]["tags"].update({"sf-recovery-sha": self.RECOVERY})

        def approved():
            self.vms[0]["tags"]["sf-approved-sha"] = self.OTHER_SHA

        def vm_id():
            self.vms[0]["properties"]["vmId"] = guid(11)

        def resource():
            self.vms[0]["id"] = RESOURCE + "-new"

        def gone():
            self.vms.clear()

        def added():
            self.vms[0]["tags"]["sf-recovery-until"] = "2026-12-02T12:00:00+00:00"

        for name, hook in (("key still present", keep), ("approved changed", approved), ("vmId changed", vm_id),
                           ("resource changed", resource), ("VM gone", gone), ("key rewritten", added)):
            with self.subTest(case=name):
                self.reset()
                self.on_delete = hook
                with self.assertRaises(context.WorkflowError) as failure:
                    self.clear()
                self.assertEqual((failure.exception.outcome, failure.exception.reason), ("refused", "recovery tag readback mismatch"))
                self.assertEqual(len(self.tag_calls()), 1)

    def test_private_transport_deletes_only_recovery_tags(self):
        for values in ({}, {"sf-approved-sha": self.APPROVED}, {"sf-recovery-sha": self.RECOVERY, "sf-delivery-recipient": RECIPIENT},
                       {"sf-recovery-sha": ""}, {"sf-recovery-until": None}):
            with self.subTest(values=values):
                self.calls.clear()
                with self.assertRaises(context.WorkflowError) as failure:
                    azure._delete_tags("demo", values)
                self.assertEqual(failure.exception.outcome, "invalid-request")
                self.assertEqual(self.calls, [])

    def test_remover_job_allowlist_excludes_move(self):
        self.assertEqual(azure.RECOVERY_REMOVER_JOBS, {("ph-deploy.yml", "deploy", "production")})

    def test_transport_and_remover_are_referenced_only_where_allowed(self):
        # The private delete transport lives in azure.py; only deploy.py may call the public remover.
        files = sorted((TOOLS / "sfwf").glob("*.py")) + sorted(TOOLS.glob("*.py"))
        self.assertIn(TOOLS / "sfwf" / "deploy.py", files)
        for path in files:
            tree = ast.parse(path.read_text())
            names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
            names |= {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
            names |= {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
            with self.subTest(file=path.name):
                if path.name != "azure.py":
                    self.assertNotIn("_delete_tags", names)
                    for node in ast.walk(tree):
                        if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
                            function = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                            self.assertFalse(function == "az" and node.args[0].value == "tag", node.lineno)
                if path.name not in ("azure.py", "deploy.py"):
                    self.assertNotIn("clear_recovery_tags", names)


class ActivityLogTests(FakeAPITestCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ, ARM_ENDPOINT="http://example.invalid", SF_TARGET="demo", SF_JOB_KIND="host")
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(config, "target", return_value=target_config())
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(azure, "_login_entry", return_value={"client_id": guid(5)})
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(azure, "az", return_value={"accessToken": "fixture-placeholder"})
        patch.start()
        self.addCleanup(patch.stop)
        original_page = azure._activity_page
        self.endpoint = "https://management.azure.com"
        self.urls = []
        def local_page(url, token):
            self.urls.append(url)
            self.assertRegex(url, "^" + re.escape(self.endpoint) + "(:443)?/")
            parsed = urllib.parse.urlsplit(url)
            return original_page(self.base + parsed.path + "?" + parsed.query, token)
        patch = mock.patch.object(azure, "_activity_page", side_effect=local_page)
        patch.start()
        self.addCleanup(patch.stop)
        self.start = datetime(2026, 11, 30, 10, tzinfo=timezone.utc)
        self.end = self.start + timedelta(hours=2)

    def query(self):
        return azure.activity_log(guid(1), "rg-demo", self.start, self.end)

    def test_activity_log_query_shape(self):
        path = "/subscriptions/" + guid(1) + "/providers/microsoft.insights/eventtypes/management/values"
        # Azure Resource Manager may name the default port in a nextLink.
        for port in ("", ":443"):
            with self.subTest(port=port):
                self.calls.clear()
                self.respond = lambda method, request, body: (200, {"value": [], **({"nextLink": self.endpoint + port + path + "?page=2"} if "page=2" not in request else {})})
                self.assertEqual(self.query(), [])
                self.assertEqual(len(self.calls), 2)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.calls[0][1]).query)
        self.assertIn("resourceGroupName eq 'rg-demo'", query["$filter"][0])
        self.assertIn(self.start.isoformat(), query["$filter"][0])
        self.assertIn(self.end.isoformat(), query["$filter"][0])

    def test_events_that_no_identity_caused(self):
        """The documented samples of health events have no claims; a serializer may also write the empty member.

        https://learn.microsoft.com/en-us/azure/azure-monitor/fundamentals/activity-log-schema#sample-resource-health-event
        """
        event = {"category": {"value": "ResourceHealth"}, "operationName": {"value": "Microsoft.Resourcehealth/healthevent/Activated/action"},
                 "status": {"value": "Active"}, "resourceId": RESOURCE, "eventTimestamp": "2026-11-30T10:30:00Z"}
        events = [event, dict(event, claims=None), dict(event, claims={}), dict(event, claims={"appid": None})]
        self.respond = lambda method, request, body: (200, {"value": events})
        self.assertEqual(self.query(), events)
        self.assertEqual({azure._event_fields(item)[-1] for item in events}, {""})  # no identity: never a workflow's own event
        write = dict(events[1], category={"value": "Administrative"}, operationName={"value": "Microsoft.Compute/virtualMachines/write"})
        self.assertEqual(azure.provenance([write], {"id": RESOURCE, "timeCreated": "2026-11-30T10:00:00Z"},
                                          dict(deploy=guid(5), ops=guid(4), restore=guid(6)), "first-install"), (False, "foreign-event"))

    def test_activity_log_failure_fails_closed(self):
        foreign = ("https://example.invalid", self.endpoint + ":444", self.endpoint + ":x", "http://management.azure.com:443",
                   "https://user" + "@management.azure.com", self.endpoint + "@example.invalid")
        for variant in ("403", "429", "second", "malformed", *foreign):
            with self.subTest(variant=variant):
                self.calls.clear()
                def respond(method, path, body):
                    if variant in ("403", "429"):
                        return int(variant), {}
                    if variant == "malformed":
                        return 200, {"value": [{"bad": "event"}]}
                    if variant in foreign:
                        return 200, {"value": [], "nextLink": variant + urllib.parse.urlsplit(path).path + "?page=2"}
                    return (500, {}) if "page=2" in path else (200, {"value": [], "nextLink": self.endpoint + urllib.parse.urlsplit(path).path + "?page=2"})
                self.respond = respond
                with mock.patch.object(azure.time, "sleep"), self.assertRaisesRegex(context.WorkflowError, "activity-log-unavailable"):
                    self.query()
                if variant in ("429", *foreign):
                    self.assertEqual(len(self.calls), 4 if variant == "429" else 1)  # the token never goes to another address

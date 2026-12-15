"""Strict caller grammar; synthetic workflow paths exist only in temporary trees."""

import unittest

import yaml

from test_sfwf_stdlib import TOOLS
from sfwf import callers


def stanza(caller="ph-ops.yml", target="demo"):
    return (f"  target-{target}:\n    if: inputs.target == '' || inputs.target == '{target}'\n"
            "    permissions:\n      contents: read\n      id-token: write\n      statuses: read\n"
            f"    uses: {callers.SOURCE}/.github/workflows/{caller}@{'a' * 40} # v0.1.0\n"
            f"    with:\n      target: {target}\n" + "".join(f"      {k}: {v}\n" for k, v in callers.WITH[caller]))


class CallerTests(unittest.TestCase):
    def test_canonical_and_deviations(self):
        text = callers.header("ph-ops.yml") + stanza()
        parsed = callers.parse(text, "ph-ops.yml")
        self.assertEqual(parsed[0].target, "demo")
        self.assertEqual("".join(text.splitlines(keepends=True)[parsed[0].start:parsed[0].end]), stanza())
        for changed in (text.replace("    if:", "    extra: true\n    if:"), text.replace("    permissions:", "    permissions: &anchor"), text.replace("      contents: read\n      id-token: write", "      id-token: write\n      contents: read"), text.replace("permissions: {}", "permissions: &anchor {}"), text.replace("    with:\n      target: demo", "    with: {target: demo}"), text.replace("  ", "\t", 1), text.replace("\n", "\r\n")):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                callers.parse(changed, "ph-ops.yml")

    def test_canonical_schedules_and_empty_input_run_names(self):
        schedules = {"ph-ops.yml": "0 7-23/2 * * *", "ph-cost-guard.yml": "0 7 * * *",
                     "ph-backup-verify.yml": "0 7 * * 0"}
        for caller in callers.CALLERS:
            with self.subTest(caller=caller):
                text = callers.header(caller) + stanza(caller)
                data = yaml.load(text, Loader=yaml.BaseLoader)
                expected = {"workflow_dispatch", "schedule"} if caller in schedules else {"workflow_dispatch"}
                self.assertEqual(set(data["on"]), expected)
                self.assertEqual(len(callers.parse(text, caller)), 1)
                if caller in schedules:
                    self.assertEqual(data["on"]["schedule"], [{"cron": schedules[caller]}])
                    # Missing schedule inputs are empty; the fallback gives a visible target.
                    rendered = data["run-name"].replace("${{ inputs.target || 'all' }}", "all")
                    self.assertEqual(rendered, caller[:-4] + " all run")
                    changed = text.replace(schedules[caller], "* * * * *")
                    with self.assertRaises(ValueError):
                        callers.parse(changed, caller)
                    changed = text.replace("  schedule:\n    - cron: '" + schedules[caller] + "'\n", "")
                    with self.assertRaises(ValueError):
                        callers.parse(changed, caller)
                else:
                    with self.assertRaises(ValueError):
                        callers.parse(text.replace("permissions: {}", "  schedule:\n    - cron: '* * * * *'\npermissions: {}"), caller)

    def test_configured_fork_source_is_exact_and_validated(self):
        source = "example-org/example-instance"
        for caller in callers.CALLERS:
            with self.subTest(caller=caller):
                text = callers.header(caller) + stanza(caller).replace(callers.SOURCE, source)
                self.assertIn(source + "/", callers.parse(text, caller, source=source)[0].uses)
                with self.assertRaises(ValueError):
                    callers.parse(text, caller)
                text = callers.header(caller) + stanza(caller)
                with self.assertRaises(ValueError):
                    callers.parse(text, caller, source=source)
        for source in ("", "owner", "/repo", "owner/", "owner/repo/path", "./repo", "owner/..",
                       "owner/repo@ref", "owner/repo\n", "owner/space repo", None):
            with self.subTest(source=source), self.assertRaises(ValueError):
                callers.parse(callers.header("ph-ops.yml") + stanza(), "ph-ops.yml", source=source)

    def test_per_file_with_keys(self):
        for caller in callers.CALLERS:
            with self.subTest(caller=caller):
                text = callers.header(caller) + stanza(caller)
                self.assertEqual(len(callers.parse(text, caller)), 1)
                if callers.WITH[caller]:
                    changed = text.rsplit("\n", 2)[0] + "\n"
                else:
                    changed = text + "      delegation_probe: ${{ inputs.delegation_probe == true }}\n"
                with self.assertRaises(ValueError):
                    callers.parse(changed, caller)
        text = callers.header("ph-ops.yml") + stanza().replace("/ph-ops.yml@", "/ph-backup-verify.yml@")
        with self.assertRaises(ValueError):
            callers.parse(text, "ph-ops.yml")
        for caller in ("unknown.yml", "ph-host-monitor.yml"):
            with self.subTest(caller=caller), self.assertRaises(ValueError):
                callers.parse(text, caller)

    def test_power_session_header_and_legacy(self):
        # Issue 107: the ph-power header adds an optional session input and a
        # run-name suffix; the pre-session header parses until bootstrap restages it.
        text = callers.header("ph-power.yml") + stanza("ph-power.yml")
        data = yaml.load(text, Loader=yaml.BaseLoader)
        self.assertEqual(data["on"]["workflow_dispatch"]["inputs"]["session"], {"required": "false", "type": "string"})
        self.assertEqual(data["run-name"], "ph-power ${{ inputs.target || 'all' }} ${{ inputs.action }}"
                         "${{ inputs.session && format(' session-{0}', inputs.session) || '' }}")
        self.assertTrue(callers.binds_session(text))
        self.assertEqual(len(callers.parse(text, "ph-power.yml")), 1)
        legacy = callers.header("ph-power.yml", legacy=True) + stanza("ph-power.yml")
        self.assertNotIn("session", legacy)
        self.assertEqual(yaml.load(legacy, Loader=yaml.BaseLoader)["run-name"], "ph-power ${{ inputs.target || 'all' }} ${{ inputs.action }}")
        self.assertFalse(callers.binds_session(legacy))
        self.assertEqual(len(callers.parse(legacy, "ph-power.yml")), 1)
        self.assertFalse(callers.binds_session(None))
        for caller in callers.CALLERS:
            with self.subTest(caller=caller):
                self.assertEqual(callers.header(caller, legacy=True) == callers.header(caller), caller != "ph-power.yml")
        for changed in (text.replace("      session:\n        required: false", "      session:\n        required: true"),
                        text.replace("      session:\n        required: false\n        type: string\n", ""),
                        legacy.replace("${{ inputs.action }}\n", "${{ inputs.action }} ${{ inputs.session }}\n", 1),
                        text.replace("format(' session-{0}'", "format(' {0}'")):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                callers.parse(changed, "ph-power.yml")

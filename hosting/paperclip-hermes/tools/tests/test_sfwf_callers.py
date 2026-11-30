"""Strict caller grammar; synthetic workflow paths exist only in temporary trees."""

import unittest

from test_sfwf_stdlib import TOOLS
from sfwf import callers


def stanza(caller="ph-ops.yml", target="demo"):
    return (f"  target-{target}:\n    if: inputs.target == '' || inputs.target == '{target}'\n"
            "    permissions:\n      contents: read\n      id-token: write\n"
            f"    uses: {callers.SOURCE}/.github/workflows/{caller}@{'a' * 40} # v0.1.0\n"
            f"    with:\n      target: {target}\n" + "".join(f"      {k}: {v}\n" for k, v in callers.WITH[caller]))


class CallerTests(unittest.TestCase):
    def test_canonical_and_deviations(self):
        text = callers.header("ph-ops.yml") + stanza()
        parsed = callers.parse(text, "ph-ops.yml")
        self.assertEqual(parsed[0].target, "demo")
        self.assertEqual("".join(text.splitlines(keepends=True)[parsed[0].start:parsed[0].end]), stanza())
        for changed in (text.replace("    if:", "    extra: true\n    if:"), text.replace("    permissions:", "    permissions: &anchor"), text.replace("      contents: read\n      id-token: write", "      id-token: write\n      contents: read").replace("    if:", "    with: {}\n    if:"), text.replace("permissions: {}", "permissions: &anchor {}"), text.replace("    with:\n      target: demo", "    with: {target: demo}"), text.replace("  ", "\t", 1), text.replace("\n", "\r\n")):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                callers.parse(changed, "ph-ops.yml")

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

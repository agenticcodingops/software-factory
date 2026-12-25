"""The workflow side of the host-agent contract (brief 7.F; contract guards).

ph-deploy reaches the agent only through sfwf.runcmd. These tests pin runcmd's agent
allowlist, exit mapping and timeouts to modules/host/bootstrap/contract.json; both
are unchanged by this PR, so the tests pass on the base and after by design.
"""

import json
from pathlib import Path
import sys
import unittest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

from sfwf import runcmd  # noqa: E402

CONTRACT = TOOLS.parent / "terraform" / "modules" / "host" / "bootstrap" / "contract.json"
SHA = "a" * 40


class HostAgentContractTestCase(unittest.TestCase):
    def setUp(self):
        self.contract = json.loads(CONTRACT.read_text())

    def test_runcmd_allowlist_matches_contract(self):
        self.assertEqual(runcmd.contract(), self.contract)
        path = self.contract["path"]
        self.assertEqual(path, "/usr/local/sbin/sf-host-agent")
        self.assertEqual(set(self.contract["commands"]), {"recipient", "fetch", "status"})
        self.assertEqual(self.contract["commands"]["fetch"]["argv"], ["fetch", "^[0-9a-f]{40}$", "[--prepare-only]"])
        accepted = (["recipient"], ["status"], ["fetch", SHA], ["fetch", SHA, "--prepare-only"])
        for args in accepted:
            for name in ("sf-host-agent", path):
                with self.subTest(argv=[name, *args]):
                    argv, _, kind = runcmd.validate([name, *args])
                    self.assertEqual(argv, [path, *args])
                    self.assertEqual(kind, "agent")
        refused = (
            [], ["fetch"], ["fetch", "A" * 40], ["fetch", "a" * 39], ["fetch", SHA, "--force"],
            ["fetch", SHA, "--prepare-only", "--prepare-only"], ["fetch", "--prepare-only", SHA],
            ["recipient", "extra"], ["status", "--json"], ["delivery-recipient"], ["install"], ["fetch", SHA + "\n"],
            ["fetch", SHA, "--prepare-only;id"], ["sh", "-c", "id"],
        )
        for args in refused:
            with self.subTest(argv=args), self.assertRaisesRegex(ValueError, "agent argv refused"):
                runcmd.validate(["sf-host-agent", *args])

    def test_exit_mapping_and_timeouts_match_contract(self):
        mapping = self.contract["runtime_outcome"]
        codes = sorted({int(code) for code in mapping if code != "unknown"} | set(self.contract["exit"].values()) | {5, 9, 99, 255})
        for code in codes:
            with self.subTest(exit=code):
                self.assertEqual(runcmd.CommandResult(code, "").outcome, mapping.get(str(code), mapping["unknown"]))
        self.assertEqual(mapping[str(self.contract["absent_exit"])], "agent-unavailable")
        self.assertEqual(mapping[str(self.contract["retry_exit"])], "retry-later")
        for command, args in (("recipient", []), ("status", []), ("fetch", [SHA]), ("fetch", [SHA, "--prepare-only"])):
            with self.subTest(command=command, args=args):
                _, timeout, _ = runcmd.validate(["sf-host-agent", command, *args])
                self.assertEqual(timeout, self.contract["max_runtime_seconds"][command] + 120)

    def test_first_deploy_guide_explains_every_agent_outcome(self):
        table = (TOOLS.parents[2] / "docs/operator/first-deploy.md").read_text().split("| Reason | What to do |", 1)[1]
        reasons = " ".join(line.split("|")[1] for line in table.splitlines() if line.startswith("| `"))
        # The workflow never sends an invalid request: runcmd.validate refuses it first.
        for outcome in sorted(set(self.contract["runtime_outcome"].values()) - {"success", "invalid-request"}):
            with self.subTest(outcome=outcome):
                self.assertIn("`" + outcome + "`", reasons)


if __name__ == "__main__":
    unittest.main()

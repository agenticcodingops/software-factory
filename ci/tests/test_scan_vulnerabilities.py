import contextlib
from datetime import date
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ci import scan_vulnerabilities as scanner


class ScanVulnerabilitiesTests(unittest.TestCase):
    def test_compose_uses_all_digest_pins_and_rejects_unpinned_services(self):
        image = f"example:1@sha256:{'a' * 64}"
        with tempfile.TemporaryDirectory() as directory:
            compose = Path(directory) / "compose.yaml"
            compose.write_text(
                "services:\n"
                f"  pinned:\n    profiles: [optional]\n    image: {image}\n"
                f"  duplicate:\n    image: {image}\n"
                "  local:\n    build: .\n    image: local:tag\n",
                encoding="utf-8",
            )
            self.assertEqual(scanner.compose_images(compose), [image])
            with compose.open("a", encoding="utf-8") as stream:
                stream.write("  unpinned:\n    image: unpinned:tag\n")
            with self.assertRaisesRegex(ValueError, "unpinned"):
                scanner.compose_images(compose)

    def test_job_reports_all_scans_and_fails_only_on_critical_fixes(self):
        remote_image = f"example:1@sha256:{'b' * 64}"
        report = {
            "SchemaVersion": 2,
            "ArtifactType": "container_image",
            "Results": [{"Vulnerabilities": [
                {"VulnerabilityID": "UNFIXED-CRITICAL", "PkgName": "example", "InstalledVersion": "1",
                 "Severity": "CRITICAL"},
                {"VulnerabilityID": "FIXED-HIGH", "PkgName": "sample", "InstalledVersion": "1",
                 "Severity": "HIGH", "FixedVersion": "2"},
            ]}],
        }

        def run(command, **_):
            if command[0] == "docker":
                Path(command[command.index("--iidfile") + 1]).write_text("sha256:" + "c" * 64, encoding="ascii")
                return subprocess.CompletedProcess(command, 0)
            if command[0] == "trivy":
                self.assertEqual(command[-2], "remote" if command[-1] == remote_image else "docker")
                return subprocess.CompletedProcess(command, 0, json.dumps(report))
            if command[0] == "npm":
                self.assertIn("--omit=dev", command)
                output = {"auditReportVersion": 2, "vulnerabilities": {}}
            else:
                self.assertIn("ci/requirements.txt", command)
                output = {"dependencies": [], "fixes": []}
            return subprocess.CompletedProcess(command, 0, json.dumps(output))

        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "summary"
            (Path(directory) / "ignores.json").write_text("[]", encoding="utf-8")
            with (
                patch.object(scanner, "compose_images", return_value=[remote_image]),
                patch.object(scanner, "compose_builds", return_value=["runtime", "sandbox"]),
                patch.object(scanner, "IGNORE_FILE", Path(directory) / "ignores.json"),
                patch.object(scanner.subprocess, "run", side_effect=run) as commands,
                patch.dict(scanner.os.environ, GITHUB_STEP_SUMMARY=str(summary)),
            ):
                self.assertEqual(scanner.main(today=date(2026, 11, 30)), 0)
                report["Results"][0]["Vulnerabilities"].append({
                    "VulnerabilityID": "FIXED-CRITICAL", "PkgName": "demo", "InstalledVersion": "1",
                    "Severity": "CRITICAL", "FixedVersion": "2",
                })
                log = io.StringIO()
                with contextlib.redirect_stderr(log):
                    self.assertEqual(scanner.main(today=date(2026, 11, 30)), 1)
                self.assertEqual(commands.call_count, 16)
                npm = [call.args[0] for call in commands.call_args_list if call.args[0][0] == "npm"]
                self.assertEqual([cmd[2] for cmd in npm], [".", "ci/diff_mutation/stryker"] * 2)
            output = summary.read_text(encoding="utf-8")
        self.assertIn("UNFIXED-CRITICAL | example 1 | CRITICAL | - | Report", output)
        self.assertIn("FIXED-HIGH | sample 1 | HIGH | 2 | Report", output)
        self.assertIn("FIXED-CRITICAL | demo 1 | CRITICAL | 2 | Fail", output)
        self.assertIn("FIXED-CRITICAL in demo 1, fixed in 2", log.getvalue())
        self.assertNotIn("UNFIXED-CRITICAL", log.getvalue())
        self.assertNotIn("FIXED-HIGH", log.getvalue())
        self.assertIn("Hermes runtime", output)
        self.assertIn("Hermes sandbox", output)

    def test_planner_audit_uses_the_existing_npm_critical_policy(self):
        advisory = {"source": 72, "severity": "moderate"}

        def report(command, **kwargs):
            if command[0] != "npm":
                return {"dependencies": [], "fixes": []}
            packages = {}
            if "ci/diff_mutation/stryker" in command:
                packages["planner"] = {"via": [advisory], "fixAvailable": True}
            return {"auditReportVersion": 2, "vulnerabilities": packages}

        with (patch.object(scanner, "json_report", side_effect=report),
              patch.object(scanner.Ignores, "read", return_value=scanner.Ignores([], date(2026, 11, 30))),
              patch.object(scanner, "compose_images", return_value=[]),
              patch.object(scanner, "compose_builds", return_value=[]),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(scanner.main(today=date(2026, 11, 30)), 0)
            advisory["severity"] = "critical"
            self.assertEqual(scanner.main(today=date(2026, 11, 30)), 1)

    def test_every_compose_build_target_is_discovered_or_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            compose = Path(directory) / "compose.yaml"
            compose.write_text("services:\n  runtime:\n    build: {context: ., dockerfile: Dockerfile.hermes, target: runtime}\n"
                               "  sandbox:\n    profiles: [optional]\n"
                               "    build: {context: ., dockerfile: Dockerfile.hermes, target: sandbox}\n")
            self.assertEqual(scanner.compose_builds(compose), ["runtime", "sandbox"])
            with compose.open("a") as stream:
                stream.write("  uncovered:\n    build: .\n")
            with self.assertRaisesRegex(ValueError, "uncovered"):
                scanner.compose_builds(compose)
        self.assertEqual(scanner.compose_builds(scanner.KIT / "compose.yaml"), ["runtime", "sandbox"])

    def test_builds_scan_their_own_immutable_image_ids(self):
        iidfiles = []
        ids = {"runtime": "sha256:" + "a" * 64, "sandbox": "sha256:" + "b" * 64}

        def build(command, **kwargs):
            self.assertTrue(kwargs["check"])
            self.assertNotIn("--tag", command)
            iidfile = Path(command[command.index("--iidfile") + 1])
            iidfiles.append(iidfile)
            iidfile.write_text(ids[command[command.index("--target") + 1]])

        with patch.object(scanner.subprocess, "run", side_effect=build), patch.object(scanner, "scan_image") as scan:
            for target in ids:
                scanner.scan_hermes(target)
                scan.assert_called_with(ids[target], "docker")
        self.assertNotEqual(iidfiles[0], iidfiles[1])
        self.assertTrue(all(not path.exists() for path in iidfiles))

    def test_invalid_scanner_report_fails_the_gate(self):
        summary = []
        with contextlib.redirect_stderr(io.StringIO()):
            failure = scanner.report_scan("Trivy", lambda: scanner.trivy_findings({}), summary)
        self.assertEqual(failure, 1)
        self.assertIn("Scan failed.", "\n".join(summary))


if __name__ == "__main__":
    unittest.main()

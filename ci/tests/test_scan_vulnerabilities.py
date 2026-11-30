import contextlib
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
            with (
                patch.object(scanner, "compose_images", return_value=[remote_image]),
                patch.object(scanner.subprocess, "run", side_effect=run) as commands,
                patch.dict(scanner.os.environ, GITHUB_STEP_SUMMARY=str(summary)),
            ):
                self.assertEqual(scanner.main(), 0)
                report["Results"][0]["Vulnerabilities"].append({
                    "VulnerabilityID": "FIXED-CRITICAL", "PkgName": "demo", "InstalledVersion": "1",
                    "Severity": "CRITICAL", "FixedVersion": "2",
                })
                self.assertEqual(scanner.main(), 1)
                self.assertEqual(commands.call_count, 10)
            output = summary.read_text(encoding="utf-8")
        self.assertIn("UNFIXED-CRITICAL | example 1 | CRITICAL | — | Report", output)
        self.assertIn("FIXED-HIGH | sample 1 | HIGH | 2 | Report", output)
        self.assertIn("FIXED-CRITICAL | demo 1 | CRITICAL | 2 | Fail", output)
        self.assertIn("Hermes runtime", output)

    def test_invalid_scanner_report_fails_the_gate(self):
        summary = []
        with contextlib.redirect_stderr(io.StringIO()):
            failure = scanner.report_scan("Trivy", lambda: scanner.trivy_findings({}), summary)
        self.assertEqual(failure, 1)
        self.assertIn("Scan failed.", "\n".join(summary))


if __name__ == "__main__":
    unittest.main()

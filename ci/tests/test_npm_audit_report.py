import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from npm_audit_report import findings


class NpmAuditReportTests(unittest.TestCase):
    def test_no_production_vulnerabilities(self):
        self.assertEqual(findings({"auditReportVersion": 2, "vulnerabilities": {}}), [])

    def test_preserves_advisory_severity_and_transitive_fixes(self):
        parent_fix = {"name": "parent", "version": "2.0.0", "isSemVerMajor": True}
        transitive = {
            "source": 1,
            "url": "https://github.com/advisories/GHSA-2345-6789-cfgh",
            "severity": "critical",
        }
        report = {
            "auditReportVersion": 2,
            "vulnerabilities": {
                "parent": {"severity": "critical", "via": ["transitive"], "fixAvailable": parent_fix},
                "transitive": {
                    "severity": "critical",
                    "via": [transitive, {"source": 2, "severity": "high"}],
                    "fixAvailable": parent_fix,
                },
                "unfixable": {"via": [{"source": 3, "severity": "critical"}], "fixAvailable": False},
                "in-range": {"via": [{"source": 4, "severity": "high"}], "fixAvailable": True},
            },
        }
        self.assertEqual(findings(report), [
            ("GHSA-2345-6789-cfgh", "transitive", "critical", "parent@2.0.0"),
            ("npm:2", "transitive", "high", "parent@2.0.0"),
            ("npm:3", "unfixable", "critical", ""),
            ("npm:4", "in-range", "high", "npm audit fix"),
        ])

    def test_failed_or_incomplete_report(self):
        for report in (
            {"error": {"code": "ENOTFOUND"}},
            {"auditReportVersion": 2},
            {
                "auditReportVersion": 2,
                "vulnerabilities": {"example": {"via": [{"source": 1, "severity": "critical"}]}},
            },
            {
                "auditReportVersion": 2,
                "vulnerabilities": {"example": {"via": ["missing-package"], "fixAvailable": False}},
            },
        ):
            with self.subTest(report=report), self.assertRaises(ValueError):
                findings(report)

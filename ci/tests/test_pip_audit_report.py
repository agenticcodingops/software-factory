import unittest
from unittest.mock import patch

from ci.pip_audit_report import findings


def report(*vulnerabilities):
    return {"dependencies": [{"name": "fixture-package", "version": "1.2", "vulns": vulnerabilities}]}


def vulnerability(advisory_id, fixes=(), aliases=()):
    return {"id": advisory_id, "fix_versions": fixes, "aliases": aliases}


class PipAuditReportTests(unittest.TestCase):
    @patch("ci.pip_audit_report.osv_advisory")
    def test_severity_and_fixes_from_advisory_and_aliases(self, lookup):
        lookup.side_effect = {
            "PYSEC-2099-1": {},
            "CVE-2099-1001": None,
            "GHSA-xxxx-yyyy-zzzz": {
                "severity": [
                    {"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"},
                ],
            },
            "PYSEC-2099-2": {"database_specific": {"severity": "MODERATE"}},
            "PYSEC-2099-3": {},
        }.__getitem__
        advisories = [
            vulnerability("PYSEC-2099-1", ("1.1", "1.3"), ("CVE-2099-1001", "GHSA-xxxx-yyyy-zzzz")),
            vulnerability("PYSEC-2099-2", ("1.4",)),
            vulnerability("PYSEC-2099-3"),
        ]
        self.assertEqual(findings(report(*advisories, advisories[0])), [
            ("PYSEC-2099-1", "fixture-package 1.2", "CRITICAL", "1.3"),
            ("PYSEC-2099-2", "fixture-package 1.2", "MEDIUM", "1.4"),
            ("PYSEC-2099-3", "fixture-package 1.2", "UNKNOWN", ""),
        ])

    @patch("ci.pip_audit_report.osv_advisory")
    def test_package_severity_uses_only_the_matching_pypi_package(self, lookup):
        lookup.return_value = {"affected": [
            {
                "package": {"name": "other-package", "ecosystem": "PyPI"},
                "database_specific": {"severity": "HIGH"},
            },
            {
                "package": {"name": "Fixture_Package", "ecosystem": "PyPI"},
                "severity": [
                    {"type": "CVSS_V2", "score": "AV:L/AC:H/Au:M/C:P/I:N/A:N"},
                ],
            },
        ]}
        self.assertEqual(findings(report(vulnerability("PYSEC-2099-1"))), [
            ("PYSEC-2099-1", "fixture-package 1.2", "LOW", ""),
        ])

    @patch("ci.pip_audit_report.osv_advisory")
    def test_missing_advisory_fails(self, lookup):
        lookup.return_value = None
        with self.assertRaisesRegex(ValueError, "No active OSV advisory found for PYSEC-2099-1"):
            findings(report(vulnerability("PYSEC-2099-1")))

    def test_skipped_package_fails(self):
        with self.assertRaisesRegex(ValueError, "pip-audit skipped fixture-package"):
            findings({"dependencies": [{"name": "fixture-package", "skip_reason": "not found"}]})

    def test_invalid_report_fails(self):
        with self.assertRaisesRegex(ValueError, "Expected a pip-audit dependency report"):
            findings({"dependencies": None})


if __name__ == "__main__":
    unittest.main()

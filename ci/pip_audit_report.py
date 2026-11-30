"""Add OSV severity to the findings reported by pip-audit."""

import json
from functools import cache
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen

from cvss import CVSS2, CVSS3, CVSS4
from cvss.exceptions import CVSSError
from packaging.utils import canonicalize_name
from packaging.version import Version


SEVERITIES = ("UNKNOWN", "NONE", "LOW", "MEDIUM", "HIGH", "CRITICAL")
CVSS = {"CVSS_V2": CVSS2, "CVSS_V3": CVSS3, "CVSS_V4": CVSS4}


@cache
def osv_advisory(advisory_id):
    url = "https://api.osv.dev/v1/vulns/" + quote(advisory_id, safe="")
    try:
        with urlopen(url, timeout=30) as response:
            advisory = json.load(response)
    except HTTPError as error:
        # Some aliases have no standalone OSV entry. The caller still requires a record.
        if error.code == 404:
            return None
        raise ValueError(f"OSV severity lookup for {advisory_id} failed: HTTP {error.code}") from error
    except (URLError, TimeoutError) as error:
        raise ValueError(f"OSV severity lookup for {advisory_id} failed: {error}") from error
    if advisory.get("id") != advisory_id:
        raise ValueError(f"OSV returned an unexpected advisory for {advisory_id}")
    return advisory


def severity_labels(record):
    label = record.get("database_specific", {}).get("severity")
    if isinstance(label, str):
        label = label.upper()
        if label == "MODERATE":
            label = "MEDIUM"
        if label in SEVERITIES:
            yield label
    for severity in record.get("severity", []):
        parser = CVSS.get(severity["type"])
        if parser is not None:
            yield parser(severity["score"]).severities()[0].upper()


def vulnerability_severity(vulnerability, package_name):
    labels = ["UNKNOWN"]
    found_advisory = False
    primary_id = vulnerability["id"]
    for advisory_id in [primary_id, *sorted(set(vulnerability["aliases"]) - {primary_id})]:
        advisory = osv_advisory(advisory_id)
        if advisory is None or advisory.get("withdrawn"):
            continue
        found_advisory = True
        try:
            labels.extend(severity_labels(advisory))
            for affected in advisory.get("affected", []):
                package = affected.get("package", {})
                if package.get("ecosystem") == "PyPI" and canonicalize_name(package["name"]) == package_name:
                    labels.extend(severity_labels(affected))
        except CVSSError as error:
            raise ValueError(f"Invalid CVSS vector in OSV advisory {advisory_id}: {error}") from error
    if not found_advisory:
        raise ValueError(f"No active OSV advisory found for {primary_id}")
    return max(labels, key=SEVERITIES.index)


def findings(report: dict) -> list[tuple[str, str, str, str]]:
    if not isinstance(report, dict) or not isinstance(report.get("dependencies"), list):
        raise ValueError("Expected a pip-audit dependency report")
    result = []
    for dependency in report["dependencies"]:
        name = dependency["name"]
        if "skip_reason" in dependency:
            raise ValueError(f"pip-audit skipped {name}: {dependency['skip_reason']}")
        installed = Version(dependency["version"])
        for vulnerability in dependency["vulns"]:
            fixes = [fix for fix in vulnerability["fix_versions"] if Version(fix) > installed]
            severity = vulnerability_severity(vulnerability, canonicalize_name(name))
            result.append((vulnerability["id"], f"{name} {installed}", severity, ", ".join(fixes)))
    return list(dict.fromkeys(result))

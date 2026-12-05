"""Read vulnerability findings from npm audit's version 2 JSON report."""

import re


def findings(report: dict) -> list[tuple[str, str, str, str]]:
    """Return advisory ID, package, severity, and available fix for each advisory."""
    if not isinstance(report, dict) or "error" in report or report.get("auditReportVersion") != 2:
        raise ValueError("npm audit did not return a version 2 audit report")
    vulnerabilities = report.get("vulnerabilities")
    if not isinstance(vulnerabilities, dict):
        raise ValueError("npm audit report is missing the vulnerabilities map")

    result = []
    for package, vulnerability in vulnerabilities.items():
        if not isinstance(vulnerability, dict):
            raise ValueError(f"npm audit report has an invalid vulnerability for {package}")
        via = vulnerability.get("via")
        if not isinstance(via, list) or not via:
            raise ValueError(f"npm audit report is missing advisories for {package}")
        fix = _fix(vulnerability.get("fixAvailable"), package)
        for advisory in via:
            # npm records transitive advisories on their affected package and
            # propagates the available fix there from the direct dependency.
            if isinstance(advisory, str) and advisory in vulnerabilities:
                continue
            if not isinstance(advisory, dict):
                raise ValueError(f"npm audit report has an invalid advisory for {package}")
            severity = advisory.get("severity")
            if severity not in ("info", "low", "moderate", "high", "critical"):
                raise ValueError(f"npm audit report has an invalid severity for {package}")
            url = advisory.get("url") or ""
            if not isinstance(url, str):
                raise ValueError(f"npm audit report has an invalid advisory URL for {package}")
            ghsa = re.search(r"/advisories/(GHSA(?:-[a-z0-9]{4}){3})(?:[/?#]|$)", url)
            source = advisory.get("source")
            if ghsa:
                advisory_id = ghsa.group(1)
            elif type(source) is int or (isinstance(source, str) and source):
                advisory_id = f"npm:{source}"
            else:
                raise ValueError(f"npm audit report is missing an advisory ID for {package}")
            # fixAvailable describes the package across ALL advisories. False
            # cannot establish that this individual critical advisory has no fix.
            # Fail closed for critical advisories; an explicit ignore can cover
            # an independently verified upstream-only / unfixable advisory.
            advisory_fix = fix or ("Critical advisory: fix status requires review" if severity == "critical" else "")
            result.append((advisory_id, package, severity, advisory_fix))
    return result


def _fix(value, package: str) -> str:
    if value is False:
        return ""
    if value is True:
        return "npm audit fix"
    if isinstance(value, dict):
        name, version = value.get("name"), value.get("version")
        if isinstance(name, str) and name and isinstance(version, str) and version:
            return f"{name}@{version}"
    raise ValueError(f"npm audit report has invalid fix information for {package}")

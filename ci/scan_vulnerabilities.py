"""Scan CI dependencies and kit images, and report all vulnerability severities."""

import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import yaml

from ci import npm_audit_report, pip_audit_report

KIT = Path("hosting/paperclip-hermes/kit")
HERMES_IMAGE = "software-factory-hermes:vulnerability-scan"
PLATFORM = "linux/amd64"


def compose_images(path):
    services = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]
    images = set()
    for service, config in services.items():
        image = config.get("image", "")
        if re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", image):
            images.add(image)
        elif "build" not in config:
            raise ValueError(f"Compose service {service} needs a literal SHA-256 image digest")
    if not images:
        raise ValueError("No digest-pinned images found in Compose")
    return sorted(images)


def json_report(command, accepted=(0,)):
    result = subprocess.run(command, stdout=subprocess.PIPE, text=True, check=False)
    if result.returncode not in accepted:
        raise subprocess.CalledProcessError(result.returncode, command)
    return json.loads(result.stdout)


def trivy_findings(report):
    if (
        not isinstance(report, dict)
        or report.get("SchemaVersion") != 2
        or report.get("ArtifactType") != "container_image"
    ):
        raise ValueError("Expected a Trivy container image report")
    findings = []
    for result in report.get("Results", []):
        for item in result.get("Vulnerabilities", []):
            package = f'{item["PkgName"]} {item["InstalledVersion"]}'
            if result.get("Class") == "lang-pkgs":
                package += f' ({result["Target"]})'
            findings.append((item["VulnerabilityID"], package, item["Severity"], item.get("FixedVersion") or ""))
    return findings


def scan_image(image, source):
    return trivy_findings(json_report([
        "trivy", "image", "--config=", "--scanners", "vuln", "--ignorefile=", "--format", "json",
        "--no-progress", "--timeout", "15m", "--platform", PLATFORM, "--image-src", source, image,
    ]))


def scan_hermes():
    subprocess.run([
        "docker", "build", "--pull", "--platform", PLATFORM, "--target", "runtime",
        "--tag", HERMES_IMAGE, "--file", str(KIT / "Dockerfile.hermes"), str(KIT),
    ], check=True)
    return scan_image(HERMES_IMAGE, "docker")


def markdown_cell(value):
    # Advisory data comes from external databases. Keep it inert in the summary.
    value = html.escape(" ".join(str(value).split()))
    return re.sub(r"[\[\]`|@*_~\\]", lambda match: f"&#{ord(match[0])};", value)


def report_scan(title, findings, summary):
    summary.extend([f"### {markdown_cell(title)}", ""])
    try:
        rows = findings()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        print(f"{title}: {error}", file=sys.stderr)
        summary.extend(["Scan failed. See the step log for details.", ""])
        return 1

    if not rows:
        summary.extend(["No vulnerabilities reported.", ""])
        return 0

    summary.extend([
        "| Advisory | Package | Severity | Fix | Gate |",
        "| --- | --- | --- | --- | --- |",
    ])
    failed = False
    for advisory, package, severity, fix in sorted(set(rows)):
        blocking = severity.upper() == "CRITICAL" and bool(fix)
        failed |= blocking
        cells = (advisory, package, severity.upper(), fix or "—", "Fail" if blocking else "Report")
        summary.append("| " + " | ".join(map(markdown_cell, cells)) + " |")
    summary.append("")
    return int(failed)


def main():
    summary = ["## Vulnerability scans", "", "Critical findings with a fix fail this job.", ""]
    failed = report_scan("Python (ci/requirements.txt)", lambda: pip_audit_report.findings(json_report([
        sys.executable, "-m", "pip_audit", "--vulnerability-service", "osv",
        "--requirement", "ci/requirements.txt", "--format", "json", "--aliases", "on",
        "--strict", "--progress-spinner", "off",
    ], accepted=(0, 1))), summary)
    failed |= report_scan("npm (production dependencies)", lambda: npm_audit_report.findings(json_report([
        "npm", "audit", "--omit=dev", "--json",
    ], accepted=(0, 1))), summary)

    try:
        images = compose_images(KIT / "compose.yaml")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError) as error:
        print(f"Compose: {error}", file=sys.stderr)
        summary.extend(["Could not resolve Compose images. See the step log for details.", ""])
        failed = 1
    else:
        for image in images:
            failed |= report_scan(f"{PLATFORM} · {image}", lambda: scan_image(image, "remote"), summary)
    failed |= report_scan(f"{PLATFORM} · Hermes runtime", scan_hermes, summary)

    output = "\n".join(summary)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_path, "a", encoding="utf-8") as stream:
            stream.write(output)
    else:
        print(output)
    return failed


if __name__ == "__main__":
    sys.exit(main())

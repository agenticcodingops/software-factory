"""Scan CI dependencies and kit images, and report all vulnerability severities."""

from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import yaml

from ci import npm_audit_report, pip_audit_report
from ci.vulnerability_ignores import Ignores

KIT = Path("hosting/paperclip-hermes/kit")
IGNORE_FILE = Path("ci/vulnerability-ignores.json")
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


def compose_builds(path):
    """Cover every service build, rejecting configurations we cannot reproduce."""
    services = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]
    targets = set()
    for service, config in services.items():
        if "build" not in config:
            continue
        build = config["build"]
        if (not isinstance(build, dict) or set(build) != {"context", "dockerfile", "target"}
                or build["context"] != "." or build["dockerfile"] != "Dockerfile.hermes"
                or not isinstance(build["target"], str)
                or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", build["target"])):
            raise ValueError(f"Compose service {service} has an uncovered build configuration")
        targets.add(build["target"])
    if not targets:
        raise ValueError("No Compose build targets found")
    return sorted(targets)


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


def scan_hermes(target):
    # Scan the immutable ID from this build, never a shared mutable tag.
    with tempfile.TemporaryDirectory(prefix="vulnerability-build-") as directory:
        iidfile = Path(directory) / "image-id"
        subprocess.run([
            "docker", "build", "--pull", "--platform", PLATFORM, "--target", target,
            "--iidfile", str(iidfile), "--file", str(KIT / "Dockerfile.hermes"), str(KIT),
        ], check=True)
        image_id = iidfile.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            raise ValueError(f"Invalid image ID for Hermes {target}")
        return scan_image(image_id, "docker")


def markdown_cell(value):
    # Advisory data comes from external databases. Keep it inert in the summary.
    value = html.escape(" ".join(str(value).split()))
    return re.sub(r"[\[\]`|@*_~\\]", lambda match: f"&#{ord(match[0])};", value)


def report_scan(title, findings, summary, ignores=None, target=None):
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
        ignored = ignores.match(target, advisory, package) if ignores else None
        blocking = severity.upper() == "CRITICAL" and bool(fix) and not ignored
        failed |= blocking
        if blocking:
            # The summary page is not in the log or the API, so name the cause here too.
            print(f"{markdown_cell(title)}: {markdown_cell(advisory)} in {markdown_cell(package)}, fixed in "
                  f"{markdown_cell(fix)}", file=sys.stderr)
        cells = (advisory, package, severity.upper(), fix or "-", ignored or ("Fail" if blocking else "Report"))
        summary.append("| " + " | ".join(map(markdown_cell, cells)) + " |")
    summary.append("")
    return int(failed)


def main(today=None):
    if today is None:
        today = datetime.now(timezone.utc).date()
    try:
        ignores = Ignores.read(IGNORE_FILE, today)
    except (OSError, ValueError, TypeError) as error:
        message = f"Vulnerability ignores: {error}"
        print(message, file=sys.stderr)
        if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(summary_path, "a", encoding="utf-8") as stream:
                stream.write(markdown_cell(message) + "\n")
        return 1
    summary = ["## Vulnerability scans", "", "Critical findings with a fix fail this job.",
               "Critical npm advisories with uncertain fix status also fail pending review.", ""]
    failed = report_scan("Python (ci/requirements.txt)", lambda: pip_audit_report.findings(json_report([
        sys.executable, "-m", "pip_audit", "--vulnerability-service", "osv",
        "--requirement", "ci/requirements.txt", "--format", "json", "--aliases", "on",
        "--strict", "--progress-spinner", "off",
    ], accepted=(0, 1))), summary, ignores, "ci/requirements.txt")
    for directory in (Path("."), Path("ci/diff_mutation/stryker")):
        lock = str(directory / "package-lock.json")
        failed |= report_scan(f"npm ({lock}, production dependencies)", lambda directory=directory: npm_audit_report.findings(json_report([
            "npm", "--prefix", str(directory), "audit", "--omit=dev", "--json",
        ], accepted=(0, 1))), summary, ignores, lock)

    try:
        images = compose_images(KIT / "compose.yaml")
        targets = compose_builds(KIT / "compose.yaml")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError) as error:
        print(f"Compose: {error}", file=sys.stderr)
        summary.extend(["Could not resolve Compose images. See the step log for details.", ""])
        failed = 1
    else:
        for image in images:
            failed |= report_scan(f"{PLATFORM} / {image}", lambda: scan_image(image, "remote"),
                                  summary, ignores, image)
        for target in targets:
            failed |= report_scan(f"{PLATFORM} / Hermes {target}", lambda: scan_hermes(target),
                                  summary, ignores, f"Dockerfile.hermes:{target}")
    try:
        ignores.check_used()
    except ValueError as error:
        print(error, file=sys.stderr)
        summary.extend([markdown_cell(error), ""])
        failed = 1

    output = "\n".join(summary)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_path, "a", encoding="utf-8") as stream:
            stream.write(output)
    else:
        print(output)
    return failed


if __name__ == "__main__":
    sys.exit(main())

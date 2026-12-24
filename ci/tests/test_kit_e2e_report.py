"""The measurements of the kit end-to-end suite: the reports, ci/kit-e2e.sh, the soak workflow and its alert."""

import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml

from ci import kit_e2e_report as report
from ci import kit_soak_alert

ROOT = Path(__file__).resolve().parents[2]
E2E = "hosting/paperclip-hermes/kit/e2e"
BASELINE = {"margin_percent": 50, "margin_seconds": 10, "seconds": {"backup": 40, "restore": 10}}
NO_BASELINE = {**BASELINE, "seconds": {"backup": None, "restore": None}}


def workflow(name):
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


class ReportTestCase(unittest.TestCase):
    def report(self, kind, measured, *arguments, baseline=BASELINE):
        """Run main() on files with these contents; a string is written as it is, and None is a missing file."""
        with TemporaryDirectory() as directory:
            paths = [Path(directory) / name for name in ("measured", "baseline", "summary")]
            for path, content in zip(paths, (measured, baseline)):
                if content is not None:
                    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
            with (patch.object(report, "BASELINE", paths[1]),
                  patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(paths[2])}),
                  contextlib.redirect_stdout(io.StringIO()) as output):
                status = report.main(kind, str(paths[0]), *arguments)
            summary = paths[2].read_text(encoding="utf-8") if paths[2].exists() else ""
        self.assertIn(summary, output.getvalue())
        return status, output.getvalue(), summary


class TimesTests(ReportTestCase):
    def test_a_time_up_to_the_margin_gives_no_warning(self):
        # 40 s allows 50 percent more; for 10 s that would be 5 s, so the 10 seconds count.
        status, output, summary = self.report("times", {"backup": 60, "restore": 20})
        self.assertEqual(status, 0)
        self.assertNotIn("::", output)
        self.assertIn("| backup | 60.0 s | 40.0 s | 60.0 s |\n| restore | 20.0 s | 10.0 s | 20.0 s |\n", summary)

    def test_a_time_over_the_margin_warns_and_does_not_fail(self):
        for times, slow in (({"backup": 60.1, "restore": 20}, "backup"), ({"backup": 60, "restore": 20.1}, "restore")):
            with self.subTest(slow=slow):
                status, output, summary = self.report("times", times)
                self.assertEqual(status, 0)
                self.assertEqual(output.count("::warning::"), 1)
                self.assertIn(f"::warning::The {slow} took ", output)
                self.assertNotIn("::error::", output)
                self.assertIn(f"| {slow} | ", summary)

    def test_a_baseline_without_numbers_reports_the_times(self):
        status, output, summary = self.report("times", {"backup": 999, "restore": 20}, baseline=NO_BASELINE)
        self.assertEqual(status, 0)
        self.assertNotIn("::", output)
        self.assertIn("| backup | 999.0 s | none yet | - |", summary)

    def test_missing_or_malformed_times_fail(self):
        for times in (None, "", "{", [], 5, {}, {"backup": 40}, {"backup": 40, "restore": None}, {"backup": 40, "restore": "9"},
                      {"backup": 40, "restore": -1}, {"backup": True, "restore": 9}, '{"backup": NaN, "restore": 9}',
                      {"backup": 40, "restore": 9, "other": 1}):
            for baseline in (BASELINE, NO_BASELINE):
                with self.subTest(times=times, baseline=baseline):
                    status, output, summary = self.report("times", times, baseline=baseline)
                    self.assertEqual((status, summary), (1, ""))
                    self.assertIn("::error::No times report: ", output)

    def test_a_missing_or_malformed_baseline_fails(self):
        for baseline in (None, "", [], {}, {**BASELINE, "margin_percent": None}, {**BASELINE, "margin_seconds": "10"},
                         {**BASELINE, "seconds": {"backup": 40}}, {**BASELINE, "seconds": {"backup": 40, "restore": 0}},
                         {**BASELINE, "seconds": {"backup": 40, "restore": False}}, {**BASELINE, "note": ""}):
            with self.subTest(baseline=baseline):
                status, output, _ = self.report("times", {"backup": 40, "restore": 9}, baseline=baseline)
                self.assertEqual(status, 1)
                self.assertIn("ci/baseline is missing or malformed", output)

    def test_the_committed_baseline_is_valid(self):
        report.read_baseline((ROOT / "ci/kit-e2e-baseline.json").read_text(encoding="utf-8"))


class SoakTests(ReportTestCase):
    def samples(self, count=12, **growth):
        """Samples that grow by growth[name] MiB in each cycle."""
        return [{"cycle": cycle, "seconds": 30, **{name: (100 + growth.get(name, 0) * cycle) * report.MIB for name in report.BOUNDS}}
                for cycle in range(1, count + 1)]

    def test_stable_use_passes_and_reports_every_cycle(self):
        status, output, summary = self.report("soak", self.samples(), "12")
        self.assertEqual(status, 0)
        self.assertNotIn("::", output)
        self.assertEqual(summary.count("| 30.0 s | 100.0 |"), 12)
        self.assertIn("| memory | 0.0 MiB | 256 MiB |", summary)

    def test_growth_over_a_bound_fails(self):
        # The windows are cycles 6 to 8 and 10 to 12, so their medians are 4 cycles apart.
        for name, bound in report.BOUNDS.items():
            with self.subTest(name=name):
                self.assertEqual(self.report("soak", self.samples(**{name: bound / 4}), "12")[0], 0)
                status, output, summary = self.report("soak", self.samples(**{name: bound / 4 + 0.1}), "12")
                self.assertEqual(status, 1)
                self.assertIn(f"::error::Soak run: {name} grew by ", output)
                self.assertIn(f"| {name} | ", summary)

    def test_warm_up_growth_and_one_high_sample_do_not_fail(self):
        samples = self.samples()
        for sample in samples[:report.WARM_UP]:
            sample["volumes"] = 0
        samples[-1]["memory"] *= 100
        self.assertEqual(self.report("soak", samples, "12")[0], 0)

    def test_a_run_that_stopped_early_fails_and_still_reports_its_cycles(self):
        for count, message in ((11, "11 of 12 cycles were measured"), (3, "growth needs at least 11 cycles"), (0, "0 of 12")):
            with self.subTest(count=count):
                status, output, summary = self.report("soak", self.samples(count), "12")
                self.assertEqual(status, 1)
                self.assertIn(message, output)
                self.assertEqual(summary.count("| 30.0 s |"), count)

    def test_missing_or_malformed_samples_fail(self):
        repeated, incomplete, wrong = self.samples(), self.samples(), self.samples()
        repeated[5]["cycle"] = 5
        del incomplete[5]["logs"]
        wrong[5]["memory"] = "100MiB"
        for samples in (None, "", {"cycle": 1}, [1], repeated, incomplete, wrong):
            with self.subTest(samples=samples):
                status, output, _ = self.report("soak", samples, "12")
                self.assertEqual(status, 1)
                self.assertIn("::error::No soak report: ", output)


class ScriptTests(unittest.TestCase):
    def run_script(self, *arguments, pytest=0, report_status=0, **environment):
        """Run ci/kit-e2e.sh with stubs. Return the result and the Python calls, with the variables they saw."""
        stubs = {"id": "echo 0", "docker": "exit 0",
                 "python3": 'echo "$SF_SOAK_CYCLES|${SF_KIT_E2E_TIMES##*/}|${SF_SOAK_SAMPLES##*/}|$*" >> "$RECORD"\n'
                            f'case " $* " in *" pytest "*) exit {pytest};; *) exit {report_status};; esac'}
        with TemporaryDirectory() as directory:
            record = Path(directory) / "record"
            for name, body in stubs.items():
                path = Path(directory) / name
                path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
                path.chmod(path.stat().st_mode | stat.S_IXUSR)
            env = {**{key: value for key, value in os.environ.items() if not key.startswith("SF_")},
                   "PATH": directory + os.pathsep + os.environ["PATH"], "RECORD": str(record), "TMPDIR": directory, **environment}
            result = subprocess.run(["bash", str(ROOT / "ci/kit-e2e.sh"), *arguments], cwd=ROOT, env=env,
                                    capture_output=True, text=True, check=False)
            calls = record.read_text(encoding="utf-8").replace(directory, "").splitlines() if record.exists() else []
            self.assertEqual({path.name for path in Path(directory).iterdir()} - {"record"}, set(stubs))
        return result, [call.split("|") for call in calls]

    def test_the_suite_must_deliver_its_times(self):
        for report_status in (0, 1):
            with self.subTest(report_status=report_status):
                result, calls = self.run_script(report_status=report_status)
                self.assertEqual(result.returncode, report_status, result.stderr)
                (_, times, samples, suite), (*_, reporter) = calls
                self.assertEqual((times, samples), ("times.json", ""))
                self.assertTrue(suite.endswith(" " + E2E), suite)
                self.assertRegex(reporter, r"^-m ci\.kit_e2e_report times /\S+/times\.json$")

    def test_a_failed_suite_fails(self):
        self.assertEqual(self.run_script(pytest=1)[0].returncode, 1)

    def test_soak_runs_only_the_soak_file_and_always_reports(self):
        for pytest, report_status, expected in ((0, 0, 0), (1, 0, 1), (0, 1, 1), (2, 0, 2)):
            with self.subTest(pytest=pytest, report_status=report_status):
                result, calls = self.run_script("--soak", pytest=pytest, report_status=report_status)
                self.assertEqual(result.returncode, expected, result.stderr)
                (cycles, times, samples, suite), (*_, reporter) = calls
                self.assertEqual((cycles, times, samples), ("30", "", "soak.json"))
                self.assertTrue(suite.endswith(f" {E2E}/soak_backup_cycles.py"), suite)
                self.assertRegex(reporter, r"^-m ci\.kit_e2e_report soak /\S+/soak\.json 30$")

    def test_the_number_of_cycles(self):
        self.assertEqual(report.WARM_UP + 2 * report.WINDOW, 11)
        for cycles, accepted in (("", True), ("11", True), ("120", True), ("10", False), ("9", False), ("0", False),
                                 ("1000", False), ("-30", False), ("30x", False), ("011", False)):
            with self.subTest(cycles=cycles):
                result, calls = self.run_script("--soak", SF_SOAK_CYCLES=cycles)
                self.assertEqual(result.returncode, 0 if accepted else 2, result.stderr)
                self.assertEqual([call[0] for call in calls][:1], [cycles or "30"] if accepted else [])

    def test_unknown_arguments_are_refused(self):
        for arguments in (("--soke",), ("--soak", "x"), ("",)):
            with self.subTest(arguments=arguments):
                result, calls = self.run_script(*arguments)
                self.assertEqual((result.returncode, calls), (2, []))


class SuiteTests(unittest.TestCase):
    def collect(self, path):
        result = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", path],
                                cwd=ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return [line for line in result.stdout.splitlines() if "::" in line]

    def test_the_soak_run_stays_out_of_the_pull_request_suite(self):
        suite = self.collect(E2E)
        self.assertTrue(any(name.endswith("::test_cross_version_restore") for name in suite), suite)
        self.assertFalse([name for name in suite if "soak" in name])
        self.assertEqual(self.collect(E2E + "/soak_backup_cycles.py"),
                         [E2E + "/soak_backup_cycles.py::test_nightly_backups_do_not_accumulate"])

    def test_measuring_helpers(self):
        with patch.object(sys, "path", [str(ROOT / E2E), *sys.path]), patch.dict(sys.modules):
            soak = importlib.import_module("soak_backup_cycles")
        for usage, expected in (("0B / 0B", 0), ("196KiB / 1.952GiB", 196 * 1024), ("5.5MiB / 1.952GiB", 5767168),
                                ("1.5GiB / 15.6GiB", 1610612736)):
            with self.subTest(usage=usage):
                self.assertEqual(soak.memory_bytes(usage), expected)
        for usage in ("-- / --", "5 / 6", "5MB / 6MB"):
            with self.subTest(usage=usage), self.assertRaises((AttributeError, KeyError)):
                soak.memory_bytes(usage)
        with TemporaryDirectory() as directory:
            before = soak.disk_bytes(directory)
            (Path(directory) / "nested").mkdir()
            (Path(directory) / "nested/data").write_bytes(os.urandom(1024 * 1024))
            self.assertGreaterEqual(soak.disk_bytes(directory) - before, 1024 * 1024)
            (Path(directory) / "gone").symlink_to("missing")
            soak.disk_bytes(directory)
            with self.assertRaises(AssertionError):
                soak.disk_bytes(Path(directory) / "missing")


class WorkflowTests(unittest.TestCase):
    def test_ci_passes_the_job_summary_to_the_suite(self):
        steps = [step["run"] for step in workflow("ci.yml")["jobs"]["kit-e2e"]["steps"] if "kit-e2e.sh" in step.get("run", "")]
        self.assertEqual(steps, ['sudo env "PATH=$PATH" "GITHUB_STEP_SUMMARY=$GITHUB_STEP_SUMMARY" bash ci/kit-e2e.sh'])

    def test_the_soak_workflow_runs_weekly_and_reports_a_failure(self):
        soak = workflow("kit-soak.yml")
        # YAML 1.1 reads the key "on" as true. No pull request or push runs it.
        self.assertEqual(set(soak[True]), {"schedule", "workflow_dispatch"})
        self.assertRegex(soak[True]["schedule"][0]["cron"], r"^\d+ \d+ \* \* \d$")
        self.assertEqual(soak["permissions"], {})
        run, alert = soak["jobs"]["soak"], soak["jobs"]["alert"]
        self.assertEqual(run["permissions"], {"contents": "read"})
        self.assertEqual(run["steps"][-1]["env"], {"SF_SOAK_CYCLES": "${{ inputs.cycles }}"})
        self.assertTrue(run["steps"][-1]["run"].endswith(
            '"GITHUB_STEP_SUMMARY=$GITHUB_STEP_SUMMARY" "SF_SOAK_CYCLES=$SF_SOAK_CYCLES" bash ci/kit-e2e.sh --soak'))
        self.assertFalse([step for step in run["steps"] if "continue-on-error" in step])
        self.assertEqual((alert["needs"], alert["if"]), (["soak"], "${{ always() && github.ref == 'refs/heads/main' }}"))
        self.assertEqual(alert["permissions"], {"contents": "read", "issues": "write"})
        self.assertEqual(alert["steps"][-1]["env"],
                         {"GITHUB_TOKEN": "${{ github.token }}", "SOAK_RESULT": "${{ needs.soak.result }}"})
        self.assertEqual(alert["steps"][-1]["run"], 'python3 -I ci/kit_soak_alert.py "$SOAK_RESULT"')


class AlertTests(unittest.TestCase):
    def test_every_result_but_success_opens_the_issue_and_success_closes_it(self):
        environment = {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "example-org/example", "GITHUB_RUN_ID": "7"}
        marker = "<!-- sf-alert kind=kit-soak-failed target=all key=weekly -->\n"
        for result, issues in (("failure", []), ("cancelled", []), ("skipped", []), ("", []), ("failure", [3]), ("success", [3]), ("success", [])):
            calls = []

            def github(path, method="GET", body=None):
                if method == "GET":
                    return [{"number": number, "user": {"login": "github-actions[bot]"}, "body": marker} for number in issues]
                calls.append((method, path, body))
                return None

            with (self.subTest(result=result, issues=issues), patch.dict(os.environ, environment),
                  patch.object(kit_soak_alert.alerts.context, "github", side_effect=github)):
                kit_soak_alert.main(result)
                if result == "success" and not issues:
                    self.assertEqual(calls, [])
                    continue
                (method, path, body), = calls
                self.assertEqual((method, path), ("PATCH", "/repos/example-org/example/issues/3") if issues
                                 else ("POST", "/repos/example-org/example/issues"))
                self.assertEqual(body["state"], "closed" if result == "success" else "open")
                self.assertEqual(body["labels"], ["ops-alert"])
                self.assertTrue(body["body"].startswith(marker))
                self.assertIn("https://github.com/example-org/example/actions/runs/7", body["body"])

    def test_the_script_starts_without_the_repository_on_the_path(self):
        # An unknown host ends it at the first request, so nothing is sent.
        result = subprocess.run([sys.executable, "-I", str(ROOT / "ci/kit_soak_alert.py"), "failure"], capture_output=True, text=True,
                                check=False, env={"GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "example-org/example",
                                                  "GITHUB_RUN_ID": "7", "GITHUB_TOKEN": "unused", "GITHUB_API_URL": "http://api.invalid"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("URLError", result.stderr)


if __name__ == "__main__":
    unittest.main()

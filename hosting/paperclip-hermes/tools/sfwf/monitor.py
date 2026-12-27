"""Hostless Actions metadata reconciler, serialized by the monitor workflow.

The SHA check limits this release's own writes; it cannot constrain arbitrary
code already holding actions:write. Ref handoff review and the merge gate remain
separate controls. Renovate no longer groups the monitor (renovate/instance.json
excludes it); a monitor ref change outside the handoff needs CODEOWNER approval.

Runs/jobs metadata only, never executable observed content:
https://docs.github.com/en/rest/actions/workflow-runs
https://docs.github.com/en/rest/actions/workflow-jobs
"""

from datetime import datetime, timedelta, timezone
import json
import os
import re
import time
import urllib.parse

from . import alerts, callers, config, context, gate, plan, squat, status

# tools/README.md, "Expected host jobs". azure.PIN_JOBS also names deploy;
# PR8 must settle that file's {host, deploy} compatibility set.
EXPECTED = {"ph-" + name + ".yml": frozenset({"host"}) for name in
            ("ops", "power", "cost-guard", "teardown", "rotate-age", "selftest")}
EXPECTED.update({"ph-deploy.yml": frozenset({"host", "deploy"}),
                 "ph-restore.yml": frozenset({"rebuild", "restore"}),
                 "ph-vault-move.yml": frozenset({"fence", "verify"}),
                 "ph-move.yml": frozenset({"prepare", "fence", "restore", "authorize", "release-source", "cutover", "decommission"}),
                 **{name: frozenset() for name in ("ph-backup-verify.yml", "ph-plan.yml", "ph-tailnet-import.yml", "ph-host-monitor.yml")}})
OPS = frozenset({"ph-ops.yml", "ph-power.yml", "ph-cost-guard.yml"})
PRODUCTION = frozenset({"ph-deploy.yml", "ph-restore.yml", "ph-move.yml", "ph-vault-move.yml", "ph-teardown.yml", "ph-rotate-age.yml", "ph-selftest.yml"})
# Only these files hold a host group; the jobs of any other run are never read.
HOSTED = OPS | PRODUCTION
ACTIVE = frozenset({"queued", "pending", "waiting", "in_progress"})
PENDING = frozenset({"queued", "pending", "waiting"})
JOB = re.compile(r"^(target-[a-z0-9-]+|run) / ([a-z-]+)$")
# Issue 107: an automatic ph-power stop title ends " session-<start run id>"
# (callers.SESSION_SUFFIX); ops.SESSION is the same pattern. A title whose
# session fails the pattern does not parse, so it never counts as coverage.
NAME = re.compile(r"^(ph-[a-z-]+) ([a-z0-9-]+) (start|stop|run)(?: session-([1-9][0-9]{0,19}))?$")
MAX_STOP_ATTEMPTS = 3
# The monitor holds its concurrency group while it waits for its own latch job.
LATCH_WAITS = 4
EVENTS = ("schedule", "workflow_dispatch", "push")


def now():
    return datetime.now(timezone.utc)


def instant(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timezone required")
    return result.astimezone(timezone.utc)


def moment(job, key, default):
    try:
        return instant(job[key])
    except (KeyError, AttributeError, TypeError, ValueError):
        return default


def setting(target, key, default=None):
    # Local mirror of ops.setting/configured (:65-83); no ops module dependency.
    values = config.instance()
    if key in values:
        return values[key]
    try:
        return config.load(f"config/host-{target}.tfvars.json").get(key, default)
    except config.ConfigError:
        return default


def run_name(run):
    match = NAME.fullmatch(run.get("display_title", ""))
    return match.groups() if match else None


def filename(run):
    path = run.get("path", "")
    return path[len(".github/workflows/"):] if isinstance(path, str) and path.startswith(".github/workflows/") else ""


def dynamic(run):
    return run.get("event") == "dynamic" and str(run.get("path", "")).startswith("dynamic/")


def mapped(run, job, targets):
    match = JOB.fullmatch(job.get("name", ""))
    name = run_name(run)
    if not match or not name:
        return set(targets)
    if match[1].startswith("target-"):
        # A caller job names its target. One that is not active, such as a fenced one, says nothing about the others:
        # its green stop is no stop of them, and its cancelled stop is no reason to stop them (issue 200).
        return {match[1][7:]} & set(targets)
    return {name[1]} if name[1] in targets else set(targets)


def resolved(run, job, targets):
    # The one target a job is known to hold, or None. mapped() falls back to
    # every target, which suits alerts and queue accounting but must never
    # authorise a cancellation: a push ph-deploy title renders no target and
    # its jobs are "run / <job>", so its target is only known at runtime.
    match = JOB.fullmatch(job.get("name", ""))
    if not match:
        return None
    if match[1].startswith("target-"):
        target = match[1][7:]
    else:
        name = run_name(run)
        target = name[1] if name else None
    return target if target in targets else None


def expected_jobs(run, jobs):
    ids = EXPECTED.get(filename(run), frozenset())
    return [j for j in jobs if (JOB.fullmatch(j.get("name", "")) and JOB.fullmatch(j["name"])[2] in ids)]


class Monitor:
    def __init__(self, *, sleep):
        self.sleep = sleep
        self.instance = os.environ["GITHUB_REPOSITORY"]
        self.lines, self.failures = [], []
        self.targets = plan.active_targets(context.trusted_config_sha())
        if self.targets is None:
            self.targets = []
            self.lines.append("no target on main yet (normal until step A12 of first-install.md is merged)")
        self.runs, self.jobs, self.accepted, self.entries = [], {}, {}, []
        self.attempts = {}
        self.write_enabled = False
        self.default, self.head, self.tree = None, None, None
        self.current = now()
        self.cancelled_ids = set()
        self.power_session = False
        self.read_as = {}
        self.covered, self.overflowed = set(), set()

    def failed(self, label):
        self.failures.append(label)
        self.lines.append(label + ": evidence unavailable")

    def notify(self, kind, target, key, text, *, resolve=False):
        try:
            if resolve:
                alerts.resolve(kind, target, key)
            else:
                alerts.open_or_update(kind, target, key, kind + ": " + target, plan.redact(text))
        except Exception:
            self.failed("notification " + kind)

    def duty(self, label, function):
        try:
            function()
        except Exception:
            self.failed(label)

    def defaults(self):
        # https://docs.github.com/en/rest/repos/repos#get-a-repository
        # https://docs.github.com/en/rest/git/refs#get-a-reference
        path = f"/repos/{self.instance}"
        self.default = gate.rest_get(path)["default_branch"]
        if not isinstance(self.default, str) or not self.default:
            raise ValueError()
        path = f"/repos/{self.instance}/git/ref/heads/{urllib.parse.quote(self.default, safe='')}"
        self.head = gate.rest_get(path)["object"]["sha"]
        if not gate.valid_sha(self.head):
            raise ValueError()
        # https://docs.github.com/en/rest/git/trees
        path = f"/repos/{self.instance}/git/trees/{self.head}?recursive=1"
        tree = gate.rest_get(path)
        if tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
            raise ValueError()
        self.tree = {e["path"] for e in tree["tree"] if e.get("type") == "blob"}

    def before_handoff(self):
        """True until step B6 of the first install: main never had an ops caller, and its configuration trusts no ops ref.

        Both arrive in one pull request, and one could remove both again: then the
        host is no longer stopped, and the missing callers are a failure.
        """
        if self.tree is None or any(".github/workflows/" + basename in self.tree for basename in callers.CALLERS):
            return False
        try:
            refs = config.instance()["workflow_refs"]
            return (isinstance(refs, dict) and not refs.get("ops")
                    and all(plan.never_on_main(self.head, ".github/workflows/" + basename) for basename in callers.CALLERS))
        except Exception:
            return False

    def sha_gate(self):
        if not self.head:
            raise ValueError()
        if self.before_handoff():
            # No ops SHA to compare with, so this monitor writes nothing to Actions.
            self.lines.append("write mode: report-only; main has no ops callers yet (step B6 of first-deploy.md adds them)")
            return
        for basename in callers.CALLERS:
            try:
                data = gate.read_blob(self.instance, self.head, ".github/workflows/" + basename, gate.rest_get)
                self.entries.extend(callers.parse(data.decode("ascii"), basename))
                if basename == "ph-power.yml":
                    self.power_session = callers.binds_session(data.decode("ascii"))
            except Exception:
                self.failed("caller " + basename)
        # Validated by the canonical self step, without OIDC in this job.
        # https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#job-context
        value = json.loads(os.environ["SF_JOB_CONTEXT"])
        shas = {entry.uses.rsplit("@", 1)[1] for entry in self.entries}
        self.write_enabled = value.get("workflow_repository") == callers.SOURCE and value.get("workflow_sha") in shas
        self.lines.append("write mode: " + ("active" if self.write_enabled else "report-only"))
        self.notify("monitor-report-only", "all", "sha", "monitor SHA " + str(value.get("workflow_sha")) + "; ops SHAs " + ", ".join(sorted(shas)), resolve=self.write_enabled)

    def list_runs(self):
        values = {}
        # https://docs.github.com/en/rest/actions/workflow-runs
        for state in ("queued", "pending", "waiting", "in_progress", "completed"):
            query = {"status": state}
            if state == "completed":
                query["created"] = ">=" + (self.current - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
            path = f"/repos/{self.instance}/actions/runs?" + urllib.parse.urlencode(query)
            for run in gate.pages(path, gate.rest_get, key="workflow_runs"):
                if not gate.positive(run.get("id")):
                    raise ValueError()
                values[run["id"]] = run
        return list(values.values())

    def read_jobs(self, run_id, attempts="latest"):
        # https://docs.github.com/en/rest/actions/workflow-jobs
        path = f"/repos/{self.instance}/actions/runs/{run_id}/jobs?filter={attempts}"
        return gate.pages(path, gate.rest_get, key="jobs")

    def jobs_of(self, run):
        if run["id"] not in self.jobs:
            self.jobs[run["id"]] = self.read_jobs(run["id"])
            self.read_as[run["id"]] = (run.get("status"), run.get("run_attempt"))
        return self.jobs[run["id"]]

    def inventory(self):
        self.runs = self.list_runs()
        for run in self.runs:
            if dynamic(run) or filename(run) not in HOSTED:
                continue
            try:
                jobs = self.jobs_of(run)
                expected = expected_jobs(run, jobs)
                if (self.tree is not None and run.get("path") in self.tree and expected
                        and run.get("head_branch") == self.default
                        and run.get("event") in EVENTS):
                    self.accepted[run["id"]] = expected
            except Exception:
                self.failed("jobs run-" + str(run["id"]))
        self.lines.append("dynamic runs: " + str(sum(dynamic(r) for r in self.runs)))
        for target in self.targets:
            accepted = sum(r["id"] in self.accepted and target in self.targets_of(r, self.accepted[r["id"]]) for r in self.runs)
            ignored = sum(not dynamic(r) and filename(r) in HOSTED and r["id"] not in self.accepted and target in self.targets_of(r, self.jobs.get(r["id"], [])) for r in self.runs)
            self.lines.append(f"{target}: accepted {accepted}, ignored {ignored}, pending {self.pending(target, self.runs)}")

    def targets_of(self, run, jobs):
        return set().union(*(mapped(run, job, self.targets) for job in jobs)) if jobs else set(self.targets)

    def pending(self, target, runs):
        return sum(r.get("status") in PENDING and not dynamic(r) and filename(r) in HOSTED and target in self.targets_of(r, self.jobs.get(r["id"], [])) for r in runs)

    def equivalent(self, runs, basename, target, after, action=None):
        """True when a later run covers the operation; a completed stop only if it succeeded for target.

        A stop that names a session never covers one that names none: it can
        succeed without a stop, because its session is over or was never opened.
        """
        for run in runs:
            if dynamic(run) or filename(run) != basename or run.get("head_branch") != self.default or run.get("event") not in EVENTS:
                continue
            if instant(run["created_at"]) <= after:
                continue
            expected = expected_jobs(run, self.jobs_of(run))
            name = run_name(run)
            # A scheduled all-target caller covers every target even when the
            # jobs response has not yet exposed all its target jobs. Cancelled
            # jobs themselves still map individually for their retry requests.
            covers_all = name and name[1] in ("all", "push")
            if not expected or not covers_all and target not in self.targets_of(run, expected):
                continue
            if action is None:
                return True
            if not name or name[2] != action or name[3] is not None:
                continue
            mine = [j for j in expected if target in mapped(run, j, self.targets)]
            if run.get("status") != "completed" or mine and all(j.get("conclusion") == "success" for j in mine):
                return True
        return False

    def fresh_runs(self):
        # Re-read immediately before every dispatch. Job concurrency serializes
        # monitors; only the Actions runs list provides cross-run deduplication.
        # The jobs of a completed attempt no longer change, so they are kept.
        fresh = self.list_runs()
        for observed in fresh:
            if observed.get("status") != "completed" or self.read_as.get(observed["id"]) != ("completed", observed.get("run_attempt")):
                self.jobs.pop(observed["id"], None)
            if observed.get("status") in PENDING and not dynamic(observed) and filename(observed) in HOSTED:
                self.jobs_of(observed)
        return fresh

    def dispatch(self, basename, target, cancelled):
        """Request one operation again unless a later run covers the newest cancelled run of it."""
        action = "stop" if basename == "ph-power.yml" else None
        # What covers the newest covers the older ones. Each cancelled stop is a new
        # request, so failures before it use none of its attempts.
        after = max(instant(value) for value in cancelled)
        # The listing of this pass can show that nothing is due; only a fresh one may lead to a write.
        for fresh in (False, True):
            runs = self.fresh_runs() if fresh else self.runs
            # This stop names no session, so it would end whatever a later start began.
            start = self.start_since(runs, target, after) if action else None
            if start == "succeeded" or self.equivalent(runs, basename, target, after, action):
                self.covered.add(target)
                self.notify("stop-outstanding", target, basename, "", resolve=True)
                return
            if start == "active":
                self.lines.append(f"{target}: cancelled stop {basename} held back; a later start is in flight")
                return
            if start == "failed":
                self.lines.append(f"{target}: cancelled stop {basename} not repeated; a later start did not succeed")
                self.notify("stop-outstanding", target, basename, "a start requested after the cancelled stop did not succeed, and the host may be running; "
                            "the cancelled stop is not repeated: request a stop or a start; ph-ops backstop remains")
                return
            attempts = sum(outcome == "failed" and counted for _, outcome, counted in self.stop_runs(runs, target, None, after)) if action else 0
            if attempts >= MAX_STOP_ATTEMPTS:
                self.lines.append(f"{target}: cancelled stop {basename} failed {attempts} times; no dispatch")
                self.notify("stop-outstanding", target, basename, f"the retry of a cancelled stop failed {attempts} times; ph-ops backstop remains")
                return
        self.lines.append(f"{target}: outstanding stop {basename}")
        inputs = {"target": target}
        if action:
            inputs["action"] = action
        sent = False
        try:
            sent = self.send(basename, target, inputs, runs)
        finally:
            self.notify("stop-outstanding", target, basename, "No later equivalent run: " + basename, resolve=sent)

    def send(self, basename, target, inputs, fresh):
        """Dispatch and return True, or return False when the queue is full or this monitor only reports."""
        if self.pending(target, fresh) >= 100:
            self.overflowed.add(target)
            self.notify("queue-overflow", target, "queue", "100 pending runs; stop remains outstanding")
            self.lines.append(target + ": queue overflow; stop outstanding")
            return False
        if not self.write_enabled:
            return False
        # https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event
        path = f"/repos/{self.instance}/actions/workflows/{basename}/dispatches"
        context.github(path, "POST", {"ref": self.default, "inputs": inputs})
        self.lines.append(f"{target}: dispatched {basename} stop" + (" session-" + inputs["session"] if "session" in inputs else ""))
        self.covered.add(target)
        return True

    def queue_alerts(self):
        # Stop kinds and sessions share one queue alert per target, so it closes
        # only when no request of this pass met a full queue.
        for target in sorted(self.covered - self.overflowed):
            self.notify("queue-overflow", target, "queue", "", resolve=True)

    def stop_runs(self, runs, target, session, after, deadline=None):
        """Accepted ph-power stop runs bound to one session (None: to no session), with their outcome.

        A run is bound when its title names the session and it was requested at
        the deadline or later, or when it names no session and was created
        after the start (an operator or legacy stop).
        A stop bound to another session never counts. Returns (run, outcome,
        counted) with outcome "active", "verified" or "failed"; counted marks
        a failure that uses one of the session's attempts.
        """
        result = []
        for run in runs:
            if (dynamic(run) or filename(run) != "ph-power.yml" or run.get("head_branch") != self.default
                    or run.get("event") not in EVENTS or self.tree is None or run.get("path") not in self.tree):
                continue
            name = run_name(run)
            if not name or name[2] != "stop" or name[3] not in (None, session):
                continue
            created = instant(run["created_at"])
            if created <= after if name[3] is None else created < deadline:
                continue
            expected = expected_jobs(run, self.jobs_of(run))
            if name[1] not in ("all", "push") and expected and target not in self.targets_of(run, expected):
                continue
            mine = [j for j in expected if target in mapped(run, j, self.targets)]
            if not expected and name[1] not in (target, "all", "push"):
                continue
            if run.get("status") in ACTIVE or any(j.get("status") in ACTIVE for j in mine):
                outcome = "active"
            elif mine and all(j.get("conclusion") == "success" for j in mine):
                outcome = "verified"
            else:
                outcome = "failed"
            # A cancelled run (queue overflow, or an operator cancel) with no
            # host job that concluded otherwise is retried but uses no attempt,
            # so overflow never exhausts the bound; send() withholds the retry
            # while the queue is full.
            cancelled = run.get("conclusion") == "cancelled" and all(j.get("conclusion") in (None, "cancelled") for j in mine)
            result.append((run, outcome, (name[3] == session or not self.power_session) and not cancelled))
        return result

    def stop_session(self, target, start, since, begin, deadline):
        """Stop one start's session; only failures after since, the newest start, use its attempts.

        begin and deadline belong to the newest attempt of the start that is due.
        A stop for an earlier attempt can have ended before this one began.
        """
        session = str(start["id"])
        key = "session-" + session
        for fresh in (False, True):  # as in dispatch
            runs = self.fresh_runs() if fresh else self.runs
            bound = self.stop_runs(runs, target, session, begin, deadline)
            active = [run for run, outcome, _ in bound if outcome == "active"]
            verified = [run for run, outcome, _ in bound if outcome == "verified"]
            attempts = sum(outcome == "failed" and counted and instant(run["created_at"]) > since for run, outcome, counted in bound)
            if verified:
                self.covered.add(target)
                self.lines.append(f"{target}: session-{session} stop verified run-{verified[0]['id']}")
                self.notify("stop-outstanding", target, key, "", resolve=True)
                return
            if active:
                self.covered.add(target)
                self.lines.append(f"{target}: session-{session} stop in flight run-{active[0]['id']}")
                return
            if attempts >= MAX_STOP_ATTEMPTS:
                self.lines.append(f"{target}: session-{session} stop failed {attempts} times; no dispatch")
                self.notify("stop-outstanding", target, key, f"automatic stop for session {session} failed {attempts} times; ph-ops backstop remains")
                return
        self.lines.append(f"{target}: outstanding stop session-{session}, attempt {attempts + 1} of {MAX_STOP_ATTEMPTS}")
        # A stop job that failed only a duty (pre-stop backup, tag refresh, backup
        # window) still deallocated; its retry reports "already deallocated",
        # succeeds and resolves this alert. The monitor reads no receipts.
        note = "" if not attempts else "; a failed attempt can still have deallocated after a failed backup, and the retry then reports already deallocated"
        self.notify("stop-outstanding", target, key, f"automatic stop for session {session}: attempt {attempts + 1} of {MAX_STOP_ATTEMPTS}" + note)
        inputs = {"target": target, "action": "stop"}
        if self.power_session:
            inputs["session"] = session
        else:
            self.lines.append(target + ": ph-power caller predates session binding; run bootstrap again to restage its header")
        self.send("ph-power.yml", target, inputs, runs)

    def cancellations(self):
        for run in self.runs:
            jobs = self.accepted.get(run["id"], [])
            if run.get("status") != "completed":
                continue
            cancelled = [job for job in jobs if job.get("conclusion") == "cancelled"]
            if not cancelled:
                continue
            name = run_name(run)
            operation = name[2] if name else "unknown"
            for target in sorted(self.targets_of(run, cancelled)):
                self.notify("host-run-cancelled", target, "run-" + str(run["id"]), str(run.get("html_url", "")) + "; requested " + operation)
                self.lines.append(f"{target}: cancelled run-{run['id']} requested {operation}")

    def redispatch(self):
        outstanding = {}
        for run in self.runs:
            basename = filename(run)
            jobs = self.accepted.get(run["id"], [])
            name = run_name(run)
            if run.get("status") != "completed" or basename not in OPS or basename == "ph-power.yml" and (not name or name[2] != "stop"):
                continue
            if basename == "ph-power.yml" and name[3] is not None:
                # scheduled_target owns session stops, retries included.
                continue
            cancelled = [job for job in jobs if job.get("conclusion") == "cancelled"]
            if not cancelled:
                continue
            for target in self.targets_of(run, cancelled):
                outstanding.setdefault((target, basename), []).append(run.get("created_at"))
        for (target, basename), created in sorted(outstanding.items()):
            self.duty("redispatch " + target, lambda: self.dispatch(basename, target, created))

    def scheduled(self):
        for target in self.targets:
            self.duty("scheduled stop " + target, lambda: self.scheduled_target(target))

    def start_since(self, runs, target, after):
        """The best outcome of the ph-power starts of target created since after: "succeeded", "active", "failed" or None."""
        outcomes = set()
        for run in runs:
            name = run_name(run)
            if (dynamic(run) or filename(run) != "ph-power.yml" or not name or name[2] != "start" or name[1] not in (target, "all")
                    or run.get("head_branch") != self.default or run.get("event") not in EVENTS or instant(run["created_at"]) < after):
                continue
            if self.started(run, target, expected_jobs(run, self.jobs_of(run))):
                outcomes.add("succeeded")
            else:
                outcomes.add("failed" if run.get("status") == "completed" else "active")
        return next((outcome for outcome in ("succeeded", "active", "failed") if outcome in outcomes), None)

    def started(self, run, target, jobs):
        """True for a ph-power start whose host job succeeded for this very target."""
        name = run_name(run)
        if filename(run) != "ph-power.yml" or not name or name[2] != "start" or name[1] not in (target, "all"):
            return False
        # A start of all targets fails as a run when one target fails, and stays
        # active until the last one ends, so there only the job of target counts.
        if name[1] != "all" and (run.get("status") != "completed" or run.get("conclusion") != "success"):
            return False
        return any(j.get("conclusion") == "success" and resolved(run, j, self.targets) == target for j in jobs)

    def ran(self, run, target):
        """The host jobs of a ph-power start that ran for this very target and ended, with any conclusion, from all its attempts."""
        name = run_name(run)
        if filename(run) != "ph-power.yml" or not name or name[2] != "start" or name[1] not in (target, "all"):
            return []
        # A job cancelled in the queue or refused before it ran never got a runner; without that field, assume that it ran.
        return [j for j in self.all_attempts(run) if j.get("conclusion") and (j.get("runner_id", True) or j.get("steps"))
                and resolved(run, j, self.targets) == target]

    def all_attempts(self, run):
        """The accepted host jobs of a run and of its earlier attempts, which share its run id."""
        jobs = self.accepted.get(run["id"], [])
        if not jobs or (run.get("run_attempt") or 1) == 1:
            return jobs
        if run["id"] not in self.attempts:
            try:
                self.attempts[run["id"]] = expected_jobs(run, self.read_jobs(run["id"], "all"))
            except Exception:
                # The newest attempt still gets its stop.
                self.failed("earlier attempts run-" + str(run["id"]))
                self.attempts[run["id"]] = jobs
        return self.attempts[run["id"]]

    def scheduled_target(self, target):
        if config.always_on(target):
            self.lines.append(target + ": always-on: no session stop")
            try:
                alerts.resolve_superseded("stop-outstanding", target, "session-", text="Resolved: this host is always-on, so no session stops it.")
            except Exception:
                self.failed("notification stop-outstanding")
            return
        starts = [r for r in self.runs if self.started(r, target, self.accepted.get(r["id"], []))]
        succeeded = bool(starts)
        # A start that failed after the boot leaves a running host. Only its receipts
        # tell whether it opened a session, and ph-power reads them (ops.session_state).
        if self.power_session:
            starts = [r for r in self.runs if r in starts or self.ran(r, target)]
        if not starts:
            return
        starts.sort(key=lambda r: instant(r["run_started_at"]))
        since = instant(starts[-1]["run_started_at"])
        # A start of a VM that already runs opens no new session (issue 58), and run
        # metadata cannot tell it from a new boot. So every start keeps its own
        # deadline until a stop is verified for it: ph-power skips the stop of a
        # session that is over, and that run verifies it. A caller that predates
        # session binding would stop the host for any of them: newest start only.
        if not self.power_session:
            starts = starts[-1:]
        # Close the stop-outstanding alerts of sessions no longer tracked here. A
        # failed start may have opened no session, so it supersedes none.
        if succeeded:
            try:
                alerts.resolve_superseded("stop-outstanding", target, "session-", *("session-" + str(r["id"]) for r in starts))
            except Exception:
                self.failed("notification stop-outstanding")
        for start in starts:
            self.duty(f"scheduled stop {target} session-{start['id']}", lambda: self.scheduled_session(target, start, since))

    def scheduled_session(self, target, start, since):
        # All attempts of a start share its run id, so its session, but each can
        # have booted the VM: each has its own deadline. The unbound stop of a
        # caller that predates session binding follows the newest attempt only.
        jobs = self.ran(start, target) if self.power_session else []
        jobs = jobs or [j for j in self.accepted[start["id"]] if target in mapped(start, j, self.targets)]
        try:
            value = setting(target, "daily_run_hours")
            if value is None:
                self.lines.append(target + ": missing daily_run_hours; using hard cap 14")
                value = 14
            hours = min(14, plan.positive(value))
        except ValueError:
            hours = 14
            self.lines.append(target + ": invalid daily_run_hours; using hard cap 14")
        due = []
        for job in jobs:
            # The host job start is nearer the receipt's stop_due_at than the run
            # start, which can precede a long wait in the concurrency queue. GitHub
            # copies a job that an attempt does not repeat: same started_at, new created_at.
            created = moment(job, "created_at", instant(start["run_started_at"]))
            began = moment(job, "started_at", created)
            if self.current >= began + timedelta(hours=hours):
                due.append((began + timedelta(hours=hours), min(created, began)))
        if due:
            deadline, begin = max(due)
            self.stop_session(target, start, since, begin, deadline)

    def reaper(self):
        for target in self.targets:
            self.duty("reaper " + target, lambda: self.reap_target(target))

    def reap_target(self, target):
        hold = setting(target, "approval_hold_minutes", 60)
        if type(hold) is not int or not 15 <= hold <= 240:
            self.lines.append(target + ": invalid approval_hold_minutes; no reaping")
            return
        threshold = self.current - timedelta(minutes=hold)
        blockers = [r for r in self.runs if r["id"] in self.accepted and filename(r) in OPS
                    and r.get("status") in ("queued", "pending") and instant(r["created_at"]) <= threshold
                    and target in self.targets_of(r, self.accepted[r["id"]])]
        if not blockers:
            return
        for run in self.runs:
            if (run["id"] in self.cancelled_ids or run["id"] not in self.accepted or filename(run) not in PRODUCTION
                    or run.get("status") != "waiting"):
                continue
            waiting = [j for j in self.accepted[run["id"]] if j.get("status") == "waiting" and target in mapped(run, j, self.targets)]
            if not waiting:
                self.lines.append(f"{target}: run-{run['id']} no waiting expected job")
                continue
            known = [j for j in waiting if resolved(run, j, self.targets) == target]
            try:
                times = [instant(j["created_at"]) for j in known or waiting]
            except Exception:
                self.lines.append(f"{target}: run-{run['id']} waiting job created_at unavailable")
                continue
            if min(times) > threshold:
                continue
            if not known:
                # Report only: the run may hold another target's group.
                self.lines.append(f"{target}: run-{run['id']} target not resolved as {target}; report only")
                continue
            if not self.write_enabled:
                continue
            # https://docs.github.com/en/rest/actions/workflow-runs#cancel-a-workflow-run
            path = f"/repos/{self.instance}/actions/runs/{run['id']}/cancel"
            try:
                context.github(path, "POST")
                self.cancelled_ids.add(run["id"])
                text = "re-dispatch after approving promptly"
                self.lines.append(f"{target}: reaped run-{run['id']}")
            except Exception as exc:
                text = "cancel refused: " + str(getattr(exc, "code", "unavailable"))
                self.failures.append("cancel refused")
                self.lines.append(f"{target}: run-{run['id']} " + text)
            self.notify("approval-hold-cancelled", target, "run-" + str(run["id"]), text)

    def squat_check(self):
        for run in self.runs:
            if dynamic(run) or run.get("status") not in ACTIVE:
                continue
            data, accepted = None, True
            path = run.get("path")
            if self.tree is None or path not in self.tree:
                accepted = False
            elif run.get("head_branch") != self.default:
                try:
                    data = gate.read_blob(self.instance, run["head_sha"], path, gate.rest_get)
                except Exception:
                    accepted = False
                try:
                    default = gate.read_blob(self.instance, self.head, path, gate.rest_get)
                except Exception:
                    default = None
                if accepted:
                    accepted = squat.accepted(path, data, default, gate.rest_get)
            if not accepted:
                text = str(run.get("html_url", "")) + "; " + str(path) + "; branch " + str(run.get("head_branch")) + "; " + squat.diagnostics(data)
                self.notify("group-squat-suspect", "all", "run-" + str(run["id"]), text)
                self.lines.append("squat suspect run-" + str(run["id"]) + ": " + str(path))
                self.accepted.pop(run["id"], None)

    def integrity(self):
        if not self.head:
            raise ValueError()
        if not gate.window_open(self.instance, gate.rest_get, ref=self.head):
            self.lines.append("merge gate window closed (display only)")
            self.close_gate_alert()
            return
        body = plan.gate_report(self.instance, self.head, gate.rest_get)
        self.notify("merge-gate-missing", "all", "gate", body)
        self.lines.append(body)
        try:
            positive = gate.gate_missing(self.instance, gate.rest_get, ref=self.head)
        except Exception:
            # Own evidence unavailability takes precedence over a failed latch with no status.
            self.lines.append("latch evidence unavailable: runner or evidence error")
            return
        clearance = gate.parse_clearance(context.gate_clearance_text())
        if not positive or clearance is None:
            self.lines.append("latch evidence: positive gate evidence or valid clearance absent")
            return
        # https://docs.github.com/en/rest/actions/workflow-jobs
        # https://docs.github.com/en/rest/commits/statuses
        try:
            latch = None
            for attempt in range(LATCH_WAITS + 1):
                jobs = self.read_jobs(int(os.environ["GITHUB_RUN_ID"]))
                matches = [j for j in jobs if re.fullmatch(r"(?:(?:run|target-[a-z0-9-]+) / )?latch", j.get("name", ""))]
                if len(matches) != 1:
                    break
                latch = matches[0]
                if latch.get("status") == "completed":
                    break
                if attempt < LATCH_WAITS:
                    self.sleep(30)
            statuses = gate.latch_statuses(self.instance, clearance["anchor"], gate.rest_get)
            if latch and latch.get("status") == "completed" and latch.get("conclusion") == "failure" and not statuses:
                self.notify("latch-write-failed", "all", "gate", "latch job failed and no latch status exists; a failed POST (exit 1) and an evaluation error (exit 2) cannot be told apart without execution output")
                self.lines.append("latch job failure and empty statuses")
            else:
                self.lines.append("latch evidence: " + (str(latch.get("conclusion") or "still running") if latch else "missing") + "; statuses " + str(len(statuses)))
        except Exception:
            self.lines.append("latch evidence unavailable: runner or evidence error")

    def close_gate_alert(self):
        """Close merge-gate-missing once the receipt is on main and no latch or unfit clearance refuses logins.

        A login also checks the commit history, which this job may not read; the closing text says so.
        """
        try:
            receipt = gate.read_receipt(self.instance, self.head, gate.rest_get)
            refused = gate.latched_without_history(self.instance, context.gate_clearance_text(), receipt, gate.rest_get, ref=self.head)
        except ValueError:
            refused = True
        if refused:
            self.lines.append("logins still refuse merge-gate-missing (normal only before step A11 of first-install.md): rulesets receipt absent, clearance unfit or latch set; an open alert stays open")
            return
        alerts.resolve("merge-gate-missing", "all", "gate", "Resolved: the merge gate is as configured and no latch is set. "
                       "If a login still refuses with merge-gate-missing, run `sf-bootstrap.sh gate-clear`.\n\n"
                       "If this alert listed commits, review them: open the edit history of this issue to see them.")

    def run(self):
        self.duty("default branch", self.defaults)
        self.duty("SHA gate", self.sha_gate)
        self.duty("Actions inventory", self.inventory)
        self.duty("squat detection", self.squat_check)
        self.duty("cancellation alerts", self.cancellations)
        self.duty("stop reconciliation", self.redispatch)
        self.duty("scheduled stop", self.scheduled)
        self.duty("queue alerts", self.queue_alerts)
        self.duty("approval reaper", self.reaper)
        self.duty("integrity", self.integrity)
        self.duty("status update", lambda: status.update("ph-host-monitor.yml", "all", plan.redact("\n".join(self.lines))))
        if self.failures:
            raise context.WorkflowError("monitor-incomplete", ", ".join(self.failures))


def main(*, sleep=None):
    context.trusted_config_sha()
    Monitor(sleep=time.sleep if sleep is None else sleep).run()

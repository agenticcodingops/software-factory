"""Verify the deployed digest and record the evidence from each command."""
from datetime import datetime, timezone
import importlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time

from . import alerts

gate = importlib.import_module("gate-result")
SCHEMA = gate.ROOT / "factory/schemas/post-deploy.v1.json"
DIGEST = r"sha256:[0-9a-f]{64}"
TARGET = r"[a-z0-9][a-z0-9-]{0,30}"
LIMITS = dict(smoke_attempts=(1, 20), smoke_interval_seconds=(1, 300),
              smoke_timeout_seconds=(1, 600), rollback_timeout_seconds=(1, 3600),
              bake_seconds=(0, 3600), bake_interval_seconds=(5, 600))

COMMAND_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
TERM_GRACE = 2
KILL_WAIT = 5
# Leave five minutes of the six-hour hosted job for checkout, recording and upload.
COMMAND_BUDGET = 355 * 60


def check_budget(config):
    attempts = config["smoke_attempts"]
    probe = config["smoke_timeout_seconds"] + TERM_GRACE + KILL_WAIT
    warmup = attempts * probe + (attempts - 1) * config["smoke_interval_seconds"]
    # A probe started just before the deadline can finish after it. A final probe then runs.
    bake = config["bake_seconds"] + 2 * probe if config["bake_seconds"] else 0
    rollback = config["rollback_timeout_seconds"] + TERM_GRACE + KILL_WAIT
    gate.require(warmup + bake + rollback <= COMMAND_BUDGET, "timings exceed job budget")


def validate(config):
    for key in ("artifact_digest", "previous_digest"):
        gate.require(re.fullmatch(DIGEST, config[key]), "invalid digest")
    gate.require(config["artifact_digest"] != config["previous_digest"], "equal digests")
    gate.require(re.fullmatch(TARGET, config["target"]), "invalid target")
    for key in ("smoke_command", "rollback_command"):
        gate.require(config[key].strip(), "empty command")
    for key, (low, high) in LIMITS.items():
        n = config[key]
        gate.require(type(n) is int and low <= n <= high, "invalid " + key)
    check_budget(config)
    for key in ("open_alert", "fail_job_on_failure"):
        gate.require(type(config[key]) is bool, "invalid " + key)


def signal_session(session, sig):
    """Signal live members, including commands that made their own process group."""
    live = False
    for entry in Path("/proc").glob("[0-9]*"):
        pid = int(entry.name)
        try:
            if os.getsid(pid) != session:
                continue
            # Pin the process before inspecting it again. Never signal a recycled PID.
            fd = os.pidfd_open(pid)
            try:
                fields = (entry / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()
                if int(fields[3]) == session and fields[0] not in ("Z", "X"):
                    signal.pidfd_send_signal(fd, sig)
                    live = True
            finally:
                os.close(fd)
        except (FileNotFoundError, ProcessLookupError):
            continue
    return live


def stop_session(child, timed_out):
    if timed_out:
        signal_session(child.pid, signal.SIGTERM)
        time.sleep(TERM_GRACE)
    deadline = time.monotonic() + KILL_WAIT
    while signal_session(child.pid, signal.SIGKILL):
        gate.require(time.monotonic() < deadline, "command session did not stop")
        time.sleep(0.02)
    child.wait()


def job_log(stream):
    # Replay both streams on one runner channel. Only the parent knows the marker.
    size = os.fstat(stream.fileno()).st_size
    if size:
        token = secrets.token_hex(32)
        print(f"::stop-commands::{token}", flush=True)
        try:
            offset = 0
            while offset < size:
                chunk = os.pread(stream.fileno(), min(size - offset, 65536), offset)
                if not chunk:
                    break
                sys.stdout.buffer.write(chunk)
                offset += len(chunk)
        finally:
            print(f"\n::{token}::", flush=True)


def execute(config, phase, attempt):
    role = "rollback" if phase == "rollback" else "smoke"
    secret = "SF_" + role.upper() + "_SECRET"
    env = {"PATH": COMMAND_PATH, secret: os.environ.get(secret, ""), "SF_PHASE": phase, "SF_ATTEMPT": str(attempt)}
    for key in ("artifact_digest", "previous_digest", "target"):
        env["SF_" + key.upper()] = config[key]
    scratch = os.environ["RUNNER_TEMP"]
    timeout = config[role + "_timeout_seconds"]
    with tempfile.TemporaryDirectory(dir=scratch) as home, tempfile.TemporaryFile(dir=scratch) as log:
        env["HOME"] = home
        child = subprocess.Popen(["/bin/bash", "-euo", "pipefail", "-c", config[role + "_command"]],
                                 env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=subprocess.STDOUT)
        start = time.monotonic()
        timed_out = False
        try:
            code = child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            code = 124
        finally:
            duration = time.monotonic() - start
            stop_session(child, timed_out)
            job_log(log)
    return dict(phase=phase, attempt=attempt, exit_code=code, timed_out=timed_out,
                duration_s=round(duration, 6), bake_elapsed_s=0)


def smoke(config, clock=time.monotonic, sleep=time.sleep):
    validate(config)
    rows = []
    for n in range(1, config["smoke_attempts"] + 1):
        if n > 1:
            sleep(config["smoke_interval_seconds"])
        rows.append(execute(config, "warmup", n))
        if rows[-1]["exit_code"] == 0:
            break
    if needs_rollback(rows):
        return rows
    start = clock()
    elapsed = 0
    n = 0
    while elapsed < config["bake_seconds"]:
        sleep(min(config["bake_interval_seconds"], max(0, start + config["bake_seconds"] - clock())))
        elapsed = clock() - start
        n += 1
        row = execute(config, "bake", n)
        row["bake_elapsed_s"] = elapsed
        rows.append(row)
        if needs_rollback(rows):
            break
    return rows


def needs_rollback(rows):
    return rows[-1]["exit_code"] != 0


def summarize(config, attempts):
    phases = {}
    for phase in ("warmup", "bake", "rollback"):
        phases[phase] = [a for a in attempts if a["phase"] == phase]
        for n, row in enumerate(phases[phase], 1):
            gate.require(row["attempt"] == n and (not row["timed_out"] or row["exit_code"] == 124),
                         "contradictory attempt")
            gate.require(math.isfinite(row["duration_s"]) and math.isfinite(row["bake_elapsed_s"]),
                         "invalid duration")
            timeout = config["rollback_timeout_seconds" if phase == "rollback" else "smoke_timeout_seconds"]
            if row["timed_out"]:
                gate.require(row["duration_s"] >= timeout, "timeout before deadline")
            else:
                # wait() can return late if the runner is busy.
                gate.require(row["duration_s"] <= timeout + 5, "command exceeded deadline")
            if phase != "bake":
                gate.require(row["bake_elapsed_s"] == 0, "unexpected bake time")
    warm, bake, rollback = phases.values()
    gate.require(warm and attempts == warm + bake + rollback, "missing or unordered attempts")
    gate.require(len(warm) <= config["smoke_attempts"] and all(a["exit_code"] for a in warm[:-1]),
                 "invalid warmup")
    failed = needs_rollback(warm)
    if failed:
        gate.require(len(warm) == config["smoke_attempts"] and not bake, "unfinished warmup")
    elapsed = 0
    for row in bake:
        gate.require(not failed and elapsed < config["bake_seconds"] and
                     row["bake_elapsed_s"] >= min(config["bake_seconds"], elapsed + config["bake_interval_seconds"]),
                     "invalid bake")
        elapsed = row["bake_elapsed_s"]
        failed = row["exit_code"] != 0
    gate.require(failed or elapsed >= config["bake_seconds"], "unfinished bake")
    gate.require(len(rollback) == int(failed), "missing or unexpected rollback")
    code = rollback[0]["exit_code"] if rollback else None
    def counts(rows):
        return f"{sum(row['exit_code'] == 0 for row in rows)} passed / {len(rows)} total"
    return dict(warmup=counts(warm), bake=counts(bake), rollback=dict(invoked=failed, exit_code=code),
                result=("rollback-failed" if code else "rolled-back") if failed else "passed")


def record(config, attempts):
    data = {k: config[k] for k in (*LIMITS, "artifact_digest", "previous_digest", "target", "environment")}
    return dict(data, attempts=attempts, **summarize(data, attempts))


def check_record(data):
    check_budget(data)
    gate.require(data["artifact_digest"] != data["previous_digest"], "equal digests")
    for key, value in summarize(data, data["attempts"]).items():
        gate.require(data[key] == value, "contradictory " + key)


def check(data):
    gate.shape(data, json.loads(SCHEMA.read_text()), "post-deploy")
    check_record(data["post_deploy"])


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        for key, value in values.items():
            stream.write(f"{key}={value}\n")


def alert():
    env = os.environ
    digest, previous, target = (env[key] for key in ("SF_DIGEST", "SF_PREVIOUS", "SF_TARGET"))
    target = target if re.fullmatch(TARGET, target) else "all"
    key = digest[7:] if re.fullmatch(DIGEST, digest) else "run-" + env["GITHUB_RUN_ID"]
    result = env["SF_RESULT"]
    kind = "rollback-failed" if result == "rollback-failed" else "post-deploy-failed"
    message = result or "No result. A person must look at the target now. Rollback is unconfirmed."
    url = env["GITHUB_SERVER_URL"] + "/" + env["GITHUB_REPOSITORY"] + "/actions/runs/" + env["GITHUB_RUN_ID"]
    digests = [d if re.fullmatch(DIGEST, d) else "invalid digest" for d in (digest, previous)]
    alerts.open_or_update(kind, target, key, "Post-deploy verification for " + target,
                          f"{message}\nTarget: {target}\nDeployed: {digests[0]}\nPrevious: {digests[1]}\n"
                          f"Warm-up: {env['SF_WARMUP'] or 'unknown'}\nBake: {env['SF_BAKE'] or 'unknown'}\n{url}")


def main(stage, path=None):
    if stage == "check":
        check(json.loads(Path(path).read_text(), object_pairs_hook=gate.unique))
        return 0
    if stage == "alert":
        alert()
        return 0
    env = os.environ
    config = json.loads(env["SF_INPUTS"])
    scratch = Path(env["RUNNER_TEMP"])
    state = scratch / "post-deploy-attempts.json"
    if stage == "smoke":
        try:
            validate(config)
        except (KeyError, TypeError, ValueError):
            output(result="invalid")
            return 1
        rows = smoke(config)
        state.write_text(json.dumps(rows))
        output(rollback=str(needs_rollback(rows)).lower())
        return 0
    rows = json.loads(state.read_text())
    if stage == "rollback":
        gate.require(needs_rollback(rows), "unexpected rollback")
        # Claim this execution before invoking the command, including if it gets interrupted.
        with (scratch / "post-deploy-rollback-started").open("x"):
            rows.append(execute(config, "rollback", 1))
        state.write_text(json.dumps(rows))
        return 0
    data = dict(schema_version=1, repository=env["GITHUB_REPOSITORY"], head_sha=env["SF_HEAD"],
                event=env["GITHUB_EVENT_NAME"], run=dict(id=int(env["GITHUB_RUN_ID"]),
                attempt=int(env["GITHUB_RUN_ATTEMPT"]), workflow_ref=env["GITHUB_WORKFLOW_REF"]),
                generated_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                post_deploy=record(config, rows))
    check(data)
    (scratch / "post-deploy.json").write_text(json.dumps(data, indent=2) + "\n")
    info = data["post_deploy"]
    output(result=info["result"], artifact=f"post-deploy-{data['head_sha']}-{config['target']}",
           warmup=info["warmup"], bake=info["bake"], rollback_count=int(info["rollback"]["invoked"]))
    return 0

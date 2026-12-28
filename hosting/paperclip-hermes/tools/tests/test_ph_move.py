"""ph-move: seven phases, the drill flag, the decommission destroy path (brief PR12, section 7 A-D and F.2).

The worlds (fixtures/move/move_world.py over the deploy, restore and teardown fixtures) fake Azure, GitHub (main's
head distinct from the event SHA), run command, Terraform, the Tailscale seams and the clock; Retail Prices and the
subscription read go to a local http.server on 127.0.0.1. The real sfwf code runs above them. A.1 needs git
(check-workflows.py) and lives in its own class.
"""

import contextlib
from datetime import timedelta
import importlib.util
import io
import itertools
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest
from unittest import mock
import uuid

import yaml

TOOLS = Path(__file__).resolve().parents[1]
ROOT = TOOLS.parents[2]
FIXTURES = TOOLS / "tests" / "fixtures"
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(FIXTURES / "move"))
sys.path.insert(0, str(FIXTURES / "ops"))

from sfwf import azure, config, context, deploy, ops, resolve, restore, runcmd, teardown  # noqa: E402
import workflow_policy as policy  # noqa: E402
import move_world as mw  # noqa: E402
import restore_world as rw  # noqa: E402
import world as w  # noqa: E402
from support import Fixture  # noqa: E402

# The base has no move module. Guarded so each named test reports its own failure there and the guards still run.
try:
    from sfwf import move  # noqa: E402
    World, TeardownBase = mw.MoveWorld, mw.MoveTeardownWorld
    BASE_RENAME = move.rename_node
except ImportError:
    move = None

    class World:
        def setup_world(self):
            raise ImportError("sfwf.move is not on this tree")
    TeardownBase = World

WORKFLOW = ROOT / ".github" / "workflows" / "ph-move.yml"
CLI = "python3 -I sf/hosting/paperclip-hermes/tools/sf-workflow.py "
S, KEY = mw.S, w.RUN + "-" + w.ATTEMPT
NAME = r"[a-z0-9][a-z0-9-]{0,30}"
# 6.13, filled in where known (names matched against the target pattern).
FORMS = [r"dispatch ph-move phase=(?:prepare|fence|authorize|release-source|cutover) from_target={n} to_target={n}",
         r"dispatch ph-move phase=(?:prepare|authorize) from_target={n} drill=true drill_target={n}",
         r"dispatch ph-move phase=restore from_target={n} to_target={n} blob=\S+",
         r"dispatch ph-move phase=restore from_target={n} drill=true drill_target={n} blob=\S+",
         r"dispatch ph-move phase=decommission from_target={n} to_target={n} confirm=\S+ confirm_destroy=DESTROY {n}(?: backup_receipt=\S+)?",
         r"dispatch ph-teardown target={n} mode=destroy confirm=\S+ confirm_destroy=DESTROY {n}",
         r"sf-bootstrap\.sh target --drill {n} --apply"]
FORMS = [re.compile(form.format(n=NAME)) for form in FORMS]
# The inherited fixed strings of 6.13 (A.6 allowlist), quoted from their modules at the base.
INHERITED = {
    "azure._guidance(move-prepare)": "run ph-teardown of the destination, then ph-move phase=prepare again",
    "deploy.host_guard line": "host uninitialized: run the approved ph-restore phase=restore",
    "deploy.host_guard guidance": "ph-restore phase=restore",
    "deploy.pin": "re-run the approved deployment; the install is resumable",
    "deploy.run_job": "managed run command failed; re-run the approved workflow",
    "restore.wait_ready": "re-run the approved restore",
    "teardown": "nothing was deleted; dispatch ph-teardown again",
}
WORKFLOW_WORDS = re.compile(r"ph-(?:restore|deploy|move|teardown|ops|vault-move)\b|sf-bootstrap\.sh")


def load_cli():
    spec = importlib.util.spec_from_file_location("ph_move_cli", TOOLS / "sf-workflow.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_bootstrap():
    spec = importlib.util.spec_from_file_location("ph_move_bootstrap", TOOLS.parent / "bootstrap" / "bootstrap.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def edit(text, job, old, new):
    """Replace old with new inside one job of the workflow text (test_ph_vault_move.edit)."""
    start = text.index("\n  " + job + ":\n") + 1
    following = re.search(r"\n  [a-z-]+:\n", text[start + 1:])
    end = start + 1 + following.start() + 1 if following else len(text)
    section = text[start:end]
    if section.count(old) != 1:
        raise AssertionError((job, old))
    return text[:start] + section.replace(old, new) + text[end:]


PUSH_JOB = ("  push:\n    needs: [resolve, cutover]\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n    permissions:\n"
            "      contents: write\n    env:\n      SF_JOB_KIND: hostless\n      SF_IDENTITIES: ''\n      SF_WORKFLOW: ph-move.yml\n"
            "      GITHUB_TOKEN: ${{ github.token }}\n    steps:\n      - run: " + CLI + "self-verify\n")


def append_job(text, block):
    """ph-move has no push job: this helper appends a whole job at the end of the jobs mapping."""
    return text + block


# Each variant: (rule letter recorded at the base, helper, arguments).
VARIANTS = {
    "restore in production": ("j", edit, ("restore", "    environment: restore\n", "    environment: production\n")),
    "prepare in restore": ("k", edit, ("prepare", "    environment: production\n", "    environment: restore\n")),
    "an ops environment": ("k", edit, ("cutover", "    environment: production\n", "    environment: ops\n")),
    "authorize with SF_IDENTITIES ops": ("j", edit, ("authorize", "      SF_IDENTITIES: deploy mint\n", "      SF_IDENTITIES: ops\n")),
    "a push job needing cutover": ("d", append_job, (PUSH_JOB,)),
    "fence without the HOST group": ("c", edit, ("fence", "      group: sf-host-${{ needs.resolve.outputs.target }}\n",
                                                 "      group: sf-other-${{ needs.resolve.outputs.target }}\n")),
    "a host job named differently from its phase": ("c", edit, ("release-source", "  release-source:\n", "  release:\n")),
    "a login job without statuses read": ("r", edit, ("cutover", "      statuses: read\n", "")),
    "CLI move-tailnet in the restore job": ("l", edit, ("restore", CLI + "move-restore\n",
                                                        CLI + "move-restore\n      - run: " + CLI + "move-tailnet\n")),
}
TABLE = {
    "prepare": ("production", "deploy mint", True, 120, ["login deploy --side target", "login mint --side vault",
                "login deploy --side vault", "install age", "install terraform", "move-prepare"]),
    "fence": ("production", "deploy mint", True, 120, ["login deploy --side target", "login mint --side vault", "install age",
              "move-fence"]),
    "restore": ("restore", "deploy restore", False, 330, ["login deploy --side target", "login restore --side vault", "install age",
                "move-restore"]),
    "authorize": ("production", "deploy mint", True, 330, ["login deploy --side target", "login mint --side vault", "install age",
                  "install nmap", "move-authorize"]),
    "release-source": ("production", "deploy", False, 30, ["login deploy --side target", "move-release-source"]),
    "cutover": ("production", "deploy", False, 60, ["login deploy --side target", "move-cutover"]),
    "decommission": ("production", "deploy mint", True, 240, ["login deploy --side target", "login mint --side vault",
                     "login deploy --side vault", "install age", "install terraform", "move-decommission"]),
}
HOST_PERMISSIONS = {"actions": "read", "contents": "read", "id-token": "write", "issues": "write", "pull-requests": "read",
                    "statuses": "read"}


# ---------------------------------------------------------------- A.1 (needs git: check-workflows.py)

class WorkflowGitTests(unittest.TestCase):
    def test_phase_identities_allowlisted(self):
        self.assertTrue(WORKFLOW.exists(), WORKFLOW)
        self.assertEqual(policy.check(WORKFLOW, root=ROOT), [])
        result = subprocess.run([sys.executable, str(TOOLS / "check-workflows.py")], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = WORKFLOW.read_text()
        data = yaml.load(text, Loader=yaml.BaseLoader)
        inputs = data["on"]["workflow_call"]["inputs"]
        self.assertEqual(set(inputs), {"environment", "nonce", "probe_only", "phase", "from_target", "to_target", "drill",
                                       "drill_target", "confirm", "confirm_destroy", "backup_receipt", "blob", "accept_runner_exposure"})
        self.assertFalse([key for key, value in inputs.items() if value.get("required") == "true"])
        jobs = data["jobs"]
        self.assertEqual(set(jobs), {"probe", "resolve", *TABLE})
        self.assertNotIn("contents: write", text)
        self.assertEqual(jobs["resolve"]["permissions"], {"contents": "read"})
        self.assertEqual(jobs["resolve"]["outputs"], {"target": "${{ steps.target.outputs.target }}"})
        self.assertEqual(jobs["resolve"]["steps"][-1]["run"], CLI + "resolve --move")
        self.assertNotIn("SF_TARGET", jobs["resolve"]["env"])
        self.assertEqual(jobs["probe"]["permissions"], {"contents": "read", "id-token": "write", "statuses": "read"})
        self.assertEqual(jobs["probe"]["env"]["SF_IDENTITIES"], "deploy mint restore")
        for job, (environment, identities, receipt, timeout, steps) in TABLE.items():
            with self.subTest(job=job):
                value = jobs[job]
                self.assertEqual(value["if"], "inputs.phase == '" + job + "'")
                self.assertEqual(value["environment"], environment)
                self.assertEqual(value["env"]["SF_IDENTITIES"], identities)
                self.assertEqual(value["env"]["SF_JOB_KIND"], "host")
                self.assertEqual(value["env"]["SF_TARGET"], "${{ needs.resolve.outputs.target }}")
                self.assertEqual("SF_RECEIPT_ACCOUNT" in value["env"], receipt)
                self.assertEqual(value["permissions"], HOST_PERMISSIONS)
                self.assertEqual(value["needs"], "resolve")
                self.assertEqual(value["timeout-minutes"], str(timeout))
                self.assertEqual(value["concurrency"], {"group": "sf-host-${{ needs.resolve.outputs.target }}",
                                                        "cancel-in-progress": "false", "queue": "max"})
                runs = [step["run"] for step in value["steps"] if "run" in step and step["run"].startswith(CLI)]
                self.assertEqual(runs, [CLI + "self-verify"] + [CLI + step for step in steps])
        allowlist = __import__("json").loads((ROOT / "hosting/paperclip-hermes/terraform/modules/trust/federation-allowlist.json").read_text())
        self.assertIn("ph-move.yml", __import__("json").dumps(allowlist))
        self.assertEqual(TABLE["release-source"][:2], ("production", "deploy"))
        # Issue 139: GitHub makes the resolve job's name from the inputs, and move.py reads the targets from it.
        self.assertEqual([job for job in jobs if "name" in jobs[job]], ["resolve"])
        name = "run / " + jobs["resolve"]["name"].replace("${{ inputs.from_target }}", "old-1").replace("${{ inputs.to_target }}", "new-2")
        self.assertEqual(re.fullmatch(move.RESOLVE_JOB, name).groups(), ("old-1", "new-2"))
        for name, (rule, helper, args) in VARIANTS.items():
            with self.subTest(variant=name):
                found = policy.check(WORKFLOW, text=helper(text, *args) if helper is append_job else edit(text, *args))
                self.assertTrue(any("rule " + rule + ":" in item for item in found), found)


# ---------------------------------------------------------------- H: flags tripwire (issue 83)

class FlagsTripwireTests(unittest.TestCase):
    def test_dormant_flags_stay_false(self):
        move_flags = "move.py flag stays False until issues 97, 98 and 99 close"
        operator_flag = "issue 83 flag stays False until its operator step is done and a reviewed PR flips it"
        for module, name, message in ((move, "TAILNET_DEVICE_HELPER", move_flags),
                                      (move, "CUTOVER_HOST_COMMANDS", move_flags),
                                      (move, "JOIN_RECEIPT_WRITER", move_flags),
                                      (restore, "STAGED_FETCH", operator_flag),
                                      (deploy, "REAUTHORIZE_RESTORED", operator_flag),
                                      (teardown, "DEVICE_DELETE", operator_flag)):
            with self.subTest(flag=module.__name__ + "." + name):
                self.assertIs(getattr(module, name), False, module.__name__ + "." + name + ": " + message)

    FLAGS = {"TAILNET_DEVICE_HELPER": "move", "CUTOVER_HOST_COMMANDS": "move", "JOIN_RECEIPT_WRITER": "move",
             "STAGED_FETCH": "restore", "REAUTHORIZE_RESTORED": "deploy", "DEVICE_DELETE": "teardown"}

    def test_move_flags_named_in_flag_comments(self):
        """PR15 E (pin): move.py says each move flag is set True only by the follow-up, and no code path assigns any of
        the six flags outside its module-level False definition (AST scan of sfwf/*.py)."""
        import ast
        lines = (TOOLS / "sfwf" / "move.py").read_text().splitlines()
        for name in ("TAILNET_DEVICE_HELPER", "CUTOVER_HOST_COMMANDS", "JOIN_RECEIPT_WRITER"):
            with self.subTest(comment=name):
                index = lines.index(name + " = False")
                block = []
                while index > 0 and lines[index - 1].startswith("#"):
                    index -= 1
                    block.insert(0, lines[index])
                text = " ".join(block)
                self.assertTrue("follow-up" in text or "flip" in text, (name, text))
        definitions = []
        for path in sorted((TOOLS / "sfwf").glob("*.py")):
            tree = ast.parse(path.read_text(), str(path))
            top = set(map(id, tree.body))
            for node in ast.walk(tree):
                if isinstance(node, ast.Global):
                    self.assertFalse(set(node.names) & set(self.FLAGS), (path.name, node.lineno))
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "setattr":
                    names = [arg.value for arg in node.args if isinstance(arg, ast.Constant)]
                    self.assertFalse(set(names) & set(self.FLAGS), (path.name, node.lineno))
                if isinstance(node, ast.Assign):
                    targets = list(node.targets)
                elif isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.NamedExpr)):
                    targets = [node.target]
                elif isinstance(node, (ast.For, ast.AsyncFor, ast.With, ast.AsyncWith)):
                    targets = [node.target] if hasattr(node, "target") else [item.optional_vars for item in node.items]
                else:
                    continue
                flat = []
                while targets:
                    target = targets.pop()
                    if isinstance(target, (ast.Tuple, ast.List)):
                        targets.extend(target.elts)
                    elif isinstance(target, ast.Starred):
                        targets.append(target.value)
                    elif target is not None:
                        flat.append(target)
                for target in flat:
                    name = target.id if isinstance(target, ast.Name) else target.attr if isinstance(target, ast.Attribute) else None
                    if name not in self.FLAGS:
                        continue
                    if isinstance(target, ast.Name) and path.stem != self.FLAGS[name]:
                        continue  # another module's own name (move.STAGED_FETCH is a guidance string), not the flag
                    with self.subTest(assignment=path.name + ":" + str(node.lineno)):
                        self.assertTrue(isinstance(node, ast.Assign) and id(node) in top and isinstance(target, ast.Name)
                                        and path.stem == self.FLAGS[name] and isinstance(node.value, ast.Constant)
                                        and node.value.value is False, (path.name, node.lineno, name))
                        definitions.append((path.stem, name))
        self.assertEqual(sorted(definitions), sorted((module, name) for name, module in self.FLAGS.items()))


# ---------------------------------------------------------------- shared world

class MoveTestCase(World, unittest.TestCase):
    def setUp(self):
        self.setup_world()
        self.addCleanup(self.check_notifications)
        self.holders, self.deleted = None, []
        self.patch(mock.patch.object(move, "now", lambda: self.now))
        self.patch(mock.patch.object(move, "sleep", self.sleep))
        self.patch(mock.patch.object(move, "SUBSCRIPTION_ENDPOINT", self.endpoint))
        self.patch(mock.patch.object(move, "SUBSCRIPTION_TIMEOUT", 0.5))
        self.patch(mock.patch.object(move, "PRICES_ENDPOINT", self.endpoint + "/prices"))
        self.patch(mock.patch.object(move, "device_holders", lambda hostname: self.device_list(hostname)))
        self.patch(mock.patch.object(move, "delete_device", self.delete))

    def check_notifications(self):
        self.assertNotIn("alert-invalid", self.names())

    def device_list(self, hostname):
        self.log.append(("device-list", hostname))
        return self.holders() if callable(self.holders) else self.holders

    def delete(self, node):
        self.log.append(("device-delete", node))
        self.deleted.append(node)
        return True

    def run_phase(self, name):
        return self.run_deploy(getattr(move, name))

    def refused(self, error, reason):
        self.assertIsInstance(error, context.WorkflowError, (self.stdout, self.log))
        self.assertEqual(deploy.reason_of(error), reason, (str(error), self.stdout))

    def command_index(self, *prefix, start=0):
        return self.index(lambda e: e[0] == "command" and tuple(e[1][:len(prefix)]) == prefix, start)

    def has(self, *prefix):
        return self.command_index(*prefix) >= 0

    def azure_calls(self):
        return [e for e in self.log if e[0] in ("vm_show", "power_state", "start", "deallocate", "tags", "command", "sas", "write",
                                                 "token", "activity-list", "instance-view", "list", "read", "pin", "ips")]

    def assert_order(self, *positions):
        self.assertTrue(all(p >= 0 for p in positions), (positions, self.log))
        self.assertEqual(list(positions), sorted(positions), self.log)

    # ------------------------------------------------------------ ready states per phase

    def join_writer(self):
        """The issue 83 P-F follow-up: a join-receipt writer on the host (deploy.join_receipt and the move flag)."""
        self.join_path = rw.JOIN_RECEIPT
        self.patch(mock.patch.object(move, "JOIN_RECEIPT_WRITER", True))

    def ready_prepare(self):
        self.absent()
        self.join_writer()

    def ready_fence(self):
        self.use_phase("fence")
        self.commit(move.prepare_path("sample"), mw.prepare_manifest())
        self.use_delivery()
        self.patch(mock.patch.object(move, "TAILNET_DEVICE_HELPER", True))
        self.patch(mock.patch.object(move, "CUTOVER_HOST_COMMANDS", True))
        self.tags["sf-approved-sha"] = S
        self.holders = [("n1", mw.HOSTNAME, "demo"), ("n2", mw.HOSTNAME + "-next", "sample")]
        # PR15 (issue 99): the source's kit records restore evidence, so its fence backup's kit does too. It also activates.
        self.kit.update({"last-restore": None, "restore-activate": True})

    def ready_restore(self, drill=False):
        if drill:
            self.drill("restore")
        else:
            self.use_phase("restore")
            self.commit(move.fence_path("primary"), mw.fence_manifest())
        self.rebuilt()
        self.use_delivery()
        self.stage_after = 1
        self.blob_props["metadata"]["target"] = "primary"
        # PR15 (issue 99): the backup's kit records restore evidence (sfctl status names last-restore).
        self.kit["last-restore"] = None

    def ready_authorize(self, drill=False):
        if drill:
            self.drill("authorize")
        else:
            self.use_phase("authorize")
            self.commit(move.fence_path("primary"), mw.fence_manifest())
            # PR15 (issue 98): the committed manifest names the newest trusted fence receipt.
            self.trusted_receipt()
        self.restored()
        # PR15 (issue 99): the move restore's record of the fence backup on this VM (kit last-restore.json).
        self.kit["last-restore"] = self.evidence()

    def evidence(self, **changes):
        return dict({"protocol": 1, "backup_id": rw.BACKUP_ID, "blob": rw.BLOB, "vm_id": self.vm["id"],
                     "completed_at": w.NOW.isoformat()}, **changes)

    def ready_release(self):
        self.use_phase("release-source")
        self.target_files["demo"]["status"] = "fenced"
        self.power = "deallocated"
        self.tags["sf-approved-sha"] = S
        self.commit(move.fence_path("demo"), mw.fence_manifest("demo", "sample", vm_id=w.vm_id(), tailnet_node_id="n1"))
        # Issue 139: an earlier release-source run printed the record, so this run may delete the device.
        self.commit(move.release_path("demo"), mw.release_manifest("demo", "sample"))
        self.main_entries["sample"] = {caller: S for caller in mw.callers.CALLERS}
        self.holders = [("n1", mw.HOSTNAME, "demo"), ("n2", mw.HOSTNAME + "-next", "sample")]

    def ready_cutover(self):
        self.use_phase("cutover")
        self.commit(move.fence_path("primary"), mw.fence_manifest())
        self.commit(move.release_path("primary"), mw.release_manifest())
        self.tags["sf-approved-sha"] = S
        self.main_entries["demo"] = {caller: S for caller in mw.callers.CALLERS}
        self.holders = lambda: [("n2", mw.HOSTNAME if self.renamed else mw.HOSTNAME + "-next", "demo")]
        # The follow-up host commands: a completed upgrade journal (issue 83 P-E) and a node rename.
        self.patch(mock.patch.object(move, "CUTOVER_HOST_COMMANDS", True))
        self.kit["last-op"] = w.journal("complete", candidate=S, previous=None)
        self.patch(mock.patch.object(move, "rename_node", self.rename_node))

    def rename_node(self, target, hostname):
        self.log.append(("rename-node", target, hostname))
        self.renamed = True
        return True


# ---------------------------------------------------------------- A.2-A.6 and F.2

class ResolveTests(MoveTestCase):
    def resolve(self, inputs):
        self.inputs = inputs
        self.write_event()
        output = Path(os.environ["GITHUB_OUTPUT"])
        output.write_text("")
        self.log.clear()
        try:
            name = move.resolve_move()
        except context.WorkflowError as exc:
            self.assertEqual(output.read_text(), "")
            self.assertFalse(self.azure_calls(), self.log)
            return exc
        self.assertEqual(output.read_text(), "target=" + name + "\n")
        self.assertFalse(self.azure_calls(), self.log)
        return name

    def test_resolve_touched_target(self):
        real = {"from_target": "primary", "to_target": "demo"}
        source = {"from_target": "demo", "to_target": "sample"}
        for phase in ("prepare", "restore", "authorize", "cutover"):
            with self.subTest(phase=phase):
                self.assertEqual(self.resolve(dict(real, phase=phase)), "demo")
        self.assertEqual(self.resolve(dict(source, phase="fence")), "demo")
        self.target_files["demo"]["status"] = "fenced"
        for phase in ("release-source", "decommission"):
            with self.subTest(phase=phase):
                self.assertEqual(self.resolve(dict(source, phase=phase)), "demo")
        self.target_files["demo"]["status"] = "decommissioning"
        self.assertEqual(self.resolve(dict(source, phase="decommission")), "demo")
        self.target_files["demo"]["status"] = "active"
        drill = {"from_target": "primary", "drill": True, "drill_target": "demo"}
        self.drill("prepare")
        for phase in ("prepare", "restore", "authorize"):
            with self.subTest(drill=phase):
                self.assertEqual(self.resolve(dict(drill, phase=phase)), "demo")
            with self.subTest(drill_string=phase):
                self.assertEqual(self.resolve(dict(drill, phase=phase, drill="true")), "demo")
        for phase in ("fence", "release-source", "cutover", "decommission"):
            with self.subTest(drill_refused=phase):
                self.refused(self.resolve(dict(drill, phase=phase)), "invalid-input")
        cases = {
            "equal from and to": (dict(phase="prepare", from_target="demo", to_target="demo"), "to_target"),
            "to_target a drill without drill": (dict(phase="prepare", from_target="primary", to_target="demo"), "to_target"),
            "from_target a drill": (dict(phase="fence", from_target="demo", to_target="sample"), "from_target"),
        }
        for name, (inputs, guidance) in cases.items():
            with self.subTest(name):
                error = self.resolve(inputs)
                self.refused(error, "invalid-input")
                self.assertEqual(error.guidance, guidance)
        self.target_files["demo"]["is_drill"] = False
        with self.subTest("drill target without is_drill"):
            self.assertEqual(self.resolve(dict(drill, phase="prepare")).guidance, "drill")
        self.target_files["demo"]["is_drill"] = True
        self.values["drill_target"] = "drill"
        with self.subTest("drill_target not the instance's"):
            self.assertEqual(self.resolve(dict(drill, phase="prepare")).guidance, "drill")
        self.values["drill_target"] = "demo"
        self.target_files["demo"]["subscription_resource_id"] = "/subscriptions/" + w.SUBSCRIPTION
        with self.subTest("drill outside the vault subscription"):
            self.assertEqual(self.resolve(dict(drill, phase="prepare")).guidance, "drill")
        self.fresh_world()
        for phase, status, reason in (("fence", "fenced", "target-fenced"), ("release-source", "active", "invalid-state"),
                                      ("decommission", "active", "invalid-state")):
            with self.subTest(status=phase):
                self.target_files["demo"]["status"] = status
                self.refused(self.resolve(dict(source, phase=phase)), reason)
        with self.subTest("decommission-only inputs elsewhere"):
            self.assertEqual(self.resolve(dict(real, phase="prepare", confirm="rg-example")).guidance, "confirm")
        with self.subTest("blob outside restore"):
            self.assertEqual(self.resolve(dict(real, phase="authorize", blob=rw.BLOB)).guidance, "blob")
        with self.subTest("unfence"):
            self.assertEqual(self.resolve(dict(real, phase="restore", blob=rw.BLOB, unfence=True)).guidance, "unfence")

    def fresh_world(self):
        self.target_files["demo"] = mw.entry("demo", "rg-example")
        self.values["drill_target"] = "drill"

    def test_phase_input_must_match_job(self):
        for phase in move.PHASES:
            with self.subTest(phase=phase):
                self.use_phase(phase)
                self.inputs["phase"] = "prepare" if phase != "prepare" else "fence"
                self.log.clear()
                error = self.run_phase(self.entry(phase))
                self.refused(error, "invalid-input")
                self.assertEqual(error.guidance, "phase")
                self.assertFalse([e for e in self.azure_calls() if e[0] != "status-update"], self.log)

    @staticmethod
    def entry(phase):
        return {"restore": "restore_phase", "release-source": "release_source"}.get(phase, phase)

    def test_resolve_cli_move_refusals(self):
        """resolve with neither --target nor --move, and --move with --target or --push, refuse and write nothing."""
        cli = load_cli()
        output = Path(os.environ["GITHUB_OUTPUT"])
        for argv in (["resolve"], ["resolve", "--move", "--target", "demo"], ["resolve", "--move", "--push"]):
            with self.subTest(argv=argv):
                output.write_text("")
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(cli.main(argv), 1)
                self.assertEqual(output.read_text(), "")


class ResolveGuardTests(rw.RestoreWorld, unittest.TestCase):
    """F.2 (guard; green on the base too): needs only the restore fixture, never sfwf.move."""

    def setUp(self):
        self.setup_world()

    def test_resolve_cli_unchanged(self):
        """resolve --target and resolve --target --push behave as before."""
        cli = load_cli()
        output = Path(os.environ["GITHUB_OUTPUT"])
        for argv in (["resolve", "--target", "demo"], ["resolve", "--target", "demo", "--push"]):
            with self.subTest(argv=argv):
                output.write_text("")
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(cli.main(argv), 0)
                self.assertEqual(output.read_text(), "target=demo\n")


class PhaseSweepTests(MoveTestCase):
    """A.3, A.5, A.6 over every phase's happy path."""

    def track(self):
        self.changed = set()
        for owner, name in ((azure, "_write_tags"), (azure, "_delete_tags"), (azure, "start"), (azure, "deallocate"), (azure, "blob_write")):
            original = getattr(owner, name)

            def wrapper(target, *args, _original=original, **kwargs):
                self.changed.add(target)
                return _original(target, *args, **kwargs)
            self.patch(mock.patch.object(owner, name, wrapper))
        command = runcmd.RunCommand

        def run_command(target, *args, **kwargs):
            self.changed.add(target)
            return command(target, *args, **kwargs)
        self.patch(mock.patch.object(runcmd, "RunCommand", run_command))

    def happy(self, phase):
        self.setup_world()
        self.holders, self.deleted = None, []
        getattr(self, {"prepare": "ready_prepare", "fence": "ready_fence", "restore": "ready_restore",
                       "authorize": "ready_authorize", "release-source": "ready_release", "cutover": "ready_cutover"}[phase])()
        self.track()
        error = self.run_phase(ResolveTests.entry(phase))
        self.assertIsNone(error, (phase, self.stdout))
        return self.stdout

    def test_every_phase_holds_group_of_every_changed_target(self):
        for phase in ("prepare", "fence", "restore", "authorize", "release-source", "cutover"):
            with self.subTest(phase=phase):
                self.happy(phase)
                owners = {owner for node, _, owner in (self.holders() if callable(self.holders) else self.holders or [])
                          if node in self.deleted}
                self.assertEqual(self.changed | owners, {os.environ["SF_TARGET"]})
                self.assertEqual(move.touched(move.read_inputs(phase)), os.environ["SF_TARGET"])
                self.assertEqual(self.github_writes, [])

    def test_move_never_edits_callers_or_config(self):
        for phase in ("prepare", "fence", "restore", "authorize", "release-source", "cutover"):
            with self.subTest(phase=phase):
                self.happy(phase)
                self.assertEqual(self.github_writes, [])
                self.assertFalse([e for e in self.log if e[0] == "github" and "/git/refs" in e[1]], self.log)
        text = (TOOLS / "sfwf" / "move.py").read_text()
        for literal in ("destroy_path=True", "allow_disk_destroy", "pulls", "PullRequest", "createPullRequest"):
            self.assertNotIn(literal, text)

    def guidance_ok(self, line):
        if any(form.search(line) for form in FORMS):
            return True
        return any(value in line for value in INHERITED.values())

    def test_next_step_lines_are_exact(self):
        lines = []
        for phase in ("prepare", "fence", "restore", "authorize", "release-source", "cutover"):
            lines += self.happy(phase).splitlines()
            # The owner-trust-step body is handoff.summary's fixed text through deploy.emit_manifest (inherited, decision 3).
            lines += [entry["text"] for key, entry in self.alerts.items() if key[0] != "owner-trust-step"]
        self.setup_world()
        self.ready_authorize(drill=True)
        self.assertIsNone(self.run_phase("authorize"), self.stdout)
        lines += self.stdout.splitlines()
        own = [line for line in lines if line.startswith(("next: ", "cleanup: "))]
        self.assertTrue(own)
        for line in own:
            with self.subTest(line=line):
                body = line.split(": ", 1)[1]
                self.assertTrue(any(form.fullmatch(body) for form in FORMS), line)
        for line in lines:
            if WORKFLOW_WORDS.search(line) and not line.startswith(("SF_HANDOFF_MANIFEST=", "refused: ")):
                with self.subTest(other=line):
                    self.assertTrue(self.guidance_ok(line) or "ph-move phase=" in line and "stopped with" in line
                                    or line.startswith("ph-move restored ") or "ph-move cut over" in line, line)
        next_steps = dict(prepare=move.dispatch("prepare", move.read_inputs("authorize")), pending="", deferred="")
        self.assertTrue(any(form.fullmatch(next_steps["prepare"]) for form in FORMS))
        bootstrap = load_bootstrap()
        bootstrap_readme = (ROOT / "hosting/paperclip-hermes/bootstrap/README.md").read_text()
        self.assertIn("`sf-bootstrap.sh target --drill drill --apply`", bootstrap_readme)
        # Rule 20: every sf-bootstrap.sh command the changed READMEs show parses with bootstrap.parser().
        for text in (bootstrap_readme, (TOOLS / "README.md").read_text()):
            for match in re.finditer(r"`sf-bootstrap\.sh ([^`]+)`", text):
                with self.subTest(readme=match[0]):
                    bootstrap.parser().parse_args(match[1].split())


# ---------------------------------------------------------------- B. prepare

class PrepareTests(MoveTestCase):
    def test_a_moved_vm_keeps_the_daily_stop_of_azure(self):
        self.ready_prepare()
        self.commit("config/host-demo.tfvars.json", {"vm_size": "Standard_B2as_v2", "location": "eastus", "always_on": True})
        with mock.patch.object(self, "plan_for", wraps=self.plan_for) as plans:
            self.assertIsNone(self.run_phase("prepare"), self.stdout)
        self.assertEqual({call.args[1]["always_on"] for call in plans.call_args_list if call.args[0] == "host"}, {False})
        self.assertIn("always_on: not for this VM yet", self.stdout)

    def test_prepare_order(self):
        self.ready_prepare()
        error = self.run_phase("prepare")
        self.assertIsNone(error, self.stdout)
        vm_line = self.stdout.index("prepare: VM absent before apply")
        self.assertLess(vm_line, self.stdout.index("host applied (restore mode"))
        render = self.index(lambda e: e[0] == "write" and e[1].startswith("render-"))
        apply = self.index(lambda e: e[0] == "apply" and e[1] == "host")
        pinned = self.index(lambda e: e[0] == "pin")
        fetch = self.command_index("sf-host-agent", "fetch", w.NEW, "--prepare-only")
        first_sfctl = self.index(lambda e: e[0] == "command" and e[1][0] == "sfctl")
        join = self.command_index("sfctl", "join-tailnet")
        self.assert_order(render, apply, pinned, fetch, first_sfctl)
        self.assertEqual(first_sfctl, join)
        self.assertTrue(self.log[join][2]["protected"])
        self.assertIn(("encrypt", "join-key", w.RECIPIENT), self.log)
        for name in ("sas",):
            self.assertNotIn(name, self.names())
        self.assertFalse([e for e in self.log if e[0] == "command" and e[1][:2] in (("sfctl", "set-backup-credential"), ("sfctl", "upgrade"))
                          or e[0] == "command" and e[1][0] == "backup.sh" or e[0] == "command" and e[2]["canary"]])
        self.assertFalse([t for t in self.tag_writes() if "sf-approved-sha" in t])
        self.assertIn("PREPARE MANIFEST config/receipts/move-prepare-demo.json", self.stdout)
        manifest = __import__("json").loads(self.stdout.split("PREPARE MANIFEST config/receipts/move-prepare-demo.json\n", 1)[1].split("\n", 1)[0])
        self.assertTrue(move.prepare_manifest_valid(manifest, "primary", "demo"))
        self.assertIn("next: dispatch ph-move phase=fence from_target=primary to_target=demo", self.stdout)
        with self.subTest("P-F refusal before any join key"):
            self.setup_world()
            self.absent()
            self.patch(mock.patch.object(move, "JOIN_RECEIPT_WRITER", True))
            error = self.run_phase("prepare")
            self.refused(error, "tailnet-join-receipt-unavailable")
            self.assertEqual(error.guidance, move.JOIN_RECEIPT_LATE)
            self.assertNotIn("join-key-output", self.names())
            self.assertFalse(self.has("sfctl", "join-tailnet"))
        with self.subTest("flag True: the real deploy.join_receipt(job) under the verified prepare job"):
            # Issue 83 P-F call-site signatures only; JOIN_RECEIPT_WRITER itself stays False (tripwire: issues 97, 98 and 99 and the flag-flip follow-up).
            self.setup_world()
            self.ready_prepare()
            self.real_join = True
            self.assertIsNone(self.run_phase("prepare"), self.stdout)
            digest = deploy._sha256(self.policy_text)
            receipt = self.command_index("sfctl", "join-receipt", "--policy-sha256", digest, "--applied-policy-sha256", digest)
            first_sfctl = self.index(lambda e: e[0] == "command" and e[1][0] == "sfctl")
            key = self.index(lambda e: e[0] == "join-key-output")
            join = self.command_index("sfctl", "join-tailnet", "--policy-receipt", deploy.JOIN_RECEIPT_PATH)
            self.assert_order(self.command_index("sf-host-agent", "fetch"), receipt, key, join)
            self.assertEqual(first_sfctl, receipt)
            self.assertEqual(self.stdout.count("tailnet policy verified (bytes)"), 2)
        with self.subTest("flag True: a failing host writer refuses before any join key"):
            self.setup_world()
            self.ready_prepare()
            self.real_join, self.receipt_mode = True, "exit"
            error = self.run_phase("prepare")
            self.refused(error, "tailnet-join-receipt-unavailable")
            self.assertEqual(error.guidance, move.JOIN_RECEIPT_LATE)
            self.assertNotIn("join-key-output", self.names())
            self.assertFalse(self.has("sfctl", "join-tailnet"))
        with self.subTest("tailnet-not-hardened before the apply"):
            self.setup_world()
            self.ready_prepare()
            self.values["hardening_applied"] = False
            self.refused(self.run_phase("prepare"), "tailnet-not-hardened")
            self.assertFalse([e for e in self.log if e[0] == "apply" and e[1] == "host"])

    def assert_unchanged(self):
        self.assertFalse([e for e in self.log if e[0] in ("vm_show", "start", "deallocate", "apply", "tags", "pin", "command",
                                                          "write", "sas")], self.log)
        self.assertFalse(self.maintenance_writes())
        self.assertFalse(self.tag_writes())

    def test_prepare_refuses_before_any_change_without_join_writer(self):
        for drill in (False, True):
            with self.subTest(drill=drill):
                self.setup_world()
                self.absent()
                self.join_path = rw.JOIN_RECEIPT
                if drill:
                    self.drill("prepare")
                    self.use_delivery()
                self.log.clear()
                error = self.run_phase("prepare")
                self.refused(error, "tailnet-join-receipt-unavailable")
                self.assertEqual(error.guidance, move.JOIN_RECEIPT)
                self.assert_unchanged()
                self.assertFalse(self.http_requests)
        with self.subTest("an interrupted VM is not started"):
            self.setup_world()
            self.interrupted("CURRENT")
            self.power = "deallocated"
            self.join_path = rw.JOIN_RECEIPT
            self.log.clear()
            self.refused(self.run_phase("prepare"), "tailnet-join-receipt-unavailable")
            self.assert_unchanged()

    def test_drill_prepare_refuses_before_any_change_without_staged_fetch(self):
        self.ready_prepare()
        self.drill("prepare")
        self.patch(mock.patch.object(restore, "staged_delivery", lambda target: None))
        self.log.clear()
        error = self.run_phase("prepare")
        self.refused(error, "restore-fetch-unavailable")
        self.assertEqual(error.guidance, move.STAGED_FETCH)
        self.assert_unchanged()
        self.assertFalse(self.http_requests)
        with self.subTest("a real move does not need the staged fetch to prepare"):
            self.setup_world()
            self.ready_prepare()
            self.patch(mock.patch.object(restore, "staged_delivery", lambda target: None))
            self.assertIsNone(self.run_phase("prepare"), self.stdout)

    def test_prepare_without_pin_refuses_delivery(self):
        self.ready_prepare()
        self.pin_modes = ["unproven"]
        self.patch(mock.patch.object(azure, "pin_recipient", self.pin))
        error = self.run_phase("prepare")
        self.refused(error, "recipient-unproven")
        self.assertFalse(self.has("sf-host-agent", "fetch"))
        self.assertNotIn("join-key-output", self.names())
        self.assertNotIn("encrypt", self.names())
        self.assertNotIn("sas", self.names())

    def test_prepare_drill_headroom(self):
        self.ready_prepare()
        self.drill("prepare")
        self.use_delivery()
        self.assertIsNone(self.run_phase("prepare"), self.stdout)
        self.assertIn("demo: drill estimate USD 0.60 for 12 h", self.stdout)
        self.assertTrue([p for p in self.http_requests if p.startswith("/prices")])
        self.assertIn("next: dispatch ph-move phase=restore from_target=primary drill=true drill_target=demo blob=<blob>", self.stdout)
        self.assertNotIn("PREPARE MANIFEST", self.stdout)
        # The fixture's headroom is 800; 799.5 passes a 3 h estimate (0.15) but not the 12 h one (0.60).
        for name, change, reason in (("below threshold", lambda: self.values.update(headroom=899.9), "headroom"),
                                     ("below threshold for the 12 h runtime", lambda: self.values.update(headroom=799.5),
                                      "headroom"),
                                     ("headroom unavailable", lambda: setattr(self, "cost_error", "authz"), "cost-authz"),
                                     ("prices unavailable", lambda: setattr(self, "prices", []), "cost-authz")):
            with self.subTest(name):
                self.setup_world()
                self.ready_prepare()
                self.drill("prepare")
                self.use_delivery()
                change()
                self.refused(self.run_phase("prepare"), reason)
                self.assertFalse([e for e in self.log if e[0] == "apply"])
        with self.subTest("non-drill makes no Retail Prices call"):
            self.setup_world()
            self.ready_prepare()
            self.assertIsNone(self.run_phase("prepare"), self.stdout)
            self.assertFalse([p for p in self.http_requests if p.startswith("/prices")])

    def test_a_wrong_target_file_is_not_reported_as_a_cost_problem_of_the_drill(self):
        text = "resource_group_name required in config/targets/demo.json"
        self.ready_prepare()
        self.drill("prepare")
        self.use_delivery()
        self.cost_error = "read"  # the cost query needs the same file
        with mock.patch.object(config, "host", side_effect=config.ConfigError(text)):
            error = self.run_phase("prepare")
        self.refused(error, "instance-setting-missing")
        self.assertIn(text, str(error))
        self.assertNotIn("unavailable", self.stdout)
        self.assertFalse([e for e in self.log if e[0] == "apply"])

    def test_the_drill_does_not_read_the_target_file_again_after_a_cost_answer(self):
        with mock.patch.object(move, "drill_estimate", return_value=1.0), mock.patch.object(deploy, "costs", return_value=(900.0, [])), \
                mock.patch.object(config, "host", side_effect=config.ConfigError("unavailable")):
            move.drill_headroom(mock.Mock(), "demo", {})

    def test_the_drill_estimate_uses_the_default_size(self):
        for values, size in (({}, "Standard_B4as_v2"), ({"vm_size": None, "apps": ["hermes"]}, "Standard_B2as_v2")):
            with self.subTest(size), mock.patch.object(move.cost, "retail_prices", return_value=[
                    dict(retailPrice=0.1, currencyCode="USD", unitOfMeasure="1 Hour")]) as prices:
                self.assertAlmostEqual(move.drill_estimate(dict(values, location="eastus")), 0.1 * move.DRILL_HOURS)
                self.assertIn("armSkuName eq '" + size + "'", prices.call_args.args[0])

    def test_prepare_interrupted_after_create_resumes(self):
        self.interrupted("ABSENT")
        self.join_writer()
        self.assertIsNone(self.run_phase("prepare"), self.stdout)
        self.assertIn(("pin-outcome", "pinned-resume"), self.log)
        self.assertIn("prepare: VM " + w.vm_id() + " before apply", self.stdout)

    def test_a_resumed_prepare_keeps_the_live_size(self):
        self.interrupted("ABSENT")
        self.join_writer()
        self.vm["vm_size"] = "Standard_B4as_v2"
        values = dict(deploy.config.load_host_variables("demo"), allowed_vm_sizes=["Standard_B2as_v2", "Standard_B4as_v2"])
        with mock.patch.object(deploy.config, "load_host_variables", return_value=values):
            self.assertIsNone(self.run_phase("prepare"), self.stdout)
        self.assertEqual(set(self.planned_sizes), {"Standard_B4as_v2"})

    def test_prepare_cross_tenant_twin_provenance(self):
        twin = rw.guid(55)
        clients = {"target": dict(rw.CLIENT_IDS["target"], deploy=twin), "vault": rw.CLIENT_IDS.get("vault", {})}
        self.target_files["demo"]["client_ids"] = clients
        azure.LOGINS[("demo", "deploy", "target")]["client_id"] = twin
        self.interrupted("ABSENT")
        self.join_writer()
        with mock.patch.object(self, "event", lambda op, **kw: rw.RestoreWorld.event(self, op, caller=twin, **kw)):
            self.assertIsNone(self.run_phase("prepare"), self.stdout)
        self.assertIn(("pin-outcome", "pinned-resume"), self.log)
        with self.subTest("source-tenant appid creator refused"):
            self.setup_world()
            self.target_files["demo"]["client_ids"] = clients
            azure.LOGINS[("demo", "deploy", "target")]["client_id"] = twin
            self.interrupted("ABSENT")
            self.join_writer()
            self.refused(self.run_phase("prepare"), "recipient-unproven")
            self.assertNotIn("join-key-output", self.names())

    def test_prepare_interrupted_after_pin_keeps(self):
        self.interrupted("CURRENT")
        self.join_writer()
        self.assertIsNone(self.run_phase("prepare"), self.stdout)
        self.assertIn(("pin-outcome", "kept"), self.log)

    def test_prepare_resume_refused_when_destination_authorized(self):
        self.interrupted("CURRENT")
        self.tags["sf-approved-sha"] = S
        self.join_writer()
        error = self.run_phase("prepare")
        self.refused(error, "phase-finished")
        self.assertEqual(error.guidance, "destination already authorized")
        self.assertFalse(self.maintenance_writes())
        self.assertFalse([e for e in self.log if e[0] in ("apply", "pin", "command")])
        self.assertNotIn("join-key-output", self.names())

    def test_prepare_unproven_guidance_names_teardown(self):
        self.interrupted("STALE")
        self.join_writer()
        self.extra_events = [self.event("extensions/write", resource=self.vm["id"] + "/extensions/foreign", caller=rw.guid(99))]
        error = self.run_phase("prepare")
        self.refused(error, "recipient-unproven")
        self.assertIn(INHERITED["azure._guidance(move-prepare)"], str(error.guidance) + str(error.reason) + self.stdout)
        self.assertNotIn("join-key-output", self.names())


# ---------------------------------------------------------------- C. fence

class FenceTests(MoveTestCase):
    def manifest(self):
        text = self.stdout.split("FENCE MANIFEST config/receipts/move-fence-demo.json\n", 1)[1].split("\n", 1)[0]
        return __import__("json").loads(text)

    def test_fence_refuses_uninitialized_source(self):
        self.ready_fence()
        self.power = "deallocated"
        self.kit = {"last-op": None, "last-backup": None, "service-op": None, "restore-activate": True}
        error = self.run_phase("fence")
        self.refused(error, "host-uninitialized")
        self.assertNotIn("sas", self.names())
        self.assertFalse(self.has("sfctl", "set-backup-credential") or self.has("backup.sh"))
        self.assertFalse([e for e in self.writes() if e.startswith(("move-fence-", "stop-", "backup-"))])
        self.assertNotIn("FENCE MANIFEST", self.stdout)
        self.assertEqual(self.power, "deallocated")

    def test_fence_refuses_a_kit_whose_backup_the_destination_refuses(self):
        """Issues 99 and 139: the source's kit records restore evidence and knows restore-activate before its fence backup."""
        cases = (("last-restore", "restore-evidence-unsupported", move.FENCE_EVIDENCE),
                 ("restore-activate", "restore-activate-unsupported", move.FENCE_ACTIVATE))
        for (key, reason, guidance), power in itertools.product(cases, ("deallocated", "running")):
            with self.subTest(key, power=power):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_fence()
                self.power = power
                del self.kit[key]
                error = self.run_phase("fence")
                self.refused(error, reason)
                self.assertEqual(error.guidance, guidance)
                self.assertTrue(self.has("sfctl", "status"))
                self.assertFalse(self.has("sfctl", "messaging"))
                self.assertNotIn("sas", self.names())
                self.assertFalse([e for e in self.writes() if e.startswith("move-fence-")])
                self.assertNotIn("FENCE MANIFEST", self.stdout)
                self.assertEqual(self.power, power)

    def test_fence_starts_a_stopped_source_for_its_final_backup(self):
        self.ready_fence()
        self.power, self.services_stopped = "deallocated", True
        self.assertIsNone(self.run_phase("fence"), self.stdout)
        self.assert_order(self.command_index("sfctl", "health"), self.command_index("sfctl", "messaging", "off"),
                          self.command_index("backup.sh", "--reason", "pre-stop"))
        self.assertNotIn(("sfctl", "start-services"), self.commands())  # it would start the source with messaging on

    def test_a_refused_fence_does_not_start_the_stopped_source(self):
        self.ready_fence()
        self.power, self.services_stopped = "deallocated", True
        self.failing.add("messaging")
        self.assertIn("fence-failed", str(self.run_phase("fence")))
        self.assertNotIn(("sfctl", "start-services"), self.commands())
        self.assertEqual((self.power, self.services_stopped), ("deallocated", True))

    def test_fence_order_and_manifest(self):
        self.ready_fence()
        self.assertIsNone(self.run_phase("fence"), self.stdout)
        maintenance = self.index(lambda e: e[0] == "tags" and "sf-maintenance-until" in e[1])
        status = self.command_index("sfctl", "status")
        health = self.command_index("sfctl", "health")
        messaging = self.command_index("sfctl", "messaging", "off")
        mint = self.index(lambda e: e[0] == "sas" and e[2] == "mint")
        delivery = self.command_index("sfctl", "set-backup-credential")
        backup = self.command_index("backup.sh", "--reason", "pre-stop")
        stop_write = self.index(lambda e: e[0] == "write" and e[1].startswith("stop-"))
        deallocate = self.index(lambda e: e[0] == "deallocate")
        receipt = self.index(lambda e: e[0] == "write" and e[1] == "move-fence-" + KEY + ".json")
        self.assert_order(maintenance, status, health, messaging, mint, delivery, backup, deallocate, stop_write, receipt)
        self.assertTrue(self.log[delivery][2]["canary"])
        manifest = self.manifest()
        self.assertTrue(move.fence_manifest_valid(manifest, "demo", "sample"))
        self.assertEqual((manifest["source_approved_sha"], manifest["messaging"], manifest["tailnet_node_id"]), (S, "off", "n1"))
        self.assertEqual(self.records["move-fence-" + KEY + ".json"]["messaging"], "off")
        self.assertIn('NEXT set "status": "fenced" in config/targets/demo.json in the same review', self.stdout)
        self.assertIn("next: dispatch ph-move phase=restore from_target=demo to_target=sample blob=" + manifest["backup"]["blob"], self.stdout)
        for name, setup, reason in (("messaging off fails", lambda: self.failing.add("messaging"), "fence-failed"),
                                    ("pre-stop backup fails", lambda: self.hooks.update(backup=lambda: self.failing.add("backup")), "fence-backup-failed"),
                                    ("pre-stop backup is another stop's", lambda: self.hooks.update(backup=self.stale_backup), "fence-backup-failed"),
                                    ("pre-stop backup names another VM",
                                     lambda: self.hooks.update(backup=lambda: self.stale_backup(vm_id=w.vm_id("other"))),
                                     "fence-backup-failed"),
                                    ("VM identity changes", lambda: self.hooks.update({"agent-status": None, "health": lambda: self.vm.update(vmId=w.NEW_GUID)}),
                                     "vm-identity-changed")):
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_fence()
                self.power = "deallocated"
                setup()
                self.refused(self.run_phase("fence"), reason)
                self.assertNotIn("FENCE MANIFEST", self.stdout)
                self.assertFalse([e for e in self.writes() if e.startswith("move-fence-")])
                self.assertEqual(self.power, "deallocated")

    def stale_backup(self, **changes):
        """backup.sh exits 0, but the kit's next last-backup is an earlier successful backup (or names another VM)."""
        def status():
            last = self.kit.get("last-backup") or {}
            if last.get("stop_operation_id") == KEY:
                earlier = dict(self.backup(w.NOW - timedelta(hours=1), vm=self.vm["id"]), stop_operation_id="1-1")
                self.kit["last-backup"] = dict(last, **changes) if changes else earlier
        self.hooks["status"] = status

    def slow_deallocate(self, minutes):
        """The deallocation returns `minutes` after it was requested (fixture clock)."""
        real = azure.deallocate

        def deallocate(target):
            self.now += timedelta(minutes=minutes)
            return real(target)
        self.patch(mock.patch.object(azure, "deallocate", deallocate))

    def pre_stop_records(self):
        backup = [self.records[name] for name in self.records if name.startswith("backup-" + KEY + "-")]
        stop = [self.records[name] for name in self.records if name.startswith("stop-" + KEY)]
        return backup, stop

    def test_fence_stop_within_pre_stop_backup_window(self):
        """ADR 0001: 0 <= stopped_at - completed_at <= pre_stop_backup_window_minutes (default 15)."""
        for name, minutes, window, accepted in (("10:00 backup, 10:10 stop", 10, None, True),
                                                ("10:00 backup, 10:16 stop", 16, None, False),
                                                ("window of 30 accepts 10:16", 16, 30, True)):
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_fence()
                if window is not None:
                    self.values["pre_stop_backup_window_minutes"] = window
                self.slow_deallocate(minutes)
                error = self.run_phase("fence")
                backup, stop = self.pre_stop_records()
                self.assertEqual((len(backup), len(stop)), (1, 1), self.records.keys())
                elapsed = datetime_of(stop[0]["stopped_at"]) - datetime_of(backup[0]["completed_at"])
                self.assertEqual(elapsed, timedelta(minutes=minutes))
                self.assertEqual(self.power, "deallocated")
                if accepted:
                    self.assertIsNone(error, self.stdout)
                    self.assertIn("FENCE MANIFEST", self.stdout)
                else:
                    self.refused(error, "fence-backup-failed")
                    self.assertIn("outside the pre-stop backup window", str(error))
                    self.assertNotIn("FENCE MANIFEST", self.stdout)
                    self.assertFalse([e for e in self.writes() if e.startswith("move-fence-")])
        for window, reason in ((0, "pre_stop_backup_window_minutes is not a positive number"),
                               (5, "pre_stop_backup_window_minutes must be more than the 5 minutes kept for the deallocation"),
                               (3, "pre_stop_backup_window_minutes must be more than the 5 minutes kept for the deallocation")):
            with self.subTest("invalid window refuses before the VM is touched", window=window):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_fence()
                self.values["pre_stop_backup_window_minutes"] = window
                error = self.run_phase("fence")
                self.assertIsInstance(error, context.WorkflowError, self.stdout)
                self.assertEqual((error.outcome, error.reason), ("invalid-state", reason))
                self.assertFalse(self.has("backup.sh"))
                self.assertFalse(self.has("sfctl", "messaging", "off"))
                self.assertFalse([e for e in self.log if e[0] == "deallocate"], self.log)
                self.assertNotIn("FENCE MANIFEST", self.stdout)
                self.assertFalse([e for e in self.writes() if e.startswith(("move-fence-", "stop-", "backup-"))])

    def pre_stop_runs(self):
        return [e for e in self.log if e[0] == "command" and tuple(e[1][:3]) == ("backup.sh", "--reason", "pre-stop")]

    def test_fence_rechecks_backup_after_its_record_write(self):
        """A backup that goes stale while its record is written refuses after one attempt (PR15 6.4.3)."""
        self.ready_fence()
        real = deploy.write_record

        def write_record(target, kind, *args, **kwargs):
            result = real(target, kind, *args, **kwargs)
            if kind == "backup":
                self.now += timedelta(minutes=11)  # past the 10-minute bound of the default window
            return result
        with mock.patch.object(deploy, "write_record", write_record):
            error = self.run_phase("fence")
        self.refused(error, "fence-backup-failed")
        self.assertEqual(error.guidance, move.RETAKE)
        self.assertIn("went stale while its record was written", self.stdout)
        self.assertEqual(len(self.pre_stop_runs()), 1, self.log)
        self.assertEqual(self.power, "deallocated")
        backup, stop = self.pre_stop_records()
        self.assertEqual((len(backup), stop), (1, []))
        self.assertNotIn("FENCE MANIFEST", self.stdout)
        self.assertFalse([e for e in self.writes() if e.startswith("move-fence-")])

    def test_fence_single_pre_stop_attempt(self):
        """PR15 6.4.3 (M-B): one pre-stop backup; a stale, failed or stale-after-record one deallocates and refuses."""
        def stale(minutes):
            def status():
                last = self.kit.get("last-backup") or {}
                if last.get("stop_operation_id") == KEY and not getattr(self, "aged", False):
                    self.aged = True
                    self.now += timedelta(minutes=minutes)  # the backup completed this long before this read
            return lambda: self.hooks.update(status=status)

        def slow_record():
            real = deploy.write_record

            def write_record(target, kind, *args, **kwargs):
                result = real(target, kind, *args, **kwargs)
                if kind == "backup":
                    self.now += timedelta(minutes=11)
                return result
            self.patch(mock.patch.object(deploy, "write_record", write_record))
        for name, setup, records in (("stale: older than the window", stale(16), 0),
                                     ("stale: inside the window but past the 5-minute margin", stale(12), 0),
                                     ("failed", lambda: self.hooks.update(backup=lambda: self.failing.add("backup")), 0),
                                     ("another stop's backup", lambda: self.hooks.update(backup=self.stale_backup), 0),
                                     ("stale after its record write", slow_record, 1)):
            for power in ("running", "deallocated"):
                with self.subTest(name, power=power):
                    self.setup_world()
                    self.holders, self.deleted, self.aged = None, [], False
                    self.ready_fence()
                    self.power = power
                    setup()
                    error = self.run_phase("fence")
                    self.refused(error, "fence-backup-failed")
                    self.assertIn("writers stay stopped after a pre-stop backup", error.guidance)
                    self.assertEqual(len(self.pre_stop_runs()), 1, self.log)
                    self.assertEqual(self.power, "deallocated")
                    self.assertTrue([e for e in self.log if e[0] == "deallocate"])
                    backup, stop = self.pre_stop_records()
                    self.assertEqual((len(backup), stop), (records, []))
                    self.assertNotIn("FENCE MANIFEST", self.stdout)
                    self.assertFalse([e for e in self.writes() if e.startswith("move-fence-")])

    def test_fence_malformed_device_holders_records_no_node(self):
        """PR15 6.4.1: a malformed device list after the deallocation records no node; the fence completes."""
        for name, holders in (("short tuple", [("n1", mw.HOSTNAME)]), ("non-tuple entry", [42]),
                              ("not a list", 7), ("None owner", [("n1", mw.HOSTNAME, None)]),
                              ("mapping entry", [{"node": "n1"}])):
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_fence()
                self.holders = holders  # the fence reads the device list once, after the deallocation
                self.assertIsNone(self.run_phase("fence"), self.stdout)
                self.assertLess(self.index(lambda e: e[0] == "deallocate"), self.index(lambda e: e[0] == "device-list"))
                self.assertIsNone(self.manifest()["tailnet_node_id"])
                self.assertIsNone(self.records["move-fence-" + KEY + ".json"]["tailnet_node_id"])

    def test_fenced_at_after_deallocation(self):
        """PR15 6.4.2 (pin): fenced_at is taken after the confirmed deallocation and the stop record."""
        self.ready_fence()
        self.slow_deallocate(3)
        self.assertIsNone(self.run_phase("fence"), self.stdout)
        _, stop = self.pre_stop_records()
        manifest = self.manifest()
        self.assertGreaterEqual(datetime_of(manifest["fenced_at"]), datetime_of(stop[0]["stopped_at"]))
        deallocate = self.index(lambda e: e[0] == "deallocate")
        stop_write = self.index(lambda e: e[0] == "write" and e[1].startswith("stop-"))
        receipt = self.index(lambda e: e[0] == "write" and e[1] == "move-fence-" + KEY + ".json")
        self.assert_order(deallocate, stop_write, receipt)

    def test_fence_refuses_source_without_approved_sha(self):
        for name, change in (("tag missing", lambda: self.tags.pop("sf-approved-sha")),
                             ("tag malformed", lambda: self.tags.update({"sf-approved-sha": S[:39] + "G"}))):
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_fence()
                self.power = "deallocated"
                change()
                self.refused(self.run_phase("fence"), "source-unauthorized")
                self.assertFalse(self.tag_writes(), self.log)
                self.assertFalse([e for e in self.log if e[0] in ("start", "command", "sas", "deallocate")], self.log)
                self.assertFalse([e for e in self.writes() if e.startswith(("move-fence-", "stop-", "backup-"))])
                self.assertNotIn("FENCE MANIFEST", self.stdout)
                self.assertEqual(self.power, "deallocated")

    def test_fence_skipped_typed_subscription_states(self):
        for state, body in (("Disabled", (200, {"state": "Disabled"})), ("Deleted", (200, {"state": "Deleted"})),
                            ("SubscriptionNotFound", (404, {"error": {"code": "SubscriptionNotFound", "message": "x"}}))):
            with self.subTest(state=state):
                self.setup_world()
                self.ready_fence()
                self.subscription = body
                self.records[rw.BACKUP_ID + ".json"] = self.backup(w.NOW - timedelta(hours=2))
                self.log.clear()
                self.assertIsNone(self.run_phase("fence"), self.stdout)
                manifest = self.manifest()
                self.assertEqual((manifest["fence_skipped"], manifest["subscription_state"]), (True, state))
                self.assertFalse([e for e in self.log if e[0] in ("vm_show", "power_state", "start", "command", "deallocate")])
        for name, body, delay in (("401", (401, {}), 0), ("403", (403, {}), 0), ("429", (429, {}), 0), ("500", (500, {}), 0),
                                  ("timeout", (200, {"state": "Enabled"}), 2), ("redirect", (302, {}), 0),
                                  ("malformed", (200, b"not json"), 0), ("unknown state", (200, {"state": "Suspended"}), 0),
                                  ("404 other code", (404, {"error": {"code": "NotFound"}}), 0)):
            with self.subTest(refused=name):
                self.setup_world()
                self.ready_fence()
                self.subscription, self.subscription_delay = body, delay
                self.refused(self.run_phase("fence"), "subscription-state-unknown")
                self.assertNotIn("FENCE MANIFEST", self.stdout)
                self.assertFalse([e for e in self.log if e[0] in ("vm_show", "start", "deallocate")])
                if name == "redirect":
                    self.assertTrue([p for p in self.http_requests if p.startswith("/subscriptions/")])
                    self.assertNotIn("/redirected", self.http_requests)
        for state in ("Enabled", "PastDue", "Warned"):
            with self.subTest(normal=state):
                self.setup_world()
                self.ready_fence()
                self.subscription = (200, {"state": state})
                self.assertIsNone(self.run_phase("fence"), self.stdout)
                self.assertFalse(self.manifest()["fence_skipped"])
        with self.subTest("Warned with the VM unreachable"):
            self.setup_world()
            self.ready_fence()
            self.subscription = (200, {"state": "Warned"})
            self.vm_present = False
            self.assertEqual(deploy.reason_of(self.run_phase("fence")), "vm-absent")
            self.assertNotIn("FENCE MANIFEST", self.stdout)

    def test_fence_refuses_until_move_can_complete(self):
        for missing in ("prepare manifest", "staged delivery", "device helper", "cutover host commands", "other pair"):
            with self.subTest(missing=missing):
                self.setup_world()
                self.ready_fence()
                if missing == "prepare manifest":
                    self.files.clear()
                elif missing == "staged delivery":
                    self.patch(mock.patch.object(restore, "staged_delivery", lambda target: None))
                elif missing == "device helper":
                    self.patch(mock.patch.object(move, "TAILNET_DEVICE_HELPER", False))
                elif missing == "cutover host commands":
                    self.patch(mock.patch.object(move, "CUTOVER_HOST_COMMANDS", False))
                else:
                    self.files.clear()
                    self.commit(move.prepare_path("sample"), mw.prepare_manifest("other", "sample"))
                self.log.clear()
                error = self.run_phase("fence")
                self.refused(error, "move-prerequisites-unavailable")
                self.assertFalse(self.http_requests)
                self.assertFalse([e for e in self.azure_calls() if e[0] != "tags"], self.log)
                self.assertFalse(self.tag_writes())

    def test_fence_refuses_unreadable_fence_manifest(self):
        """Only a 404 means "no fence": a transient read failure must not hide a committed skipped fence."""
        self.ready_fence()
        self.unreadable.add(move.fence_path("demo"))
        self.log.clear()
        self.refused(self.run_phase("fence"), "move-manifest-unreadable")
        self.assertFalse(self.http_requests)
        self.assertFalse([e for e in self.azure_calls() if e[0] != "tags"], self.log)
        self.assertFalse(self.tag_writes())
        self.assertNotIn("FENCE MANIFEST", self.stdout)

    def test_fence_refuses_during_vault_move(self):
        """The fence's backup must land in the account the move restore reads: no fence while a vault move fences."""
        for name in ("vault move fencing", "different backups accounts"):
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_fence()
                if name == "vault move fencing":
                    self.values["vault_move"] = vault_move_block("fencing")
                else:
                    self.patch(mock.patch.object(ops, "account", lambda target=None: "examplebackups" if target == "demo" else "otherbackups"))
                self.log.clear()
                error = self.run_phase("fence")
                self.refused(error, "vault-move-in-progress")
                self.assertEqual(error.guidance, move.VAULT_MOVE)
                self.assertFalse(self.http_requests)
                self.assertFalse([e for e in self.azure_calls() if e[0] != "tags"], self.log)
                self.assertFalse(self.tag_writes())

    def test_fence_runs_once(self):
        """A committed fence manifest stops any second fence (the receipt rules are PR15 B, below)."""
        self.ready_fence()
        self.commit(move.fence_path("demo"), mw.fence_manifest("demo", "sample"))
        self.log.clear()
        self.refused(self.run_phase("fence"), "phase-finished")
        self.assertFalse(self.http_requests)
        self.assertFalse(self.azure_calls(), self.log)

    # ------------------------------------------------------------ PR15 B: superseding an aborted fence (issue 98)

    OLD = "move-fence-7-1.json"

    def old_receipt(self, **changes):
        """The trusted receipt of an earlier demo -> sample fence (run 7, fenced 10:30 after a 10:00 backup)."""
        return self.trusted_receipt("demo", "sample", vm_id=w.vm_id(), **changes)

    def printed(self):
        return self.stdout.split("FENCE MANIFEST config/receipts/move-fence-demo.json\n", 1)[1].split("\n", 1)[0]

    def expected(self, short=OLD, value=None):
        value = value if value is not None else mw.fence_receipt("demo", "sample", vm_id=w.vm_id())
        return move.canonical(move._fence_manifest(value, "receipts/demo/" + short))

    def assert_reprinted(self, short=OLD, value=None):
        self.assertEqual(self.printed(), self.expected(short, value))
        self.assertIn("fence receipt " + short + " found; re-printing its manifest", self.stdout)
        self.assertFalse([e for e in self.log if e[0] in ("start", "sas", "command", "deallocate")], self.log)
        self.assert_claimed()
        self.assertFalse(self.tag_writes())

    def assert_claimed(self):
        """Issue 139: a fence run that fences nothing takes its own receipt name, so no host can fill it."""
        self.assertEqual(self.writes(), ["move-fence-" + KEY + ".json"])
        self.assertEqual(self.records["move-fence-" + KEY + ".json"], move._no_fence("demo", "sample", w.RUN, w.ATTEMPT))

    def assert_fresh(self):
        self.assertEqual(len([c for c in self.commands() if c[:3] == ("backup.sh", "--reason", "pre-stop")]), 1, self.log)
        self.assertIn("move-fence-" + KEY + ".json", self.records)
        self.assertEqual(self.manifest()["receipt_blob"], "receipts/demo/move-fence-" + KEY + ".json")
        self.assertTrue(move.fence_manifest_valid(self.manifest(), "demo", "sample"))

    def assert_untouched(self, *names):
        before = {name: copy_of(self.records[name]) for name in names}
        return lambda: self.assertEqual({name: self.records[name] for name in names}, before)

    def test_abort_then_refence_source_running(self):
        self.ready_fence()
        self.old_receipt()
        untouched = self.assert_untouched(self.OLD)
        self.assertIsNone(self.run_phase("fence"), self.stdout)
        self.assertIn("fence receipt " + self.OLD + " superseded (source started after " + mw.FENCED_AT + ")", self.stdout)
        self.assertNotIn("activity-list", self.names())
        self.assert_fresh()
        untouched()
        self.assertNotEqual(self.manifest()["backup"]["backup_id"], rw.BACKUP_ID)

    def test_abort_then_refence_source_deallocated_after_start(self):
        fenced = datetime_of(mw.FENCED_AT)
        self.ready_fence()
        self.old_receipt()
        self.power = "deallocated"
        self.activity = [self.event("start/action", timestamp=fenced + timedelta(minutes=40)),
                         self.event("deallocate/action", timestamp=fenced + timedelta(minutes=50))]
        untouched = self.assert_untouched(self.OLD)
        self.assertIsNone(self.run_phase("fence"), self.stdout)
        listed = [e for e in self.log if e[0] == "activity-list"]
        self.assertEqual(listed[0], ("activity-list", w.vm_id(), mw.BACKUP_AT, w.NOW.isoformat(), "5000"))
        self.assertLess(self.index(lambda e: e[0] == "activity-list"), self.index(lambda e: e[0] == "start"))
        self.assert_fresh()
        untouched()
        for name, change in (("a later stop record alone", lambda: self.records.update({"stop-300-1.json": dict(
                                 target="demo", vm_id=w.vm_id(), stop_operation_id="300-1", initialized=True, mode="normal",
                                 stopped_at=(fenced + timedelta(minutes=50)).isoformat())})),
                             ("a later instance-view deallocated time alone",
                              lambda: setattr(self, "deallocated_at", (fenced + timedelta(minutes=50)).isoformat()))):
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_fence()
                self.old_receipt()
                self.power = "deallocated"
                change()
                self.assertIsNone(self.run_phase("fence"), self.stdout)
                self.assert_reprinted()
                self.assertNotIn("instance-view", self.names())

    def test_single_unsuperseded_receipt_reprints(self):
        self.ready_fence()
        self.old_receipt()
        self.power = "deallocated"
        untouched = self.assert_untouched(self.OLD)
        self.assertIsNone(self.run_phase("fence"), self.stdout)
        self.assert_reprinted()
        untouched()
        self.assertEqual(self.power, "deallocated")
        self.assertIn("next: dispatch ph-move phase=restore from_target=demo to_target=sample blob=" + rw.BLOB, self.stdout)

    def test_refence_inside_activity_log_lag_refuses(self):
        self.ready_fence()
        self.old_receipt()
        self.power = "deallocated"
        self.now = datetime_of(mw.FENCED_AT) + timedelta(minutes=10)
        error = self.run_phase("fence")
        self.refused(error, "source-state-unknown")
        self.assertIn("inside the Activity Log lag", error.guidance)
        self.assertFalse([e for e in self.log if e[0] in ("start", "deallocate", "command", "sas", "write")], self.log)
        self.assertFalse(self.tag_writes())
        self.assertNotIn("FENCE MANIFEST", self.stdout)

    def test_refence_receipts_invalid(self):
        """Two trusted receipts that disagree refuse; a damaged receipt or one of another source is only ignored (6.2.2)."""
        self.ready_fence()
        self.old_receipt()
        self.trusted_receipt("demo", "sample", vm_id=w.vm_id(), run_id="8", stop_operation_id="8-1",
                             backup=dict(mw.fence_receipt()["backup"], completed_at="2026-11-30T10:20:00+00:00"),
                             fenced_at="2026-11-30T10:40:00+00:00")
        self.forged()
        self.power = "deallocated"
        error = self.run_phase("fence")
        self.refused(error, "fence-receipts-invalid")
        # The alert of a false receipt comes before the refusal.
        self.assertIn(("deploy-failed", "demo", "fence-receipt-untrusted-" + self.FORGED), self.alerts)
        self.assertFalse([e for e in self.log if e[0] in ("start", "deallocate", "command", "sas", "write")], self.log)
        self.assertNotIn("FENCE MANIFEST", self.stdout)
        for name, change in (("damaged receipt", lambda: self.records.update({"move-fence-9-1.json": ["damaged"]})),
                             ("receipt of another source", lambda: self.trusted_receipt(
                                 "primary", "sample", vm_id=w.vm_id(), run_id="9", stop_operation_id="9-1",
                                 fenced_at="2026-11-30T11:00:00+00:00",
                                 backup=dict(mw.fence_receipt()["backup"], completed_at="2026-11-30T10:50:00+00:00")))):
            with self.subTest(ignored=name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_fence()
                self.old_receipt()
                change()
                self.power = "deallocated"
                self.assertIsNone(self.run_phase("fence"), self.stdout)
                self.assert_reprinted()
                self.assertIn(("deploy-failed", "demo", "fence-receipt-untrusted-move-fence-9-1.json"), self.alerts)

    def test_refence_other_destination_refuses(self):
        self.ready_fence()
        self.old_receipt(to_target="primary")
        self.power = "deallocated"
        error = self.run_phase("fence")
        self.refused(error, "phase-finished")
        self.assertEqual(error.guidance, "source fenced for another destination")
        self.assertFalse([e for e in self.log if e[0] in ("start", "deallocate", "command", "sas", "write")], self.log)

    def newer_receipt(self, run="5"):
        """A later trusted fence (fenced 11:00 after a 10:50 backup) under a lower run number than OLD's."""
        backup = {"blob": rw.BLOB.replace("1" * 32, "5" * 32), "backup_id": "5" * 32, "completed_at": "2026-11-30T10:50:00+00:00"}
        short = self.trusted_receipt("demo", "sample", vm_id=w.vm_id(), run_id=run, stop_operation_id=run + "-1",
                                     backup=backup, fenced_at="2026-11-30T11:00:00+00:00")
        return short, self.records[short]

    def test_receipt_order_ignores_listing_order(self):
        for order in ("sorted", "reversed"):
            with self.subTest(order=order):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_fence()
                self.old_receipt()
                short, newer = self.newer_receipt()
                self.power = "deallocated"
                if order == "reversed":
                    real = azure.blob_list
                    self.patch(mock.patch.object(azure, "blob_list", lambda *a, **k: list(reversed(real(*a, **k)))))
                self.assertIsNone(self.run_phase("fence"), self.stdout)
                self.assert_reprinted(short, newer)

    def test_old_deallocated_fence_beyond_retention_refuses(self):
        self.ready_fence()
        self.old_receipt()
        self.power = "deallocated"
        self.now = datetime_of(mw.BACKUP_AT) + timedelta(days=89)
        error = self.run_phase("fence")
        self.refused(error, "source-state-unknown")
        self.assertIn("90-day retention", error.guidance)
        self.assertNotIn("activity-list", self.names())
        self.assertFalse([e for e in self.log if e[0] in ("start", "deallocate", "command", "sas", "write")], self.log)
        with self.subTest("the ph-power start escape: a running source supersedes without any Activity Log read"):
            self.setup_world()
            self.holders, self.deleted = None, []
            self.ready_fence()
            self.old_receipt()
            self.now = datetime_of(mw.BACKUP_AT) + timedelta(days=89)
            self.assertIsNone(self.run_phase("fence"), self.stdout)
            self.assertNotIn("activity-list", self.names())
            self.assert_fresh()

    # ------------------------------------------------------------ PR15 B.5: forged receipts (review finding 2)

    FORGED = "move-fence-9-1.json"
    FORGED_BACKUP = {"blob": rw.BLOB.replace("1" * 32, "9" * 32), "backup_id": "9" * 32, "completed_at": "2026-11-30T10:50:00+00:00"}

    def forged(self, **run):
        """A well-formed receipt, newer than OLD, naming another backup; run(...) registers its run attempt."""
        value = mw.fence_receipt("demo", "sample", vm_id=w.vm_id(), run_id="9", stop_operation_id="9-1",
                                 backup=self.FORGED_BACKUP, fenced_at="2026-11-30T11:00:00+00:00")
        self.records[self.FORGED] = value
        if run:
            self.fence_run("9", "1", run.pop("fenced_at", value["fenced_at"]), **run)

    def assert_forged_ignored(self):
        self.assertIn(("deploy-failed", "demo", "fence-receipt-untrusted-" + self.FORGED), self.alerts)
        self.assertIn("fence receipt " + self.FORGED + ": untrusted, ignored", self.stdout)
        self.assertNotIn(self.FORGED_BACKUP["backup_id"], self.printed())

    def test_forged_receipt_without_real_run_is_ignored(self):
        for name, run in (("run attempt unknown to GitHub", {}),
                          ("fence job failed", {"conclusion": "failure"}),
                          ("not the fence job", {"name": "run / prepare"}),
                          ("a fence of another source", {"targets": " primary to sample"}),
                          ("a fence for another destination", {"targets": " demo to primary"}),
                          ("another workflow", {"path": ".github/workflows/ph-ops.yml"}),
                          ("the job did not run across fenced_at", {"fenced_at": "2026-11-30T08:00:00+00:00"})):
            for power in ("deallocated", "running"):
                with self.subTest(name, power=power):
                    self.setup_world()
                    self.holders, self.deleted = None, []
                    self.ready_fence()
                    self.old_receipt()
                    self.forged(**dict(run))
                    self.power = power
                    self.assertIsNone(self.run_phase("fence"), self.stdout)
                    self.assert_forged_ignored()
                    if power == "deallocated":
                        self.assert_reprinted()
                    else:
                        self.assert_fresh()
        with self.subTest("the same receipt with its real run is trusted"):
            self.setup_world()
            self.holders, self.deleted = None, []
            self.ready_fence()
            self.old_receipt()
            self.forged(conclusion="success")
            self.power = "deallocated"
            self.assertIsNone(self.run_phase("fence"), self.stdout)
            self.assert_reprinted(self.FORGED, self.records[self.FORGED])

    def test_malformed_receipt_never_blocks_refence(self):
        for name, value in (("JSON list", ["junk"]), ("not JSON", b"not json"), ("missing field", "missing"),
                            ("name stamp not RUN-shaped", "stamp")):
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_fence()
                short = self.FORGED
                if value == "missing":
                    value = mw.fence_receipt("demo", "sample", vm_id=w.vm_id(), run_id="9", stop_operation_id="9-1")
                    del value["vm_guid"]
                    self.fence_run("9", "1", value["fenced_at"])
                elif value == "stamp":
                    short = "move-fence-09-1.json"
                    value = mw.fence_receipt("demo", "sample", vm_id=w.vm_id(), run_id="09", stop_operation_id="09-1")
                self.records[short] = value if not isinstance(value, bytes) else {}
                if isinstance(value, bytes):
                    self.receipt_versions[short] = [("2026-11-30T10:30:00Z", value)]
                self.assertIsNone(self.run_phase("fence"), self.stdout)
                self.assertIn(("deploy-failed", "demo", "fence-receipt-untrusted-" + short), self.alerts)
                self.assert_fresh()
                self.assertIn(short, self.records)

    def test_a_fence_that_fences_nothing_takes_its_receipt_name(self):
        """Issue 139: a run that skips or re-prints a fence succeeds without a fence record, so a host could write one for it."""
        for name in ("re-printed", "skipped"):
            for host_first in (False, True):
                with self.subTest(name, host_first=host_first):
                    self.setup_world()
                    self.holders, self.deleted = None, []
                    self.ready_fence()
                    if name == "skipped":
                        self.subscription = (200, {"state": "Disabled"})
                        self.records[rw.BACKUP_ID + ".json"] = self.backup(w.NOW - timedelta(hours=2))
                    else:
                        self.old_receipt()
                    self.power = "deallocated"
                    if host_first:
                        self.records["move-fence-" + KEY + ".json"] = {}
                        self.assertIsNotNone(self.run_phase("fence"))
                        self.assertNotIn("FENCE MANIFEST", self.stdout)
                    else:
                        self.assertIsNone(self.run_phase("fence"), self.stdout)
                        self.assert_claimed()
        with self.subTest("a later run reads past the claimed name"):
            self.setup_world()
            self.holders, self.deleted = None, []
            self.ready_fence()
            self.old_receipt()
            self.records["move-fence-9-1.json"] = move._no_fence("demo", "sample", "9", "1")
            self.receipt_versions["move-fence-9-1.json"] = [("2026-11-30T11:00:01Z", self.records["move-fence-9-1.json"])]
            self.fence_run("9", "1", "2026-11-30T11:00:00+00:00")
            self.power = "deallocated"
            self.assertIsNone(self.run_phase("fence"), self.stdout)
            self.assert_reprinted()
            self.assertFalse(self.alerts)

    def test_overwritten_receipt_uses_oldest_version(self):
        self.ready_fence()
        self.old_receipt()
        original = copy_of(self.records[self.OLD])
        overwrite = dict(original, backup=self.FORGED_BACKUP)
        self.receipt_versions[self.OLD] = [("2026-11-30T10:31:00.5Z", overwrite), ("2026-11-30T10:30:00.1234567Z", original)]
        self.records[self.OLD] = overwrite  # the current version
        self.power = "deallocated"
        self.assertIsNone(self.run_phase("fence"), self.stdout)
        self.assert_reprinted(self.OLD, original)
        self.assertIn(("read-version", "receipts/demo/" + self.OLD, "2026-11-30T10:30:00.1234567Z"), self.log)

    def test_forged_stop_record_does_not_supersede(self):
        self.ready_fence()
        self.old_receipt()
        self.power = "deallocated"
        self.records["stop-999-1.json"] = dict(target="demo", vm_id=w.vm_id(), stop_operation_id="999-1", initialized=True,
                                                mode="normal", stopped_at="2026-11-30T11:30:00+00:00")
        self.assertIsNone(self.run_phase("fence"), self.stdout)
        self.assert_reprinted()

    def test_receipt_that_cannot_be_checked_refuses_until_the_source_runs(self):
        """Issue 139: an unreadable or invalid receipt or run may hide the newest fence, so the fence never ignores it."""
        def versions(short, when, content):
            return lambda: self.receipt_versions.update({short: [(when, content)]})

        def newer():
            short, _ = self.newer_receipt()
            versions(short, "2026-11-30T11:00:01Z", None)()

        def migrated():
            name = "receipts/demo/" + self.OLD
            self.patch(mock.patch.object(move.receipts, "migration_map", return_value={name: name}))
            versions(self.OLD, "2026-11-30T18:00:00Z", None)()
        for name, change, short in (
                ("the GitHub run", lambda: self.failing.add("runs-unreadable"), self.OLD),
                ("a run of an older release, which does not name its targets",
                 lambda: self.fence_run("7", "1", mw.FENCED_AT, targets=""), self.OLD),
                ("the blob", versions(self.OLD, "2026-11-30T10:30:01.5Z", None), self.OLD),
                ("its versions", lambda: self.receipt_versions.update({self.OLD: []}), self.OLD),
                ("its content", versions(self.OLD, "2026-11-30T10:30:01.5Z", b"not json"), self.OLD),
                ("a newer receipt than the trusted one", newer, "move-fence-5-1.json"),
                ("a receipt that a vault move copied after its run", migrated, self.OLD)):
            for power in ("deallocated", "running"):
                with self.subTest(name, power=power):
                    self.setup_world()
                    self.holders, self.deleted = None, []
                    self.ready_fence()
                    self.old_receipt()
                    change()
                    self.power = power
                    error = self.run_phase("fence")
                    if power == "running":
                        self.assertIsNone(error, self.stdout)
                        self.assertIn(("deploy-failed", "demo", "fence-receipt-untrusted-" + short), self.alerts)
                        self.assert_fresh()
                        continue
                    self.refused(error, "fence-receipts-invalid")
                    self.assertIn("receipts/demo/" + short + " may be the newest one and cannot be checked", error.guidance)
                    self.assertIn("host compromise", error.guidance)
                    self.assertIn("no device of the new target holds the configured hostname", error.guidance)
                    self.assertIn("ph-power", error.guidance)
                    self.assertFalse([e for e in self.log if e[0] in ("start", "deallocate", "command", "sas", "write")], self.log)
                    self.assertFalse(self.tag_writes())
                    self.assertNotIn("FENCE MANIFEST", self.stdout)

    def test_a_blob_that_a_host_wrote_never_blocks_a_fence(self):
        """Issue 139: an unreadable blob is ignored when its run, the time of its write or a newer fence disproves it."""
        for name, written, run in (("no such run", "2026-11-30T11:00:01Z", None),
                                   ("a failed fence job", "2026-11-30T11:00:01Z", {"conclusion": "failure"}),
                                   ("a fence of another source", "2026-11-30T11:00:01Z", {"targets": " primary to sample"}),
                                   ("written after a real fence job", "2026-11-30T11:30:00Z", {}),
                                   ("older than the newest trusted fence", "2026-11-30T10:20:00Z", {})):
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_fence()
                self.old_receipt()
                self.records[self.FORGED] = {}
                self.receipt_versions[self.FORGED] = [(written, None)]
                if run is not None:
                    self.fence_run("9", "1", "2026-11-30T10:20:00+00:00" if "older" in name else "2026-11-30T11:00:00+00:00", **run)
                self.power = "deallocated"
                self.assertIsNone(self.run_phase("fence"), self.stdout)
                self.assert_forged_ignored()
                self.assert_reprinted()


# ---------------------------------------------------------------- D. restore, authorize, release-source, cutover, decommission

class RestoreAuthorizeTests(MoveTestCase):
    def test_restore_reuses_restore_flow(self):
        self.ready_restore()
        self.assertIsNone(self.run_phase("restore_phase"), self.stdout)
        first = datetime_of(self.maintenance_writes()[0])
        self.assertLessEqual(first, w.NOW + timedelta(hours=2))
        self.assertIn(("encrypt", "url", w.RECIPIENT), self.log)
        self.assertEqual(runcmd.host_initialized(self.kit, self.vm["id"], self.vm["timeCreated"]), "restore")
        after = self.command_index("restore.sh")
        self.assertFalse([e for e in self.log[after:] if e[0] == "command" and (e[1][:2] == ("sfctl", "upgrade") or e[1][0] == "backup.sh" or e[2]["canary"])])
        self.assertNotIn("pin", self.names())
        text = self.alerts[("restore-pending", "demo", "restore-" + self.vm["vmId"])]["text"]
        self.assertIn("dispatch ph-move phase=authorize from_target=primary to_target=demo", text)
        self.assertNotIn("ph-restore", text)
        self.assertNotIn("ph-deploy", text)
        for name, change, reason in (("blob other than the manifest's", lambda: self.inputs.update(blob=rw.BLOB.replace("1" * 32, "2" * 32)), "invalid-input"),
                                     ("unfence", lambda: self.inputs.update(unfence=True), "invalid-input"),
                                     ("metadata of another target", lambda: self.blob_props["metadata"].update(target="demo"), "blob-metadata-invalid")):
            with self.subTest(name):
                self.setup_world()
                self.ready_restore()
                change()
                self.refused(self.run_phase("restore_phase"), reason)
        for drill in (False, True):
            with self.subTest(base_seam=drill):
                self.setup_world()
                self.ready_restore(drill=drill)
                self.patch(mock.patch.object(restore, "staged_delivery", lambda target: None))
                self.power = "deallocated"
                error = self.run_phase("restore_phase")
                self.refused(error, "restore-fetch-unavailable")
                self.assertEqual(error.guidance, move.STAGED_FETCH)
                self.assertFalse([e for e in self.log if e[0] in ("start", "command", "tags")], self.log)
                self.assertEqual(self.power, "deallocated")
        with self.subTest("rebuild-required names the prepare line"):
            self.setup_world()
            self.ready_restore()
            self.vm_present = False
            error = self.run_phase("restore_phase")
            self.refused(error, "rebuild-required")
            self.assertEqual(error.guidance, "dispatch ph-move phase=prepare from_target=primary to_target=demo")
        with self.subTest("rebuild-incomplete names the prepare line"):
            self.setup_world()
            self.ready_restore()
            self.agent_current = None
            error = self.run_phase("restore_phase")
            self.refused(error, "rebuild-incomplete")
            self.assertEqual(error.guidance, "dispatch ph-move phase=prepare from_target=primary to_target=demo")
        with self.subTest("deferred line names authorize"):
            self.setup_world()
            self.ready_restore()
            self.sha = w.OTHER
            self.assertIsNone(self.run_phase("restore_phase"), self.stdout)
            self.assertIn("upgrade deferred to the authorize phase; next: dispatch ph-move phase=authorize from_target=primary to_target=demo",
                          self.stdout)

    def test_restore_refuses_different_backups_accounts(self):
        """The restore reads the fence backup through the destination's account: it must be the source's."""
        self.ready_restore()
        self.power = "deallocated"
        self.patch(mock.patch.object(ops, "account", lambda target=None: "examplebackups" if target == "primary" else "otherbackups"))
        error = self.run_phase("restore_phase")
        self.refused(error, "vault-move-in-progress")
        self.assertFalse([e for e in self.log if e[0] in ("start", "command", "tags", "sas")], self.log)
        self.assertEqual(self.power, "deallocated")

    def test_move_restore_records_restore_evidence(self):
        """PR15 (issue 99): a move restore on a capable kit passes the evidence flags and verifies the kit's record."""
        self.ready_restore()
        self.assertIsNone(self.run_phase("restore_phase"), self.stdout)
        argv = [c for c in self.commands() if c[0] == "restore.sh"]
        self.assertEqual(len(argv), 1, self.log)
        self.assertEqual(argv[0][-6:], ("--backup-id", rw.BACKUP_ID, "--blob", rw.BLOB, "--vm-id", self.vm["id"]))
        self.assertEqual({key: self.kit["last-restore"][key] for key in ("backup_id", "blob", "vm_id")},
                         {"backup_id": rw.BACKUP_ID, "blob": rw.BLOB, "vm_id": self.vm["id"]})
        with self.subTest("drill restore"):
            self.setup_world()
            self.ready_restore(drill=True)
            self.assertIsNone(self.run_phase("restore_phase"), self.stdout)
            self.assertEqual(self.kit["last-restore"]["backup_id"], rw.BACKUP_ID)

    def test_move_restore_refuses_unrecorded_evidence(self):
        created = datetime_of(w.NOW.isoformat()) - timedelta(hours=1)
        for name, edit in (("another backup", lambda r: r.update(backup_id="2" * 32)),
                           ("another blob", lambda r: r.update(blob=rw.BLOB.replace("1" * 32, "2" * 32))),
                           ("another VM", lambda r: r.update(vm_id=w.vm_id("other"))),
                           ("before the VM's creation", lambda r: r.update(completed_at=(created - timedelta(minutes=1)).isoformat())),
                           ("malformed time", lambda r: r.update(completed_at="yesterday")),
                           ("record cleared", lambda r: r.clear())):
            with self.subTest(name):
                self.setup_world()
                self.ready_restore()
                self.evidence_edit = edit
                error = self.run_phase("restore_phase")
                self.refused(error, "restore-failed")
                self.assertIn("restore evidence not recorded", str(error))
                self.assertTrue(self.has("restore.sh"))
                self.assertFalse(self.has("sfctl", "messaging"))
                self.assertNotIn("restore-pending", [kind for kind, _, _ in self.alerts])
        with self.subTest("VM ID compared case-insensitively"):
            self.setup_world()
            self.ready_restore()
            self.evidence_edit = lambda r: r.update(vm_id=r["vm_id"].upper())
            self.assertIsNone(self.run_phase("restore_phase"), self.stdout)

    def test_move_restore_refuses_kit_without_evidence(self):
        """The backup's kit has no last-restore key: refused before the ephemeral key; ph-restore would continue."""
        for drill in (False, True):
            with self.subTest(drill=drill):
                self.setup_world()
                self.ready_restore(drill=drill)
                del self.kit["last-restore"]
                error = self.run_phase("restore_phase")
                self.refused(error, "restore-evidence-unsupported")
                self.assertEqual(error.guidance, restore.EVIDENCE_UNSUPPORTED)
                self.assertTrue(self.has("sf-host-agent", "fetch", w.OLD, "--prepare-only"))
                self.assertFalse(self.has("sfctl", "restore-key-ephemeral"))
                self.assertFalse(self.has("restore.sh"))
                self.assertNotIn("sas", self.names())

    def test_authorize_sequence(self):
        self.ready_authorize()
        self.tags.pop("sf-public-ip", None)
        self.assertIsNone(self.run_phase("authorize"), self.stdout)
        sas = self.index(lambda e: e[0] == "sas" and e[1] == "cw")
        delivery = self.command_index("sfctl", "set-backup-credential")
        backup = self.command_index("backup.sh", "--reason", "pre-upgrade")
        upgrade = self.command_index("sfctl", "upgrade", S)
        health = self.command_index("sfctl", "health", start=upgrade)
        scan = self.index(lambda e: e[0] == "nmap")
        tag = self.index(lambda e: e[0] == "tags" and "sf-approved-sha" in e[1])
        self.assert_order(sas, delivery, backup, upgrade, health, scan, tag)
        # A finalize stores it later: until then, the move can be given up and an older release must accept the server.
        self.assertNotIn("sf-public-ip", self.tags)
        self.assertEqual(self.kit["last-op"]["phase"], "healthy-awaiting-handoff")
        self.assertFalse(self.log[delivery][2]["canary"])
        self.assertEqual(self.protocol_writes(), [{"sf-approved-sha": S}])
        self.assertIn(("owner-trust-step", "demo", S), self.alerts)
        self.assertIn("SF_HANDOFF_MANIFEST=", self.stdout)
        self.assertIn("journal completion for a move destination is owned by the cutover wiring of the flag-flip follow-up", self.stdout)
        self.assertIn("next: dispatch ph-move phase=release-source from_target=primary to_target=demo", self.stdout)

    def test_authorize_starts_a_stopped_destination_for_its_backup(self):
        self.ready_authorize()
        self.power, self.services_stopped, self.messaging_off = "deallocated", True, True  # off since the restore
        self.assertIsNone(self.run_phase("authorize"), self.stdout)
        self.assert_order(self.command_index("sfctl", "start-services"), self.command_index("sfctl", "messaging", "off"),
                          self.command_index("backup.sh", "--reason", "pre-upgrade"))

    def test_authorize_refuses_when_pre_upgrade_backup_fails(self):
        self.ready_authorize()
        self.failing.add("backup")
        self.refused(self.run_phase("authorize"), "deploy-failed")
        self.assertFalse(self.has("sfctl", "upgrade"))
        self.assertFalse(self.protocol_writes())
        self.assertNotIn("SF_HANDOFF_MANIFEST=", self.stdout)

    def test_authorize_refuses_a_host_of_another_source_repository(self):
        """Issue 177: before anything changes, and again just before the fetch."""
        fork = "example-fork/software-factory"

        with self.subTest("before anything changes"):
            self.setup_world()
            self.ready_authorize()
            self.agent_source = fork
            self.refused(self.run_phase("authorize"), "source-mismatch")
            for command in (("sfctl", "start-services"), ("sfctl", "set-backup-credential"), ("backup.sh",), ("sfctl", "upgrade")):
                self.assertFalse(self.has(*command), command)
            self.assertNotIn("sas", self.names())
            self.assertFalse(self.protocol_writes())
        with self.subTest("the run started the VM: only the cleanup touches the services"):
            self.setup_world()
            self.ready_authorize()
            self.agent_source, self.power = fork, "deallocated"
            self.refused(self.run_phase("authorize"), "source-mismatch")
            self.assertFalse(self.has("sfctl", "upgrade") or self.has("sfctl", "set-backup-credential") or self.protocol_writes())
            self.assertEqual(self.power, "deallocated")
        with self.subTest("again just before the fetch"):
            self.setup_world()
            self.ready_authorize()
            self.hooks["backup"] = lambda: setattr(self, "agent_source", fork)
            self.refused(self.run_phase("authorize"), "source-mismatch")
            self.assertTrue(self.has("backup.sh"))
            self.assertFalse(self.has("sfctl", "upgrade"))
        with self.subTest("already upgraded: nothing is fetched"):
            self.setup_world()
            self.ready_authorize()
            self.backup_proof()
            self.agent_source = fork
            self.assertIsNone(self.run_phase("authorize"), self.stdout)

    def test_authorize_closes_the_alert_of_the_restore_phase(self):
        """Issue 123: the restore phase opens restore-pending under the VM's key, and authorize closes that one."""
        for published in (False, True):
            with self.subTest(published=published):
                self.setup_world()
                self.ready_authorize()
                if published:
                    self.tags["sf-approved-sha"] = S
                self.assertIsNone(self.run_phase("authorize"), self.stdout)
                self.assertEqual([e for e in self.log if e[0] == "resolve" and e[1] == "restore-pending"],
                                 [("resolve", "restore-pending", "restore-" + self.vm["vmId"])])
        with self.subTest("GitHub does not answer: no handoff is printed, and a repeated run prints it"):
            self.setup_world()
            self.ready_authorize()
            with mock.patch.object(move.alerts, "resolve", side_effect=RuntimeError("fixture")):
                self.assertIsNotNone(self.run_phase("authorize"))
            self.assertNotIn("SF_HANDOFF_MANIFEST=", self.stdout)
            self.assertIsNone(self.run_phase("authorize"), self.stdout)
            self.assertIn("SF_HANDOFF_MANIFEST=", self.stdout)
        with self.subTest("a refused run leaves it open"):
            self.setup_world()
            self.ready_authorize()
            self.failing.add("backup")
            self.refused(self.run_phase("authorize"), "deploy-failed")
            self.assertFalse([e for e in self.log if e[0] == "resolve" and e[1] == "restore-pending"])

    def test_authorize_upgrade_journal_guards(self):
        with self.subTest("unresolved earlier upgrade"):
            self.ready_authorize()
            self.kit["last-backup"] = self.backup(w.NOW, vm=self.vm["id"])
            self.kit["last-op"] = w.journal("installing", candidate=w.OTHER, previous=None)
            self.refused(self.run_phase("authorize"), "previous-upgrade-unresolved")
            self.assertFalse(self.has("sfctl", "set-backup-credential") or self.has("backup.sh") or self.has("sfctl", "upgrade"))
            self.assertNotIn("sas", self.names())
            self.assertFalse(self.protocol_writes())
            self.assertNotIn("SF_HANDOFF_MANIFEST=", self.stdout)
        for name, journal in (("another phase", lambda: w.journal("complete", candidate=S, previous=None)),
                              ("another candidate", lambda: w.journal("healthy-awaiting-handoff", candidate=w.OTHER, previous=None)),
                              ("another operation", lambda: w.journal("healthy-awaiting-handoff", candidate=S, previous=None,
                                                                      operation="restore"))):
            with self.subTest(after_upgrade=name):
                self.setup_world()
                self.ready_authorize()
                self.hooks["nmap"] = lambda journal=journal: self.kit.update({"last-op": journal()})
                self.refused(self.run_phase("authorize"), "deploy-failed")
                self.assertTrue(self.has("sfctl", "upgrade", S))
                self.assertFalse(self.protocol_writes())
                self.assertNotIn(("owner-trust-step", "demo", S), self.alerts)
                self.assertNotIn("SF_HANDOFF_MANIFEST=", self.stdout)

    def test_authorize_source_sha_and_resume(self):
        with self.subTest("read at main's head"):
            self.ready_authorize()
            self.entries = {caller: w.OTHER for caller in mw.callers.CALLERS}  # the event-SHA copy differs
            self.assertIsNone(self.run_phase("authorize"), self.stdout)
            self.assertTrue([e for e in self.log if e[0] == "github" and "ref=" + mw.MAIN in e[1]])
        cases = (("disagreeing callers", lambda: self.main_entries["primary"].update({"ph-ops.yml": w.OTHER}), "source-release-unresolved"),
                 ("manifest SHA differs", lambda: self.commit(move.fence_path("primary"), mw.fence_manifest(source_approved_sha=w.OTHER)),
                  "source-sha-mismatch"),
                 ("job SHA differs", lambda: setattr(self, "sha", w.OTHER), "source-sha-mismatch"),
                 ("last-restore names another backup", lambda: self.kit["last-restore"].update(backup_id="2" * 32),
                  "move-restore-unproven"),
                 ("another approved SHA", lambda: self.tags.update({"sf-approved-sha": w.OTHER}), "destination-authorized-elsewhere"),
                 ("tags change before the write", lambda: self.hooks.update(nmap=lambda: self.tags.update({"sf-approved-sha": w.OTHER})),
                  "destination-authorized-elsewhere"))
        for name, change, reason in cases:
            with self.subTest(name):
                self.setup_world()
                self.ready_authorize()
                change()
                self.refused(self.run_phase("authorize"), reason)
                self.assertFalse([t for t in self.protocol_writes() if t.get("sf-approved-sha") == S])
        with self.subTest("last-op names no backup: the last-restore record decides"):
            self.setup_world()
            self.ready_authorize()
            self.assertIsNone(self.run_phase("authorize"), self.stdout)
            self.assertNotIn("restore source: unverified on the host", self.stdout)
            self.assertIn("restore evidence: backup " + rw.BACKUP_ID + " restored on this VM", self.stdout)
        with self.subTest("retry with proof backup and the journal at S"):
            self.setup_world()
            self.ready_authorize()
            self.kit["last-backup"] = self.backup(w.NOW, vm=self.vm["id"])
            self.kit["last-op"] = w.journal("healthy-awaiting-handoff", candidate=S, previous=None)
            self.assertIsNone(self.run_phase("authorize"), self.stdout)
            self.assertFalse(self.has("sfctl", "set-backup-credential") or self.has("backup.sh") or self.has("sfctl", "upgrade"))
        with self.subTest("published S only re-emits the handoff"):
            self.setup_world()
            self.ready_authorize()
            self.tags["sf-approved-sha"] = S
            self.assertIsNone(self.run_phase("authorize"), self.stdout)
            self.assertIn("authorize: already published", self.stdout)
            self.assertFalse(self.protocol_writes())
            self.assertFalse(self.has("sfctl", "upgrade"))
            self.assertIn(("owner-trust-step", "demo", S), self.alerts)

    def test_authorize_refuses_manifest_naming_superseded_receipt(self):
        """PR15 B.6: run A's printed manifest committed after run B's fence of the same source refuses."""
        backup = {"blob": rw.BLOB.replace("1" * 32, "5" * 32), "backup_id": "5" * 32, "completed_at": "2026-11-30T10:50:00+00:00"}
        later = dict(run_id="8", stop_operation_id="8-1", fenced_at="2026-11-30T11:00:00+00:00", backup=backup)
        self.ready_authorize()
        self.trusted_receipt(**later)
        error = self.run_phase("authorize")
        self.refused(error, "move-manifest-invalid")
        self.assertIn("newest trusted fence receipt", error.guidance)
        self.assertFalse([e for e in self.log if e[0] in ("vm_show", "start", "command", "tags")], self.log)
        with self.subTest("run B's manifest passes"):
            self.setup_world()
            self.ready_authorize()
            short = self.trusted_receipt(**later)
            self.commit(move.fence_path("primary"), move._fence_manifest(self.records[short], "receipts/primary/" + short))
            self.kit["last-restore"] = self.evidence(backup_id=backup["backup_id"], blob=backup["blob"])
            self.assertIsNone(self.run_phase("authorize"), self.stdout)
        with self.subTest("a receipt that cannot be checked refuses, issue 139"):
            self.setup_world()
            self.ready_authorize()
            self.failing.add("runs-unreadable")
            error = self.run_phase("authorize")
            self.refused(error, "fence-receipts-invalid")
            self.assertIn("cannot be checked", error.guidance)
            self.assertIn("host compromise", error.guidance)
            self.assertNotIn("ph-power", error.guidance)
            self.assertFalse([e for e in self.log if e[0] in ("vm_show", "start", "command", "tags")], self.log)
        with self.subTest("a hand-edited manifest refuses"):
            self.setup_world()
            self.ready_authorize()
            self.commit(move.fence_path("primary"), mw.fence_manifest(tailnet_node_id="n9"))
            self.refused(self.run_phase("authorize"), "move-manifest-invalid")
        with self.subTest("a skipped fence has no receipt"):
            self.setup_world()
            self.ready_authorize()
            self.commit(move.fence_path("primary"), mw.skipped_manifest())
            self.records.pop("move-fence-7-1.json")
            self.assertIsNone(self.run_phase("authorize"), self.stdout)

    # ------------------------------------------------------------ PR15 C.4: restore evidence at authorize (issue 99)

    def assert_unpublished(self, error):
        self.refused(error, "move-restore-unproven")
        self.assertEqual(error.guidance, move.RESTORE_UNPROVEN)
        self.assertFalse(self.protocol_writes())
        self.assertNotIn("SF_HANDOFF_MANIFEST=", self.stdout)
        self.assertNotIn(("owner-trust-step", "demo", S), self.alerts)

    def backup_proof(self):
        """A re-run after authorize's own pre-upgrade backup: proof backup, the journal awaiting handoff at S."""
        self.kit["last-backup"] = self.backup(w.NOW, vm=self.vm["id"])
        self.kit["last-op"] = w.journal("healthy-awaiting-handoff", candidate=S, previous=None)

    def test_authorize_checks_restore_evidence_with_backup_proof(self):
        self.ready_authorize()
        self.backup_proof()
        self.assertIsNone(self.run_phase("authorize"), self.stdout)
        self.assertEqual(runcmd.host_initialized(self.kit, self.vm["id"], self.vm["timeCreated"]), "backup")
        self.assertIn("restore evidence: backup " + rw.BACKUP_ID + " restored on this VM", self.stdout)
        self.assertEqual(self.protocol_writes(), [{"sf-approved-sha": S}])
        for name, change in (("another backup", lambda: self.kit.update({"last-restore": self.evidence(backup_id="2" * 32)})),
                             ("another blob", lambda: self.kit.update({"last-restore": self.evidence(blob=rw.BLOB.replace("1" * 32, "3" * 32))})),
                             ("another VM", lambda: self.kit.update({"last-restore": self.evidence(vm_id=w.vm_id("other"))})),
                             ("before the VM's creation", lambda: self.kit.update({"last-restore": self.evidence(
                                 completed_at=(w.NOW - timedelta(days=2)).isoformat())})),
                             ("absent", lambda: self.kit.pop("last-restore"))):
            with self.subTest(name):
                self.setup_world()
                self.ready_authorize()
                self.backup_proof()
                change()
                self.assert_unpublished(self.run_phase("authorize"))
                self.assertFalse(self.has("sfctl", "set-backup-credential") or self.has("backup.sh"))
        with self.subTest("the full path with its own pre-upgrade backup keeps the record"):
            self.setup_world()
            self.ready_authorize()
            self.assertIsNone(self.run_phase("authorize"), self.stdout)
            self.assertTrue(self.has("backup.sh", "--reason", "pre-upgrade"))
            self.assertEqual(self.stdout.count("restore evidence: backup " + rw.BACKUP_ID), 2)

    def test_authorize_refuses_unnamed_restore(self):
        for name, change in (("no last-restore key", lambda: self.kit.pop("last-restore")),
                             ("null record", lambda: self.kit.update({"last-restore": None})),
                             ("no blob", lambda: self.kit["last-restore"].pop("blob")),
                             ("no VM ID", lambda: self.kit["last-restore"].pop("vm_id")),
                             ("not an object", lambda: self.kit.update({"last-restore": [rw.BACKUP_ID, rw.BLOB]}))):
            with self.subTest(name):
                self.setup_world()
                self.ready_authorize()
                change()
                self.assert_unpublished(self.run_phase("authorize"))
                self.assertNotIn("sas", self.names())
                self.assertFalse(self.has("backup.sh") or self.has("sfctl", "upgrade"))
        with self.subTest("drill authorize needs no record"):
            self.setup_world()
            self.ready_authorize(drill=True)
            self.kit["last-restore"] = None
            self.assertIsNone(self.run_phase("authorize"), self.stdout)
            self.assertNotIn("restore evidence:", self.stdout)

    def test_authorize_reemission_checks_host(self):
        with self.subTest("passing re-emission proves the host first"):
            self.ready_authorize()
            self.tags["sf-approved-sha"] = S
            self.power = "deallocated"
            self.backup_proof()
            self.assertIsNone(self.run_phase("authorize"), self.stdout)
            start = self.index(lambda e: e[0] == "start")
            status = self.command_index("sfctl", "status", start=start)
            self.assert_order(start, status)
            self.assertLess(self.stdout.index("restore evidence: backup " + rw.BACKUP_ID),
                            self.stdout.index("authorize: already published"))
            self.assertIn("SF_HANDOFF_MANIFEST=", self.stdout)
            self.assertFalse(self.protocol_writes())
            self.assertFalse(self.has("sfctl", "upgrade"))
            self.assertEqual(self.power, "deallocated")  # cleanup restored the power state
        for name, record in (("another backup", lambda: self.evidence(backup_id="2" * 32)),
                             ("another VM", lambda: self.evidence(vm_id=w.vm_id("other"))),
                             ("no record", lambda: None)):
            with self.subTest(name):
                self.setup_world()
                self.ready_authorize()
                self.tags["sf-approved-sha"] = S
                self.backup_proof()
                self.kit["last-restore"] = record()
                self.assert_unpublished(self.run_phase("authorize"))
                self.assertNotIn("authorize: already published", self.stdout)

    def test_authorize_final_pass_rechecks_restore_evidence(self):
        self.ready_authorize()
        self.hooks["nmap"] = lambda: self.kit.update({"last-restore": self.evidence(backup_id="2" * 32)})
        self.assert_unpublished(self.run_phase("authorize"))
        self.assertTrue(self.has("sfctl", "upgrade", S))
        with self.subTest("the record holds through the final pass"):
            self.setup_world()
            self.ready_authorize()
            self.assertIsNone(self.run_phase("authorize"), self.stdout)
            reads = [e for e in self.log if e[0] == "command" and e[1][:2] == ("sfctl", "status")]
            self.assertGreaterEqual(len(reads), 3)
            self.assertEqual(self.protocol_writes(), [{"sf-approved-sha": S}])

    def test_drill_move_then_ops_health_and_sas_renewal(self):
        states = []
        self.ready_prepare()
        self.drill("prepare")
        self.use_delivery()
        self.assertIsNone(self.run_phase("prepare"), self.stdout)
        states.append(runcmd.host_initialized(self.kit, self.vm["id"], self.vm["timeCreated"]))
        self.use_phase("restore", drill=True)
        self.use_delivery()
        self.stage_after = 1
        self.blob_props["metadata"]["target"] = "primary"
        self.kit.update({"last-restore": None, "restore-activate": True})
        self.assertIsNone(self.run_phase("restore_phase"), self.stdout)
        states.append(runcmd.host_initialized(self.kit, self.vm["id"], self.vm["timeCreated"]))
        before = (dict(self.tags), dict(self.vm))
        self.use_phase("authorize", drill=True)
        self.assertIsNone(self.run_phase("authorize"), self.stdout)
        states.append(runcmd.host_initialized(self.kit, self.vm["id"], self.vm["timeCreated"]))
        self.assertEqual(states, [None, "restore", "backup"])
        self.assertEqual(self.tags["sf-approved-sha"], S)
        self.assertIn("next: sf-bootstrap.sh target --drill demo --apply", self.stdout)
        self.doCleanups()  # stop the move world's patches; the ops half runs in the ops fixture
        ops_case = DrillOps("runTest")
        ops_case.setUp()
        try:
            ops_case.before_authorize(self)
            ops_case.setUp()
            ops_case.after_authorize(self)
        finally:
            ops_case.doCleanups()


def vault_move_block(state):
    """A valid vault_move block in the move world's tenant (config.vault_move)."""
    return {"state": state, "barrier_probe_limit_hours": 2,
            "destination": {"subscription_id": mw.guid(40), "tenant_id": mw.VAULT_TENANT, "account": "destbackups",
                            "container": "backups", "state_account_name": "deststate", "staging_account": "deststaging",
                            "client_ids": {identity: mw.guid(41 + n) for n, identity in enumerate(config.IDENTITIES)}}}


def datetime_of(value):
    from datetime import datetime
    return datetime.fromisoformat(value)


def copy_of(value):
    return __import__("copy").deepcopy(value)


class ReleaseCutoverTests(MoveTestCase):
    def test_release_source_holds_source_group(self):
        self.ready_release()
        self.assertIsNone(self.run_phase("release_source"), self.stdout)
        self.assertEqual(self.deleted, ["n1"])
        self.assertIn("tailnet device: deleted", self.stdout)
        self.assertFalse(self.tag_writes())
        self.assertIn("next: dispatch ph-move phase=cutover from_target=demo to_target=sample", self.stdout)
        self.assertEqual((os.environ["SF_TARGET"], os.environ["SF_IDENTITIES"], self.environment), ("demo", "deploy", "production"))
        with self.subTest("already absent"):
            self.setup_world()
            self.ready_release()
            self.holders = [("n2", mw.HOSTNAME + "-next", "sample")]
            self.assertIsNone(self.run_phase("release_source"), self.stdout)
            self.assertIn("tailnet device: already absent", self.stdout)
        with self.subTest("base seam: operator-pending"):
            self.setup_world()
            self.ready_release()
            self.holders = None
            self.assertIsNone(self.run_phase("release_source"), self.stdout)
            self.assertIn("tailnet device: operator-pending", self.stdout)
            self.assertIn(("teardown-failed", "demo", "move-device-" + KEY), self.alerts)
        with self.subTest("drill refused"):
            self.setup_world()
            self.ready_release()
            self.inputs = {"phase": "release-source", "from_target": "demo", "drill": True, "drill_target": "drill"}
            self.refused(self.run_phase("release_source"), "invalid-input")
        cases = {
            "unauthorized destination": (lambda: self.main_entries["sample"].update({"ph-ops.yml": w.OTHER}), "destination-unauthorized"),
            "destination callers absent": (lambda: self.main_entries.pop("sample"), "destination-unauthorized"),
            "fenced source not deallocated": (lambda: setattr(self, "power", "running"), "source-not-fenced"),
            "status not fenced": (lambda: self.target_files["demo"].update(status="active"), "source-not-fenced"),
            "started after the fence": (lambda: setattr(self, "activity", [self.event("start/action", timestamp=w.NOW)]),
                                        "source-started-after-fence"),
            "deallocated after the fence": (lambda: setattr(self, "deallocated_at", "2026-11-30T11:00:00+00:00"), "source-started-after-fence"),
            "unreadable Activity Log": (lambda: self.failing.add("activity"), "source-state-unknown"),
            "malformed Activity Log": (lambda: setattr(self, "activity", [{"operationName": None}]), "source-state-unknown"),
            "destination holds the hostname": (lambda: setattr(self, "holders", [("n1", mw.HOSTNAME, "demo"), ("n3", mw.HOSTNAME, "sample")]),
                                               "device-ambiguous"),
            "two source-owned holders": (lambda: setattr(self, "holders", [("n1", mw.HOSTNAME, "demo"), ("n4", mw.HOSTNAME, "demo")]),
                                         "device-ambiguous"),
            "recorded node is not the holder": (lambda: setattr(self, "holders", [("n5", mw.HOSTNAME, "demo")]), "device-ambiguous"),
            "missing source tag": (lambda: self.tags.pop("sf-approved-sha"), "source-unauthorized"),
            "source tag differs from the manifest": (lambda: self.tags.update({"sf-approved-sha": w.OTHER}), "source-unauthorized"),
        }
        for name, (change, reason) in cases.items():
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_release()
                change()
                self.refused(self.run_phase("release_source"), reason)
                self.assertEqual(self.deleted, [])
                self.assertFalse(self.tag_writes())
        for name, body, reason in (("auth failure", (401, {}), "subscription-state-unknown"), ("403", (403, {}), "subscription-state-unknown"),
                                   ("timeout", None, "subscription-state-unknown"), ("absent source callers", (200, {"state": "Deleted"}), "source-unauthorized"),
                                   ("absent source and destination callers", (200, {"state": "Deleted"}), "source-unauthorized")):
            with self.subTest(skipped=name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_release()
                self.commit(move.fence_path("demo"), mw.skipped_manifest("demo", "sample"))
                if body is None:
                    self.subscription_delay = 2
                else:
                    self.subscription = body
                if "absent" in name:
                    self.main_entries.pop("primary")
                if "destination" in name:
                    self.main_entries.pop("sample")
                self.refused(self.run_phase("release_source"), reason)
                self.assertEqual(self.deleted, [])
        with self.subTest("skipped fence accepted with Warned"):
            self.setup_world()
            self.holders, self.deleted = None, []
            self.ready_release()
            self.commit(move.fence_path("demo"), mw.skipped_manifest("demo", "sample"))
            self.main_entries["demo"] = {caller: S for caller in mw.callers.CALLERS}
            self.subscription = (200, {"state": "Warned"})
            self.assertIsNone(self.run_phase("release_source"), self.stdout)
            self.assertEqual(self.deleted, ["n1"])

    def test_release_source_reads_activity_log_since_fence(self):
        fenced = datetime_of(mw.FENCED_AT)
        with self.subTest("window from the fence to now"):
            self.ready_release()
            self.now = fenced + timedelta(days=3)
            self.assertIsNone(self.run_phase("release_source"), self.stdout)
            listed = [e for e in self.log if e[0] == "activity-list"]
            # The window starts at the fence's final backup (before its stop request), not at fenced_at.
            self.assertEqual(listed, [("activity-list", w.vm_id(), mw.BACKUP_AT, self.now.isoformat(), "5000")] * 2)
        backup = datetime_of(mw.BACKUP_AT)
        with self.subTest("deallocate/action between the final backup and fenced_at passes"):
            self.setup_world()
            self.holders, self.deleted = None, []
            self.ready_release()
            self.now = fenced + timedelta(days=3)
            self.activity = [self.event("deallocate/action", timestamp=backup + timedelta(minutes=20))]
            self.assertIsNone(self.run_phase("release_source"), self.stdout)
            self.assertEqual(self.deleted, ["n1"])
        with self.subTest("start/action between the final backup and fenced_at refuses"):
            self.setup_world()
            self.holders, self.deleted = None, []
            self.ready_release()
            self.now = fenced + timedelta(days=3)
            self.activity = [self.event("start/action", timestamp=backup + timedelta(minutes=10)),
                             self.event("deallocate/action", timestamp=backup + timedelta(minutes=20))]
            self.refused(self.run_phase("release_source"), "source-started-after-fence")
            self.assertEqual(self.deleted, [])
        late = [self.event("deallocate/action", timestamp=fenced + timedelta(hours=1, minutes=n)) for n in range(60)]
        cases = {
            "start 7 h after the fence": ([self.event("start/action", timestamp=fenced + timedelta(hours=7))], None,
                                          "source-started-after-fence"),
            "start after 60 other events": (late + [self.event("start/action", timestamp=fenced + timedelta(hours=3))], None,
                                            "source-started-after-fence"),
            "event cap reached": ([self.event("deallocate/action", timestamp=fenced + timedelta(hours=1))] * 3, 3,
                                  "source-state-unknown"),
            "fence older than the retention": ([], None, "source-state-unknown"),
        }
        for name, (events, cap, reason) in cases.items():
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_release()
                self.now = fenced + (timedelta(days=89) if "retention" in name else timedelta(days=3))
                self.activity = events
                if cap is not None:
                    self.patch(mock.patch.object(move, "ACTIVITY_MAX_EVENTS", cap))
                self.refused(self.run_phase("release_source"), reason)
                self.assertEqual(self.deleted, [])
                self.assertNotIn("device-delete", self.names())

    def test_release_source_skipped_fence_warned_needs_source_stopped(self):
        """A skipped fence never turned messaging off; a Warned subscription can still run the source VM."""
        def skipped(state):
            self.setup_world()
            self.holders, self.deleted = [("n1", mw.HOSTNAME, "demo"), ("n2", mw.HOSTNAME + "-next", "sample")], []
            self.ready_release()
            self.commit(move.fence_path("demo"), mw.skipped_manifest("demo", "sample"))
            self.main_entries["demo"] = {caller: S for caller in mw.callers.CALLERS}
            self.subscription = (200, {"state": state})
        with self.subTest("Warned and running refuses"):
            skipped("Warned")
            self.power = "running"
            self.refused(self.run_phase("release_source"), "source-not-fenced")
            self.assertEqual(self.deleted, [])
            self.assertNotIn("device-delete", self.names())
        with self.subTest("Warned and deallocated proceeds"):
            skipped("Warned")
            self.power = "deallocated"
            self.assertIsNone(self.run_phase("release_source"), self.stdout)
            self.assertEqual(self.deleted, ["n1"])
        with self.subTest("Disabled reads no power state"):
            skipped("Disabled")
            self.power = "running"
            power = mock.Mock(side_effect=AssertionError("no VM call for a disabled subscription"))
            self.patch(mock.patch.object(azure, "power_state", power))
            self.assertIsNone(self.run_phase("release_source"), self.stdout)
            power.assert_not_called()
            self.assertEqual(self.deleted, ["n1"])

    def test_release_source_waits_out_the_activity_log_lag(self):
        """Azure often leaves the deallocated status without a time; the ProvisioningState time backs the check."""
        fenced = datetime_of(mw.FENCED_AT)
        cases = {
            "operation after the fence inside the lag": (timedelta(minutes=5), [], "source-state-unknown"),
            "operation after the fence outside the lag, start logged": (
                timedelta(hours=2), [("start/action", timedelta(hours=2, minutes=5))], "source-started-after-fence"),
            "no operation time at all": (None, [], "source-state-unknown"),
        }
        for name, (before_now, events, reason) in cases.items():
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = [("n1", mw.HOSTNAME, "demo"), ("n2", mw.HOSTNAME + "-next", "sample")], []
                self.ready_release()
                self.now = fenced + timedelta(hours=3)
                self.deallocated_at = None
                self.provisioned_at = None if before_now is None else (self.now - before_now).isoformat()
                self.activity = [self.event(op, timestamp=self.now - ago) for op, ago in events]
                self.refused(self.run_phase("release_source"), reason)
                self.assertEqual(self.deleted, [])
                self.assertNotIn("device-delete", self.names())
        with self.subTest("release inside the lag of the fence itself refuses"):
            # A restart that ended before fenced_at may not be in the Activity Log yet.
            self.setup_world()
            self.holders, self.deleted = [("n1", mw.HOSTNAME, "demo"), ("n2", mw.HOSTNAME + "-next", "sample")], []
            self.ready_release()
            self.now = fenced + timedelta(minutes=10)
            self.deallocated_at = None
            self.provisioned_at = (fenced - timedelta(minutes=1)).isoformat()
            self.refused(self.run_phase("release_source"), "source-state-unknown")
            self.assertEqual(self.deleted, [])
        with self.subTest("last operation before the fence passes once the lag is over"):
            self.setup_world()
            self.holders, self.deleted = [("n1", mw.HOSTNAME, "demo"), ("n2", mw.HOSTNAME + "-next", "sample")], []
            self.ready_release()
            self.now = fenced + timedelta(minutes=40)
            self.deallocated_at = None
            self.provisioned_at = (fenced - timedelta(minutes=1)).isoformat()
            self.assertIsNone(self.run_phase("release_source"), self.stdout)
            self.assertEqual(self.deleted, ["n1"])

    def test_release_source_refuses_unreadable_fence_manifest(self):
        self.ready_release()
        self.unreadable.add(move.fence_path("demo"))
        self.refused(self.run_phase("release_source"), "move-manifest-unreadable")
        self.assertEqual(self.deleted, [])
        with self.subTest("absent stays missing"):
            self.setup_world()
            self.holders, self.deleted = None, []
            self.ready_release()
            self.files.clear()
            self.refused(self.run_phase("release_source"), "move-manifest-missing")

    def test_release_source_final_instance_view_must_be_deallocated(self):
        """A start that the lagging Activity Log misses still shows in the final pass's instance view."""
        for holders in (None, "list"):
            with self.subTest(holders=holders):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_release()
                if holders is None:
                    self.holders = None
                reads = []

                def started():
                    # The second pass: power_state read deallocated, then the source starts before the instance view.
                    reads.append(1)
                    if len(reads) == 2:
                        self.power, self.deallocated_at = "running", None
                self.hooks["activity-list"] = started
                self.refused(self.run_phase("release_source"), "source-started-after-fence")
                self.assertEqual(self.deleted, [])
                self.assertNotIn("device-delete", self.names())
                self.assertNotIn("operator-pending", self.stdout)
                self.assertNotIn(("teardown-failed", "demo", "move-device-" + KEY), self.alerts)
        real = azure.az
        for name, statuses in (("no power state", [{"code": "ProvisioningState/succeeded"}]),
                               ("two power states", [{"code": "PowerState/deallocated"}, {"code": "PowerState/running"}])):
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_release()
                view = {"instanceView": {"statuses": statuses}}
                self.patch(mock.patch.object(azure, "az", lambda *a, **k: view if list(a[:2]) == ["vm", "get-instance-view"] else real(*a, **k)))
                self.refused(self.run_phase("release_source"), "source-state-unknown")
                self.assertEqual(self.deleted, [])

    def test_cutover_refuses_while_old_device_present(self):
        self.ready_cutover()
        self.holders = [("n2", mw.HOSTNAME + "-next", "demo"), ("n1", mw.HOSTNAME, "primary")]
        self.refused(self.run_phase("cutover"), "old-device-present")
        self.assertFalse([e for e in self.log if e[0] in ("command", "tags", "start")])
        self.assertEqual(self.deleted, [])
        with self.subTest("the source's device has another name"):
            self.setup_world()
            self.ready_cutover()
            self.holders = [("n2", mw.HOSTNAME, "demo"), ("n1", mw.HOSTNAME + "-next", "primary")]
            error = self.run_phase("cutover")
            self.refused(error, "old-device-present")
            self.assertIn("phase=release-source from_target=primary to_target=demo", error.guidance)
            self.assertFalse([e for e in self.log if e[0] in ("command", "tags", "start")])
        with self.subTest("base seam"):
            self.setup_world()
            self.ready_cutover()
            self.holders = None
            self.refused(self.run_phase("cutover"), "tailnet-device-list-unavailable")
            self.assertFalse([e for e in self.log if e[0] in ("command", "tags", "start")])

    def test_cutover_refuses_until_host_commands_exist(self):
        # Issue 83 P-E and the node rename: without them cutover refuses before any host command.
        self.ready_cutover()
        self.patch(mock.patch.object(move, "CUTOVER_HOST_COMMANDS", False))
        self.refused(self.run_phase("cutover"), "cutover-host-commands-unavailable")
        self.assertFalse([e for e in self.log if e[0] in ("command", "start", "rename-node")], self.log)
        self.assertNotIn("CUTOVER MANIFEST", self.stdout)

    def test_cutover_refuses_unresolved_handoff(self):
        # authorize leaves the journal awaiting handoff; set-hostname and messaging would refuse on the host.
        self.ready_cutover()
        self.kit["last-op"] = w.journal("healthy-awaiting-handoff", candidate=S, previous=None)
        self.refused(self.run_phase("cutover"), "handoff-unresolved")
        self.assertFalse(self.has("sfctl", "set-hostname"))
        self.assertFalse(self.has("sfctl", "messaging"))
        self.assertNotIn("rename-node", self.names())
        self.assertNotIn("CUTOVER MANIFEST", self.stdout)

    def test_cutover_refuses_unreadable_journal(self):
        # An unreadable sfctl status must not count as a resolved journal.
        self.ready_cutover()
        self.patch(mock.patch.object(move.runcmd, "kit_status", lambda target: None))
        self.refused(self.run_phase("cutover"), "handoff-unresolved")
        self.assertFalse(self.has("sfctl", "set-hostname"))
        self.assertFalse(self.has("sfctl", "messaging"))
        self.assertNotIn("CUTOVER MANIFEST", self.stdout)

    def test_cutover_validates_manifest_before_messaging_on(self):
        self.ready_cutover()
        self.patch(mock.patch.object(move, "cutover_manifest_valid", lambda value, f, t: False))
        error = self.run_phase("cutover")
        self.assertIsInstance(error, context.WorkflowError, self.stdout)
        self.assertEqual((error.outcome, error.reason), ("invalid-state", "cutover manifest malformed"))
        self.assertFalse(self.has("sfctl", "messaging", "on"))
        self.assertNotIn("CUTOVER MANIFEST", self.stdout)
        self.assertNotIn(("restore-pending", "demo", "move-cutover-" + KEY), self.alerts)

    def test_cutover_at_is_set_after_messaging_on(self):
        self.ready_cutover()
        start = self.now
        self.hooks["health"] = lambda: setattr(self, "now", self.now + timedelta(minutes=1))
        self.assertIsNone(self.run_phase("cutover"), self.stdout)
        text = self.stdout.split("CUTOVER MANIFEST config/receipts/move-cutover-demo.json\n", 1)[1].split("\n", 1)[0]
        manifest = __import__("json").loads(text)
        on = self.command_index("sfctl", "messaging", "on")
        health = self.command_index("sfctl", "health", start=on)
        self.assertGreaterEqual(health, 0)
        self.assertEqual(datetime_of(manifest["cutover_at"]), self.now)
        self.assertGreater(self.now, start)

    def test_cutover_health_before_and_after_messaging(self):
        with self.subTest("unhealthy before messaging on"):
            self.ready_cutover()
            self.hooks["set-hostname"] = lambda: self.health.update(healthy=False)
            self.refused(self.run_phase("cutover"), "deploy-failed")
            self.assertIn("MagicDNS: paperclip.example.ts.net is demo", self.stdout)
            self.assertTrue(self.has("sfctl", "set-hostname"))
            self.assertFalse(self.has("sfctl", "messaging"))
            self.assertNotIn("CUTOVER MANIFEST", self.stdout)
            self.assertNotIn(("restore-pending", "demo", "move-cutover-" + KEY), self.alerts)
        with self.subTest("unhealthy after messaging on"):
            self.setup_world()
            self.holders, self.deleted = None, []
            self.ready_cutover()
            self.hooks["health"] = lambda: self.health.update(healthy=not self.has("sfctl", "messaging", "on"))
            self.refused(self.run_phase("cutover"), "deploy-failed")
            on = self.command_index("sfctl", "messaging", "on")
            off = self.command_index("sfctl", "messaging", "off", start=on)
            self.assert_order(on, off)
            self.assertIn("messaging: off after a failed cutover", self.stdout)
            self.assertNotIn("CUTOVER MANIFEST", self.stdout)
            self.assertNotIn(("restore-pending", "demo", "move-cutover-" + KEY), self.alerts)
        with self.subTest("messaging on fails"):
            self.setup_world()
            self.holders, self.deleted = None, []
            self.ready_cutover()
            self.failing.add("messaging")
            self.refused(self.run_phase("cutover"), "deploy-failed")
            self.assertTrue(self.has("sfctl", "messaging", "off"))
            self.assertIn("messaging off failed; operator must turn it off", self.stdout)
            self.assertIn(("deploy-failed", "demo", "move-cutover-messaging-demo"), self.alerts)
            self.assertNotIn("CUTOVER MANIFEST", self.stdout)

    def test_cutover_precondition_and_manifest(self):
        self.ready_cutover()
        self.assertIsNone(self.run_phase("cutover"), self.stdout)
        rename = self.command_index("sfctl", "set-hostname", mw.HOSTNAME + "." + mw.DOMAIN)
        node = self.index(lambda e: e[0] == "rename-node")
        before = self.command_index("sfctl", "health", start=node)
        on = self.command_index("sfctl", "messaging", "on")
        health = self.command_index("sfctl", "health", start=on)
        self.assert_order(rename, node, before, on, health)
        self.assertFalse(self.has("sfctl", "messaging", "off"))
        self.assertIn("MagicDNS: paperclip.example.ts.net is demo", self.stdout)
        self.assertIn(("restore-pending", "demo", "move-cutover-" + KEY), self.alerts)
        self.assertIn("CUTOVER MANIFEST config/receipts/move-cutover-demo.json", self.stdout)
        self.assertIn('NEXT set "default_target": "demo" in config/instance.tfvars.json in the same review', self.stdout)
        self.assertFalse(self.github_writes)
        renamed = (("rename not shown", lambda: [("n2", mw.HOSTNAME + "-next", "demo")]),
                   ("another owner holds the hostname", lambda: [("n2", mw.HOSTNAME, "demo"), ("n9", mw.HOSTNAME, "primary")]),
                   ("empty device list", lambda: []))
        for name, after in renamed:
            with self.subTest(magicdns=name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_cutover()
                self.holders = lambda after=after: after() if self.renamed else [("n2", mw.HOSTNAME + "-next", "demo")]
                self.refused(self.run_phase("cutover"), "deploy-failed")
                self.assertTrue(self.has("sfctl", "set-hostname"))
                self.assertFalse(self.has("sfctl", "messaging", "on"))
                self.assertNotIn(("restore-pending", "demo", "move-cutover-" + KEY), self.alerts)
                self.assertNotIn("CUTOVER MANIFEST", self.stdout)
                self.assertNotIn("MagicDNS:", self.stdout)
        with self.subTest("set-hostname alone does not rename the node"):
            self.setup_world()
            self.holders, self.deleted = None, []
            self.ready_cutover()
            self.patch(mock.patch.object(move, "rename_node", lambda target, hostname: True))
            self.refused(self.run_phase("cutover"), "deploy-failed")
            self.assertTrue(self.has("sfctl", "set-hostname"))
            self.assertFalse(self.renamed)
            self.assertFalse(self.has("sfctl", "messaging", "on"))
            self.assertNotIn("CUTOVER MANIFEST", self.stdout)
        with self.subTest("base rename seam"):
            self.setup_world()
            self.holders, self.deleted = None, []
            self.ready_cutover()
            self.patch(mock.patch.object(move, "rename_node", BASE_RENAME))
            self.refused(self.run_phase("cutover"), "deploy-failed")
            self.assertFalse(self.has("sfctl", "messaging", "on"))
        for name, change, reason in (("no destination tag", lambda: self.tags.pop("sf-approved-sha"), "destination-unauthorized"),
                                     ("a caller differs", lambda: self.main_entries["demo"].update({"ph-power.yml": w.OTHER}), "destination-unauthorized"),
                                     ("skipped fence", lambda: self.commit(move.fence_path("primary"), mw.skipped_manifest()), "secret-rotation-unavailable")):
            with self.subTest(name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_cutover()
                change()
                self.refused(self.run_phase("cutover"), reason)
                self.assertFalse([e for e in self.log if e[0] in ("command", "start")])


class ReleaseEvidenceTests(MoveTestCase):
    """PR15 A (issue 97): release-source prints a RELEASE manifest that cutover requires (D1)."""

    def release(self):
        lines = self.stdout.splitlines()
        return __import__("json").loads(lines[lines.index("RELEASE MANIFEST config/receipts/move-release-demo.json") + 1])

    def test_release_source_prints_release_manifest(self):
        fence = mw.fence_manifest("demo", "sample", vm_id=w.vm_id(), tailnet_node_id="n1")
        for following, holders in (("release-source", None), ("cutover", [("n2", mw.HOSTNAME + "-next", "sample")])):
            with self.subTest(following=following):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.ready_release()
                self.files.pop(move.release_path("demo"))
                if holders is not None:
                    self.holders = holders
                log_reads = []

                def read():
                    self.now += timedelta(minutes=1)
                    log_reads.append(self.now)
                self.hooks["activity-list"] = read
                self.assertIsNone(self.run_phase("release_source"), self.stdout)
                manifest = self.release()
                self.assertTrue(move.release_manifest_valid(manifest, "demo", "sample"))
                self.assertEqual(set(manifest), move.RELEASE_KEYS)
                self.assertEqual((manifest["fence_run_id"], manifest["fence_attempt"], manifest["backup_id"], manifest["fenced_at"],
                                  manifest["source_approved_sha"]),
                                 (fence["run_id"], fence["attempt"], fence["backup"]["backup_id"], fence["fenced_at"],
                                  fence["source_approved_sha"]))
                self.assertEqual((manifest["run_id"], manifest["attempt"], manifest["workflow_sha"]), (w.RUN, w.ATTEMPT, S))
                # Never later than the last check: a start after it is not covered.
                self.assertLess(datetime_of(manifest["checked_at"]), log_reads[-1])
                self.assertEqual(self.deleted, [])
                self.assertIn("NEXT commit config/receipts/move-release-demo.json with exactly this content through review",
                              self.stdout)
                self.assertIn("next: dispatch ph-move phase=" + following + " from_target=demo to_target=sample", self.stdout)
                self.assertEqual(self.github_writes, [])

    def test_the_device_is_deleted_only_after_the_record_is_committed(self):
        """Issue 139: a run that dies after the deletion loses nothing that cutover needs."""
        self.ready_release()
        self.files.pop(move.release_path("demo"))
        self.assertIsNone(self.run_phase("release_source"), self.stdout)
        self.assertEqual(self.deleted, [])
        record = self.release()
        self.commit(move.release_path("demo"), record)

        def dies(node):
            self.deleted.append(node)
            self.holders = [("n2", mw.HOSTNAME + "-next", "sample")]
            raise RuntimeError("the runner is gone")
        self.patch(mock.patch.object(move, "delete_device", dies))
        self.assertIsNotNone(self.run_phase("release_source"))
        self.assertEqual(self.deleted, ["n1"])
        fence = self.files[move.fence_path("demo")]
        self.assertEqual(move._release_evidence("demo", "sample", fence), record)
        with self.subTest("a retry finds no device and prints no second record"):
            self.stdout = ""
            self.assertIsNone(self.run_phase("release_source"), self.stdout)
            self.assertNotIn("RELEASE MANIFEST", self.stdout)
            self.assertIn("tailnet device: already absent", self.stdout)
            self.assertIn("next: dispatch ph-move phase=cutover", self.stdout)
        for name, change in (("another fence", dict(fence_run_id="6")), ("the run of the fence", dict(run_id="7")),
                             ("not valid", dict(extra=True))):
            with self.subTest("a record that does not count: " + name):
                self.setup_world()
                self.holders, self.deleted = None, []
                self.patch(mock.patch.object(move, "delete_device", self.delete))
                self.ready_release()
                self.commit(move.release_path("demo"), mw.release_manifest("demo", "sample", **change))
                self.assertIsNone(self.run_phase("release_source"), self.stdout)
                self.assertEqual(self.deleted, [])
                self.assertEqual(self.release()["fence_run_id"], "7")
        with self.subTest("a record that cannot be read"):
            self.setup_world()
            self.holders, self.deleted = None, []
            self.ready_release()
            self.unreadable.add(move.release_path("demo"))
            self.refused(self.run_phase("release_source"), "move-manifest-unreadable")
            self.assertEqual(self.deleted, [])

    def test_release_source_no_manifest_while_operator_pending(self):
        self.ready_release()
        self.holders = None
        self.assertIsNone(self.run_phase("release_source"), self.stdout)
        self.assertIn("tailnet device: operator-pending", self.stdout)
        self.assertIn(("teardown-failed", "demo", "move-device-" + KEY), self.alerts)
        self.assertNotIn("RELEASE MANIFEST", self.stdout)
        self.assertIn("no RELEASE manifest: re-run release-source once the tailnet device helper exists", self.stdout)
        self.assertIn("next: dispatch ph-move phase=release-source from_target=demo to_target=sample", self.stdout)
        self.assertNotIn("phase=cutover", self.stdout)

    def test_release_source_no_manifest_after_skipped_fence(self):
        self.ready_release()
        self.commit(move.fence_path("demo"), mw.skipped_manifest("demo", "sample"))
        self.main_entries["demo"] = {caller: S for caller in mw.callers.CALLERS}
        self.subscription = (200, {"state": "Deleted"})
        self.assertIsNone(self.run_phase("release_source"), self.stdout)
        self.assertEqual(self.deleted, ["n1"])
        self.assertNotIn("RELEASE MANIFEST", self.stdout)

    def assert_no_host_change(self):
        self.assertFalse([e for e in self.log if e[0] in ("command", "start", "tags", "rename-node")], self.log)
        self.assertNotIn("CUTOVER MANIFEST", self.stdout)

    def test_cutover_refuses_without_release_manifest(self):
        self.ready_cutover()
        self.files.pop(move.release_path("primary"))
        error = self.run_phase("cutover")
        self.refused(error, "move-manifest-missing")
        self.assertIn(move.release_path("primary"), error.guidance)
        self.assert_no_host_change()
        self.assertNotIn("device-list", self.names())

    def test_cutover_refuses_invalid_release_manifest(self):
        for name, change in (("extra key", dict(extra=True)), ("another destination", dict(to_target="sample")),
                             ("no time of the check", dict(checked_at=None)), ("malformed backup ID", dict(backup_id="x" * 32)),
                             ("source SHA null", dict(source_approved_sha=None)), ("malformed stamp", dict(run_id="0"))):
            with self.subTest(name):
                self.setup_world()
                self.ready_cutover()
                self.commit(move.release_path("primary"), mw.release_manifest(**change))
                self.refused(self.run_phase("cutover"), "move-manifest-invalid")
                self.assert_no_host_change()

    def test_cutover_refuses_release_for_another_fence(self):
        for name, change in (("fence_run_id", dict(fence_run_id="6")), ("fence_attempt", dict(fence_attempt="2")),
                             ("backup_id", dict(backup_id="2" * 32)),
                             ("fenced_at", dict(fenced_at="2026-11-30T10:31:00+00:00")),
                             ("source_approved_sha", dict(source_approved_sha=w.OTHER))):
            with self.subTest(name):
                self.setup_world()
                self.ready_cutover()
                self.commit(move.release_path("primary"), mw.release_manifest(**change))
                self.refused(self.run_phase("cutover"), "move-release-invalid")
                self.assert_no_host_change()

    def test_cutover_refuses_release_from_fence_run(self):
        self.ready_cutover()
        self.commit(move.release_path("primary"), mw.release_manifest(run_id="7", attempt="1"))
        self.refused(self.run_phase("cutover"), "move-release-invalid")
        self.assert_no_host_change()
        with self.subTest("another attempt of the fence's run is a separate release-source run"):
            self.setup_world()
            self.ready_cutover()
            self.commit(move.release_path("primary"), mw.release_manifest(run_id="7", attempt="2"))
            self.assertIsNone(self.run_phase("cutover"), self.stdout)

    def test_cutover_rechecks_release_before_first_host_change(self):
        self.ready_cutover()
        listed = self.holders

        def holders():
            if "device-list" not in self.names()[:-1]:
                self.commit(move.release_path("primary"), mw.release_manifest(backup_id="2" * 32))
            return listed()
        self.holders = holders
        self.refused(self.run_phase("cutover"), "move-release-invalid")
        self.assert_no_host_change()
        self.assertFalse(self.maintenance_writes())

    def test_cutover_two_devices_name_hostname(self):
        self.ready_cutover()
        self.holders = [("n2", mw.HOSTNAME, "demo"), ("n3", mw.HOSTNAME, "demo")]
        self.refused(self.run_phase("cutover"), "old-device-present")
        self.assert_no_host_change()

    def test_cutover_destination_already_holds_hostname(self):
        self.ready_cutover()
        self.renamed = True  # a resumed cutover: the destination's node already carries the configured hostname
        self.assertIsNone(self.run_phase("cutover"), self.stdout)
        self.assertIn("tailnet: destination already holds " + mw.HOSTNAME, self.stdout)
        self.assertIn("CUTOVER MANIFEST config/receipts/move-cutover-demo.json", self.stdout)

    def test_release_manifest_inside_activity_log_lag_invalid(self):
        fenced = datetime_of(mw.FENCED_AT)
        for minutes, valid in ((29, False), (30, True), (60, True)):
            with self.subTest(minutes=minutes):
                value = mw.release_manifest(checked_at=(fenced + timedelta(minutes=minutes)).isoformat())
                self.assertIs(move.release_manifest_valid(value, "primary", "demo"), valid)
        self.ready_cutover()
        self.commit(move.release_path("primary"), mw.release_manifest(checked_at=(fenced + timedelta(minutes=10)).isoformat()))
        self.refused(self.run_phase("cutover"), "move-manifest-invalid")
        self.assert_no_host_change()


class DecommissionTests(TeardownBase, unittest.TestCase):
    def setUp(self):
        self.setup_world()
        self.patch(mock.patch.object(move, "now", lambda: self.now))
        self.use_phase("decommission")
        self.inputs.update(confirm=rw.RG, confirm_destroy="DESTROY demo")
        self.values["default_target"] = "sample"
        self.target_files["demo"]["status"] = "fenced"
        self.main_entries["sample"] = {caller: S for caller in mw.callers.CALLERS}
        self.commit(move.fence_path("demo"), mw.fence_manifest("demo", "sample", vm_id=w.vm_id()))
        self.commit(move.cutover_path("sample"), mw.cutover_manifest())
        # Decommission stays closed until the move host commands exist; these tests open it.
        self.patch(mock.patch.object(move, "TAILNET_DEVICE_HELPER", True))
        self.patch(mock.patch.object(move, "CUTOVER_HOST_COMMANDS", True))
        # The vault fence receipt the fence wrote for the live VM, and its successful fence run (PR15: trusted receipt).
        fence = mw.fence_manifest("demo", "sample", vm_id=w.vm_id())
        self.records["move-fence-7-1.json"] = dict(
            {key: fence[key] for key in ("from_target", "to_target", "vm_id", "backup", "fenced_at", "source_approved_sha",
                                         "tailnet_node_id", "messaging", "fence_skipped", "subscription_state", "run_id",
                                         "attempt", "workflow_sha")},
            vm_guid=w.GUID, stop_operation_id="7-1")
        self.fence_run("7", "1", fence["fenced_at"])

    def decommission(self):
        return self.run_deploy(move.decommission)

    def assert_closed(self, error, reason, kind="deploy-failed"):
        self.assertEqual(deploy.reason_of(error), reason, self.stdout)
        self.assertEqual(self.kinds(), [kind])
        self.assertFalse([e for e in self.log if e[0] in ("command", "start", "deallocate", "tf-plan", "apply")], self.log)

    def kinds(self):
        """Failure alerts; PR15's untrusted-receipt alerts are checked separately (untrusted())."""
        return [entry[1] for entry in self.log if entry[0] == "alert" and not entry[2].startswith("fence-receipt-untrusted-")]

    def untrusted(self):
        return [entry[2] for entry in self.log if entry[0] == "alert" and entry[2].startswith("fence-receipt-untrusted-")]

    def test_decommission_uses_destroy_protocol(self):
        calls = []
        real = teardown.run_destroy_protocol
        with mock.patch.object(teardown, "run_destroy_protocol", lambda *a, **k: (calls.append((a, k)), real(*a, **k))[1]):
            error = self.decommission()
        self.assertEqual(calls, [(("demo", None), {"confirm": rw.RG, "confirm_destroy": "DESTROY demo",
                                                   "expected_vm": (w.vm_id(), w.GUID)})])
        self.assertTrue([e for e in self.log if e[0] in ("vm_show", "command")])
        self.assertIsNone(error, self.stdout)
        receipt = self.records["destroy-" + KEY + ".json"]
        self.assertEqual((receipt["target"], receipt["destroyed"]), ("demo", True))
        self.assertTrue([line for line in self.stdout.splitlines()
                         if line.startswith('{"destroyed":true') and '"target":"demo"' in line], self.stdout)
        for name, change, reason in (
                ("too early", lambda: self.commit(move.cutover_path("sample"), mw.cutover_manifest(at=w.NOW - timedelta(days=6))), "decommission-too-early"),
                ("no cutover manifest", lambda: self.files.pop(move.cutover_path("sample")), "move-manifest-missing"),
                ("no fence manifest", lambda: self.files.pop(move.fence_path("demo")), "move-manifest-missing"),
                ("default not switched", lambda: self.values.update(default_target="demo"), "cutover-not-effective"),
                ("callers differ from the cutover SHA", lambda: self.main_entries["sample"].update({"ph-ops.yml": w.OTHER}), "destination-unauthorized")):
            with self.subTest(name):
                self.setUp()
                change()
                error = self.decommission()
                self.assertEqual(deploy.reason_of(error), reason)
                self.assertEqual(self.kinds(), ["deploy-failed"])
                self.assertFalse([e for e in self.log if e[0] in ("command", "start", "tf-plan", "apply")])
        with self.subTest("wrong confirm_destroy"):
            self.setUp()
            self.inputs["confirm_destroy"] = "DESTROY other"
            error = self.decommission()
            self.assertEqual((deploy.reason_of(error), error.guidance), ("invalid-input", "confirm_destroy"))
            self.assertEqual(self.kinds(), ["teardown-failed"])
        with self.subTest("backup_receipt with the source VM present"):
            self.setUp()
            self.inputs["backup_receipt"] = rw.BACKUP_ID
            error = self.decommission()
            self.assertEqual(deploy.reason_of(error), "backup-receipt-invalid")
            self.assertEqual(self.kinds().count("teardown-failed"), 1)
            self.assertNotIn("deploy-failed", self.kinds())
            self.assertEqual(self.log[-1][0] if self.log[-1][0] == "status-update" else
                             [e for e in self.log if e[0] == "status-update"][-1][0], "status-update")
            last_update = max(i for i, e in enumerate(self.log) if e[0] == "status-update")
            self.assertGreater(last_update, self.index(lambda e: e[0] in ("vm_show", "command")))


    def test_decommission_closed_until_move_host_commands(self):
        for flag in ("TAILNET_DEVICE_HELPER", "CUTOVER_HOST_COMMANDS"):
            with self.subTest(flag):
                self.setUp()
                self.patch(mock.patch.object(move, flag, False))
                error = self.decommission()
                self.assert_closed(error, "move-prerequisites-unavailable")
                self.assertIn("recovery hold", error.guidance)
                self.assertFalse([e for e in self.log if e[0] == "vm_show"])

    def test_decommission_needs_the_vault_fence_receipt(self):
        receipt = "move-fence-7-1.json"
        for name, change in (
                ("missing", lambda: self.records.pop(receipt)),
                ("another VM", lambda: self.records[receipt].update(vm_id=w.vm_id("other"))),
                ("another backup", lambda: self.records[receipt]["backup"].update(backup_id="2" * 32)),
                ("another run", lambda: self.records[receipt].update(run_id="8")),
                ("another workflow SHA", lambda: self.records[receipt].update(workflow_sha=w.OTHER)),
                ("no vm_guid", lambda: self.records[receipt].pop("vm_guid")),
                ("skipped in the receipt", lambda: self.records[receipt].update(fence_skipped=True))):
            with self.subTest(name):
                self.setUp()
                change()
                error = self.decommission()
                # Issue 139: invalid content that a real fence run wrote refuses as a receipt that cannot be checked.
                invalid = name in ("another run", "no vm_guid", "skipped in the receipt")
                self.assert_closed(error, "fence-receipts-invalid" if invalid else "move-manifest-invalid")
                self.assertFalse([e for e in self.log if e[0] == "vm_show"])
                self.assertEqual(self.untrusted(), [])
        with self.subTest("a false receipt keeps its alert when another one refuses"):
            self.setUp()
            self.records[receipt].pop("vm_guid")
            self.records["move-fence-9-1.json"] = {}  # GitHub knows no run 9
            self.assert_closed(self.decommission(), "fence-receipts-invalid")
            self.assertEqual(self.untrusted(), ["fence-receipt-untrusted-move-fence-9-1.json"])
        with self.subTest("skipped fence"):
            self.setUp()
            self.commit(move.fence_path("demo"), mw.skipped_manifest("demo", "sample"))
            error = self.decommission()
            self.assert_closed(error, "secret-rotation-unavailable")
            self.assertFalse([e for e in self.log if e[0] == "vm_show"])

    def test_decommission_reads_trusted_receipt(self):
        """PR15 B.6: a host overwrite (a newer blob version naming another VM) is ignored: the oldest version decides."""
        receipt = "move-fence-7-1.json"
        original = copy_of(self.records[receipt])
        forged = dict(original, vm_guid=str(uuid.UUID(int=93)))
        self.receipt_versions[receipt] = [("2026-11-30T10:30:00.1Z", original), ("2026-12-01T09:00:00Z", forged)]
        self.records[receipt] = forged
        calls = []
        real = teardown.run_destroy_protocol
        with mock.patch.object(teardown, "run_destroy_protocol", lambda *a, **k: (calls.append(k["expected_vm"]), real(*a, **k))[1]):
            self.assertIsNone(self.decommission(), self.stdout)
        self.assertEqual(calls, [(w.vm_id(), w.GUID)])
        with self.subTest("a newer trusted fence than the committed manifest's refuses"):
            self.setUp()
            later = dict(copy_of(original), run_id="8", stop_operation_id="8-1", fenced_at="2026-11-30T11:00:00+00:00",
                         backup=dict(original["backup"], completed_at="2026-11-30T10:50:00+00:00"))
            self.records["move-fence-8-1.json"] = later
            self.fence_run("8", "1", later["fenced_at"])
            self.assert_closed(self.decommission(), "move-manifest-invalid")
            self.assertFalse([e for e in self.log if e[0] == "vm_show"])
        with self.subTest("a receipt without a real fence run is untrusted"):
            self.setUp()
            self.fence_runs.clear()
            self.assert_closed(self.decommission(), "move-manifest-invalid")
            self.assertEqual(self.untrusted(), ["fence-receipt-untrusted-" + receipt])

    def test_decommission_refuses_a_rebuilt_vm(self):
        with self.subTest("live VM rebuilt under the same name"):
            self.setUp()
            self.vm["vmId"] = str(uuid.UUID(int=91))
            error = self.decommission()
            self.assert_closed(error, "vm-identity-changed", "teardown-failed")
            self.assertNotIn("destroy-" + KEY + ".json", self.records)
        with self.subTest("parked VM was another instance"):
            self.setUp()
            self.vm_present = False
            self.inputs["backup_receipt"] = rw.BACKUP_ID
            self.records["park-150-1.json"] = dict(target="demo", vm_id=w.vm_id(), vm_guid=str(uuid.UUID(int=92)),
                                                   backup_id=rw.BACKUP_ID, run_id="150", attempt="1", sha=S,
                                                   parked_at=(w.NOW - timedelta(hours=2)).isoformat())
            error = self.decommission()
            self.assert_closed(error, "vm-identity-changed", "teardown-failed")
            self.assertNotIn("destroy-" + KEY + ".json", self.records)


class DrillCleanupTests(TeardownBase, unittest.TestCase):
    def test_drill_cleanup_through_teardown(self):
        self.setup_world()
        self.workflow, self.job_id, self.environment = "ph-teardown.yml", "host", "production"
        self.values.update(drill_target="drill", prefix="example")
        self.target_files["drill"] = dict(mw.entry("drill", "rg-example-drill"), is_drill=True,
                                          subscription_resource_id="/subscriptions/" + mw.VAULT)
        self.patch(mock.patch.object(config, "host", lambda t: {"resource_group_name": self.target_files[t]["resource_group_name"],
                                                                "subscription_id": w.SUBSCRIPTION}))
        os.environ.update(SF_TARGET="drill", GITHUB_JOB="host", SF_WORKFLOW="ph-teardown.yml")
        Path(os.environ["GITHUB_OUTPUT"]).write_text("")
        self.assertEqual(resolve.resolve("drill"), "drill")
        self.assertEqual(Path(os.environ["GITHUB_OUTPUT"]).read_text(), "target=drill\n")
        self.assertTrue(move.drill_valid("drill"))
        self.assertIn(("ph-teardown.yml", "host", "production"), teardown.DESTROY_JOBS)
        # The final backup belongs to the drill target and its VM, as backup.sh writes it there.
        self.record_edit = lambda record, stored: (record.update(target="drill"), stored.update(target="drill"))
        self.commit("config/host-drill.tfvars.json", {"vm_size": "Standard_B2as_v2", "location": "eastus"})
        self.log.clear()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            try:
                teardown.run_destroy_protocol("drill", None, confirm="rg-example-drill", confirm_destroy="DESTROY drill")
                error = None
            except context.WorkflowError as exc:
                error = exc
        stdout = buffer.getvalue()
        self.assertIsNone(error, (deploy.reason_of(error) if error else None, getattr(error, "guidance", None), stdout))
        receipt = self.records["destroy-" + KEY + ".json"]
        self.assertEqual((receipt["target"], receipt["destroyed"]), ("drill", True))
        self.assertTrue([line for line in stdout.splitlines()
                         if line.startswith('{"destroyed":true') and '"target":"drill"' in line], stdout)


class DrillOps(Fixture, unittest.TestCase):
    """D.5's ops half on the drill target (fixtures/ops/support.py with config.is_drill true); not collected alone."""

    def setUp(self):
        self.setup_fixture()
        self.patch(mock.patch.object(config, "is_drill", return_value=True))
        self.patch(mock.patch.object(ops, "drill_valid", return_value=True))

    def runTest(self):
        pass

    def before_authorize(self, case):
        # The drill after restore: no sf-approved-sha, a completed restore, running for the 3 h cap.
        del self.vm["tags"]["sf-approved-sha"]
        self.kit = {"last-op": {"operation": "restore", "phase": "complete", "completed_at": self.now.isoformat()},
                    "last-backup": None, "service-op": None}
        self.started = self.now - timedelta(hours=3)
        self.run_ops()
        case.assertEqual(self.commands(), [])
        case.assertIn("sha-mismatch", self.alert_kinds())
        case.assertIn(("deallocate",), self.log)

    def after_authorize(self, case):
        # After authorize: sf-approved-sha equals the ph-ops SHA, the pre-upgrade backup, the journal awaiting handoff.
        self.kit["last-op"] = {"protocol": 1, "operation": "upgrade", "phase": "healthy-awaiting-handoff",
                               "candidate_sha": self.sha, "previous_sha": None}
        self.started = self.now - timedelta(hours=1)
        # The kit refuses every backup, the delivery's canary included, until the upgrade journal is resolved
        # (kit/backup-restore.py require_resolved_upgrade); the shared ops fake does not, so this wrapper does.
        base = self.command

        def command(target, name, mode="normal", *, identity=None):
            inner = base(target, name, mode, identity=identity)

            def run(argv, **kwargs):
                last = self.kit.get("last-op") or {}
                if (list(argv) == ["sfctl", "set-backup-credential"] and kwargs.get("canary")
                        and last.get("operation") == "upgrade" and last.get("phase") not in ops.RESOLVED_PHASES):
                    self.log.append(("command", list(argv), kwargs))
                    return runcmd.CommandResult(1, "", "")
                return inner.run(argv, **kwargs)
            return mock.Mock(run=run)
        self.patch(mock.patch.object(runcmd, "RunCommand", side_effect=command))
        self.run_ops()
        names = [entry[0] for entry in self.log]
        case.assertIn("health", names)
        case.assertNotIn("sha-mismatch", self.alert_kinds())
        sas = [name for name, _ in self.writes if name.rsplit("/", 1)[-1].startswith("sas-")]
        case.assertFalse(sas, self.log)
        case.assertTrue([c for c in self.commands() if c[1] == ["sfctl", "set-backup-credential"] and c[2].get("canary")],
                        self.log)
        case.assertIn("re-mint: credential delivery failed or deferred", self.status_text())
        # The handoff completes (issue 83 P-E); the next ph-ops run renews the credential.
        self.kit["last-op"]["phase"] = "complete"
        self.log.clear()
        self.run_ops()
        sas = [name for name, _ in self.writes if name.rsplit("/", 1)[-1].startswith("sas-")]
        case.assertTrue(sas, self.log)
        case.assertTrue([c for c in self.commands() if c[1] == ["sfctl", "set-backup-credential"]], self.log)


if __name__ == "__main__":
    unittest.main()

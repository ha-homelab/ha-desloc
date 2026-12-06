"""Keep the Code-Review alert reopen schedule narrow and idempotent.

Alert #7 was dismissed because one direct owner push was never reviewed. The
finding clears itself once that push leaves Scorecard's 30-commit window, and
`scorecard-alert-reopen.yml` exists only to reopen the alert at that point so a
future unreviewed changeset raises it again.

That workflow could quietly stop being harmless: reopening on a stale or
unreadable analysis, reopening an alert that is already open on every schedule
run, or widening the token permissions. These assertions pin the schedule, its
permissions and the exact decision, and they run the workflow's own script
against a stubbed `gh` so the shipped code is what gets exercised.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_FILE = ROOT / ".github/workflows/scorecard-alert-reopen.yml"
SPEC = importlib.util.spec_from_file_location(
    "workflow_contracts", ROOT / "scripts/workflow_contracts.py"
)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("Cannot load workflow contract checks")
CONTRACTS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CONTRACTS)

SCRIPT = re.compile(r"python3 - <<'PY'\n(?P<script>.*?)\nPY", re.DOTALL)
ALERT_ENV = "${{ inputs.alert-number || '7' }}"
REPO_ENV = "${{ github.repository }}"
TOKEN_ENV = "${{ github.token }}"
ALERT_ID = "7"
DEFAULT_BRANCH = "main"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40
RUN_ID = 555
GH_STUB = '''#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

world_path = Path(os.environ["FAKE_GH_WORLD"])
world = json.loads(world_path.read_text())
args = sys.argv[1:]
calls = world.setdefault("calls", [])


def save():
    world_path.write_text(json.dumps(world))


def fail(message):
    print(message, file=sys.stderr)
    sys.exit(1)


if args[:1] == ["run"] and args[1:2] == ["download"]:
    directory = Path(args[args.index("--dir") + 1])
    directory.mkdir(parents=True, exist_ok=True)
    if world.get("artifact_download_fails"):
        fail("no artifact found")
    (directory / "results.sarif").write_text(json.dumps(world["sarif"]))
    calls.append({"command": "download", "run": args[2]})
    save()
    sys.exit(0)

if args[:1] != ["api"]:
    fail("unsupported gh invocation: " + " ".join(args))

remaining = args[1:]
method = "GET"
if "-X" in remaining:
    index = remaining.index("-X")
    method = remaining[index + 1]
    del remaining[index:index + 2]
payload = None
if "--input" in remaining:
    index = remaining.index("--input")
    del remaining[index:index + 2]
    payload = json.load(sys.stdin)
path = remaining[0]
calls.append({"method": method, "path": path, "payload": payload})
save()

prefix = "repos/" + world["repo"]
alert_path = prefix + "/code-scanning/alerts/" + str(world["alert"]["number"])
if method == "PATCH" and path == alert_path:
    world["alert"]["state"] = (payload or {}).get("state", world["alert"]["state"])
    save()
    print(json.dumps(world["alert"]))
    sys.exit(0)
if method == "POST" and path == alert_path + "/comments":
    if world.get("comment_fails"):
        fail("comment rejected")
    world.setdefault("comments", []).append((payload or {}).get("body"))
    save()
    print(json.dumps({"id": 1}))
    sys.exit(0)
if method != "GET":
    fail("unexpected " + method + " " + path)

if path == prefix:
    print(json.dumps({"default_branch": world["default_branch"]}))
elif path.startswith(prefix + "/commits/"):
    print(json.dumps({"sha": world["head"]}))
elif path == alert_path:
    print(json.dumps(world["alert"]))
elif path.startswith(prefix + "/actions/workflows/") and "/runs?" in path:
    print(json.dumps({"workflow_runs": world["runs"]}))
elif path.startswith(prefix + "/actions/runs/") and path.endswith("/artifacts"):
    artifacts = [] if world.get("no_artifacts") else [world["artifact"]]
    print(json.dumps({"artifacts": artifacts}))
else:
    fail("unexpected GET " + path)
'''


class ScorecardAlertWorkflowContract(unittest.TestCase):
    """Pin the schedule, its blast radius and the script it runs."""

    @classmethod
    def setUpClass(cls):
        cls.source = WORKFLOW_FILE.read_text(encoding="utf-8")
        cls.workflow = yaml.safe_load(cls.source)
        cls.jobs = cls.workflow["jobs"]

    def triggers(self):
        """`on` parses as the boolean key with the default loader; accept both."""
        return self.workflow.get("on") or self.workflow.get(True) or {}

    def step(self):
        steps = [step for step in self.jobs["reopen"]["steps"] if SCRIPT.search(step.get("run") or "")]
        self.assertEqual(
            len(steps), 1, "scorecard-alert-reopen.yml must run its inline check exactly once"
        )
        return steps[0]

    def test_only_a_schedule_and_a_manual_dispatch_trigger_it(self):
        triggers = self.triggers()
        self.assertIsInstance(triggers, dict, "the workflow must declare explicit triggers")
        self.assertEqual(
            set(triggers),
            {"schedule", "workflow_dispatch"},
            f"the reopen job must not gain another trigger; found {sorted(triggers)}",
        )
        entries = triggers["schedule"]
        self.assertIsInstance(entries, list, "schedule must be a list of cron entries")
        self.assertEqual(len(entries), 1, f"expected one schedule entry, found {entries}")
        cron = entries[0].get("cron")
        self.assertRegex(
            cron or "", r"^[0-9]{1,2} \* \* \* \*$", f"expected an hourly cron entry, found {cron!r}"
        )
        self.assertLessEqual(int((cron or "99").split()[0]), 59, f"invalid minute in cron {cron!r}")

    def test_the_alert_number_is_named_with_the_dismissed_alert_as_default(self):
        env = self.step().get("env") or {}
        self.assertEqual(env.get("ALERT_NUMBER"), ALERT_ENV, "the alert id must stay overridable but default to #7")
        self.assertEqual(env.get("REPO"), REPO_ENV, "the job must act on the repository it runs in")
        self.assertEqual(env.get("GH_TOKEN"), TOKEN_ENV, "the job must use the workflow token")
        inputs = self.triggers().get("workflow_dispatch", {}).get("inputs") or {}
        self.assertIn("alert-number", inputs, "a manual run must be able to name another alert")

    def test_permissions_stay_scoped_to_the_alert(self):
        self.assertEqual(
            self.workflow.get("permissions"),
            {},
            "the workflow must start with no permissions and grant them per job",
        )
        self.assertEqual(
            self.jobs["reopen"].get("permissions"),
            {"actions": "read", "contents": "read", "security-events": "write"},
            "the reopen job needs only to read the run and write code-scanning alerts",
        )
        for scope, label in ((self.workflow, "workflow"), (self.jobs["reopen"], "job")):
            for permission, level in (scope.get("permissions") or {}).items():
                if level == "write":
                    self.assertEqual(
                        permission, "security-events", f"{label} must not write {permission}"
                    )

    def test_repeated_runs_collapse(self):
        concurrency = self.workflow.get("concurrency") or {}
        self.assertEqual(concurrency.get("group"), "scorecard-alert-reopen", "runs must share one group")
        self.assertIs(concurrency.get("cancel-in-progress"), True, "a newer run must replace a pending one")

    def test_the_job_cannot_hang(self):
        self.assertEqual(self.jobs["reopen"].get("runs-on"), "ubuntu-latest")
        timeout = self.jobs["reopen"].get("timeout-minutes")
        self.assertIsInstance(timeout, int, "the job needs an explicit timeout")
        self.assertLessEqual(timeout, 15, f"the job does too little to need {timeout} minutes")

    def test_actions_stay_immutably_pinned(self):
        CONTRACTS.validate_workflow_pins(WORKFLOW_FILE.name, self.workflow, None)
        references = [
            step["uses"]
            for step in self.jobs["reopen"]["steps"]
            if step.get("uses")
        ]
        self.assertEqual(
            len(references), 1, f"the workflow needs only the audited runner hardening action; found {references}"
        )
        self.assertRegex(
            references[0],
            r"^step-security/harden-runner@[0-9a-f]{40}$",
            "the hardening action must stay SHA-pinned",
        )


class ScorecardAlertDecisionContract(unittest.TestCase):
    """Run the workflow's own script against a stubbed `gh`."""

    @classmethod
    def setUpClass(cls):
        workflow = yaml.safe_load(WORKFLOW_FILE.read_text(encoding="utf-8"))
        runs = [step.get("run") or "" for step in workflow["jobs"]["reopen"]["steps"]]
        match = next((SCRIPT.search(run) for run in runs if SCRIPT.search(run)), None)
        if match is None:
            raise RuntimeError("scorecard-alert-reopen.yml must keep its inline check")
        cls.script = match.group("script")

    def world(self, **overrides):
        world = {
            "repo": "ha-homelab/ha-desloc",
            "default_branch": DEFAULT_BRANCH,
            "head": HEAD,
            "alert": {"number": int(ALERT_ID), "state": "dismissed"},
            "runs": [{"id": RUN_ID, "head_sha": HEAD, "conclusion": "success"}],
            "artifact": {"name": "SARIF file", "expired": False},
            "sarif": {
                "runs": [
                    {
                        "results": [
                            {"ruleId": "BranchProtectionID", "message": {"text": "score is 4"}}
                        ]
                    }
                ]
            },
            "calls": [],
        }
        world.update(overrides)
        return world

    def run_script(self, world, alert_number=ALERT_ID):
        with tempfile.TemporaryDirectory(prefix="scorecard-alert-") as directory:
            root = Path(directory)
            binary = root / "bin"
            binary.mkdir()
            stub = binary / "gh"
            stub.write_text(GH_STUB, encoding="utf-8")
            stub.chmod(0o755)
            world_file = root / "world.json"
            world_file.write_text(json.dumps(world), encoding="utf-8")
            environment = {
                "PATH": f"{binary}{os.pathsep}{os.environ.get('PATH', '')}",
                "REPO": world["repo"],
                "ALERT_NUMBER": alert_number,
                "GH_TOKEN": "contract-token",
                "FAKE_GH_WORLD": str(world_file),
            }
            process = subprocess.run(
                [sys.executable, "-c", self.script],
                env=environment,
                capture_output=True,
                text=True,
            )
            return process, json.loads(world_file.read_text(encoding="utf-8"))

    def patches(self, world):
        return [call for call in world["calls"] if call.get("method") == "PATCH"]

    def assert_stays_dismissed(self, world, message):
        self.assertEqual(world["alert"]["state"], "dismissed", message)
        self.assertEqual(self.patches(world), [], message)

    def test_reopens_once_the_latest_analysis_has_no_finding(self):
        process, world = self.run_script(self.world())
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(world["alert"]["state"], "open", process.stdout)
        self.assertEqual(
            [call["payload"] for call in self.patches(world)],
            [{"state": "open"}],
            "the only allowed mutation is reopening the alert",
        )
        self.assertEqual(len(world.get("comments") or []), 1, "the reopen must leave a reason")
        self.assertIn(f"run {RUN_ID}", world["comments"][0])
        self.assertIn("Reopened alert", process.stdout)

    def test_reopens_when_the_report_has_no_findings_at_all(self):
        process, world = self.run_script(self.world(sarif={"runs": [{"results": []}]}))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(world["alert"]["state"], "open", process.stdout)

    def test_an_open_alert_is_left_alone(self):
        process, world = self.run_script(self.world(alert={"number": int(ALERT_ID), "state": "open"}))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.patches(world), [], "an open alert must not be patched again")
        self.assertIn("already open", process.stdout)

    def test_a_fixed_alert_is_not_reopened(self):
        process, world = self.run_script(self.world(alert={"number": int(ALERT_ID), "state": "fixed"}))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.patches(world), [], "a fixed alert cannot and must not be reopened")

    def test_the_alert_stays_dismissed_while_the_finding_remains(self):
        finding = "score is 9: Found 29/30 approved changesets -- score normalized to 9"
        sarif = {"runs": [{"results": [{"ruleId": "CodeReviewID", "message": {"text": finding}}]}]}
        process, world = self.run_script(self.world(sarif=sarif))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_stays_dismissed(world, "a reported finding must keep the alert dismissed")
        self.assertIn("29/30", process.stdout)

    def test_a_stale_analysis_does_not_decide(self):
        runs = [{"id": RUN_ID, "head_sha": OTHER_HEAD, "conclusion": "success"}]
        process, world = self.run_script(self.world(runs=runs))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_stays_dismissed(world, "an analysis of an older commit must not reopen anything")
        self.assertIn("waiting for the next analysis", process.stdout)

    def test_a_missing_analysis_does_not_decide(self):
        process, world = self.run_script(self.world(runs=[]))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_stays_dismissed(world, "no successful analysis means nothing to reopen on")

    def test_an_expired_artifact_does_not_decide(self):
        process, world = self.run_script(self.world(artifact={"name": "SARIF file", "expired": True}))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_stays_dismissed(world, "an expired report must not count as clean")
        self.assertFalse(
            [call for call in world["calls"] if call.get("command") == "download"],
            "an expired artifact must not be downloaded",
        )

    def test_a_missing_artifact_does_not_decide(self):
        process, world = self.run_script(self.world(no_artifacts=True))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_stays_dismissed(world, "a Scorecard run without its report proves nothing")

    def test_an_unreadable_report_does_not_decide(self):
        process, world = self.run_script(self.world(sarif={"runs": []}))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_stays_dismissed(world, "a SARIF without analysis runs must not count as clean")

    def test_a_failing_download_fails_the_job_instead_of_reopening(self):
        process, world = self.run_script(self.world(artifact_download_fails=True))
        self.assertNotEqual(process.returncode, 0, "a failed download must surface, not reopen")
        self.assert_stays_dismissed(world, "a failed download proves nothing about the finding")

    def test_a_failing_comment_does_not_undo_the_reopen(self):
        process, world = self.run_script(self.world(comment_fails=True))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(world["alert"]["state"], "open", "the alert stays reopened")
        self.assertIn("Warning", process.stdout)

    def test_reopening_is_idempotent_across_runs(self):
        first, world = self.run_script(self.world())
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(world["alert"]["state"], "open")
        second, world = self.run_script(world)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(
            len(self.patches(world)), 1, "a second schedule run must not patch the alert again"
        )
        self.assertEqual(len(world.get("comments") or []), 1, "the reason must not be duplicated")
        self.assertIn("already open", second.stdout)

    def test_the_alert_number_is_validated_before_any_call(self):
        process, world = self.run_script(self.world(), alert_number="seven")
        self.assertNotEqual(process.returncode, 0, "a non-numeric alert id must fail the job")
        self.assertEqual(world["calls"], [], "an invalid alert id must not reach the API")


if __name__ == "__main__":
    unittest.main()

"""Keep the dismissed Scorecard alert reopen schedule narrow and idempotent.

Alert #1 (BranchProtectionID) was dismissed because branch protection cannot be
maximal on this repository, and alert #7 (CodeReviewID) because one direct owner
push was never reviewed. Each finding clears itself once the state behind it
changes, and `scorecard-alert-reopen.yml` exists only to reopen the matching
alert at that point so a future weakened ruleset or unreviewed changeset raises
it again.

That workflow could quietly stop being harmless: reopening on a stale or
unreadable analysis, reopening an alert that is still reported or already open on
every schedule run, judging an alert whose rule it does not know, or widening the
token permissions. These assertions pin the schedule, its permissions and the
exact per-alert decision, and they run the workflow's own script against a
stubbed `gh` so the shipped code is what gets exercised.
"""

import ast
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
MANAGED_ALERTS = {
    "1": ("BranchProtectionID", "Branch-Protection"),
    "7": ("CodeReviewID", "Code-Review"),
}
DEFAULT_ALERT_NUMBERS = "1,7"
ALERTS_ENV = f"${{{{ inputs.alert-numbers || '{DEFAULT_ALERT_NUMBERS}' }}}}"
REPO_ENV = "${{ github.repository }}"
TOKEN_ENV = "${{ github.token }}"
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
alerts_prefix = prefix + "/code-scanning/alerts/"
number = path[len(alerts_prefix):].split("/")[0] if path.startswith(alerts_prefix) else ""
alert = world["alerts"].get(number) if number else None

if method == "PATCH" and path == alerts_prefix + number:
    if not world.get("patch_ignored"):
        if world.get("patch_lands_fixed"):
            alert["state"] = "fixed"
        else:
            alert["state"] = (payload or {}).get("state", alert["state"])
    save()
    print(json.dumps(alert))
    sys.exit(0)
if method != "GET":
    fail("unexpected " + method + " " + path)

if path == prefix:
    print(json.dumps({"default_branch": world["default_branch"]}))
elif path.startswith(prefix + "/commits/"):
    print(json.dumps({"sha": world["head"]}))
elif path == alerts_prefix + number:
    print(json.dumps(alert))
elif path.startswith(prefix + "/actions/workflows/") and "/runs?" in path:
    print(json.dumps({"workflow_runs": world["runs"]}))
elif path.startswith(prefix + "/actions/runs/") and path.endswith("/artifacts"):
    artifacts = [] if world.get("no_artifacts") else [world["artifact"]]
    print(json.dumps({"artifacts": artifacts}))
else:
    fail("unexpected GET " + path)
'''


class ScorecardAlertWorkflowContract(unittest.TestCase):
    """Pin the schedule, its blast radius, the managed alerts and the script."""

    @classmethod
    def setUpClass(cls):
        cls.source = WORKFLOW_FILE.read_text(encoding="utf-8")
        cls.workflow = yaml.safe_load(cls.source)
        cls.jobs = cls.workflow["jobs"]
        mapping = re.search(r"MANAGED_ALERTS = (\{.*?\n\s*\})", cls.source, re.DOTALL)
        if mapping is None:
            raise RuntimeError("scorecard-alert-reopen.yml must declare MANAGED_ALERTS")
        cls.managed = ast.literal_eval(mapping.group(1))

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

    def test_the_dismissed_alerts_are_checked_by_default(self):
        env = self.step().get("env") or {}
        self.assertEqual(
            env.get("ALERT_NUMBERS"),
            ALERTS_ENV,
            "the alert list must stay overridable but default to both dismissed alerts",
        )
        self.assertEqual(env.get("REPO"), REPO_ENV, "the job must act on the repository it runs in")
        self.assertEqual(env.get("GH_TOKEN"), TOKEN_ENV, "the job must use the workflow token")
        inputs = self.triggers().get("workflow_dispatch", {}).get("inputs") or {}
        self.assertIn("alert-numbers", inputs, "a manual run must be able to narrow the checks")
        self.assertEqual(
            set(DEFAULT_ALERT_NUMBERS.split(",")),
            set(self.managed),
            "the schedule default must cover every alert the job knows how to judge",
        )

    def test_both_dismissed_alerts_keep_their_rule(self):
        self.assertEqual(
            self.managed,
            MANAGED_ALERTS,
            "Branch-Protection (#1) and Code-Review (#7) must stay mapped to their SARIF rules",
        )

    def test_permissions_stay_scoped_to_the_alerts(self):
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

    def results(self, *rules):
        return {
            "runs": [
                {
                    "results": [
                        {"ruleId": rule, "message": {"text": f"{rule} finding"}}
                        for rule in rules
                    ]
                }
            ]
        }

    def world(self, **overrides):
        world = {
            "repo": "ha-homelab/ha-desloc",
            "default_branch": DEFAULT_BRANCH,
            "head": HEAD,
            "alerts": {
                "1": {"number": 1, "state": "dismissed"},
                "7": {"number": 7, "state": "dismissed"},
            },
            "runs": [{"id": RUN_ID, "head_sha": HEAD, "conclusion": "success"}],
            "artifact": {"name": "SARIF file", "expired": False},
            "sarif": self.results(),
            "calls": [],
        }
        world.update(overrides)
        return world

    def run_script(self, world, alert_numbers=DEFAULT_ALERT_NUMBERS, summary=None):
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
                "ALERT_NUMBERS": alert_numbers,
                "GH_TOKEN": "contract-token",
                "FAKE_GH_WORLD": str(world_file),
            }
            if summary is not None:
                environment["GITHUB_STEP_SUMMARY"] = str(summary)
            process = subprocess.run(
                [sys.executable, "-c", self.script],
                env=environment,
                capture_output=True,
                text=True,
            )
            return process, json.loads(world_file.read_text(encoding="utf-8"))

    def patches(self, world):
        return [call for call in world["calls"] if call.get("method") == "PATCH"]

    def state(self, world, number):
        return world["alerts"][str(number)]["state"]

    def assert_both_stay_dismissed(self, world, message):
        self.assertEqual(self.state(world, 1), "dismissed", message)
        self.assertEqual(self.state(world, 7), "dismissed", message)
        self.assertEqual(self.patches(world), [], message)

    def test_reopens_each_dismissed_alert_once_its_finding_is_gone(self):
        with tempfile.TemporaryDirectory(prefix="scorecard-summary-") as directory:
            summary = Path(directory) / "summary.md"
            process, world = self.run_script(self.world(), summary=summary)
            written = summary.read_text(encoding="utf-8") if summary.exists() else ""
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.state(world, 1), "open", process.stdout)
        self.assertEqual(self.state(world, 7), "open", process.stdout)
        self.assertEqual(
            [call["payload"] for call in self.patches(world)],
            [{"state": "open"}, {"state": "open"}],
            "the only allowed mutation is reopening each alert",
        )
        self.assertIn("Reopened alert #1 (Branch-Protection)", process.stdout)
        self.assertIn("Reopened alert #7 (Code-Review)", process.stdout)
        self.assertIn(f"run {RUN_ID}", written)
        self.assertIn("Branch-Protection", written)
        self.assertIn("Code-Review", written)

    def test_a_remaining_branch_protection_finding_keeps_only_that_alert_dismissed(self):
        sarif = self.results("BranchProtectionID")
        process, world = self.run_script(self.world(sarif=sarif))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(
            self.state(world, 1), "dismissed", "a reported finding must keep the alert dismissed"
        )
        self.assertEqual(self.state(world, 7), "open", "a cleared alert must still reopen")
        self.assertEqual(
            [call["path"].rsplit("/", 1)[-1] for call in self.patches(world)],
            ["7"],
            "only the cleared alert may be patched",
        )
        self.assertIn("Branch-Protection", process.stdout)
        self.assertIn("Alert #1 stays dismissed.", process.stdout)

    def test_a_remaining_code_review_finding_keeps_only_that_alert_dismissed(self):
        sarif = self.results("CodeReviewID")
        process, world = self.run_script(self.world(sarif=sarif))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.state(world, 7), "dismissed")
        self.assertEqual(self.state(world, 1), "open")
        self.assertIn("Code-Review", process.stdout)
        self.assertIn("Alert #7 stays dismissed.", process.stdout)

    def test_an_open_alert_is_left_alone(self):
        alerts = {
            "1": {"number": 1, "state": "dismissed"},
            "7": {"number": 7, "state": "open"},
        }
        process, world = self.run_script(self.world(alerts=alerts))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(
            [call["path"].rsplit("/", 1)[-1] for call in self.patches(world)],
            ["1"],
            "an open alert must not be patched again",
        )
        self.assertIn("not dismissed", process.stdout)

    def test_a_fixed_alert_is_not_reopened(self):
        alerts = {
            "1": {"number": 1, "state": "fixed"},
            "7": {"number": 7, "state": "dismissed"},
        }
        process, world = self.run_script(self.world(alerts=alerts))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.state(world, 1), "fixed", "a fixed alert cannot be reopened")
        self.assertEqual(self.state(world, 7), "open")

    def test_a_stale_analysis_does_not_decide(self):
        runs = [{"id": RUN_ID, "head_sha": OTHER_HEAD, "conclusion": "success"}]
        process, world = self.run_script(self.world(runs=runs))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_both_stay_dismissed(world, "an analysis of an older commit must not reopen anything")
        self.assertIn("waiting for the next analysis", process.stdout)

    def test_a_missing_analysis_does_not_decide(self):
        process, world = self.run_script(self.world(runs=[]))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_both_stay_dismissed(world, "no successful analysis means nothing to reopen on")

    def test_an_expired_artifact_does_not_decide(self):
        process, world = self.run_script(
            self.world(artifact={"name": "SARIF file", "expired": True})
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_both_stay_dismissed(world, "an expired report must not count as clean")
        self.assertFalse(
            [call for call in world["calls"] if call.get("command") == "download"],
            "an expired artifact must not be downloaded",
        )

    def test_a_missing_artifact_does_not_decide(self):
        process, world = self.run_script(self.world(no_artifacts=True))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_both_stay_dismissed(world, "a Scorecard run without its report proves nothing")

    def test_an_unreadable_report_does_not_decide(self):
        process, world = self.run_script(self.world(sarif={"runs": []}))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_both_stay_dismissed(world, "a SARIF without analysis runs must not count as clean")

    def test_a_failing_download_fails_the_job_instead_of_reopening(self):
        process, world = self.run_script(self.world(artifact_download_fails=True))
        self.assertNotEqual(process.returncode, 0, "a failed download must surface, not reopen")
        self.assert_both_stay_dismissed(world, "a failed download proves nothing about the findings")

    def test_a_reopen_that_does_not_take_effect_fails_the_job(self):
        process, world = self.run_script(self.world(patch_ignored=True))
        self.assertNotEqual(
            process.returncode, 0, "a patch that left the alert dismissed must surface"
        )
        self.assertEqual(self.state(world, 1), "dismissed")
        self.assertIn("stayed 'dismissed'", process.stderr)

    def test_an_alert_the_latest_analysis_already_fixed_counts_as_reopened(self):
        process, world = self.run_script(self.world(patch_lands_fixed=True))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(
            self.state(world, 1),
            "fixed",
            "a reopened alert with no instance in the latest analysis lands on fixed",
        )
        self.assertEqual(self.state(world, 7), "fixed")
        self.assertIn("Reopened alert #1 (Branch-Protection)", process.stdout)

    def test_the_job_never_posts_alert_comments(self):
        process, world = self.run_script(self.world())
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(
            [call for call in world["calls"] if call.get("method") == "POST"],
            [],
            "code scanning has no alert-comment endpoint; a POST would 404",
        )

    def test_reopening_is_idempotent_across_runs(self):
        first, world = self.run_script(self.world())
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        second, world = self.run_script(world)
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual(
            len(self.patches(world)), 2, "a second schedule run must not patch any alert again"
        )
        self.assertIn("not dismissed", second.stdout)

    def test_a_malformed_alert_list_fails_before_any_call(self):
        process, world = self.run_script(self.world(), alert_numbers="seven")
        self.assertNotEqual(process.returncode, 0, "a non-numeric alert id must fail the job")
        self.assertEqual(world["calls"], [], "an invalid alert id must not reach the API")

    def test_an_unmanaged_alert_is_rejected_before_any_call(self):
        process, world = self.run_script(self.world(), alert_numbers="1,3")
        self.assertNotEqual(process.returncode, 0, "an alert without a known rule must fail the job")
        self.assertIn("managed numeric alert ids", process.stderr)
        self.assertEqual(world["calls"], [], "an unmanaged alert must not reach the API")

    def test_a_manual_run_can_narrow_the_checks(self):
        process, world = self.run_script(self.world(), alert_numbers="7")
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.state(world, 7), "open")
        self.assertEqual(self.state(world, 1), "dismissed", "an unrequested alert must not be touched")
        self.assertFalse(
            [call for call in world["calls"] if call.get("path", "").endswith("/alerts/1")],
            "an unrequested alert must not even be read",
        )


if __name__ == "__main__":
    unittest.main()

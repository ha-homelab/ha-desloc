"""Keep the dismissed code-scanning alert reopen schedule narrow and idempotent.

Alerts were dismissed because the state behind each finding is deliberate:
branch protection cannot be maximal here (#1), one direct owner push was never
reviewed (#7), a job-level token permission is required by the workflow (#12-#18)
and an RSA key size in the tests is intentional (#11). Each finding clears itself
once that state changes, and `scorecard-alert-reopen.yml` exists only to reopen
the matching alert at that point so a future regression raises it again.

That workflow could quietly stop being harmless: reopening on a stale or
unreadable report, judging a CodeQL alert against the Scorecard report (where its
rule never appears), reopening an alert that is still reported or already open on
every schedule run, judging an alert whose rule it does not know, or widening the
token permissions. These assertions pin the schedule, its permissions, the
alert -> tool/rule mapping and the exact per-alert decision, and they run the
workflow's own script against a stubbed `gh` so the shipped code is what gets
exercised.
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
    "1": ("Scorecard", "BranchProtectionID", "Branch-Protection"),
    "7": ("Scorecard", "CodeReviewID", "Code-Review"),
    "8": ("Scorecard", "MaintainedID", "Maintained"),
    "9": ("Scorecard", "CIIBestPracticesID", "CII-Best-Practices"),
    "10": ("CodeQL", "py/weak-sensitive-data-hashing", "Weak sensitive-data hashing"),
    "11": ("CodeQL", "py/weak-crypto-key", "Weak cryptographic key"),
    "12": ("Scorecard", "TokenPermissionsID", "Token-Permissions"),
    "13": ("Scorecard", "TokenPermissionsID", "Token-Permissions"),
    "14": ("Scorecard", "TokenPermissionsID", "Token-Permissions"),
    "15": ("Scorecard", "TokenPermissionsID", "Token-Permissions"),
    "16": ("Scorecard", "TokenPermissionsID", "Token-Permissions"),
    "17": ("Scorecard", "TokenPermissionsID", "Token-Permissions"),
    "18": ("Scorecard", "TokenPermissionsID", "Token-Permissions"),
}
DEFAULT_ALERT_NUMBERS = "1,7,8,9,10,11,12,13,14,15,16,17,18"
ALERTS_ENV = f"${{{{ inputs.alert-numbers || '{DEFAULT_ALERT_NUMBERS}' }}}}"
REPO_ENV = "${{ github.repository }}"
TOKEN_ENV = "${{ github.token }}"
SCORECARD_ALERTS = "1,7"
TOKEN_PERMISSIONS_ALERTS = "12,13,14,15,16,17,18"
BADGE_ALERTS = "8,9"
HASHING_ALERT = "10"
WEAK_KEY_ALERT = "11"
DEFAULT_BRANCH = "main"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40
RUN_ID = 555
CODEQL_ANALYSIS = 900
CODEQL_ACTIONS_ANALYSIS = 901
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
accept = None
for flag in ("-H", "--header"):
    if flag in remaining:
        index = remaining.index(flag)
        accept = remaining[index + 1]
        del remaining[index:index + 2]
payload = None
if "--input" in remaining:
    index = remaining.index("--input")
    del remaining[index:index + 2]
    payload = json.load(sys.stdin)
path = remaining[0]
calls.append({"method": method, "path": path, "payload": payload, "accept": accept})
save()

prefix = "repos/" + world["repo"]
alerts_prefix = prefix + "/code-scanning/alerts/"
analyses_prefix = prefix + "/code-scanning/analyses"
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
elif path.startswith(analyses_prefix + "?"):
    print(json.dumps(world.get("codeql_analyses", [])))
elif path.startswith(analyses_prefix + "/"):
    analysis_id = path.rsplit("/", 1)[-1]
    if world.get("codeql_fetch_fails") == analysis_id:
        fail("analysis unavailable")
    entry = next(
        (item for item in world.get("codeql_analyses", []) if str(item["id"]) == analysis_id),
        None,
    )
    if entry is None:
        fail("unknown analysis " + analysis_id)
    print(json.dumps(entry["sarif"]))
elif path.startswith(prefix + "/actions/workflows/") and "/runs?" in path:
    print(json.dumps({"workflow_runs": world["runs"]}))
elif path.startswith(prefix + "/actions/runs/") and path.endswith("/artifacts"):
    artifacts = [] if world.get("no_artifacts") else [world["artifact"]]
    print(json.dumps({"artifacts": artifacts}))
else:
    fail("unexpected GET " + path)
'''


class AlertWorkflowContract(unittest.TestCase):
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
            "the alert list must stay overridable but default to every dismissed alert",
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

    def test_every_alert_keeps_its_tool_and_rule(self):
        self.assertEqual(
            self.managed,
            MANAGED_ALERTS,
            "each dismissed alert must stay mapped to the tool and SARIF rule behind it",
        )
        self.assertEqual(
            {self.managed[number][0] for number in self.managed},
            {"Scorecard", "CodeQL"},
            "the job must keep both report sources it can judge",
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
            "the reopen job needs only to read the reports and write code-scanning alerts",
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


class AlertDecisionContract(unittest.TestCase):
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
                number: {"number": int(number), "state": "dismissed"}
                for number in MANAGED_ALERTS
            },
            "runs": [{"id": RUN_ID, "head_sha": HEAD, "conclusion": "success"}],
            "artifact": {"name": "SARIF file", "expired": False},
            "sarif": self.results(),
            "codeql_analyses": [
                {"id": CODEQL_ANALYSIS, "commit_sha": HEAD, "sarif": self.results()},
                {"id": CODEQL_ACTIONS_ANALYSIS, "commit_sha": HEAD, "sarif": self.results()},
            ],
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

    def patch_targets(self, world):
        return [call["path"].rsplit("/", 1)[-1] for call in self.patches(world)]

    def state(self, world, number):
        return world["alerts"][str(number)]["state"]

    def downloads(self, world):
        return [call for call in world["calls"] if call.get("command") == "download"]

    def assert_dismissed(self, world, numbers, message):
        for number in numbers:
            self.assertEqual(self.state(world, number), "dismissed", f"alert #{number}: {message}")
        self.assertEqual(self.patches(world), [], message)

    def test_reopens_each_dismissed_alert_once_its_finding_is_gone(self):
        with tempfile.TemporaryDirectory(prefix="scorecard-summary-") as directory:
            summary = Path(directory) / "summary.md"
            process, world = self.run_script(
                self.world(), alert_numbers=SCORECARD_ALERTS, summary=summary
            )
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
        process, world = self.run_script(self.world(sarif=sarif), alert_numbers=SCORECARD_ALERTS)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(
            self.state(world, 1), "dismissed", "a reported finding must keep the alert dismissed"
        )
        self.assertEqual(self.state(world, 7), "open", "a cleared alert must still reopen")
        self.assertEqual(
            self.patch_targets(world), ["7"], "only the cleared alert may be patched"
        )
        self.assertIn("Branch-Protection", process.stdout)
        self.assertIn("Alert #1 stays dismissed.", process.stdout)

    def test_a_remaining_code_review_finding_keeps_only_that_alert_dismissed(self):
        sarif = self.results("CodeReviewID")
        process, world = self.run_script(self.world(sarif=sarif), alert_numbers=SCORECARD_ALERTS)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.state(world, 7), "dismissed")
        self.assertEqual(self.state(world, 1), "open")
        self.assertIn("Code-Review", process.stdout)
        self.assertIn("Alert #7 stays dismissed.", process.stdout)

    def test_every_token_permission_alert_reopens_from_the_shared_report(self):
        process, world = self.run_script(
            self.world(), alert_numbers=TOKEN_PERMISSIONS_ALERTS
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        for number in TOKEN_PERMISSIONS_ALERTS.split(","):
            self.assertEqual(self.state(world, number), "open", f"alert #{number}")
        self.assertEqual(len(self.patches(world)), 7, "each of the seven alerts reopens once")
        self.assertEqual(
            len(self.downloads(world)), 1, "the alerts share one Scorecard report"
        )
        self.assertIn("Reopened alert #18 (Token-Permissions)", process.stdout)

    def test_a_reported_token_permission_keeps_all_of_those_alerts_dismissed(self):
        sarif = self.results("TokenPermissionsID")
        process, world = self.run_script(
            self.world(sarif=sarif), alert_numbers=TOKEN_PERMISSIONS_ALERTS
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_dismissed(
            world,
            TOKEN_PERMISSIONS_ALERTS.split(","),
            "one reported finding keeps every alert that shares its rule dismissed",
        )
        self.assertEqual(
            process.stdout.count("Token-Permissions is still reported by"),
            1,
            "the shared finding is reported once, not once per alert",
        )

    def test_the_badge_alerts_reopen_when_the_report_no_longer_lists_them(self):
        process, world = self.run_script(self.world(), alert_numbers=BADGE_ALERTS)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.state(world, 8), "open", process.stdout)
        self.assertEqual(self.state(world, 9), "open", process.stdout)
        self.assertIn("Reopened alert #8 (Maintained)", process.stdout)
        self.assertIn("Reopened alert #9 (CII-Best-Practices)", process.stdout)

    def test_a_reported_badge_keeps_both_alerts_dismissed(self):
        sarif = self.results("MaintainedID", "CIIBestPracticesID")
        process, world = self.run_script(self.world(sarif=sarif), alert_numbers=BADGE_ALERTS)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_dismissed(
            world, ["8", "9"], "a badge the report still lists must keep its alert dismissed"
        )
        self.assertIn("Maintained", process.stdout)
        self.assertIn("CII-Best-Practices", process.stdout)

    def test_the_hashing_alert_reopens_when_no_analysis_reports_its_rule(self):
        process, world = self.run_script(self.world(), alert_numbers=HASHING_ALERT)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.state(world, 10), "open", process.stdout)
        self.assertIn("Reopened alert #10 (Weak sensitive-data hashing)", process.stdout)
        self.assertEqual(self.downloads(world), [], "a CodeQL alert needs no Scorecard artifact")

    def test_a_codeql_hashing_finding_keeps_the_alert_dismissed(self):
        analyses = [
            {
                "id": CODEQL_ANALYSIS,
                "commit_sha": HEAD,
                "sarif": self.results("py/weak-sensitive-data-hashing"),
            },
            {"id": CODEQL_ACTIONS_ANALYSIS, "commit_sha": HEAD, "sarif": self.results()},
        ]
        process, world = self.run_script(
            self.world(codeql_analyses=analyses), alert_numbers=HASHING_ALERT
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_dismissed(
            world, ["10"], "a reported hashing finding must keep the alert dismissed"
        )
        self.assertIn("Alert #10 stays dismissed.", process.stdout)

    def test_a_codeql_alert_reopens_when_no_analysis_reports_its_rule(self):
        process, world = self.run_script(self.world(), alert_numbers=WEAK_KEY_ALERT)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.state(world, 11), "open", process.stdout)
        self.assertIn("Reopened alert #11 (Weak cryptographic key)", process.stdout)
        self.assertTrue(
            any("tool_name=CodeQL" in call.get("path", "") for call in world["calls"]),
            "the CodeQL report must be scoped to its own tool",
        )
        self.assertTrue(
            any(
                "application/sarif+json" in (call.get("accept") or "")
                for call in world["calls"]
            ),
            "the analysis SARIF must be requested in SARIF format",
        )
        self.assertEqual(self.downloads(world), [], "a CodeQL alert needs no Scorecard artifact")

    def test_a_codeql_finding_in_any_analysis_keeps_the_alert_dismissed(self):
        analyses = [
            {"id": CODEQL_ANALYSIS, "commit_sha": HEAD, "sarif": self.results("py/weak-crypto-key")},
            {"id": CODEQL_ACTIONS_ANALYSIS, "commit_sha": HEAD, "sarif": self.results()},
        ]
        process, world = self.run_script(
            self.world(codeql_analyses=analyses), alert_numbers=WEAK_KEY_ALERT
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_dismissed(
            world,
            ["11"],
            "a rule reported by any analysis of the head must keep the alert dismissed",
        )
        self.assertIn("Weak cryptographic key", process.stdout)
        self.assertIn("Alert #11 stays dismissed.", process.stdout)

    def test_a_codeql_analysis_of_an_older_commit_does_not_decide(self):
        analyses = [{"id": CODEQL_ANALYSIS, "commit_sha": OTHER_HEAD, "sarif": self.results()}]
        process, world = self.run_script(
            self.world(codeql_analyses=analyses), alert_numbers=WEAK_KEY_ALERT
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_dismissed(world, ["11"], "an analysis of an older commit proves nothing")
        self.assertIn("waiting for the next analysis", process.stdout)

    def test_a_failing_codeql_download_fails_the_job_instead_of_reopening(self):
        analyses = [{"id": CODEQL_ANALYSIS, "commit_sha": HEAD, "sarif": self.results()}]
        process, world = self.run_script(
            self.world(codeql_analyses=analyses, codeql_fetch_fails=str(CODEQL_ANALYSIS)),
            alert_numbers=WEAK_KEY_ALERT,
        )
        self.assertNotEqual(process.returncode, 0, "a failed analysis fetch must surface")
        self.assert_dismissed(world, ["11"], "a failed download proves nothing")

    def test_an_unreadable_codeql_analysis_does_not_decide(self):
        analyses = [{"id": CODEQL_ANALYSIS, "commit_sha": HEAD, "sarif": {"runs": []}}]
        process, world = self.run_script(
            self.world(codeql_analyses=analyses), alert_numbers=WEAK_KEY_ALERT
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_dismissed(world, ["11"], "a CodeQL report without runs must not count as clean")
        self.assertIn("no SARIF runs", process.stdout)

    def test_a_codeql_only_alert_needs_no_scorecard_run(self):
        process, world = self.run_script(self.world(runs=[]), alert_numbers=WEAK_KEY_ALERT)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.state(world, 11), "open")
        self.assertFalse(
            [call for call in world["calls"] if "/actions/workflows/" in call.get("path", "")],
            "a CodeQL alert must not wait for a Scorecard run",
        )

    def test_a_stale_scorecard_run_holds_every_alert(self):
        runs = [{"id": RUN_ID, "head_sha": OTHER_HEAD, "conclusion": "success"}]
        process, world = self.run_script(self.world(runs=runs), alert_numbers="7,11")
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_dismissed(
            world, ["7", "11"], "an unjudgeable report must hold every alert, not just its own"
        )
        self.assertIn("waiting for the next analysis", process.stdout)

    def test_an_open_alert_is_left_alone(self):
        alerts = {
            "1": {"number": 1, "state": "dismissed"},
            "7": {"number": 7, "state": "open"},
        }
        process, world = self.run_script(self.world(alerts=alerts), alert_numbers=SCORECARD_ALERTS)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(
            self.patch_targets(world), ["1"], "an open alert must not be patched again"
        )
        self.assertIn("not dismissed", process.stdout)

    def test_a_fixed_alert_is_not_reopened(self):
        alerts = {
            "1": {"number": 1, "state": "fixed"},
            "7": {"number": 7, "state": "dismissed"},
        }
        process, world = self.run_script(self.world(alerts=alerts), alert_numbers=SCORECARD_ALERTS)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.state(world, 1), "fixed", "a fixed alert cannot be reopened")
        self.assertEqual(self.state(world, 7), "open")

    def test_a_missing_scorecard_analysis_does_not_decide(self):
        process, world = self.run_script(self.world(runs=[]), alert_numbers=SCORECARD_ALERTS)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_dismissed(world, ["1", "7"], "no successful analysis means nothing to reopen on")

    def test_an_expired_artifact_does_not_decide(self):
        process, world = self.run_script(
            self.world(artifact={"name": "SARIF file", "expired": True}),
            alert_numbers=SCORECARD_ALERTS,
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_dismissed(world, ["1", "7"], "an expired report must not count as clean")
        self.assertEqual(self.downloads(world), [], "an expired artifact must not be downloaded")

    def test_a_missing_artifact_does_not_decide(self):
        process, world = self.run_script(
            self.world(no_artifacts=True), alert_numbers=SCORECARD_ALERTS
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_dismissed(world, ["1", "7"], "a Scorecard run without its report proves nothing")

    def test_an_unreadable_scorecard_report_does_not_decide(self):
        process, world = self.run_script(
            self.world(sarif={"runs": []}), alert_numbers=SCORECARD_ALERTS
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assert_dismissed(
            world, ["1", "7"], "a SARIF without analysis runs must not count as clean"
        )

    def test_a_failing_download_fails_the_job_instead_of_reopening(self):
        process, world = self.run_script(
            self.world(artifact_download_fails=True), alert_numbers=SCORECARD_ALERTS
        )
        self.assertNotEqual(process.returncode, 0, "a failed download must surface, not reopen")
        self.assert_dismissed(world, ["1", "7"], "a failed download proves nothing")

    def test_a_reopen_that_does_not_take_effect_fails_the_job(self):
        process, world = self.run_script(
            self.world(patch_ignored=True), alert_numbers=SCORECARD_ALERTS
        )
        self.assertNotEqual(
            process.returncode, 0, "a patch that left the alert dismissed must surface"
        )
        self.assertEqual(self.state(world, 1), "dismissed")
        self.assertIn("stayed 'dismissed'", process.stderr)

    def test_an_alert_the_latest_analysis_already_fixed_counts_as_reopened(self):
        process, world = self.run_script(
            self.world(patch_lands_fixed=True), alert_numbers=SCORECARD_ALERTS
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(
            self.state(world, 1),
            "fixed",
            "a reopened alert with no instance in the latest analysis lands on fixed",
        )
        self.assertEqual(self.state(world, 7), "fixed")
        self.assertIn("Reopened alert #1 (Branch-Protection)", process.stdout)

    def test_the_job_never_posts_alert_comments(self):
        process, world = self.run_script(self.world(), alert_numbers=SCORECARD_ALERTS)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(
            [call for call in world["calls"] if call.get("method") == "POST"],
            [],
            "code scanning has no alert-comment endpoint; a POST would 404",
        )

    def test_reopening_is_idempotent_across_runs(self):
        first, world = self.run_script(self.world(), alert_numbers=SCORECARD_ALERTS)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        second, world = self.run_script(world, alert_numbers=SCORECARD_ALERTS)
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
        process, world = self.run_script(self.world(), alert_numbers="1,19")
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

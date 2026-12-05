"""Keep the Windows capture-helper check in pull-request CI.

The helper's platform branches are only exercised on a real Windows host by the
`windows-capture` job. Deleting that job or its test command would silently
remove the coverage while every other check stayed green.
"""

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/ci.yml"
JOB = "windows-capture"
TARGET = "tests/test_capture_platform.py"


class WindowsCaptureJobContract(unittest.TestCase):
    """Fail when the Windows platform check stops running."""

    @classmethod
    def setUpClass(cls):
        cls.jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    def job(self):
        self.assertIn(JOB, self.jobs, f"ci.yml must keep the {JOB} job")
        return self.jobs[JOB]

    def test_job_runs_on_a_windows_runner(self):
        runner = self.job().get("runs-on")
        self.assertIsInstance(runner, str, f"{JOB} must name its runner directly")
        self.assertIn("windows", runner.lower(), f"{JOB} must stay on a Windows runner, got {runner}")

    def test_job_runs_the_capture_platform_tests(self):
        commands = [step.get("run") or "" for step in self.job().get("steps", [])]
        matches = [command for command in commands if "pytest" in command and TARGET in command]
        self.assertEqual(
            len(matches),
            1,
            f"{JOB} must run {TARGET} exactly once with pytest; found {len(matches)}: {commands}",
        )


if __name__ == "__main__":
    unittest.main()

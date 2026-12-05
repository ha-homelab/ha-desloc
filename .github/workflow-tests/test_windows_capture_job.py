"""Keep the Windows capture-helper check in pull-request CI.

The helper's platform branches are only exercised on a real Windows host by the
`windows-capture` job. Deleting that job, skipping it, letting it fail without
failing CI or weakening its locked install would remove the coverage while
every other check stayed green.
"""

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/ci.yml"
LOCK = ROOT / ".github/requirements-windows-tests.txt"
JOB = "windows-capture"
TESTS_JOB = "tests"
TARGET = "tests/test_capture_platform.py"
MASKING_KEYS = ("if", "continue-on-error")


class WindowsCaptureJobContract(unittest.TestCase):
    """Fail when the Windows platform check stops running."""

    @classmethod
    def setUpClass(cls):
        cls.jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    def job(self):
        self.assertIn(JOB, self.jobs, f"ci.yml must keep the {JOB} job")
        return self.jobs[JOB]

    def commands(self):
        return [step.get("run") or "" for step in self.job().get("steps", [])]

    def test_job_runs_on_a_windows_runner(self):
        runner = self.job().get("runs-on")
        self.assertIsInstance(runner, str, f"{JOB} must name its runner directly")
        self.assertIn("windows", runner.lower(), f"{JOB} must stay on a Windows runner, got {runner}")

    def test_job_runs_the_capture_platform_tests(self):
        matches = [command for command in self.commands() if "pytest" in command and TARGET in command]
        self.assertEqual(
            len(matches),
            1,
            f"{JOB} must run {TARGET} exactly once with pytest; found {matches}",
        )

    def test_job_and_steps_cannot_be_skipped_or_masked(self):
        job = self.job()
        for key in MASKING_KEYS:
            self.assertNotIn(key, job, f"{JOB} must always run and always fail; remove the job-level {key}")
        for index, step in enumerate(job.get("steps", [])):
            label = step.get("name") or step.get("uses") or (step.get("run") or "")[:40]
            for key in MASKING_KEYS:
                self.assertNotIn(
                    key,
                    step,
                    f"{JOB} step {index} ({label}) must always run and always fail; remove {key}",
                )

    def test_install_stays_hash_locked(self):
        installs = [command for command in self.commands() if "pip install" in command]
        self.assertEqual(
            len(installs), 1, f"{JOB} must install its test runtime exactly once; found {installs}"
        )
        install = installs[0]
        self.assertIn("--require-hashes", install, "the Windows install must verify hashes")
        self.assertIn("--only-binary=:all:", install, "the Windows install must use wheels only")
        self.assertIn(f"-r .github/{LOCK.name}", install, "the Windows install must use its lock file")

    def test_lock_file_pins_every_requirement_with_a_hash(self):
        self.assertTrue(LOCK.is_file(), f"{JOB} must keep {LOCK.name}")
        entries = []
        for line in LOCK.read_text(encoding="utf-8").splitlines():
            stripped = line.strip().removesuffix("\\").strip()
            if stripped.startswith("--hash="):
                entries[-1][1].append(stripped)
            elif stripped and not stripped.startswith("#"):
                entries.append((stripped, []))
        self.assertTrue(entries, f"{LOCK.name} lists no requirements")
        for requirement, hashes in entries:
            name = requirement.split("==")[0]
            self.assertRegex(
                requirement,
                r"^[A-Za-z0-9][A-Za-z0-9._-]*==[0-9][^ ]*$",
                f"{LOCK.name} must pin every requirement, found {requirement}",
            )
            self.assertTrue(hashes, f"{name} in {LOCK.name} has no hash")
            for digest in hashes:
                self.assertRegex(
                    digest,
                    r"^--hash=sha256:[0-9a-f]{64}$",
                    f"{name} in {LOCK.name} has a malformed hash",
                )


class TestsJobContract(unittest.TestCase):
    """The Linux test job must keep failing CI when the tests fail."""

    @classmethod
    def setUpClass(cls):
        cls.jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]

    def job(self):
        self.assertIn(TESTS_JOB, self.jobs, f"ci.yml must keep the {TESTS_JOB} job")
        return self.jobs[TESTS_JOB]

    def test_tests_job_cannot_be_skipped_or_masked(self):
        job = self.job()
        for key in MASKING_KEYS:
            self.assertNotIn(
                key,
                job,
                f"the {TESTS_JOB} job must always run and always fail; remove the job-level {key}",
            )

    def test_pytest_step_cannot_be_skipped_or_masked(self):
        steps = [step for step in self.job().get("steps", [])
                 if "pytest" in (step.get("run") or "")]
        self.assertEqual(
            len(steps), 1, f"the {TESTS_JOB} job must run pytest exactly once; found {len(steps)}"
        )
        for key in MASKING_KEYS:
            self.assertNotIn(
                key,
                steps[0],
                f"the {TESTS_JOB} pytest step must always run and always fail; remove {key}",
            )


if __name__ == "__main__":
    unittest.main()

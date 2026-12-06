"""Guard-deletion sweep for the Bitwarden helper hardening.

Each guard named in the marketplace finding is deleted from a copy of
``fetch_usage.py`` and the one test that proves it is run against that copy.
The sweep passes only when the named test actually fails: a green test after
the guard is gone would mean the test never exercised the guard.
"""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULE_PATH = REPO_ROOT / "fetch_usage.py"
TEST_MODULE = "tests.test_bitwarden_helper"


def _neutralise_function(source, name, replacement):
    """Replace *name*'s body with a constant return, keeping its signature."""
    pattern = re.compile(
        rf"(def {re.escape(name)}\([^)]*\)(?: -> [^:]+)?:\n)(?:.*?)"
        rf"(?=\n\ndef |\n\nclass |\Z)", re.S)
    mutated, count = pattern.subn(
        lambda match: match.group(1) + f"    return {replacement}\n", source)
    if count != 1:
        raise AssertionError(f"could not delete guard {name!r} (matched {count})")
    return mutated


GUARDS = (
    ("ownership/mode chain", "_bws_file_is_trusted", "True",
     "TestVerifiedHelper.test_group_writable_helper_receives_no_token"),
    ("directory chain", "_bws_dir_is_trusted", "True",
     "TestVerifiedHelper.test_group_writable_version_directory_receives_no_token"),
    ("symlink containment", "_bws_inside_trusted_tree", "True",
     "TestVerifiedHelper.test_symlink_outside_tree_receives_no_token"),
    ("descriptor containment", "_bws_inside_trusted_tree", "True",
     "TestExecutedDescriptor.test_parent_directory_swap_before_open_is_refused"),
    ("endpoint equality", "_bws_local_profile_mismatch", "None",
     "TestPinnedEndpoint.test_local_profile_endpoint_mismatch_aborts"),
    ("persistence off", "_bws_state_opt_out_line", '""',
     "TestNoSessionPersistence.test_session_persistence_disabled"),
    ("private temp parent", "_bws_private_root", "None",
     "TestTempDirHygiene.test_shared_temp_root_directory_is_not_touched"),
    ("live run lock", "_bws_run_is_locked", "False",
     "TestTempDirHygiene.test_live_lock_is_not_removed"),
)


class TestGuardDeletionSweep(unittest.TestCase):
    def _run_named_test(self, named_test, module_path):
        env = dict(os.environ)
        env["FETCH_USAGE_UNDER_TEST"] = str(module_path)
        result = subprocess.run(
            [sys.executable, "-m", "unittest", f"{TEST_MODULE}.{named_test}"],
            cwd=str(REPO_ROOT), env=env,
            capture_output=True, text=True, timeout=180)
        return result, result.stdout + result.stderr

    def _assert_named_test_caught(self, result, output, guard, named_test):
        ran = re.search(r"Ran (\d+) tests?", output)
        self.assertIsNotNone(
            ran, f"{guard}: {named_test} did not report a test count")
        if int(ran.group(1)) != 1:
            warning = next(
                (line.strip() for line in output.splitlines()
                 if "WARNING" in line), "")
            reason = ("SKIPPED, not caught" if "skipped" in output.lower()
                      else "test missing or not run")
            self.fail(
                f"{guard}: harness error: {named_test} ran "
                f"{ran.group(1)} of 1 collected — {reason}. {warning}")
        self.assertNotIn(
            "skipped", output.lower(),
            f"{guard}: {named_test} was skipped, so guard deletion "
            "was not actually exercised")
        self.assertNotIn(
            "_FailedTest", output,
            f"{guard}: harness error: {named_test} could not be loaded")
        self.assertNotEqual(
            result.returncode, 0,
            f"{guard}: {named_test} still passed with its guard deleted")
        self.assertIn(
            f"{TEST_MODULE}.{named_test}", output,
            f"{guard}: the named failing test was not identified by its full id")

    def test_each_deleted_guard_fails_its_named_test(self):
        source = MODULE_PATH.read_text(encoding="utf-8")
        for guard, function, replacement, named_test in GUARDS:
            with self.subTest(guard=guard):
                mutated = _neutralise_function(source, function, replacement)
                with tempfile.TemporaryDirectory(prefix="ai-subs-guard-") as tmp:
                    module = Path(tmp) / "fetch_usage.py"
                    module.write_text(mutated, encoding="utf-8")
                    result, output = self._run_named_test(named_test, module)
                self._assert_named_test_caught(result, output, guard, named_test)

    def test_missing_named_test_is_a_harness_error(self):
        missing = "TestVerifiedHelper.test_this_name_does_not_exist"
        result, output = self._run_named_test(missing, MODULE_PATH)
        with self.assertRaises(AssertionError) as ctx:
            self._assert_named_test_caught(result, output, "missing-test", missing)
        self.assertIn("harness error", str(ctx.exception))
        self.assertIn("could not be loaded", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

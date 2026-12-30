"""Bitwarden Secrets Manager helper: executable proof, endpoint pin, no state.

Hermetic: the fixture lives under the real home directory (a ``/tmp`` fixture
would correctly be refused by the helper's directory-chain check), is removed
in ``tearDownClass``, and no network is used — the pinned ``bws`` is a small
shell script that records exactly what it received and returns a JSON list.

Tests load the module named by ``FETCH_USAGE_UNDER_TEST`` when the guard
deletion sweep sets it, so the same assertions can be run against a mutated
copy of ``fetch_usage.py``.
"""

import contextlib
import fcntl
import importlib.util
import io
import json
import os
import shlex
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULE_PATH = REPO_ROOT / "fetch_usage.py"


def _load_module():
    override = os.environ.get("FETCH_USAGE_UNDER_TEST", "").strip()
    path = Path(override) if override else MODULE_PATH
    spec = importlib.util.spec_from_file_location("fetch_usage_bitwarden_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch_usage = _load_module()

PROJECT_ID = "00000000-0000-0000-0000-000000000001"
TOKEN = "0.test-token-that-must-never-be-argv"
PAYLOAD = [{"key": "OPENROUTER_API_KEY", "value": "vault-key"}]
MARKERS = ("ARGV", "ENV_TOKEN", "ENV_CONFIG", "ENV_HOME", "ENV_XDG",
           "ENV_XDG_STATE", "STDIN", "END_STDIN", "CONFIG", "END_CONFIG")


class BwsTestCase(unittest.TestCase):
    """A private TMPDIR fixture with an injected trust root.

    The fixture must not depend on a writable ``$HOME``: the trust anchor is
    the fixture itself, so the suite still runs under a read-only home.
    """

    @classmethod
    def setUpClass(cls):
        try:
            cls.root = tempfile.mkdtemp(prefix="ai-subs-bwstest-")
        except OSError as exc:
            print(f"WARNING: Bitwarden helper tests skipped: cannot create a "
                  f"fixture under TMPDIR: {exc}", file=sys.stderr)
            raise unittest.SkipTest(f"TMPDIR is not writable: {exc}")
        os.chmod(cls.root, 0o700)
        real_trusted_dir = fetch_usage._trusted_dir

        def anchored_trusted_dir(path, uid=None, ancestor_uids=None,
                                 trust_root="/"):
            return real_trusted_dir(
                path, uid=uid,
                ancestor_uids=(os.getuid() if uid is None else uid,),
                trust_root=cls.root)

        cls._trusted_patcher = mock.patch.object(
            fetch_usage, "_trusted_dir", anchored_trusted_dir)
        cls._trusted_patcher.start()
        cls.addClassCleanup(cls._trusted_patcher.stop)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(getattr(cls, "root", ""), ignore_errors=True)

    def setUp(self):
        self._env_snapshot = dict(os.environ)
        self._keys_snapshot = dict(fetch_usage._LOADED_KEYS)
        fetch_usage._LOADED_KEYS.clear()
        shutil.rmtree(self.root, ignore_errors=True)
        os.makedirs(self.root, mode=0o700)
        os.chmod(self.root, 0o700)
        self.home = self.root
        self.tools = os.path.join(self.home, ".hermes", "tools")
        os.makedirs(self.tools, mode=0o755)
        self.env_dir = os.path.join(self.home, ".hermes", "profile")
        os.makedirs(self.env_dir, mode=0o700)
        self.capture = os.path.join(self.home, "capture")
        os.environ["HOME"] = self.home
        os.environ.pop("HERMES_HOME", None)
        os.environ.pop("BWS_CONFIG_FILE", None)
        os.environ.pop("BWS_PROFILE", None)
        os.environ.pop("XDG_CONFIG_HOME", None)
        os.environ.pop("BWS_SERVER_URL", None)
        os.environ.pop("OPENROUTER_API_KEY", None)
        os.environ["BWS_ACCESS_TOKEN"] = TOKEN

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env_snapshot)
        fetch_usage._LOADED_KEYS.clear()
        fetch_usage._LOADED_KEYS.update(self._keys_snapshot)

    # -- fixture builders ---------------------------------------------------
    def write_helper(self, mode=0o755, payload=PAYLOAD):
        bindir = os.path.join(self.tools, "bws-2.0.0-linux-x64")
        os.makedirs(bindir, mode=0o755, exist_ok=True)
        binary = os.path.join(bindir, "bws")
        persist_marker = self.capture + ".persist"
        body = f"""#!/bin/sh
{{
  echo ARGV
  for a in "$@"; do printf '%s\\n' "$a"; done
  echo ENV_TOKEN
  printf '%s\\n' "${{BWS_ACCESS_TOKEN-}}"
  echo ENV_CONFIG
  printf '%s\\n' "${{BWS_CONFIG_FILE-}}"
  echo ENV_HOME
  printf '%s\\n' "${{HOME-}}"
  echo ENV_XDG
  printf '%s\\n' "${{XDG_CONFIG_HOME-}}"
  echo ENV_XDG_STATE
  printf '%s\\n' "${{XDG_STATE_HOME-}}"
  echo STDIN
  cat
  echo END_STDIN
  echo CONFIG
  cat "${{BWS_CONFIG_FILE-}}" 2>/dev/null
  echo END_CONFIG
}} > {shlex.quote(self.capture)}
# Emulate bws's --server-url branch: it builds Profile::from_url() with
# state_opt_out=None and inherits the value only from a profile named
# "default"; --profile is not consulted there.  A non-opted-out call persists
# encrypted state under XDG_STATE_HOME (or $HOME/.local/state).
optout=""
if [ -f "${{BWS_CONFIG_FILE-}}" ]; then
  optout=$(awk '
    /^\\[profiles\\.default\\]/ {{ inp=1; next }}
    /^\\[/ {{ inp=0 }}
    inp && $0 ~ /^[[:space:]]*state_opt_out[[:space:]]*=[[:space:]]*"true"/ {{ print "1"; exit }}
  ' "$BWS_CONFIG_FILE" 2>/dev/null)
fi
if [ "$optout" != "1" ]; then
  printf 'persisted\\n' > {shlex.quote(persist_marker)}
  state_home="${{XDG_STATE_HOME:-$HOME/.local/state}}"
  mkdir -p "$state_home/bws" 2>/dev/null
  printf 'state\\n' > "$state_home/bws/state" 2>/dev/null
fi
printf '%s' {shlex.quote(json.dumps(payload))}
"""
        with open(binary, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(binary, mode)
        self.write_facts("bws-2.0.0-linux-x64")
        return binary

    def write_facts(self, entry):
        facts = os.path.join(self.tools, "facts.json")
        with open(facts, "w", encoding="utf-8") as fh:
            json.dump({"packages": {"bws": {"entry": entry}}}, fh)
        os.chmod(facts, 0o600)

    def write_config(self, server_url="https://vault.bitwarden.com"):
        lines = ["secrets:", "  bitwarden:", "    enabled: true",
                 f'    project_id: "{PROJECT_ID}"']
        if server_url is not None:
            lines.append(f'    server_url: "{server_url}"')
        path = os.path.join(self.env_dir, "config.yaml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.chmod(path, 0o600)
        return path

    def write_local_profile(self, server_base):
        directory = os.path.join(self.home, ".config", "bws")
        os.makedirs(directory, mode=0o700)
        path = os.path.join(directory, "config")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f'[profiles.default]\nserver_base = "{server_base}"\n')
        os.chmod(path, 0o600)
        return path

    def run_loader(self):
        errors = io.StringIO()
        with mock.patch("sys.stderr", errors):
            ok = fetch_usage.load_bitwarden_provider_keys(
                self.env_dir, {"OPENROUTER_API_KEY"})
        return ok, errors.getvalue()

    def read_capture(self):
        with open(self.capture, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        sections = {}
        current = None
        for line in lines:
            if line in MARKERS:
                current = line
                sections[current] = []
            elif current is not None:
                sections[current].append(line)
        return {name: "\n".join(values) for name, values in sections.items()}

    def assert_no_token_anywhere(self):
        self.assertFalse(os.path.exists(self.capture),
                         "the rejected helper ran and recorded its input")
        self.assertNotIn("OPENROUTER_API_KEY", os.environ)
        self.assertIsNone(fetch_usage._read_key("OPENROUTER_API_KEY"))


class TestVerifiedHelper(BwsTestCase):
    def test_legitimate_helper_receives_token_and_runs(self):
        self.write_helper()
        self.write_config()
        ok, _ = self.run_loader()
        self.assertTrue(ok)
        self.assertEqual(fetch_usage._read_key("OPENROUTER_API_KEY"), "vault-key")
        self.assertNotIn("OPENROUTER_API_KEY", os.environ)
        captured = self.read_capture()
        self.assertIn("secret", captured["ARGV"])
        self.assertIn("list", captured["ARGV"])
        self.assertEqual(captured["ENV_TOKEN"].strip(), TOKEN)
        self.assertNotIn(TOKEN, captured["ARGV"])
        self.assertNotIn(TOKEN, captured["STDIN"])

    def test_group_writable_helper_receives_no_token(self):
        self.write_helper(mode=0o775)
        self.write_config()
        ok, errors = self.run_loader()
        self.assertFalse(ok)
        self.assertIn("single-link", errors)
        self.assert_no_token_anywhere()

    def test_hard_linked_helper_receives_no_token(self):
        binary = self.write_helper()
        self.write_config()
        os.link(binary, binary + ".second-link")
        ok, errors = self.run_loader()
        # Behaviour first: this is what the guard must enforce.
        self.assertFalse(ok)
        self.assert_no_token_anywhere()
        # Wording is an extra: it must never be the only proof.
        self.assertIn("single-link", errors)

    def test_world_writable_helper_receives_no_token(self):
        self.write_helper(mode=0o777)
        self.write_config()
        ok, _ = self.run_loader()
        self.assertFalse(ok)
        self.assert_no_token_anywhere()

    def test_helper_owned_by_another_user_receives_no_token(self):
        binary = self.write_helper()
        self.write_config()
        real_stat = os.stat
        real_binary = os.path.realpath(binary)

        def stat_with_foreign_owner(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if isinstance(path, str) and os.path.realpath(path) == real_binary:
                fields = list(st)
                fields[4] = os.getuid() + 1  # st_uid
                return os.stat_result(fields)
            return st

        with mock.patch.object(fetch_usage.os, "stat", stat_with_foreign_owner):
            ok, _ = self.run_loader()
        self.assertFalse(ok)
        self.assert_no_token_anywhere()

    def test_group_writable_version_directory_receives_no_token(self):
        binary = self.write_helper()
        self.write_config()
        os.chmod(os.path.dirname(binary), 0o775)
        ok, _ = self.run_loader()
        self.assertFalse(ok)
        self.assert_no_token_anywhere()

    def test_world_writable_version_directory_receives_no_token(self):
        binary = self.write_helper()
        self.write_config()
        os.chmod(os.path.dirname(binary), 0o777)
        ok, _ = self.run_loader()
        self.assertFalse(ok)
        self.assert_no_token_anywhere()

    def test_symlink_outside_tree_receives_no_token(self):
        self.write_config()
        inside = self.write_helper()
        outside_dir = os.path.join(self.root, "outside")
        os.makedirs(outside_dir, mode=0o755)
        outside = os.path.join(outside_dir, "bws")
        os.rename(inside, outside)
        os.symlink(outside, inside)
        ok, _ = self.run_loader()
        self.assertFalse(ok)
        self.assert_no_token_anywhere()


class TestPinnedEndpoint(BwsTestCase):
    def test_configured_endpoint_is_passed_explicitly(self):
        self.write_helper()
        self.write_config("https://vault.example.com")
        ok, _ = self.run_loader()
        self.assertTrue(ok)
        argv = self.read_capture()["ARGV"].splitlines()
        position = argv.index("--server-url")
        self.assertEqual(argv[position + 1], "https://vault.example.com")

    def test_unset_endpoint_is_refused_before_spawn(self):
        # Fail closed (README): unset server_url must never silently default
        # to the US cloud and present the bootstrap token there.
        self.write_helper()
        self.write_config(server_url=None)
        ok, errors = self.run_loader()
        self.assertFalse(ok)
        self.assertIn("server_url is not set", errors)
        self.assertFalse(os.path.exists(self.capture),
                         "bws ran with a defaulted endpoint")

    def test_local_profile_endpoint_mismatch_aborts(self):
        self.write_helper()
        self.write_config("https://vault.bitwarden.com")
        self.write_local_profile("https://evil.example")
        ok, errors = self.run_loader()
        self.assertFalse(ok)
        self.assertIn("refusing the vault", errors)
        self.assert_no_token_anywhere()

    def test_local_profile_endpoint_match_is_allowed(self):
        self.write_helper()
        self.write_config("https://vault.bitwarden.com")
        self.write_local_profile("https://vault.bitwarden.com")
        ok, _ = self.run_loader()
        self.assertTrue(ok)

    def test_plain_http_endpoint_is_refused(self):
        self.write_helper()
        self.write_config("http://vault.example.com")
        ok, errors = self.run_loader()
        self.assertFalse(ok)
        self.assertIn("must be an https URL", errors)
        self.assert_no_token_anywhere()

    def test_endpoint_with_embedded_credentials_is_refused(self):
        self.write_helper()
        self.write_config("https://user:pass@vault.example.com")
        ok, errors = self.run_loader()
        self.assertFalse(ok)
        self.assertIn("must be an https URL", errors)
        self.assert_no_token_anywhere()

    def test_endpoint_with_a_quote_is_refused(self):
        self.write_helper()
        self.write_config('https://vault.example.com/a"b')
        ok, errors = self.run_loader()
        self.assertFalse(ok)
        self.assertIn("must be an https URL", errors)
        self.assert_no_token_anywhere()

    def test_endpoint_with_query_or_fragment_is_refused(self):
        for url in ("https://vault.example.com/?x=1",
                    "https://vault.example.com/#fragment"):
            with self.subTest(url=url):
                self.write_helper()
                self.write_config(url)
                ok, errors = self.run_loader()
                self.assertFalse(ok)
                self.assertIn("must be an https URL", errors)
                self.assert_no_token_anywhere()

    def test_mismatch_log_omits_query_and_fragment(self):
        self.write_helper()
        self.write_config("https://vault.bitwarden.com")
        self.write_local_profile(
            "https://evil.example/v?token=SECRET#fragment")
        ok, errors = self.run_loader()
        self.assertFalse(ok)
        self.assertIn("https://evil.example/v", errors)
        self.assertNotIn("SECRET", errors)
        self.assertNotIn("fragment", errors)
        self.assert_no_token_anywhere()

    def test_non_numeric_port_in_configured_endpoint_is_refused(self):
        self.write_helper()
        self.write_config("https://vault.bitwarden.com:abc")
        ok, errors = self.run_loader()
        self.assertFalse(ok)
        self.assertIn("must be an https URL", errors)
        self.assert_no_token_anywhere()

    def test_non_numeric_port_in_local_profile_does_not_kill_the_fetch(self):
        self.write_helper()
        self.write_config("https://vault.bitwarden.com")
        self.write_local_profile("https://vault.example.com:abc")
        ok, errors = self.run_loader()
        self.assertFalse(ok)
        self.assertIn("refusing the vault", errors)
        self.assert_no_token_anywhere()


class TestNoSessionPersistence(BwsTestCase):
    def test_session_persistence_disabled(self):
        self.write_helper()
        self.write_config()
        ok, _ = self.run_loader()
        self.assertTrue(ok)
        captured = self.read_capture()
        config_path = captured["ENV_CONFIG"].strip()
        self.assertTrue(config_path)
        self.assertNotEqual(config_path,
                            os.path.join(self.home, ".config", "bws", "config"))
        # bws's --server-url branch inherits state_opt_out only from the
        # profile literally named "default"; --profile is not consulted there.
        self.assertIn("[profiles.default]", captured["CONFIG"])
        self.assertNotIn("[profiles.ai-subs]", captured["CONFIG"])
        self.assertIn('state_opt_out = "true"', captured["CONFIG"])
        # The recording helper emulates bws's state file and marks the call if
        # the opt-out was not effective; the marker must not exist.
        self.assertFalse(os.path.exists(self.capture + ".persist"),
                         "the helper would have persisted bws session state")
        # The per-invocation config is private and cleaned up after the call.
        self.assertTrue(captured["ENV_HOME"].strip(),
                        "the child must get an isolated HOME")
        self.assertTrue(captured["ENV_XDG_STATE"].strip(),
                        "the child must get an isolated XDG_STATE_HOME")
        self.assertTrue(captured["ENV_XDG_STATE"].startswith(
            captured["ENV_HOME"].strip() + os.sep),
            "XDG_STATE_HOME must be inside the private HOME")
        self.assertFalse(config_path.startswith(self.home + os.sep))
        self.assertFalse(os.path.exists(config_path),
                         "the temporary bws config was left behind")
        self.assertFalse(os.path.exists(os.path.join(
            self.home, ".config", "bws", "state")),
            "bws persisted encrypted state in the user's real profile")
        self.assertFalse(os.path.exists(os.path.join(
            self.home, ".local", "state", "bws")),
            "bws persisted encrypted state under the real HOME")


class TestExecutedDescriptor(BwsTestCase):
    def test_held_descriptor_runs_after_path_swap(self):
        helper = self.write_helper()
        self.write_config()
        opened = fetch_usage._open_verified_bws()
        self.assertIsNotNone(opened, "the legitimate helper was not opened")
        fd, real = opened
        self.assertEqual(real, os.path.realpath(helper))
        swapped_marker = self.capture + ".swapped"
        os.rename(helper, helper + ".held")
        with open(helper, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\necho swapped > {shlex.quote(swapped_marker)}\n"
                     "printf '%s' '[]'\n")
        os.chmod(helper, 0o755)
        secrets = fetch_usage._fetch_bws_secrets(
            fd, TOKEN, PROJECT_ID, "https://vault.bitwarden.com")
        self.assertIsNotNone(secrets)
        self.assertTrue(os.path.exists(self.capture),
                        "the held inode did not run")
        self.assertFalse(os.path.exists(swapped_marker),
                         "the path swapped in after the open was executed")

    def test_path_swap_before_open_is_refused(self):
        helper = self.write_helper()
        self.write_config()
        swapped_marker = self.capture + ".swapped"
        real_open = fetch_usage._open_bws_helper

        def swap_then_open(real):
            os.rename(real, real + ".orig")
            with open(real, "w", encoding="utf-8") as fh:
                fh.write(f"#!/bin/sh\necho swapped > {shlex.quote(swapped_marker)}\n"
                         "printf '%s' '[]'\n")
            os.chmod(real, 0o755)
            return real_open(real)

        with mock.patch.object(fetch_usage, "_open_bws_helper", swap_then_open):
            ok, _ = self.run_loader()
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(swapped_marker),
                         "the swapped inode was executed")
        self.assertFalse(os.path.exists(self.capture),
                         "a helper ran after the identity check failed")

    def test_parent_directory_swap_before_open_is_refused(self):
        helper = self.write_helper()
        self.write_config()
        real_binary = os.path.realpath(helper)
        parent = os.path.dirname(real_binary)
        outside = os.path.join(self.root, "outside-parent")
        os.makedirs(outside, mode=0o755)
        attacker_marker = self.capture + ".attacker"
        attacker = os.path.join(outside, "bws")
        with open(attacker, "w", encoding="utf-8") as fh:
            fh.write(f"#!/bin/sh\necho attacked > {shlex.quote(attacker_marker)}\n"
                     "printf '%s' '[]'\n")
        os.chmod(attacker, 0o755)
        real_stat = os.stat
        swapped = False

        def stat_then_swap(path, *args, **kwargs):
            nonlocal swapped
            if (not swapped and isinstance(path, str)
                    and os.path.realpath(path) == real_binary):
                swapped = True
                # The race: realpath already resolved the old tree, then an
                # ancestor directory becomes a symlink to a file outside it.
                os.rename(parent, parent + ".orig")
                os.symlink(outside, parent)
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(fetch_usage.os, "stat", stat_then_swap):
            ok, _ = self.run_loader()
        self.assertTrue(swapped, "the parent-directory swap did not run")
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(attacker_marker),
                         "the descriptor outside the trusted tree was executed")
        self.assertFalse(os.path.exists(self.capture),
                         "a helper ran after the descriptor containment check")
        self.assertNotIn("OPENROUTER_API_KEY", os.environ)


class TestTempDirHygiene(unittest.TestCase):
    """Cleanup is confined to the plugin's private parent and live runs survive.

    The fixture replaces ``tempfile.gettempdir`` so the real shared temp
    directory is never touched by the tests.
    """

    # Both are comfortably either side of the implementation's one-hour
    # threshold; the tests deliberately do not import it so that they fail on
    # the 1.5.3 behaviour rather than on a missing symbol.
    STALE_AGE = 7200.0
    FRESH_AGE = 60.0

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ai-subs-prune-test-")
        os.chmod(self.root, 0o700)
        self.addCleanup(shutil.rmtree, self.root, True)
        patcher = mock.patch.object(
            fetch_usage.tempfile, "gettempdir", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.private = os.path.join(
            self.root, f"meviusisback.ai-subs-{os.getuid()}")

    def _make_private_parent(self):
        os.mkdir(self.private, 0o700)
        os.chmod(self.private, 0o700)
        return self.private

    def _make_run(self, name, *, now, age, lock=False):
        path = os.path.join(self.private, name)
        os.mkdir(path, 0o700)
        os.chmod(path, 0o700)
        if lock:
            fd = os.open(os.path.join(path, ".lock"),
                         os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.addCleanup(os.close, fd)
        stamp = now - age
        os.utime(path, (stamp, stamp))
        return path

    def test_shared_temp_root_directory_is_not_touched(self):
        outside = os.path.join(self.root, "ai-subs-bws-stale-outside")
        os.mkdir(outside, 0o700)
        os.chmod(outside, 0o700)
        now = time.time()
        stamp = now - (self.STALE_AGE)
        os.utime(outside, (stamp, stamp))
        self._make_private_parent()
        inactive = self._make_run(
            "run-inactive", now=now,
            age=self.STALE_AGE)
        removed = fetch_usage._prune_stale_bws_dirs(now=now)
        self.assertEqual(removed, 1)
        self.assertFalse(os.path.exists(inactive))
        self.assertTrue(os.path.isdir(outside),
                        "a prefixed directory outside the private parent "
                        "was treated as ours")

    def test_young_directory_is_not_removed(self):
        now = time.time()
        self._make_private_parent()
        fresh = self._make_run("run-fresh", now=now, age=self.FRESH_AGE)
        stale = self._make_run(
            "run-stale", now=now,
            age=self.STALE_AGE)
        removed = fetch_usage._prune_stale_bws_dirs(now=now)
        self.assertEqual(removed, 1)
        self.assertTrue(os.path.isdir(fresh),
                        "a run younger than the threshold was removed")
        self.assertFalse(os.path.exists(stale))

    def test_live_lock_is_not_removed(self):
        now = time.time()
        self._make_private_parent()
        locked = self._make_run(
            "run-live", now=now,
            age=self.STALE_AGE, lock=True)
        stale = self._make_run(
            "run-stale", now=now,
            age=self.STALE_AGE)
        removed = fetch_usage._prune_stale_bws_dirs(now=now)
        self.assertEqual(removed, 1)
        self.assertTrue(os.path.isdir(locked),
                        "a directory held by a live run was removed")
        self.assertTrue(os.path.exists(os.path.join(locked, ".lock")))
        self.assertFalse(os.path.exists(stale))

    def test_inactive_directory_is_removed(self):
        now = time.time()
        self._make_private_parent()
        inactive = self._make_run(
            "run-inactive", now=now,
            age=self.STALE_AGE)
        removed = fetch_usage._prune_stale_bws_dirs(now=now)
        self.assertEqual(removed, 1)
        self.assertFalse(os.path.exists(inactive))

    def test_symlink_outside_private_parent_is_not_followed(self):
        now = time.time()
        self._make_private_parent()
        target = os.path.join(self.root, "outside-target")
        os.mkdir(target, 0o700)
        os.chmod(target, 0o700)
        sentinel = os.path.join(target, "keep")
        with open(sentinel, "w", encoding="utf-8") as fh:
            fh.write("not ours\n")
        stamp = now - (self.STALE_AGE)
        os.utime(target, (stamp, stamp))
        link = os.path.join(self.private, "run-link")
        os.symlink(target, link)
        stale = self._make_run(
            "run-stale", now=now,
            age=self.STALE_AGE)
        removed = fetch_usage._prune_stale_bws_dirs(now=now)
        self.assertEqual(removed, 1)
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.exists(sentinel),
                        "the symlink target was removed")
        self.assertTrue(os.path.isdir(target))
        self.assertTrue(os.path.islink(link),
                        "the symlink itself should be left alone")

    def test_run_directory_creation_is_bound_to_the_verified_parent(self):
        self._make_private_parent()
        root_info = fetch_usage._bws_private_root()
        self.assertIsNotNone(root_info)
        verified_path, root_fd = root_info
        self.addCleanup(os.close, root_fd)
        moved = verified_path + ".moved"
        os.rename(verified_path, moved)
        os.mkdir(verified_path, 0o700)
        os.chmod(verified_path, 0o700)
        opened = fetch_usage._bws_make_run_dir(verified_path, root_fd)
        self.assertIsNotNone(opened)
        run_path, lock_fd = opened
        self.addCleanup(os.close, lock_fd)
        name = os.path.basename(run_path)
        self.assertEqual(os.listdir(moved), [name],
                         "the run directory was not created relative to the "
                         "verified parent descriptor")
        self.assertEqual(os.listdir(verified_path), [],
                         "the parent name was re-resolved after verification")

    def test_refuses_when_private_parent_cannot_be_created(self):
        now = time.time()
        outside = os.path.join(self.root, "ai-subs-bws-stale-outside")
        os.mkdir(outside, 0o700)
        os.chmod(outside, 0o700)
        stamp = now - (self.STALE_AGE)
        os.utime(outside, (stamp, stamp))
        # A regular file where the private parent belongs: mkdir(EEXIST) then
        # the lstat check must refuse instead of scanning the shared root.
        with open(self.private, "w", encoding="utf-8") as fh:
            fh.write("not a directory\n")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            removed = fetch_usage._prune_stale_bws_dirs(now=now)
        self.assertEqual(removed, 0)
        self.assertTrue(os.path.isdir(outside),
                        "cleanup fell back to the shared temp root")
        message = stderr.getvalue().lower()
        self.assertIn("refusing", message)
        self.assertNotEqual(message.strip(), "")


if __name__ == "__main__":
    unittest.main()

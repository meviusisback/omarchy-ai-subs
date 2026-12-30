"""Credential-file confinement tests.

Hermetic: temp directories only — no network, no shell-outs, and nothing in the
developer's real ``~/.hermes`` is read or written.  The trusted-root rules are
exercised through the injected ``roots`` / ``uid`` / ``ancestor_uids`` /
``trust_root`` parameters, because a temp dir lives under a world-writable
``/tmp`` and would otherwise be (correctly) refused.

Run: ``python3 -m unittest discover -s tests -v``
"""

import importlib.util
import io
import json
import os
import shutil
import signal
import sqlite3
import stat
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parent.parent / "fetch_usage.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("fetch_usage_under_test", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fetch_usage = _load_module()


class ConfinementTestCase(unittest.TestCase):
    """Base fixture: a private root inside a private base directory."""

    def setUp(self):
        self._env_snapshot = dict(os.environ)
        self._keys_snapshot = dict(fetch_usage._LOADED_KEYS)
        fetch_usage._LOADED_KEYS.clear()
        self.base = tempfile.mkdtemp()
        self.root = os.path.join(self.base, "hermes")
        os.mkdir(self.root, 0o700)
        self.trust_root = self.base
        # Tests own their whole tree, so their uid is the trusted ancestor uid.
        self.ancestors = (os.getuid(),)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env_snapshot)
        fetch_usage._LOADED_KEYS.clear()
        fetch_usage._LOADED_KEYS.update(self._keys_snapshot)
        for dirpath, dirnames, filenames in os.walk(self.base, topdown=False):
            for name in filenames:
                try:
                    os.unlink(os.path.join(dirpath, name))
                except OSError:
                    pass
            for name in dirnames:
                try:
                    os.rmdir(os.path.join(dirpath, name))
                except OSError:
                    pass
        try:
            os.rmdir(self.base)
        except OSError:
            pass

    # -- helpers ---------------------------------------------------------- #
    def write_file(self, relpath, content, mode=0o600):
        path = os.path.join(self.root, relpath)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(path, mode)
        return path

    def load(self, path, **kwargs):
        kwargs.setdefault("trust_root", self.trust_root)
        kwargs.setdefault("ancestor_uids", self.ancestors)
        return fetch_usage.load_hermes_dotenv(path, roots=[self.root], **kwargs)


class TestDotenvAcceptance(ConfinementTestCase):
    def test_reads_private_env_file_inside_root(self):
        path = self.write_file(".env", "OPENROUTER_API_KEY=sk-test\n")
        self.assertTrue(self.load(path))
        self.assertEqual(fetch_usage._read_key("OPENROUTER_API_KEY"), "sk-test")
        # Loaded keys live in the private table, never the process environment.
        self.assertNotIn("OPENROUTER_API_KEY", os.environ)

    def test_parses_dotenv_idioms(self):
        path = self.write_file(
            ".env",
            "# comment\n"
            "export DEEPSEEK_API_KEY=abc123\n"
            'KIMI_API_KEY="quoted # not a comment"\n'
            "ZAI_API_KEY=bare # trailing comment\n"
        )
        self.assertTrue(self.load(path))
        self.assertEqual(fetch_usage._read_key("DEEPSEEK_API_KEY"), "abc123")
        self.assertEqual(fetch_usage._read_key("KIMI_API_KEY"), "quoted # not a comment")
        self.assertEqual(fetch_usage._read_key("ZAI_API_KEY"), "bare")

    def test_accepts_profile_subdirectory(self):
        path = self.write_file(os.path.join("profiles", "work", ".env"), "NOVITA_API_KEY=n1\n")
        self.assertTrue(self.load(path))
        self.assertEqual(fetch_usage._read_key("NOVITA_API_KEY"), "n1")

    def test_accepts_symlinked_root_directory(self):
        # A dotfiles-style symlinked root is resolved, not rejected.
        link = os.path.join(self.base, "hermes-link")
        os.symlink(self.root, link)
        path = self.write_file(".env", "ARCEE_API_KEY=a1\n")
        self.assertTrue(fetch_usage.load_hermes_dotenv(
            path, roots=[link], trust_root=self.trust_root, ancestor_uids=self.ancestors))
        self.assertEqual(fetch_usage._read_key("ARCEE_API_KEY"), "a1")

    def test_ignores_process_control_variables(self):
        path = self.write_file(
            ".env",
            "OPENROUTER_API_KEY=keep-me\n"
            "PATH=/tmp/evil\n"
            "LD_PRELOAD=/tmp/evil.so\n"
            "PYTHONPATH=/tmp/evil\n"
            "HOME=/tmp/evil\n"
        )
        before = os.environ.get("PATH")
        self.assertTrue(self.load(path))
        self.assertEqual(fetch_usage._read_key("OPENROUTER_API_KEY"), "keep-me")
        self.assertEqual(os.environ.get("PATH"), before)
        self.assertNotIn("LD_PRELOAD", os.environ)
        self.assertNotEqual(os.environ.get("HOME"), "/tmp/evil")

    def test_denylist_covers_process_and_transport_control_variables(self):
        names = ["PATH", "HOME", "IFS", "LD_PRELOAD", "LD_LIBRARY_PATH",
                 "PYTHONPATH", "PYTHONHOME", "TMPDIR", "HERMES_HOME",
                 "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE",
                 "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
                 "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                 "http_proxy", "https_proxy", "all_proxy", "no_proxy",
                 "GCONV_PATH", "LOCPATH",
                 "GIT_CONFIG_GLOBAL"]
        before = {name: os.environ.get(name) for name in names}
        path = self.write_file(
            ".env",
            "".join(f"{name}=/tmp/evil\n" for name in names)
            + "OPENROUTER_API_KEY=keep-me\n")
        self.assertTrue(self.load(path))
        for name in names:
            with self.subTest(name=name):
                self.assertEqual(os.environ.get(name), before[name])
        self.assertEqual(fetch_usage._read_key("OPENROUTER_API_KEY"), "keep-me")

    def test_ignores_malformed_variable_names(self):
        path = self.write_file(".env", "BAD NAME=x\n1LEADING=x\nOPENROUTER_API_KEY=ok\n")
        self.assertTrue(self.load(path))
        self.assertNotIn("BAD NAME", os.environ)
        self.assertNotIn("1LEADING", os.environ)
        self.assertNotIn("BAD NAME", fetch_usage._LOADED_KEYS)
        self.assertEqual(fetch_usage._read_key("OPENROUTER_API_KEY"), "ok")


class TestDotenvRefusals(ConfinementTestCase):
    def assert_refused(self, path, **kwargs):
        os.environ.pop("OPENROUTER_API_KEY", None)
        self.assertFalse(self.load(path, **kwargs))
        self.assertIsNone(os.environ.get("OPENROUTER_API_KEY"))
        self.assertIsNone(fetch_usage._read_key("OPENROUTER_API_KEY"))

    def test_refuses_path_outside_root(self):
        outside = os.path.join(self.base, "elsewhere", ".env")
        os.makedirs(os.path.dirname(outside))
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("OPENROUTER_API_KEY=leak\n")
        os.chmod(outside, 0o600)
        self.assert_refused(outside)

    def test_refuses_symlink_leaf(self):
        secret = self.write_file("real-secret", "OPENROUTER_API_KEY=leak\n")
        link = os.path.join(self.root, ".env")
        os.symlink(secret, link)
        self.assert_refused(link)

    def test_refuses_group_or_world_readable_file(self):
        for mode in (0o640, 0o604, 0o644, 0o660):
            path = self.write_file("mode-%o.env" % mode, "OPENROUTER_API_KEY=leak\n", mode=mode)
            with self.subTest(mode=oct(mode)):
                self.assert_refused(path)

    def test_refuses_hard_linked_file(self):
        path = self.write_file(".env", "OPENROUTER_API_KEY=leak\n")
        os.link(path, os.path.join(self.base, "outside-copy"))
        self.assert_refused(path)

    def test_refuses_oversized_file(self):
        path = self.write_file(".env", "OPENROUTER_API_KEY=leak\n" + "x" * 4096)
        self.assert_refused(path, max_bytes=1024)

    def test_refuses_fifo_without_blocking(self):
        path = os.path.join(self.root, ".env")
        os.mkfifo(path, 0o600)
        self.assert_refused(path)

    def test_refuses_directory_at_path(self):
        path = os.path.join(self.root, ".env")
        os.mkdir(path, 0o700)
        self.assert_refused(path)

    def test_refuses_invalid_utf8(self):
        path = os.path.join(self.root, ".env")
        with open(path, "wb") as fh:
            fh.write(b"OPENROUTER_API_KEY=\xff\xfe\n")
        os.chmod(path, 0o600)
        self.assert_refused(path)

    def test_refuses_missing_file(self):
        self.assert_refused(os.path.join(self.root, "absent.env"))

    def test_refuses_relative_path_and_dotdot(self):
        os.environ.pop("OPENROUTER_API_KEY", None)
        self.write_file(".env", "OPENROUTER_API_KEY=leak\n")
        for candidate in (".env", "../.env",
                          os.path.join(self.root, "..", "hermes", ".env")):
            with self.subTest(candidate=candidate):
                self.assertFalse(self.load(candidate))

    def test_refuses_world_writable_root(self):
        path = self.write_file(".env", "OPENROUTER_API_KEY=leak\n")
        os.chmod(self.root, 0o777)
        try:
            self.assert_refused(path)
        finally:
            os.chmod(self.root, 0o700)

    def test_refuses_world_writable_subdirectory(self):
        path = self.write_file(os.path.join("profiles", "work", ".env"),
                               "OPENROUTER_API_KEY=leak\n")
        os.chmod(os.path.join(self.root, "profiles"), 0o777)
        try:
            self.assert_refused(path)
        finally:
            os.chmod(os.path.join(self.root, "profiles"), 0o755)

    def test_refuses_foreign_owned_path_via_injected_uid(self):
        path = self.write_file(".env", "OPENROUTER_API_KEY=leak\n")
        with self.assertRaises(fetch_usage.CredentialFileError):
            fetch_usage.confined_path(path, [self.root], uid=os.getuid() + 1,
                                      ancestor_uids=self.ancestors,
                                      trust_root=self.trust_root)

    def test_refuses_empty_and_non_string_paths(self):
        for candidate in ("", "   ", None, 5):
            with self.subTest(candidate=candidate):
                with self.assertRaises(fetch_usage.CredentialFileError):
                    fetch_usage.confined_path(candidate, [self.root],
                                              trust_root=self.trust_root,
                                              ancestor_uids=self.ancestors)

    def test_refuses_when_root_itself_is_untrusted(self):
        path = self.write_file(".env", "OPENROUTER_API_KEY=leak\n")
        os.environ.pop("OPENROUTER_API_KEY", None)
        self.assertFalse(fetch_usage.load_hermes_dotenv(
            path, roots=[self.root], uid=os.getuid() + 1,
            trust_root=self.trust_root, ancestor_uids=self.ancestors))
        self.assertIsNone(os.environ.get("OPENROUTER_API_KEY"))


class TestReadConfinedText(ConfinementTestCase):
    def test_rejects_overlong_read(self):
        path = self.write_file(".env", "x" * 300)
        with self.assertRaises(fetch_usage.CredentialFileError):
            fetch_usage.read_confined_text(path, [self.root], max_bytes=64,
                                           trust_root=self.trust_root,
                                           ancestor_uids=self.ancestors)

    def test_reads_exactly_at_cap(self):
        body = "x" * 64
        path = self.write_file(".env", body)
        text = fetch_usage.read_confined_text(path, [self.root], max_bytes=64,
                                              trust_root=self.trust_root,
                                              ancestor_uids=self.ancestors)
        self.assertEqual(text, body)


class TestEnvRoots(ConfinementTestCase):
    def test_hermes_home_inside_home_is_accepted(self):
        os.environ["HOME"] = self.base
        os.environ["HERMES_HOME"] = self.root
        roots = fetch_usage.hermes_env_roots(trust_root=self.trust_root,
                                             ancestor_uids=self.ancestors)
        self.assertIn(os.path.realpath(self.root), roots)

    def test_hermes_home_equal_to_home_is_dropped(self):
        # HERMES_HOME=$HOME would make every private file in the home directory
        # an acceptable credential file.
        os.environ["HOME"] = self.base
        os.environ["HERMES_HOME"] = self.base
        roots = fetch_usage.hermes_env_roots(trust_root=self.trust_root,
                                             ancestor_uids=self.ancestors)
        self.assertNotIn(os.path.realpath(self.base), roots)

    def test_hermes_home_outside_home_is_dropped(self):
        home = os.path.join(self.base, "home")
        outside = os.path.join(self.base, "elsewhere")
        os.mkdir(home, 0o700)
        os.mkdir(outside, 0o700)
        os.environ["HOME"] = home
        os.environ["HERMES_HOME"] = outside
        roots = fetch_usage.hermes_env_roots(trust_root=self.trust_root,
                                             ancestor_uids=self.ancestors)
        self.assertNotIn(os.path.realpath(outside), roots)

    def test_untrusted_hermes_home_is_dropped(self):
        other = os.path.join(self.base, "writable-hermes")
        os.mkdir(other)
        os.chmod(other, 0o777)
        os.environ["HOME"] = self.base
        os.environ["HERMES_HOME"] = other
        roots = fetch_usage.hermes_env_roots(trust_root=self.trust_root,
                                             ancestor_uids=self.ancestors)
        self.assertNotIn(os.path.realpath(other), roots)

    def test_home_dir_falls_back_to_passwd_entry(self):
        real_home = fetch_usage._home_dir()
        os.environ["HOME"] = ""
        try:
            fallback = fetch_usage._home_dir()
        finally:
            os.environ["HOME"] = real_home or ""
        self.assertTrue(fallback is None or fallback.startswith(os.sep))
        self.assertNotEqual(fallback, "/")

    def test_home_dir_rejects_a_root_home(self):
        # HOME=/ would make _is_within(x, home) true for every absolute path.
        os.environ["HOME"] = os.sep
        self.assertNotEqual(fetch_usage._home_dir(), os.sep)

    def test_home_dir_rejects_a_root_home_from_the_passwd_entry(self):
        os.environ["HOME"] = ""  # force the passwd fallback
        entry = type("PasswdEntry", (), {"pw_dir": os.sep})()
        with mock.patch("pwd.getpwuid", return_value=entry):
            self.assertIsNone(fetch_usage._home_dir())

    def test_expand_home_with_empty_home_never_yields_root_path(self):
        os.environ["HOME"] = ""
        expanded = fetch_usage._expand_home("~/.hermes/.env")
        # Either the passwd entry resolved it, or it stayed unexpanded for
        # confined_path to refuse — never the root-relative "/.hermes/.env".
        self.assertFalse(expanded.startswith("/.hermes"), expanded)


class TestProviderSpecsUntouched(ConfinementTestCase):
    def test_provider_count_and_shape(self):
        specs = fetch_usage.PROVIDER_SPECS
        self.assertEqual(len(specs), 14)
        ids = [spec["id"] for spec in specs]
        self.assertEqual(len(ids), len(set(ids)))
        for spec in specs:
            self.assertTrue(callable(spec["fetch"]), spec["id"])

    def test_json_output_shape_with_refused_env_file(self):
        # The dry-run path: a refused --env file must not break the payload.
        os.environ.pop("OPENROUTER_API_KEY", None)
        self.assertFalse(self.load(os.path.join(self.root, "absent.env")))


class TestPathEdgeCases(ConfinementTestCase):
    def assert_refused(self, path, **kwargs):
        os.environ.pop("OPENROUTER_API_KEY", None)
        self.assertFalse(self.load(path, **kwargs))
        self.assertIsNone(os.environ.get("OPENROUTER_API_KEY"))
        self.assertIsNone(fetch_usage._read_key("OPENROUTER_API_KEY"))

    def test_refuses_path_with_nul_byte(self):
        self.assert_refused(os.path.join(self.root, "a\x00b"))

    def test_tilde_user_is_not_mangled_and_is_refused(self):
        self.assertEqual(fetch_usage._expand_home("~root/x"), "~root/x")
        self.assert_refused("~root/.hermes/.env")

    def test_trailing_slash_does_not_bypass_the_symlink_refusal(self):
        target = self.write_file("real.env", "OPENROUTER_API_KEY=leak\n")
        link = os.path.join(self.root, ".env")
        os.symlink(target, link)
        self.assert_refused(link)
        self.assert_refused(link + "/")

    def test_refuses_relative_path_even_from_inside_the_root(self):
        # Without the isabs guard a relative --env resolves against the process
        # cwd, which can be inside the root — the resolution must never happen.
        self.write_file(".env", "OPENROUTER_API_KEY=leak\n")
        os.environ.pop("OPENROUTER_API_KEY", None)
        cwd = os.getcwd()
        os.chdir(self.root)
        try:
            self.assertFalse(self.load(".env"))
            self.assertFalse(self.load("./.env"))
        finally:
            os.chdir(cwd)
        self.assertIsNone(os.environ.get("OPENROUTER_API_KEY"))

    def test_nul_path_is_refused_with_its_own_reason(self):
        with self.assertRaises(fetch_usage.CredentialFileError) as ctx:
            fetch_usage.confined_path(os.path.join(self.root, "a\x00b"), [self.root],
                                      trust_root=self.trust_root,
                                      ancestor_uids=self.ancestors)
        self.assertIn("NUL", str(ctx.exception))

    def test_value_with_nul_byte_is_skipped_not_fatal(self):
        path = self.write_file(".env",
                               "OPENROUTER_API_KEY=a\x00b\nNOVITA_API_KEY=ok\n")
        self.assertTrue(self.load(path))
        self.assertIsNone(os.environ.get("OPENROUTER_API_KEY"))
        self.assertEqual(fetch_usage._read_key("NOVITA_API_KEY"), "ok")

    def test_format_feed_does_not_split_assignments(self):
        # str.splitlines() splits on \x0b/\x85 — one line must stay one line.
        path = self.write_file(".env", "NOVITA_API_KEY=one\x0bARCEE_API_KEY=injected\n")
        self.assertTrue(self.load(path))
        self.assertEqual(fetch_usage._read_key("NOVITA_API_KEY"), "one\x0bARCEE_API_KEY=injected")
        self.assertIsNone(os.environ.get("ARCEE_API_KEY"))


class TestDescriptorGuards(ConfinementTestCase):
    """The descriptor — not the path — is what gets read."""

    def swapped_open(self, target_path, replacement):
        real_open = os.open

        def opener(path, flags, *args, **kwargs):
            path = replacement if os.path.realpath(path) == os.path.realpath(
                target_path) else path
            return real_open(path, flags, *args, **kwargs)

        return opener

    def read(self, path, **kwargs):
        kwargs.setdefault("trust_root", self.trust_root)
        kwargs.setdefault("ancestor_uids", self.ancestors)
        return fetch_usage.read_confined_text(path, [self.root], **kwargs)

    def test_path_swapped_between_validation_and_open_is_detected(self):
        validated = self.write_file("a.env", "OPENROUTER_API_KEY=one\n")
        other = self.write_file("b.env", "OPENROUTER_API_KEY=two\n")
        with mock.patch.object(fetch_usage.os, "open",
                               self.swapped_open(validated, other)):
            with self.assertRaises(fetch_usage.CredentialFileError) as ctx:
                self.read(validated)
        self.assertIn("does not match", str(ctx.exception))

    def test_fifo_swapped_in_after_validation_is_refused_without_blocking(self):
        validated = self.write_file("a.env", "OPENROUTER_API_KEY=one\n")
        fifo = os.path.join(self.root, "b.env")
        os.mkfifo(fifo, 0o600)

        def timed_out(signum, frame):
            raise AssertionError("blocked on the FIFO — O_NONBLOCK is missing")

        previous = signal.signal(signal.SIGALRM, timed_out)
        signal.setitimer(signal.ITIMER_REAL, 5)
        try:
            with mock.patch.object(fetch_usage.os, "open",
                                   self.swapped_open(validated, fifo)):
                with self.assertRaises(fetch_usage.CredentialFileError):
                    self.read(validated)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    def test_symlink_swapped_in_after_validation_is_refused(self):
        validated = self.write_file("a.env", "OPENROUTER_API_KEY=one\n")
        link = os.path.join(self.root, "b.env")
        os.symlink(self.write_file("c.env", "OPENROUTER_API_KEY=two\n"), link)
        with mock.patch.object(fetch_usage.os, "open",
                               self.swapped_open(validated, link)):
            with self.assertRaises(fetch_usage.CredentialFileError):
                self.read(validated)

    def test_fails_closed_when_the_descriptor_location_cannot_be_verified(self):
        # No procfs ⇒ the containment half of the re-check cannot run: the read
        # must be refused, not silently downgraded to a path-only comparison.
        path = self.write_file("a.env", "OPENROUTER_API_KEY=one\n")
        with mock.patch.object(fetch_usage, "_PROC_FD_PREFIX",
                               "/nonexistent-proc/self/fd/"):
            with self.assertRaises(fetch_usage.CredentialFileError) as ctx:
                self.read(path)
        self.assertIn("cannot verify", str(ctx.exception))

    def test_post_read_length_cap_is_enforced(self):
        # A file that grows past the cap between the fstat and the read must
        # still be refused: the length is checked after the read too.
        path = self.write_file("a.env", "OPENROUTER_API_KEY=one\n")
        real_read = os.read
        calls = {"n": 0}

        def overlong_read(fd, size):
            calls["n"] += 1
            if calls["n"] == 1:
                return b"x" * 512
            return real_read(fd, size)

        with mock.patch.object(fetch_usage.os, "read", overlong_read):
            with self.assertRaises(fetch_usage.CredentialFileError) as ctx:
                self.read(path, max_bytes=256)
        self.assertIn("too large", str(ctx.exception))


class TestProductionTrustDefaults(unittest.TestCase):
    """Exercise the reader helpers through the production trust parameters
    (``trust_root="/"``, ``ancestor_uids=(0,)``) with a fixture under the real
    home directory — a fixture under ``/tmp`` would (correctly) be refused,
    which is why the other suites inject their own trust root.

    NOTE: this class writes a temporary directory under ``$HOME`` (removed in
    ``tearDownClass``); it is the only part of the suite that touches anything
    outside ``/tmp``.  If the home directory's chain is not trusted (a
    group-writable home, a foreign-owned mount, a sandbox), the whole class
    skips loudly rather than passing quietly."""

    @classmethod
    def setUpClass(cls):
        home = fetch_usage._home_dir()
        if not home:
            print("SKIPPED: no home directory to anchor the production-default "
                  "fixture — 18 tests did not run", file=sys.stderr)
            raise unittest.SkipTest("no home directory to anchor the fixture")
        cls.home = home
        try:
            cls.base = tempfile.mkdtemp(dir=home, prefix=".ai-subs-credtest-")
        except OSError as exc:
            print(f"SKIPPED: home directory is not writable ({exc}) — 18 "
                  f"production-default reader tests did not run",
                  file=sys.stderr)
            raise unittest.SkipTest(f"home directory not writable: {exc}")
        os.chmod(cls.base, 0o700)
        if fetch_usage._trusted_dir(cls.base) is None:
            shutil.rmtree(cls.base, ignore_errors=True)
            print("SKIPPED: home directory chain is not trusted here — 18 "
                  "production-default reader tests did not run",
                  file=sys.stderr)
            raise unittest.SkipTest("fixture chain is not trusted in this environment")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(getattr(cls, "base", ""), ignore_errors=True)

    def setUp(self):
        self._env_snapshot = dict(os.environ)
        self._keys_snapshot = dict(fetch_usage._LOADED_KEYS)
        fetch_usage._LOADED_KEYS.clear()
        # Each test gets a clean fixture tree: a leftover credential file from a
        # previous test would satisfy the fallbacks these tests assert on.
        shutil.rmtree(self.base, ignore_errors=True)
        os.makedirs(self.base, mode=0o700)
        os.chmod(self.base, 0o700)
        os.environ["HOME"] = self.base
        os.environ.pop("HERMES_HOME", None)
        os.environ.pop("GITHUB_TOKEN", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env_snapshot)
        fetch_usage._LOADED_KEYS.clear()
        fetch_usage._LOADED_KEYS.update(self._keys_snapshot)

    def write(self, relpath, content, mode=0o600):
        path = os.path.join(self.base, relpath)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.chmod(path, mode)
        return path

    def test_toml_key_reader(self):
        self.write(".deepseek/config.toml", 'api_key = "toml-key"\n')
        self.assertEqual(
            fetch_usage._read_toml_key("~/.deepseek/config.toml", ["api_key"]),
            "toml-key")
        os.chmod(os.path.join(self.base, ".deepseek", "config.toml"), 0o644)
        self.assertIsNone(
            fetch_usage._read_toml_key("~/.deepseek/config.toml", ["api_key"]))

    def test_copilot_apps_json_reader(self):
        path = self.write(".config/github-copilot/apps.json",
                          json.dumps({"github.com": {"oauth_token": "gho_example"}}))
        token = fetch_usage._read_oauth_token(path, ["github.com", "oauth_token"],
                                              os.path.dirname(path))
        self.assertIsNotNone(token)
        self.assertEqual(token.value, "gho_example")

    def test_gh_hosts_reader_and_env_priority(self):
        self.write(".config/gh/hosts.yml", "github.com:\n  oauth_token: gho_hosts\n")
        token = fetch_usage._read_github_oauth_token()
        self.assertIsNotNone(token)
        self.assertEqual(token.value, "gho_hosts")
        os.environ["GITHUB_TOKEN"] = "gho_from_env"
        self.assertEqual(fetch_usage._read_github_oauth_token().value, "gho_from_env")
        os.environ.pop("GITHUB_TOKEN")
        os.chmod(os.path.join(self.base, ".config", "gh", "hosts.yml"), 0o644)
        self.assertIsNone(fetch_usage._read_github_oauth_token())

    def test_gh_hosts_reads_github_com_token_when_another_host_comes_first(self):
        # gh writes one top-level key per host.  Only github.com's token may be
        # presented to api.github.com; a token that belongs to an enterprise
        # host would leave its configured origin.
        self.write(".config/gh/hosts.yml",
                   "ghe.corp.example.com:\n"
                   "    user: alberto\n"
                   "    oauth_token: gho_ENTERPRISE_SECRET\n"
                   "    git_protocol: https\n"
                   "github.com:\n"
                   "    user: alberto\n"
                   "    oauth_token: gho_personal\n"
                   "    git_protocol: https\n")
        token = fetch_usage._read_github_oauth_token()
        self.assertIsNotNone(token)
        self.assertEqual(token.value, "gho_personal")

    def test_gh_hosts_reads_github_com_token_when_another_host_comes_last(self):
        self.write(".config/gh/hosts.yml",
                   "github.com:\n"
                   "    oauth_token: gho_personal\n"
                   "ghe.corp.example.com:\n"
                   "    oauth_token: gho_ENTERPRISE_SECRET\n")
        token = fetch_usage._read_github_oauth_token()
        self.assertIsNotNone(token)
        self.assertEqual(token.value, "gho_personal")

    def test_gh_hosts_refuses_a_token_owned_by_another_host(self):
        # No github.com entry at all: the reader must decline rather than hand
        # an enterprise credential to the public API.
        self.write(".config/gh/hosts.yml",
                   "ghe.corp.example.com:\n"
                   "    user: alberto\n"
                   "    oauth_token: gho_ENTERPRISE_ONLY\n")
        self.assertIsNone(fetch_usage._read_github_oauth_token())

    def test_gh_hosts_reads_per_account_token_under_users(self):
        # Recent gh versions keep a per-account map under users: — nested
        # tokens still belong to github.com, and the account named by the
        # block's own `user:` key is the one gh considers active.
        self.write(".config/gh/hosts.yml",
                   "github.com:\n"
                   "    user: alberto\n"
                   "    git_protocol: https\n"
                   "    users:\n"
                   "        alberto:\n"
                   "            oauth_token: gho_account_one\n"
                   "        work-account:\n"
                   "            oauth_token: gho_account_two\n")
        token = fetch_usage._read_github_oauth_token()
        self.assertIsNotNone(token)
        self.assertEqual(token.value, "gho_account_one")

    def test_gh_hosts_ignores_another_hosts_users_map(self):
        self.write(".config/gh/hosts.yml",
                   "ghe.corp.example.com:\n"
                   "    users:\n"
                   "        alberto:\n"
                   "            oauth_token: gho_ENTERPRISE_NESTED\n"
                   "github.com:\n"
                   "    oauth_token: gho_personal\n")
        token = fetch_usage._read_github_oauth_token()
        self.assertIsNotNone(token)
        self.assertEqual(token.value, "gho_personal")

    def test_gh_hosts_stays_quiet_when_no_github_com_entry_exists(self):
        # apps.json is absent in this fixture, so a declined hosts.yml means no
        # token at all — never a fallback to whatever the file happens to hold.
        self.write(".config/gh/hosts.yml",
                   "bitbucket.example.com:\n"
                   "    oauth_token: atlassian_looking_token\n")
        self.assertIsNone(fetch_usage._read_github_oauth_token())

    def test_enterprise_only_token_attempts_no_copilot_request(self):
        # The end-to-end contract the panel relies on: with no github.com
        # credential, Copilot reports no-token and zero requests are made.
        self.write(".config/gh/hosts.yml",
                   "ghe.corp.example.com:\n"
                   "    user: alberto\n"
                   "    oauth_token: gho_ENTERPRISE_ONLY\n")
        self.assertIsNone(fetch_usage._read_github_oauth_token())

        attempted = []

        def refuse(request, *args, **kwargs):
            attempted.append(getattr(request, "full_url", request))
            raise AssertionError("network request attempted without a token")

        out = io.StringIO()
        copilot_spec = next(s for s in fetch_usage.PROVIDER_SPECS
                            if s["id"] == "copilot")
        with mock.patch.object(fetch_usage, "_OPENER") as opener, \
                mock.patch.object(fetch_usage, "PROVIDER_SPECS", [copilot_spec]), \
                mock.patch.object(sys, "argv",
                                  ["fetch_usage.py", "--env", "/dev/null",
                                   "--no-holidays"]), \
                mock.patch.object(sys, "stdout", out):
            opener.open.side_effect = refuse
            fetch_usage.main()

        self.assertEqual(attempted, [])
        payload = json.loads(out.getvalue())
        copilot = {p["id"]: p for p in payload["providers"]}["copilot"]
        self.assertIs(copilot["configured"], False)
        self.assertEqual(copilot["error"], "no-token")

        # Positive control: the same harness DOES reach the Copilot fetch path
        # when a github.com token exists, so the zero-request assertion above
        # cannot pass just because the fixture was never read.
        self.write(".config/gh/hosts.yml",
                   "github.com:\n    user: alberto\n    oauth_token: gho_personal\n")
        self.assertEqual(fetch_usage._read_github_oauth_token().value, "gho_personal")
        seen = []
        spec = dict(copilot_spec)
        spec["fetch"] = lambda token: seen.append(token.value) or {
            "error": "no-usage-data"}
        out2 = io.StringIO()
        with mock.patch.object(fetch_usage, "_OPENER") as opener, \
                mock.patch.object(fetch_usage, "PROVIDER_SPECS", [spec]), \
                mock.patch.object(sys, "argv",
                                  ["fetch_usage.py", "--env", "/dev/null",
                                   "--no-holidays"]), \
                mock.patch.object(sys, "stdout", out2):
            opener.open.side_effect = refuse
            fetch_usage.main()
        self.assertEqual(seen, ["gho_personal"])
        self.assertEqual(attempted, [])

    def test_cursor_sqlite_reader_reads_the_token(self):
        db_path = os.path.join(self.base, ".cursor", "state.vscdb")
        os.makedirs(os.path.dirname(db_path), mode=0o700, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE ItemTable (key TEXT, value TEXT)")
        conn.execute("INSERT INTO ItemTable VALUES (?, ?)",
                     ("cursorAuth/cachedToken", "cur_example"))
        conn.commit()
        conn.close()
        os.chmod(db_path, 0o600)
        token = fetch_usage._read_cursor_token()
        self.assertIsNotNone(token)
        self.assertEqual(token.value, "cur_example")
        os.chmod(db_path, 0o644)
        self.assertIsNone(fetch_usage._read_cursor_token())

    def test_cursor_reader_fails_closed_without_procfs(self):
        # Without /proc/self/fd there is no way to hand SQLite the validated
        # descriptor, so the token is dropped rather than read by path again.
        db_path = os.path.join(self.base, ".cursor", "state.vscdb")
        os.makedirs(os.path.dirname(db_path), mode=0o700, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE ItemTable (key TEXT, value TEXT)")
        conn.execute("INSERT INTO ItemTable VALUES (?, ?)",
                     ("cursorAuth/cachedToken", "cur_example"))
        conn.commit()
        conn.close()
        os.chmod(db_path, 0o600)
        with mock.patch.object(fetch_usage, "_PROC_FD_PREFIX",
                               "/nonexistent-proc/self/fd/"):
            self.assertIsNone(fetch_usage._read_cursor_token())

    def cursor_db(self, relpath, token):
        path = os.path.join(self.base, relpath)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE ItemTable (key TEXT, value TEXT)")
        conn.execute("INSERT INTO ItemTable VALUES (?, ?)",
                     ("cursorAuth/cachedToken", token))
        conn.commit()
        conn.close()
        os.chmod(path, 0o600)
        return path

    def test_cursor_db_swapped_between_validation_and_open_is_dropped(self):
        db_path = self.cursor_db(".cursor/state.vscdb", "cur_real")
        decoy = self.cursor_db(".cursor/decoy.vscdb", "cur_decoy")
        real_open = os.open

        def swapped_open(path, flags, *args, **kwargs):
            target = decoy if os.path.realpath(path) == os.path.realpath(db_path) else path
            return real_open(target, flags, *args, **kwargs)

        with mock.patch.object(fetch_usage.os, "open", swapped_open):
            self.assertIsNone(fetch_usage._read_cursor_token())

    def test_cursor_reader_hands_sqlite_the_verified_descriptor(self):
        self.cursor_db(".cursor/state.vscdb", "cur_example")
        seen = []
        real_connect = sqlite3.connect

        def spy(database, *args, **kwargs):
            seen.append(database)
            return real_connect(database, *args, **kwargs)

        with mock.patch.object(fetch_usage.sqlite3, "connect", spy):
            token = fetch_usage._read_cursor_token()
        self.assertIsNotNone(token)
        self.assertTrue(seen and fetch_usage._PROC_FD_PREFIX in seen[0],
                        f"SQLite was handed {seen!r} instead of the descriptor")

    def test_cursor_reader_does_not_block_on_a_swapped_fifo(self):
        fifo = os.path.join(self.base, ".cursor-fifo")
        os.mkfifo(fifo, 0o600)

        def timed_out(signum, frame):
            raise AssertionError("blocked on the FIFO — O_NONBLOCK is missing")

        previous = signal.signal(signal.SIGALRM, timed_out)
        signal.setitimer(signal.ITIMER_REAL, 5)
        try:
            with mock.patch.object(fetch_usage, "confined_path", lambda *a, **k: fifo):
                self.assertIsNone(fetch_usage._read_cursor_token())
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

    def test_main_emits_one_valid_json_document(self):
        key = "sk-not-a-real-key"
        env_file = self.write(".hermes/.env", f"OPENROUTER_API_KEY={key}\n")
        os.environ["HERMES_HOME"] = os.path.join(self.base, ".hermes")
        buffer = io.StringIO()
        with mock.patch.object(fetch_usage._OPENER, "open",
                               side_effect=urllib.error.URLError("no network")), \
                mock.patch.object(sys, "argv",
                                  ["fetch_usage.py", "--env", env_file]), \
                mock.patch("sys.stdout", buffer):
            fetch_usage.main()
        payload = buffer.getvalue()
        data = json.loads(payload)
        self.assertEqual(len(data["providers"]), 14)
        self.assertEqual(data["providers"][1]["id"], "openrouter")
        # The loader really ran (the key reached the private table) …
        self.assertEqual(fetch_usage._read_key("OPENROUTER_API_KEY"), key)
        self.assertNotIn("OPENROUTER_API_KEY", os.environ)
        self.assertTrue(data["providers"][1]["configured"])
        # … and no key material reaches the payload the panel parses.
        self.assertNotIn(key, payload)

    def test_main_with_the_default_settings_path(self):
        # Panel.qml passes the default hermesEnvFile value verbatim — a tilde
        # path — so the no-argument invocation is the production shape.
        key = "sk-not-a-real-key"
        self.write(".hermes/.env", f"OPENROUTER_API_KEY={key}\n")
        buffer = io.StringIO()
        errors = io.StringIO()
        with mock.patch.object(fetch_usage._OPENER, "open",
                               side_effect=urllib.error.URLError("no network")), \
                mock.patch.object(sys, "argv", ["fetch_usage.py"]), \
                mock.patch("sys.stdout", buffer), mock.patch("sys.stderr", errors):
            fetch_usage.main()
        data = json.loads(buffer.getvalue())
        self.assertTrue(data["providers"][1]["configured"])
        self.assertNotIn("refusing", errors.getvalue())

    def test_main_with_a_refused_env_file_still_emits_json(self):
        key = "sk-not-a-real-key"
        env_file = os.path.join(self.base, "outside.env")
        with open(env_file, "w", encoding="utf-8") as fh:
            fh.write(f"OPENROUTER_API_KEY={key}\n")
        os.chmod(env_file, 0o600)
        os.environ.pop("OPENROUTER_API_KEY", None)
        buffer = io.StringIO()
        errors = io.StringIO()
        with mock.patch.object(fetch_usage._OPENER, "open",
                               side_effect=urllib.error.URLError("no network")), \
                mock.patch.object(sys, "argv",
                                  ["fetch_usage.py", "--env", env_file]), \
                mock.patch("sys.stdout", buffer), mock.patch("sys.stderr", errors):
            fetch_usage.main()
        data = json.loads(buffer.getvalue())
        self.assertEqual(len(data["providers"]), 14)
        # The refusal must actually happen — not merely "also produce JSON".
        self.assertIn("refusing credential file", errors.getvalue())
        self.assertIsNone(os.environ.get("OPENROUTER_API_KEY"))
        self.assertFalse(data["providers"][1]["configured"])
        self.assertNotIn(key, buffer.getvalue())


class TestFindBwsBinary(ConfinementTestCase):
    """The pinned-bws lookup holds the binary to credential-file integrity.

    ``_find_bws_binary`` takes no trust parameters (it runs before any trust
    context exists), so these tests point ``HOME`` at the fixture and patch
    ``_trusted_dir`` to anchor the chain at the fixture base — the real
    ``/tmp`` ancestors would otherwise (correctly) refuse the tree.
    """

    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.base, "home")
        os.mkdir(self.home, 0o700)
        self.tools = os.path.join(self.home, ".hermes", "tools")
        os.makedirs(self.tools, mode=0o755)
        os.environ["HOME"] = self.home
        os.environ.pop("HERMES_HOME", None)
        real_trusted_dir = fetch_usage._trusted_dir
        self._patcher = mock.patch.object(
            fetch_usage, "_trusted_dir",
            lambda path, **kw: real_trusted_dir(
                path, ancestor_uids=self.ancestors, trust_root=self.trust_root))
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def write_bws(self, version="bws-2.0.0-linux-x64", mode=0o755):
        bindir = os.path.join(self.tools, version)
        os.makedirs(bindir, mode=0o755, exist_ok=True)
        binary = os.path.join(bindir, "bws")
        with open(binary, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho '[]'\n")
        os.chmod(binary, mode)
        self.write_facts(version)
        return binary

    def write_facts(self, entry):
        facts = os.path.join(self.tools, "facts.json")
        with open(facts, "w", encoding="utf-8") as fh:
            json.dump({"packages": {"bws": {"entry": entry}}}, fh)
        os.chmod(facts, 0o600)

    def test_accepts_owned_unwritable_pinned_binary(self):
        binary = self.write_bws()
        self.assertEqual(fetch_usage._find_bws_binary(), binary)

    def test_skips_symlinked_binary(self):
        outside = os.path.join(self.base, "evil-bws")
        with open(outside, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho '[]'\n")
        os.chmod(outside, 0o755)
        linkdir = os.path.join(self.tools, "bws-9.9.9-evil")
        os.mkdir(linkdir, 0o755)
        os.symlink(outside, os.path.join(linkdir, "bws"))
        self.write_facts("bws-9.9.9-evil")
        self.assertIsNone(fetch_usage._find_bws_binary())

    def test_skips_symlinked_parent(self):
        real = os.path.join(self.base, "realdir")
        os.mkdir(real, 0o755)
        binary = os.path.join(real, "bws")
        with open(binary, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho '[]'\n")
        os.chmod(binary, 0o755)
        os.symlink(real, os.path.join(self.tools, "bws-9.9.9-evil"))
        self.write_facts("bws-9.9.9-evil")
        self.assertIsNone(fetch_usage._find_bws_binary())

    def test_skips_group_writable_binary(self):
        self.write_bws(mode=0o775)
        self.assertIsNone(fetch_usage._find_bws_binary())

    def test_skips_hard_linked_binary(self):
        binary = self.write_bws()
        os.link(binary, binary + ".second-link")
        self.assertIsNone(fetch_usage._find_bws_binary())

    def test_skips_world_writable_binary(self):
        self.write_bws(mode=0o777)
        self.assertIsNone(fetch_usage._find_bws_binary())

    def test_skips_world_writable_version_directory(self):
        binary = self.write_bws()
        os.chmod(os.path.dirname(binary), 0o777)
        self.assertIsNone(fetch_usage._find_bws_binary())

    def test_skips_group_writable_version_directory(self):
        binary = self.write_bws()
        os.chmod(os.path.dirname(binary), 0o775)
        self.assertIsNone(fetch_usage._find_bws_binary())

    def test_rejects_file_owned_by_another_user(self):
        binary = self.write_bws()
        st = os.stat(binary)
        self.assertFalse(fetch_usage._bws_file_is_trusted(st, os.getuid() + 1))

    def test_facts_entry_is_a_name_not_a_glob(self):
        # A glob-looking entry is not a directory name: it must select nothing
        # even though the matching pinned binary exists.
        self.write_bws()
        self.write_facts("bws-*")
        self.assertIsNone(fetch_usage._find_bws_binary())

    def test_skips_group_writable_facts_file(self):
        self.write_bws()
        facts = os.path.join(self.tools, "facts.json")
        os.chmod(facts, 0o664)
        self.assertIsNone(fetch_usage._find_bws_binary())

    def test_skips_untrusted_tools_dir(self):
        self.write_bws()
        os.chmod(self.tools, 0o777)
        self.assertIsNone(fetch_usage._find_bws_binary())

    def test_no_path_fallback(self):
        # A bws on PATH must never be picked up: only the pinned copy.
        bindir = os.path.join(self.base, "bin")
        os.mkdir(bindir, 0o755)
        fake = os.path.join(bindir, "bws")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho '[]'\n")
        os.chmod(fake, 0o755)
        os.environ["PATH"] = bindir + os.pathsep + os.environ.get("PATH", "")
        self.assertIsNone(fetch_usage._find_bws_binary())


class TestGhHostsTokenParsing(unittest.TestCase):
    """Hermetic coverage for ``_gh_hosts_token()``.

    The function is pure string work, so these tests need no filesystem and
    cannot be skipped by an untrusted ``$HOME``: the guarantee the marketplace
    verification asked for (github.com tokens only) is exercised here even in an
    environment where ``TestProductionTrustDefaults`` skips loudly.
    """

    def parse(self, text):
        return fetch_usage._gh_hosts_token(text)

    def test_reads_the_github_com_token_when_an_enterprise_host_comes_first(self):
        text = ("ghe.corp.example.com:\n    user: alberto\n"
                "    oauth_token: gho_ENTERPRISE_SECRET\n"
                "github.com:\n    user: alberto\n    oauth_token: gho_personal\n")
        self.assertEqual(self.parse(text), "gho_personal")

    def test_refuses_a_file_with_no_github_com_host(self):
        text = "ghe.corp.example.com:\n    oauth_token: gho_ENTERPRISE_ONLY\n"
        self.assertIsNone(self.parse(text))

    def test_prefers_the_account_named_by_the_blocks_user_key(self):
        text = ("github.com:\n"
                "    user: work-account\n"
                "    users:\n"
                "        alberto:\n            oauth_token: gho_alberto\n"
                "        work-account:\n            oauth_token: gho_work\n")
        self.assertEqual(self.parse(text), "gho_work")

    def test_a_nested_user_key_does_not_reselect_the_active_account(self):
        # Only the block's own `user:` names the active account; one buried in a
        # sub-map must not override it.
        text = ("github.com:\n"
                "    user: alice\n"
                "    users:\n"
                "        alice:\n            oauth_token: gho_alice\n"
                "        bob:\n            oauth_token: gho_bob\n"
                "    meta:\n        user: bob\n")
        self.assertEqual(self.parse(text), "gho_alice")

    def test_a_repeated_user_key_keeps_the_first_value(self):
        # Every key inside one block is first-wins, `user:` included, so the
        # docstring's rule holds literally.
        text = ("github.com:\n"
                "    user: alice\n"
                "    user: bob\n"
                "    users:\n"
                "        alice:\n            oauth_token: gho_alice\n"
                "        bob:\n            oauth_token: gho_bob\n")
        self.assertEqual(self.parse(text), "gho_alice")

    def test_falls_back_to_the_first_account_without_a_user_key(self):
        text = ("github.com:\n"
                "    users:\n"
                "        alberto:\n            oauth_token: gho_alberto\n"
                "        work-account:\n            oauth_token: gho_work\n")
        self.assertEqual(self.parse(text), "gho_alberto")

    def test_ignores_another_hosts_users_map(self):
        text = ("ghe.corp.example.com:\n"
                "    users:\n"
                "        alberto:\n            oauth_token: gho_ENTERPRISE_NESTED\n"
                "github.com:\n    oauth_token: gho_personal\n")
        self.assertEqual(self.parse(text), "gho_personal")

    def test_column_zero_line_without_a_colon_clears_the_host(self):
        # A malformed header must not inherit the host above it.
        text = ("github.com:\n"
                "ghe.corp.example.com\n"
                "    oauth_token: gho_ENTERPRISE_SECRET\n")
        self.assertIsNone(self.parse(text))

    def test_document_boundary_clears_the_host(self):
        text = ("github.com:\n    user: alberto\n---\n"
                "    oauth_token: gho_OTHER_DOCUMENT\n")
        self.assertIsNone(self.parse(text))

    def test_orphan_token_above_any_host_is_ignored(self):
        self.assertIsNone(self.parse("    oauth_token: gho_orphan\ngithub.com:\n"))

    def test_duplicate_host_block_is_last_wins(self):
        text = ("github.com:\n    oauth_token: gho_stale\n"
                "github.com:\n    oauth_token: gho_current\n")
        self.assertEqual(self.parse(text), "gho_current")

    def test_handles_crlf_quoted_keys_and_empty_then_valid_values(self):
        cases = {
            "crlf": "github.com:\r\n    oauth_token: gho_x\r\n",
            "quoted": "\"github.com\":\n    oauth_token: \"gho_x\"\n",
            "empty then valid":
                "github.com:\n    oauth_token:\n    oauth_token: gho_x\n",
        }
        for shape, text in cases.items():
            with self.subTest(shape=shape):
                self.assertEqual(self.parse(text), "gho_x")

    def test_tab_indented_host_key_is_declined(self):
        # Not valid YAML: fail closed rather than guess the host.
        self.assertIsNone(self.parse("\tgithub.com:\n\t\toauth_token: gho_tabbed\n"))

    def test_flow_mapping_is_declined(self):
        # gh writes block style; a flow-style entry yields no token rather than
        # a host we cannot attribute.
        self.assertIsNone(self.parse("github.com: {oauth_token: gho_flow}\n"))

    def test_copilot_endpoint_host_matches_the_scoped_host(self):
        # The guarantee depends on the token's scoped host being the endpoint's
        # host or its parent domain: gh keys `github.com`, the API answers on
        # `api.github.com`. A change to either side must fail here.
        from urllib.parse import urlsplit
        endpoint_host = urlsplit(fetch_usage.COPILOT_USER_URL).hostname or ""
        scoped_host = fetch_usage.GH_API_HOST
        self.assertTrue(
            endpoint_host == scoped_host
            or endpoint_host.endswith("." + scoped_host),
            f"{endpoint_host} is not {scoped_host} or a subdomain of it")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Hermes provider usage/balance fetcher for the Omarchy bar plugin.

Replicates the fetch half of meviusisback/usage-stats (Hermes Desktop plugin):
reads provider API keys from the Hermes profile .env, queries each vendor's
usage/balance endpoint in parallel, and prints a JSON document the QML panel
renders. Stdlib-only (urllib) so it runs under the system python3 with no deps.

Every CREDENTIAL file (the --env file, native config files, OAuth token stores)
is confined to a trusted directory and validated before it is read — regular
single-linked file, owned by the user, no group/other permission bits, size cap,
no symlink at the path, verified descriptor.  See ``confined_path``.  The one
deliberate exception is ``_fetch_collector``: it reads non-secret Omarchy usage
records from a path built from a constant agent id, not from configuration.

The Bitwarden helper is executed through ``/proc/self/fd/<N>`` after being
opened and verified; without procfs it is not executed at all and the vault
stays off rather than falling back to a pathname.

Provider mapping (display -> vendor -> metric):
  OC OpenCode Go      % used (rolling 5h / weekly / monthly)
  OR OpenRouter       USD credits remaining
  DT Deftrouter       spendable Credits after reservations and key caps
  ML MartLLM         USD available now (what running jobs hold: JSON detail only)
  CC Command Code     % used (rolling 5h / weekly / monthly) + USD balance remaining
  CL Claude Code      collector-backed
  CX Codex            collector-backed
  DS DeepSeek         USD balance (env var or native config fallback)
                      + UTC peak/off-peak flag (CN holidays via Nager.Date,
                      7-day disk cache, fail-open)
  KI Kimi/Moonshot    CNY balance (env var or native config fallback)
  NV NovitaAI         USD balance
  Z  ZAI/Zhipu        CNY balance
  AB Alibaba/DashScope CNY usage
  AR Arcee AI         USD balance
  CP GitHub Copilot   % used (OAuth token, opt-in)
  CU Cursor           USD plan spend (OAuth token, opt-in)
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import gc
import json
import math
import os
import re
import select
import shutil
import ssl
import stat
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import tomllib  # Python 3.11+
except ImportError:
    tomllib = None  # type: ignore[assignment]

# --------------------------------------------------------------------------- #
# Endpoints + transport
# --------------------------------------------------------------------------- #
USAGE_API_URL = "https://opencode.ai/zen/go/v1/usage"
DEFTROUTER_BALANCE_URL = "https://api.deftrouter.com/v1/balance"
MARTLLM_BALANCE_URL = "https://api.martllm.com/v1/balance"
OPENROUTER_CREDITS_URL = "https://openrouter.ai/api/v1/credits"
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"
KIMI_BALANCE_URL = "https://api.moonshot.cn/v1/users/me/balance"
NOVITA_BALANCE_URL = "https://api.novita.ai/openapi/v1/billing/balance/detail"
ZAI_BALANCE_URL = "https://open.bigmodel.cn/api/paas/v4/user/balance"
ALIBABA_BILLING_URL = "https://dashscope.aliyuncs.com/api/v1/quotas"
ARCEE_BALANCE_URL = "https://api.arcee.ai/v2/user/balance"
COMMANDCODE_CREDITS_URL = "https://api.commandcode.ai/alpha/billing/credits"
COMMANDCODE_SUBSCRIPTIONS_URL = "https://api.commandcode.ai/alpha/billing/subscriptions"
COPILOT_USER_URL = "https://api.github.com/copilot_internal/user"
CURSOR_USAGE_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"

COPILOT_EDITOR_VERSION = "OmarchyUsageMonitor/1.0"
COPILOT_INTEGRATION_ID = "omarchy-ai-subs"

# Chinese public holidays (DeepSeek peak/off-peak logic): free Nager.Date API,
# no key. %d is always an int year derived from the UTC clock, never input.
NAGER_HOLIDAYS_URL = "https://date.nager.at/api/v3/PublicHolidays/%d/CN"
HOLIDAY_CACHE_FILE = "~/.local/state/omarchy/ai-subs/cn-holidays.json"
HOLIDAY_TTL_SEC = 7 * 86400
HOLIDAY_RETRY_SEC = 3600
HOLIDAY_MAX_ENTRIES = 50
HOLIDAY_MAX_BYTES = 65536
# Cache-file read cap: generous (1 MiB) — per-entry sanitize + the 50-entry
# merge cap neutralize poisoned files, so this only blocks absurd blobs.
HOLIDAY_CACHE_MAX_BYTES = 1048576
_HOLIDAY_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")

TIMEOUT_SECONDS = 15
MAX_RESPONSE_BYTES = 4096
USER_AGENT = "Mozilla/5.0 (Hermes-Agent; usage-stats)"
WINDOWS = [
    {"id": "rolling", "label": "5h"},
    {"id": "weekly", "label": "W"},
    {"id": "monthly", "label": "M"},
]
COMMANDCODE_PLAN_ALLOWANCES = {
    "individual-go": 10.0,
    "individual-pro": 30.0,
    "individual-goat": 70.0,
    "individual-pro-v1": 80.0,
    "individual-max": 150.0,
    "individual-ultra": 300.0,
    "go": 10.0,
    "pro": 30.0,
    "goat": 70.0,
    "max": 150.0,
    "ultra": 300.0,
}


# Keys resolved from credential files (Hermes .env, Bitwarden) live in this
# private in-process table, never in os.environ: /proc/<pid>/environ is
# readable by every local user on hosts without hidepid, so a key copied
# there would be exposed for the whole process life. _read_key consults the
# table first (a loaded file wins, including an explicitly empty value),
# then the real environment for variables the user exported themselves.
_LOADED_KEYS: dict[str, str] = {}


def _read_key(env_name: str) -> str | None:
    if env_name in _LOADED_KEYS:
        return _LOADED_KEYS[env_name] or None
    value = os.environ.get(env_name, "").strip()
    return value or None


# --------------------------------------------------------------------------- #
# SentinelToken — OAuth token wrapper that prevents accidental leakage
# --------------------------------------------------------------------------- #
class SentinelToken:
    """Wraps an OAuth token so repr/str never leak the value."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def __repr__(self) -> str:
        return "<REDACTED>"

    def __str__(self) -> str:
        return "<REDACTED>"

    def __bool__(self) -> bool:
        return bool(self._value)

    @property
    def value(self) -> str:
        return self._value


# --------------------------------------------------------------------------- #
# Confined credential reads — one trust implementation for every secret file
# --------------------------------------------------------------------------- #
_MAX_NATIVE_BYTES = 65536
MAX_CREDENTIAL_BYTES = 262144  # 256 KiB — far above any real .env/credential file
_PROC_FD_PREFIX = "/proc/self/fd/"


class CredentialFileError(Exception):
    """A credential file was refused by the confinement or validation rules."""


def _home_dir() -> str | None:
    """The real home directory: ``$HOME`` when it is absolute and exists, else
    the passwd entry.  ``os.path.expanduser("~")`` yields ``/`` for an empty
    ``HOME``, which would silently relocate every credential path, and a home of
    ``/`` would make every absolute path look like it is "inside the home"."""
    home = os.environ.get("HOME", "")
    if home and home != os.sep and os.path.isabs(home) and os.path.isdir(home):
        return home
    try:
        import pwd

        candidate = pwd.getpwuid(os.getuid()).pw_dir or None
        return candidate if candidate and candidate != os.sep else None
    except (ImportError, KeyError, OSError):
        return None


def _expand_home(path: str) -> str:
    """``~`` expansion anchored on a validated home directory.

    Only a bare ``~`` or ``~/…`` is expanded; ``~user`` is left untouched (it
    names another account, and ``confined_path`` then refuses it as a
    non-absolute path) instead of being mangled into ``/home/<user>user/…``."""
    if isinstance(path, str) and (path == "~" or path.startswith("~/")):
        home = _home_dir()
        if not home:
            return path
        return home + path[1:]
    return path


def _is_within(child: str, parent: str) -> bool:
    """True when realpath *child* is strictly inside directory *parent*."""
    try:
        return os.path.commonpath([child, parent]) == parent and child != parent
    except ValueError:  # mixed absolute/relative paths
        return False


def _dir_chain_is_trusted(path: str, uid: int, ancestor_uids, trust_root: str) -> bool:
    """Every directory from *path* up to *trust_root* must be owned by *uid* or
    a trusted ancestor uid and must not be group- or world-writable.  Above
    *trust_root* nothing is examined (tests anchor this at their own fixture)."""
    current = os.path.realpath(path)
    trust_root = os.path.realpath(trust_root)
    while True:
        try:
            st = os.stat(current)
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode):
            return False
        if st.st_uid != uid and st.st_uid not in ancestor_uids:
            return False
        if st.st_mode & 0o022:
            return False
        if current == trust_root:
            return True
        parent = os.path.dirname(current)
        if parent == current:  # reached / without meeting trust_root
            return False
        current = parent


def _trusted_dir(path: str, uid=None, ancestor_uids=(0,), trust_root="/") -> str | None:
    """Realpath of *path* when it is a trustworthy root for credential files: an
    existing directory owned by us, not group/world-writable, with a trusted
    ancestor chain.  ``None`` otherwise."""
    if not isinstance(path, str) or not path:
        return None
    uid = os.getuid() if uid is None else uid
    real = os.path.realpath(_expand_home(path))
    try:
        st = os.stat(real)
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    if st.st_uid != uid:
        return None
    if st.st_mode & 0o022:
        return None
    if not _dir_chain_is_trusted(real, uid, ancestor_uids, trust_root):
        return None
    return real


def _containing_root(real: str, roots, uid: int, ancestor_uids, trust_root: str) -> str | None:
    """The trusted root that strictly contains *real*, or None."""
    for root in roots if isinstance(roots, (list, tuple)) else []:
        root_real = _trusted_dir(root, uid, ancestor_uids, trust_root)
        if root_real and _is_within(real, root_real):
            return root_real
    return None


def confined_path(path: str, roots, max_bytes: int = _MAX_NATIVE_BYTES, uid=None,
                  ancestor_uids=(0,), trust_root: str = "/") -> str:
    """Validate *path* against *roots* and return the real path to read.

    A credential file must be a regular, single-linked file resolving strictly
    inside one of *roots*, owned by the running user, with no group/other
    permission bits, no larger than *max_bytes*, and reachable through
    directories nobody else can write to.  A symlink at the path itself is
    refused (directory symlinks are resolved by ``realpath`` and must still land
    inside the root).  Raises ``CredentialFileError``."""
    if not isinstance(path, str) or not path.strip():
        raise CredentialFileError("empty path")
    uid = os.getuid() if uid is None else uid
    if "\x00" in path:
        raise CredentialFileError("path contains NUL")
    raw = _expand_home(path.strip())
    if not os.path.isabs(raw):
        raise CredentialFileError("not an absolute path")
    if os.pardir in raw.split(os.sep):
        raise CredentialFileError("path contains '..'")
    # Normalise BEFORE the symlink test: os.path.islink("link/") is False for a
    # symlink to a regular file, so a trailing slash would slip past it.
    raw = os.path.normpath(raw)
    try:
        if os.path.islink(raw):
            raise CredentialFileError("symlink refused")
        real = os.path.realpath(raw)
    except (OSError, ValueError) as exc:
        raise CredentialFileError(f"cannot resolve: {exc}") from exc
    inside = _containing_root(real, roots, uid, ancestor_uids, trust_root)
    if inside is None:
        raise CredentialFileError("outside every trusted credential directory")
    try:
        st = os.stat(real)
    except OSError as exc:
        raise CredentialFileError(f"cannot stat: {exc.strerror or 'error'}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise CredentialFileError("not a regular file")
    if st.st_uid != uid:
        raise CredentialFileError("not owned by the current user")
    if st.st_nlink != 1:
        raise CredentialFileError("multiple hard links")
    if st.st_mode & 0o077:
        raise CredentialFileError("group/other permission bits set")
    if st.st_size > max_bytes:
        raise CredentialFileError("file too large")
    if not _dir_chain_is_trusted(os.path.dirname(real), uid, ancestor_uids, inside):
        raise CredentialFileError("directory chain is not trusted")
    return real


def read_confined_text(path: str, roots, max_bytes: int = MAX_CREDENTIAL_BYTES,
                       uid=None, ancestor_uids=(0,), trust_root: str = "/") -> str:
    """Read a validated credential file through a verified descriptor.

    ``confined_path`` validates the path; the file is then opened with
    ``O_NOFOLLOW`` and re-validated on the descriptor itself — ``fstat``
    attributes, an identity match (``samestat``) against the validated path, and
    a containment check on the descriptor's real path via ``/proc/self/fd``.
    A path swapped between the two steps is therefore detected unless the swap
    is invisible to a re-stat of the same path *and* procfs is unavailable, in
    which case the read fails closed.  ``O_NONBLOCK`` keeps a FIFO planted at
    the path from wedging the refresh tick.  Raises ``CredentialFileError``."""
    real = confined_path(path, roots, max_bytes, uid, ancestor_uids, trust_root)
    uid = os.getuid() if uid is None else uid
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(real, flags)
    except OSError as exc:
        raise CredentialFileError(f"cannot open: {exc.strerror or 'error'}") from exc
    chunks: list[bytes] = []
    try:
        st = os.fstat(fd)
        # The descriptor must be the very file that was validated: a path swapped
        # between the validation and this open cannot redirect the read.  (This
        # catches a swap that is visible at re-stat time; a swap that persists
        # identically for both stats is caught by the containment check below.)
        try:
            same_file = os.path.samestat(st, os.stat(real))
        except OSError:
            same_file = False
        if not same_file:
            raise CredentialFileError("descriptor does not match the validated path")
        if not stat.S_ISREG(st.st_mode):
            raise CredentialFileError("not a regular file")
        if st.st_uid != uid:
            raise CredentialFileError("not owned by the current user")
        if st.st_nlink != 1:
            raise CredentialFileError("multiple hard links")
        if st.st_mode & 0o077:
            raise CredentialFileError("group/other permission bits set")
        if st.st_size > max_bytes:
            raise CredentialFileError("file too large")
        # The descriptor must also resolve inside the trusted tree: this is what
        # catches a swapped directory or a mount boundary, since re-statting the
        # PATH cannot see either.  It needs procfs, so an unresolvable
        # /proc/self/fd fails closed rather than silently dropping the check.
        fd_real = os.path.realpath(_PROC_FD_PREFIX + str(fd))
        if fd_real.startswith(_PROC_FD_PREFIX):
            raise CredentialFileError("cannot verify the descriptor's location")
        if _containing_root(fd_real, roots, uid, ancestor_uids, trust_root) is None:
            raise CredentialFileError("descriptor escaped the trusted directory")
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError as exc:
        raise CredentialFileError(f"cannot read: {exc.strerror or 'error'}") from exc
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    raw = b"".join(chunks)
    if len(raw) > max_bytes:
        raise CredentialFileError("file too large")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CredentialFileError("not valid UTF-8") from exc


def hermes_env_roots(uid=None, ancestor_uids=(0,), trust_root: str = "/") -> list[str]:
    """Directories a Hermes ``.env`` may live in: the active profile root
    (``$HERMES_HOME`` when it is set, trustworthy and inside the home directory)
    and the default ``~/.hermes``.  Profile env files
    (``~/.hermes/profiles/<name>/.env``) are covered by the root, so they need
    no separate entry."""
    uid = os.getuid() if uid is None else uid
    home = _home_dir()
    candidates: list[str] = []
    hermes_home = os.environ.get("HERMES_HOME", "")
    if hermes_home and home:
        # Only a profile directory INSIDE the home may widen the roots:
        # HERMES_HOME=$HOME would otherwise turn every private file in the home
        # directory (ssh keys, cloud credentials) into an acceptable credential
        # file for the --env setting.
        if _is_within(os.path.realpath(_expand_home(hermes_home)),
                      os.path.realpath(home)):
            candidates.append(hermes_home)
    if home:
        candidates.append(os.path.join(home, ".hermes"))
    roots: list[str] = []
    for candidate in candidates:
        real = _trusted_dir(candidate, uid, ancestor_uids, trust_root)
        if real and real not in roots:
            roots.append(real)
    return roots


# --------------------------------------------------------------------------- #
# Native credential readers — JSON and TOML
# --------------------------------------------------------------------------- #
def _read_confined_json(file_path: str, roots, max_bytes: int = _MAX_NATIVE_BYTES):
    """Parse a validated JSON credential file.  ``None`` when the file is
    refused, unreadable or not a JSON object."""
    try:
        raw = read_confined_text(file_path, roots, max_bytes)
    except CredentialFileError:
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_toml_key(file_path: str, key_path: list[str]) -> str | None:
    """Read an API key from a TOML config file (DeepSeek, Kimi)."""
    if tomllib is None:
        return None
    expanded = _expand_home(file_path)
    try:
        raw = read_confined_text(expanded, [os.path.dirname(expanded)])
    except CredentialFileError:
        return None
    try:
        data = tomllib.loads(raw)
    except (tomllib.TOMLDecodeError, ValueError):
        return None

    val = data
    for segment in key_path:
        if not isinstance(val, dict):
            return None
        val = val.get(segment)
    if isinstance(val, str) and val:
        return val
    return None


def _read_oauth_token(file_path: str, key_path: list[str],
                       expected_dir: str) -> SentinelToken | None:
    """Read an OAuth token and wrap it in SentinelToken for safe handling.
    Returns None if the file is refused by the credential-file checks."""
    data = _read_confined_json(file_path, [expected_dir])
    if data is None:
        return None

    val = data
    for segment in key_path:
        if not isinstance(val, dict):
            return None
        val = val.get(segment)
    if isinstance(val, str) and val:
        return SentinelToken(val)
    return None


GH_API_HOST = "github.com"


def _gh_hosts_token(raw: str, host: str = GH_API_HOST) -> str | None:
    """The ``oauth_token`` that ``gh`` stored for *host* in ``hosts.yml``.

    ``hosts.yml`` holds one top-level block per authenticated host; inside a
    block the token sits either directly under ``oauth_token:`` or, once ``gh``
    knows more than one account for that host, under a ``users:`` map keyed by
    account name.  Only the requested host's token qualifies: this reader feeds
    ``https://api.github.com`` and nothing else, so handing it another host's
    credential (a GitHub Enterprise install, for instance) would disclose that
    token to an origin it was never issued for.  Within a multi-account block the
    account named by the block's own ``user:`` key wins; without one, the first
    account in file order is used.

    Fail-closed rules, because a declined token costs a Copilot card and a
    wrongly-attributed one costs a credential: a non-comment line at column 0 that
    is not ``key: value`` and a YAML document boundary both end the current host's
    attribution (a malformed header must not inherit the host above it), a later
    block for the same host replaces the earlier one as a YAML parser would, and
    anything unreadable yields ``None`` rather than a guess at whichever token the
    file happens to list first.  Inside one block the first non-empty value for a
    key wins, as ``gh`` writes each key once.
    """
    blocks: dict[str, dict[str, object]] = {}
    current_host = None
    stack: list[tuple[int, str]] = []

    for raw_line in raw.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped in ("---", "..."):
            # New YAML document: no host attribution carries over.
            current_host = None
            stack = []
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" \t"))
        key, sep, value = stripped.partition(":")
        if not sep:
            # Not a mapping entry.  At column 0 it would otherwise be read as
            # part of the previous host's block.
            if indent == 0:
                current_host = None
                stack = []
            continue
        key = key.strip().strip("\"'")
        value = value.strip().strip("\"'")
        if indent == 0:
            current_host = key
            stack = []
            # A repeated host block supersedes the earlier one, as a YAML
            # parser would resolve it.
            blocks[key] = {"token": "", "user": "", "users": {}}
            continue
        if current_host is None:
            continue
        block = blocks[current_host]
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, key))
        parent = stack[:-1]
        users_indent = next((depth for depth, name in parent if name == "users"), None)
        if key == "user" and value and len(stack) == 1 and not block["user"]:
            # Only the block's own `user:` counts: a nested one belongs to a
            # sub-map and must not reselect the active account.  First value
            # wins, like every other key in the block.
            block["user"] = value
        elif key == "oauth_token" and value:
            if users_indent is not None:
                # Nested under users: attribute the token to the account whose
                # block it sits in, never to the block above the map.
                accounts = [name for depth, name in parent if depth > users_indent]
                account = accounts[0] if accounts else ""
                if account and account not in block["users"]:
                    block["users"][account] = value
            elif not block["token"]:
                block["token"] = value

    block = blocks.get(host)
    if block is None:
        return None
    token = block["token"]
    if token:
        return token
    users = block["users"]
    active = block["user"]
    if active and users.get(active):
        return users[active]
    for account_token in users.values():
        return account_token
    return None


def _read_github_oauth_token() -> SentinelToken | None:
    """Read a GitHub OAuth token for calls to the public GitHub API.

    Order: ``GITHUB_TOKEN`` in the environment (trusted as a github.com
    credential — its origin cannot be checked), then the ``github.com`` entry of
    the gh CLI ``hosts.yml``, then ``apps.json``.  A token gh stored for another
    host is declined, not repurposed.
    """
    env_token = _read_key("GITHUB_TOKEN")
    if env_token:
        return SentinelToken(env_token)

    gh_dir = _expand_home("~/.config/gh")
    gh_config = os.path.join(gh_dir, "hosts.yml")
    try:
        raw = read_confined_text(gh_config, [gh_dir])
    except CredentialFileError:
        raw = ""
    gh_token = _gh_hosts_token(raw)
    if gh_token:
        return SentinelToken(gh_token)

    apps_json = _expand_home("~/.config/github-copilot/apps.json")
    token = _read_oauth_token(apps_json, [GH_API_HOST, "oauth_token"],
                              os.path.dirname(apps_json))
    if token:
        return token

    return None


def _read_cursor_token() -> SentinelToken | None:
    """Read the Cursor access token from its local SQLite state DB."""
    db_path = _expand_home("~/.cursor/state.vscdb")
    try:
        real = confined_path(db_path, [os.path.dirname(db_path)],
                             max_bytes=10 * 1024 * 1024)
        if any(ch in real for ch in "?#"):  # would break the SQLite URI below
            return None
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(real, flags)
    except (CredentialFileError, OSError):
        return None
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid()
                or st.st_nlink != 1 or st.st_mode & 0o077):
            return None
        if not os.path.samestat(st, os.stat(real)):
            return None
        # SQLite re-opens whatever name it is given (it resolves /proc/self/fd
        # back to the real name), so the fd pins the inode but does not by
        # itself remove the re-open; the descriptor is kept open and its
        # verification is done here, before SQLite touches the file.
        fd_ref = _PROC_FD_PREFIX + str(fd)
        if not os.path.exists(fd_ref):
            return None  # fail closed rather than hand SQLite a bare path
        conn = sqlite3.connect(f"file:{fd_ref}?mode=ro", uri=True, timeout=5)
        try:
            cur = conn.execute(
                "SELECT value FROM ItemTable WHERE key = ?",
                ("cursorAuth/cachedToken",),
            )
            row = cur.fetchone()
            if row and isinstance(row[0], str) and row[0]:
                return SentinelToken(row[0])
        finally:
            conn.close()
    except (OSError, sqlite3.Error, ValueError):
        pass
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    return None


# --------------------------------------------------------------------------- #
# Error response scrubbing — strip token patterns before display
# --------------------------------------------------------------------------- #
_TOKEN_PATTERN = re.compile(
    r"(ghp_[A-Za-z0-9]{36,}|gho_[A-Za-z0-9]{36,}|"
    r"cur_[A-Za-z0-9]{20,}|mart_[A-Za-z0-9\-_]{20,}|ull_[A-Za-z0-9\-_]{20,}|"
    r"sk-[A-Za-z0-9\-_]{20,}|sk-ant-[A-Za-z0-9\-_]{20,})"
)


def _scrub_error(text: str) -> str:
    """Replace token-like patterns with <REDACTED>."""
    return _TOKEN_PATTERN.sub("<REDACTED>", text)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every HTTP redirect without reading or following the response.

    Closing the response and raising HTTPError with fp=None keeps the
    Authorization header on-origin, never downgrades to plaintext, and keeps a
    provider's redirect response within the same memory budget as any other
    response.  All 3xx handlers are re-aliased explicitly because the stdlib
    binds the base ``http_error_302`` function object directly to
    301/303/307/308.
    """

    def http_error_302(self, req, fp, code, msg, headers):
        try:
            fp.close()
        except Exception:
            pass
        raise urllib.error.HTTPError(
            req.full_url, code, "redirect refused", headers, None
        )

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Defense in depth: never build a follow-up request, even if a caller
        # invokes this hook directly instead of via http_error_30x.
        return None


_DEFAULT_SSL_CONTEXT = ssl.create_default_context()
_OPENER = urllib.request.build_opener(
    _NoRedirectHandler(),
    urllib.request.HTTPSHandler(context=_DEFAULT_SSL_CONTEXT),
)


def _request_json(url: str, api_key: str):
    # OpenCode's edge rejects the default Python-urllib User-Agent with 403,
    # so we send a browser-like one everywhere. The Authorization header is
    # never forwarded off-origin because every redirect is refused (see
    # _NoRedirectHandler).
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    with _OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("response-too-large")
    return json.loads(raw.decode("utf-8", errors="replace"))


def _request_usage(api_key: str):
    return _request_json(USAGE_API_URL, api_key)


def _request_public_json(url: str):
    # Unauthenticated GET for public calendars (Nager.Date): same TLS context
    # and no-redirect policy as the vendor calls, but deliberately no
    # Authorization header — there is no secret to send.
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    with _OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
        raw = response.read(HOLIDAY_MAX_BYTES + 1)
        if len(raw) > HOLIDAY_MAX_BYTES:
            raise ValueError("response-too-large")
    return json.loads(raw.decode("utf-8", errors="replace"))


def _valid_holiday_dates(body, year: int):
    # Strict shape: a list of {"date": "YYYY-MM-DD", ...} entries in *year*.
    # Anything else (garbage, wrong types, oversized list, impossible dates)
    # returns None and the old cache is kept.
    if not isinstance(body, list) or len(body) > HOLIDAY_MAX_ENTRIES:
        return None
    days = []
    for entry in body:
        if not isinstance(entry, dict):
            return None
        day = entry.get("date")
        if not isinstance(day, str) or not _HOLIDAY_DATE_RE.match(day):
            return None
        try:
            y, m, d = int(day[0:4]), int(day[5:7]), int(day[8:10])
            datetime.date(y, m, d)
        except ValueError:
            return None
        if y != year:
            return None
        days.append(day)
    return sorted(set(days))


def _valid_cached_days(days, year: int):
    # Sanitize a cached year list: drop every entry that is not a real
    # calendar YYYY-MM-DD date in *year*, cap the count. A poisoned cache
    # file is neutralized on read (invalid entries never reach the payload)
    # and heals on the next refresh.
    if not isinstance(days, list) or len(days) > HOLIDAY_MAX_ENTRIES:
        return None
    clean = []
    for day in days:
        if not isinstance(day, str) or not _HOLIDAY_DATE_RE.match(day):
            continue
        try:
            y, m, d = int(day[0:4]), int(day[5:7]), int(day[8:10])
            datetime.date(y, m, d)
        except ValueError:
            continue
        if y != year:
            continue
        clean.append(day)
    return sorted(set(clean))[:HOLIDAY_MAX_ENTRIES]


def _merge_holiday_days(cached, years):
    stored = cached.get("days", {})
    days = []
    for y in years:
        valid = _valid_cached_days(stored.get(str(y)), y)
        if valid:
            days.extend(valid)
    return sorted(set(days))[:HOLIDAY_MAX_ENTRIES], [str(y) for y in years]


def _load_cn_holidays():
    """Chinese public-holiday dates (UTC YYYY-MM-DD) for DeepSeek peak logic.

    Fetched from the free Nager.Date API at most once per HOLIDAY_TTL_SEC and
    cached under ~/.local/state (our own state file, not a credential — plain
    write, best-effort). A failed fetch retries at most hourly so an offline
    machine never blocks every 15-minute run on timeouts. Any failure yields
    the stale cache or ([], []), and the QML falls back to the weekday/weekend
    rule — holidays only ever flip peak to off-peak, never the reverse.
    """
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    years = [now_utc.year]
    if now_utc.month == 12:
        years.append(now_utc.year + 1)  # prefetch January's answers early
    cache_path = _expand_home(HOLIDAY_CACHE_FILE)
    cached = {"fetchedAt": 0, "attemptedAt": 0, "days": {}}
    try:
        # Same treatment as the credential reads: a FIFO planted at the cache
        # path makes a plain open() block forever (no writer ever comes), and a
        # symlink would redirect the read. O_NOFOLLOW|O_NONBLOCK + fstat on the
        # descriptor, size cap checked on the descriptor the bytes come from.
        # The leaf is pinned by O_NOFOLLOW, but a SYMLINKED PARENT is still
        # followed — the write path refuses one, so the read must too.
        r_parent = os.path.dirname(cache_path)
        p_stat = os.stat(r_parent, follow_symlinks=False) if r_parent else None
        if p_stat is not None and not (stat.S_ISDIR(p_stat.st_mode)
                                       and p_stat.st_uid == os.getuid()
                                       and p_stat.st_mode & 0o022 == 0):
            raise OSError("holiday cache parent not trusted")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(cache_path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > HOLIDAY_CACHE_MAX_BYTES:
                raise OSError("holiday cache oversized")
            raw = os.read(fd, HOLIDAY_CACHE_MAX_BYTES + 1)
            if len(raw) > HOLIDAY_CACHE_MAX_BYTES:
                raise OSError("holiday cache oversized")
            loaded = json.loads(raw.decode("utf-8"))
        finally:
            os.close(fd)
        if isinstance(loaded, dict) and isinstance(loaded.get("days"), dict):
            cached = loaded
    except (OSError, ValueError, UnicodeDecodeError):
        pass
    for stamp in ("fetchedAt", "attemptedAt"):
        try:
            cached[stamp] = float(cached.get(stamp, 0))
        except (TypeError, ValueError):
            cached[stamp] = 0.0
    missing = [y for y in years if not isinstance(cached["days"].get(str(y)), list)]
    if not missing and time.time() - cached["fetchedAt"] < HOLIDAY_TTL_SEC:
        return _merge_holiday_days(cached, years)
    if time.time() - cached["attemptedAt"] < HOLIDAY_RETRY_SEC:
        return _merge_holiday_days(cached, years)
    cached["attemptedAt"] = int(time.time())
    failed = []
    for year in missing or years:
        try:
            body = _request_public_json(NAGER_HOLIDAYS_URL % year)
        except Exception:  # noqa: BLE001 - holidays are best-effort
            failed.append(year)
            continue
        valid = _valid_holiday_dates(body, year)
        if valid is None:
            failed.append(year)
            continue
        cached["days"][str(year)] = valid
    if not failed:
        # Every requested year refreshed: the TTL covers the whole cache.
        # A partial December refresh leaves fetchedAt stale so the hourly
        # retry gate picks up the failed year instead of waiting 7 days.
        cached["fetchedAt"] = int(time.time())
    try:
        parent = os.path.dirname(cache_path)
        if not parent:
            raise OSError("holiday cache has no parent directory")
        os.makedirs(parent, exist_ok=True)
        # Refuse a symlinked or group/other-writable parent: both the temp file
        # and the atomic replace below would follow it.
        p_stat = os.stat(parent, follow_symlinks=False)
        if not (stat.S_ISDIR(p_stat.st_mode) and p_stat.st_uid == os.getuid()
                and p_stat.st_mode & 0o022 == 0):
            raise OSError("holiday cache parent not trusted")
        tmp_path = "%s.tmp.%d.%d" % (cache_path, os.getpid(), time.time_ns())
        # O_EXCL + 0600: never open a pre-existing file (or a planted symlink)
        # and keep the temp owner-only for the moment it exists.
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(cached, handle)
        os.replace(tmp_path, cache_path)
    except OSError:
        pass  # cache write is best-effort; the in-memory days still ship
    return _merge_holiday_days(cached, years)


def _normalize_usage(body):
    raw_usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(raw_usage, dict):
        return None
    normalized = {}
    for window in WINDOWS:
        window_id = window["id"]
        raw = raw_usage.get(window_id)
        if not isinstance(raw, dict):
            normalized[window_id] = None
            continue
        try:
            percent = round(min(100.0, max(0.0, _finite(raw["percent"]))), 1) if raw.get("percent") is not None else None
        except (TypeError, ValueError):
            percent = None
        normalized[window_id] = {
            "status": raw.get("status") if isinstance(raw.get("status"), str) else None,
            "percent": percent,
            "resetsAt": _normalize_iso_timestamp(raw.get("resetsAt")),
        }
    return normalized


def _pct(value):
    if value is None:
        return "—"
    # Clamp to 0-100: a hostile or changed-shape response must not render
    # "1e+08%" in the bar.
    return f"{round(min(100.0, max(0.0, _finite(value))))}%"


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _finite(value, default: float = 0.0) -> float:
    """Like _safe_float, but rejects NaN/inf.

    json.dumps() emits bare NaN/Infinity for non-finite floats, which is not
    valid JSON — QML's JSON.parse would throw on the whole document and every
    provider block would go blank. Keep those values out of the output.
    """
    number = _safe_float(value, default)
    return number if math.isfinite(number) else default


def _scrub_nonfinite(value):
    """Recursively replace non-finite floats so the final
    ``json.dumps(..., allow_nan=False)`` can never raise: bare NaN/Infinity is
    not valid JSON, and QML's JSON.parse would reject the whole document."""
    if isinstance(value, float):
        return value if math.isfinite(value) else 0.0
    if isinstance(value, dict):
        return {k: _scrub_nonfinite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_nonfinite(v) for v in value]
    return value


_CURRENCY_RE = re.compile(r"^[A-Za-z]{3,5}$")


def _safe_currency(value, default: str = "USD") -> str:
    """Restrict an API-supplied currency code to a short alphanumeric token.
    The value is rendered by QML Text labels, so anything outside the shape
    of a currency code falls back to the default instead of reaching the UI."""
    text = str(value or "").strip()
    return text.upper() if _CURRENCY_RE.fullmatch(text) else default


def _extract_balance(body, field_names, *, unwrap_data: bool = False):
    inner = body.get("data") if unwrap_data and isinstance(body.get("data"), dict) else body
    for key in field_names:
        if key in inner:
            return _finite(inner[key])
    return None


def _normalize_iso_timestamp(ts) -> str | None:
    """Convert an epoch millisecond timestamp (int/float) or ISO string into
    a UTC ISO 8601 string (%Y-%m-%dT%H:%M:%SZ) for QML countdown compatibility."""
    if not ts:
        return None
    if isinstance(ts, (int, float)) and ts > 0:
        try:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts / 1000.0))
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(ts, str):
        try:
            clean = ts.replace("Z", "+00:00")
            dt = datetime.datetime.fromisoformat(clean)
            return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, OverflowError, OSError):
            return None
    return None


# --------------------------------------------------------------------------- #
# Provider fetchers
# --------------------------------------------------------------------------- #
def _fetch_opencode(api_key: str):
    body = _request_usage(api_key)
    norm = _normalize_usage(body)
    if norm is None:
        return {"error": "unexpected-response"}
    windows = [
        {
            "id": window["id"],
            "label": window["label"],
            "percent": (norm.get(window["id"]) or {}).get("percent"),
            "resetsAt": (norm.get(window["id"]) or {}).get("resetsAt"),
        }
        for window in WINDOWS
    ]
    rolling = norm.get("rolling") or {}
    weekly = norm.get("weekly") or {}
    monthly = norm.get("monthly") or {}
    rolling_pct = rolling.get("percent")
    weekly_pct = weekly.get("percent")
    monthly_pct = monthly.get("percent")
    headline = rolling_pct if rolling_pct is not None else (weekly_pct if weekly_pct is not None else monthly_pct)
    detail = f"rolling 5h {_pct(rolling_pct)} · weekly {_pct(weekly_pct)} · monthly {_pct(monthly_pct)}"
    return {
        "kind": "percent",
        "label": _pct(headline),
        "value": headline,
        "detail": detail,
        "windows": windows,
    }


def _fetch_openrouter(api_key: str):
    body = _request_json(OPENROUTER_CREDITS_URL, api_key)
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict) or data.get("total_credits") is None or data.get("total_usage") is None:
        return {"error": "unexpected-response"}
    total = _finite(data["total_credits"])
    used = _finite(data["total_usage"])
    # Re-guard the DERIVED values too: two individually finite operands can
    # still sum or divide to +/-inf (1.8e308 - -1.8e308), and a bare Infinity
    # in the payload makes QML's JSON.parse reject the WHOLE document.
    remaining = _finite(max(0.0, total - used))
    pct_used = _finite(used / total * 100.0) if total > 0 else 0.0
    return {
        "kind": "balance",
        "label": f"${remaining:,.2f}",
        "value": round(remaining, 2),
        "used": round(used, 2),
        "total": round(total, 2),
        "ratio": round(_finite(pct_used) / 100.0, 4) if total > 0 else None,
        "detail": f"${remaining:,.2f} left of ${total:,.2f} ({pct_used:.0f}% used)",
    }

def _fetch_deftrouter(api_key: str):
    """The key allowance alone cannot tell us how much the wallet can spend."""
    body = _request_json(DEFTROUTER_BALANCE_URL, api_key)
    if not isinstance(body, dict) or body.get("object") != "balance" or "available_credits" not in body:
        return {"error": "unexpected-response"}
    available = body["available_credits"]
    if available is None:
        return {"kind": "balance", "label": "Private", "value": None, "ratio": None,
                "detail": "Wallet balance hidden for this key"}
    if type(available) not in (int, float):
        return {"error": "unexpected-response"}
    try:
        amount_value = float(available)
    except OverflowError:
        return {"error": "unexpected-response"}
    if amount_value < 0 or not math.isfinite(amount_value):
        return {"error": "unexpected-response"}
    if amount_value == 0:
        amount_value = 0.0
    amount = f"{amount_value:,.5f}".rstrip("0").rstrip(".")
    if amount_value > 0 and amount == "0":
        amount = "<0.00001"
    return {"kind": "balance", "label": f"{amount} Cr", "value": amount_value, "ratio": None,
            "detail": f"{amount} Credits available to this key"}


def _fetch_martllm(api_key: str):
    """available_usd is what new requests can spend now; held_usd is set aside
    for requests and generation jobs still running and comes back when they
    end, less what they cost."""
    body = _request_json(MARTLLM_BALANCE_URL, api_key)
    if not isinstance(body, dict) or body.get("object") != "balance" \
            or "available_usd" not in body or "held_usd" not in body:
        return {"error": "unexpected-response"}
    available, held = body["available_usd"], body["held_usd"]
    if type(available) not in (int, float) or type(held) not in (int, float):
        return {"error": "unexpected-response"}
    try:
        available, held = float(available), float(held)
    except OverflowError:
        return {"error": "unexpected-response"}
    if available < 0 or held < 0 or not math.isfinite(available) or not math.isfinite(held):
        return {"error": "unexpected-response"}
    available, held = available + 0.0, held + 0.0  # -0.0 -> 0.0
    detail = f"${available:,.2f} available"
    if held >= 0.005:
        detail += f", ${held:,.2f} held for running jobs"
    return {"kind": "balance", "label": f"${available:,.2f}", "value": round(available, 2),
            "ratio": None, "detail": detail}


def _fetch_deepseek(api_key: str):
    body = _request_json(DEEPSEEK_BALANCE_URL, api_key)
    infos = body.get("balance_infos") if isinstance(body, dict) else None
    if not isinstance(infos, list) or not infos:
        return {"error": "unexpected-response"}
    total = 0.0
    currency = "USD"
    for info in infos[:64]:  # the response is size-capped; bound the loop anyway
        if not isinstance(info, dict):
            continue
        currency = _safe_currency(info.get("currency"), currency)
        # Re-guard the accumulator: finite addends can still overflow to inf.
        total = _finite(total + _finite(info.get("total_balance")))
    value = round(_finite(total), 2)
    return {
        "kind": "balance",
        "label": f"{value:,.2f} {currency}",
        "value": value,
        "currency": currency,
        "detail": f"balance {value:,.2f} {currency}",
    }


def _fetch_kimi(api_key: str):
    body = _request_json(KIMI_BALANCE_URL, api_key)
    if not isinstance(body, dict) or body.get("code") != 0:
        return {"error": "unexpected-response"}
    data = body.get("data")
    if not isinstance(data, dict) or "available_balance" not in data:
        return {"error": "unexpected-response"}
    available = _finite(data.get("available_balance"))
    voucher = _finite(data.get("voucher_balance"))
    cash = _finite(data.get("cash_balance"))
    return {
        "kind": "balance",
        "label": f"${available:,.2f}",
        "value": round(available, 2),
        "currency": "USD",
        "detail": f"balance ${available:,.2f} (voucher ${voucher:,.2f}, cash ${cash:,.2f})",
    }


def _fetch_novita(api_key: str):
    body = _request_json(NOVITA_BALANCE_URL, api_key)
    if not isinstance(body, dict):
        return {"error": "unexpected-response"}
    # Novita reports balance in 1/10000 USD, so 10000 == $1.00.
    raw = body.get("availableBalance") or body.get("cashBalance")
    if raw is None:
        return {"error": "unexpected-response"}
    balance = _finite(raw) / 10000.0
    return {
        "kind": "balance",
        "label": f"${balance:,.2f}",
        "value": round(balance, 2),
        "currency": "USD",
        "detail": f"balance ${balance:,.2f}",
    }


def _fetch_zai(api_key: str):
    body = _request_json(ZAI_BALANCE_URL, api_key)
    if not isinstance(body, dict):
        return {"error": "unexpected-response"}
    balance = _extract_balance(body, ("balance", "remaining", "available", "quota"), unwrap_data=True)
    if balance is None:
        return {"error": "unexpected-response"}
    return {
        "kind": "balance",
        "label": f"¥{balance:,.2f}",
        "value": round(balance, 2),
        "currency": "CNY",
        "detail": f"balance ¥{balance:,.2f}",
    }


def _fetch_alibaba(api_key: str):
    body = _request_json(ALIBABA_BILLING_URL, api_key)
    if not isinstance(body, dict):
        return {"error": "unexpected-response"}
    if body.get("code") not in (None, "Success"):
        return {"error": "unexpected-response"}
    data = body.get("data")
    if not isinstance(data, dict):
        return {"error": "unexpected-response"}
    # DashScope reports account balances in USD. Prefer available credit, then
    # credits.
    raw = data.get("available")
    if raw is None:
        raw = data.get("credits")
    if raw is None:
        return {"error": "unexpected-response"}
    balance = _finite(raw)
    return {
        "kind": "balance",
        "label": f"${balance:,.2f}",
        "value": round(balance, 2),
        "currency": "USD",
        "detail": f"balance ${balance:,.2f}",
    }


def _fetch_arcee(api_key: str):
    body = _request_json(ARCEE_BALANCE_URL, api_key)
    if not isinstance(body, dict):
        return {"error": "unexpected-response"}
    balance = _extract_balance(body, ("balance", "credits", "remaining", "available"))
    if balance is None:
        return {"error": "unexpected-response"}
    return {
        "kind": "balance",
        "label": f"${balance:,.2f}",
        "value": round(balance, 2),
        "currency": "USD",
        "detail": f"balance ${balance:,.2f}",
    }


def _fetch_commandcode(api_key: str):
    body = _request_json(COMMANDCODE_CREDITS_URL, api_key)
    if not isinstance(body, dict):
        return {"error": "unexpected-response"}
    credits = body.get("credits") if isinstance(body.get("credits"), dict) else None
    window_limits = body.get("windowLimits") if isinstance(body.get("windowLimits"), dict) else None
    if credits is None and window_limits is None:
        return {"error": "unexpected-response"}

    # Monthly remaining credits (USD)
    monthly_credits = _finite(credits.get("monthlyCredits")) if credits else None
    purchased = _finite(credits.get("purchasedCredits")) if credits else 0.0
    free = _finite(credits.get("freeCredits")) if credits else 0.0
    # _finite on the sum too: two large-but-finite components can still add
    # up to inf, which would serialize as bare Infinity.
    total_remaining = max(0.0, _finite((monthly_credits or 0.0) + purchased + free))

    # Rolling windows: fiveHour, weekly, and optional monthly from windowLimits
    windows = []
    window_map = {"fiveHour": "5h", "weekly": "W", "monthly": "M"}
    for raw_key, label in window_map.items():
        wl = window_limits.get(raw_key) if isinstance(window_limits, dict) else None
        if not isinstance(wl, dict):
            continue
        cap = _finite(wl.get("cap"))
        used = _finite(wl.get("used"))
        if cap <= 0:
            continue
        pct = round(min(100.0, max(0.0, used / cap * 100.0)), 1)
        reset_iso = _normalize_iso_timestamp(wl.get("resetAt"))
        windows.append({
            "id": raw_key.lower(),
            "label": label,
            "percent": pct,
            "resetsAt": reset_iso,
        })

    # If windowLimits did not supply a monthly window, enrich it from the
    # subscription plan allowance and billing cycle end date.
    has_monthly = any(w.get("id") == "monthly" or w.get("label") == "M" for w in windows)
    if not has_monthly and monthly_credits is not None:
        try:
            sub_body = _request_json(COMMANDCODE_SUBSCRIPTIONS_URL, api_key)
            sub_data = sub_body.get("data") if isinstance(sub_body, dict) else None
            if isinstance(sub_data, dict):
                status = str(sub_data.get("status", "")).lower()
                plan_id = str(sub_data.get("planId", "")).lower()
                cap = COMMANDCODE_PLAN_ALLOWANCES.get(plan_id)
                if cap and cap > 0 and status in ("active", "trialing"):
                    used = max(0.0, cap - monthly_credits)
                    pct = round(min(100.0, max(0.0, used / cap * 100.0)), 1)
                    reset_iso = _normalize_iso_timestamp(sub_data.get("currentPeriodEnd"))
                    windows.append({
                        "id": "monthly",
                        "label": "M",
                        "percent": pct,
                        "resetsAt": reset_iso,
                    })
        except Exception:
            # Subscription enrichment is best-effort; keep existing windows on error.
            pass

    # Rolling windows render as percent kind (like OpenCode).
    # Show the monthly balance in the detail line.
    if windows:
        headline_pct = next((w["percent"] for w in windows if w.get("percent") is not None), None)
        detail_parts = [f"{w['label']} {_pct(w['percent'])}" for w in windows]
        if total_remaining > 0:
            detail_parts.append(f"${total_remaining:,.2f} remaining")
        return {
            "kind": "percent",
            "label": _pct(headline_pct),
            "value": headline_pct,
            "detail": " · ".join(detail_parts),
            "windows": windows,
            "monthlyCredits": round(total_remaining, 2) if total_remaining > 0 else None,
        }

    # Fallback: no rolling windows, just show balance
    if total_remaining > 0:
        return {
            "kind": "balance",
            "label": f"${total_remaining:,.2f}",
            "value": round(total_remaining, 2),
            "currency": "USD",
            "detail": f"balance ${total_remaining:,.2f}",
        }

    return {"error": "no-usage-data"}


OMARCHY_USAGE_DIR = "~/.local/state/omarchy/agents/usage"


def _short_window_label(label):
    """Compress a collector limit label ("Session (5-hour)", "5h window",
    "Weekly limit") into the short badge the panel renders ("5h", "W", "M")."""
    text = (label or "").lower()
    if "month" in text:
        return "M"
    if "week" in text or "7-day" in text or "seven" in text:
        return "W"
    hours = re.search(r"(\d+)\s*-?\s*h", text)
    if hours:
        return hours.group(1) + "h"
    minutes = re.search(r"(\d+)\s*m", text)
    if minutes:
        return minutes.group(1) + "m"
    # Fallback: keep only markup-safe characters. The label reaches QML Text
    # sinks (including the bar chip's WidgetButton, which renders AutoText and
    # exposes no textFormat override), so arbitrary file content must never
    # pass through verbatim.
    return re.sub(r"[^A-Za-z0-9 ._-]", "", (label or ""))[:6] or "?"


def _fetch_collector(agent_id):
    """Read an Omarchy agent-usage collector record (~/.local/state/omarchy/
    agents/usage/<id>.json) — the same source the built-in Agents widget uses,
    so Claude/Codex usage shows up with no API keys. Providers without a
    record report an error and stay hidden (configured: false)."""
    path = os.path.expanduser(OMARCHY_USAGE_DIR + "/" + agent_id + ".json")
    if not os.path.isfile(path):
        return {"error": "no-usage-record"}
    # Descriptor-verified read: the record is not a credential, but a symlink
    # swapped in at `path` (or a file growing between stat and read) must not
    # redirect or unbound this read. O_NOFOLLOW|O_NONBLOCK + fstat, then a hard
    # byte cap on the bytes actually read.
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
    except OSError:
        return {"error": "no-usage-record"}
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_NATIVE_BYTES:
            return {"error": "file-too-large"}
        raw = os.read(fd, _MAX_NATIVE_BYTES + 1)
        if len(raw) > _MAX_NATIVE_BYTES:
            return {"error": "file-too-large"}
        record = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {"error": "unexpected-response"}
    finally:
        os.close(fd)
    limits = record.get("limits") if isinstance(record, dict) else None
    windows = []
    for entry in limits if isinstance(limits, list) else []:
        if not isinstance(entry, dict) or entry.get("percent") is None:
            continue
        try:
            # Omarchy's agent collectors write a FRACTION (0..1) into a field
            # named "percent": normalize_utilization() returns min(1.0, n/100).
            # Scale to a real percentage, or Claude/Codex read 100x too low
            # (71% of the weekly limit rendering as "0.7%").
            raw_pct = _finite(entry["percent"])
            percent = round(min(100.0, max(0.0, raw_pct * 100.0)), 1) if raw_pct <= 1.0 else round(min(100.0, max(0.0, raw_pct)), 1)
        except (TypeError, ValueError):
            continue
        short = _short_window_label(entry.get("title") or entry.get("label"))
        resets = entry.get("resetsAt")
        windows.append({
            "id": short.lower(),
            "label": short,
            "percent": percent,
            "resetsAt": resets if isinstance(resets, str) else None,
        })
    balance = record.get("balance") if isinstance(record, dict) else None
    out = {"kind": "percent" if windows else "note", "windows": windows}
    if isinstance(balance, dict) and _finite(balance.get("funded")) > 0:
        funded = _finite(balance.get("funded"))
        remaining = max(0.0, _finite(balance.get("remaining")))
        currency = _safe_currency(balance.get("currency"))
        symbol = "$" if currency == "USD" else currency + " "
        used = max(0.0, funded - remaining)
        pct_used = used / funded * 100.0
        out.update({
            "kind": "balance",
            "label": f"{symbol}{remaining:,.2f}",
            "value": round(remaining, 2),
            "used": round(used, 2),
            "total": round(funded, 2),
            "ratio": round(pct_used / 100.0, 4),
            "detail": f"{symbol}{remaining:,.2f} left of {symbol}{funded:,.2f}",
        })
    if not windows and out["kind"] != "balance":
        return {"error": "no-usage-data"}
    return out


def _fetch_claude():
    return _fetch_collector("claude")


def _fetch_codex():
    return _fetch_collector("codex")


# --------------------------------------------------------------------------- #
# OAuth-backed providers — Copilot and Cursor (Tier 2, read-use-discard)
# --------------------------------------------------------------------------- #
def _fetch_copilot(token: SentinelToken):
    """Query GitHub's internal Copilot usage endpoint."""
    real_token = token.value
    try:
        request = urllib.request.Request(
            COPILOT_USER_URL,
            headers={
                "Authorization": f"Bearer {real_token}",
                "Accept": "application/json",
                "Editor-Version": COPILOT_EDITOR_VERSION,
                "Copilot-Integration-Id": COPILOT_INTEGRATION_ID,
                "User-Agent": USER_AGENT,
            },
        )
        with _OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                return {"error": "response-too-large"}
        body = json.loads(raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        return {"error": _scrub_error(f"http-{exc.code}")}
    except (urllib.error.URLError, TimeoutError, OSError):
        return {"error": "network-error"}
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return {"error": "unexpected-response"}
    finally:
        del real_token
        gc.collect()

    segments = body.get("segments", []) if isinstance(body, dict) else []
    chat_used = None
    completion_used = None
    plan = body.get("plan", "") if isinstance(body, dict) else ""

    for seg in segments:
        if not isinstance(seg, dict):
            continue
        kind = seg.get("kind", "")
        if kind == "chat":
            chat_used = seg.get("percent_used")
        elif kind == "code_completion":
            completion_used = seg.get("percent_used")

    parts = []
    if chat_used is not None:
        parts.append(f"chat {_pct(chat_used)}")
    if completion_used is not None:
        parts.append(f"completions {_pct(completion_used)}")

    if not parts:
        return {"error": "no-usage-data"}

    return {
        "kind": "percent",
        "label": parts[0] if len(parts) == 1 else " · ".join(parts),
        "detail": f"{plan} — {' · '.join(parts)}" if plan else " · ".join(parts),
        "windows": [],
    }


def _fetch_cursor(token: SentinelToken):
    """Query Cursor's dashboard API for plan usage."""
    real_token = token.value
    try:
        payload = json.dumps({}).encode("utf-8")
        request = urllib.request.Request(
            CURSOR_USAGE_URL,
            data=payload,
            headers={
                "Authorization": f"Bearer {real_token}",
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        with _OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                return {"error": "response-too-large"}
        body = json.loads(raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        return {"error": _scrub_error(f"http-{exc.code}")}
    except (urllib.error.URLError, TimeoutError, OSError):
        return {"error": "network-error"}
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return {"error": "unexpected-response"}
    finally:
        del real_token
        gc.collect()

    if not isinstance(body, dict):
        return {"error": "unexpected-response"}

    plan_usage = body.get("planUsage", {})
    if not isinstance(plan_usage, dict):
        return {"error": "no-usage-data"}

    # json.loads accepts bare NaN/Infinity literals, and a hostile or
    # changed-shape response must not ship them into the panel payload.
    total_cents = _finite(plan_usage.get("totalSpend", 0))
    limit_cents = _finite(plan_usage.get("limit", 0))
    included_cents = _finite(plan_usage.get("includedSpend", 0))

    if limit_cents and limit_cents > 0:
        total_usd = total_cents / 100.0
        limit_usd = limit_cents / 100.0
        # Derived values re-guarded and clamped: two finite operands can still
        # divide or subtract to a non-finite result (1e308 / 1e-308).
        pct = round(min(100.0, max(0.0, _finite(total_cents / limit_cents * 100.0))), 1)
        remaining = _finite(max(0.0, limit_usd - total_usd))
        return {
            "kind": "balance",
            "label": f"${remaining:,.2f} left",
            "value": round(remaining, 2),
            "used": round(total_usd, 2),
            "total": round(limit_usd, 2),
            "ratio": round(_finite(pct) / 100.0, 4),
            "detail": f"${total_usd:,.2f} of ${limit_usd:,.2f} used ({pct:.0f}%)",
        }

    if included_cents and included_cents > 0:
        total_usd = total_cents / 100.0
        included_usd = included_cents / 100.0
        return {
            "kind": "balance",
            "label": f"${total_usd:,.2f} used",
            "value": round(total_usd, 2),
            "total": round(included_usd, 2),
            "detail": f"${total_usd:,.2f} of ${included_usd:,.2f} included",
        }

    return {"error": "no-usage-data"}


PROVIDER_SPECS = [
    {"id": "opencode", "name": "OpenCode Go", "display": "OC", "logo": "opencode", "key_envs": ["OPENCODE_GO_API_KEY", "OPENCODE_ZEN_API_KEY"], "fetch": _fetch_opencode},
    {"id": "openrouter", "name": "OpenRouter", "display": "OR", "logo": "openrouter", "key_envs": ["OPENROUTER_API_KEY"], "fetch": _fetch_openrouter},
    {"id": "deftrouter", "name": "Deftrouter", "display": "DT", "logo": "", "key_envs": ["DEFTROUTER_API_KEY"], "fetch": _fetch_deftrouter},
    {"id": "martllm", "name": "MartLLM", "display": "ML", "logo": "", "key_envs": ["MARTLLM_API_KEY"], "fetch": _fetch_martllm},
    {"id": "claude", "name": "Claude Code", "display": "CL", "logo": "claude", "local": True, "fetch": _fetch_claude},
    {"id": "codex", "name": "Codex", "display": "CX", "logo": "openai", "local": True, "fetch": _fetch_codex},
    {"id": "deepseek", "name": "DeepSeek", "display": "DS", "logo": "deepseek", "key_envs": ["DEEPSEEK_API_KEY"], "native_toml": {"file": "~/.deepseek/config.toml", "path": ["api_key"]}, "fetch": _fetch_deepseek},
    {"id": "kimi", "name": "Kimi", "display": "KI", "logo": "kimi", "key_envs": ["KIMI_API_KEY", "MOONSHOT_API_KEY"], "native_toml": {"file": "~/.kimi-code/config.toml", "path": ["providers", "kimi", "api_key"]}, "fetch": _fetch_kimi},
    {"id": "novita", "name": "NovitaAI", "display": "NV", "logo": "novita", "key_envs": ["NOVITA_API_KEY"], "fetch": _fetch_novita},
    {"id": "zai", "name": "ZAI", "display": "Z", "logo": "zai", "key_envs": ["ZAI_API_KEY", "GLM_API_KEY"], "fetch": _fetch_zai},
    {"id": "alibaba", "name": "Alibaba", "display": "AB", "logo": "alibabacloud", "key_envs": ["DASHSCOPE_API_KEY"], "fetch": _fetch_alibaba},
    {"id": "arcee", "name": "Arcee AI", "display": "AR", "logo": "arcee", "key_envs": ["ARCEE_API_KEY"], "fetch": _fetch_arcee},
    {"id": "commandcode", "name": "Command Code", "display": "CC", "logo": "commandcode", "key_envs": ["COMMANDCODE_API_KEY"], "fetch": _fetch_commandcode},
    # Tier 2 — OAuth-backed providers (read-use-discard, opt-in)
    {"id": "copilot", "name": "GitHub Copilot", "display": "CP", "logo": "openai", "oauth": True, "token_reader": _read_github_oauth_token, "fetch": _fetch_copilot},
    {"id": "cursor", "name": "Cursor", "display": "CU", "logo": "opencode", "oauth": True, "token_reader": _read_cursor_token, "fetch": _fetch_cursor},
]


def _transport_error(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return f"http-{exc.code}"
    if isinstance(exc, (urllib.error.URLError, TimeoutError, OSError)):
        return "network-error"
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError, ValueError)):
        return "unexpected-response"
    return "unknown-error"


# Environment variables a credential file must never set: they choose which code
# runs, where paths resolve, which TLS trust store or proxy is used, not which
# key is used.  See load_hermes_dotenv.
_ENV_DENYLIST = frozenset({
    "PATH", "HOME", "IFS", "ENV", "BASH_ENV", "SHELLOPTS",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT",
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
    "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR", "HERMES_HOME", "TMPDIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE", "OPENSSL_CONF",
    "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "GCONV_PATH", "LOCPATH",
    "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
})
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def load_hermes_dotenv(path: str, roots=None, max_bytes: int = MAX_CREDENTIAL_BYTES,
                       uid=None, ancestor_uids=(0,), trust_root: str = "/") -> bool:
    """Load KEY=VALUE pairs from a Hermes .env file into the private key table.

    The file is confined to *roots* (the Hermes profile directories by default)
    and validated before a byte is read — see ``confined_path``.  A refused file
    is reported once on stderr (which the panel captures separately from stdout)
    and skipped: the widget still renders, providers simply report ``no-key``.

    Handles common dotenv idioms: an optional leading ``export``, single- or
    double-quoted values (including a ``#`` inside quotes), and a trailing
    ``# comment`` on unquoted values.  Returns True when the file was read.
    The trust parameters are injectable so the rules are testable without root.
    """
    if roots is None:
        roots = hermes_env_roots(uid, ancestor_uids, trust_root)
    try:
        text = read_confined_text(path, roots, max_bytes, uid, ancestor_uids, trust_root)
    except CredentialFileError as exc:
        print(f"hermes-usage: refusing credential file {path}: {exc}", file=sys.stderr)
        return False
    for line in text.split("\n"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        line = re.sub(r"^export\s+", "", line)
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not _ENV_NAME_RE.match(key):
            continue
        if "\x00" in value:  # a NUL byte could never survive header use — skip it
            continue
        if key in _ENV_DENYLIST:
            print(f"hermes-usage: ignoring {key} from the credential file",
                  file=sys.stderr)
            continue
        if value and value[0] in "\"'":
            # Quoted value: capture up to the matching closing quote.
            quote = value[0]
            rest = value[1:]
            end = rest.find(quote)
            if end != -1:
                value = rest[:end]
            else:
                value = rest
        else:
            # Unquoted value: the first unescaped ' #' starts a comment.
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        _LOADED_KEYS[key] = value.strip()
    return True


# --------------------------------------------------------------------------- #
# Bitwarden Secrets Manager fallback — provider keys that left the .env
# --------------------------------------------------------------------------- #
def _read_bitwarden_config(config_path: str) -> dict[str, str]:
    """Flat ``secrets.bitwarden`` scalars from a Hermes ``config.yaml``.

    Deliberately a YAML subset (stdlib-only, no PyYAML): the top-level
    ``secrets:`` block, its ``bitwarden:`` child, then only the scalar keys at
    the next indent — nested maps such as ``encrypted_cache:`` are skipped, so
    their ``enabled:`` can never be mistaken for the integration switch.
    Returns ``{}`` when the file is missing, refused or has no such block.
    """
    try:
        text = read_confined_text(config_path, hermes_env_roots(), MAX_CREDENTIAL_BYTES)
    except CredentialFileError:
        return {}
    cfg: dict[str, str] = {}
    in_secrets = in_bitwarden = False
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            in_secrets = stripped == "secrets:"
            in_bitwarden = False
            continue
        if in_secrets and indent == 2:
            in_bitwarden = stripped == "bitwarden:"
            continue
        if in_bitwarden and indent == 4 and ":" in stripped:
            key, _, value = stripped.partition(":")
            key = key.strip()
            value = value.strip()
            # A trailing "# comment" belongs to the line, not the value — for
            # quoted and bare scalars alike (the dotenv parser splits on ' #').
            if value and value[0] in "\"'":
                quote = value[0]
                end = value.find(quote, 1)
                if end != -1:
                    value = value[:end + 1] + re.split(
                        r"\s+#", value[end + 1:], maxsplit=1)[0]
            else:
                value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
            value = value.strip().strip("'\"")
            if key in cfg:
                # Ambiguous block: fail closed instead of letting a repeated
                # key decide where the bootstrap token is sent.
                print("hermes-usage: duplicate key in secrets.bitwarden — "
                      "ignoring the block", file=sys.stderr)
                return {}
            cfg[key] = value
    return cfg


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _valid_bitwarden_url(url: str) -> bool:
    """https, a real host, no userinfo, no whitespace/control characters.

    Only this shape is written into the private bws config and passed with
    ``--server-url``: anything else (cleartext http, an embedded credential, a
    newline that would break the config, a ``"`` that would escape the TOML
    string, a non-numeric port) could steer BWS_ACCESS_TOKEN elsewhere.
    """
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        return False
    if '"' in url or "\\" in url:
        # The URL is interpolated into a TOML basic string; refuse the
        # characters that could escape it instead of trying to re-encode.
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        parts.port  # property raises ValueError for a non-numeric port
    except ValueError:
        return False
    if parts.query or parts.fragment:
        # A query/fragment on the server URL would be passed verbatim to
        # --server-url and logged; only scheme://host/path is meaningful.
        return False
    return bool(parts.scheme == "https" and parts.hostname
                and not parts.username and not parts.password)


def _bws_file_is_trusted(st: os.stat_result, uid: int) -> bool:
    """A credential helper's executable: regular, single-linked, non-writable."""
    return (stat.S_ISREG(st.st_mode)
            and st.st_nlink == 1
            and st.st_uid in (uid, 0)
            and st.st_mode & 0o022 == 0)


def _bws_dir_is_trusted(st: os.stat_result, uid: int) -> bool:
    """A directory on the helper's path: not writable by another account."""
    return (stat.S_ISDIR(st.st_mode)
            and st.st_uid in (uid, 0)
            and st.st_mode & 0o022 == 0)


def _bws_inside_trusted_tree(real: str, trusted_root: str) -> bool:
    """The resolved helper must stay inside the trusted install tree."""
    return _is_within(real, trusted_root)


def _read_bws_pm_entry(tools_dir: str) -> str | None:
    """The one install directory named by Hermes's PM facts file.

    ``facts.json`` is read from an already-trusted tools directory and is held
    to a small, single-file shape.  Its ``packages.bws.entry`` is one path
    component, never a pattern: the caller turns it into exactly one candidate
    path and verifies that path.  No glob, and no filename-pattern selection.
    """
    facts = os.path.join(tools_dir, "facts.json")
    try:
        if os.path.islink(facts):
            return None
        st = os.stat(facts)
        # The tools dir is trusted, but state the file's own invariant too:
        # regular, owned by us or root, not group/other-writable.
        if (not stat.S_ISREG(st.st_mode) or st.st_size > 65536
                or st.st_uid not in (os.getuid(), 0)
                or st.st_mode & 0o022):
            return None
        with open(facts, "rb") as fh:
            raw = fh.read(65537)
    except OSError:
        return None
    if len(raw) > 65536:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    packages = data.get("packages") if isinstance(data, dict) else None
    pkg = packages.get("bws") if isinstance(packages, dict) else None
    entry = pkg.get("entry") if isinstance(pkg, dict) else None
    if not isinstance(entry, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", entry):
        # A path, a dot entry or a glob is not an install directory name.
        return None
    return entry


def _bws_candidate_paths():
    """Yield ``(candidate_path, trusted_root)`` for the one pinned install.

    The install directory is named explicitly by Hermes's PM ``facts.json``
    (``packages.bws.entry``); ``<tools>/bws`` is the only fallback.  Nothing is
    selected by a filename glob and ``PATH`` is never consulted.
    """
    home = _home_dir()
    directories: list[str] = []
    hermes_home = os.environ.get("HERMES_HOME", "")
    if hermes_home and home:
        try:
            expanded_real = os.path.realpath(_expand_home(hermes_home))
            home_real = os.path.realpath(home)
            if expanded_real.startswith(home_real + os.sep):
                directories.append(os.path.join(expanded_real, "tools"))
        except (OSError, ValueError):
            pass
    if home:
        directories.append(os.path.join(os.path.realpath(home), ".hermes", "tools"))
    for directory in dict.fromkeys(directories):
        trusted = _trusted_dir(directory)
        if trusted is None:
            continue
        entry = _read_bws_pm_entry(trusted)
        if entry:
            yield os.path.join(trusted, entry, "bws"), trusted
        yield os.path.join(trusted, "bws"), trusted


def _open_bws_helper(real: str) -> int:
    """Open the resolved helper read-only; test seam for a pre-open swap."""
    # O_RDONLY (not O_PATH) keeps interpreter scripts executable through
    # /proc/self/fd; CLOEXEC is cleared for exactly this fd by Popen(pass_fds=).
    return os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)


def _bws_chain_is_trusted(start: str, chain_root: str, uid: int) -> bool:
    """Every directory from *start* up to *chain_root* is ours/root and closed."""
    current = start
    while True:
        try:
            st = os.stat(current)
        except OSError:
            return False
        if not _bws_dir_is_trusted(st, uid):
            return False
        if current == chain_root:
            return True
        parent = os.path.dirname(current)
        if parent == current:  # reached / without crossing the trusted root
            return False
        current = parent


def _open_verified_bws() -> tuple[int, str] | None:
    """Open and prove the helper, returning ``(fd, real_path)``.

    The path is resolved and its directory chain checked once; the file is then
    opened with ``O_NOFOLLOW`` and the descriptor's inode must be identical to
    the one just checked (``samestat``), so a swap before the open is refused.
    After the ``fstat`` the descriptor's own ``/proc/self/fd`` path is resolved
    again and its containment, directory chain and owner/mode are re-proved:
    ``O_NOFOLLOW`` protects only the final component, so this is what catches a
    parent-directory symlink swapped in between resolution and open.  From that
    point the *descriptor* is the thing verified and executed: a rename of the
    path after the open cannot change what runs.  Returns ``None`` on any
    refusal; the caller must keep the fd open until exec.
    """
    if not os.path.isdir("/proc/self/fd"):
        # Exec-by-fd is the point; without procfs we fail closed.
        return None
    uid = os.getuid()
    for candidate, trusted in _bws_candidate_paths():
        try:
            real = os.path.realpath(_expand_home(candidate))
            root_real = os.path.realpath(trusted)
        except (OSError, ValueError):
            continue
        if not _bws_inside_trusted_tree(real, root_real):
            continue
        try:
            st = os.stat(real)
        except OSError:
            continue
        if not _bws_file_is_trusted(st, uid) or not os.access(real, os.X_OK):
            continue
        if (_is_within(real, root_real)
                and not _bws_chain_is_trusted(os.path.dirname(real),
                                              root_real, uid)):
            continue
        try:
            fd = _open_bws_helper(real)
        except OSError:
            continue
        try:
            fd_st = os.fstat(fd)
            if not os.path.samestat(st, fd_st):
                raise OSError("helper changed between stat and open")
            if not _bws_file_is_trusted(fd_st, uid) or not fd_st.st_mode & 0o111:
                raise OSError("helper descriptor is not a trusted executable")
            try:
                fd_real = os.path.realpath(f"/proc/self/fd/{fd}")
            except (OSError, ValueError):
                raise OSError("cannot resolve the held helper descriptor")
            if not _bws_inside_trusted_tree(fd_real, root_real):
                raise OSError("helper descriptor resolves outside the trusted tree")
            if (_is_within(fd_real, root_real)
                    and not _bws_chain_is_trusted(os.path.dirname(fd_real),
                                                  root_real, uid)):
                raise OSError("helper descriptor directory chain is not trusted")
        except OSError:
            os.close(fd)
            continue
        return fd, real
    return None


def _find_bws_binary() -> str | None:
    """The verified helper's path, or ``None``.

    Kept for path-level callers/tests; the fetch itself uses
    ``_open_verified_bws`` and executes the held descriptor, not this string.
    """
    opened = _open_verified_bws()
    if opened is None:
        return None
    fd, real = opened
    os.close(fd)
    return real


# bws's --server-url branch builds Profile::from_url() (state_opt_out: None) and
# inherits state_opt_out only from a profile literally named "default"; the
# --profile argument is not consulted there.
_BWS_PROFILE_NAME = "default"
_BWS_PROFILE_CAP = 65536


def _same_bws_endpoint(left: str, right: str) -> bool:
    """Compare two endpoints by scheme/host/port/path, ignoring a trailing /."""
    try:
        a = urllib.parse.urlsplit(left.strip())
        b = urllib.parse.urlsplit(right.strip())
        a_port = a.port
        b_port = b.port
    except ValueError:
        return False
    return ((a.scheme.lower(), (a.hostname or "").lower(), a_port,
             a.path.rstrip("/"))
            == (b.scheme.lower(), (b.hostname or "").lower(), b_port,
                b.path.rstrip("/")))


def _display_bws_endpoint(url: str) -> str:
    """Log-safe endpoint: scheme://host[:port]/path, never query or fragment."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = parts.port
    except ValueError:
        return "<invalid endpoint>"
    netloc = host + (f":{port}" if port is not None else "")
    return f"{parts.scheme}://{netloc}{parts.path}"


def _bws_config_path() -> str | None:
    """The local bws profile bws itself would read without our override."""
    override = os.environ.get("BWS_CONFIG_FILE", "").strip()
    if override:
        return _expand_home(override)
    home = _home_dir()
    if not home:
        return None
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = _expand_home(xdg) if xdg and os.path.isabs(_expand_home(xdg)) \
        else os.path.join(home, ".config")
    return os.path.join(base, "bws", "config")


def _read_bws_profiles(path: str) -> dict[str, dict[str, str]]:
    """Flat ``[profiles.<name>]`` scalars from a bws config file.

    Only the endpoint keys matter here; the file is never executed and our
    child never reads it (a private config is passed with ``--config-file``).
    """
    try:
        if os.path.islink(path):
            return {}
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _BWS_PROFILE_CAP:
            return {}
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read(_BWS_PROFILE_CAP + 1)
    except OSError:
        return {}
    if len(text) > _BWS_PROFILE_CAP:
        return {}
    profiles: dict[str, dict[str, str]] = {}
    current: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[profiles.") and stripped.endswith("]"):
            current = stripped[len("[profiles."):-1].strip().strip("\"'")
            profiles[current] = {}
            continue
        if stripped.startswith("["):
            current = None
            continue
        if current is not None and "=" in stripped:
            key, _, value = stripped.partition("=")
            value = value.strip()
            if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                value = value[1:-1]
            profiles[current][key.strip()] = value
    return profiles


def _bws_local_profile_mismatch(server_url: str) -> str | None:
    """Describe a local bws profile endpoint that disagrees with *server_url*.

    The child gets ``--server-url`` plus a private ``--config-file``, so bws
    never reads the local profile on this invocation: that is what makes the
    endpoint effective.  This check is only a fail-closed signal against two
    sources of truth; it compares ``server_base`` when present (bws's
    ``Profile::api_url()`` would prefer a separate ``server_api``, which is
    compared only when no base is set).
    """
    path = _bws_config_path()
    if not path or not os.path.exists(path):
        return None
    profiles = _read_bws_profiles(path)
    active = os.environ.get("BWS_PROFILE", "").strip()
    names = [active] if active else list(profiles)
    for name in names:
        values = profiles.get(name)
        if values is None:
            continue
        base = (values.get("server_base") or "").strip()
        if base:
            if not _same_bws_endpoint(base, server_url):
                return f"profile {name!r} server_base is {_display_bws_endpoint(base)!r}"
            continue
        for key in ("server_api", "server_identity"):
            value = (values.get(key) or "").strip()
            if value and not _same_bws_endpoint(value, server_url):
                return f"profile {name!r} {key} is {_display_bws_endpoint(value)!r}"
    return None


def _bws_state_opt_out_line() -> str:
    """Belt-and-braces only: HOME/XDG_STATE_HOME isolation is the mechanism."""
    return 'state_opt_out = "true"\n'


def _bws_profile_config_text(server_url: str) -> str:
    """Private config for exactly one bws invocation."""
    return (f"[profiles.{_BWS_PROFILE_NAME}]\n"
            + _bws_state_opt_out_line()
            + f'server_base = "{server_url}"\n')


def _write_bws_config(directory: str, server_url: str) -> str:
    """Write the private config 0600 with O_EXCL/O_NOFOLLOW; never reuse a file."""
    path = os.path.join(directory, "config")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                 | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, _bws_profile_config_text(server_url).encode("utf-8"))
    finally:
        os.close(fd)
    return path


# A run directory is pruned only after this long with no lock held. A fetch
# takes seconds, so an hour is not about normal completion: it leaves a crashed
# run alone long enough to be inspected, tolerates clock skew, and covers the
# short window after mkdtemp before the run lock is in place. It is a lower
# bound, never "delete whatever we did not create this instant".
_BWS_PRUNE_AFTER_SECONDS = 3600.0

# One parent for this plugin per user, directly under $TMPDIR. Every run
# directory lives below it, so cleanup never has to scan (or guess about) the
# shared temp root.
_BWS_PRIVATE_ROOT_NAME = f"meviusisback.ai-subs-{os.getuid()}"


def _bws_private_root() -> tuple[str, int] | None:
    """Return ``(path, fd)`` for the verified private 0700 temp parent.

    ``os.mkdir`` is the exclusive creation primitive on POSIX: it fails with
    ``EEXIST`` instead of adopting whatever is already there, which is the
    O_EXCL semantics we need.  An existing entry is accepted only after an
    ``lstat`` proves it is a directory (not a symlink) owned by the invoking
    user with mode exactly 0700.  The path is then opened
    ``O_DIRECTORY|O_NOFOLLOW`` and re-proved by ``fstat`` against the ``lstat``
    identity (device and inode, plus owner and mode), so callers create run
    directories relative to that descriptor instead of re-resolving the name.
    Anything else is refused; ``None`` means the caller must not use or scan
    the shared temp directory instead.

    Accepted limits (deliberate, do not "fix" without a design change):

    * The parent name is predictable, so a same-uid process can pre-create this
      exact path.  That is the same user's boundary, not a privilege crossing:
      such a process can already place or remove its own files there, and only
      user-owned directories inside this parent are pruned.  A random suffix
      recorded in a pointer file would add no user boundary.
    * A live process that leaks its lock fd pins its own run directory
      indefinitely.  That is one bounded directory per leaked process, and a
      deliberate trade: a pruner that ignored a held lock could delete the
      state of a run that is still executing.
    """
    path = os.path.join(tempfile.gettempdir(), _BWS_PRIVATE_ROOT_NAME)
    uid = os.getuid()
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        print(f"hermes-usage: private temp directory {path} is not usable: "
              f"{exc}", file=sys.stderr)
        return None
    try:
        st = os.lstat(path)
    except OSError as exc:
        print(f"hermes-usage: private temp directory {path} is not usable: "
              f"{exc}", file=sys.stderr)
        return None
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != uid
            or stat.S_IMODE(st.st_mode) != 0o700):
        print(f"hermes-usage: private temp directory {path} is not usable: "
              f"expected a 0700 directory owned by uid {uid}",
              file=sys.stderr)
        return None
    try:
        root_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY
                          | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        print(f"hermes-usage: private temp directory {path} is not usable: "
              f"{exc}", file=sys.stderr)
        return None
    try:
        opened = os.fstat(root_fd)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.close(root_fd)
        print(f"hermes-usage: private temp directory {path} is not usable: "
              f"{exc}", file=sys.stderr)
        return None
    if ((opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino)
            or not stat.S_ISDIR(opened.st_mode)
            or opened.st_uid != uid
            or stat.S_IMODE(opened.st_mode) != 0o700):
        with contextlib.suppress(OSError):
            os.close(root_fd)
        print(f"hermes-usage: private temp directory {path} is not usable: "
              f"it changed after verification", file=sys.stderr)
        return None
    return path, root_fd


def _bws_make_run_dir(root: str, root_fd: int) -> tuple[str, int] | None:
    """Create one run directory under *root* and hold its live-run lock.

    The name is random and created with ``os.mkdir(..., dir_fd=root_fd)``:
    creation is relative to the verified parent descriptor, so renaming the
    parent path after verification cannot redirect the new directory.  The
    returned descriptor holds an exclusive ``flock`` on ``.lock`` for the
    lifetime of the run.  The pruner takes the same lock non-blocking: a
    SIGKILLed run releases it automatically, while a live run stays protected.
    """
    name = f"run-{os.urandom(16).hex()}"
    path = os.path.join(root, name)
    lock_fd: int | None = None
    try:
        os.mkdir(name, 0o700, dir_fd=root_fd)
        os.chmod(name, 0o700, dir_fd=root_fd)
        run_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY
                         | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root_fd)
        try:
            lock_fd = os.open(".lock",
                              os.O_WRONLY | os.O_CREAT | os.O_EXCL
                              | os.O_CLOEXEC | os.O_NOFOLLOW,
                              0o600, dir_fd=run_fd)
        finally:
            with contextlib.suppress(OSError):
                os.close(run_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        print(f"hermes-usage: cannot create a private run directory under "
              f"{root}: {exc}", file=sys.stderr)
        if lock_fd is not None:
            with contextlib.suppress(OSError):
                os.close(lock_fd)
        with contextlib.suppress(OSError):
            shutil.rmtree(name, dir_fd=root_fd, ignore_errors=True)
        return None
    return path, lock_fd


def _bws_run_is_locked(path: str) -> bool:
    """True when a live run holds *path*'s lock, or it cannot be checked.

    The lock file is opened with ``O_NOFOLLOW``: a symlink planted in the run
    directory is not followed.  An unreadable lock is treated as live so an
    uncertain directory is left alone rather than removed.
    """
    lock_path = os.path.join(path, ".lock")
    try:
        fd = os.open(lock_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return True
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
    finally:
        os.close(fd)


def _fetch_bws_secrets(fd: int, token: str, project: str,
                       server_url: str) -> list | None:
    """Run exactly one ``bws secret list`` from the held descriptor and return it.

    ``fd`` is the verified helper returned by ``_open_verified_bws``; argv[0] is
    ``/proc/self/fd/<fd>`` and the descriptor is passed with ``pass_fds``, so the
    object that runs is the one that was fstat'ed, not a path that could be
    renamed.  The fd is closed here after the child exits.

    One invocation, one explicit endpoint (``--server-url``), and one private
    config file.  bws's ``--server-url`` branch takes ``state_opt_out`` only
    from a profile literally named ``default``, which is why the private config
    uses that name.  ``HOME``/``XDG_CONFIG_HOME``/``XDG_STATE_HOME`` are pointed
    at a run directory inside the plugin's private temp parent: that isolation is
    what keeps session state out of the user's profile; the config flag is
    belt-and-braces.  The run holds an exclusive lock so cleanup can tell a live
    run from one killed before it could remove itself.  The token travels only in
    the child environment, so the child (and anything it spawns) receives it; it
    is never placed in argv or on stdin.  Returns the decoded list or ``None`` on
    any failure.
    """
    tmpdir: str | None = None
    lock_fd: int | None = None
    root_fd: int | None = None
    try:
        root_info = _bws_private_root()
        if root_info is None:
            print("hermes-usage: bitwarden fetch failed: no private temp "
                  "directory", file=sys.stderr)
            return None
        root, root_fd = root_info
        try:
            opened = _bws_make_run_dir(root, root_fd)
        finally:
            with contextlib.suppress(OSError):
                os.close(root_fd)
            root_fd = None
        if opened is None:
            print("hermes-usage: bitwarden fetch failed: no private run "
                  "directory", file=sys.stderr)
            return None
        tmpdir, lock_fd = opened
        config_path = _write_bws_config(tmpdir, server_url)
        child_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": tmpdir,
            "XDG_CONFIG_HOME": os.path.join(tmpdir, ".config"),
            "XDG_STATE_HOME": os.path.join(tmpdir, ".local", "state"),
            "BWS_CONFIG_FILE": config_path,
            "BWS_PROFILE": _BWS_PROFILE_NAME,
            "BWS_ACCESS_TOKEN": token,
        }
        try:
            proc = subprocess.Popen(
                [f"/proc/self/fd/{fd}", "--config-file", config_path,
                 "--profile", _BWS_PROFILE_NAME,
                 "--server-url", server_url,
                 "secret", "list", "--output", "json", "--", project],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=child_env, pass_fds=(fd,))
        except OSError as exc:
            print(f"hermes-usage: bitwarden fetch failed: {exc}", file=sys.stderr)
            return None
        # Bounded on BOTH axes: a byte cap (capture_output would buffer whatever
        # the endpoint streams) and a wall-clock deadline (a hung child would stall
        # the whole widget refresh). Either breach degrades to "no key".
        deadline = time.monotonic() + 25.0
        chunks: list[bytes] = []
        total = 0
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("bws timed out")
                ready, _, _ = select.select([proc.stdout], [], [], min(remaining, 1.0))
                if not ready:
                    continue
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_CREDENTIAL_BYTES:
                    raise ValueError("bws output exceeds cap")
                chunks.append(chunk)
        except (OSError, ValueError, TimeoutError) as exc:
            proc.kill()
            with contextlib.suppress(OSError):
                proc.wait(timeout=5)
            with contextlib.suppress(OSError):
                proc.stdout.close()
            print(f"hermes-usage: bitwarden fetch failed: {exc}", file=sys.stderr)
            return None
        with contextlib.suppress(OSError):
            proc.stdout.close()
        try:
            returncode = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            # bws produced its output and then lingered: kill and degrade. Without
            # this the exception escapes main() and the WHOLE fetch dies with a
            # traceback (no document for the panel), leaving the child running.
            proc.kill()
            with contextlib.suppress(OSError):
                proc.wait(timeout=5)
            print("hermes-usage: bws did not exit after output — killed",
                  file=sys.stderr)
            return None
        if returncode != 0:
            print("hermes-usage: bws exited non-zero", file=sys.stderr)
            return None
        try:
            secrets = json.loads(b"".join(chunks).decode("utf-8"))
        except (ValueError, UnicodeDecodeError, TypeError):
            print("hermes-usage: bws returned non-JSON output", file=sys.stderr)
            return None
        return secrets if isinstance(secrets, list) else None
    finally:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)
        if lock_fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(lock_fd)
        with contextlib.suppress(OSError):
            os.close(fd)


def _prune_stale_bws_dirs(now: float | None = None,
                          max_age: float = _BWS_PRUNE_AFTER_SECONDS) -> int:
    """Remove inactive run dirs inside this plugin's private temp parent.

    Nothing in the shared temp root is ever considered: there is no prefix
    heuristic and no scan outside ``_bws_private_root()``.  If that parent
    cannot be created and verified, the cleanup is refused (one message on
    stderr) rather than falling back to the shared root.  Inside the parent a
    candidate must be a directory owned by the invoking user, older than
    *max_age*, and not holding a live run lock.  Symlinks are never followed,
    and ``shutil.rmtree`` removes a planted link itself without touching its
    target.
    """
    root_info = _bws_private_root()
    if root_info is None:
        print("hermes-usage: refusing stale temp cleanup — the shared temp "
              "directory is not scanned", file=sys.stderr)
        return 0
    root, root_fd = root_info
    uid = os.getuid()
    current = time.time() if now is None else now
    removed = 0
    try:
        try:
            entries = list(os.scandir(root))
        except OSError as exc:
            print(f"hermes-usage: refusing stale temp cleanup: cannot list "
                  f"{root}: {exc}", file=sys.stderr)
            return 0
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
                    continue
                if current - st.st_mtime < max_age:
                    continue
                if _bws_run_is_locked(entry.path):
                    continue
                shutil.rmtree(entry.path, ignore_errors=True)
                removed += 1
            except OSError:
                continue
        return removed
    finally:
        with contextlib.suppress(OSError):
            os.close(root_fd)


def load_bitwarden_provider_keys(env_dir: str, wanted: set[str]) -> bool:
    """Fill in *wanted* keys the ``.env`` did not supply, from Bitwarden.

    Hermes keeps provider keys in Secrets Manager and leaves only the
    bootstrap token (``BWS_ACCESS_TOKEN``) in the ``.env``, so a widget that
    reads only that file now sees every API-key provider as ``no-key``.  This
    repeats the fetch Hermes itself performs at startup (``bws secret list
    <project>``), restricted to the names this script actually asks for and
    never overriding a value the ``.env`` already provided.  Every failure
    path prints one line to stderr and leaves the provider list untouched: a
    user with Bitwarden disabled pays no network cost and sees the same
    ``no-key`` behaviour as before.

    The vault token is handed only to a helper descriptor opened and verified by
    ``_open_verified_bws`` (and executed through that descriptor); the endpoint
    is always the validated one passed explicitly to that one invocation.  The
    private HOME/XDG state isolation, not the config flag alone, keeps bws
    session state out of the user's profile.
    """
    missing = {name for name in wanted if name and _read_key(name) is None}
    if not missing:
        return True
    cfg = _read_bitwarden_config(os.path.join(env_dir, "config.yaml"))
    if str(cfg.get("enabled", "")).lower() not in {"true", "yes", "1"}:
        return False
    # access_token_env may only name a Bitwarden-shaped token variable: an
    # arbitrary name would let config decide WHICH of the user's credentials
    # the child carries (e.g. GITHUB_TOKEN), so anything else falls back to
    # the canonical name.
    token_env = (cfg.get("access_token_env") or "BWS_ACCESS_TOKEN").strip()
    if "bws" not in token_env.lower() or not _ENV_NAME_RE.match(token_env):
        print("hermes-usage: secrets.bitwarden.access_token_env must name a "
              "Bitwarden token variable — using BWS_ACCESS_TOKEN",
              file=sys.stderr)
        token_env = "BWS_ACCESS_TOKEN"
    token = _read_key(token_env) or ""
    project = (cfg.get("project_id") or "").strip()
    if not token or not project:
        return False
    if not _UUID_RE.match(project):
        # Also forecloses a leading-dash value reaching bws as a CLI flag.
        print("hermes-usage: secrets.bitwarden.project_id is not a UUID — "
              "ignoring the vault", file=sys.stderr)
        return False
    server_url = (cfg.get("server_url") or "").strip()
    if not server_url:
        # Fail closed (README promises this): an unset endpoint must never
        # silently default to the US cloud and present the bootstrap token
        # there. An EU or self-hosted user sees no-key until they pin it.
        print("hermes-usage: secrets.bitwarden.server_url is not set — "
              "refusing the vault", file=sys.stderr)
        return False
    if not _valid_bitwarden_url(server_url):
        # Fail closed: an unchecked endpoint would receive the token. No
        # fallback to the default once the user explicitly configured one.
        print("hermes-usage: secrets.bitwarden.server_url must be an https URL "
              "without credentials, query, fragment or an invalid port — "
              "refusing the vault", file=sys.stderr)
        return False
    mismatch = _bws_local_profile_mismatch(server_url)
    if mismatch:
        # bws reads a local profile unless told otherwise; our child is told
        # otherwise, but two different endpoints still mean fail closed.
        print(f"hermes-usage: local bws {mismatch} but this fetch pins "
              f"{_display_bws_endpoint(server_url)!r} — refusing the vault",
              file=sys.stderr)
        return False
    opened = _open_verified_bws()
    if opened is None:
        print("hermes-usage: bws binary not found or refused: it must be a "
              "single-link regular executable owned by you or root, not "
              "group/other-writable, inside the trusted tools tree — provider "
              "keys stay missing", file=sys.stderr)
        return False
    fd, _ = opened
    secrets = None
    try:
        secrets = _fetch_bws_secrets(fd, token, project, server_url)
    except OSError as exc:
        with contextlib.suppress(OSError):
            os.close(fd)
        print(f"hermes-usage: bitwarden fetch failed: {exc}", file=sys.stderr)
    if secrets is None:
        return False
    applied = 0
    for entry in secrets if isinstance(secrets, list) else []:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key", "")).strip()
        value = entry.get("value")
        if key not in missing or key in _ENV_DENYLIST or not _ENV_NAME_RE.match(key):
            continue
        if not isinstance(value, str) or not value.strip():
            continue
        # Strip, unlike Hermes' own apply: a secret pasted with a trailing
        # newline survives header auth but breaks endpoints built into a URL.
        clean = value.strip()
        if "\x00" in clean:
            # load_hermes_dotenv skips NUL values the same way; one bad
            # secret must not kill the whole fetch.
            continue
        _LOADED_KEYS[key] = clean
        applied += 1
    if applied:
        print(f"hermes-usage: resolved {applied} provider key(s) from Bitwarden",
              file=sys.stderr)
    return bool(applied)


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch Hermes provider usage/balance as JSON.")
    parser.add_argument("--env", default=_expand_home("~/.hermes/.env"),
                        help="Path to the Hermes profile .env file with provider API "
                             "keys. Must live inside the Hermes profile directory "
                             "($HERMES_HOME — when it is inside your home — or "
                             "~/.hermes), or it is refused.")
    parser.add_argument("--no-holidays", action="store_true",
                        help="Skip the Nager.Date Chinese-holiday fetch (pricing "
                             "clock disabled in the panel): emit empty holiday "
                             "lists with no network call.")
    args = parser.parse_args()

    # A SIGKILLed previous refresh can leave its private bws temp dir behind.
    _prune_stale_bws_dirs()
    load_hermes_dotenv(args.env)
    # Provider keys may live in Bitwarden Secrets Manager instead of the .env
    # file (Hermes itself fetches them from there at startup).  No-op for
    # users without the vault configured.
    wanted = {name for spec in PROVIDER_SPECS for name in spec.get("key_envs", [])}
    load_bitwarden_provider_keys(
        os.path.dirname(os.path.abspath(_expand_home(args.env))), wanted)

    def run(spec):
        rec = {
            "id": spec["id"],
            "name": spec["name"],
            "display": spec["display"],
            "logo": spec.get("logo", ""),
        }
        if spec.get("local"):
            # Collector-backed provider: no API key, data comes from the
            # Omarchy agent usage records on this machine.
            try:
                data = spec["fetch"]()
            except Exception as exc:  # noqa: BLE001 - surfaced to the UI as text
                rec["error"] = _scrub_error(_transport_error(exc))
                rec["configured"] = False
                return rec
            rec["configured"] = "error" not in data
            if "error" in data:
                rec["error"] = data["error"]
            else:
                rec.update(data)
            return rec

        # Tier 2 — OAuth-backed providers: read-use-discard, never cached
        if spec.get("oauth"):
            token = spec["token_reader"]()
            if not token:
                rec["configured"] = False
                rec["error"] = "no-token"
                return rec
            try:
                rec.update(spec["fetch"](token))
            except Exception as exc:  # noqa: BLE001
                rec["error"] = _scrub_error(_transport_error(exc))
            finally:
                token = None  # noqa: F841 — read-use-discard
                gc.collect()
            rec["configured"] = "error" not in rec
            return rec

        # Tier 1 — Scoped API keys: env var → native config file fallback
        key = next((_read_key(e) for e in spec["key_envs"] if _read_key(e)), None)

        # Native TOML fallback (DeepSeek, Kimi)
        if not key and spec.get("native_toml"):
            ntl = spec["native_toml"]
            key = _read_toml_key(ntl["file"], ntl["path"])

        rec["configured"] = key is not None
        if not key:
            rec["error"] = "no-key"
            return rec
        try:
            rec.update(spec["fetch"](key))
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI as text
            rec["error"] = _scrub_error(_transport_error(exc))
        return rec

    results = {}
    with ThreadPoolExecutor(max_workers=len(PROVIDER_SPECS)) as pool:
        futures = {pool.submit(run, spec): spec for spec in PROVIDER_SPECS}
        for fut in as_completed(futures):
            rec = fut.result()
            results[rec["id"]] = rec

    providers = [results[spec["id"]] for spec in PROVIDER_SPECS]
    if args.no_holidays:
        holiday_days, holiday_years = [], []
    else:
        holiday_days, holiday_years = _load_cn_holidays()
    document = {"providers": providers, "generatedAt": int(time.time()),
                "cnHolidays": holiday_days, "cnHolidaysYears": holiday_years}
    # Every provider guards its own numbers (see _finite); this pass proves the
    # invariant before the payload leaves the process, and allow_nan=False
    # turns any future miss into a loud local failure here instead of a
    # document the panel's JSON.parse rejects wholesale.
    document = _scrub_nonfinite(document)
    try:
        payload = json.dumps(document, ensure_ascii=False, allow_nan=False)
    except ValueError:
        payload = json.dumps(
            {"providers": [], "generatedAt": int(time.time()),
             "cnHolidays": [], "cnHolidaysYears": [],
             "error": "invalid-payload"},
            ensure_ascii=False,
        )
    print(payload)


if __name__ == "__main__":
    main()

"""Mandatory SSH host-key verification for Ananta.

Every connection validates the server's host key against ~/.ssh/known_hosts:

- Known key that matches          -> connect normally
- Missing entry                   -> TOFU: trust, append to known_hosts,
                                     and surface in the post-session report
- Entry present but key differs   -> hard failure; batch dispatch is aborted

The decision logic lives in :class:`HostKeyPolicy`, wired into asyncssh via a
custom ``SSHClient.validate_host_public_key`` hook (see ``make_client_factory``).
"""

import base64
import contextlib
import functools
import hashlib
import hmac
import os
import stat
import sys
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import asyncssh
from asyncssh.public_key import get_public_key_algs

from .output import sanitize_control_chars

if sys.platform != "win32":
    import fcntl
else:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

DEFAULT_KNOWN_HOSTS_PATH = Path("~/.ssh/known_hosts").expanduser()

# @revoked entries are enforced; other marker lines (e.g. @cert-authority)
# are preserved untouched without being trusted.
_MARKERS = ("@",)
# Legacy SHA-1 / 1024-bit signature algorithms disallowed during negotiation.
_DISALLOWED_SIG_ALGS = frozenset({"ssh-rsa", "ssh-dss"})

# Software-fast signature algorithm priority order (Ed25519 -> ECDSA -> RSA-SHA2).
# Placing ssh-ed25519 first avoids expensive 3072-bit RSA signing on CPUs without
# crypto accelerators, and keeping rsa-sha2-256 ahead of rsa-sha2-512 avoids
# 64-bit SHA-512 emulation overhead on 32-bit targets.
PREFERRED_SIG_ALGS: tuple[str, ...] = (
    "ssh-ed25519",
    "sk-ssh-ed25519@openssh.com",
    "ecdsa-sha2-nistp256",
    "sk-ecdsa-sha2-nistp256@openssh.com",
    "ssh-ed448",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "rsa-sha2-256",
    "rsa-sha2-512",
)
_SIG_ALG_PRIORITY: dict[str, int] = {
    alg: idx for idx, alg in enumerate(PREFERRED_SIG_ALGS)
}


def _sig_alg_sort_key(alg: str) -> int:
    """Return priority rank for sorting signature algorithms."""
    return _SIG_ALG_PRIORITY.get(alg, len(_SIG_ALG_PRIORITY))


def get_preferred_sig_algs() -> list[str]:
    """Return preferred signature algorithms supported by the active asyncssh runtime."""
    supported = {raw.decode("ascii") for raw in get_public_key_algs()}
    return [alg for alg in PREFERRED_SIG_ALGS if alg in supported]


def _host_entry_name(host: str, port: int) -> str:
    """Return the known_hosts-style entry name for host:port."""
    return f"[{host}]:{port}" if port != 22 else host


class HostKeyChangedError(ConnectionError):
    """Raised when a server's host key differs from the recorded one."""


@functools.lru_cache(maxsize=4096)
def _parse_hashed_name(line_name: str) -> tuple[bytes, bytes] | None:
    parts = line_name.split("|")
    if len(parts) < 4:
        return None
    try:
        salt = base64.b64decode(parts[2])
        expected = base64.b64decode(parts[3])
        return salt, expected
    except (IndexError, ValueError):
        return None


def _hashed_match(line_name: str, hostname: str) -> bool:
    """Check whether a hashed known_hosts entry (|1|salt|hash) matches."""
    parsed = _parse_hashed_name(line_name)
    if parsed is None:
        return False
    salt, expected = parsed
    digest = hmac.new(salt, hostname.encode(), hashlib.sha1).digest()
    return hmac.compare_digest(digest, expected)


def _hash_hostname(hostname: str) -> str:
    """Return an OpenSSH |1|salt|hash known_hosts entry name."""
    salt = os.urandom(20)
    digest = hmac.new(salt, hostname.encode("utf-8"), hashlib.sha1).digest()
    b64_salt = base64.b64encode(salt).decode("ascii")
    b64_digest = base64.b64encode(digest).decode("ascii")
    return f"|1|{b64_salt}|{b64_digest}"


def _open_private_file(path: str, flags: int) -> int:
    """File opener ensuring newly created known_hosts files use mode 0o600."""
    return os.open(path, flags, 0o600)


@contextlib.contextmanager
def _known_hosts_lock(target: Path) -> Iterator[None]:
    """Acquire an advisory POSIX lock around known_hosts mutations."""
    if fcntl is None or str(target) == os.devnull:
        yield
        return
    lock_path = target.parent / f".{target.name}.lock"
    fd: int | None = None
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            fd = None
    try:
        yield
    finally:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


@functools.lru_cache(maxsize=4096)
def _equivalent_entry_names(entry: str) -> frozenset[str]:
    """Return the set of equivalent known_hosts entry names for an entry."""
    if entry.endswith("]:22"):
        bare = entry[1:-4]
        return frozenset({entry, bare, f"[{bare}]"})
    elif entry.startswith("[") and entry.endswith("]"):
        bare = entry[1:-1]
        return frozenset({entry, bare, f"[{bare}]:22"})
    elif not entry.startswith("["):
        return frozenset({entry, f"[{entry}]:22", f"[{entry}]"})
    return frozenset({entry})


@dataclass
class MismatchRecord:
    """Details about a host whose key differs from the recorded one."""

    entry: str
    old_fingerprint: str
    new_fingerprint: str
    new_blob: str  # OpenSSH-format key, kept for --override-mismatched-keys
    old_blob: str = (
        ""  # Recorded key that was replaced (for type-scoped override)
    )
    revoked: bool = False


class HostKeyPolicy:
    """Session-wide host-key state shared by all concurrent connections."""

    def __init__(
        self,
        known_hosts_path: os.PathLike | str | None = None,
    ):
        self.path = (
            Path(known_hosts_path)
            if known_hosts_path
            else DEFAULT_KNOWN_HOSTS_PATH
        )

        # Maps entry name -> list of OpenSSH-format public key blobs.
        # A single host may record several key types (ed25519, rsa, ...),
        # so we keep every recorded blob instead of only the first one.
        self._entries: dict[str, list[str]] = {}
        # Original file lines kept so overrides can rewrite surgically.
        self._file_lines: list[str] = []
        self._line_index: list[list[str]] = []  # names covered by each line
        self._hashed_index: list[tuple[str, str]] = (
            []
        )  # (hashed_name, first_name)
        self._revoked_blobs: set[str] = set()

        self._lock = threading.Lock()
        self._added: list[tuple[str, str]] = []  # (entry, fingerprint)
        self._mismatches: list[MismatchRecord] = []
        self._load_failed = False

        self._load_known_hosts()

    # --- loading ---------------------------------------------------------

    def _load_known_hosts(self) -> None:
        try:
            raw_bytes_lines = self.path.read_bytes().splitlines()
        except FileNotFoundError:
            return
        except OSError:
            self._load_failed = True
            return  # Unreadable file: fail closed, do not trust new keys.

        for raw_bytes in raw_bytes_lines:
            # Decode per line with surrogateescape so a single non-UTF-8 byte
            # (e.g. in a comment) never aborts loading or corrupts rewrites.
            raw = raw_bytes.decode("utf-8", errors="surrogateescape")
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                self._file_lines.append(raw)
                self._line_index.append([])
                continue
            fields = stripped.split()
            if fields[0] == "@revoked" and len(fields) >= 4:
                self._revoked_blobs.add(f"{fields[2]} {fields[3]}")
                self._file_lines.append(raw)
                self._line_index.append([])
                continue
            if len(fields) < 3 or fields[0].startswith(_MARKERS):
                self._file_lines.append(raw)
                self._line_index.append([])
                continue
            names = fields[0].split(",")
            blob = f"{fields[1]} {fields[2]}"
            self._file_lines.append(raw)
            self._line_index.append(names)
            for name in names:
                self._entries.setdefault(name, [])
                if blob not in self._entries[name]:
                    self._entries[name].append(blob)
                if name.startswith("|1|"):
                    self._hashed_index.append((name, names[0]))

    # --- lookup & decisions ----------------------------------------------

    def _find_recorded_blobs(self, entry: str, hostname: str) -> list[str]:
        """Look up all recorded keys for an entry, honoring hashed names.

        Returns every blob recorded for the host (across all key types),
        de-duplicated while preserving first-seen order.
        """
        del hostname  # Hashed matches use entry aliases only, never bare host.
        aliases = _equivalent_entry_names(entry)
        found: list[str] = []
        for alias in sorted(aliases):
            for blob in self._entries.get(alias, []):
                if blob not in found:
                    found.append(blob)
        hashed_matched = False
        for name, first_name in self._hashed_index:
            if any(_hashed_match(name, a) for a in aliases):
                hashed_matched = True
                for blob in self._entries.get(first_name, []):
                    if blob not in found:
                        found.append(blob)
        if hashed_matched:
            # Cache positive match to avoid repeated linear scans.
            # Cache entry only: caching bare hostname here would leak
            # a port-specific key into port-22 lookups and vice versa.
            self._entries.setdefault(entry, [])
            for blob in found:
                if blob not in self._entries[entry]:
                    self._entries[entry].append(blob)
        return found

    def _find_recorded_blob(
        self, entry: str, hostname: str, key=None, key_type=None
    ) -> str | None:
        """Backwards-compatible single-blob lookup.

        When ``key``/``key_type`` is given, prefer a recorded blob of the
        same key type. Otherwise return the first recorded blob (legacy
        behaviour).
        """
        blobs = self._find_recorded_blobs(entry, hostname)
        if not blobs:
            return None
        if key is not None:
            try:
                key_type = self._blob(key).split(maxsplit=1)[0]
            except Exception:
                pass
        if key_type is not None:
            same_type = [b for b in blobs if b.split(maxsplit=1)[0] == key_type]
            if same_type:
                return same_type[0]
        return blobs[0]

    @staticmethod
    def _blob(key: asyncssh.SSHKey) -> str:
        return key.export_public_key("openssh").decode().strip()

    def validate_key(
        self, entry: str, hostname: str, key: asyncssh.SSHKey
    ) -> bool:
        """Decide whether the presented key may be trusted for this host.

        Synchronous by contract (called from the asyncssh client hook).
        """
        presented = self._blob(key)
        presented_type = presented.split(maxsplit=1)[0]
        with self._lock:
            if presented in self._revoked_blobs:
                existing = next(
                    (m for m in self._mismatches if m.entry == entry), None
                )
                if existing is None:
                    self._mismatches.append(
                        MismatchRecord(
                            entry=entry,
                            old_fingerprint="(revoked key)",
                            new_fingerprint=key.get_fingerprint(),
                            new_blob=presented,
                            revoked=True,
                        )
                    )
                else:
                    existing.old_fingerprint = "(revoked key)"
                    existing.new_fingerprint = key.get_fingerprint()
                    existing.new_blob = presented
                    existing.old_blob = ""
                    existing.revoked = True
                return False
            recorded_blobs = self._find_recorded_blobs(entry, hostname)
            same_type = [
                b
                for b in recorded_blobs
                if b.split(maxsplit=1)[0] == presented_type
            ]
            if same_type:
                if presented in same_type:
                    return True
                # Recorded key of this type exists but differs: mismatch.
                recorded = same_type[0]
                existing = next(
                    (m for m in self._mismatches if m.entry == entry), None
                )
                if existing is None:
                    self._mismatches.append(
                        MismatchRecord(
                            entry=entry,
                            old_fingerprint=self._fp_of_blob(recorded),
                            new_fingerprint=key.get_fingerprint(),
                            new_blob=presented,
                            old_blob=recorded,
                        )
                    )
                else:
                    existing.old_fingerprint = self._fp_of_blob(recorded)
                    existing.new_fingerprint = key.get_fingerprint()
                    existing.new_blob = presented
                    existing.old_blob = recorded
                return False
            if recorded_blobs:
                # Keys are recorded for this host but none of the presented
                # kind: refuse instead of trusting on first use to avoid a
                # key-type downgrade.
                existing = next(
                    (m for m in self._mismatches if m.entry == entry), None
                )
                if existing is None:
                    self._mismatches.append(
                        MismatchRecord(
                            entry=entry,
                            old_fingerprint="(new key type)",
                            new_fingerprint=key.get_fingerprint(),
                            new_blob=presented,
                            old_blob="",
                        )
                    )
                else:
                    existing.old_fingerprint = "(new key type)"
                    existing.new_fingerprint = key.get_fingerprint()
                    existing.new_blob = presented
                    existing.old_blob = ""
                return False
            if self._load_failed:
                # Fail closed: unreadable file must not trust new keys.
                if not any(m.entry == entry for m in self._mismatches):
                    self._mismatches.append(
                        MismatchRecord(
                            entry=entry,
                            old_fingerprint="(unreadable)",
                            new_fingerprint=key.get_fingerprint(),
                            new_blob=presented,
                        )
                    )
                return False
            # Unknown host: TOFU. Persist and report later.
            self._trust_new_key(entry, key, presented)
            return True

    def _trust_new_key(
        self, entry: str, key: asyncssh.SSHKey, blob: str
    ) -> None:
        self._entries.setdefault(entry, [])
        if blob not in self._entries[entry]:
            self._entries[entry].append(blob)
        new_line = f"{entry} {blob}"
        persisted = self._append_to_file(new_line)
        self._file_lines.append(new_line)
        self._line_index.append([entry])
        if persisted:
            self._added.append((entry, key.get_fingerprint()))

    def _resolve_target_path(self) -> Path:
        """Resolve symlink targets so atomic rewrites preserve symlinks."""
        if self.path.is_symlink():
            return self.path.resolve()
        return self.path

    @staticmethod
    def _ensure_parent_dir(target: Path) -> None:
        """Create missing parent directory (e.g. ~/.ssh) with mode 0o700."""
        if str(target) == os.devnull:
            return
        parent = target.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if os.name == "posix":
                try:
                    os.chmod(parent, 0o700)
                except OSError:
                    pass

    def _append_to_file(self, line: str) -> bool:
        try:
            target = self._resolve_target_path()
            self._ensure_parent_dir(target)
            with _known_hosts_lock(target):
                with open(
                    target,
                    "a",
                    encoding="utf-8",
                    opener=_open_private_file,
                ) as fh:
                    fh.write(line + "\n")
        except OSError:
            # Trust decision stands for this session even if persistence
            # fails, but do not report the key as added.
            return False
        return True

    # --- override ----------------------------------------------------------

    @property
    def mismatches(self) -> list[MismatchRecord]:
        """Live view of detected mismatches (append via validate_key only)."""
        return self._mismatches

    @property
    def added_keys(self) -> list[tuple[str, str]]:
        """Live view of keys trusted on first use this session."""
        return self._added

    def apply_overrides(self) -> None:
        """Replace mismatched keys, but only lines of the mismatched type."""
        with self._lock:
            remaining_mismatches: list[MismatchRecord] = []
            applied_any = False
            for record in self._mismatches:
                if record.revoked or record.new_blob in self._revoked_blobs:
                    remaining_mismatches.append(record)
                    continue
                applied_any = True
                aliases = _equivalent_entry_names(record.entry)
                mismatched_type = (
                    record.old_blob.split(maxsplit=1)[0]
                    if record.old_blob
                    else record.new_blob.split(maxsplit=1)[0]
                )
                # Drop only blobs of the mismatched key type.
                for a in aliases:
                    if a in self._entries:
                        self._entries[a] = [
                            b
                            for b in self._entries[a]
                            if b.split(maxsplit=1)[0] != mismatched_type
                        ]
                self._entries.setdefault(record.entry, [])
                if record.new_blob not in self._entries[record.entry]:
                    self._entries[record.entry].append(record.new_blob)
                was_hashed = self._remove_entry_from_lines(
                    record.entry, mismatched_type
                )
                written_name = (
                    _hash_hostname(record.entry) if was_hashed else record.entry
                )
                new_line = f"{written_name} {record.new_blob}"
                self._file_lines.append(new_line)
                self._line_index.append([written_name])
                if was_hashed:
                    self._entries.setdefault(written_name, [])
                    if record.new_blob not in self._entries[written_name]:
                        self._entries[written_name].append(record.new_blob)
                    self._hashed_index.append((written_name, written_name))
            self._mismatches[:] = remaining_mismatches
            if applied_any:
                self._rewrite_file()

    def _remove_entry_from_lines(
        self, entry: str, mismatched_type=None
    ) -> bool:
        aliases = _equivalent_entry_names(entry)
        kept_lines: list[str] = []
        kept_index: list[list[str]] = []
        removed_hashed = False
        for line, names in zip(self._file_lines, self._line_index):
            matches_entry = False
            for name in names:
                if name in aliases:
                    matches_entry = True
                    break
                if name.startswith("|1|") and any(
                    _hashed_match(name, a) for a in aliases
                ):
                    matches_entry = True
                    break
            if not matches_entry:
                kept_lines.append(line)
                kept_index.append(names)
                continue
            # Determine this line's key type.
            parts = line.split()
            line_key_type = parts[1] if len(parts) >= 2 else None
            # If a specific type is targeted, leave other types untouched.
            if mismatched_type is not None and line_key_type != mismatched_type:
                kept_lines.append(line)
                kept_index.append(names)
                continue
            remaining: list[str] = []
            for n in names:
                if n in aliases:
                    continue
                if n.startswith("|1|") and any(
                    _hashed_match(n, a) for a in aliases
                ):
                    removed_hashed = True
                    continue
                remaining.append(n)
            if not remaining:
                continue  # Line belonged solely to this entry: drop it.
            fields = line.split(maxsplit=1)
            # Matching lines always carry a key blob (loader only
            # indexes lines with at least three fields).
            line = f"{','.join(remaining)} {fields[1]}"
            names = remaining
            kept_lines.append(line)
            kept_index.append(names)
        self._file_lines = kept_lines
        self._line_index = kept_index
        self._hashed_index = [
            (name, names[0])
            for names in kept_index
            for name in names
            if name.startswith("|1|")
        ]
        return removed_hashed

    def _rewrite_file(self) -> None:
        content = "".join(line + "\n" for line in self._file_lines)
        target = self._resolve_target_path()
        self._ensure_parent_dir(target)
        with _known_hosts_lock(target):
            existing_mode = 0o600
            if os.name == "posix" and target.exists():
                try:
                    existing_mode = stat.S_IMODE(target.stat().st_mode)
                except OSError:
                    existing_mode = 0o600
            fd, tmp_path = tempfile.mkstemp(
                dir=str(target.parent), prefix=".known_hosts."
            )
            try:
                with os.fdopen(
                    fd, "w", encoding="utf-8", errors="surrogateescape"
                ) as fh:
                    fh.write(content)
                if os.name == "posix":
                    os.chmod(tmp_path, existing_mode)
                os.replace(tmp_path, target)
            except OSError:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    @staticmethod
    def _fp_of_blob(blob: str) -> str:
        try:
            key = asyncssh.import_public_key(blob)
        except (asyncssh.KeyImportError, ValueError):
            return "(unreadable)"
        return key.get_fingerprint()

    # --- convenience accessors (multiple names for compatibility) ---------

    def recorded_blobs(self, entry: str, hostname: str) -> list[str]:
        return list(self._find_recorded_blobs(entry, hostname))

    def recorded_keys(self, entry: str, hostname: str) -> list[str]:
        return self.recorded_blobs(entry, hostname)

    def recorded_key_types(self, entry: str, hostname: str) -> list[str]:
        return list(
            dict.fromkeys(
                b.split(maxsplit=1)[0]
                for b in self._find_recorded_blobs(entry, hostname)
            )
        )

    def preferred_host_key_algs(self, entry: str, hostname: str) -> list[str]:
        return self.recorded_key_types(entry, hostname)

    def server_host_key_algs(self, entry: str, hostname: str):
        # asyncssh's server_host_key_algs expects signature algorithms, not
        # just key types. Mirror asyncssh's own known_hosts handling by
        # expanding each recorded key to its sig_algorithms (e.g. an RSA
        # key yields rsa-sha2-256/512) while excluding legacy SHA-1/DSA
        # signature algorithms.
        algs: list[str] = []
        seen: set[str] = set()
        for blob in self._find_recorded_blobs(entry, hostname):
            try:
                key = asyncssh.import_public_key(blob)
                candidates: list[object] = list(key.sig_algorithms)
            except (asyncssh.KeyImportError, ValueError):
                candidates = [blob.split(maxsplit=1)[0]]
            for alg in candidates:
                name = (
                    alg.decode()
                    if isinstance(alg, (bytes, bytearray))
                    else str(alg)
                )
                if name in _DISALLOWED_SIG_ALGS:
                    continue
                if name not in seen:
                    seen.add(name)
                    algs.append(name)
        algs.sort(key=_sig_alg_sort_key)
        return algs if algs else None

    def host_key_algorithms(self, entry: str, hostname: str) -> list[str]:
        return self.recorded_key_types(entry, hostname)

    def known_host_key_types(self, entry: str, hostname: str) -> list[str]:
        return self.recorded_key_types(entry, hostname)


def mismatch_report_lines(mismatches: list[MismatchRecord]) -> list[str]:
    """Shared lines describing detected host-key mismatches."""
    lines = [
        "!! HOST KEY MISMATCH DETECTED - batch aborted, no commands executed."
    ]
    for record in mismatches:
        safe_entry = sanitize_control_chars(record.entry).replace("\n", "")
        lines.append(
            f"  {safe_entry}: recorded {record.old_fingerprint} / "
            f"presented {record.new_fingerprint}"
        )
    return lines


def make_client_factory(policy: HostKeyPolicy, entry: str, hostname: str):
    """Build an asyncssh client_factory bound to a policy and target host."""

    class PolicySSHClient(asyncssh.SSHClient):
        def validate_host_public_key(
            self, host: str, addr: str, port: int, key: asyncssh.SSHKey
        ) -> bool:
            return policy.validate_key(entry, hostname, key)

    return PolicySSHClient

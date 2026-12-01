import asyncio
import codecs
import getpass
import os
import random
from collections.abc import AsyncIterator
from pathlib import Path

import asyncssh
from asyncssh.config import SSHClientConfig, SSHConfig
from asyncssh.kex import get_kex_algs
from asyncssh.mac import get_mac_algs

from ananta.host_keys import (
    HostKeyChangedError,
    HostKeyPolicy,
    _host_entry_name,
    get_preferred_sig_algs,
    make_client_factory,
)
from ananta.output import calculate_remote_width, get_end_marker

from . import LINES, UNSPECIFIED_KEY_PATH

# Software-fast KEX priority order for servers without crypto accelerators:
# hybrid PQ X25519 and pure X25519 first, then NIST P-256/P-384 and DH group14
# SHA-256, avoiding slow P-521, 4096-8192-bit DH groups, and legacy SHA-1 KEX.
PREFERRED_KEX_ALGS: tuple[str, ...] = (
    "mlkem768x25519-sha256",
    "curve25519-sha256",
    "curve25519-sha256@libssh.org",
    "ecdh-sha2-nistp256",
    "mlkem768nistp256-sha256",
    "ecdh-sha2-nistp384",
    "diffie-hellman-group14-sha256",
)
# Prefer 128-bit Encrypt-then-MAC UMAC (when libnettle is present) ahead of
# SHA-2 EtM and MtE MACs for CTR fallbacks on CPUs without SHA extensions.
PREFERRED_MAC_ALGS: tuple[str, ...] = (
    "umac-128-etm@openssh.com",
    "hmac-sha2-256-etm@openssh.com",
    "hmac-sha2-512-etm@openssh.com",
    "umac-128@openssh.com",
    "hmac-sha2-256",
    "hmac-sha2-512",
)
_STREAM_READ_CHUNK_SIZE = 8192
_MAX_STREAM_LINE_LENGTH = 65536


def _get_host_ssh_config(
    host: str, port: int, username: str
) -> SSHConfig | None:
    """Load per-host ~/.ssh/config directives if present and readable."""
    default_config = Path("~", ".ssh", "config").expanduser()
    if not os.access(default_config, os.R_OK):
        return None
    try:
        local_user = getpass.getuser()
    except Exception:
        local_user = ""
    try:
        return SSHClientConfig.load(
            None,
            [default_config],
            False,
            False,
            True,
            local_user,
            username,
            host,
            port,
        )
    except Exception:
        return None


def _has_configured_rekey_seconds(
    host_ssh_config: SSHConfig | None,
) -> bool:
    """Return True if ~/.ssh/config sets an explicit RekeyLimit time interval."""
    if not host_ssh_config:
        return False
    rekey_limit = host_ssh_config.get("RekeyLimit")
    return (
        isinstance(rekey_limit, tuple)
        and len(rekey_limit) >= 2
        and rekey_limit[1] != ()
    )


def _strong_kex_algs() -> list[str]:
    """Return software-fast KEX algorithms supported by the active asyncssh runtime."""
    supported = {raw.decode("ascii") for raw in get_kex_algs()}
    return [alg for alg in PREFERRED_KEX_ALGS if alg in supported]


def _strong_mac_algs() -> list[str]:
    """Return strong 128/256/512-bit MACs supported by the active asyncssh runtime."""
    supported = {raw.decode("ascii") for raw in get_mac_algs()}
    return [alg for alg in PREFERRED_MAC_ALGS if alg in supported]


def _strong_sig_algs() -> list[str]:
    """Return software-fast, SHA-2/Ed25519 signature algorithms supported at runtime."""
    return get_preferred_sig_algs()


def _retry_delay(attempt: int) -> float:
    """Compute exponential backoff with jitter for connection retries."""
    return float(1.5**attempt) + random.uniform(0.1, 0.5)


def _resolve_agent_identities(client_keys: list[str]) -> list[str]:
    """Return identity paths for scoping ssh-agent to configured keys.

    Prefers sibling ``.pub`` files when present so legacy PEM-encrypted
    private keys can still restrict agent auth without needing decryption.
    """
    identities: list[str] = []
    for key_path in client_keys:
        pub_path = f"{key_path}.pub"
        if os.path.exists(pub_path):
            identities.append(pub_path)
        else:
            identities.append(key_path)
    return identities


async def retry_connect(
    ip_address: str,
    ssh_port: int,
    username: str,
    client_keys: list[str],
    timeout: float,
    max_retries: int,
    policy: HostKeyPolicy,
    *,
    restrict_agent_identities: bool = False,
) -> asyncssh.SSHClientConnection:
    """Attempt to establish an SSH connection with retries.

    Host-key verification is delegated to ``policy`` via a custom asyncssh
    client hook; a detected key change fails fast without retries.
    """
    last_error: asyncssh.Error | OSError | asyncio.TimeoutError | None = None
    # Prefer ciphers that are fast in software on hosts without AES/CLMUL
    # hardware extensions (e.g. older RISC-V64 CPUs): ChaCha20-Poly1305 avoids
    # AES rounds and needs no separate MAC pass, followed by AES-GCM and CTR.
    # Enforce strong KEX, MAC, and signature algorithms on every attempt so
    # pre-auth disconnects cannot downgrade negotiation to SHA-1/64-bit MACs.
    default_sig_algs = _strong_sig_algs()
    host_ssh_config = _get_host_ssh_config(ip_address, ssh_port, username)
    algorithm_options: dict[str, list[str]] = {
        "signature_algs": default_sig_algs,
    }
    if not (host_ssh_config and host_ssh_config.get("KexAlgorithms")):
        algorithm_options["kex_algs"] = _strong_kex_algs()
    if not (host_ssh_config and host_ssh_config.get("Ciphers")):
        algorithm_options["encryption_algs"] = [
            "chacha20-poly1305@openssh.com",
            "aes128-gcm@openssh.com",
            "aes256-gcm@openssh.com",
            "aes128-ctr",  # last resort: needs a separate MAC pass
            "aes256-ctr",
        ]
    if not (host_ssh_config and host_ssh_config.get("MACs")):
        algorithm_options["mac_algs"] = _strong_mac_algs()
    entry = _host_entry_name(ip_address, ssh_port)
    # Prefer key types recorded for this host, as OpenSSH does for known
    # hosts, so the server cannot negotiate an unrecorded (downgrade) type.
    try:
        preferred_algs = policy.server_host_key_algs(entry, ip_address) or []
    except Exception:
        preferred_algs = []
    has_agent = bool(os.environ.get("SSH_AUTH_SOCK"))
    server_host_key_algs = preferred_algs or default_sig_algs
    for attempt in range(max_retries + 1):
        try:
            connect_kwargs: dict[str, object] = dict(
                host=ip_address,
                port=ssh_port,
                username=username,
                client_keys=client_keys,
                # Point asyncssh at an always-empty file so its built-in
                # matcher finds nothing and defers every decision to our
                # client hook below (None would skip validation entirely).
                known_hosts=os.devnull,
                x509_trusted_certs=None,
                x509_trusted_cert_paths=[],
                agent_forwarding=False,
                x11_forwarding=False,
                password_auth=False,
                kbdint_auth=False,
                host_based_auth=False,
                gss_auth=False,
                gss_kex=False,
                gss_delegate_creds=False,
                compression_algs=None,
                client_factory=make_client_factory(policy, entry, ip_address),
                server_host_key_algs=server_host_key_algs,
                **algorithm_options,
            )
            if restrict_agent_identities and client_keys:
                connect_kwargs["agent_identities"] = _resolve_agent_identities(
                    client_keys
                )
                connect_kwargs["ignore_encrypted"] = has_agent
            else:
                connect_kwargs["ignore_encrypted"] = True
            if not _has_configured_rekey_seconds(host_ssh_config):
                # Match OpenSSH's default (RekeyLimit default none) so idle TUI
                # sessions do not trigger synchronized hourly asymmetric rekeys.
                connect_kwargs["rekey_seconds"] = None
            return await asyncio.wait_for(
                asyncssh.connect(**connect_kwargs),  # type: ignore[arg-type]
                timeout=timeout,
            )
        except asyncio.TimeoutError as error:
            # Check timeout first: on Python 3.11+ TimeoutError is an
            # OSError subclass and would otherwise be caught below.
            last_error = error
            if attempt < max_retries:
                await asyncio.sleep(_retry_delay(attempt))
        except (asyncssh.Error, OSError) as error:
            last_error = error
            if any(m.entry == entry for m in policy.mismatches):
                # Deterministic security failure: retrying cannot help.
                # Check the full list (not just new records) so aliased
                # hosts sharing one ip:port still fail fast when the
                # first alias already recorded the mismatch.
                raise HostKeyChangedError(
                    f"HOST KEY MISMATCH for {ip_address}: refusing to connect"
                ) from error
            if attempt < max_retries:
                await asyncio.sleep(_retry_delay(attempt))
    if isinstance(last_error, asyncio.TimeoutError):
        raise ConnectionError(
            f"Connection to {ip_address} timed out after {timeout}s"
        )
    raise ConnectionError(
        f"Error connecting to {ip_address}: {last_error}"
    ) from last_error


def _build_remote_command(remote_width: int, ssh_command: str) -> str:
    """Prefix the command with COLUMNS/LINES environment settings."""
    return f"env COLUMNS={remote_width} LINES={LINES} {ssh_command}"


def get_ssh_keys(key_path: str | None, default_key: str | None) -> list[str]:
    """Determine SSH keys to use based on provided inputs."""
    # If key path is specified in the hosts file
    if key_path and key_path != UNSPECIFIED_KEY_PATH:
        return [os.path.expanduser(key_path)]
    # If key path is # (not specified) and default key is specified via -K
    if default_key:
        return [os.path.expanduser(default_key)]
    # If key path is # (not specified) and default key is also not specified via -K
    common_ssh_dir = os.path.expanduser(os.path.join("~", ".ssh"))
    common_keys = [
        os.path.join(common_ssh_dir, key)
        for key in ["id_ed25519", "id_rsa", "id_ecdsa"]
    ]
    # Try to find the available ssh key
    available_keys = [key for key in common_keys if os.path.exists(key)]
    if not available_keys:
        if os.environ.get("SSH_AUTH_SOCK"):
            return []
        raise ConnectionError(
            "No SSH keys found in ~/.ssh/ and no key specified"
        )
    return available_keys


def enable_keepalive(
    conn: asyncssh.SSHClientConnection,
) -> asyncssh.SSHClientConnection:
    """Enable TCP keepalive on a connection, ignoring failures."""
    try:
        conn.set_keepalive(interval=30, count_max=3)
    except Exception:
        pass
    return conn


async def establish_ssh_connection(
    ip_address: str,
    ssh_port: int,
    username: str,
    key_path: str | None,
    default_key: str | None,
    timeout: float = 5.0,
    max_retries: int = 2,
    policy: HostKeyPolicy | None = None,
) -> asyncssh.SSHClientConnection:
    """Establish an SSH connection to the remote host."""
    client_keys = get_ssh_keys(key_path, default_key)
    explicit_key = bool(
        (key_path and key_path != UNSPECIFIED_KEY_PATH) or default_key
    )
    if policy is None:
        # Direct/test-use fallback only; application entry points always
        # supply a session-wide policy so every connection is verified.
        # devnull is empty => every host is TOFU-trusted, nothing persisted.
        policy = HostKeyPolicy(known_hosts_path=os.devnull)
    return await retry_connect(
        ip_address,
        ssh_port,
        username,
        client_keys,
        timeout,
        max_retries,
        policy,
        restrict_agent_identities=explicit_key,
    )


async def execute_command(
    conn: asyncssh.SSHClientConnection,
    ssh_command: str,
    remote_width: int,
    color: bool,
) -> str:
    """Execute the given command on the remote host through the SSH connection."""
    output = ""
    try:
        result = await conn.run(
            command=_build_remote_command(remote_width, ssh_command),
            term_type="ansi" if color else "dumb",
            term_size=(remote_width, LINES),
            env={},
        )
        parts: list[str] = []
        if isinstance(result.stdout, bytes):
            parts.append(result.stdout.decode("utf-8"))
        elif isinstance(result.stdout, str):
            if result.stdout:
                parts.append(result.stdout)
        elif result.stdout is not None:
            parts.append(
                f"Host returns unprintable output, got {type(result.stdout).__name__}"
            )

        if isinstance(result.stderr, bytes):
            stderr_decoded = result.stderr.decode("utf-8")
            if stderr_decoded:
                parts.append(stderr_decoded)
        elif isinstance(result.stderr, str):
            if result.stderr:
                parts.append(result.stderr)
        elif result.stderr is not None:
            parts.append(
                f"Host returns unprintable stderr, got {type(result.stderr).__name__}"
            )

        if parts:
            output = (
                "".join(p if p.endswith("\n") else p + "\n" for p in parts[:-1])
                + parts[-1]
            )
        else:
            output = ""
    except UnicodeDecodeError:
        output = "Host returns bytes that cannot be decoded as UTF-8"
    except asyncssh.Error as error:
        output = f"Error executing command: {error}"
    return output


async def _iter_bounded_stream_lines(
    stdout: object,
    chunk_size: int = _STREAM_READ_CHUNK_SIZE,
    max_line_length: int = _MAX_STREAM_LINE_LENGTH,
) -> AsyncIterator[str]:
    """Yield lines from an SSH stream using bounded reads and line buffers.

    Streams that expose an async ``read(n)`` method (such as asyncssh's
    ``SSHReader``) are read in bounded chunks so remote output lacking
    newlines cannot exhaust memory. Fallback async iterables (e.g. test
    doubles) are also chunked when individual lines exceed ``max_line_length``.
    """
    read_method = getattr(stdout, "read", None)
    if callable(read_method):
        decoder = codecs.getincrementaldecoder("utf-8")()
        buffer = ""
        while True:
            chunk = await read_method(chunk_size)
            if not chunk:
                break
            if isinstance(chunk, bytes):
                try:
                    text = decoder.decode(chunk, final=False)
                except UnicodeDecodeError as error:
                    decoder.reset()
                    if buffer:
                        yield buffer
                        buffer = ""
                    yield (
                        f"Host returns line with bytes that cannot be "
                        f"decoded: {error}"
                    )
                    continue
            elif isinstance(chunk, str):
                text = chunk
            else:
                yield f"Host returns unprintable line: {repr(chunk)}"
                continue

            buffer += text
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                if len(line) > max_line_length:
                    for offset in range(0, len(line), max_line_length):
                        piece = line[offset : offset + max_line_length]
                        if offset + max_line_length >= len(line):
                            yield piece + "\n"
                        else:
                            yield piece
                else:
                    yield line + "\n"

            while len(buffer) >= max_line_length:
                yield buffer[:max_line_length]
                buffer = buffer[max_line_length:]

        try:
            tail = decoder.decode(b"", final=True)
        except UnicodeDecodeError as error:
            if buffer:
                yield buffer
                buffer = ""
            yield (
                f"Host returns line with bytes that cannot be decoded: {error}"
            )
            tail = ""
        buffer += tail
        while len(buffer) > max_line_length:
            yield buffer[:max_line_length]
            buffer = buffer[max_line_length:]
        if buffer:
            yield buffer
        return

    async for line in stdout:  # type: ignore[attr-defined]
        if isinstance(line, bytes):
            try:
                decoded = line.decode("utf-8")
            except UnicodeDecodeError as error:
                yield (
                    f"Host returns line with bytes that cannot be "
                    f"decoded: {error}"
                )
                continue
        elif isinstance(line, str):
            decoded = line
        else:
            yield f"Host returns unprintable line: {repr(line)}"
            continue

        if len(decoded) > max_line_length:
            for offset in range(0, len(decoded), max_line_length):
                yield decoded[offset : offset + max_line_length]
        else:
            yield decoded


async def stream_command_output(
    conn: asyncssh.SSHClientConnection,
    ssh_command: str,
    remote_width: int,
    output_queue: asyncio.Queue[str | None],
    color: bool,
) -> None:
    """Stream the output of the command from the remote host to the output queue."""
    process = None
    try:
        process = await conn.create_process(
            command=_build_remote_command(remote_width, ssh_command),
            term_type="ansi" if color else "dumb",
            term_size=(remote_width, LINES),
            stderr=asyncssh.STDOUT,
            env={},
        )
        async for line in _iter_bounded_stream_lines(process.stdout):
            await output_queue.put(line)
    except asyncssh.Error as error:
        await output_queue.put(f"Error executing command: {error}")
    finally:
        if process:
            try:
                if not isinstance(getattr(process, "exit_status", None), int):
                    process.terminate()
                    await asyncio.wait_for(process.wait(), timeout=5.0)
            except (asyncio.TimeoutError, OSError):
                # If the process doesn't terminate gracefully, force close
                try:
                    process.close()
                    await asyncio.wait_for(process.wait(), timeout=2.0)
                except (asyncio.TimeoutError, OSError):
                    pass  # Process didn't close even after force close


async def _close_ssh_connection(
    conn: asyncssh.SSHClientConnection | None,
) -> None:
    """Close an SSH connection gracefully with a timeout."""
    if conn and not conn.is_closed():
        try:
            conn.close()
            await asyncio.wait_for(conn.wait_closed(), timeout=2.0)
        except (asyncio.TimeoutError, asyncssh.Error, OSError):
            pass


async def execute(
    host_name: str,
    ip_address: str,
    ssh_port: int,
    username: str,
    key_path: str | None,
    ssh_command: str,
    max_name_length: int,
    local_display_width: int,
    separate_output: bool,
    default_key: str | None,
    output_queue: asyncio.Queue,
    color: bool,
    timeout: float,
    max_retries: int,
    policy: HostKeyPolicy | None = None,
    conn: asyncssh.SSHClientConnection | None = None,
) -> None:
    """Execute the SSH command on the remote host and handle the output.

    When ``conn`` is supplied (the pre-flight phase already established it),
    connection setup is skipped entirely.
    """
    # Clamp to a sane minimum for narrow terminals or very long host names.
    remote_width = calculate_remote_width(local_display_width, max_name_length)

    try:
        if conn is None:
            conn = await establish_ssh_connection(
                ip_address,
                ssh_port,
                username,
                key_path,
                default_key,
                timeout,
                max_retries,
                policy,
            )
        # Stream output in both interleaved and separate-output modes so
        # print_output's SpooledTemporaryFile receives bounded chunks instead
        # of materializing the full command output in RAM.
        del separate_output
        await stream_command_output(
            conn, ssh_command, remote_width, output_queue, color
        )
    except ConnectionError as error:
        await output_queue.put(f"Error connecting to {host_name}: {error}")
    except ValueError as error:
        await output_queue.put(f"Error connecting to {host_name}: {error}")
    except (RuntimeError, OSError) as error:
        await output_queue.put(
            f"Error executing command on {host_name}: {error}"
        )
    finally:
        # Close the connection if it was established
        await _close_ssh_connection(conn)
        # Signal end of output once, regardless of success or failure
        await output_queue.put(get_end_marker(host_name, remote_width, color))
        await output_queue.put(None)

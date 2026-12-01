import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import asyncssh
import pytest

from ananta.host_keys import HostKeyPolicy
from ananta.ssh import retry_connect

# Mark all tests in this file as asyncio tests
pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def isolate_user_ssh_config(monkeypatch):
    """Ensure tests do not depend on the developer's local ~/.ssh/config."""
    monkeypatch.setattr(
        "ananta.ssh._get_host_ssh_config",
        MagicMock(return_value=None),
    )


@pytest.fixture
def host_key_policy(tmp_path):
    """Empty known_hosts in a temp dir: every connect is TOFU-trusted,
    nothing touches the real ~/.ssh/known_hosts."""
    return HostKeyPolicy(known_hosts_path=tmp_path / "known_hosts")


async def test_retry_connect_success(host_key_policy):
    with patch("ananta.ssh.asyncssh.connect", new=AsyncMock()) as mock_connect:
        mock_connect.return_value = AsyncMock(spec=asyncssh.SSHClientConnection)
        conn = await retry_connect(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=0.1,
            max_retries=2,
            policy=host_key_policy,
        )
        assert mock_connect.call_count == 1
        assert isinstance(conn, AsyncMock)


async def test_retry_connect_success_on_first_attempt(host_key_policy):
    """Tests successful connection on the first attempt."""
    # Create an AsyncMock for asyncssh.connect
    with patch(
        "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
    ) as mock_connect:
        # Configure the mock to return a successful connection object
        mock_connection_object = AsyncMock(spec=asyncssh.SSHClientConnection)
        mock_connect.return_value = mock_connection_object

        # Call the function under test
        conn = await retry_connect(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=0.1,  # Short timeout for testing
            max_retries=2,
            policy=host_key_policy,
        )

        # Assertions
        mock_connect.assert_called_once()  # Should only be called once
        assert (
            conn == mock_connection_object
        )  # Ensure the connection object is returned


async def test_retry_connect_success_after_one_retry_timeout(host_key_policy):
    """Tests successful connection after one retry due to TimeoutError."""
    with (
        patch(
            "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
        ) as mock_connect,
        patch("ananta.ssh.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):
        # Simulate a TimeoutError on the first call, then success
        mock_connection_object = AsyncMock(spec=asyncssh.SSHClientConnection)
        mock_connect.side_effect = [
            asyncio.TimeoutError("Simulated timeout"),
            mock_connection_object,
        ]

        conn = await retry_connect(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=0.1,
            max_retries=2,
            policy=host_key_policy,
        )

        assert mock_connect.call_count == 2  # Called twice (initial + 1 retry)
        mock_sleep.assert_called_once()
        delay = mock_sleep.call_args.args[0]
        assert 1.1 <= delay <= 1.5
        assert conn == mock_connection_object


async def test_retry_connect_fails_after_all_retries_timeout(host_key_policy):
    """Tests connection failure after all retries due to consistent TimeoutError."""
    with (
        patch(
            "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
        ) as mock_connect,
        patch("ananta.ssh.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):
        # Simulate TimeoutError on all attempts
        max_retries = 2
        mock_connect.side_effect = [
            asyncio.TimeoutError("Simulated timeout")
            for _ in range(max_retries + 1)
        ]

        with pytest.raises(ConnectionError) as excinfo:
            await retry_connect(
                ip_address="10.0.0.1",
                ssh_port=22,
                username="user",
                client_keys=["/key"],
                timeout=0.1,
                max_retries=max_retries,
                policy=host_key_policy,
            )

        assert "timed out after 0.1s" in str(excinfo.value)
        assert mock_connect.call_count == max_retries + 1
        assert mock_sleep.call_count == max_retries  # Slept before each retry


async def test_retry_connect_fails_after_all_retries_ssh_error(host_key_policy):
    """Tests connection failure after all retries due to consistent asyncssh.Error."""
    with (
        patch(
            "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
        ) as mock_connect,
        patch("ananta.ssh.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):
        # Simulate asyncssh.Error on all attempts
        max_retries = 3
        # Explicitly use keyword argument for 'reason'
        simulated_error = asyncssh.Error(
            code=1, reason="Persistent SSH failure"
        )
        mock_connect.side_effect = [
            simulated_error for _ in range(max_retries + 1)
        ]

        with pytest.raises(ConnectionError) as excinfo:
            await retry_connect(
                ip_address="10.0.0.1",
                ssh_port=22,
                username="user",
                client_keys=["/key"],
                timeout=0.1,
                max_retries=max_retries,
                policy=host_key_policy,
            )

        # The final error message should contain the last error raised by asyncssh.connect
        assert f"Error connecting to 10.0.0.1: {simulated_error}" in str(
            excinfo.value
        )
        assert mock_connect.call_count == max_retries + 1
        assert mock_sleep.call_count == max_retries


async def test_retry_connect_fails_after_all_retries_os_error(host_key_policy):
    """Tests connection failure after all retries due to OSError (e.g. connection refused)."""
    with (
        patch(
            "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
        ) as mock_connect,
        patch("ananta.ssh.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):
        max_retries = 2
        simulated_error = ConnectionRefusedError("Connection refused")
        mock_connect.side_effect = [
            simulated_error for _ in range(max_retries + 1)
        ]

        with pytest.raises(ConnectionError) as excinfo:
            await retry_connect(
                ip_address="10.0.0.1",
                ssh_port=22,
                username="user",
                client_keys=["/key"],
                timeout=0.1,
                max_retries=max_retries,
                policy=host_key_policy,
            )

        assert f"Error connecting to 10.0.0.1: {simulated_error}" in str(
            excinfo.value
        )
        assert mock_connect.call_count == max_retries + 1
        assert mock_sleep.call_count == max_retries


async def test_retry_connect_succeeds_after_transient_os_error(host_key_policy):
    """Tests transient OSError on first attempt followed by successful connection."""
    with (
        patch(
            "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
        ) as mock_connect,
        patch("ananta.ssh.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):
        mock_conn = MagicMock()
        mock_connect.side_effect = [
            OSError("Network unreachable"),
            mock_conn,
        ]

        conn = await retry_connect(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=0.1,
            max_retries=2,
            policy=host_key_policy,
        )

        assert conn is mock_conn
        assert mock_connect.call_count == 2
        assert mock_sleep.call_count == 1


async def test_retry_connect_key_exchange_failure_then_fails_again(
    host_key_policy,
):
    """Key exchange failure must retry without downgrading algorithms."""
    with (
        patch(
            "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
        ) as mock_connect,
        patch("ananta.ssh.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):
        key_exchange_error = asyncssh.Error(
            code=asyncssh.DISC_KEY_EXCHANGE_FAILED, reason="Key exchange failed"
        )

        final_error = asyncssh.Error(
            code=1, reason="Another SSH error after key exchange retry"
        )

        mock_connect.side_effect = [
            key_exchange_error,
            final_error,  # Error on the retry attempt
        ]

        max_retries = 1

        with pytest.raises(ConnectionError) as excinfo:
            await retry_connect(
                ip_address="10.0.0.1",
                ssh_port=22,
                username="user",
                client_keys=["/key"],
                timeout=0.1,
                max_retries=max_retries,
                policy=host_key_policy,
            )

        assert f"Error connecting to 10.0.0.1: {final_error}" in str(
            excinfo.value
        )
        assert mock_connect.call_count == 2  # Initial attempt + 1 retry

        first_call_kwargs = mock_connect.call_args_list[0].kwargs
        second_call_kwargs = mock_connect.call_args_list[1].kwargs
        assert (
            first_call_kwargs["encryption_algs"]
            == second_call_kwargs["encryption_algs"]
        )
        assert first_call_kwargs["mac_algs"] == second_call_kwargs["mac_algs"]
        assert first_call_kwargs["kex_algs"] == second_call_kwargs["kex_algs"]
        assert (
            first_call_kwargs["signature_algs"]
            == second_call_kwargs["signature_algs"]
        )
        assert (
            first_call_kwargs["server_host_key_algs"]
            == second_call_kwargs["server_host_key_algs"]
        )
        for call in mock_connect.call_args_list:
            macs = call.kwargs["mac_algs"]
            assert not any("sha1" in m or "umac-64" in m for m in macs)
            assert not any(k.endswith("-sha1") for k in call.kwargs["kex_algs"])
            assert "rsa2048-sha256" not in call.kwargs["kex_algs"]
            assert "ssh-rsa" not in call.kwargs["signature_algs"]
            assert "ssh-dss" not in call.kwargs["signature_algs"]
            assert "ssh-rsa" not in call.kwargs["server_host_key_algs"]
            assert "ssh-dss" not in call.kwargs["server_host_key_algs"]

        mock_sleep.assert_called_once()
        assert 1.1 <= mock_sleep.call_args.args[0] <= 1.5


async def test_retry_connect_key_exchange_failure_then_success(host_key_policy):
    """Key exchange failure retries with the same strong algorithms."""
    with (
        patch(
            "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
        ) as mock_connect,
        patch("ananta.ssh.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):

        key_exchange_error = asyncssh.Error(
            code=asyncssh.DISC_KEY_EXCHANGE_FAILED, reason="Key exchange failed"
        )

        mock_successful_connection = AsyncMock(
            spec=asyncssh.SSHClientConnection
        )

        mock_connect.side_effect = [
            key_exchange_error,
            mock_successful_connection,
        ]

        max_retries = 1

        conn = await retry_connect(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=0.1,
            max_retries=max_retries,
            policy=host_key_policy,
        )

        assert conn == mock_successful_connection
        assert mock_connect.call_count == 2
        mock_sleep.assert_called_once()
        assert 1.1 <= mock_sleep.call_args.args[0] <= 1.5

        first_call_kwargs = mock_connect.call_args_list[0].kwargs
        second_call_kwargs = mock_connect.call_args_list[1].kwargs
        assert (
            first_call_kwargs["encryption_algs"]
            == second_call_kwargs["encryption_algs"]
        )
        assert first_call_kwargs["mac_algs"] == second_call_kwargs["mac_algs"]


async def test_retry_connect_no_retries_on_success(host_key_policy):
    """Tests that no retries occur if the first connection attempt is successful (max_retries=0)."""
    with patch(
        "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
    ) as mock_connect:
        mock_connection_object = AsyncMock(spec=asyncssh.SSHClientConnection)
        mock_connect.return_value = mock_connection_object

        conn = await retry_connect(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=0.1,
            max_retries=0,  # No retries allowed
            policy=host_key_policy,
        )
        assert mock_connect.call_count == 1
        assert conn == mock_connection_object


async def test_retry_connect_fails_immediately_if_no_retries_allowed_timeout(
    host_key_policy,
):
    """Tests immediate failure with TimeoutError if max_retries is 0."""
    with patch(
        "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
    ) as mock_connect:
        mock_connect.side_effect = asyncio.TimeoutError("Simulated timeout")

        with pytest.raises(ConnectionError) as excinfo:
            await retry_connect(
                ip_address="10.0.0.1",
                ssh_port=22,
                username="user",
                client_keys=["/key"],
                timeout=0.1,
                max_retries=0,
                policy=host_key_policy,
            )
        assert "timed out after 0.1s" in str(excinfo.value)
        assert mock_connect.call_count == 1


async def test_retry_connect_fails_immediately_if_no_retries_allowed_ssh_error(
    host_key_policy,
):
    """Tests immediate failure with asyncssh.Error if max_retries is 0."""
    with patch(
        "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
    ) as mock_connect:
        simulated_error = asyncssh.Error(
            code=1, reason="Simulated SSH error"
        )  # Added code
        mock_connect.side_effect = simulated_error

        with pytest.raises(ConnectionError) as excinfo:
            await retry_connect(
                ip_address="10.0.0.1",
                ssh_port=22,
                username="user",
                client_keys=["/key"],
                timeout=0.1,
                max_retries=0,
                policy=host_key_policy,
            )
        assert f"Error connecting to 10.0.0.1: {simulated_error}" in str(
            excinfo.value
        )
        assert mock_connect.call_count == 1


async def test_retry_connect_algorithm_preferences(
    host_key_policy: HostKeyPolicy,
) -> None:
    """Verify cipher/MAC/KEX/signature preferences and asyncssh option validity."""
    with (
        patch("ananta.ssh._get_host_ssh_config", return_value=None),
        patch(
            "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
        ) as mock_connect,
    ):
        mock_connect.return_value = AsyncMock(spec=asyncssh.SSHClientConnection)

        await retry_connect(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=0.1,
            max_retries=0,
            policy=host_key_policy,
        )

    kwargs = mock_connect.call_args.kwargs
    kex = kwargs["kex_algs"]
    assert not any(alg.endswith("-sha1") for alg in kex)
    assert "rsa2048-sha256" not in kex
    assert "ecdh-sha2-nistp521" not in kex
    assert "diffie-hellman-group16-sha512" not in kex
    assert kex.index("curve25519-sha256") < kex.index("ecdh-sha2-nistp256")
    assert kex.index("ecdh-sha2-nistp256") < kex.index("ecdh-sha2-nistp384")
    assert kex.index("ecdh-sha2-nistp384") < kex.index(
        "diffie-hellman-group14-sha256"
    )
    assert "ssh-rsa" not in kwargs["signature_algs"]
    assert "ssh-dss" not in kwargs["signature_algs"]
    assert kwargs["signature_algs"][0] == "ssh-ed25519"
    assert kwargs["signature_algs"].index("ssh-ed25519") < kwargs[
        "signature_algs"
    ].index("rsa-sha2-256")
    assert "ssh-rsa" not in kwargs["server_host_key_algs"]
    assert "ssh-dss" not in kwargs["server_host_key_algs"]
    assert kwargs["server_host_key_algs"][0] == "ssh-ed25519"
    assert not any(
        "-cert-v01@openssh.com" in alg for alg in kwargs["server_host_key_algs"]
    )
    assert kwargs["x509_trusted_certs"] is None
    assert kwargs["x509_trusted_cert_paths"] == []
    assert kwargs["agent_forwarding"] is False
    assert kwargs["x11_forwarding"] is False
    assert kwargs["password_auth"] is False
    assert kwargs["kbdint_auth"] is False
    assert kwargs["host_based_auth"] is False
    assert kwargs["gss_auth"] is False
    assert kwargs["gss_kex"] is False
    assert kwargs["gss_delegate_creds"] is False
    assert kwargs["ignore_encrypted"] is True
    assert "agent_identities" not in kwargs
    assert kwargs["rekey_seconds"] is None
    from ananta.ssh import _strong_mac_algs

    assert kwargs["encryption_algs"] == [
        "chacha20-poly1305@openssh.com",
        "aes128-gcm@openssh.com",
        "aes256-gcm@openssh.com",
        "aes128-ctr",
        "aes256-ctr",
    ]
    assert kwargs["mac_algs"] == _strong_mac_algs()
    assert not any(
        "sha1" in alg or "umac-64" in alg for alg in kwargs["mac_algs"]
    )

    opts = asyncssh.SSHClientConnectionOptions(
        config=None,
        kex_algs=kwargs["kex_algs"],
        encryption_algs=kwargs["encryption_algs"],
        mac_algs=kwargs["mac_algs"],
        signature_algs=kwargs["signature_algs"],
        server_host_key_algs=kwargs["server_host_key_algs"],
        rekey_seconds=kwargs["rekey_seconds"],
    )
    assert opts.encryption_algs[0] == b"chacha20-poly1305@openssh.com"
    assert opts.mac_algs[0] == kwargs["mac_algs"][0].encode("ascii")
    assert opts.rekey_seconds is None
    assert opts.rekey_bytes == 1073741824
    assert b"curve25519-sha256" in opts.kex_algs
    assert b"diffie-hellman-group14-sha1" not in opts.kex_algs
    assert b"ssh-rsa" not in opts.signature_algs
    assert b"ssh-dss" not in opts.signature_algs


async def test_explicit_key_scopes_agent_identities_and_handles_encrypted(
    host_key_policy: HostKeyPolicy, tmp_path, monkeypatch
) -> None:
    """Explicit key restricts ssh-agent identities and ignores encrypted on-disk keys with agent."""
    from ananta.ssh import establish_ssh_connection

    key_file = tmp_path / "id_custom"
    pub_file = tmp_path / "id_custom.pub"
    key_file.write_text("dummy", encoding="utf-8")
    pub_file.write_text("ssh-ed25519 AAAA", encoding="utf-8")

    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/fake-agent.sock")
    with patch(
        "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
    ) as mock_connect:
        mock_connect.return_value = AsyncMock(spec=asyncssh.SSHClientConnection)
        await establish_ssh_connection(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            key_path=str(key_file),
            default_key=None,
            timeout=1.0,
            max_retries=0,
            policy=host_key_policy,
        )

    kwargs = mock_connect.call_args.kwargs
    assert kwargs["agent_identities"] == [str(pub_file)]
    assert kwargs["ignore_encrypted"] is True

    # Without .pub and without SSH_AUTH_SOCK, falls back to key path & ignore_encrypted=False
    pub_file.unlink()
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    with patch(
        "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
    ) as mock_connect:
        mock_connect.return_value = AsyncMock(spec=asyncssh.SSHClientConnection)
        await establish_ssh_connection(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            key_path="#",
            default_key=str(key_file),
            timeout=1.0,
            max_retries=0,
            policy=host_key_policy,
        )

    kwargs2 = mock_connect.call_args.kwargs
    assert kwargs2["agent_identities"] == [str(key_file)]
    assert kwargs2["ignore_encrypted"] is False


async def test_retry_connect_exponential_backoff_with_jitter(
    host_key_policy: HostKeyPolicy,
) -> None:
    """Retry delays increase exponentially with bounded jitter across attempts."""
    with (
        patch(
            "ananta.ssh.asyncssh.connect",
            new_callable=AsyncMock,
            side_effect=asyncio.TimeoutError("slow"),
        ),
        patch("ananta.ssh.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        pytest.raises(ConnectionError),
    ):
        await retry_connect(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=0.1,
            max_retries=3,
            policy=host_key_policy,
        )

    delays = [call.args[0] for call in mock_sleep.call_args_list]
    assert len(delays) == 3
    assert 1.1 <= delays[0] <= 1.5
    assert 1.6 <= delays[1] <= 2.0
    assert 2.35 <= delays[2] <= 2.75


async def test_kex_algs_runtime_filtering_and_ssh_config_override(
    host_key_policy: HostKeyPolicy,
) -> None:
    """Unavailable KEX algs (e.g. ML-KEM) are omitted; ~/.ssh/config KexAlgorithms wins."""
    from ananta.ssh import _strong_kex_algs

    # Simulate an OpenSSL / asyncssh build without ML-KEM support
    with patch(
        "ananta.ssh.get_kex_algs",
        return_value=[
            b"curve25519-sha256",
            b"ecdh-sha2-nistp256",
            b"diffie-hellman-group14-sha256",
        ],
    ):
        filtered = _strong_kex_algs()
    assert filtered == [
        "curve25519-sha256",
        "ecdh-sha2-nistp256",
        "diffie-hellman-group14-sha256",
    ]

    # When ~/.ssh/config explicitly sets KexAlgorithms, retry_connect defers to it
    def fake_get(key: str, default: object = None) -> object:
        if key == "KexAlgorithms":
            return "curve25519-sha256"
        return default

    fake_cfg = MagicMock()
    fake_cfg.get.side_effect = fake_get
    with (
        patch("ananta.ssh._get_host_ssh_config", return_value=fake_cfg),
        patch(
            "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
        ) as mock_connect,
    ):
        mock_connect.return_value = AsyncMock(spec=asyncssh.SSHClientConnection)
        await retry_connect(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=0.1,
            max_retries=0,
            policy=host_key_policy,
        )
    assert "kex_algs" not in mock_connect.call_args.kwargs


async def test_mac_algs_runtime_filtering_and_ssh_config_override(
    host_key_policy: HostKeyPolicy,
) -> None:
    """UMAC-128 is enabled only when supported; ~/.ssh/config Ciphers/MACs win."""
    from ananta.ssh import _strong_mac_algs

    # Runtime WITH libnettle (umac-128 supported)
    with patch(
        "ananta.ssh.get_mac_algs",
        return_value=[
            b"umac-64-etm@openssh.com",
            b"umac-128-etm@openssh.com",
            b"hmac-sha2-256-etm@openssh.com",
            b"hmac-sha2-512-etm@openssh.com",
            b"umac-128@openssh.com",
            b"hmac-sha2-256",
            b"hmac-sha2-512",
        ],
    ):
        with_umac = _strong_mac_algs()
    assert with_umac == [
        "umac-128-etm@openssh.com",
        "hmac-sha2-256-etm@openssh.com",
        "hmac-sha2-512-etm@openssh.com",
        "umac-128@openssh.com",
        "hmac-sha2-256",
        "hmac-sha2-512",
    ]

    # Runtime WITHOUT libnettle (no UMAC support)
    with patch(
        "ananta.ssh.get_mac_algs",
        return_value=[
            b"hmac-sha2-256-etm@openssh.com",
            b"hmac-sha2-512-etm@openssh.com",
            b"hmac-sha2-256",
            b"hmac-sha2-512",
        ],
    ):
        without_umac = _strong_mac_algs()
    assert without_umac == [
        "hmac-sha2-256-etm@openssh.com",
        "hmac-sha2-512-etm@openssh.com",
        "hmac-sha2-256",
        "hmac-sha2-512",
    ]

    # When ~/.ssh/config sets Ciphers and MACs, retry_connect defers to them
    def fake_get(key: str, default: object = None) -> object:
        if key == "Ciphers":
            return "aes128-ctr"
        if key == "MACs":
            return "hmac-sha2-512"
        return default

    fake_cfg = MagicMock()
    fake_cfg.get.side_effect = fake_get
    with (
        patch("ananta.ssh._get_host_ssh_config", return_value=fake_cfg),
        patch(
            "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
        ) as mock_connect,
    ):
        mock_connect.return_value = AsyncMock(spec=asyncssh.SSHClientConnection)
        await retry_connect(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=0.1,
            max_retries=0,
            policy=host_key_policy,
        )
    assert "encryption_algs" not in mock_connect.call_args.kwargs
    assert "mac_algs" not in mock_connect.call_args.kwargs


async def test_rekey_seconds_disabled_unless_configured_in_ssh_config(
    host_key_policy: HostKeyPolicy,
) -> None:
    """Disable idle hourly rekeying unless ~/.ssh/config sets a RekeyLimit timer."""

    def make_cfg(rekey_limit: object) -> MagicMock:
        def fake_get(key: str, default: object = None) -> object:
            if key == "RekeyLimit":
                return rekey_limit
            return default

        cfg = MagicMock()
        cfg.get.side_effect = fake_get
        return cfg

    # Size-only RekeyLimit still disables the idle timer
    with (
        patch(
            "ananta.ssh._get_host_ssh_config",
            return_value=make_cfg(("512m", ())),
        ),
        patch(
            "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
        ) as mock_connect,
    ):
        mock_connect.return_value = AsyncMock(spec=asyncssh.SSHClientConnection)
        await retry_connect(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=0.1,
            max_retries=0,
            policy=host_key_policy,
        )
    assert mock_connect.call_args.kwargs["rekey_seconds"] is None

    # Explicit RekeyLimit time value in ~/.ssh/config is respected
    with (
        patch(
            "ananta.ssh._get_host_ssh_config",
            return_value=make_cfg(("512m", "30m")),
        ),
        patch(
            "ananta.ssh.asyncssh.connect", new_callable=AsyncMock
        ) as mock_connect,
    ):
        mock_connect.return_value = AsyncMock(spec=asyncssh.SSHClientConnection)
        await retry_connect(
            ip_address="10.0.0.1",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=0.1,
            max_retries=0,
            policy=host_key_policy,
        )
    assert "rekey_seconds" not in mock_connect.call_args.kwargs

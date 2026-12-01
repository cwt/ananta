"""Tests for mandatory host-key verification (ananta.host_keys)."""

import asyncssh
import pytest

from ananta.host_keys import (
    HostKeyChangedError,
    HostKeyPolicy,
    MismatchRecord,
    _host_entry_name,
    make_client_factory,
)
from ananta.ssh import retry_connect

pytestmark = pytest.mark.asyncio


def _openssh_blob(key: asyncssh.SSHKey) -> str:
    return key.export_public_key("openssh").decode().strip()


@pytest.fixture
def key_a():
    return asyncssh.generate_private_key("ssh-ed25519")


@pytest.fixture
def key_b():
    return asyncssh.generate_private_key("ssh-ed25519")


@pytest.fixture
def known_hosts_file(tmp_path, key_a):
    """known_hosts pre-seeded with a single entry for web-01."""
    kh = tmp_path / "known_hosts"
    blob = _openssh_blob(key_a).split(maxsplit=1)[1]
    kh.write_text(
        "# comment\n" f"web-01 ssh-ed25519 {blob}\n",
        encoding="utf-8",
    )
    return kh


class TestValidateKey:
    async def test_known_key_match_connects(self, known_hosts_file, key_a):
        policy = HostKeyPolicy(known_hosts_path=known_hosts_file)
        assert policy.validate_key("web-01", "web-01", key_a) is True
        assert not policy.mismatches
        assert not policy.added_keys

    async def test_unknown_key_tofu_appends_and_reports(
        self, known_hosts_file, key_b
    ):
        policy = HostKeyPolicy(known_hosts_path=known_hosts_file)
        assert policy.validate_key("web-new", "web-new", key_b) is True

        # Trusted for the session and persisted for future runs.
        assert policy.added_keys[0][0] == "web-new"
        content = known_hosts_file.read_text(encoding="utf-8")
        assert "web-new" in content

    async def test_mismatch_fails_and_is_recorded(
        self, known_hosts_file, key_b
    ):
        policy = HostKeyPolicy(known_hosts_path=known_hosts_file)
        assert policy.validate_key("web-01", "web-01", key_b) is False

        assert len(policy.mismatches) == 1
        record = policy.mismatches[0]
        assert record.entry == "web-01"

        # Repeated mismatch for same host entry does not create duplicate record
        assert policy.validate_key("web-01", "web-01", key_b) is False
        assert len(policy.mismatches) == 1

        # Nothing was persisted: mismatch never touches the file.
        assert len(known_hosts_file.read_text().strip().splitlines()) == 2

    async def test_non_default_port_entry_name(self, known_hosts_file, key_a):
        assert _host_entry_name("web-01", 22) == "web-01"
        assert _host_entry_name("web-01", 2222) == "[web-01]:2222"

    async def test_hashed_entries_are_matched(self, tmp_path, key_a):
        import base64
        import hashlib
        import hmac as hmac_mod

        salt = b"0123456789abcdef"[:16]
        digest = hmac_mod.new(salt, b"secret-host", hashlib.sha1).digest()
        hashed = (
            "|1|"
            + base64.b64encode(salt).decode()
            + "|"
            + base64.b64encode(digest).decode()
        )
        blob = _openssh_blob(key_a).split(maxsplit=1)[1]

        kh = tmp_path / "known_hosts"
        kh.write_text(f"{hashed} ssh-ed25519 {blob}\n", encoding="utf-8")

        policy = HostKeyPolicy(known_hosts_path=kh)
        assert policy.validate_key("secret-host", "secret-host", key_a) is True
        assert (
            policy.validate_key(
                "secret-host",
                "secret-host",
                asyncssh.generate_private_key("ssh-ed25519"),
            )
            is False
        )

    async def test_different_port_does_not_match_port_22_key(
        self, known_hosts_file, key_b
    ):
        policy = HostKeyPolicy(known_hosts_path=known_hosts_file)
        # web-01 on port 22 has key_a recorded.
        # Connecting to web-01 on port 2222 with key_b should be TOFU, not mismatch.
        assert policy.validate_key("[web-01]:2222", "web-01", key_b) is True
        assert not policy.mismatches
        assert policy.added_keys[0][0] == "[web-01]:2222"

    async def test_hashed_different_port_does_not_match_port_22_key(
        self, tmp_path, key_a, key_b
    ):
        import base64
        import hashlib
        import hmac as hmac_mod

        salt = b"0123456789abcdef"[:16]
        digest = hmac_mod.new(salt, b"web-01", hashlib.sha1).digest()
        hashed = (
            "|1|"
            + base64.b64encode(salt).decode()
            + "|"
            + base64.b64encode(digest).decode()
        )
        blob = _openssh_blob(key_a).split(maxsplit=1)[1]
        kh = tmp_path / "known_hosts"
        kh.write_text(f"{hashed} ssh-ed25519 {blob}\n", encoding="utf-8")
        policy = HostKeyPolicy(known_hosts_path=kh)
        # Hashed port-22 entry must not match a non-standard port lookup.
        assert policy.validate_key("[web-01]:2222", "web-01", key_b) is True
        assert not policy.mismatches
        assert policy.added_keys[0][0] == "[web-01]:2222"

    async def test_explicit_port_22_matches_bare_entry(self, tmp_path, key_a):
        kh = tmp_path / "known_hosts"
        blob = _openssh_blob(key_a).split(maxsplit=1)[1]
        kh.write_text(f"[my-host]:22 ssh-ed25519 {blob}\n", encoding="utf-8")
        policy = HostKeyPolicy(known_hosts_path=kh)
        # Connecting to my-host on bare port 22 should match [my-host]:22
        assert policy.validate_key("my-host", "my-host", key_a) is True
        assert not policy.mismatches

    async def test_bare_entry_matches_explicit_port_22(self, tmp_path, key_a):
        kh = tmp_path / "known_hosts"
        blob = _openssh_blob(key_a).split(maxsplit=1)[1]
        kh.write_text(f"my-bare-host ssh-ed25519 {blob}\n", encoding="utf-8")
        policy = HostKeyPolicy(known_hosts_path=kh)
        # Connecting with explicit port 22 should match bare entry
        assert (
            policy.validate_key("[my-bare-host]:22", "my-bare-host", key_a)
            is True
        )
        assert not policy.mismatches

    async def test_bracketed_ipv6_does_not_crash(self, tmp_path, key_a):
        kh = tmp_path / "known_hosts"
        blob = _openssh_blob(key_a).split(maxsplit=1)[1]
        kh.write_text(f"[2001:db8::1] ssh-ed25519 {blob}\n", encoding="utf-8")
        policy = HostKeyPolicy(known_hosts_path=kh)
        assert (
            policy.validate_key("[2001:db8::1]", "2001:db8::1", key_a) is True
        )
        # Bare entry (from _host_entry_name on port 22) must also match bracketed entry in known_hosts
        assert policy.validate_key("2001:db8::1", "2001:db8::1", key_a) is True
        assert not policy.mismatches
        assert not policy.added_keys

    async def test_bare_entry_matches_bracketed_lookup(self, tmp_path, key_a):
        kh = tmp_path / "known_hosts"
        blob = _openssh_blob(key_a).split(maxsplit=1)[1]
        kh.write_text(f"2001:db8::1 ssh-ed25519 {blob}\n", encoding="utf-8")
        policy = HostKeyPolicy(known_hosts_path=kh)
        # Bracketed lookup must match bare entry in known_hosts
        assert (
            policy.validate_key("[2001:db8::1]", "2001:db8::1", key_a) is True
        )
        assert not policy.mismatches
        assert not policy.added_keys


class TestOverrides:
    async def test_apply_overrides_replaces_entry(
        self, known_hosts_file, key_a, key_b
    ):
        policy = HostKeyPolicy(known_hosts_path=known_hosts_file)
        assert policy.validate_key("web-01", "web-01", key_b) is False
        assert policy.mismatches  # gate would trip here

        policy.apply_overrides()

        # The new key is now trusted and persisted; old line replaced.
        assert policy.validate_key("web-01", "web-01", key_b) is True
        assert not policy.mismatches
        content = known_hosts_file.read_text(encoding="utf-8")
        lines = [ln for ln in content.strip().splitlines() if ln]
        web_lines = [ln for ln in lines if ln.startswith("web-01")]
        assert len(web_lines) == 1
        assert _openssh_blob(key_b).split(maxsplit=1)[1] in web_lines[0]

    async def test_override_removes_port_22_bracketed_alias_lines(
        self, tmp_path, key_a, key_b
    ):
        """Overriding a bare port 22 host must remove [host]:22 and [host] lines."""
        old_blob = _openssh_blob(key_a).split(maxsplit=1)[1]
        new_blob = _openssh_blob(key_b).split(maxsplit=1)[1]
        kh = tmp_path / "known_hosts"
        kh.write_text(
            f"[web-01]:22 ssh-ed25519 {old_blob}\n"
            f"[web-01] ssh-ed25519 {old_blob}\n",
            encoding="utf-8",
        )
        policy = HostKeyPolicy(known_hosts_path=kh)
        assert policy.validate_key("web-01", "web-01", key_b) is False
        assert policy.mismatches

        policy.apply_overrides()

        content = kh.read_text(encoding="utf-8")
        assert old_blob not in content
        assert new_blob in content
        assert policy.validate_key("web-01", "web-01", key_b) is True
        assert policy.validate_key("[web-01]:22", "web-01", key_b) is True

    async def test_override_preserves_other_lines(self, tmp_path, key_a, key_b):
        other_blob = _openssh_blob(key_a).split(maxsplit=1)[1]
        new_blob = _openssh_blob(key_b).split(maxsplit=1)[1]
        kh = tmp_path / "known_hosts"
        kh.write_text(
            f"keep-me ssh-rsa {other_blob}\n"
            f"web-01 ssh-rsa {other_blob}\n"
            f"web-01,extra-host ssh-rsa {new_blob}\n",  # multi-name line
            encoding="utf-8",
        )
        policy = HostKeyPolicy(known_hosts_path=kh)
        # extra-host shares a line with web-01; override must split it.
        presented = asyncssh.generate_private_key("ssh-rsa")
        assert policy.validate_key("web-01", "web-01", presented) is False
        policy.apply_overrides()

        content = kh.read_text()
        assert "keep-me" in content
        assert "extra-host" in content  # sibling name kept
        new_line = [
            ln for ln in content.splitlines() if ln.startswith("web-01")
        ]
        assert len(new_line) == 1

    async def test_override_preserves_comments_and_markers(
        self, tmp_path, key_a, key_b
    ):
        blob_a = _openssh_blob(key_a).split(maxsplit=1)[1]
        blob_b = _openssh_blob(key_b).split(maxsplit=1)[1]
        kh = tmp_path / "known_hosts"
        kh.write_text(
            "# User comment\n"
            "\n"
            "@cert-authority *.example.com ssh-rsa AAAA...\n"
            "@revoked *.revoked.com ssh-rsa BBBB...\n"
            f"target-host ssh-ed25519 {blob_a}\n",
            encoding="utf-8",
        )
        policy = HostKeyPolicy(known_hosts_path=kh)
        assert policy.validate_key("target-host", "target-host", key_b) is False
        policy.apply_overrides()

        content = kh.read_text(encoding="utf-8")
        assert "# User comment" in content
        assert "@cert-authority *.example.com ssh-rsa AAAA..." in content
        assert "@revoked *.revoked.com ssh-rsa BBBB..." in content
        assert f"target-host ssh-ed25519 {blob_b}" in content

    async def test_apply_overrides_multiple_mismatches_preserves_all(
        self, tmp_path, key_a
    ):
        blob_a = _openssh_blob(key_a).split(maxsplit=1)[1]
        kh = tmp_path / "known_hosts"
        kh.write_text(
            f"host-alpha ssh-ed25519 {blob_a}\n"
            f"host-beta ssh-ed25519 {blob_a}\n",
            encoding="utf-8",
        )
        policy = HostKeyPolicy(known_hosts_path=kh)
        new_key_1 = asyncssh.generate_private_key("ssh-ed25519")
        new_key_2 = asyncssh.generate_private_key("ssh-ed25519")
        blob_new_1 = _openssh_blob(new_key_1).split(maxsplit=1)[1]
        blob_new_2 = _openssh_blob(new_key_2).split(maxsplit=1)[1]

        assert (
            policy.validate_key("host-alpha", "host-alpha", new_key_1) is False
        )
        assert policy.validate_key("host-beta", "host-beta", new_key_2) is False
        assert len(policy.mismatches) == 2

        policy.apply_overrides()

        content = kh.read_text(encoding="utf-8")
        assert f"host-alpha ssh-ed25519 {blob_new_1}" in content
        assert f"host-beta ssh-ed25519 {blob_new_2}" in content

    async def test_apply_overrides_preserves_session_tofu_keys(
        self, tmp_path, key_a, key_b
    ):
        blob_a = _openssh_blob(key_a).split(maxsplit=1)[1]
        blob_b = _openssh_blob(key_b).split(maxsplit=1)[1]
        kh = tmp_path / "known_hosts"
        kh.write_text(
            f"stale-host ssh-ed25519 {blob_a}\n",
            encoding="utf-8",
        )
        policy = HostKeyPolicy(known_hosts_path=kh)
        tofu_key = asyncssh.generate_private_key("ssh-ed25519")
        blob_tofu = _openssh_blob(tofu_key).split(maxsplit=1)[1]

        assert policy.validate_key("tofu-host", "tofu-host", tofu_key) is True
        assert policy.validate_key("stale-host", "stale-host", key_b) is False

        policy.apply_overrides()

        content = kh.read_text(encoding="utf-8")
        assert f"tofu-host ssh-ed25519 {blob_tofu}" in content
        assert f"stale-host ssh-ed25519 {blob_b}" in content

    async def test_apply_overrides_replaces_hashed_entry(
        self, tmp_path, key_a, key_b
    ):
        import base64
        import hashlib
        import hmac as hmac_mod

        salt = b"0123456789abcdef"[:16]
        digest = hmac_mod.new(salt, b"hashed-host", hashlib.sha1).digest()
        hashed = (
            "|1|"
            + base64.b64encode(salt).decode()
            + "|"
            + base64.b64encode(digest).decode()
        )
        blob_a = _openssh_blob(key_a).split(maxsplit=1)[1]
        blob_b = _openssh_blob(key_b).split(maxsplit=1)[1]

        kh = tmp_path / "known_hosts"
        kh.write_text(f"{hashed} ssh-ed25519 {blob_a}\n", encoding="utf-8")

        policy = HostKeyPolicy(known_hosts_path=kh)
        assert policy.validate_key("hashed-host", "hashed-host", key_b) is False
        policy.apply_overrides()

        content = kh.read_text(encoding="utf-8")
        assert hashed not in content
        assert "hashed-host" not in content
        assert f"ssh-ed25519 {blob_b}" in content
        assert "|1|" in content
        # Reloading from disk must still verify the re-hashed entry cleanly.
        reloaded = HostKeyPolicy(known_hosts_path=kh)
        assert (
            reloaded.validate_key("hashed-host", "hashed-host", key_b) is True
        )
        assert (
            reloaded.validate_key("hashed-host", "hashed-host", key_a) is False
        )

    async def test_known_hosts_permissions_and_symlink_preservation(
        self, tmp_path, key_a, key_b
    ):
        """New ~/.ssh dir uses 0o700, known_hosts uses 0o600, and symlinks stay intact."""
        import os
        import stat

        # 1. Brand-new parent directory + file created by TOFU
        ssh_dir = tmp_path / "new_ssh"
        kh = ssh_dir / "known_hosts"
        policy = HostKeyPolicy(known_hosts_path=kh)
        assert policy.validate_key("h1", "h1", key_a) is True
        if os.name == "posix":
            assert stat.S_IMODE(ssh_dir.stat().st_mode) == 0o700
            assert stat.S_IMODE(kh.stat().st_mode) == 0o600

        # 2. Symlinked known_hosts stays a symlink and preserves target mode
        dotfiles_dir = tmp_path / "dotfiles"
        dotfiles_dir.mkdir()
        real_kh = dotfiles_dir / "known_hosts"
        real_kh.write_text(
            f"sym-host {_openssh_blob(key_a)}\n", encoding="utf-8"
        )
        if os.name == "posix":
            os.chmod(real_kh, 0o640)
        link_kh = tmp_path / "linked_known_hosts"
        link_kh.symlink_to(real_kh)

        sym_policy = HostKeyPolicy(known_hosts_path=link_kh)
        assert sym_policy.validate_key("sym-host", "sym-host", key_b) is False
        sym_policy.apply_overrides()

        assert link_kh.is_symlink()
        assert link_kh.resolve() == real_kh.resolve()
        assert _openssh_blob(key_b) in real_kh.read_text(encoding="utf-8")
        if os.name == "posix":
            assert stat.S_IMODE(real_kh.stat().st_mode) == 0o640

    async def test_override_pins_to_confirmed_key_and_rejects_third_key(
        self, known_hosts_file, key_a, key_b
    ):
        """Post-override validation must accept only the confirmed key."""
        key_c = asyncssh.generate_private_key("ssh-ed25519")
        policy = HostKeyPolicy(known_hosts_path=known_hosts_file)
        assert policy.validate_key("web-01", "web-01", key_b) is False
        assert len(policy.mismatches) == 1

        policy.apply_overrides()

        assert policy.validate_key("web-01", "web-01", key_b) is True
        assert not policy.mismatches
        assert policy.validate_key("web-01", "web-01", key_c) is False
        assert len(policy.mismatches) == 1
        assert policy.mismatches[0].entry == "web-01"
        assert policy.mismatches[0].new_blob == _openssh_blob(key_c)


class TestClientFactory:
    async def test_factory_wires_validation_hook(self, tmp_path, key_a, key_b):
        policy = HostKeyPolicy(known_hosts_path=tmp_path / "kh")
        factory = make_client_factory(policy, "some-host", "some-host")
        client = factory()
        assert (
            client.validate_host_public_key("some-host", "1.2.3.4", 22, key_a)
            is True
        )  # TOFU on first sight
        # Second connection sees a different key -> rejected.
        client_two = factory()
        assert (
            client_two.validate_host_public_key(
                "some-host", "1.2.3.4", 22, key_b
            )
            is False
        )


async def test_retry_connect_raises_fast_on_mismatch(tmp_path, key_a):
    """A recorded mismatch must abort retries immediately."""
    from unittest.mock import patch

    from ananta.ssh import retry_connect

    kh = tmp_path / "known_hosts"
    blob = key_a.export_public_key("openssh").decode().strip()
    kh.write_text(f"10.0.0.9 {blob}\n", encoding="utf-8")

    calls = {"n": 0}
    wrong_key = asyncssh.generate_private_key("ssh-ed25519")

    async def fake_connect(**kwargs):
        calls["n"] += 1
        # Simulate asyncssh invoking the client's validation hook.
        client = kwargs["client_factory"]()
        assert (
            client.validate_host_public_key(
                "10.0.0.9", "10.0.0.9", 22, wrong_key
            )
            is False
        )
        raise asyncssh.Error(code=1, reason="host key verification failed")

    with (
        patch("ananta.ssh.asyncssh.connect", side_effect=fake_connect),
        pytest.raises(HostKeyChangedError),
    ):
        await retry_connect(
            ip_address="10.0.0.9",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=1,
            max_retries=3,
            policy=HostKeyPolicy(known_hosts_path=kh),
        )
    assert calls["n"] == 1  # no retries on deterministic security failure


async def test_retry_connect_unrelated_host_mismatch_does_not_blame_current_host(
    tmp_path,
):
    """A mismatch on another host in the shared policy must not abort this host."""
    from unittest.mock import patch

    kh = tmp_path / "known_hosts"
    kh.write_text("", encoding="utf-8")
    policy = HostKeyPolicy(known_hosts_path=kh)

    calls = {"n": 0}

    async def fake_connect(**kwargs):
        calls["n"] += 1
        # Another host encounters a mismatch concurrently:
        policy._mismatches.append(
            MismatchRecord(
                entry="10.0.0.99",
                old_fingerprint="old",
                new_fingerprint="new",
                new_blob="blob",
            )
        )
        raise asyncssh.PermissionDenied(reason="Authentication failed")

    with (
        patch("ananta.ssh.asyncssh.connect", side_effect=fake_connect),
        pytest.raises(ConnectionError, match="Authentication failed"),
    ):
        await retry_connect(
            ip_address="10.0.0.9",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=1,
            max_retries=1,
            policy=policy,
        )
    assert (
        calls["n"] == 2
    )  # Retried because it was an auth error, not this host's mismatch


async def test_retry_connect_shared_entry_fails_fast(tmp_path, key_a):
    """Two names sharing one ip:port must still fail fast on mismatch."""
    from unittest.mock import patch

    from ananta.ssh import retry_connect

    kh = tmp_path / "known_hosts"
    blob = key_a.export_public_key("openssh").decode().strip()
    kh.write_text(f"10.0.0.9 {blob}\n", encoding="utf-8")
    policy = HostKeyPolicy(known_hosts_path=kh)
    wrong_key = asyncssh.generate_private_key("ssh-ed25519")

    calls = {"n": 0}

    async def fake_connect(**kwargs):
        calls["n"] += 1
        client = kwargs["client_factory"]()
        assert (
            client.validate_host_public_key(
                "10.0.0.9", "10.0.0.9", 22, wrong_key
            )
            is False
        )
        raise asyncssh.Error(code=1, reason="host key verification failed")

    # First alias records the mismatch.
    with (
        patch("ananta.ssh.asyncssh.connect", side_effect=fake_connect),
        pytest.raises(HostKeyChangedError),
    ):
        await retry_connect(
            ip_address="10.0.0.9",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=1,
            max_retries=3,
            policy=policy,
        )
    assert calls["n"] == 1
    # Second alias for the same ip:port sees the existing record and
    # must also fail fast instead of retrying a deterministic failure.
    calls["n"] = 0
    with (
        patch("ananta.ssh.asyncssh.connect", side_effect=fake_connect),
        pytest.raises(HostKeyChangedError),
    ):
        await retry_connect(
            ip_address="10.0.0.9",
            ssh_port=22,
            username="user",
            client_keys=["/key"],
            timeout=1,
            max_retries=3,
            policy=policy,
        )
    assert calls["n"] == 1


async def test_mismatch_record_refreshes_to_latest_key(tmp_path, key_a):
    """A second different key updates the existing mismatch record."""
    key_b = asyncssh.generate_private_key("ssh-ed25519")
    key_c = asyncssh.generate_private_key("ssh-ed25519")
    kh = tmp_path / "known_hosts"
    blob = _openssh_blob(key_a).split(maxsplit=1)[1]
    kh.write_text(f"refresh-host ssh-ed25519 {blob}\n", encoding="utf-8")
    policy = HostKeyPolicy(known_hosts_path=kh)
    assert policy.validate_key("refresh-host", "refresh-host", key_b) is False
    assert len(policy.mismatches) == 1
    assert policy.mismatches[0].new_blob == _openssh_blob(key_b)
    assert policy.validate_key("refresh-host", "refresh-host", key_c) is False
    assert len(policy.mismatches) == 1
    assert policy.mismatches[0].new_blob == _openssh_blob(key_c)


class TestAgainstRealSSHServer:
    """End-to-end tests against a live in-process asyncssh server.

    These guard the actual wiring between asyncssh and the policy hook —
    a previous regression had known_hosts=None silently bypassing
    validate_host_public_key entirely.
    """

    @staticmethod
    async def start_server(tmp_path):
        server_key_path = str(tmp_path / "server_key")
        server_key = asyncssh.generate_private_key("ssh-ed25519")
        server_key.write_private_key(server_key_path)

        class Server(asyncssh.SSHServer):
            def begin_auth(self, username):
                return False  # No auth required for these tests

        return (
            await asyncssh.create_server(
                Server, "127.0.0.1", 0, server_host_keys=[server_key_path]
            ),
            server_key,
        )

    async def test_unknown_host_is_tofu_appended(self, tmp_path):
        from ananta.ssh import _close_ssh_connection

        server, _ = await self.start_server(tmp_path)
        port = server.sockets[0].getsockname()[1]
        kh = tmp_path / "known_hosts"
        policy = HostKeyPolicy(known_hosts_path=kh)

        conn = await retry_connect(
            ip_address="127.0.0.1",
            ssh_port=port,
            username="u",
            client_keys=[],
            timeout=5,
            max_retries=0,
            policy=policy,
        )
        await _close_ssh_connection(conn)
        server.close()

        assert kh.exists(), "TOFU must persist the new host key"
        content = kh.read_text(encoding="utf-8")
        assert "127.0.0.1" in content
        assert len(policy.added_keys) == 1
        # Non-default port entries use the [host]:port form.
        assert policy.added_keys[0][0].startswith("[127.0.0.1]:")

    async def test_mismatch_refuses_connection_without_retry(self, tmp_path):
        server, _server_key = await self.start_server(tmp_path)
        port = server.sockets[0].getsockname()[1]

        # Seed known_hosts with a DIFFERENT key than the real server's.
        other = asyncssh.generate_private_key("ssh-ed25519")
        kh = tmp_path / "known_hosts"
        blob = other.export_public_key("openssh").decode().strip()
        kh.write_text(f"[127.0.0.1]:{port} {blob}\n", encoding="utf-8")

        policy = HostKeyPolicy(known_hosts_path=kh)
        with pytest.raises(HostKeyChangedError):
            await retry_connect(
                ip_address="127.0.0.1",
                ssh_port=port,
                username="u",
                client_keys=[],
                timeout=5,
                max_retries=3,  # Would mask the failure if it retried
                policy=policy,
            )
        # The mismatched key must not have been persisted.
        assert kh.read_text(encoding="utf-8") == f"[127.0.0.1]:{port} {blob}\n"


async def test_non_utf8_comment_preserves_valid_known_hosts_entries_and_rewrite(
    tmp_path, key_a, key_b
):
    """Non-UTF-8 bytes in known_hosts must not disable checking or wipe the file."""
    kh = tmp_path / "known_hosts"
    blob_a = _openssh_blob(key_a).encode("ascii")
    blob_b = _openssh_blob(key_b).encode("ascii")
    kh.write_bytes(
        b"# caf\xe9 comment\n"
        + b"keep-host "
        + blob_a
        + b"\n"
        + b"web-01 "
        + blob_a
        + b"\n"
        + b"\xff\n"
    )
    policy = HostKeyPolicy(known_hosts_path=kh)
    # Matching key succeeds, mismatched key fails (no fail-open TOFU).
    assert policy.validate_key("keep-host", "keep-host", key_a) is True
    assert policy.validate_key("web-01", "web-01", key_b) is False
    assert len(policy.mismatches) == 1

    # Overriding web-01 preserves keep-host and the raw non-UTF-8 lines.
    policy.apply_overrides()
    rewritten = kh.read_bytes()
    assert b"# caf\xe9 comment\n" in rewritten
    assert b"\xff\n" in rewritten
    assert b"keep-host " + blob_a in rewritten
    assert b"web-01 " + blob_b in rewritten


async def test_revoked_key_is_always_rejected_and_cannot_be_overridden(
    tmp_path, key_a, key_b
):
    """Keys marked @revoked in known_hosts are always rejected and non-overridable."""
    kh = tmp_path / "known_hosts"
    blob_a = _openssh_blob(key_a)
    blob_b = _openssh_blob(key_b)
    kh.write_text(
        f"@revoked * {blob_a}\n" f"known-host {blob_b}\n",
        encoding="utf-8",
    )
    policy = HostKeyPolicy(known_hosts_path=kh)

    # Unknown host presenting a revoked key must be rejected (no TOFU).
    assert policy.validate_key("new-host", "new-host", key_a) is False
    assert len(policy.mismatches) == 1
    assert policy.mismatches[0].old_fingerprint == "(revoked key)"
    assert policy.mismatches[0].revoked is True
    assert not policy.added_keys

    # Known host presenting the revoked key is also rejected.
    assert policy.validate_key("known-host", "known-host", key_a) is False

    # apply_overrides() must refuse to override revoked keys.
    policy.apply_overrides()
    assert len(policy.mismatches) == 2
    assert policy.validate_key("new-host", "new-host", key_a) is False
    content = kh.read_text(encoding="utf-8")
    assert f"new-host {blob_a}" not in content
    assert f"@revoked * {blob_a}" in content


async def test_server_with_host_certificate_falls_back_to_plain_host_key(
    tmp_path,
):
    """TOFU connects cleanly to servers that offer both a HostCertificate and plain key."""
    from ananta.ssh import _close_ssh_connection

    ca_key = asyncssh.generate_private_key("ssh-ed25519")
    host_key_ed = asyncssh.generate_private_key("ssh-ed25519")
    host_key_rsa = asyncssh.generate_private_key("ssh-rsa")
    cert = ca_key.generate_host_certificate(
        host_key_ed, "host-cert", principals=["127.0.0.1"]
    )

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return False

    server = await asyncssh.create_server(
        Server,
        "127.0.0.1",
        0,
        server_host_keys=[(host_key_ed, cert), host_key_rsa],
    )
    port = server.sockets[0].getsockname()[1]
    kh = tmp_path / "known_hosts"
    policy = HostKeyPolicy(known_hosts_path=kh)

    try:
        conn = await retry_connect(
            ip_address="127.0.0.1",
            ssh_port=port,
            username="u",
            client_keys=[],
            timeout=5,
            max_retries=0,
            policy=policy,
        )
        await _close_ssh_connection(conn)
    finally:
        server.close()

    assert len(policy.added_keys) == 1
    assert f"[127.0.0.1]:{port}" in kh.read_text(encoding="utf-8")


async def test_unreadable_known_hosts_fails_closed(tmp_path, key_a):
    """An unreadable known_hosts file must not trust new keys."""
    from unittest.mock import patch

    kh = tmp_path / "known_hosts"
    kh.write_text("seed ssh-ed25519 AAAA\n", encoding="utf-8")
    with patch(
        "pathlib.Path.read_bytes", side_effect=OSError(13, "Permission denied")
    ):
        policy = HostKeyPolicy(known_hosts_path=kh)
        assert policy.validate_key("newhost", "newhost", key_a) is False
        assert len(policy.mismatches) == 1
        assert not policy.added_keys


async def test_write_failure_does_not_report_added(tmp_path, key_a):
    """A TOFU key that cannot be persisted must not be reported as added."""
    from unittest.mock import patch

    kh = tmp_path / "known_hosts"
    kh.write_text("", encoding="utf-8")
    policy = HostKeyPolicy(known_hosts_path=kh)
    with patch("builtins.open", side_effect=OSError(13, "Denied")):
        assert policy.validate_key("h2", "h2", key_a) is True
        assert not policy.added_keys
    # Session trust still holds so the same key matches afterwards.
    assert policy.validate_key("h2", "h2", key_a) is True


async def test_parse_hashed_name_and_caching():
    """Verify that _parse_hashed_name parses valid hashes and handles malformed input."""
    import base64

    from ananta.host_keys import _hashed_match, _parse_hashed_name

    salt = b"0123456789abcdef"
    expected = b"expecteddigest12"
    b64_salt = base64.b64encode(salt).decode()
    b64_digest = base64.b64encode(expected).decode()
    valid_name = f"|1|{b64_salt}|{b64_digest}"

    parsed = _parse_hashed_name(valid_name)
    assert parsed is not None
    assert parsed[0] == salt
    assert parsed[1] == expected

    # Malformed names
    assert _parse_hashed_name("invalid") is None
    assert _parse_hashed_name("|1|invalid_b64==|short") is None
    assert _hashed_match("invalid", "host") is False


async def test_server_host_key_algs_excludes_sha1_rsa(tmp_path):
    """Recorded RSA host keys must offer SHA-2 signatures, never SHA-1 ssh-rsa."""
    rsa_key = asyncssh.generate_private_key("ssh-rsa")
    kh = tmp_path / "known_hosts"
    kh.write_text(
        f"rsa-host {_openssh_blob(rsa_key)}\n",
        encoding="utf-8",
    )
    policy = HostKeyPolicy(known_hosts_path=kh)
    algs = policy.server_host_key_algs("rsa-host", "rsa-host")
    assert algs is not None
    assert "rsa-sha2-256" in algs
    assert "rsa-sha2-512" in algs
    assert "ssh-rsa" not in algs
    assert "ssh-dss" not in algs


async def test_multi_key_known_hosts_prefers_ed25519_over_rsa(tmp_path):
    """When both RSA and Ed25519 keys are recorded, Ed25519 is offered first."""
    rsa_key = asyncssh.generate_private_key("ssh-rsa")
    ed_key = asyncssh.generate_private_key("ssh-ed25519")
    kh = tmp_path / "known_hosts"
    kh.write_text(
        f"multi-host {_openssh_blob(rsa_key)}\n"
        f"multi-host {_openssh_blob(ed_key)}\n",
        encoding="utf-8",
    )
    policy = HostKeyPolicy(known_hosts_path=kh)
    algs = policy.server_host_key_algs("multi-host", "multi-host")
    assert algs is not None
    assert algs[0] == "ssh-ed25519"
    assert algs.index("ssh-ed25519") < algs.index("rsa-sha2-256")
    assert algs.index("rsa-sha2-256") < algs.index("rsa-sha2-512")


async def test_tofu_negotiates_ed25519_ahead_of_rsa_on_dual_key_server(
    tmp_path,
):
    """TOFU must negotiate ssh-ed25519 even when a server lists RSA first."""
    from ananta.ssh import _close_ssh_connection

    rsa_key = asyncssh.generate_private_key("ssh-rsa")
    ed_key = asyncssh.generate_private_key("ssh-ed25519")

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return False

    server = await asyncssh.create_server(
        Server,
        "127.0.0.1",
        0,
        server_host_keys=[rsa_key, ed_key],
    )
    port = server.sockets[0].getsockname()[1]
    kh = tmp_path / "known_hosts"
    policy = HostKeyPolicy(known_hosts_path=kh)

    try:
        conn = await retry_connect(
            ip_address="127.0.0.1",
            ssh_port=port,
            username="u",
            client_keys=[],
            timeout=5,
            max_retries=0,
            policy=policy,
        )
        server_host_key = conn.get_server_host_key()
        assert server_host_key is not None
        assert server_host_key.get_algorithm() == "ssh-ed25519"
        await _close_ssh_connection(conn)
    finally:
        server.close()

    assert "ssh-ed25519" in kh.read_text(encoding="utf-8")

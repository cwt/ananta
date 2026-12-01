import os  # For os.path.join
from unittest.mock import patch

import pytest

from ananta.ssh import get_ssh_keys


def fake_expanduser(path: str) -> str:
    sep = os.path.sep
    if path.startswith("~" + sep) or path == "~":
        return path.replace("~", f"{sep}fake{sep}home", 1)
    if path.startswith("~/"):
        return path.replace("~/", f"{sep}fake{sep}home{sep}", 1)
    return path


# Use patch to mock os.path.exists and os.path.expanduser
@patch("ananta.ssh.os.path.exists")
@patch("ananta.ssh.os.path.expanduser", side_effect=fake_expanduser)
def test_get_ssh_keys(mock_expanduser, mock_exists, monkeypatch):
    """Tests the logic for selecting SSH keys."""
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)

    # --- Scenario 1: Specific key path provided ---
    assert get_ssh_keys(
        "/path/to/my/specific_key".replace("/", os.path.sep), None
    ) == ["/path/to/my/specific_key".replace("/", os.path.sep)]
    assert get_ssh_keys(
        "/another/key".replace("/", os.path.sep),
        "/default/key".replace("/", os.path.sep),
    ) == ["/another/key".replace("/", os.path.sep)]
    # Tilde expansion for specific key path
    assert get_ssh_keys("~/specific_key".replace("/", os.path.sep), None) == [
        os.path.join("/fake/home".replace("/", os.path.sep), "specific_key")
    ]
    # Ensure os.path.exists was not called in these cases
    assert not mock_exists.called

    # Reset mock calls for the next scenarios
    mock_exists.reset_mock()

    # --- Scenario 2: Host file specifies '#', default key provided ---
    assert get_ssh_keys(
        "#", "/path/to/default_key".replace("/", os.path.sep)
    ) == ["/path/to/default_key".replace("/", os.path.sep)]
    # Tilde expansion for default key
    assert get_ssh_keys("#", "~/default_key".replace("/", os.path.sep)) == [
        os.path.join("/fake/home".replace("/", os.path.sep), "default_key")
    ]
    assert not mock_exists.called

    mock_exists.reset_mock()

    # --- Scenario 3: Host file specifies '#', no default key, check common keys ---

    # Mock os.path.exists to simulate finding id_ed25519 first
    def exists_side_effect_ed25519(path):
        if path == "/fake/home/.ssh/id_ed25519".replace("/", os.path.sep):
            return True
        return False

    mock_exists.side_effect = exists_side_effect_ed25519
    expected_keys_ed25519 = [
        os.path.join("/fake/home/.ssh".replace("/", os.path.sep), "id_ed25519")
    ]
    mock_expanduser.reset_mock()
    assert get_ssh_keys("#", None) == expected_keys_ed25519
    # Check that expanduser was called for ~/.ssh and exists was called for id_ed25519
    mock_expanduser.assert_called_once_with("~/.ssh".replace("/", os.path.sep))
    mock_exists.assert_any_call(
        "/fake/home/.ssh/id_ed25519".replace("/", os.path.sep)
    )

    mock_exists.reset_mock()
    mock_expanduser.reset_mock()  # Reset call count

    # Mock os.path.exists to simulate finding only id_rsa
    def exists_side_effect_rsa(path):
        if path == "/fake/home/.ssh/id_rsa".replace("/", os.path.sep):
            return True
        return False

    mock_exists.side_effect = exists_side_effect_rsa
    expected_keys_rsa = [
        os.path.join("/fake/home/.ssh".replace("/", os.path.sep), "id_rsa")
    ]
    assert get_ssh_keys("#", None) == expected_keys_rsa
    mock_expanduser.assert_called_once_with("~/.ssh".replace("/", os.path.sep))
    mock_exists.assert_any_call(
        "/fake/home/.ssh/id_ed25519".replace("/", os.path.sep)
    )  # Checked first
    mock_exists.assert_any_call(
        "/fake/home/.ssh/id_rsa".replace("/", os.path.sep)
    )  # Then checked and found

    mock_exists.reset_mock()
    mock_expanduser.reset_mock()

    # Mock os.path.exists to simulate finding no common keys
    def exists_none(path):
        return False

    mock_exists.side_effect = exists_none
    with pytest.raises(ConnectionError, match="No SSH keys found"):
        get_ssh_keys("#", None)
    mock_expanduser.assert_called_once_with("~/.ssh".replace("/", os.path.sep))
    assert mock_exists.call_count == 3  # Checked ed25519, rsa, ecdsa (no dsa)
    checked_paths = [c.args[0] for c in mock_exists.call_args_list]
    assert not any(p.endswith("id_dsa") for p in checked_paths)

    # --- Scenario 4: key_path is None or empty string (should behave like '#') ---
    mock_exists.reset_mock()
    mock_expanduser.reset_mock()
    mock_exists.side_effect = exists_side_effect_ed25519  # Find ed25519 again
    assert get_ssh_keys(None, None) == expected_keys_ed25519
    assert get_ssh_keys("", None) == expected_keys_ed25519

    # --- Scenario 5: no keys on disk, but SSH_AUTH_SOCK is set (agent-only) ---
    mock_exists.reset_mock()
    mock_exists.side_effect = exists_none
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/ssh-agent.sock")
    assert get_ssh_keys("#", None) == []

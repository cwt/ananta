import asyncio
import unittest
from importlib.metadata import version
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from ananta.ananta import main, run_cli

# Mark all tests in this file as asyncio tests
pytestmark = pytest.mark.asyncio


@pytest.fixture
def mock_args():
    return MagicMock(
        host_file="hosts.csv",
        command=["uptime"],
        no_color=False,
        separate_output=False,
        host_tags=None,
        terminal_width=None,
        allow_empty_line=False,
        allow_cursor_control=False,
        version=False,
        default_key=None,
    )


@pytest.mark.asyncio
async def test_main_empty_hosts(tmp_path):
    p = tmp_path / "hosts.csv"
    p.write_text("", encoding="utf-8")
    with patch("ananta.ananta.get_hosts", return_value=([], 0)):
        await main(
            str(p),
            "uptime",
            local_display_width=80,
            separate_output=False,
            allow_empty_line=False,
            allow_cursor_control=False,
            default_key=None,
            color=True,
            host_tags=None,
        )
        # No tasks created, so main should exit cleanly


@patch("ananta.ananta.uvloop", None)
@patch("ananta.ananta.argparse.ArgumentParser.parse_args")
async def test_run_cli_no_args(mock_parse_args, capsys):
    mock_parse_args.return_value = MagicMock(
        host_file=None, command=[], version=False
    )
    with pytest.raises(SystemExit):
        run_cli()
    captured = capsys.readouterr()
    assert "usage:" in captured.out  # Help message printed


@patch("ananta.ananta.uvloop", None)
@patch("ananta.ananta.argparse.ArgumentParser.parse_args")
async def test_run_cli_version(mock_parse_args, capsys):
    mock_parse_args.return_value = MagicMock(version=True)
    with pytest.raises(SystemExit):
        run_cli()
    captured = capsys.readouterr()
    assert f"Ananta-{version('ananta')}" in captured.out


@patch("ananta.ananta._close_ssh_connection", new_callable=AsyncMock)
@patch("ananta.ananta.establish_ssh_connection", new_callable=AsyncMock)
@patch("ananta.ananta.execute", new_callable=AsyncMock)
@patch("ananta.ananta.print_output", new_callable=AsyncMock)
@patch("ananta.ananta.get_hosts")
@patch("ananta.ananta.asyncio.Queue")  # Mock asyncio.Queue
async def test_main_with_hosts_and_options(
    mock_queue_cls,
    mock_get_hosts,
    mock_print_output,
    mock_execute,
    mock_establish,
    mock_close,
):
    # Setup mock_get_hosts to return some hosts
    mock_hosts_data = [
        ("host1", "10.0.0.1", 22, "user1", "/key1", 5.0, 2),
        ("host2", "10.0.0.2", 2222, "user2", "#", 5.0, 2),
    ]
    mock_get_hosts.return_value = (
        mock_hosts_data,
        5,
    )  # (hosts_list, max_name_length)

    # Create plain AsyncMocks for q1 and q2, as their 'put' method will be an AsyncMock by default.
    q1, q2 = AsyncMock(), AsyncMock()
    # Ensure Queue() constructor returns our specific mocks in order
    mock_queue_cls.side_effect = [q1, q2]
    conn1, conn2 = MagicMock(), MagicMock()
    mock_establish.side_effect = [conn1, conn2]

    async def fake_execute(*args, **kwargs):
        queue = kwargs.get("output_queue")
        if queue is None and len(args) > 10:
            queue = args[10]
        if queue is not None:
            await queue.put(None)

    mock_execute.side_effect = fake_execute

    await main(
        host_file="dummy_hosts.toml",
        ssh_command="ls -l",
        local_display_width=100,
        separate_output=True,
        allow_empty_line=True,
        allow_cursor_control=True,  # This will be passed to print_output
        default_key="/default.key",
        color=False,
        host_tags="test,prod",
    )

    mock_get_hosts.assert_called_once_with("dummy_hosts.toml", "test,prod")

    assert mock_print_output.call_count == len(mock_hosts_data)
    assert mock_execute.call_count == len(mock_hosts_data)

    # Check print_output calls, including allow_cursor_control=True
    mock_print_output.assert_any_call(
        "host1", 5, True, True, True, unittest.mock.ANY, q1, False
    )
    mock_print_output.assert_any_call(
        "host2", 5, True, True, True, unittest.mock.ANY, q2, False
    )

    # Check execute calls
    mock_execute.assert_any_call(
        "host1",
        "10.0.0.1",
        22,
        "user1",
        "/key1",
        "ls -l",
        5,
        100,
        True,
        "/default.key",
        q1,
        False,
        5.0,
        2,
        conn=ANY,
    )
    mock_execute.assert_any_call(
        "host2",
        "10.0.0.2",
        2222,
        "user2",
        "#",
        "ls -l",
        5,
        100,
        True,
        "/default.key",
        q2,
        False,
        5.0,
        2,
        conn=ANY,
    )

    assert mock_execute.call_args.kwargs["conn"] == conn2
    calls = {c.args[0]: c for c in mock_execute.call_args_list}
    assert calls["host1"].kwargs["conn"] == conn1
    assert calls["host2"].kwargs["conn"] == conn2

    q1.put.assert_called_with(None)
    q2.put.assert_called_with(None)


@patch("ananta.ananta.establish_ssh_connection", new_callable=AsyncMock)
@patch("ananta.ananta.execute", new_callable=AsyncMock)
@patch("ananta.ananta.print_output", new_callable=AsyncMock)
@patch("ananta.ananta.get_hosts")
@patch("ananta.ananta.asyncio.Queue")
async def test_main_signals_printers_when_execute_raises(
    mock_queue_cls,
    mock_get_hosts,
    mock_print_output,
    mock_execute,
    mock_establish,
):
    """Regression: an unexpected exception escaping execute() must not leave
    print tasks hanging. End-of-output sentinels must still be delivered and
    printing tasks awaited before the error propagates."""
    hosts_data = [("host1", "10.0.0.1", 22, "user1", "/key1", 5.0, 2)]
    mock_get_hosts.return_value = (hosts_data, 5)
    mock_establish.return_value = MagicMock(name="conn")

    q1 = MagicMock()
    q1.put = AsyncMock()
    mock_queue_cls.side_effect = [q1]

    async def fake_execute(*args, **kwargs):
        queue = kwargs.get("output_queue")
        if queue is None and len(args) > 10:
            queue = args[10]
        if queue is not None:
            await queue.put(None)
        raise OSError("unexpected failure")

    mock_execute.side_effect = fake_execute

    with pytest.raises(OSError):
        await main(
            host_file="hosts.toml",
            ssh_command="uptime",
            local_display_width=80,
            separate_output=False,
            allow_empty_line=False,
            allow_cursor_control=False,
            default_key=None,
            color=True,
            host_tags=None,
        )

    # The sentinel must have been queued despite the failure.
    q1.put.assert_called_with(None)
    # Printing tasks must have been started and completed (gathered).
    mock_print_output.assert_called_once()


# ---------------------------------------------------------------------------
# Host-key verification gate (pre-flight phase)
# ---------------------------------------------------------------------------


async def _make_verified_session(monkeypatch, tmp_path, mismatch_host=None):
    """Wire main() to a controlled environment.

    Returns (policy, mocks dict). If mismatch_host is set, connections to it
    record a mismatch into the policy and raise HostKeyChangedError; on the
    second attempt for the same host they succeed (override path).
    """
    from unittest.mock import AsyncMock, MagicMock, patch

    from ananta.host_keys import (
        HostKeyChangedError,
        HostKeyPolicy,
        MismatchRecord,
    )

    kh = tmp_path / "known_hosts"
    policy = HostKeyPolicy(known_hosts_path=kh)
    attempts = {}
    conns = {"ok": MagicMock(name="conn")}

    async def fake_establish(
        ip, port, user, key_path, dflt, timeout, retries, pol
    ):
        if mismatch_host and ip == mismatch_host:
            attempts[ip] = attempts.get(ip, 0) + 1
            if attempts[ip] == 1:
                pol.mismatches.append(
                    MismatchRecord(
                        entry=ip,
                        old_fingerprint="SHA256:OLD",
                        new_fingerprint="SHA256:NEW",
                        new_blob="ssh-ed25519 NEWBLOB",
                    )
                )
                raise HostKeyChangedError(f"HOST KEY MISMATCH for {ip}")
            return conns["ok"]
        return conns["ok"]

    def mock_create_policy(**_kwargs):
        return policy

    monkeypatch.setattr("ananta.ananta._create_policy", mock_create_policy)
    establish_mock = AsyncMock(side_effect=fake_establish)
    monkeypatch.setattr(
        "ananta.ananta.establish_ssh_connection", establish_mock
    )

    hosts = [("web-01", "192.0.2.1", 22, "u", "#", 5.0, 2)]
    if mismatch_host:
        hosts.append(("bad-01", mismatch_host, 22, "u", "#", 5.0, 2))

    get_hosts = MagicMock(return_value=(hosts, 6))
    monkeypatch.setattr("ananta.ananta.get_hosts", get_hosts)
    print_output = AsyncMock()
    monkeypatch.setattr("ananta.ananta.print_output", print_output)
    execute_mock = AsyncMock()
    monkeypatch.setattr("ananta.ananta.execute", execute_mock)
    queues = [AsyncMock(), AsyncMock()] if len(hosts) > 1 else [AsyncMock()]
    queue_cls = MagicMock(side_effect=queues)
    monkeypatch.setattr("ananta.ananta.asyncio.Queue", queue_cls)

    async def run_main(override=False, confirm_answer="CONFIRM"):
        with patch(
            "builtins.input",
            return_value=confirm_answer,
        ):
            await main(
                host_file="hosts.csv",
                ssh_command="uptime",
                local_display_width=100,
                separate_output=False,
                allow_empty_line=False,
                allow_cursor_control=False,
                default_key=None,
                color=False,
                host_tags=None,
                override_mismatched_keys=override,
            )

    return policy, {
        "execute": execute_mock,
        "print_output": print_output,
        "queues": queue_cls.return_value,
        "run_main": run_main,
    }


async def test_main_aborts_on_host_key_mismatch(monkeypatch, tmp_path, capsys):
    """Any mismatch stops the batch before a single command executes."""
    _, m = await _make_verified_session(
        monkeypatch, tmp_path, mismatch_host="192.0.2.9"
    )
    with pytest.raises(SystemExit) as excinfo:
        await m["run_main"]()
    assert excinfo.value.code == 3
    out = capsys.readouterr().out
    assert "HOST KEY MISMATCH DETECTED" in out
    assert "SHA256:OLD" in out and "SHA256:NEW" in out
    # No command ever dispatched.
    m["execute"].assert_not_called()


async def test_main_override_confirmed_replaces_and_continues(
    monkeypatch, tmp_path
):
    """Typing CONFIRM re-trusts the key, reconnects, and runs everywhere."""
    _, m = await _make_verified_session(
        monkeypatch, tmp_path, mismatch_host="192.0.2.9"
    )
    await m["run_main"](override=True, confirm_answer="CONFIRM")

    called_hosts = {c.args[0] for c in m["execute"].call_args_list}
    assert called_hosts == {"web-01", "bad-01"}


async def test_main_override_declined_aborts(monkeypatch, tmp_path):
    """Anything other than an exact all-caps CONFIRM aborts."""
    _, m = await _make_verified_session(
        monkeypatch, tmp_path, mismatch_host="192.0.2.9"
    )
    with pytest.raises(SystemExit) as excinfo:
        await m["run_main"](override=True, confirm_answer="confirm")
    assert excinfo.value.code == 3
    m["execute"].assert_not_called()


async def test_main_override_aborts_if_reconnect_mismatches_again(
    monkeypatch, tmp_path, capsys
):
    """A new host-key mismatch during post-override reconnect must abort."""
    from ananta.host_keys import (
        HostKeyChangedError,
        HostKeyPolicy,
        MismatchRecord,
    )

    kh = tmp_path / "known_hosts"
    policy = HostKeyPolicy(known_hosts_path=kh)
    attempts = {"count": 0}
    ok_conn = MagicMock(name="conn")
    ok_conn.is_closed.return_value = True

    async def fake_establish(
        ip, port, user, key_path, dflt, timeout, retries, pol
    ):
        if ip == "192.0.2.9":
            attempts["count"] += 1
            if attempts["count"] == 1:
                pol.mismatches.append(
                    MismatchRecord(
                        entry=ip,
                        old_fingerprint="SHA256:KEY_A",
                        new_fingerprint="SHA256:KEY_B",
                        new_blob="ssh-ed25519 KEYB",
                    )
                )
            else:
                pol.mismatches.append(
                    MismatchRecord(
                        entry=ip,
                        old_fingerprint="SHA256:KEY_B",
                        new_fingerprint="SHA256:KEY_C",
                        new_blob="ssh-ed25519 KEYC",
                    )
                )
            raise HostKeyChangedError(f"HOST KEY MISMATCH for {ip}")
        return ok_conn

    def mock_create_policy(**_kwargs):
        return policy

    monkeypatch.setattr("ananta.ananta._create_policy", mock_create_policy)
    monkeypatch.setattr(
        "ananta.ananta.establish_ssh_connection",
        AsyncMock(side_effect=fake_establish),
    )
    hosts = [
        ("web-01", "192.0.2.1", 22, "u", "#", 5.0, 2),
        ("bad-01", "192.0.2.9", 22, "u", "#", 5.0, 2),
    ]
    monkeypatch.setattr(
        "ananta.ananta.get_hosts", MagicMock(return_value=(hosts, 6))
    )
    monkeypatch.setattr("ananta.ananta.print_output", AsyncMock())
    execute_mock = AsyncMock()
    monkeypatch.setattr("ananta.ananta.execute", execute_mock)
    monkeypatch.setattr(
        "ananta.ananta.asyncio.Queue",
        MagicMock(side_effect=[AsyncMock(), AsyncMock()]),
    )

    with (
        patch("builtins.input", return_value="CONFIRM"),
        pytest.raises(SystemExit) as excinfo,
    ):
        await main(
            host_file="hosts.csv",
            ssh_command="uptime",
            local_display_width=100,
            separate_output=False,
            allow_empty_line=False,
            allow_cursor_control=False,
            default_key=None,
            color=False,
            host_tags=None,
            override_mismatched_keys=True,
        )

    assert excinfo.value.code == 3
    execute_mock.assert_not_called()
    out = capsys.readouterr().out
    assert "SHA256:KEY_C" in out


async def test_main_reports_added_keys_after_session(
    monkeypatch, tmp_path, capsys
):
    """TOFU additions are summarized once, after the whole session."""
    from ananta.host_keys import HostKeyPolicy

    kh = tmp_path / "known_hosts"
    policy = HostKeyPolicy(known_hosts_path=kh)
    policy._added.append(("new-host", "SHA256:FPR"))

    def mock_create_policy(**_kwargs):
        return policy

    monkeypatch.setattr("ananta.ananta._create_policy", mock_create_policy)
    monkeypatch.setattr(
        "ananta.ananta.establish_ssh_connection",
        AsyncMock(return_value=MagicMock()),
    )
    monkeypatch.setattr(
        "ananta.ananta.get_hosts",
        MagicMock(
            return_value=([("n1", "192.0.2.50", 22, "u", "#", 5.0, 2)], 2)
        ),
    )
    monkeypatch.setattr("ananta.ananta.print_output", AsyncMock())
    monkeypatch.setattr("ananta.ananta.execute", AsyncMock())
    monkeypatch.setattr(
        "ananta.ananta.asyncio.Queue", MagicMock(return_value=AsyncMock())
    )

    await main(
        host_file="hosts.csv",
        ssh_command="uptime",
        local_display_width=80,
        separate_output=False,
        allow_empty_line=False,
        allow_cursor_control=False,
        default_key=None,
        color=False,
        host_tags=None,
    )

    out = capsys.readouterr().out
    assert "Added 1 new host key(s)" in out
    assert "new-host (SHA256:FPR)" in out


async def test_main_unreachable_host_reported_once_and_not_executed(
    monkeypatch, tmp_path
):
    """Hosts failing connection in Phase 1 must not be executed or duplicated."""
    from ananta.host_keys import HostKeyPolicy

    kh = tmp_path / "known_hosts"
    policy = HostKeyPolicy(known_hosts_path=kh)

    def dummy_create_policy(**kwargs):
        return policy

    monkeypatch.setattr("ananta.ananta._create_policy", dummy_create_policy)

    hosts_data = [
        ("dead-host", "192.0.2.1", 22, "u1", "#", 5.0, 2),
        ("live-host", "192.0.2.2", 22, "u2", "#", 5.0, 2),
    ]
    monkeypatch.setattr(
        "ananta.ananta.get_hosts", MagicMock(return_value=(hosts_data, 9))
    )

    live_conn = MagicMock(name="live_conn")

    async def fake_establish(
        ip, port, user, key_path, dflt, timeout, retries, pol
    ):
        if ip == "192.0.2.1":
            raise ConnectionError("Host down")
        return live_conn

    monkeypatch.setattr(
        "ananta.ananta.establish_ssh_connection",
        AsyncMock(side_effect=fake_establish),
    )

    q_dead, q_live = AsyncMock(), AsyncMock()
    monkeypatch.setattr(
        "ananta.ananta.asyncio.Queue", MagicMock(side_effect=[q_dead, q_live])
    )
    monkeypatch.setattr("ananta.ananta.print_output", AsyncMock())
    mock_execute = AsyncMock()
    monkeypatch.setattr("ananta.ananta.execute", mock_execute)

    await main(
        host_file="hosts.csv",
        ssh_command="uptime",
        local_display_width=80,
        separate_output=False,
        allow_empty_line=False,
        allow_cursor_control=False,
        default_key=None,
        color=False,
        host_tags=None,
    )

    # execute must only be called for live-host
    mock_execute.assert_called_once()
    assert mock_execute.call_args[0][0] == "live-host"

    # dead-host error reported exactly once
    error_calls = [
        call
        for call in q_dead.put.call_args_list
        if "Error connecting to dead-host" in str(call)
    ]
    assert len(error_calls) == 1
    assert "Host down" in str(error_calls[0])


@pytest.mark.asyncio
async def test_main_exits_when_no_host_connects(monkeypatch, tmp_path):
    """When every host fails to connect, the batch must exit non-zero."""
    from ananta.ananta import main
    from ananta.host_keys import HostKeyPolicy

    kh = tmp_path / "known_hosts"
    policy = HostKeyPolicy(known_hosts_path=kh)
    monkeypatch.setattr("ananta.ananta._create_policy", lambda **kwargs: policy)
    hosts_data = [
        ("dead-1", "192.0.2.1", 22, "u1", "#", 5.0, 2),
        ("dead-2", "192.0.2.2", 22, "u2", "#", 5.0, 2),
    ]
    monkeypatch.setattr(
        "ananta.ananta.get_hosts", MagicMock(return_value=(hosts_data, 6))
    )
    monkeypatch.setattr(
        "ananta.ananta.establish_ssh_connection",
        AsyncMock(side_effect=ConnectionError("Host down")),
    )
    monkeypatch.setattr("ananta.ananta.print_output", AsyncMock())
    monkeypatch.setattr("ananta.ananta.execute", AsyncMock())
    with pytest.raises(SystemExit) as excinfo:
        await main(
            host_file="hosts.csv",
            ssh_command="uptime",
            local_display_width=80,
            separate_output=False,
            allow_empty_line=False,
            allow_cursor_control=False,
            default_key=None,
            color=False,
            host_tags=None,
        )
    assert excinfo.value.code == 2


@pytest.mark.asyncio
async def test_open_connection_cancelled():
    """Test that connection cancellation re-raises CancelledError."""
    from ananta.ananta import _open_connection

    q = AsyncMock()
    with patch(
        "ananta.ananta.establish_ssh_connection",
        side_effect=asyncio.CancelledError,
    ):
        with pytest.raises(asyncio.CancelledError):
            await _open_connection(
                ("h1", "127.0.0.1", 22, "u", "#", 5.0, 2),
                None,
                q,
                MagicMock(),
            )


@pytest.mark.asyncio
async def test_open_connection_sets_keepalive():
    """Pre-flight connections must enable TCP keepalive like the TUI."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from ananta.ananta import _open_connection

    mock_conn = MagicMock()
    with patch(
        "ananta.ananta.establish_ssh_connection",
        new_callable=AsyncMock,
        return_value=mock_conn,
    ):
        result = await _open_connection(
            ("h1", "127.0.0.1", 22, "u", "#", 5.0, 2),
            None,
            AsyncMock(),
            MagicMock(),
        )
    assert result is mock_conn
    mock_conn.set_keepalive.assert_called_once_with(interval=30, count_max=3)


@pytest.mark.asyncio
async def test_main_enforces_concurrency_limit_and_bounded_queues(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """main() must create bounded output queues and cap concurrent handshakes."""
    from ananta.ananta import DEFAULT_OUTPUT_QUEUE_SIZE
    from ananta.host_keys import HostKeyPolicy

    monkeypatch.setattr("ananta.ananta.DEFAULT_CONCURRENCY", 2)
    kh = tmp_path / "known_hosts"
    policy = HostKeyPolicy(known_hosts_path=kh)

    def mock_create_policy(**_kwargs):
        return policy

    monkeypatch.setattr("ananta.ananta._create_policy", mock_create_policy)

    hosts_data = [
        (f"h{i}", f"192.0.2.{i}", 22, "u", "#", 5.0, 0) for i in range(1, 7)
    ]
    monkeypatch.setattr(
        "ananta.ananta.get_hosts", MagicMock(return_value=(hosts_data, 2))
    )

    active = {"now": 0, "peak": 0}
    seen_maxsizes: list[int] = []

    async def fake_establish(*_args, **_kwargs):
        active["now"] += 1
        active["peak"] = max(active["peak"], active["now"])
        await asyncio.sleep(0.01)
        active["now"] -= 1
        conn = MagicMock()
        conn.is_closed.return_value = True
        return conn

    async def fake_execute(
        host_name,
        ip_address,
        ssh_port,
        username,
        key_path,
        ssh_command,
        max_name_length,
        local_display_width,
        separate_output,
        default_key,
        output_queue,
        color,
        timeout,
        retries,
        conn=None,
    ):
        seen_maxsizes.append(output_queue.maxsize)
        await output_queue.put(None)

    monkeypatch.setattr(
        "ananta.ananta.establish_ssh_connection", fake_establish
    )
    monkeypatch.setattr("ananta.ananta.execute", fake_execute)
    monkeypatch.setattr("ananta.ananta.print_output", AsyncMock())

    await main(
        host_file="hosts.csv",
        ssh_command="uptime",
        local_display_width=80,
        separate_output=False,
        allow_empty_line=False,
        allow_cursor_control=False,
        default_key=None,
        color=False,
        host_tags=None,
    )

    assert active["peak"] <= 2
    assert seen_maxsizes == [DEFAULT_OUTPUT_QUEUE_SIZE] * 6

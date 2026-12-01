import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import asyncssh
import pytest
import urwid

from ananta.tui import AnantaUrwidTUI

# Mark all tests in this file as TUI tests
pytestmark = pytest.mark.tui


@pytest.fixture
def mock_tui():
    """Fixture to create a mocked AnantaUrwidTUI instance for testing."""
    with patch("ananta.tui.get_hosts") as mock_get_hosts:
        mock_hosts_data = [("host-1", "10.0.0.1", 22, "user1", "/key1", 5.0, 2)]
        mock_get_hosts.return_value = (mock_hosts_data, 6)

        tui = AnantaUrwidTUI(
            host_file="dummy.csv",
            initial_command=None,
            host_tags=None,
            default_key=None,
            separate_output=False,
            allow_empty_line=True,
        )

        tui.output_walker = MagicMock(spec=urwid.SimpleFocusListWalker)
        tui.main_layout = MagicMock(spec=urwid.Frame)
        tui.loop = MagicMock(spec=urwid.MainLoop)
        tui.loop.screen = MagicMock()
        tui.loop.event_loop = MagicMock()
        tui.loop.screen.get_cols_rows.return_value = (80, 24)
        tui.asyncio_loop = MagicMock()
        tui.asyncio_loop.is_closed.return_value = False
        tui.is_exiting = False
        tui.connections["host-1"] = AsyncMock(spec=asyncssh.SSHClientConnection)
        tui.connections["host-1"].is_closed.return_value = False

        yield tui


def test_process_command_exit_and_empty(mock_tui):
    """Test processing the 'exit' command and an empty command."""
    mock_tui.initiate_exit = MagicMock()
    mock_tui.add_output = MagicMock()
    mock_tui.input_field = MagicMock()
    mock_tui.input_field.edit_text = "exit"

    mock_tui.process_command("exit")
    mock_tui.initiate_exit.assert_called_once()
    mock_tui.add_output.assert_not_called()

    mock_tui.initiate_exit.reset_mock()
    mock_tui.process_command("   ")
    mock_tui.initiate_exit.assert_not_called()


@pytest.mark.asyncio
async def test_run_command_separate_output(mock_tui) -> None:
    """Tests command execution with separate_output=True."""
    mock_tui.asyncio_loop = asyncio.get_running_loop()
    mock_tui.separate_output = True
    host_name = "host-1"
    conn = mock_tui.connections[host_name]

    captured_queue: asyncio.Queue | None = None

    async def capture_queue(conn, cmd, width, queue, color):
        nonlocal captured_queue
        captured_queue = queue

    with patch(
        "ananta.tui.stream_command_output", side_effect=capture_queue
    ) as mock_stream_func:
        await mock_tui.run_command_on_host(host_name, conn, "test command")
        await asyncio.sleep(0)
        mock_stream_func.assert_called_once()
        assert captured_queue is not None
        await captured_queue.put("line 1")
        await captured_queue.put(None)
        await asyncio.sleep(0)
    mock_stream_func.assert_called_once()


@pytest.mark.asyncio
async def test_run_command_on_host_cancelled(mock_tui):
    """Test command cancellation during execution."""
    mock_tui.asyncio_loop = asyncio.get_running_loop()
    host_name = "host-1"
    conn = mock_tui.connections[host_name]

    inner_task_mock = MagicMock()
    original_create_task = asyncio.create_task

    def capture_task(coro, *args, **kwargs):
        task = original_create_task(coro, *args, **kwargs)
        inner_task_mock.task = task
        return task

    with patch("asyncio.create_task", side_effect=capture_task):
        run_host_task = original_create_task(
            mock_tui.run_command_on_host(host_name, conn, "some command")
        )
        await asyncio.sleep(0)

        assert inner_task_mock.task is not None
        inner_task_mock.task.cancel()

        await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await run_host_task

    assert any(
        "Command cancelled/interrupted" in str(call.args[0].get_text())
        for call in mock_tui.output_walker.append.call_args_list
    )


@pytest.mark.asyncio
async def test_concurrent_commands_on_same_host_serialize(mock_tui) -> None:
    """Concurrent commands for one host must not interleave ANSI state."""
    mock_tui.asyncio_loop = asyncio.get_running_loop()
    host_name = "host-1"
    conn = mock_tui.connections[host_name]
    order: list[str] = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fake_inner(host, connection, command):
        order.append(f"start-{command}")
        if command == "first":
            entered.set()
            await release.wait()
        await asyncio.sleep(0)
        order.append(f"end-{command}")

    with patch.object(
        mock_tui, "_run_command_on_host_locked", side_effect=fake_inner
    ):
        first = asyncio.create_task(
            mock_tui.run_command_on_host(host_name, conn, "first")
        )
        await entered.wait()
        second = asyncio.create_task(
            mock_tui.run_command_on_host(host_name, conn, "second")
        )
        await asyncio.sleep(0)
        # Second command waits for the first per-host lock.
        assert order == ["start-first"]
        release.set()
        await asyncio.gather(first, second)
    assert order == ["start-first", "end-first", "start-second", "end-second"]


@pytest.mark.asyncio
async def test_perform_shutdown_cancels_tasks(mock_tui):
    """Test that perform_shutdown cancels pending async tasks."""
    mock_tui.asyncio_loop = asyncio.get_running_loop()
    dummy_task = asyncio.create_task(asyncio.sleep(1))
    mock_tui.async_tasks.add(dummy_task)

    await mock_tui.perform_shutdown()

    assert dummy_task.cancelled()
    assert any(
        "Cleaning up 1 tasks..." in str(call.args[0].get_text())
        for call in mock_tui.output_walker.append.call_args_list
    )


def test_add_output_when_exiting_with_keywords(mock_tui):
    """Test that output containing specific keywords is still added when exiting."""
    mock_tui.is_exiting = True

    mock_tui.add_output("regular message")
    mock_tui.output_walker.append.assert_not_called()

    mock_tui.add_output("An error occurred during shutdown")
    mock_tui.output_walker.append.assert_called_once()


def test_shutdown_progress_shown_when_exiting(mock_tui):
    """Shutdown progress lines must not be swallowed while exiting."""
    mock_tui.is_exiting = True
    prompt = mock_tui.format_host_prompt("host-1", mock_tui.max_name_length)
    mock_tui.add_output(prompt + [("status_neutral", "Closing...")])
    mock_tui.add_output([("status_neutral", "Cleaning up 2 tasks...")])
    assert mock_tui.output_walker.append.call_count == 2


def test_hostname_keyword_does_not_smuggle_output(mock_tui):
    """A hostname containing a keyword must not bypass the exit filter."""
    mock_tui.is_exiting = True
    prompt = mock_tui.format_host_prompt("error-host", mock_tui.max_name_length)
    mock_tui.add_output(prompt + [("status_neutral", "hello")])
    mock_tui.output_walker.append.assert_not_called()


@pytest.mark.asyncio
async def test_mismatch_aborts_initial_command(mock_tui):
    """A recorded mismatch must block automatic command dispatch."""
    from ananta.host_keys import MismatchRecord

    mock_tui.initial_command = "uptime"
    mock_tui.input_field = MagicMock()
    mock_tui.host_key_policy._mismatches.append(
        MismatchRecord(
            entry="10.0.0.1",
            old_fingerprint="old",
            new_fingerprint="new",
            new_blob="blob",
        )
    )
    with patch.object(mock_tui, "connect_host", new_callable=AsyncMock):
        await mock_tui.connect_all_hosts()
    assert mock_tui.mismatch_abort is True
    mock_tui.input_field.set_edit_text.assert_not_called()


@pytest.mark.asyncio
async def test_override_reconnects_mismatched_hosts(mock_tui):
    """Typing override must accept keys and reconnect affected hosts."""
    from ananta.host_keys import MismatchRecord

    mock_tui.asyncio_loop = asyncio.get_running_loop()
    mock_tui.input_field = MagicMock()
    mock_tui.input_field.edit_text = "override"
    mock_tui.host_key_policy._mismatches.append(
        MismatchRecord(
            entry="10.0.0.1",
            old_fingerprint="old",
            new_fingerprint="new",
            new_blob="blob",
        )
    )
    mock_tui.mismatch_abort = True
    with (
        patch.object(
            mock_tui.host_key_policy,
            "apply_overrides",
            wraps=mock_tui.host_key_policy.apply_overrides,
        ) as mock_apply,
        patch.object(
            mock_tui, "connect_host", new_callable=AsyncMock
        ) as mock_connect,
    ):
        mock_tui.process_command("override")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        mock_apply.assert_called_once()
        assert mock_tui.mismatch_abort is False
        mock_connect.assert_called_once()


@pytest.mark.asyncio
async def test_override_reaborts_if_reconnect_mismatches_again(mock_tui):
    """A fresh mismatch during TUI override reconnect must re-engage abort."""
    from ananta.host_keys import MismatchRecord

    mock_tui.asyncio_loop = asyncio.get_running_loop()
    mock_tui.input_field = MagicMock()
    mock_tui.host_key_policy._mismatches.append(
        MismatchRecord(
            entry="10.0.0.1",
            old_fingerprint="SHA256:OLD",
            new_fingerprint="SHA256:NEW",
            new_blob="ssh-ed25519 NEWBLOB",
        )
    )
    mock_tui.mismatch_abort = True

    async def fake_connect_host(*_args, **_kwargs):
        mock_tui.host_key_policy._mismatches.append(
            MismatchRecord(
                entry="10.0.0.1",
                old_fingerprint="SHA256:NEW",
                new_fingerprint="SHA256:THIRD",
                new_blob="ssh-ed25519 THIRDBLOB",
            )
        )

    with (
        patch.object(mock_tui, "connect_host", side_effect=fake_connect_host),
        patch.object(mock_tui, "_report_mismatches") as mock_report,
    ):
        await mock_tui._override_and_reconnect()

    assert mock_tui.mismatch_abort is True
    mock_report.assert_called_once()


def test_add_output_sanitizes_list_form_markup(mock_tui):
    """List-form TUI markup (such as server error text) must strip controls."""
    mock_tui.output_walker.append.reset_mock()
    mock_tui.add_output(
        [
            ("status_error", "Connection failed: \x1b[?12$p\u202e\x07oops\r"),
            ("body", ["nested\x1b[!p"]),
            "plain\x1b[1`text",
        ]
    )
    widget = mock_tui.output_walker.append.call_args[0][0]
    rendered_text = widget.text
    assert "\x1b" not in rendered_text
    assert "\u202e" not in rendered_text
    assert "\x07" not in rendered_text
    assert "\r" not in rendered_text
    assert "Connection failed: oops" in rendered_text
    assert "nested" in rendered_text
    assert "plaintext" in rendered_text


@pytest.mark.asyncio
async def test_tui_bounded_queue_completes_without_queuefull_deadlock(
    mock_tui, monkeypatch
):
    """TUI streaming must not raise QueueFull or deadlock when queue fills."""
    monkeypatch.setattr("ananta.tui.DEFAULT_OUTPUT_QUEUE_SIZE", 2)
    mock_tui.asyncio_loop = asyncio.get_running_loop()
    mock_tui.separate_output = False
    mock_conn = AsyncMock()

    async def fake_stream(conn, command, remote_width, output_queue, color):
        assert output_queue.maxsize == 2
        for i in range(10):
            await output_queue.put(f"line-{i}\n")

    with patch("ananta.tui.stream_command_output", side_effect=fake_stream):
        await asyncio.wait_for(
            mock_tui.run_command_on_host("host1", mock_conn, "cmd"),
            timeout=2.0,
        )

    assert mock_tui.output_walker.append.call_count >= 10


@pytest.mark.asyncio
async def test_tui_reports_tofu_added_keys_in_pane_and_on_exit(
    mock_tui,
) -> None:
    """TOFU-added host keys must be shown in the TUI pane and printed on exit."""
    mock_tui.host_key_policy._added.append(("new-host", "SHA256:TOFUFPR"))
    mock_tui.output_walker.append.reset_mock()

    with patch.object(mock_tui, "connect_host", new_callable=AsyncMock):
        await mock_tui.connect_all_hosts()

    texts = [
        str(call.args[0].get_text())
        for call in mock_tui.output_walker.append.call_args_list
    ]
    assert any("Added 1 new host key(s)" in t for t in texts)
    assert any("new-host (SHA256:TOFUFPR)" in t for t in texts)

    # Calling again without additional keys must not duplicate the pane report.
    before = mock_tui.output_walker.append.call_count
    mock_tui._report_added_keys()
    assert mock_tui.output_walker.append.call_count == before

    # Post-exit summary printed to stdout on TUI exit.
    with (
        patch("ananta.tui.urwid.AsyncioEventLoop"),
        patch("ananta.tui.AnantaMainLoop"),
        patch("builtins.print") as mock_print,
    ):
        mock_tui.run()
    printed = " ".join(
        str(call.args[0]) for call in mock_print.call_args_list if call.args
    )
    assert "Added 1 new host key(s)" in printed
    assert "new-host (SHA256:TOFUFPR)" in printed


@patch("ananta.tui.urwid.AsyncioEventLoop")
@patch("ananta.tui.AnantaMainLoop")
def test_run_method_exceptions(mock_main_loop, mock_event_loop, mock_tui):
    """Test exception handling in the main run method."""
    mock_loop_instance = mock_main_loop.return_value

    mock_loop_instance.run.side_effect = KeyboardInterrupt
    mock_tui.initiate_exit = MagicMock()

    with patch("builtins.print") as mock_print:
        mock_tui.run()
        mock_print.assert_any_call(
            "\nAnanta TUI interrupted by user (KeyboardInterrupt)."
        )
        mock_tui.initiate_exit.assert_called_once()

    mock_loop_instance.run.side_effect = ValueError("A test error")
    with (
        patch("builtins.print") as mock_print,
        patch("traceback.print_exc") as mock_traceback,
    ):
        mock_tui.run()
        mock_print.assert_any_call(
            "\nAnanta TUI encountered an unexpected error: A test error"
        )
        mock_traceback.assert_called_once()

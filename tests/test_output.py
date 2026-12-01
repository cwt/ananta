from unittest.mock import AsyncMock, patch

import pytest

from ananta.output import (
    BLUE,
    CYAN,
    GREEN,
    MAGENTA,
    MIN_REMOTE_WIDTH,
    RED,
    RESET,  # Import colors
    YELLOW,
    _get_host_color,  # noqa -- import for potential direct testing if needed
    adjust_cursor_with_prompt,
    calculate_remote_width,
    get_end_marker,
    get_prompt,
    make_color_cycle,
    print_output,
)

ALL_COLORS = [RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN]


# Clear color cache between tests if necessary, though unlikely needed here
@pytest.fixture(autouse=True)
def clear_host_color_cache():
    from ananta.output import HOST_COLOR

    HOST_COLOR.clear()


def test_get_prompt_no_color():
    """Tests prompt generation without color."""
    prompt = get_prompt("myhost", 10, color=False)
    assert prompt == "[    myhost] "  # Padded to max_name_length=10


def test_get_prompt_strips_control_sequences():
    """Host names containing escape or Bidi controls are sanitized."""
    prompt = get_prompt("bad\x1b[1`\x1bc\u202ehost\x07\r", 10, color=False)
    assert "\x1b" not in prompt
    assert "\u202e" not in prompt
    assert "\x07" not in prompt
    assert "\r" not in prompt
    assert "badhost" in prompt


def test_get_prompt_with_color():
    """Tests prompt generation with color."""
    prompt = get_prompt("host-1", 8, color=True)
    # Check it starts with an ANSI color code, contains the padded name,
    # ends with RESET code and a space.
    assert any([prompt.startswith(color) for color in ALL_COLORS])
    assert "[  host-1]" in prompt
    assert prompt.endswith(f"{RESET} ")
    # Ensure the color assigned is consistent for the same host within a run
    color_code_1 = prompt.split("[")[0]
    prompt_again = get_prompt("host-1", 8, color=True)
    color_code_2 = prompt_again.split("[")[0]
    assert color_code_1 == color_code_2
    # Ensure different hosts get different colors (usually)
    prompt2 = get_prompt("host-2", 8, color=True)
    # This might fail if COLORS cycle wraps around quickly with few hosts
    # but generally should hold true for different hosts.
    assert [prompt.startswith(color) for color in ALL_COLORS] != [
        prompt2.startswith(color) for color in ALL_COLORS
    ]


def test_get_end_marker_no_color():
    """Tests end marker generation without color."""
    marker = get_end_marker("myhost", 20, color=False)
    assert marker == "-" * 20


def test_get_end_marker_with_color():
    """Tests end marker generation with color, matching the host's color."""
    # Get color for host first
    prompt_color_code = get_prompt("myhost", 10, color=True).split("[")[0]
    marker = get_end_marker("myhost", 20, color=True)
    assert marker.startswith(prompt_color_code)
    assert "-" * 20 in marker
    assert marker.endswith(RESET)


def test_make_color_cycle_shuffles_without_seed():
    """Calling make_color_cycle without a seed shuffles colors randomly."""
    original = list(ALL_COLORS)
    orders = set()
    for _ in range(20):
        color_cycle = make_color_cycle(original)
        order = tuple(next(color_cycle) for _ in range(len(ALL_COLORS)))
        assert set(order) == set(ALL_COLORS)
        orders.add(order)
    # Input list must not be mutated in place
    assert original == ALL_COLORS
    # Across 20 runs over 6! = 720 permutations, orders must not stay static
    assert len(orders) > 1


def test_make_color_cycle_with_explicit_seed():
    """Passing an explicit seed produces a reproducible color order."""
    cycle_a = make_color_cycle(ALL_COLORS, seed=123)
    cycle_b = make_color_cycle(ALL_COLORS, seed=123)
    order_a = [next(cycle_a) for _ in range(len(ALL_COLORS))]
    order_b = [next(cycle_b) for _ in range(len(ALL_COLORS))]
    assert order_a == order_b
    assert set(order_a) == set(ALL_COLORS)


def test_get_host_color_cycles_all_colors_before_repeating():
    """Hosts receive distinct colors until the full palette wraps around."""
    assigned = [_get_host_color(f"host-{i}") for i in range(len(ALL_COLORS))]
    assert len(set(assigned)) == len(ALL_COLORS)
    assert set(assigned) == set(ALL_COLORS)
    # Next host wraps around to the first color in the cycle
    assert _get_host_color("host-wrap") == assigned[0]


# --- Tests for adjust_cursor_with_prompt ---


@pytest.mark.parametrize(
    "line_input, expected_output_no_control",
    [
        ("Simple line", "Simple line"),
        # Colors are kept
        ("Line with \x1b[31mcolor\x1b[0m", "Line with \x1b[31mcolor\x1b[0m"),
        # Cursor control removed
        ("Line with cursor up \x1b[1A", "Line with cursor up "),
        # Screen clear removed
        ("Line with clear screen \x1b[2J", "Line with clear screen "),
        # Cursor home removed
        ("Line with home \x1b[H", "Line with home "),
        # Erase line removed
        ("Line with erase \x1b[K", "Line with erase "),
        ("Line with erase0 \x1b[0K", "Line with erase0 "),
        # HVP removed
        ("Line with hvp \x1b[f", "Line with hvp "),
        # Erase codes are stripped entirely when cursor control disabled
        ("Text\x1b[1KPartial erase", "TextPartial erase"),
        ("Text\x1b[2KFull erase", "TextFull erase"),
        # Terminal status queries removed
        ("Line with DSR \x1b[6n", "Line with DSR "),
        ("Line with DA \x1b[c", "Line with DA "),
        ("Line with DA2 \x1b[>c", "Line with DA2 "),
        # OSC commands removed
        ("Line with OSC title \x1b]0;Evil Title\x07", "Line with OSC title "),
        (
            "Line with OSC clipboard \x1b]52;c;YWJj\x07",
            "Line with OSC clipboard ",
        ),
        ("Line with OSC ST \x1b]0;Title\x1b\\", "Line with OSC ST "),
        # Control characters and DCS removed
        ("Line with DCS \x1bPevil\x1b\\", "Line with DCS "),
        ("Line with bell \x07ring", "Line with bell ring"),
        # Carriage return takes last non-empty segment when control disabled
        ("Step 1\rStep 2\rStep 3", "Step 3"),
        ("Step 1\r", "Step 1"),
        ("\r", ""),
        # Lone ESC sequences removed
        ("hi\x1bcthere", "hithere"),
        ("hi\x1bMthere", "hithere"),
        ("hi\x1b7there", "hithere"),
        ("hi\x1b=there", "hithere"),
        # Full ECMA-48 CSI bypasses stripped in default mode
        ("spoof\x1b[1`[trusted] OK", "spoof[trusted] OK"),
        ("foo\x1b[5@bar", "foobar"),
        ("foo\x1b[2:Jbar", "foobar"),
        ("foo\x1b[?12$pbar", "foobar"),
        ("foo\x1b[!pbar", "foobar"),
        ("foo\x1b[2 qbar", "foobar"),
        ("foo\x1b[=cbar", "foobar"),
        ("foo\x1b[12", "foo"),
        ("foo\x7fbar", "foobar"),
        ("foo\u202ebar", "foobar"),
        ("foo\u2066bar\u2069", "foobar"),
    ],
)
def test_adjust_cursor_no_control(line_input, expected_output_no_control):
    """Tests that cursor controls are stripped when allow_cursor_control=False."""
    prompt = "[prompt] "
    adjusted = adjust_cursor_with_prompt(
        line_input,
        prompt,
        allow_cursor_control=False,
        max_name_length=len(prompt) - 3,
    )
    # We also strip trailing whitespace/ANSI codes in the function
    assert adjusted == expected_output_no_control.rstrip()


@pytest.mark.parametrize(
    "line_input, expected_output_with_control",
    [
        ("Simple line", "Simple line"),
        ("Line with \x1b[31mcolor\x1b[0m", "Line with \x1b[31mcolor\x1b[0m"),
        ("Line with cursor up \x1b[1A", "Line with cursor up \x1b[1A"),  # Kept
        (
            "Line with clear screen \x1b[2J",
            "Line with clear screen \x1b[2J",
        ),  # Kept
        # Erase to beginning gets prompt prepended after jump
        (
            "Text\x1b[1KPartial erase",
            "Text\x1b[1K\x1b[s\x1b[G[prompt] \x1b[uPartial erase",
        ),
        # Erase line gets prompt prepended after jump
        (
            "Text\x1b[2KFull erase",
            "Text\x1b[2K\x1b[s\x1b[G[prompt] \x1b[uFull erase",
        ),
        # Adjust cursor movement to a specific column n+len('[prompt] ')
        (
            "Line with cursor moved to column 1\x1b[1G",
            "Line with cursor moved to column 1\x1b[10G",
        ),
        # Terminal queries and OSC stripped even when cursor control is allowed
        ("Line with DSR \x1b[6n", "Line with DSR "),
        ("Line with DA \x1b[c", "Line with DA "),
        ("Line with DA2 \x1b[>c", "Line with DA2 "),
        ("Line with DA3 \x1b[=c", "Line with DA3 "),
        ("Line with DECRQM \x1b[?12$p", "Line with DECRQM "),
        ("Line with DECSTR \x1b[!p", "Line with DECSTR "),
        ("Line with DECSCUSR \x1b[2 q", "Line with DECSCUSR "),
        ("Line with alt screen \x1b[?1049h", "Line with alt screen "),
        ("Line with HPA \x1b[1`spoof", "Line with HPA spoof"),
        ("Line with ICH \x1b[5@text", "Line with ICH text"),
        ("Line with colon \x1b[2:Jtext", "Line with colon text"),
        ("Line with incomplete \x1b[12", "Line with incomplete "),
        ("Line with DEL \x7fhere", "Line with DEL here"),
        ("Line with Bidi \u202ehere", "Line with Bidi here"),
        ("Line with OSC \x1b]0;Evil\x07", "Line with OSC "),
        ("Line with DCS \x1bPevil\x1b\\", "Line with DCS "),
        ("Line with bell \x07ring", "Line with bell ring"),
        # Carriage return re-anchors to prompt when control allowed
        ("Step 1\rStep 2", "Step 1\r[prompt] Step 2"),
        ("Step 1\r", "Step 1"),
        ("\r", ""),
    ],
)
def test_adjust_cursor_with_control(line_input, expected_output_with_control):
    """Tests that cursor controls are adjusted when allow_cursor_control=True."""
    prompt = "[prompt] "
    adjusted = adjust_cursor_with_prompt(
        line_input,
        prompt,
        allow_cursor_control=True,
        max_name_length=len(prompt) - 3,
    )
    assert adjusted == expected_output_with_control.rstrip()


@pytest.mark.asyncio
async def test_print_output_separate_output(capsys):
    """Test print_output with separate_output=True."""
    queue = AsyncMock()
    queue.get.side_effect = [
        "line1\nline2\n",  # Multiline output
        None,  # Signal end
    ]
    lock = AsyncMock()
    with patch("ananta.output.print") as mock_print:
        await print_output(
            host_name="host-1",
            max_name_length=7,
            allow_empty_line=True,
            allow_cursor_control=False,
            separate_output=True,
            print_lock=lock,
            output_queue=queue,
            color=False,
        )
        # Verify print calls
        expected_prompt = "[ host-1] "
        mock_print.assert_any_call(f"{expected_prompt}line1")
        mock_print.assert_any_call(f"{expected_prompt}line2")
        # Verify lock was used
        lock.__aenter__.assert_called()


@pytest.mark.asyncio
async def test_print_output_separate_output_without_trailing_newline(capsys):
    """Test print_output in separate mode when chunks lack trailing newlines."""
    queue = AsyncMock()
    queue.get.side_effect = [
        "partial chunk without newline",
        get_end_marker("host-1", 30, color=False),
        None,
    ]
    lock = AsyncMock()
    with patch("ananta.output.print") as mock_print:
        await print_output(
            host_name="host-1",
            max_name_length=7,
            allow_empty_line=True,
            allow_cursor_control=False,
            separate_output=True,
            print_lock=lock,
            output_queue=queue,
            color=False,
        )
        expected_prompt = "[ host-1] "
        mock_print.assert_any_call(
            f"{expected_prompt}partial chunk without newline"
        )
        mock_print.assert_any_call(
            f"{expected_prompt}{get_end_marker('host-1', 30, color=False)}"
        )


@pytest.mark.asyncio
async def test_print_output_interleaved(capsys):
    """Test print_output with separate_output=False."""
    queue = AsyncMock()
    queue.get.side_effect = [
        "line1\n",  # Single line
        "",  # Empty line
        None,  # Signal end
    ]
    lock = AsyncMock()
    with patch("ananta.output.print") as mock_print:
        await print_output(
            host_name="host-2",
            max_name_length=7,
            allow_empty_line=False,
            allow_cursor_control=False,
            separate_output=False,
            print_lock=lock,
            output_queue=queue,
            color=False,
        )
        # Verify only non-empty line printed
        expected_prompt = "[ host-2] "
        mock_print.assert_called_once_with(f"{expected_prompt}line1")
        # Verify lock was used for each line
        lock.__aenter__.assert_called()


@pytest.mark.asyncio
async def test_print_output_with_color_appends_reset():
    """With color enabled, printed lines end with RESET."""
    from unittest.mock import AsyncMock, patch

    queue = AsyncMock()
    queue.get.side_effect = [
        "line1\n",
        None,
    ]
    lock = AsyncMock()
    with patch("ananta.output.print") as mock_print:
        await print_output(
            host_name="host-2",
            max_name_length=7,
            allow_empty_line=False,
            allow_cursor_control=False,
            separate_output=False,
            print_lock=lock,
            output_queue=queue,
            color=True,
        )
        printed = mock_print.call_args[0][0]
        assert printed.endswith(RESET)
        assert "\x1b[" in printed


def test_calculate_remote_width():
    """Test remote width calculation with padding and minimum clamp."""
    # Standard terminal width 80, host name length 6: 80 - (6 + 3) = 71
    assert calculate_remote_width(80, 6) == 71
    # With extra margin 1: 80 - (6 + 3) - 1 = 70
    assert calculate_remote_width(80, 6, extra_margin=1) == 70
    # Clamped to MIN_REMOTE_WIDTH (10) when terminal is very narrow
    assert calculate_remote_width(15, 10) == MIN_REMOTE_WIDTH
    assert calculate_remote_width(5, 10) == MIN_REMOTE_WIDTH

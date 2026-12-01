import asyncio
import random
import re
import tempfile
from itertools import cycle

from . import BLUE, CYAN, GREEN, MAGENTA, RED, RESET, YELLOW


def make_color_cycle(colors: list[str], seed: int | None = None) -> cycle:
    """Return a cycle iterator over colors in randomly shuffled order.

    Pass an integer seed when a reproducible color order is needed.
    """
    shuffled = list(colors)
    random.Random(seed).shuffle(shuffled)
    return cycle(shuffled)


COLORS = [RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN]
COLORS_CYCLE = make_color_cycle(COLORS)
HOST_COLOR: dict[str, str] = {}  # Dictionary to store host colors

# Patterns to match control and query ANSI codes
# Strip C0 controls (except \t, \n, \r, ESC), DEL (0x7F), C1 controls (0x80-0x9F),
# Unicode Bidi overrides/isolates, and DCS/APC/PM/SOS string sequences.
_ANSI_CONTROL_SEQUENCES = re.compile(
    r"(?:[\x00-\x08\x0B\x0C\x0E-\x1A\x1C-\x1F\x7F]"
    r"|[\x80-\x9F]"
    r"|[\u202a-\u202e\u2066-\u2069]"
    r"|\x1b[P_\^X][^\x1b]*(?:\x1b\\|$))"
)
_OSC_CONTROL_SEQUENCES = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\|$)", re.DOTALL
)
# Full ECMA-48 CSI grammar (including incomplete trailing CSI without final byte):
# ESC [ + parameter bytes (0x30-0x3F) + intermediate bytes (0x20-0x2F) + optional final byte (0x40-0x7E)
_CSI_OR_INCOMPLETE = re.compile(r"\x1b\[[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]?")
_COMPLETE_CSI_FINAL = re.compile(r"[\x40-\x7e]\Z")
_CLEAN_SGR_SEQUENCE = re.compile(r"\x1b\[[0-9;]*m\Z")
_NON_SGR_CSI_SEQUENCES = re.compile(r"\x1b\[[0-9;?><=]*[A-Za-ln-z]")
_SINGLE_ESC_SEQUENCES = re.compile(r"\x1b+(?=\x1b\[)|\x1b+[^[\x1b]|\x1b+$")
_TERMINAL_QUERY_SEQUENCES = re.compile(
    r"\x1b\[[\x30-\x3f]*[ncqt]|"  # DSR/CPR, DA/DA2/DA3, XTVERSION, window reports
    r"\x1b\[[\x30-\x3f]*[\x20-\x2f]+[\x40-\x7e]|"  # Intermediate-byte CSI (DECRQM, DECSTR, DECSCUSR, ...)
    r"\x1b\[\?[\x30-\x3f]*[hl]|"  # DEC private mode toggles (?1049h, ?2004h, ?1000h, ...)
    r"\x1b\[[\x30-\x3f]*[`@]|"  # HPA (`) and ICH (@)
    r"\x1b\[[\x30-\x3f]*:[\x30-\x3f]*[\x40-\x7e]"  # Colon subparameter CSI
)

ansi_cursor_control = _NON_SGR_CSI_SEQUENCES

# Pattern to match cursor movement to a specific column (\x1b[nG)
ansi_cursor_move_to_column = re.compile(r"\x1b\[(\d+)?G")


def _keep_clean_sgr_only(match: re.Match[str]) -> str:
    """Keep only plain SGR sequences (ESC [ <digits/;> m); strip all other CSI."""
    seq = match.group(0)
    if _CLEAN_SGR_SEQUENCE.match(seq):
        return seq
    return ""


def _filter_csi_for_cursor_control(match: re.Match[str]) -> str:
    """Strip unsafe or incomplete CSI sequences in cursor-control (-c) mode."""
    seq = match.group(0)
    if not _COMPLETE_CSI_FINAL.search(seq):
        return ""
    if _TERMINAL_QUERY_SEQUENCES.fullmatch(seq):
        return ""
    return seq


def strip_non_sgr_ansi(text: str) -> str:
    """Strip OSC, C0/C1/DEL/Bidi controls, non-SGR/incomplete CSI, and lone ESC."""
    if "\x1b" in text:
        text = _OSC_CONTROL_SEQUENCES.sub("", text)
    text = _ANSI_CONTROL_SEQUENCES.sub("", text)
    if "\x1b" in text:
        text = _CSI_OR_INCOMPLETE.sub(_keep_clean_sgr_only, text)
    if "\x1b" in text:
        text = _SINGLE_ESC_SEQUENCES.sub("", text)
    return text


def sanitize_control_chars(text: str) -> str:
    """Strip all ANSI/CSI/OSC/ESC/C0/C1/DEL/Bidi sequences while keeping newlines."""
    if "\x1b" in text:
        text = _OSC_CONTROL_SEQUENCES.sub("", text)
    text = _ANSI_CONTROL_SEQUENCES.sub("", text)
    if "\x1b" in text:
        text = _CSI_OR_INCOMPLETE.sub("", text)
    if "\x1b" in text:
        text = _SINGLE_ESC_SEQUENCES.sub("", text)
    if "\r" in text:
        text = text.replace("\r", "")
    return text


PROMPT_EXTRA_WIDTH = (
    3  # Formatting characters around host name: '[' + host + '] '
)
MIN_REMOTE_WIDTH = 10


def calculate_remote_width(
    display_width: int, max_name_length: int, extra_margin: int = 0
) -> int:
    """Calculate the remote terminal width accounting for prompt padding."""
    return max(
        display_width - (max_name_length + PROMPT_EXTRA_WIDTH) - extra_margin,
        MIN_REMOTE_WIDTH,
    )


def adjust_cursor_with_prompt(
    line: str, prompt: str, allow_cursor_control: bool, max_name_length: int
) -> str:
    """Adjust the cursor control codes to display correctly with Ananta prompt."""
    if not allow_cursor_control:
        line = strip_non_sgr_ansi(line)
        if "\r" in line:
            parts = line.split("\r")
            for part in reversed(parts):
                if part:
                    line = part
                    break
            else:
                line = ""
        return line.rstrip()

    if "\x1b" in line:
        line = _OSC_CONTROL_SEQUENCES.sub("", line)
    line = _ANSI_CONTROL_SEQUENCES.sub("", line)

    if "\r" in line:
        line = line.rstrip("\r").replace("\r", f"\r{prompt}")

    if "\x1b" not in line:
        return line.rstrip()

    line = _CSI_OR_INCOMPLETE.sub(_filter_csi_for_cursor_control, line)
    if "\x1b" in line:
        line = _SINGLE_ESC_SEQUENCES.sub("", line)
    # Adjust \x1b[nG to account for prompt length
    prompt_offset = max_name_length + PROMPT_EXTRA_WIDTH

    def adjust_cursor_movement(match: re.Match) -> str:
        n = int(match.group(1)) if match.group(1) else 1
        n += prompt_offset
        return f"\x1b[{n}G"

    line = ansi_cursor_move_to_column.sub(adjust_cursor_movement, line)

    # If erase to the beginning of line, jump to col 0, add prompt, then return
    if "\x1b[1K" in line:
        line = line.replace("\x1b[1K", f"\x1b[1K\x1b[s\x1b[G{prompt}\x1b[u")

    # If erase the whole line, jump to col 0, add prompt, then return
    if "\x1b[2K" in line:
        line = line.replace("\x1b[2K", f"\x1b[2K\x1b[s\x1b[G{prompt}\x1b[u")

    return line.rstrip()


def _get_host_color(host_name: str) -> str:
    """Get the color associated with the host name."""
    if host_name not in HOST_COLOR:
        HOST_COLOR[host_name] = next(COLORS_CYCLE)
    return HOST_COLOR[host_name]


def get_prompt(host_name: str, max_name_length: int, color: bool) -> str:
    """Generate a formatted prompt for displaying the host's name."""
    safe_name = sanitize_control_chars(host_name).replace("\n", "")
    if color:
        return f"{_get_host_color(host_name)}[{safe_name.rjust(max_name_length)}]{RESET} "
    return f"[{safe_name.rjust(max_name_length)}] "


def get_end_marker(host_name: str, remote_width: int, color: bool) -> str:
    """Generate an ending line with color matched the host's color."""
    ending_line = "-" * remote_width
    if color:
        return f"{_get_host_color(host_name)}{ending_line}{RESET}"
    return ending_line


async def print_output(
    host_name: str,
    max_name_length: int,
    allow_empty_line: bool,
    allow_cursor_control: bool,
    separate_output: bool,
    print_lock: asyncio.Lock,
    output_queue: asyncio.Queue,
    color: bool,
) -> None:
    """Print the output from the remote host with the appropriate prompt."""
    prompt = get_prompt(host_name, max_name_length, color)
    suffix = RESET if color else ""

    if separate_output:
        with tempfile.SpooledTemporaryFile(
            max_size=10 * 1024 * 1024, mode="w+", encoding="utf-8"
        ) as buf:
            while True:
                output = await output_queue.get()
                if output is None:
                    break
                if output:
                    buf.write(
                        output if output.endswith("\n") else f"{output}\n"
                    )

            buf.seek(0)
            async with print_lock:
                for raw_line in buf:
                    line = raw_line.rstrip("\r\n")
                    adjusted_line = adjust_cursor_with_prompt(
                        line, prompt, allow_cursor_control, max_name_length
                    )
                    if allow_empty_line or allow_cursor_control or line.strip():
                        print(f"{prompt}{adjusted_line}{suffix}")
    else:
        while True:
            output = await output_queue.get()
            if output is None:
                break
            lines_to_print = []
            for line in output.splitlines():
                adjusted_line = adjust_cursor_with_prompt(
                    line, prompt, allow_cursor_control, max_name_length
                )
                if allow_empty_line or allow_cursor_control or line.strip():
                    lines_to_print.append(f"{prompt}{adjusted_line}{suffix}")
            if lines_to_print:
                async with print_lock:
                    for formatted_line in lines_to_print:
                        print(formatted_line)

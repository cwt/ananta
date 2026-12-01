# Ananta (formerly Hydra)

[![License](https://img.shields.io/pypi/l/ananta)](LICENSE)
[![Python Compatibility](https://img.shields.io/pypi/pyversions/ananta)](#installation)
[![PyPI Version](https://img.shields.io/pypi/v/ananta.svg)](https://pypi.org/project/ananta/)
[![Ask DeepWiki](https://img.shields.io/badge/Ask-DeepWiki-blue)](https://deepwiki.com/cwt/ananta)<!-- [![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/cwt/ananta) -->
[![View Code Wiki](https://assets.codewiki.google/readme-badge/static.svg)](https://codewiki.google/github.com/cwt/ananta?utm_source=badge&utm_medium=github&utm_campaign=github.com/cwt/ananta)

Ananta is a *powerful* command-line tool designed to simplify simultaneous SSH command execution across multiple remote hosts. It enhances workflows, automates repetitive tasks, and improves efficiency for system administrators and developers managing distributed systems.

## Namesake

Ananta draws inspiration from Ananta Shesha or Ananta Nagaraja (อนันตนาคราช), the many-headed serpentine demigod from Hindu mythology deeply rooted in Thai culture.

Initially, this project was named Hydra, referencing the many-headed serpent in Greek mythology. However, due to the abundance of projects named Hydra or hydra-* on PyPI (e.g., the previous project at [https://pypi.org/project/hydra-ssh/](https://pypi.org/project/hydra-ssh/)), it was renamed to Ananta. The commands you now use are `ananta`, which is shorter, more distinctive, and easier to remember than `hydra-ssh`.

## Features

- Concurrent execution of commands across multiple remote hosts
- Mandatory SSH host-key verification against `~/.ssh/known_hosts` (unknown hosts are trusted on first use and reported; key changes abort the batch before anything runs)
- Flexible host list configuration in **TOML** or **CSV** format
- SSH authentication with public key and `ssh-agent` support
- Lightweight and user-friendly command-line interface
- Interactive Text User Interface (TUI) for real-time command execution and output viewing
- Color-coded output for easy host differentiation
- Option to separate host outputs for clarity
- [non-TUI mode] Support for cursor control codes for specific layouts (e.g., `fastfetch`, `neofetch`)

## Installation

### System Requirements

- Python 3.10 or higher
- `pip` package manager
- Required dependencies: `asyncssh`, `argparse`, `asyncio`, `urwid` (for TUI mode)
- Optional: `uvloop` (Unix-based systems) or `winloop` (Windows) for enhanced performance
- For TOML host files on Python 3.10: `tomli` (automatically installed)

### Installing via pip

Install Ananta using pip:

```bash
pip install ananta --user
```

Install Ananta with `uvloop` or `winloop` for *speed* enhancement:

```bash
pip install ananta[speed] --user
```

**Note:** Ensure Python 3.10 or higher is installed. For TOML host files, Python 3.10 requires `tomli`, while Python 3.11 and above use the built-in `tomllib`. If you previously used `hydra-ssh`, update to `pip install ananta` to get the latest version. The `urwid` library is automatically installed for TUI mode support.

## Usage

### Hosts File Format

Ananta supports host files in **TOML** or **CSV** format, allowing flexible configuration of remote hosts. Below are the structures for each format.
***Note:** The TOML format is recommended for its clarity and ease of use. Any hosts file without `.toml` extension will be treated as a CSV file.*

#### TOML Host File

Create a TOML file with a `[default]` section (optional) and host sections. Example:

```toml
[default]
port = 22
username = "user"
key_path = "#"
tags = ["common"]
timeout = 5.0
retries = 2

[host-1]
ip = "10.0.0.1"
port = 2222
key_path = "/home/user/.ssh/id_ed25519"

[host-2]
ip = "10.0.0.2"
tags = ["web"]

[host-3]
ip = "10.0.0.3"
tags = ["arch", "web"]

["host-4"]
ip = "10.0.0.4"
tags = ["ubuntu", "db"]
```

- **[default] Section**:
  - Optional section to set default values for `port`, `username`, `key_path`, `tags`, `timeout`, and `retries`.
  - `key_path` can be `#` to use the default SSH key specified via `-k`, common keys in `~/.ssh/` (`id_ed25519`, `id_rsa`, `id_ecdsa`), or keys loaded in `ssh-agent` (`SSH_AUTH_SOCK`).
  - Fields not specified in a host section will use these defaults (except `ip`, which is required).
  - `tags`: Default tags applied to all hosts, appended to host-specific tags.
  - `timeout`: Default SSH connection timeout in seconds (default: 5.0).
  - `retries`: Default number of SSH connection retry attempts (default: 2).
- **Host Sections**:
  - Each section (e.g., `[host-1]`) defines a host with the following fields to override defaults:
    - `ip`: Required IP address or resolvable hostname
    - `port`: SSH port
    - `username`: SSH username
    - `key_path`: Path to SSH private key
    - `tags`: Optional list of tags (e.g., `["web", "prod"]`)
    - `timeout`: SSH connection timeout in seconds for this host
    - `retries`: Number of SSH connection retry attempts for this host
- **Tags**:
  - Tags from `[default]` are *appended* to tags specified in each host section.
  - For example, if `default.tags = ["common"]` and `host-3.tags = ["arch", "web"]`, `host-3` will have tags `["common", "arch", "web"]`.
  - Use the `-t` option to filter hosts by tags (e.g., `-t common,web` matches hosts with any of these tags).
- **Note**: TOML parsing requires `tomli` on Python 3.10 (included in Ananta's dependencies) or `tomllib` on Python 3.11 and above.
- **Dotted names**: Bare dots split TOML tables, so a host literally named
  with dots (e.g. `web.1` or `web.example.com`) must be quoted as
  `["web.1"]`. Unquoted `[web.1]` parses as nested tables and warns about a
  missing `ip` with a quoting hint.
- **CSV Limitations**: CSV files do not support default values or per-host `timeout` and `retries`; these are fixed to 5.0 seconds and 2 retries respectively.

#### CSV Host File

Create a CSV file with the following structure:

```csv
#alias,ip,port,username,key_path,tags(optional - colon separated)
host-1,10.0.0.1,2222,user,/home/user/.ssh/id_ed25519
host-2,10.0.0.2,22,user,#,web
host-3,10.0.0.3,22,user,#,arch:web
host-4,10.0.0.4,22,user,#,ubuntu:db
```

- Lines starting with `#` are ignored.
- **Fields**:
  - `alias`: Unique name for the host
  - `ip`: IP address or resolvable hostname
  - `port`: SSH port number
  - `username`: SSH username
  - `key_path`: Path to SSH private key, or `#` to use the default key (via `-k`, common keys in `~/.ssh/`, or `ssh-agent` via `SSH_AUTH_SOCK`)
  - `tags`: Optional tags, separated by colons (e.g., `web:db`)
- **Tags**: Used for filtering hosts with the `-t` option (e.g., `-t web,db`).

### Running Commands

Run commands on remote hosts with:

```bash
ananta <options> [hosts file] [command]
```

**Examples:**

```console
# Run 'uptime' on all hosts in a CSV hosts file
$ ananta hosts.csv uptime

# Run 'sensors' with separate output on all hosts in a CSV hosts file
$ ananta -s hosts.csv sensors

# Run 'fastfetch' with cursor control enabled and separate output on all hosts in a TOML hosts file
$ ananta -cs hosts.toml fastfetch

# Filter hosts by tags 'web' or 'db' (CSV hosts file)
$ ananta -t web,db hosts.csv uptime

# Filter hosts by tags 'common' or 'web' (TOML hosts file, includes default tags)
$ ananta -t common,web hosts.toml uptime

# Update Arch Linux hosts (TOML hosts file)
$ ananta -t arch hosts.toml sudo pacman -Syu --noconfirm
```

### Text User Interface (TUI) Mode

Ananta provides an interactive Text User Interface (TUI) powered by the `urwid` library, allowing real-time command input and output viewing across multiple remote hosts. The TUI mode is ideal for interactive sessions where you want to monitor command outputs as they stream in.

**Launching TUI Mode:**

Launch the TUI with the `--tui` flag (use `--tui-light` for light terminal backgrounds):

```bash
ananta --tui [hosts file] [initial command]
ananta --tui-light [hosts file] [initial command]
```

**Examples:**

```console
# Launch TUI with a TOML hosts file and no initial command
$ ananta --tui hosts.toml

# Launch TUI with light theme for light terminal backgrounds
$ ananta --tui-light hosts.toml

# Launch TUI with a CSV hosts file and run 'uptime' initially
$ ananta --tui hosts.csv uptime

# Launch TUI with tag filtering and an initial command
$ ananta --tui -t web,db hosts.toml "df -h"
```

**Using the TUI:**

- **Input Prompt**: At the `>>>` prompt, type commands to execute on all connected hosts.
- **Output Display**: Outputs from each host are displayed with color-coded host names for clarity.
- **Navigation**: Use the arrow keys or mouse to scroll through the output.
- **Exit**: Type `exit` or press `Ctrl+C` or `Ctrl+D` to quit the TUI.
- **Override**: Type `override` after a host-key mismatch to accept the new
  keys and reconnect.
- **Options**: Supports `-t` (host tags), `-k` (default key), `-s` (separate output), and `-e` (allow empty lines) as in non-TUI mode. Note that `-n` (no-color), `-w` (terminal width), and `-c` (cursor control) are ignored in TUI mode, as the TUI handles these internally.

**Notes:**

- Requires the `urwid` library, automatically installed with `pip install ananta`.
- The TUI mode streams output in real-time for interleaved display or waits for complete output with `-s` (separate output).
- Cursor control codes are stripped to ensure proper rendering in the TUI.
- Host keys are verified on connect just like non-TUI mode. Newly trusted
  (TOFU) host keys and fingerprints are shown in the TUI pane and summarized
  again on exit. `@revoked` keys are always refused and cannot be overridden.
  A key change aborts the batch with a loud report — no commands run until
  resolved. Type `override` to accept the new keys and reconnect, or `exit` to
  quit. Alternatively, remove/replace the entry in `~/.ssh/known_hosts`
  yourself, or use non-TUI mode with `--override-mismatched-keys`.

### Options

**Single-letter options are case-insensitive.**

- `-n, --no-color`: Disable colorized output
- `-s, --separate-output`: Display output from each host separately
- `-t, --host-tags`: Filter hosts by tag(s), comma-separated (e.g., `web,db`)
- `-w, --terminal-width`: Manually set terminal width
- `-e, --allow-empty-line`: Permit printing of empty lines
- `-c, --allow-cursor-control`: Enable cursor control codes (e.g., for `fastfetch` or `neofetch`)
- `-v, --version`: Display the Ananta version
- `-k, --default-key`: Specify the default SSH private key
- `--override-mismatched-keys`: After a host-key mismatch, allow re-trusting the presented keys (requires typing `CONFIRM` once)
- `--tui`: Launch the Text User Interface (TUI) mode
- `--tui-light`: Launch the Text User Interface (TUI) mode with light theme for light terminal backgrounds

### Host-Key Verification

Ananta always verifies each server's host key against `~/.ssh/known_hosts`
before running any command:

- **Known key, matches** — connects normally.
- **Unknown host** — trusted on first use: the key is appended to your
  `known_hosts` file and a fingerprint summary is reported (at the end of CLI
  sessions, and both in-pane and on exit in TUI mode).
- **Revoked key (`@revoked`)** — always refused without retries and cannot be
  overridden.
- **Key changed since last connection** — that host is refused (no retries),
  the whole batch is aborted *before any command executes* (exit code 3),
  and both the recorded and presented fingerprints are shown. This protects
  you from man-in-the-middle attacks and prevents partially-applied changes
  across a fleet.

After verifying a key change out-of-band (server rebuild, etc.), you can
accept it by re-running with `--override-mismatched-keys` and typing
`CONFIRM` at the prompt. Reconnects after override remain pinned strictly to
the confirmed key; a different key on reconnect aborts the batch again.

**First run against new hosts:**

```console
$ ananta -t arch hosts.toml sudo pacman -Syu --noconfirm
...
Added 3 new host key(s) to /home/user/.ssh/known_hosts:
  - [10.0.0.10]:2222 (SHA256:xK9f...)
  - web-02 (SHA256:mQ2a...)
  - web-03 (SHA256:pL7b...)
```

The command runs normally; new keys are trusted, recorded, and only
reported once at the end. Subsequent runs are fully silent about them.

**Key changed since last connection:**

```console
$ ananta hosts.toml uptime

!! HOST KEY MISMATCH DETECTED - batch aborted, no commands executed.
  web-02: recorded SHA256:mQ2a... / presented SHA256:tR1c...

This may indicate a server rebuild or a man-in-the-middle attack.
Verify out-of-band (console access, colleague, change ticket), then:
  - fix or remove the affected hosts from your inventory and re-run, or
  - re-run with --override-mismatched-keys to accept the new keys.
```

Nothing was executed on any host — including the ones that connected fine —
so you never end up with a partially-applied change across your fleet.
The process exits with code **3**, which lets scripts distinguish a
security abort from ordinary failures. If no host connects at all, the
process exits with code **2**.

### Demo

[![asciicast](https://asciinema.org/a/711115.svg)](https://asciinema.org/a/711115)

[![asciicast](https://asciinema.org/a/711116.svg)](https://asciinema.org/a/711116)

## Contributing

We welcome contributions to Ananta! Whether you're fixing bugs, adding features, or improving docs, check out our [CONTRIBUTING.md](CONTRIBUTING.md) for details on how to get started.

## [License](LICENSE)

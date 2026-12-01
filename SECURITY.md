# Security Policy

## Supported Versions

| Version                                     | Supported          |
| ------------------------------------------- | ------------------ |
| HEAD (Git) / tip (Hg) (ongoing development) | :white_check_mark: |
| Latest release (`vX.Y.Z` marked as `latest`)| :white_check_mark: |
| Older releases                              | :x:                |

**Note**: Security fixes are applied to the current development (HEAD/tip) first. A new tagged release will follow to incorporate these updates.

## Reporting a Vulnerability

Please do not report security issues via public GitHub Issues. Instead, email vulnerabilities to my email address listed in the [LICENSE](LICENSE) file. Include:
- A description of the vulnerability.
- Steps to reproduce (if applicable).
- Potential impact.

As this is a *single person* project, I aim to acknowledge your report within **7 days** and will keep you updated on the resolution process.

## Disclosure

I follow a **coordinated disclosure** process. Please give me time to investigate and address the issue before disclosing it publicly.
Once resolved, vulnerabilities will be announced with credits to the reporter, unless you prefer to remain anonymous.

Thank you for helping keep this project secure!

## Built-in Host-Key Verification

Ananta verifies every server's SSH host key against `~/.ssh/known_hosts`
before executing any command. There is no option to disable this check.

- **Known key, matches** — connects normally.
- **Unknown host** — trusted on first use (TOFU): the key is appended to
  your `known_hosts` file and reported with its fingerprint (in both CLI and
  TUI modes).
- **Revoked key (`@revoked`)** — always refused without retries and cannot be
  overridden.
- **Key changed since last connection** — the connection is refused without
  retries and the entire batch is aborted *before any command executes*
  (exit code 3), showing both the recorded and presented fingerprints.

This design protects against man-in-the-middle attacks and prevents
partially-applied changes across a fleet of hosts. A key change can only be
accepted by re-running with `--override-mismatched-keys` and explicitly
typing `CONFIRM`, which replaces the stale entry (re-hashing entries that were
originally hashed) and pins the reconnect strictly to the confirmed key.

Scope notes for security reviewers:
- Hashed (`|1|salt|hash`) and `@revoked` `known_hosts` entries are supported;
  wildcard host patterns and certificate authority entries (`@cert-authority`)
  are preserved untouched rather than trusted. `known_hosts` is parsed and
  rewritten per-line using `surrogateescape` (preventing non-UTF-8 comments
  from disabling checks or wiping entries), guarded by an advisory POSIX
  `flock`, preserves symlink targets and existing permissions, and creates new
  `~/.ssh` directories with `0o700` and new `known_hosts` files with `0o600`.
- Multi-type `known_hosts` entries are verified per key type with recorded
  signature algorithms prioritized Ed25519-first; `--override-mismatched-keys`
  replaces only the mismatched key type rather than dropping valid keys of
  other types.
- Host keys are verified during the pre-flight connect phase using the same
  connection that later executes commands, avoiding a check-then-use gap.
  Post-override reconnects are pinned to the confirmed key blob, and any fresh
  mismatch during reconnect re-aborts the batch in both CLI and TUI modes.
- Automatic `~/.ssh` X.509 CA trust loading is disabled so all host-key
  decisions flow through `HostKeyPolicy`, and TOFU requests plain host keys so
  `HostCertificate`-enabled servers connect cleanly.
- Connections enforce strong, software-friendly cryptography with no retry
  downgrade on `DISC_KEY_EXCHANGE_FAILED`:
  - **Host & client signatures**: Ed25519-first (`ssh-ed25519`,
    `ecdsa-sha2-nistp256/384/521`, `rsa-sha2-256`, `rsa-sha2-512`), excluding
    legacy SHA-1 (`ssh-rsa`) and DSA (`ssh-dss`, `~/.ssh/id_dsa`).
  - **Ciphers**: AEAD first (`chacha20-poly1305@openssh.com`,
    `aes128-gcm@openssh.com`, `aes256-gcm@openssh.com`) ahead of CTR fallbacks
    (`aes128-ctr`, `aes256-ctr`).
  - **MACs**: Encrypt-then-MAC (`umac-128-etm@openssh.com` when supported by
    `libnettle`, `hmac-sha2-256-etm@openssh.com`, `hmac-sha2-512-etm@openssh.com`)
    ahead of MtE (`umac-128@openssh.com`, `hmac-sha2-256`, `hmac-sha2-512`),
    excluding SHA-1 and 64-bit UMAC.
  - **Key exchange**: runtime-filtered software-fast order
    (`mlkem768x25519-sha256`, `curve25519-sha256`,
    `curve25519-sha256@libssh.org`, `ecdh-sha2-nistp256`,
    `mlkem768nistp256-sha256`, `ecdh-sha2-nistp384`,
    `diffie-hellman-group14-sha256`), excluding SHA-1 and `rsa2048-sha256` KEX.
  - Per-host `~/.ssh/config` `KexAlgorithms`, `Ciphers`, `MACs`, and
    `RekeyLimit` timers are respected when explicitly configured; otherwise
    idle hourly rekeying is disabled (`rekey_seconds=None`, retaining
    `rekey_bytes=1 GiB`).
- Dangerous implicit `~/.ssh/config` directives (`ForwardAgent`,
  `ForwardX11Trusted`, `PasswordAuthentication`, `KbdInteractiveAuthentication`,
  `HostbasedAuthentication`, `GSSAPIAuthentication`, `GSSAPIKeyExchange`,
  `GSSAPIDelegateCredentials`) are explicitly disabled. When an explicit key
  (`-k` or `key_path`) is configured, `ssh-agent` identities are scoped to
  that key (`IdentitiesOnly` semantics).
- Terminal output, host names, mismatch/TOFU entries, and TUI list-form
  messages are sanitized with full ECMA-48 CSI parsing (preserving only plain
  SGR in default CLI and TUI modes) plus stripping incomplete CSI, `DEL`,
  OSC/DCS/APC/PM/SOS strings, and Unicode Bidi override/isolate controls. In
  `-c` mode, terminal queries (including `DA3` and `DECRQM`), DEC private
  modes, intermediate-byte CSI, colon subparameters, HPA, and ICH are stripped
  while preserving layout cursor movement for tools like `fastfetch`/`neofetch`.
- Host configs reject control characters, newlines, embedded whitespace,
  commas, and leading `@` in addresses (and control/whitespace characters in
  usernames and host names). Concurrency (64), per-host output queues (256),
  and stream chunk/line reads are bounded, and CLI `-s` streams into
  `SpooledTemporaryFile`.
- The TUI applies the same host-key policy, reports TOFU-added keys both
  in-pane and on exit, and aborts the batch on mismatch; type `override` in
  the TUI to accept the new keys and reconnect, matching the non-TUI
  `--override-mismatched-keys` + `CONFIRM` flow.

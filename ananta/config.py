import csv
import math
import os
import re
import sys
from typing import Any

from . import UNSPECIFIED_KEY_PATH

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def _has_control_chars(value: str) -> bool:
    """Return True if value contains C0/C1/DEL or Unicode Bidi control chars."""
    return bool(_CONTROL_CHAR_RE.search(value))


def _is_valid_host_address(value: str) -> bool:
    """Validate an IP/hostname against control chars, whitespace, commas, or leading '@'."""
    if not value or _has_control_chars(value):
        return False
    if any(ch.isspace() for ch in value) or "," in value:
        return False
    if value.startswith("@"):
        return False
    return True


def _is_valid_username(value: str) -> bool:
    """Validate an SSH username against control chars or whitespace."""
    if not value or _has_control_chars(value):
        return False
    if any(ch.isspace() for ch in value):
        return False
    return True


# A host record: (name, ip/hostname, ssh port, username, key_path, timeout, retries)
Host = tuple[str, str, int, str, str, float, int]

# Conditional import for TOML parsing
if sys.version_info >= (3, 11):
    import tomllib

    TOMLDecodeError: type[Exception] = tomllib.TOMLDecodeError
else:
    try:
        import tomli as tomllib  # Alias tomli as tomllib for consistent use

        TOMLDecodeError = tomllib.TOMLDecodeError
    except ImportError:
        tomllib = None  # type: ModuleType | None

        class _MissingTOMLDecodeError(ValueError):
            pass

        TOMLDecodeError = _MissingTOMLDecodeError


def _load_toml_data(toml_file_path: str) -> dict[str, Any]:
    """
    Loads data from a TOML file using the appropriate library (tomllib or tomli).
    Raises RuntimeError if tomli is needed but not installed on Python < 3.11.
    """
    if tomllib:
        with open(
            toml_file_path, "rb"
        ) as f:  # tomllib.load or tomli.load expects a binary file
            return tomllib.load(f)
    else:
        # This case should only be hit on Python < 3.11 if tomli failed to import
        raise RuntimeError(
            f"TOML host file ('{os.path.basename(toml_file_path)}') requires "
            "'tomli' to be installed on Python < 3.11. It should have been "
            "installed automatically with Ananta if using Python < 3.11. "
            "If not, please try reinstalling Ananta: "
            "pip install ananta --force-reinstall"
        )


def _validate_port(port: int) -> int:
    """Validate that port is in valid range 1-65535."""
    if isinstance(port, bool):
        raise ValueError(f"Port {port!r} must be an integer, not bool")
    if not isinstance(port, int):
        raise ValueError(f"Port {port!r} must be an integer")
    if not (1 <= port <= 65535):
        raise ValueError(f"Port {port} is not in valid range 1-65535")
    return port


def _validate_timeout(timeout: float) -> float:
    """Validate that timeout is a finite positive number."""
    if isinstance(timeout, bool):
        raise ValueError(f"Timeout {timeout!r} must be a number, not bool")
    if not isinstance(timeout, (int, float)):
        raise ValueError(f"Timeout {timeout!r} must be a number")
    value = float(timeout)
    if math.isnan(value) or math.isinf(value):
        raise ValueError(f"Timeout {timeout!r} must be finite")
    if value <= 0:
        raise ValueError(f"Timeout {timeout} must be positive")
    return value


def _validate_retries(retries: int) -> int:
    """Validate that retries is non-negative."""
    if isinstance(retries, bool):
        raise ValueError(f"Retries {retries!r} must be an integer, not bool")
    if not isinstance(retries, int):
        raise ValueError(f"Retries {retries!r} must be an integer")
    if retries < 0:
        raise ValueError(f"Retries {retries} must be non-negative")
    return retries


def _parse_port_value(value: Any) -> int:
    """Coerce a config port value to int without silent truncation."""
    if isinstance(value, bool):
        raise ValueError(f"Port {value!r} must be an integer, not bool")
    if isinstance(value, int):
        return _validate_port(value)
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"Port {value!r} must be an integer")
        return _validate_port(int(value))
    if isinstance(value, str):
        text = value.strip()
        try:
            return _validate_port(int(text))
        except ValueError as error:
            # int("22.9") already raises; re-raise with port context.
            if "Port" in str(error):
                raise
            raise ValueError(f"Port {value!r} must be an integer") from error
    raise ValueError(f"Port {value!r} must be an integer")


def _parse_timeout_value(value: Any) -> float:
    """Coerce a config timeout value to a finite positive float."""
    if isinstance(value, bool):
        raise ValueError(f"Timeout {value!r} must be a number, not bool")
    if isinstance(value, (int, float)):
        return _validate_timeout(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return _validate_timeout(float(text))
        except ValueError as error:
            if "Timeout" in str(error):
                raise
            raise ValueError(f"Timeout {value!r} must be a number") from error
    raise ValueError(f"Timeout {value!r} must be a number")


def _parse_retries_value(value: Any) -> int:
    """Coerce a config retries value to int without silent truncation."""
    if isinstance(value, bool):
        raise ValueError(f"Retries {value!r} must be an integer, not bool")
    if isinstance(value, int):
        return _validate_retries(value)
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"Retries {value!r} must be an integer")
        return _validate_retries(int(value))
    if isinstance(value, str):
        text = value.strip()
        try:
            return _validate_retries(int(text))
        except ValueError as error:
            if "Retries" in str(error):
                raise
            raise ValueError(f"Retries {value!r} must be an integer") from error
    raise ValueError(f"Retries {value!r} must be an integer")


def _deduplicate_hosts(hosts: list[Host]) -> list[Host]:
    """Detect and rename duplicate host names with a numeric suffix."""
    original_names = {host[0] for host in hosts}
    seen_counts: dict[str, int] = {}
    assigned_names: set[str] = set()
    result: list[Host] = []
    for host in hosts:
        name = host[0]
        if name in assigned_names:
            count = seen_counts.get(name, 0) + 1
            new_name = f"{name}-{count}"
            while new_name in assigned_names or new_name in original_names:
                count += 1
                new_name = f"{name}-{count}"
            seen_counts[name] = count
            assigned_names.add(new_name)
            print(
                f"Warning: Duplicate host name '{name}' renamed to '{new_name}'"
            )
            result.append((new_name, *host[1:]))
        else:
            seen_counts.setdefault(name, 0)
            assigned_names.add(name)
            result.append(host)
    return result


def _finalize_hosts(
    hosts: list[Host],
) -> tuple[list[Host], int]:
    """Deduplicate hosts and compute the display width of the longest name."""
    if not hosts:
        return [], 0
    hosts = _deduplicate_hosts(hosts)
    max_name_length = max(len(name) for name, *_ in hosts)
    return hosts, max_name_length


def _get_hosts_from_toml(
    toml_file_path: str, host_tags_filter_str: str | None
) -> tuple[list[Host], int]:
    """
    Reads hosts from a TOML file and returns a list of tuples with host details.
    """
    hosts_to_execute: list[Host] = []
    active_tags_filter: set[str] = (
        {tag.strip() for tag in host_tags_filter_str.split(",") if tag.strip()}
        if host_tags_filter_str
        else set()
    )

    try:
        data = _load_toml_data(toml_file_path)
    except FileNotFoundError:
        print(f"Error: TOML hosts file not found at '{toml_file_path}'")
        return [], 0
    except RuntimeError as e:
        print(f"Error: {e}")
        return [], 0
    except TOMLDecodeError as e:
        print(f"Error decoding TOML file '{toml_file_path}': {e}")
        return [], 0
    except Exception as e:
        print(
            f"An unexpected error occurred while loading TOML file "
            f"'{toml_file_path}': {e}"
        )
        return [], 0

    defaults = data.get("default", {})
    if not isinstance(defaults, dict):
        print(
            f"Warning: Skipping non-dictionary 'default' section in '{toml_file_path}'."
        )
        defaults = {}

    # Validate and set default values
    try:
        default_port = _parse_port_value(defaults.get("port", 22))
    except (ValueError, TypeError):
        print(f"Warning: Invalid default port in '{toml_file_path}', using 22")
        default_port = 22

    default_username: str | None = defaults.get("username")
    default_key_path: str = defaults.get("key_path", UNSPECIFIED_KEY_PATH)

    # default tags won't be overridden but got appended by host-specific tags
    default_tags: list[str] = defaults.get("tags", [])
    if not isinstance(default_tags, list) or not all(
        isinstance(tag, str) for tag in default_tags
    ):
        print(
            f"Warning: Invalid default 'tags' in '{toml_file_path}' "
            "(must be a list of strings). Ignoring default tags."
        )
        default_tags = []
    else:
        default_tags = [tag.strip() for tag in default_tags if tag.strip()]

    try:
        default_timeout = _parse_timeout_value(defaults.get("timeout", 5.0))
    except (ValueError, TypeError):
        print(
            f"Warning: Invalid default timeout in '{toml_file_path}', using 5.0"
        )
        default_timeout = 5.0

    try:
        default_retries = _parse_retries_value(defaults.get("retries", 2))
    except (ValueError, TypeError):
        print(
            f"Warning: Invalid default retries in '{toml_file_path}', using 2"
        )
        default_retries = 2

    for host_name, host_config in data.items():
        if host_name == "default":
            continue
        if not isinstance(host_config, dict):
            print(
                f"Warning: Skipping non-dictionary section '{host_name}' in "
                f"TOML file '{toml_file_path}'."
            )
            continue
        if _has_control_chars(host_name):
            print(
                f"Warning: Host name in '{toml_file_path}' contains invalid "
                "control characters. Skipping!"
            )
            continue

        ip_address: str | None = host_config.get("ip")
        # ip_address accepts both IP address and resolvable hostname
        if (
            not ip_address
            or not isinstance(ip_address, str)
            or not ip_address.strip()
        ):
            print(
                f"Warning: Host '{host_name}' in '{toml_file_path}' is missing "
                "'ip' or 'ip' is not a string. Skipping!"
            )
            if any(isinstance(value, dict) for value in host_config.values()):
                print(
                    f"Hint: Section '[{host_name}]' contains nested tables. "
                    "If you meant a host name with dots, quote it as "
                    f'["{host_name}..."] per TOML dotted-key rules.'
                )
            continue
        ip_address = ip_address.strip()
        if not _is_valid_host_address(ip_address):
            print(
                f"Warning: Host '{host_name}' in '{toml_file_path}' has an "
                "invalid 'ip' value. Skipping!"
            )
            continue

        try:
            port_str = host_config.get("port", default_port)
            ssh_port = _parse_port_value(port_str)
            username = host_config.get("username", default_username)
            if (
                not username
                or not isinstance(username, str)
                or not username.strip()
            ):
                print(
                    f"Warning: Host '{host_name}' in '{toml_file_path}' is missing "
                    "'username' or 'username' is not a string. Skipping!"
                )
                continue
            username = username.strip()
            if not _is_valid_username(username):
                print(
                    f"Warning: Host '{host_name}' in '{toml_file_path}' has an "
                    "invalid 'username' value. Skipping!"
                )
                continue
            raw_key_path = host_config.get("key_path", default_key_path)
            key_path = (
                str(raw_key_path).strip()
                if raw_key_path and str(raw_key_path).strip()
                else UNSPECIFIED_KEY_PATH
            )
            try:
                timeout = _parse_timeout_value(
                    host_config.get("timeout", default_timeout)
                )
            except (ValueError, TypeError):
                print(
                    f"Warning: Invalid timeout for host '{host_name}' in '{toml_file_path}', using {default_timeout}"
                )
                timeout = default_timeout
            try:
                retries = _parse_retries_value(
                    host_config.get("retries", default_retries)
                )
            except (ValueError, TypeError):
                print(
                    f"Warning: Invalid retries for host '{host_name}' in '{toml_file_path}', using {default_retries}"
                )
                retries = default_retries
            current_host_tags_list: list[str] = host_config.get("tags", [])
            if not isinstance(current_host_tags_list, list) or not all(
                isinstance(tag, str) for tag in current_host_tags_list
            ):
                print(
                    f"Warning: Host '{host_name}' in '{toml_file_path}' has "
                    "invalid 'tags' (must be a list of strings). Treating as no tags."
                )
                current_host_tags_list = []
            else:
                current_host_tags_list = [
                    tag.strip() for tag in current_host_tags_list if tag.strip()
                ]

            if (
                not active_tags_filter
                or not active_tags_filter.isdisjoint(default_tags)
                or not active_tags_filter.isdisjoint(current_host_tags_list)
            ):
                hosts_to_execute.append(
                    (
                        host_name,
                        ip_address,
                        ssh_port,
                        username,
                        key_path,
                        timeout,
                        retries,
                    )
                )
        except ValueError as error:
            if "Port" in str(error):
                print(
                    f"Hosts file (TOML) '{toml_file_path}': Error parsing port for "
                    f"host '{host_name}': {error}. Skipping!"
                )
            else:
                print(
                    f"Hosts file (TOML) '{toml_file_path}': Error parsing port for "
                    f"host '{host_name}'. Port must be an integer. Skipping!"
                )
        except (KeyError, TypeError) as e:
            print(
                f"Hosts file (TOML) '{toml_file_path}': Unexpected error processing "
                f"host '{host_name}': {e}. Skipping!"
            )

    return _finalize_hosts(hosts_to_execute)


def _get_hosts_from_csv(
    csv_file_path: str, host_tags_filter_str: str | None
) -> tuple[list[Host], int]:
    """
    Reads hosts from a CSV file and returns a list of tuples with host details.
    """
    hosts_to_execute: list[Host] = []
    active_tags_filter: set[str] = (
        {tag.strip() for tag in host_tags_filter_str.split(",") if tag.strip()}
        if host_tags_filter_str
        else set()
    )

    try:
        with open(csv_file_path, "r", encoding="utf-8") as hosts_file_obj:
            csv_reader = csv.reader(hosts_file_obj)
            for row_line, row in enumerate(csv_reader, start=1):
                if (
                    not row
                    or not any(cell.strip() for cell in row)
                    or row[0].strip().startswith("#")
                ):
                    continue

                # Check for minimum number of columns before unpacking
                if len(row) < 4:
                    print(
                        f"Hosts file (CSV): '{csv_file_path}' row {row_line} is incomplete "
                        "(expected at least 4 columns for name, ip, port, user). Skipping!"
                    )
                    continue

                host_name = row[0].strip()
                ip_address = row[1].strip()
                str_port = row[2].strip()
                username = row[3].strip()
                if not host_name or not ip_address or not username:
                    print(
                        f"Hosts file (CSV): '{csv_file_path}' row {row_line} has "
                        "empty required fields (name, ip, user). Skipping!"
                    )
                    continue
                if (
                    _has_control_chars(host_name)
                    or not _is_valid_host_address(ip_address)
                    or not _is_valid_username(username)
                ):
                    print(
                        f"Hosts file (CSV): '{csv_file_path}' row {row_line} has "
                        "invalid host name, ip, or username. Skipping!"
                    )
                    continue
                try:
                    ssh_port = _parse_port_value(str_port)
                    key_path = (
                        row[4].strip()
                        if len(row) > 4 and row[4].strip()
                        else UNSPECIFIED_KEY_PATH
                    )
                    tags_in_csv_str = row[5] if len(row) > 5 else ""
                except ValueError as error:
                    if "Port" in str(error):
                        print(
                            f"Hosts file (CSV): '{csv_file_path}' parse error at row {row_line} "
                            f"({error}). Skipping!"
                        )
                    else:
                        print(
                            f"Hosts file (CSV): '{csv_file_path}' parse error at row {row_line} "
                            "(port must be an integer). Skipping!"
                        )
                    continue
                # IndexError for key_path or tags_in_csv_str is avoided by conditional access

                tags_list = (
                    [
                        tag.strip()
                        for tag in tags_in_csv_str.split(":")
                        if tag.strip()
                    ]
                    if tags_in_csv_str
                    else []
                )
                if not active_tags_filter or not active_tags_filter.isdisjoint(
                    tags_list
                ):
                    hosts_to_execute.append(
                        (
                            host_name,
                            ip_address,
                            ssh_port,
                            username,
                            key_path,
                            5.0,
                            2,
                        )
                    )
    except FileNotFoundError:
        print(f"Error: CSV hosts file not found at '{csv_file_path}'")
        return [], 0
    except Exception as e:
        print(
            f"An unexpected error occurred while reading CSV file '{csv_file_path}': {e}"
        )
        return [], 0

    return _finalize_hosts(hosts_to_execute)


def get_hosts(
    host_file_path: str, host_tags: str | None
) -> tuple[list[Host], int]:
    """
    Reads hosts from a file (TOML or CSV) and returns a list of tuples with host details.
    """
    if not host_file_path:
        return [], 0
    _root, file_ext = os.path.splitext(host_file_path.lower())
    if file_ext == ".toml":
        return _get_hosts_from_toml(host_file_path, host_tags)
    elif file_ext == ".csv":
        return _get_hosts_from_csv(host_file_path, host_tags)
    else:
        print(
            f"Warning: Unknown or missing host file extension for "
            f"'{os.path.basename(host_file_path)}'. Attempting to parse as CSV."
        )
        return _get_hosts_from_csv(host_file_path, host_tags)

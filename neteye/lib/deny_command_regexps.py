"""Refuse commands typed by users that match DENY_COMMAND_REGEXPS.

This guards against operator mistakes; it is not access control. A device
account with read-only rights is the real control.
"""

import re

import netmiko

from neteye.lib.command_validation import InvalidCommandError

SETTING_NAME = "DENY_COMMAND_REGEXPS"
ALL_DEVICE_TYPES_KEY = "all"
_TRANSPORT_SUFFIXES = ("_ssh", "_telnet", "_serial")


class DeniedCommandError(InvalidCommandError):
    """Raised when a command matches one of the DENY_COMMAND_REGEXPS."""


def base_device_type(device_type: str) -> str:
    """Drop the transport suffix: cisco_ios_telnet -> cisco_ios."""
    for suffix in _TRANSPORT_SUFFIXES:
        if device_type.endswith(suffix):
            return device_type[: -len(suffix)]
    return device_type


def _known_device_types() -> set[str]:
    return {base_device_type(platform) for platform in netmiko.platforms}


class DenyCommandRegexps:
    """Regexps keyed by device type; the key "all" applies to every device type.

    A command is denied when any regexp for "all" or for the node's device type
    is found anywhere in it (re.search, case-insensitive, after collapsing
    whitespace). Anchor a regexp with ^ to match only at the start.
    """

    def __init__(self, regexps_by_device_type):
        if not isinstance(regexps_by_device_type, dict):
            raise ValueError(f"{SETTING_NAME} must be a table keyed by device type")
        known_device_types = _known_device_types() | {ALL_DEVICE_TYPES_KEY}
        self._patterns_by_device_type: dict[str, list[re.Pattern]] = {}
        for key, regexps in regexps_by_device_type.items():
            device_type = str(key).lower()
            if device_type not in known_device_types:
                raise ValueError(
                    f"{SETTING_NAME}: unknown device type '{key}' "
                    f"(use '{ALL_DEVICE_TYPES_KEY}' or a device type without _ssh/_telnet/_serial)"
                )
            if not isinstance(regexps, list) or not all(isinstance(regexp, str) for regexp in regexps):
                raise ValueError(f"{SETTING_NAME}.{key} must be a list of strings")
            patterns = self._patterns_by_device_type.setdefault(device_type, [])
            for regexp in regexps:
                try:
                    patterns.append(re.compile(regexp, re.IGNORECASE))
                except re.error as err:
                    raise ValueError(f"{SETTING_NAME}.{key}: invalid regexp '{regexp}': {err}") from err

    def validate(self, command: str, device_type: str | None) -> None:
        normalized = " ".join(command.split())
        patterns = list(self._patterns_by_device_type.get(ALL_DEVICE_TYPES_KEY, []))
        if device_type:
            patterns += self._patterns_by_device_type.get(base_device_type(device_type), [])
        for pattern in patterns:
            if pattern.search(normalized):
                raise DeniedCommandError(f"Command matches {SETTING_NAME}: '{pattern.pattern}'")

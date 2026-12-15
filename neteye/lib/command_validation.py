"""Checks on text before it is sent to a network device.

A line break inside a command is executed by the device as a second command,
so anything that reaches a device CLI must be checked here first.
"""

import unicodedata

# Control characters (Cc) plus the Unicode line and paragraph separators.
_CONTROL_CATEGORIES = {"Cc", "Zl", "Zp"}

# Command chaining, output redirection and inline help on device CLIs.
_PARAMETER_METACHARACTERS = set(";|<>?")


class InvalidCommandError(ValueError):
    """Raised when text is not safe to send to a device."""


def _has_control_characters(value: str) -> bool:
    return any(unicodedata.category(char) in _CONTROL_CATEGORIES for char in value)


def validate_command(command: str) -> None:
    """Accept only a single, non-empty command line.

    An empty command is refused because the Enter key alone can answer a
    confirmation prompt left open on the device.
    """
    if not command.strip():
        raise InvalidCommandError("Command is required")
    if _has_control_characters(command):
        raise InvalidCommandError(
            "Command must not contain line breaks or other control characters"
        )


def validate_command_parameter(label: str, value: str | None) -> None:
    """Accept only a single word as a value placed inside a command."""
    if not value:
        return
    if _has_control_characters(value) or any(
        char.isspace() or char in _PARAMETER_METACHARACTERS for char in value
    ):
        raise InvalidCommandError(
            f"{label} must not contain spaces, control characters or any of ; | < > ?"
        )

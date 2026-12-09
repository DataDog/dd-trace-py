"""Module for IAST sanitizers that apply security marks to function return values.

Sanitizers are functions that clean/escape their inputs to prevent security issues.
If a sanitizer returns a value, we mark that value as secure for specific vulnerability types.
"""

from collections.abc import Sequence
from typing import Callable
from typing import TypeVar

from ddtrace.appsec._iast._taint_tracking import VulnerabilityType
from ddtrace.appsec._iast.secure_marks.base import add_secure_mark


_T = TypeVar("_T")


def mark_sanitizer_result(
    vulnerability_types: list[VulnerabilityType],
    instance: object,
    args: Sequence[object],
    kwargs: dict[str, object],
    result: object,
) -> None:
    """Mark a sanitizer's return value as secure for specific vulnerability types."""
    add_secure_mark(result, vulnerability_types)


def create_sanitizer(
    vulnerability_types: list[VulnerabilityType],
    wrapped: Callable[..., _T],
    instance: object,
    args: Sequence[object],
    kwargs: dict[str, object],
) -> _T:
    """Create a sanitizer function wrapper that marks return values as secure for a specific vulnerability type."""
    # Apply the sanitizer function
    result = wrapped(*args, **kwargs)

    add_secure_mark(result, vulnerability_types)

    return result


def path_traversal_sanitizer(
    wrapped: Callable[..., _T], instance: object, args: Sequence[object], kwargs: dict[str, object]
) -> _T:
    """Sanitizer for werkzeug.utils.secure_filename that marks filenames as safe from path traversal.

    Args:
        wrapped: The original secure_filename function
        instance: The instance (None for module functions)
        args: Positional arguments
        kwargs: Keyword arguments

    Returns:
        The sanitized filename
    """
    return create_sanitizer([VulnerabilityType.PATH_TRAVERSAL], wrapped, instance, args, kwargs)


def xss_sanitizer(
    wrapped: Callable[..., _T], instance: object, args: Sequence[object], kwargs: dict[str, object]
) -> _T:
    """Sanitizer for HTML escaping functions that mark output as safe from XSS.

    Args:
        wrapped: The original quote function
        instance: The instance (None for module functions)
        args: Positional arguments
        kwargs: Keyword arguments

    Returns:
        The sanitized string
    """
    return create_sanitizer([VulnerabilityType.XSS], wrapped, instance, args, kwargs)


def sqli_sanitizer(
    wrapped: Callable[..., _T], instance: object, args: Sequence[object], kwargs: dict[str, object]
) -> _T:
    """Sanitizer for SQL quoting functions that mark output as safe from SQL injection.

    Args:
        wrapped: The original quote function
        instance: The instance (None for module functions)
        args: Positional arguments
        kwargs: Keyword arguments

    Returns:
        The quoted SQL value
    """
    return create_sanitizer([VulnerabilityType.SQL_INJECTION], wrapped, instance, args, kwargs)


def cmdi_sanitizer(
    wrapped: Callable[..., _T], instance: object, args: Sequence[object], kwargs: dict[str, object]
) -> _T:
    """Sanitizer for shell command quoting functions that mark output as safe from command injection.

    Args:
        wrapped: The original quote function
        instance: The instance (None for module functions)
        args: Positional arguments
        kwargs: Keyword arguments

    Returns:
        The quoted shell command
    """
    return create_sanitizer([VulnerabilityType.COMMAND_INJECTION], wrapped, instance, args, kwargs)


def header_injection_sanitizer(
    wrapped: Callable[..., _T], instance: object, args: Sequence[object], kwargs: dict[str, object]
) -> _T:
    return create_sanitizer([VulnerabilityType.HEADER_INJECTION], wrapped, instance, args, kwargs)

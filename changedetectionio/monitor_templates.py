"""Reusable monitor configuration templates.

A monitor template is a snapshot of the three configuration areas called out by
the product requirement:

* notification settings,
* content/change filters,
* request headers.

Templates are value snapshots, not live references. Applying a template therefore
deep-copies its configuration into a new watch. Later template edits never touch
watches created from it.
"""

from __future__ import annotations

from copy import deepcopy
import time
from uuid import uuid4


TEMPLATE_FILENAME = "monitor-templates.json"

NOTIFICATION_FIELDS = (
    "notification_urls",
    "notification_title",
    "notification_body",
    "notification_format",
    "notification_muted",
    "notification_screenshot",
    "filter_failure_notification_send",
)

FILTER_FIELDS = (
    "include_filters",
    "subtractive_selectors",
    "ignore_text",
    "trigger_text",
    "text_should_not_be_present",
    "extract_text",
    "extract_lines_containing",
    "trim_text_whitespace",
    "sort_text_alphabetically",
    "remove_duplicate_lines",
    "check_unique_lines",
    "strip_ignored_lines",
    "filter_text_added",
    "filter_text_removed",
    "filter_text_replaced",
    "conditions",
    "conditions_match_logic",
)

REQUEST_HEADER_FIELDS = ("headers",)

MONITOR_TEMPLATE_FIELDS = NOTIFICATION_FIELDS + FILTER_FIELDS + REQUEST_HEADER_FIELDS
MONITOR_TEMPLATE_FIELD_SET = frozenset(MONITOR_TEMPLATE_FIELDS)

LIST_FIELDS = frozenset({
    "notification_urls",
    "include_filters",
    "subtractive_selectors",
    "ignore_text",
    "trigger_text",
    "text_should_not_be_present",
    "extract_text",
    "extract_lines_containing",
})

BOOLEAN_FIELDS = frozenset({
    "notification_muted",
    "notification_screenshot",
    "filter_failure_notification_send",
    "trim_text_whitespace",
    "sort_text_alphabetically",
    "remove_duplicate_lines",
    "check_unique_lines",
    "filter_text_added",
    "filter_text_removed",
    "filter_text_replaced",
})

NULLABLE_BOOLEAN_FIELDS = frozenset({"strip_ignored_lines"})

SCALAR_STRING_FIELDS = frozenset({
    "notification_title",
    "notification_body",
    "notification_format",
    "conditions_match_logic",
})


class MonitorTemplateError(ValueError):
    """Raised when a monitor template name or configuration is invalid."""


class MonitorTemplateNotFound(KeyError):
    """Raised when a template UUID does not exist."""


def parse_header_text(value) -> dict[str, str]:
    """Parse the ``Key: Value`` textarea format used by the watch edit form."""
    headers: dict[str, str] = {}
    if value is None:
        return headers
    if isinstance(value, dict):
        for key, header_value in value.items():
            key_text = str(key).strip()
            if key_text:
                headers[key_text] = "" if header_value is None else str(header_value).strip()
        return headers
    if not isinstance(value, str):
        raise MonitorTemplateError("Request headers must be an object or Key: Value text.")

    for line_number, line in enumerate(value.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        if ":" not in line:
            raise MonitorTemplateError(f"Request header line {line_number} is missing a ':' separator.")
        key, header_value = line.split(":", 1)
        key = key.strip()
        header_value = header_value.strip()
        if not key:
            raise MonitorTemplateError(f"Request header line {line_number} has an empty name.")
        if not header_value:
            raise MonitorTemplateError(f"Request header '{key}' has an empty value.")
        headers[key] = header_value
    return headers


def string_list(value) -> list[str]:
    """Normalize a list field or newline-separated form value into stripped strings."""
    if value is None:
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.splitlines() if item.strip()]
    if isinstance(value, (list, tuple, set)):
        result = []
        for item in value:
            text = "" if item is None else str(item).strip()
            if text:
                result.append(text)
        return result
    raise MonitorTemplateError("Expected a list of values or newline-separated text.")


def _normalize_boolean(value, *, nullable: bool = False):
    if value is None:
        return None if nullable else False
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("", "none", "null"):
            return None if nullable else False
        if normalized in ("1", "true", "yes", "on", "y"):
            return True
        if normalized in ("0", "false", "no", "off", "n"):
            return False
    return bool(value)


def normalize_template_config(config) -> dict:
    """Return a detached, normalized copy of only the supported template fields."""
    if config is None:
        return {}
    if not isinstance(config, dict):
        raise MonitorTemplateError("Template configuration must be an object.")

    normalized: dict = {}
    for field in MONITOR_TEMPLATE_FIELDS:
        if field not in config:
            continue
        value = config[field]

        if field in LIST_FIELDS:
            normalized[field] = string_list(value)
        elif field == "headers":
            normalized[field] = parse_header_text(value)
        elif field in BOOLEAN_FIELDS:
            normalized[field] = _normalize_boolean(value)
        elif field in NULLABLE_BOOLEAN_FIELDS:
            normalized[field] = _normalize_boolean(value, nullable=True)
        elif field in SCALAR_STRING_FIELDS:
            if value is None:
                normalized[field] = None
            elif field == "notification_format" and not str(value).strip():
                # Blank format means "use the system/watch default" rather than storing
                # an empty enum value that later fails API validation.
                normalized[field] = "System default"
            elif field in ("notification_title", "notification_body") and not str(value).strip():
                normalized[field] = None
            else:
                normalized[field] = str(value)
        elif field == "conditions":
            # Conditions are structured rules. Keep them as plain JSON-compatible data and
            # deep-copy so callers cannot mutate the stored template through the result.
            if value is not None and not isinstance(value, (list, dict)):
                raise MonitorTemplateError("Conditions must be a list or object.")
            normalized[field] = deepcopy(value)

    return normalized


def extract_template_config(watch) -> dict:
    """Extract the supported template configuration from a watch-like mapping."""
    if watch is None:
        return {}
    return normalize_template_config({field: watch.get(field) for field in MONITOR_TEMPLATE_FIELDS})


def new_monitor_template(name: str, config=None, *, template_id: str | None = None,
                         description: str = "") -> dict:
    """Create a new detached template record."""
    clean_name = (name or "").strip()
    if not clean_name:
        raise MonitorTemplateError("Template name is required.")
    if len(clean_name) > 200:
        raise MonitorTemplateError("Template name must be 200 characters or fewer.")

    now = int(time.time())
    return {
        "uuid": template_id or str(uuid4()),
        "name": clean_name,
        "description": (description or "").strip()[:2000],
        "date_created": now,
        "date_modified": now,
        "config": normalize_template_config(config),
    }


def merge_template_config(template_config, overrides=None) -> dict:
    """Copy a template config and overlay explicit creation values.

    Nested headers are merged by header name, with explicit values winning. Every
    mutable value in the result is detached from the template and from ``overrides``.
    """
    merged = normalize_template_config(template_config)
    overrides = overrides or {}
    if not isinstance(overrides, dict):
        raise MonitorTemplateError("Template overrides must be an object.")

    for key, value in overrides.items():
        if key not in MONITOR_TEMPLATE_FIELD_SET:
            # Callers use this helper with the complete watch creation payload, so URL,
            # tag, processor and other watch fields must survive the merge.
            merged[key] = deepcopy(value) if isinstance(value, (dict, list)) else value
            continue

        if key == "headers" and isinstance(value, dict):
            template_headers = merged.get("headers", {})
            merged_headers = deepcopy(template_headers)
            merged_headers.update(parse_header_text(value))
            merged["headers"] = merged_headers
        else:
            normalized = normalize_template_config({key: value})
            if key in normalized:
                merged[key] = normalized[key]

    return merged

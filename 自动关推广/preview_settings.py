"""Shared settings for automatic unit previews."""

import math


PREVIEW_WAIT_MINUTES_KEY = "auto_preview_wait_minutes"
DEFAULT_PREVIEW_WAIT_MINUTES = 5.0


def parse_preview_wait_minutes(value):
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise ValueError("Invalid preview wait")
    try:
        minutes = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError("Invalid preview wait") from exc
    if minutes < 0 or not math.isfinite(minutes * 60):
        raise ValueError("Invalid preview wait")
    return minutes


def preview_wait_minutes(config):
    try:
        return parse_preview_wait_minutes(config.get(PREVIEW_WAIT_MINUTES_KEY, DEFAULT_PREVIEW_WAIT_MINUTES))
    except ValueError:
        return DEFAULT_PREVIEW_WAIT_MINUTES

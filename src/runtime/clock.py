"""Wall-clock timestamps in UTC."""

from datetime import datetime, timezone


TIMESTAMP_FORMAT = "%Y-%m-%d_%H:%M:%S"


def utc_now() -> datetime:
    """Return a timezone-aware UTC datetime."""

    return datetime.now(timezone.utc)


def utc_timestamp() -> str:
    """Return the compact UTC timestamp used by event logs."""

    return utc_now().strftime(TIMESTAMP_FORMAT)


def utc_iso_timestamp() -> str:
    """Return an ISO 8601 UTC timestamp."""

    return utc_now().isoformat()

"""The pause of indexing after a refused call, HTTP 429 (docs/spec.md 14.3)."""

from __future__ import annotations

import math
import random
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

LONGEST_ASKED_S = 3600.0
"""The most that is waited because the endpoint asks for it; then one call finds out."""
SPREAD = 0.2
"""The part by which a pause is lengthened at random, so that replicas do not return at once."""


class Backoff:
    """When the queue may call one model again, in this process."""

    def __init__(
        self, base_s: float, most_s: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.base = base_s
        self.most = most_s
        self.clock = clock
        self.refusals = 0  # in a row, each after a pause
        self.until = -math.inf

    def remaining(self) -> float:
        """Seconds until the pause ends; 0 when there is none."""
        return max(0.0, self.until - self.clock())

    def refused(self, sent: float, asked_s: float | None) -> bool:
        """A call sent at `sent` got a 429; True when that begins a new pause.

        Calls sent before the last pause ended belong to the same refusal: they do not
        double it, and only lengthen it when the endpoint asks for more."""
        new = sent >= self.until
        wait = 0.0
        if new:
            self.refusals += 1
            wait = min(self.base * 2.0 ** min(self.refusals - 1, 30), self.most)
        wait = max(wait, min(asked_s or 0.0, LONGEST_ASKED_S))
        if wait:
            wait *= 1 + random.uniform(0, SPREAD)
            self.until = max(self.until, self.clock() + wait)
        return new

    def accepted(self, sent: float) -> None:
        """A call of the queue was answered: the next refusal starts from the base again."""
        if sent >= self.until:
            self.refusals = 0


def retry_after(value: str | None) -> float | None:
    """The seconds of a `Retry-After` header, a number or a date; None when unusable."""
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        at = parsedate_to_datetime(value)
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return max(0.0, (at - datetime.now(UTC)).total_seconds())

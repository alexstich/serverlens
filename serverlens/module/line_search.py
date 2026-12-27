"""Line search shared by the log, journal and file modules."""
from __future__ import annotations

import time
from typing import Iterable

import regex

from serverlens.security.log_masker import LogMasker

SEARCH_TIMEOUT = 5.0
TIMEOUT_NOTE = f"[TIMEOUT: search exceeded {SEARCH_TIMEOUT}s limit]"


class LinePattern:
    """A client's regex with a hard time limit.

    The standard ``re`` cannot be interrupted and holds the GIL, so one bad
    pattern would freeze the whole server.
    """

    def __init__(self, query: str) -> None:
        """Raises ValueError if the query is not a valid regex."""
        try:
            self._pattern = regex.compile(query)
        except regex.error as e:
            raise ValueError("Invalid regex pattern") from e

    def matches(self, line: str, deadline: float) -> bool:
        """Raises TimeoutError when ``deadline`` (time.monotonic) passes."""
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return self._pattern.search(line, timeout=left, concurrent=True) is not None


def search_lines(
    lines: Iterable[str],
    query: str,
    pattern: LinePattern | None,
    limit: int,
    masker: LogMasker | None = None,
) -> list[str]:
    """Matching lines, masked. Matching runs on the masked line, so a search cannot
    probe for hidden values."""
    # Masking is the slow part: skip it for lines that cannot match anyway.
    prefilter = pattern is None and (masker is None or not masker.may_produce(query))
    deadline = time.monotonic() + SEARCH_TIMEOUT
    matches: list[str] = []

    for raw_line in lines:
        if len(matches) >= limit:
            break
        if time.monotonic() > deadline:
            matches.append(TIMEOUT_NOTE)
            break
        line = raw_line.rstrip("\n\r")
        if prefilter and query not in line:
            continue
        if masker is not None:
            line = masker.mask(line)
        try:
            found = query in line if pattern is None else pattern.matches(line, deadline)
        except TimeoutError:
            matches.append(TIMEOUT_NOTE)
            break
        if found:
            matches.append(line)

    return matches

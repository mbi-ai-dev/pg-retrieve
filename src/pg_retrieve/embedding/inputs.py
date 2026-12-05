"""What a chunk or a passage is embedded as (docs/spec.md 12.8, 14.3).

Shared by the service's queue, its search legs and the worker, so that a vector means
the same wherever it was made.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

TITLE = "{title}"
NO_TITLE = "none"
_SPACE = re.compile(r"\s+")


def document_prefix(template: str, title: str | None) -> str:
    """The prefix with every `{title}` replaced: the title with whitespace collapsed, or
    `none` without one. Nothing else is interpreted."""
    if TITLE not in template:
        return template
    filled = _SPACE.sub(" ", title).strip() if title else ""
    return template.replace(TITLE, filled or NO_TITLE)


def embedding_input(
    prefix: str, title: str, heading_path: Sequence[str], text: str, context_header: bool
) -> str:
    """Document prefix, context line and text (12.8). With `{title}` in the prefix the
    title goes there and the context line is the heading path alone."""
    head = document_prefix(prefix, title)
    if not context_header:
        return head + text
    if TITLE in prefix:
        return f"{head}{' > '.join(heading_path)}\n{text}" if heading_path else head + text
    context = title if not heading_path else f"{title} | {' > '.join(heading_path)}"
    return f"{head}{context}\n{text}"

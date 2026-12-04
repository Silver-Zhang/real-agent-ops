"""Mention detection.

The webhook gives us raw Markdown, not a list of mentioned users, so the
service has to decide for itself whether a comment addresses the bot. The rules
here are deliberately narrow: a false positive costs a model call and a wrong
reply, while a false negative only means the user repeats the request.

Deliberate non-goals: aliases, fuzzy names, intent detection. See
``docs/real-agent-v1-spec.md`` R8.
"""

from __future__ import annotations

import re

# ``` fenced ``` or ~~~ fenced ~~~ blocks, including the info string.
_FENCED_CODE = re.compile(r"(?ms)^[ \t]*(```|~~~).*?^[ \t]*\1[ \t]*$")
# `inline code`, but not across a blank line.
_INLINE_CODE = re.compile(r"`[^`\n]*`")
# Lines that quote someone else's text.
_BLOCKQUOTE = re.compile(r"(?m)^[ \t]*>.*$")
_ADDRESSED_QUOTE = re.compile(r"(?m)^[ \t]*@[A-Za-z0-9_.-]+[ \t]+>.*$")
# Bare URLs; an "@" inside a link is not an address.
_URL = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://\S+")

# Candidate mention tokens. Trailing punctuation is stripped afterwards so that
# "@real-agent." at the end of a sentence still counts, while "@real-agent.bak"
# (a different account) does not.
_CANDIDATE = re.compile(r"@([A-Za-z0-9_.-]+)")
_TRAILING = ".,:;!?)\"'"


def strip_quoted_blocks(text: str) -> str:
    """Remove quoted paragraphs and fenced examples from a decision request."""
    visible = _BLOCKQUOTE.sub(" ", _FENCED_CODE.sub(" ", text))
    return _ADDRESSED_QUOTE.sub(" ", visible)


def strip_noise(text: str) -> str:
    """Remove regions where an ``@name`` would be an example, not a request."""
    if not text:
        return ""
    cleaned = _FENCED_CODE.sub(" ", text)
    cleaned = _INLINE_CODE.sub(" ", cleaned)
    cleaned = _BLOCKQUOTE.sub(" ", cleaned)
    cleaned = _URL.sub(" ", cleaned)
    return cleaned


def mentioned_users(text: str) -> list[str]:
    """Return the account names mentioned in ``text``, lower-cased, de-duplicated.

    Order is preserved so callers can log the first mention.
    """
    seen: dict[str, None] = {}
    for match in _CANDIDATE.finditer(strip_noise(text)):
        token = match.group(1).rstrip(_TRAILING).lower()
        if token:
            seen.setdefault(token, None)
    return list(seen)


def mentions(text: str, username: str) -> bool:
    """True when ``text`` mentions ``username`` outside code, quotes and URLs."""
    if not username:
        return False
    return username.lower() in mentioned_users(text)

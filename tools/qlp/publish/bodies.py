"""Pull request text the bot owns, between two markers, so a person can write above or below it.

The block also keeps what the bot last set (title, labels, draft, a hash of its proposal). The next run compares
that with the pull request: a title or draft state a person changed is left alone, and only labels the bot added
itself are removed.
"""

from __future__ import annotations

import json
import re

BEGIN, END = "<!-- qlp:begin -->", "<!-- qlp:end -->"
BLOCK = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END), re.S)
STATE = re.compile(r"<!-- qlp:state (\{.*?\}) -->")


def wrap(text: str, state: dict) -> str:
    data = json.dumps(state, sort_keys=True).replace(">", "\\u003e")
    return f"{BEGIN}\n{text.rstrip()}\n\n<!-- qlp:state {data} -->\n{END}"


def merge(old: str | None, text: str, state: dict) -> str:
    """The new body: the bot block replaced in place. A body without markers was written by an older bot in full."""
    block = wrap(text, state)
    if old and BLOCK.search(old):
        return BLOCK.sub(lambda _: block, old, count=1)
    return block + "\n"


def state_of(body: str | None) -> dict:
    m = STATE.search(body or "")
    try:
        return json.loads(m.group(1)) if m else {}
    except ValueError:
        return {}


def with_state(body: str, **changes) -> str:
    """The same body with some state fields changed, the visible text untouched."""
    state = {**state_of(body), **changes}
    data = json.dumps(state, sort_keys=True).replace(">", "\\u003e")
    if STATE.search(body):
        return STATE.sub(lambda _: f"<!-- qlp:state {data} -->", body, count=1)
    return body.rstrip("\n") + f"\n\n<!-- qlp:state {data} -->\n"

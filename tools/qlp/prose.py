"""Lint for text the bot publishes: PR bodies, commit messages, comments and AI summary lines."""

from __future__ import annotations

import re

DASH = re.compile("[—–]")
EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿⭐✅]")
CURLY = re.compile("[“”‘’]")
CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)
WORDS = [
    "delve", "crucial", "pivotal", "seamless", "seamlessly", "leverage", "showcase", "underscore", "tapestry", "testament",
    "vibrant", "streamline", "furthermore", "moreover", "additionally", "game-changer", "robust solution",
    "it's worth noting", "it is worth noting", "it is important to note", "in conclusion", "i hope this helps",
    "let me know", "certainly", "great question", "as an ai",
]
WORD_RE = re.compile(r"\b(" + "|".join(re.escape(w) for w in WORDS) + r")\b", re.I)


def lint(text: str) -> list[str]:
    """Return one message per problem, with the line number. Code spans and blocks are ignored."""
    problems = []
    clean = CODE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    for n, line in enumerate(clean.splitlines(), 1):
        if line.lstrip().startswith(("|", "<", "http")):
            prose = re.sub(r"<[^>]+>", "", line) if line.lstrip().startswith("<") else ""
        else:
            prose = line
        if DASH.search(line):
            problems.append(f"line {n}: em or en dash, use a comma or a period")
        if prose and ";" in re.sub(r"&\w+;", "", prose):
            problems.append(f"line {n}: semicolon in prose, split the sentence or use a comma")
        if EMOJI.search(line):
            problems.append(f"line {n}: emoji")
        if CURLY.search(line):
            problems.append(f"line {n}: curly quotes, use straight quotes")
        for m in WORD_RE.finditer(prose):
            problems.append(f"line {n}: chatbot wording {m.group(0)!r}")
    return problems

"""Terminal tables (rich) mirrored to the GitHub Actions job summary as markdown."""

from __future__ import annotations

import os

from rich.table import Table

from .log import console

STATUS_STYLE = {"ok": "green", "identical": "green", "fail": "bold red", "differs": "bold red", "warn": "yellow",
                "challenge": "bold red", "blocked": "bold red", "error": "red", "skipped": "dim",
                "take": "bold green", "skip": "dim", "maybe": "yellow", "picked": "bold green", "conflict": "red", "waits": "dim", "build_failed": "red", "order_failed": "red", "unstable": "red",
                "pending": "yellow", "high": "red", "medium": "yellow", "low": "green"}


class Report:
    def __init__(self, title: str, columns: list[str], right: tuple[str, ...] = ()):
        self.title = title
        self.columns = columns
        self.right = set(right)
        self.rows: list[list[str]] = []
        self.notes: list[str] = []

    def add(self, *cells: object) -> None:
        self.rows.append([str(c) for c in cells])

    def note(self, text: str) -> None:
        self.notes.append(text)

    def _styled(self, cell: str) -> str:
        style = STATUS_STYLE.get(cell.lower())
        return f"[{style}]{cell}[/]" if style else cell

    def print(self) -> None:
        console.print(f"\n[bold]{self.title}[/]")
        table = Table(header_style="bold cyan")
        for col in self.columns:
            table.add_column(col, justify="right" if col in self.right else "left", no_wrap=True)
        for row in self.rows:
            table.add_row(*(self._styled(c) for c in row))
        console.print(table)
        for n in self.notes:
            console.print(f"[dim]{n}[/]")
        self._summary()

    def _summary(self) -> None:
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if not path:
            return
        align = ["--:" if c in self.right else ":--" for c in self.columns]
        lines = [f"### {self.title}", "", "| " + " | ".join(self.columns) + " |", "|" + "|".join(align) + "|"]
        lines += ["| " + " | ".join(c.replace("|", "\\|") for c in row) + " |" for row in self.rows]
        lines += [""] + [f"> {n}" for n in self.notes] + [""]
        with open(path, "a") as f:
            f.write("\n".join(lines) + "\n")

"""Run independent AI calls a few at a time. One job per commit, so a runaway reply only costs that commit."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from . import harness


def run_all(jobs: list, fn, workers: int, stop: threading.Event | None = None) -> list:
    """fn(job) for every job, at most `workers` at once, results in job order. Jobs not started once the AI deferred
    in this run, or once the caller sets stop, stay None."""

    results: list = [None] * len(jobs)

    def one(i: int) -> None:
        if harness.DEFERRED or (stop is not None and stop.is_set()):
            return
        results[i] = fn(jobs[i])

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        list(ex.map(one, range(len(jobs))))
    return results

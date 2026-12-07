"""Run independent AI calls a few at a time. One job per commit, so a runaway reply only costs that commit."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

STOP = "stop"


def run_all(jobs: list, fn, workers: int) -> list:
    """fn(job) for every job, at most `workers` at once, results in job order.
    A job that returns STOP (quota, too many rejections) keeps the jobs not yet started from running."""
    results: list = [None] * len(jobs)
    stop = threading.Event()

    def one(i: int) -> None:
        if stop.is_set():
            return
        results[i] = fn(jobs[i])
        if results[i] == STOP:
            stop.set()

    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        list(ex.map(one, range(len(jobs))))
    return results

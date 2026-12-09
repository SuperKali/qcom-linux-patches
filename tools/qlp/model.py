"""The status a candidate commit ends a run with, shared by the tracker, the status issue and the pull requests."""

from __future__ import annotations

from enum import StrEnum

SCHEMA = 2  # version of the track.json that qlp track writes and qlp pr reads


class Status(StrEnum):
    CARRIED = "carried"            # our series has it already
    IGNORED = "ignored"            # a maintainer decision or a family rule leaves it out
    SKIPPED = "skipped"            # does not concern our boards
    ASSESS = "assess"              # the filters could not decide, the AI has not answered yet
    PICKED = "picked"              # proposed in a pull request
    MAYBE = "maybe"                # needs a maintainer to decide
    PENDING = "pending"            # waits for the AI or the per-run limit
    CONFLICT = "conflict"          # does not cherry-pick onto our series
    WAITS = "waits"                # an earlier conflicting commit touches the same files
    BUILD_FAILED = "build_failed"  # applies but does not build, or kernel.config drops what it needs
    ORDER_FAILED = "order_failed"  # does not apply in the order Armbian applies the patches
    UNSTABLE = "unstable"          # the build and review rounds never settled


CONFLICTS = frozenset({Status.CONFLICT, Status.WAITS, Status.BUILD_FAILED, Status.ORDER_FAILED, Status.UNSTABLE})
NEEDS_CALL = CONFLICTS | {Status.MAYBE}  # listed in the status issue for a maintainer

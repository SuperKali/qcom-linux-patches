# Access to upstream sources

The tracker reads kernel trees and mailing lists only through channels meant for automated use: git over HTTPS, the lore git mirrors and manifest, b4 and public APIs. Every probe uses the standard client with its default user agent. A channel that answers with a bot challenge is treated as unavailable, and the tracker falls back to the next one instead of trying to get past it.

Last probe: 2026-12-07 14:03 UTC, from a GitHub-hosted runner.

| Area | Channel | Method | Result | Detail | Seconds |
|:--|:--|:--|:--|:--|--:|
| mainline | GitHub torvalds/linux | git ls-remote | ok | 292ac9b693fa | 0.2 |
| mainline | git.kernel.org torvalds | git ls-remote | ok | 292ac9b693fa | 0.3 |
| stable | GitHub gregkh/linux | git ls-remote | ok | 5c9866169944 | 0.2 |
| stable | git.kernel.org stable | git ls-remote | ok | 5c9866169944 | 0.2 |
| next | git.kernel.org linux-next | git ls-remote | ok | 29beb21c21ad | 0.1 |
| qcom | git.kernel.org qcom | git ls-remote | ok | 156c05917e09 | 0.1 |
| msm | freedesktop drm/msm | git ls-remote | ok | 5bdd4ddf7565 | 1.2 |
| lore | lore linux-arm-msm epoch 0 | git ls-remote | ok | 568d367765db | 0.3 |
| lore | lore grokmirror manifest | HTTPS GET | blocked | HTTP 403 | 0.1 |
| lore | patchew REST API | HTTPS GET | ok | HTTP 200, application/json | 3.5 |
| lore | b4 mbox | b4 | ok | thread of 20260907143349.317495-1-mani@kernel.org | 0.5 |

Areas with at least one working channel: lore, mainline, msm, next, qcom, stable.
Areas with none: none.

Run `./qlp access-check --out docs/access.md` to refresh this page.

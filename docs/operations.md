# Operations

This page describes what the repository needs to run the bot and its checks.

## Secrets and the App

| Name | Kind | Purpose |
|:--|:--|:--|
| `QLP_APP_CLIENT_ID` | variable | identifies the qlp GitHub App |
| `QLP_APP_PRIVATE_KEY` | secret | signs the App tokens that Track, Armbian import and the access check use to push bot branches and open pull requests |
| `QLP_AI_API_KEY` | secret | authenticates Track and the AI probe with the model provider configured in `ai.yaml` |

The App needs write access to contents and pull requests on this repository and nothing else. `.github/actions/bot-token` mints its token in the last steps of a job, after every step that runs kernel code or the AI, so no third-party code ever has access to it. The status issues use the job's `GITHUB_TOKEN`, so the App does not need the issues permission.

## Schedules

| Workflow | When (UTC) | What it does |
|:--|:--|:--|
| Track | daily 23:17 | one job per family and branch, the U-Boot check and the cache cleanup |
| Armbian import | daily 22:37 | opens or updates the `armbian-import` pull request |
| Access check | Monday 05:41 | refreshes [access.md](access.md) |
| Health | Wednesday 06:29 | re-enables the scheduled workflows, which GitHub disables after 60 days without repository activity |
| AI probe | manual | checks the provider's reasoning, tool and MCP support |

The main Track step has a 300 minute timeout, 30 minutes below the job limit, so a run that takes too long still saves its cache, uploads its log and updates its status issue.

## Branch protection

Changes reach `main` only through pull requests with one approval. A new push dismisses earlier approvals, the Verify `Result` check must pass and the history must stay linear. Administrators can bypass these rules.

## Caches and logs

Each family and branch has its own actions cache with the kernel and mainline object stores, ccache and the AI answers, so a Track run continues from where the previous one stopped. The cleanup job keeps only the newest entry of each. If an entry is deleted, the next run is slower because it fetches the trees again and repeats the AI calls.

Kernel builds run as the `qlpbuild` user, which has no sudo access and none of the tokens. Each job uploads its full log to the paste server and links it from the job summary and the status issue. The AI calls of a Track job are kept for 14 days in the `ai-calls-<family>-<target>` artifact.

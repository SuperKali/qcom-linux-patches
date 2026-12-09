# AI assistance

The AI helps where plain git gets stuck. It never decides on its own what gets merged: every answer goes through deterministic checks first, and then through the review of the family owners.

| Task | When it runs | What it returns |
|:--|:--|:--|
| T3 Base bump | one of our patches stops applying on a newer kernel | the refreshed patch, or "obsolete" |
| T4 PR text | every new pull request | title, description, board test and risk |
| T6 Relevance | every new commit that touches code we build or our device tree | take, skip or maybe, with the hardware it affects, kind, risk and dependencies |
| T7 Review | backports that applied and built, and our patches a bump refreshed or rebased | ok, concern or block per patch, notes and a board test |
| T8 Copy check | a followed file (ROCKNIX patch, overlay) differs from its upstream | why our copy differs and whether to keep it |

Every answer also lists the problems it found, how to fix each one, and the tests worth running on the board. Those end up in the pull request.

## How a commit is picked

Relevance is decided in two steps. First, without any AI, each changed file is traced through the kernel Makefiles to the Kconfig symbol that builds it and checked against our full config, device tree files are checked against our board's include chain, and `Fixes:` tags are matched against the patches we carry. Commits that only touch code we do not build, or device trees of other boards, are skipped right there. Every other commit goes to T6 with that evidence, its message and an excerpt of the diff. Only the ones it takes are backported, then the touched objects and board DTBs are built with our config, and T7 reviews what built. A patch that fails the build or that the review blocks is taken out and the rest is rebuilt.

A bump gets T7 too. Each of our patches it rebased, and each refreshed one whose files the release changed, is reviewed with the release diff of those files next to it, since a rebase can apply cleanly and still miss what the release changed around it. At most `bump_review_max` (20) per bump, and a flagged one marks the pull request `needs-human`.

## Checks on every answer

The checks that run after every resolution, without the API key:

- the reply must match the JSON schema and answer every conflict hunk, and only those
- no conflict markers left, no file outside the conflicted ones, no path that escapes the tree
- every written line must come from one side of the conflict or from the upstream patch, and the rest is listed in the PR (more than three such lines rejects the answer)
- the result must be close in size and content to what the upstream commit changes

After that, the series must still apply with GNU `patch` and the touched code must compile.

A resolved conflict keeps the original author and gets a `[SuperKali: resolved context conflict in <file>]` note, the way stable backports do.

## Board profiles

The AI also gets a short hardware profile of every board in the family. One part is curated by hand in `families/<soc>/boards/<board>.yaml` from schematics, vendor docs and wikis, with a source link on every component. The schematics themselves stay out of the repo. The other part is read from the compiled board device tree: the external chips and SoC blocks that are enabled. With both, the AI can tell whether a bridge, PHY, codec or sensor touched by a commit is really on the board.

## Providers

Any endpoint that speaks the Anthropic Messages API or the OpenAI Chat Completions API works. Switching is a change in `ai.yaml`, or in the `QLP_AI_*` variables in CI.

| Provider | `api` | `base_url` |
|:--|:--|:--|
| Anthropic Claude | `anthropic` | `https://api.anthropic.com` |
| Z.ai GLM | `anthropic` | `https://api.z.ai/api/anthropic` |
| OpenAI | `openai` | `https://api.openai.com/v1` |
| Anything compatible | `openai` | the endpoint root, `/v1` included |

The key is read from the variable named in `api_key_env` and is never written to a file.

## Token use

- The model sees each conflict with about 40 lines of context, not the whole file, and sends back only the replacement for each hunk. If that is not enough it says so and gets one retry with 200 lines.
- The rules, the conflict format and the schema form a fixed prefix of about 1,500 tokens that providers can cache. The data comes after it.
- The upstream patch is trimmed to the conflicted files, without diffstat or index lines.
- Answers are kept by content: an assessment by commit and the curated board profile, a review by the lines the patch adds and removes. A bump to a new kernel tag, or a patch that only moved in its file, does not ask the same question again. Answers no run has read for `memo_days` (60) are dropped.
- Each task picks its own model and reasoning effort in `ai.yaml`. Assessment runs at `low`, and only the commits it leaves unclear are asked again at `high`. Review runs at `high` and only `block` verdicts are looked at again at `max`, one per call. A `concern` names code the model could not see, and more reasoning does not change that.
- Review sends the whole function around each change when the patch is short enough, plus the bodies of the functions it calls that live near the changed files.
- With `review_tools` on, the review can also grep and read our tree with the batch applied, search the vendor branch and search mainline before it answers. With `web_tools` on it can also search the web and read pages through the Z.ai MCP servers, a few times per run because those calls have their own monthly quota. It never reads kernel.org pages that way. Each lookup is one more call, and `max_tool_turns` caps them per patch.
- Runs stop asking after `run_hours`, so the nightly job leaves the morning quota alone.
- Conflict resolution runs at `max`. The output limit counts the reasoning too. Review and the second assessment pass send one commit per call, and the families run side by side, so a reply that runs out of tokens only costs that commit. A review cut at the limit is asked again at `low`, marked as a quick look, and the full review is tried again after `retry_days` (7).
- `./qlp ai-probe` (or the AI probe workflow) sends one fixed batch with several settings and prints tokens, time and decisions, so a change of provider or model can be measured before it is trusted.
- Each task type has its own output limit. A run stops asking at `max_calls_per_run`, or at its share of `max_calls_per_window` when the family jobs run side by side: the window, 5 hours like the Z.ai quota, is split evenly between them. When a provider rate-limits or a budget runs out, that task and every later AI task of the run wait for the next run, and answers already in the memo are still used.

`./qlp ai` prints the current settings and the size of each prompt.

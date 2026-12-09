<div align="center">

# qcom-linux-patches

Linux kernel patches, device tree overlays and kernel configs<br>
for the Qualcomm boards I maintain in [Armbian](https://github.com/armbian/build).

[![Verify](https://github.com/SuperKali/qcom-linux-patches/actions/workflows/verify.yml/badge.svg)](https://github.com/SuperKali/qcom-linux-patches/actions/workflows/verify.yml)
[![License: GPL-2.0](https://img.shields.io/badge/license-GPL--2.0-blue.svg)](LICENSE)

</div>

## Boards

<!-- boards:start -->
| SoC | Boards | Branch | Base | Patches | Overlays |
|:--|:--|:--|:--|--:|--:|
| **qcs6490** | Radxa Dragon Q6A | edge | `v7.3.1` | 120 | 37 |
|  |  | vendor | `linux-7.0.11` (radxa/kernel) | 5 | 37 |
| **qrb2210** | Arduino UNO Q | edge | `v7.3.1` | 49 | - |
|  |  | u-boot | `qcom-mainline` (arduino/u-boot) | 2 | - |
| **sc8280xp** | Radxa Dragon Q8B<br>Lenovo ThinkPad X13s | edge | `linux-7.3.y` | 97 | 22 |
|  |  | vendor | `linux-7.0.11` (radxa/kernel) | 2 | 22 |
| **sm8750** | AYN Odin 3<br>Lenovo Y700 Gen4 | edge | `v7.3.7` | 111 | - |

<sub>Imported from armbian/build `05cb2c327a4f`. Run `./qlp docs` to refresh this table.</sub>
<!-- boards:end -->

## How it works

![qcom-linux-patches pipeline](docs/images/pipeline.png)

Every file here is a 1:1 copy of what armbian/build ships, so a series moves between the two repos without any conversion. `qlp check` compares the two on every push.

Every night the tracker follows the trees these patches come from: Radxa and Arduino kernel branches, the ROCKNIX patch folder and device trees, and the Radxa overlays. Every new commit is checked against our kernel config and board device tree, assessed by the AI for what our boards actually need, cherry-picked onto our series, built, reviewed, and applied once more in the order Armbian uses. What survives becomes pull requests here, one per upstream series or topic, and nothing is merged without a review from the family owners. Changes reach armbian/build when an owner copies them over with `qlp export` and opens the Armbian pull request.

Each run also looks around the series:

- Mainline commits with a `Fixes:` tag for one of our patches are proposed first. A mainline revert of one of our patches is reported as a drop.
- The series is applied on the newest stable release of its branch, which lists the patches a bump would drop and the ones it would break. The vendor branches get the same check.
- New stable releases, a new mainline major, vendor branches of a newer major and the kernel ROCKNIX builds on are reported, since `family.yaml` follows fixed patterns.
- Patches already in mainline are listed, as they go away with the next major.

Changes made directly in armbian/build come back every night as one `armbian-import` pull request. A 3-way merge against the commit of the last import takes what Armbian changed and keeps what changed here first.

### Pull requests

Each pull request carries one mailing list series, one vendor series (consecutive commits posted together), one mainline fix, or the file syncs of a run. Every one applies on main by itself, so it can be merged or closed without the others: a group that needs another one is merged into it. The title is the kernel subject of the patch, or a cover letter style subject for a set, and the description says why our boards need it, what changes and how to test it on the board. The AI writes it from the commits, and a plain text from the assessment replaces it when the AI is not available or the text fails the style checks.

At most 10 are open per family and branch, fixes first. The others wait in the status issue. A pull request that has nothing left to propose is closed by the bot with the `superseded` label. CodeRabbit reviews each one as a second opinion next to the AI review.

### Status issues and commands

Every run updates a `Status: <family>/<branch>` issue with its problems, the items that need a call and the notes above. It mentions the owner only when something new shows up, and closes itself when a run comes back clean, so an open status issue is the only thing to watch.

On a bot pull request, a comment from the owner or a collaborator steers the next run:

| Comment | Effect |
|:--|:--|
| `/skip <sha or file> [reason]` | never propose it again |
| `/take <sha or file> [reason]` | propose it even if the AI was unsure or said skip |

Closing a bot pull request without merging it skips every patch in it, when one of the family owners closes it. All of these end up in `decisions/<family>/<target>.yaml`, recorded by a `housekeeping` pull request of their own.

People can push to any bot pull request. The bot never pushes over a branch that has a commit from a person, and it rewrites only its own block of the description. [CONTRIBUTING.md](CONTRIBUTING.md) has the details.

When a newer release of the stable series is out, a `bump` pull request moves the target there. It drops the patches the release already carries, refreshes the ones that apply with fuzz and rebases the rest, with git first and the AI when git conflicts. A patch that still fails keeps it a draft. To finish one, push the fixed patch to the pull request branch, and the bot leaves the branch to you from then on. Merging it records the new base in `families/<family>/base.yaml`, and `qlp export` reminds you to set the same `KERNELBRANCH` in the Armbian family conf.

A target that follows the stable branch (`branch:linux-7.3.y`, the Armbian default) gets the same pull request as a refresh when a new release breaks a patch or makes it apply with fuzz. Until it is merged the bot works on the last release where the whole series applies. `KERNELBRANCH` stays as it is.

## AI assistance

The AI helps where plain git gets stuck. It never decides on its own what gets merged: every answer goes through deterministic checks first, and then through my review.

| Task | When it runs | What it returns |
|:--|:--|:--|
| T3 Base bump | one of our patches stops applying on a newer kernel | the refreshed patch, or "obsolete" |
| T4 PR text | every new pull request | title, description, board test and risk |
| T6 Relevance | every new commit that touches code we build or our device tree | take, skip or maybe, with the hardware it affects, kind, risk and dependencies |
| T7 Review | backports that applied and built | ok, concern or block per patch, notes and a board test |
| T8 Copy check | a followed file (ROCKNIX patch, overlay) differs from its upstream | why our copy differs and whether to keep it |

Every answer also lists the problems it found, how to fix each one, and the tests worth running on the board. Those end up in the pull request.

Relevance is decided in two steps. First, without any AI, each changed file is traced through the kernel Makefiles to the Kconfig symbol that builds it and checked against our full config, device tree files are checked against our board's include chain, and `Fixes:` tags are matched against the patches we carry. Commits that only touch code we do not build, or device trees of other boards, are skipped right there. Every other commit goes to T6 with that evidence, its message and an excerpt of the diff. Only the ones it takes are backported, then the touched objects and board DTBs are built with our config, and T7 reviews what built. A patch that fails the build or that the review blocks is taken out and the rest is rebuilt.

The checks that run after every resolution, without the API key:

- the reply must match the JSON schema and answer every conflict hunk, and only those
- no conflict markers left, no file outside the conflicted ones, no path that escapes the tree
- every written line must come from one side of the conflict or from the upstream patch, and the rest is listed in the PR (more than three such lines rejects the answer)
- the result must be close in size and content to what the upstream commit changes

After that, the series must still apply with GNU `patch` and the touched code must compile.

A resolved conflict keeps the original author and gets a `[SuperKali: resolved context conflict in <file>]` note, the way stable backports do.

### Board profiles

The AI also gets a short hardware profile of every board in the family. One part is curated by hand in `families/<soc>/boards/<board>.yaml` from schematics, vendor docs and wikis, with a source link on every component. The schematics themselves stay out of the repo. The other part is read from the compiled board device tree: the external chips and SoC blocks that are enabled. With both, the AI can tell whether a bridge, PHY, codec or sensor touched by a commit is really on the board.

### Providers

Any endpoint that speaks the Anthropic Messages API or the OpenAI Chat Completions API works. Switching is a change in `ai.yaml`, or in the `QLP_AI_*` variables in CI.

| Provider | `api` | `base_url` |
|:--|:--|:--|
| Anthropic Claude | `anthropic` | `https://api.anthropic.com` |
| Z.ai GLM | `anthropic` | `https://api.z.ai/api/anthropic` |
| OpenAI | `openai` | `https://api.openai.com/v1` |
| Anything compatible | `openai` | the endpoint root, `/v1` included |

The key is read from the variable named in `api_key_env` and is never written to a file.

### Token use

- The model sees each conflict with about 40 lines of context, not the whole file, and sends back only the replacement for each hunk. If that is not enough it says so and gets one retry with 200 lines.
- The rules, the conflict format and the schema form a fixed prefix of about 1,500 tokens that providers can cache. The data comes after it.
- The upstream patch is trimmed to the conflicted files, without diffstat or index lines.
- Answers are kept by content: an assessment by commit and the curated board profile, a review by the lines the patch adds and removes. A bump to a new kernel tag, or a patch that only moved in its file, does not ask the same question again. Answers no run has read for 60 days are dropped.
- Each task picks its own model and reasoning effort in `ai.yaml`. Assessment runs at `low`, and only the commits it leaves unclear are asked again at `high`. Review runs at `high` and only `block` verdicts are looked at again at `max`, one per call. A `concern` names code the model could not see, and more reasoning does not change that. Review sends the whole function around each change when the patch is short enough, plus the bodies of the functions it calls that live near the changed files. With `review_tools` on, the review can also grep and read our tree with the batch applied, search the vendor branch and search mainline before it answers. With `web_tools` on it can also search the web and read pages through the Z.ai MCP servers, a few times per run because those calls have their own monthly quota. It never reads kernel.org pages that way. Each lookup is one more call, and `max_tool_turns` caps them per patch. Runs stop asking after `run_hours`, so the nightly job leaves the morning quota alone. Conflict resolution runs at `max`. The output limit counts the reasoning too. Review and the second assessment pass send one commit per call, and the families run side by side, so a reply that runs out of tokens only costs that commit. A review cut at the limit is asked again at `low` and marked as a quick look.
- `./qlp ai-probe` (or the AI probe workflow) sends one fixed batch with several settings and prints tokens, time and decisions, so a change of provider or model can be measured before it is trusted.
- Each task type has its own output limit, and runs stop at `max_calls_per_run` and at `max_calls_per_window` calls in the last `window_hours` hours, 5 like the Z.ai quota. When a provider rate-limits, the task waits for the next run.

`./qlp ai` prints the current settings and the size of each prompt.

## Pull request labels

| Group | Labels |
|:--|:--|
| Kind | `backport`, `bump`, `overlay`, `fixes`, `drop`, `armbian-import`, `upstream-status` |
| Where | `family: <soc>`, `target: edge`, `target: vendor`, `target: u-boot` |
| Source | `source: radxa`, `source: arduino`, `source: rocknix`, `source: overlays`, `source: stable`, `source: mainline`, `source: lore` |
| Review | `needs-human`, `ai-resolved`, `ai-picked`, `deferred` |
| Risk | `risk: high`, `risk: medium`, `risk: low` |

Every bot PR also gets `bot`. `./qlp labels --repo SuperKali/qcom-linux-patches` creates or updates them all with their colors and descriptions.

## Layout

```text
families/
└── <family>/
    ├── family.yaml           boards, Armbian branches and upstream sources
    ├── boards/<board>.yaml   hardware profile with sources, for the AI
    ├── armbian.lock.yaml     generated: armbian/build commit, KERNELBRANCH, patch dir, config
    ├── sources.lock.yaml     upstream versions of the followed device trees and overlays
    ├── targets/
    │   └── <branch>/
    │       ├── archive/      = patch/kernel/archive/<dir>/  (patches, overlay/, dt/)
    │       └── kernel.config = config/kernel/linux-<family>-<branch>.config
    └── u-boot/archive/       = patch/u-boot/<dir>/  (only where U-Boot is patched)
decisions/<family>/<target>.yaml  /skip and /take rules, written from PR comments and closed pull requests
tools/qlp/                    the qlp command line
tools/qlp/ai/                 prompts, response schemas, checks and provider calls
ai.yaml                       AI provider, model and limits
tests/                        unit and round-trip tests
```

Don't edit `armbian.lock.yaml` by hand. `qlp import` writes it.

## Usage

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

| Command | What it does |
|:--|:--|
| `./qlp import --armbian <clone>` | Copy every family from armbian/build (`upstream/main` by default) |
| `./qlp check --armbian <clone>` | Fail if anything differs from armbian/build, byte for byte |
| `./qlp export --dest <checkout>` | Write the files back into an armbian/build checkout |
| `./qlp reconcile --armbian <clone>` | Show what changed in armbian/build since the last import, `--write` to take it |
| `./qlp apply-check` | Apply each series on its base with GNU `patch -N`, as Armbian does |
| `./qlp edit <family>/<target>` | Kernel tree with the series as git commits, to change patches with git |
| `./qlp save <family>/<target>` | Write the commits of the edit tree back to the patch files |
| `./qlp build <family>/<target>` | Build Image, modules and device trees with the target's kernel.config |
| `./qlp docs` | Refresh the board table in this README and `.github/CODEOWNERS` |
| `./qlp ai` | Show the AI settings and prompt sizes |
| `./qlp labels` | Show the PR labels, `--repo` to sync them |
| `./qlp lint-prose <file>` | Check text for em dashes, semicolons, emoji and chatbot wording |
| `./qlp access-check` | Probe the git, lore and API channels the tracker reads from ([last result](docs/access.md)) |

The repo commands take `--family <name>` (repeatable) to work on one family only.

`apply-check` fetches the kernel bases from GitHub mirrors (gregkh/linux, radxa/kernel) and only applies the family series. The UNO Q U-Boot patches are applied the same way on the arduino/u-boot branch tip, in Verify and every night, because Armbian builds that branch unpinned. Armbian also applies a few extra driver patches first, so a full Armbian build is still the real test.

Run the tests with:

```sh
QLP_ARMBIAN=<armbian/build clone> .venv/bin/python -m pytest -q tests
```

## License

[GPL-2.0](LICENSE), same as the kernel. Every patch keeps its original author and Signed-off-by.

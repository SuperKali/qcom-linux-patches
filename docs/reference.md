# Reference

## Commands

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
| `./qlp build <family>/<target>` | Build Image, modules and device trees with the target's kernel.config, or with `--changed <base>` only the files a change touches |
| `./qlp docs` | Refresh the board table in this README and `.github/CODEOWNERS` |
| `./qlp ai` | Show the AI settings and prompt sizes |
| `./qlp labels` | Show the PR labels, `--repo` to sync them |
| `./qlp lint-prose <file>` | Check text for em dashes, semicolons, emoji and chatbot wording |
| `./qlp access-check` | Probe the git, lore and API channels the tracker reads from ([last result](access.md)) |

The repo commands take `--family <name>` (repeatable) to work on one family only.

`apply-check` fetches the kernel bases from GitHub mirrors (gregkh/linux, radxa/kernel) and only applies the family series. The UNO Q U-Boot patches are applied the same way on the arduino/u-boot branch tip, in Verify and every night, because Armbian builds that branch unpinned. Armbian also applies a few extra driver patches first, so a full Armbian build is still the real test.

Run the tests with:

```sh
QLP_ARMBIAN=<armbian/build clone> .venv/bin/python -m pytest -q tests
```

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

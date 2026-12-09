# Contributing

This repository holds the kernel patches, device tree overlays and kernel configs that Armbian uses for the Qualcomm boards listed in the README. A bot proposes most changes as pull requests. People review them, change them and open their own.

## Working on a bot pull request

You can push commits to the branch of any bot pull request. Once a branch has a commit from a person, the bot stops pushing to it. When the bot has a newer version, it says so in a comment and leaves the choice to you: rebase on main and take what you need, or close the pull request and the next run opens a fresh one.

The bot owns only the block of the description between its markers. Text you write above or below it stays. A title or draft state you change stays too, and the bot only removes labels it added itself.

Comments steer the next run. They count when they come from an owner, a member or a collaborator of this repository.

| Comment | Effect |
|:--|:--|
| `/skip <sha or file> [reason]` | never propose it again |
| `/take <sha or file> [reason]` | propose it even if the AI was unsure or said skip |

Closing a bot pull request without merging it skips every patch in it, but only when one of the family owners closes it. The decisions end up in `decisions/<family>/<target>.yaml` through a housekeeping pull request.

## Your own changes

Branch from `main`. The kernel config of a target is `families/<family>/targets/<target>/kernel.config`, its patches and overlays live in `archive/` next to it.

To change patches, work on them as git commits in a kernel tree:

```
./qlp edit qcs6490/edge     # kernel tree in .cache/work/edit-qcs6490-edge, one commit per patch
cd .cache/work/edit-qcs6490-edge
git rebase -i ...           # reword, fix, drop or add commits with plain git
cd -
./qlp save qcs6490/edge     # writes the commits back to archive/
./qlp build qcs6490/edge    # Image, modules and device trees with kernel.config
```

`qlp save` exports changed commits in the Armbian patch format, gives new commits a file name in the family's own number range and removes the files of dropped commits. Patch files that hold several patches, and the `dt/` and `overlay/` folders, are edited in `archive/` directly. `qlp build` needs `aarch64-linux-gnu-gcc`, or clang with lld.

Keep the original `From:` and `Signed-off-by:` lines of a patch and add your own `Signed-off-by:` when you change it. Run `./qlp apply-check --family <family> --target <target>` before you push, Verify runs the same check. In the pull request, say where a patch comes from: an upstream commit, a mailing list link or a vendor tree.

When a pull request changes the patches or the kernel config of a target, Verify applies the series and compiles the files those patches touch that the target's config builds, plus the board device trees when they change. `./qlp build <family>/<target> --changed origin/main` runs the same check locally.

Changes reach armbian/build when an owner copies them over with `./qlp export` and opens the Armbian pull request.

## Owners

Each family lists its owners in `owners:` in `family.yaml`. They review its pull requests, the status issue mentions them, and `.github/CODEOWNERS` is generated from that list by `./qlp docs`. To help with a family, open a pull request that adds your GitHub login there.

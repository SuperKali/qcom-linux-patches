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

1. Branch from `main` and edit the files under `families/<family>/targets/<target>/`: patches and overlays in `archive/`, the kernel config in `kernel.config`.
2. Keep the Armbian patch format: a `git format-patch` file with the original `From:` and `Signed-off-by:` lines, plus your own `Signed-off-by:` when you change it.
3. Run `./qlp apply-check --family <family> --target <target>` before you push. Verify runs the same check on the pull request.
4. Open a pull request and say where the patch comes from: an upstream commit, a mailing list link or a vendor tree.

Changes reach armbian/build when an owner copies them over with `./qlp export` and opens the Armbian pull request.

## Owners

Each family lists its owners in `owners:` in `family.yaml`. They review its pull requests, the status issue mentions them, and `.github/CODEOWNERS` is generated from that list by `./qlp docs`. To help with a family, open a pull request that adds your GitHub login there.

# How the tracker works

Every night the tracker runs once per family and branch. It follows the trees these patches come from: Radxa and Arduino kernel branches, the ROCKNIX patch folder and device trees, and the Radxa overlays. Every new commit is checked against our kernel config and board device tree, assessed by the AI for what our boards actually need, cherry-picked onto our series, built, reviewed, and applied once more in the order Armbian uses. What survives becomes pull requests here, one per upstream series or topic, and nothing is merged without a review from the family owners. Changes reach armbian/build when an owner copies them over with `qlp export` and opens the Armbian pull request.

## Around the series


- Mainline commits with a `Fixes:` tag for one of our patches are proposed first. A mainline revert of one of our patches is reported as a drop.
- The series is applied on the newest stable release of its branch, which lists the patches a bump would drop and the ones it would break. The vendor branches get the same check.
- New stable releases, a new mainline major, vendor branches of a newer major and the kernel ROCKNIX builds on are reported, since `family.yaml` follows fixed patterns.
- Patches already in mainline are listed, as they go away with the next major.

## Changes made in armbian/build

Changes made directly in armbian/build come back every night as one `armbian-import` pull request. A 3-way merge against the commit of the last import takes what Armbian changed and keeps what changed here first.

## Pull requests

Each pull request carries one mailing list series, one vendor series (consecutive commits posted together), one mainline fix, or the file syncs of a run. Every one applies on main by itself, so it can be merged or closed without the others: a group that needs another one is merged into it. The title is the kernel subject of the patch, or a cover letter style subject for a set, and the description says why our boards need it, what changes and how to test it on the board. The AI writes it from the commits, and a plain text from the assessment replaces it when the AI is not available or the text fails the style checks.

At most 10 are open per family and branch, fixes first. The others wait in the status issue. The bot closes a pull request, with the `superseded` label, only when its patches landed on main, were skipped or are gone upstream. One whose patches are still waiting stays open.

## Status issues and commands

Every run updates a `Status: <family>/<branch>` issue with its problems, the items that need a call and the notes above. It mentions the family owners only when something new shows up, and closes itself when a run comes back clean, so an open status issue is the only thing to watch.

On a bot pull request, a comment from the repository owner, a member or a collaborator steers the next run:

| Comment | Effect |
|:--|:--|
| `/skip <sha or file> [reason]` | never propose it again |
| `/take <sha or file> [reason]` | propose it even if the AI was unsure or said skip |

Closing a bot pull request without merging it skips every patch in it, when one of the family owners closes it. All of these end up in `decisions/<family>/<target>.yaml`, recorded by a `housekeeping` pull request of their own.

People can push to any bot pull request. The bot never pushes over a branch that has a commit from a person, and it rewrites only its own block of the description. [CONTRIBUTING.md](../CONTRIBUTING.md) has the details.

## Kernel bumps

When a newer release of the stable series is out, a `bump` pull request moves the target there. It drops the patches the release already carries, refreshes the ones that apply with fuzz and rebases the rest, with git first and the AI when git conflicts. A patch that still fails keeps it a draft. The pull request also names what the release removed while one of our patches still uses it, such as a firmware name, a compatible or a function. Such a patch applies cleanly and can still break, so it gets `needs-human`. To finish one, push the fixed patch to the pull request branch, and the bot leaves the branch to you from then on. Merging it records the new base in `families/<family>/base.yaml`, and `qlp export` reminds you to set the same `KERNELBRANCH` in the Armbian family conf.

A target that follows the stable branch (`branch:linux-7.3.y`, the Armbian default) gets the same pull request as a refresh when a new release breaks a patch or makes it apply with fuzz. Until it is merged the bot works on the last release where the whole series applies. `KERNELBRANCH` stays as it is.

## Checks on every pull request

Verify applies each series that a pull request touches on its base, the way Armbian does. For a target whose patches or kernel config changed, it then compiles the files those patches touch that the config builds, plus the board device trees when they change. The unit tests and the comparison with armbian/build run when code or patches change.

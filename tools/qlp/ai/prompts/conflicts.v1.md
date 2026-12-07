# Conflict excerpts

- Each conflict comes as one data block named `conflict:<path>#<n>`, with some context lines before and after the markers:

```
<<<<<<< ours
||||||| base
=======
>>>>>>> theirs
```

- You see excerpts, not whole files. If the context is too short to resolve safely, answer `needs_context` and say what is missing in `problems`. The harness retries once with more context.

# How to answer

- One entry in `resolutions` per conflict block, with `path`, `hunk` (the `<n>` from the block name) and `text`.
- `text` replaces the block from the `<<<<<<<` line to the `>>>>>>>` line, both included. Do not repeat the context lines around it. No markers in `text`.
- Keep the style of the context: tabs, braces, line length.
- All blocks or none: `resolutions` lists every block when `status` is `resolved`, and is empty otherwise.

# Status

| status | when |
|:--|:--|
| `resolved` | every block is resolved and the intent is fully applied |
| `needs_prereq` | the change needs code that is missing on our side, listed in `prerequisites` |
| `needs_context` | the excerpts are too short to decide |
| `obsolete` | the target code already does what the change does, so it can be dropped |
| `cannot_resolve` | the intent is unclear, or both sides changed the same logic in incompatible ways |

# Output fields

- `resolutions`: as described above.
- `prerequisites`: upstream commits (sha or subject) or missing symbols. Empty unless `needs_prereq`.
- `notes`: one line per block, saying what you kept and what you applied.
- `semantic_changes`: where the result differs from the incoming change, and why. For `obsolete`, which code already does it. Empty string otherwise.
- `problems`: at most 5 issues worth the maintainer's attention, also when `resolved`. `severity` is `info`, `warning` or `error`, `message` says what is wrong and where, `fix` says how to solve it.
- `test_plan`: at most 4 concrete checks. `kind` is `build`, `boot`, `hardware`, `runtime` or `regression`, and `check` is something the maintainer can run or observe. Include one `build` check of the touched directory.
- `suggestions`: at most 3 follow-ups, such as a prerequisite worth backporting or a thread to watch. Often empty.
- `confidence`: `high` only if every block was mechanical, `low` if you had to interpret intent.

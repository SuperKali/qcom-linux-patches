<div align="center">

# qcom-linux-patches

Linux kernel patches, device tree overlays and kernel configs<br>
for the Qualcomm boards in [Armbian](https://github.com/armbian/build).

[![Verify](https://github.com/SuperKali/qcom-linux-patches/actions/workflows/verify.yml/badge.svg)](https://github.com/SuperKali/qcom-linux-patches/actions/workflows/verify.yml)
[![License: GPL-2.0](https://img.shields.io/badge/license-GPL--2.0-blue.svg)](LICENSE)

</div>

## Boards

<!-- boards:start -->
| SoC | Boards | Branch | Base | Patches | Overlays |
|:--|:--|:--|:--|--:|--:|
| **qcs6490** | Radxa Dragon Q6A | edge | `v7.3.1` | 120 | 37 |
|  |  | vendor | `linux-7.0.11` (radxa/kernel) | 5 | 37 |
| **qrb2210** | Arduino UNO Q | edge | `v7.3.8` | 47 | - |
|  |  | u-boot | `qcom-mainline` (arduino/u-boot) | 2 | - |
| **sc8280xp** | Radxa Dragon Q8B<br>Lenovo ThinkPad X13s | edge | `linux-7.3.y` | 97 | 22 |
|  |  | vendor | `linux-7.0.11` (radxa/kernel) | 2 | 22 |
| **sm8750** | AYN Odin 3<br>Lenovo Y700 Gen4 | edge | `v7.3.7` | 111 | - |

<sub>Imported from armbian/build `05cb2c327a4f`. Run `./qlp docs` to refresh this table.</sub>
<!-- boards:end -->

## What this repository is

Every file here is a byte-for-byte copy of what armbian/build ships for these families: the kernel patches, the overlays, the device tree files and the kernel configs. A series moves between the two repositories without any conversion, and Verify compares the two on every push.

A bot follows the trees these patches come from every night: Radxa and Arduino kernel branches, the ROCKNIX patches and device trees, the Radxa overlays and mainline fixes for patches we carry. It backports what the boards need, builds it, has it reviewed by an AI and opens pull requests here, one per upstream series or topic. The family owners review and merge them. An owner then copies the result to armbian/build with `qlp export`.

![qcom-linux-patches pipeline](docs/images/pipeline.png)

## Working on the patches

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./qlp edit qcs6490/edge      # kernel tree with the series as git commits
./qlp save qcs6490/edge      # write the commits back to the patch files
./qlp build qcs6490/edge --changed origin/main   # compile what the change touches
```

Anyone can push to a bot pull request. The bot stops pushing to a branch once a person has committed to it, and it only rewrites its own block of the description. Comments like `/skip <sha>` and `/take <sha>` steer the next run. [CONTRIBUTING.md](CONTRIBUTING.md) explains how to work on a bot pull request and how to send your own.

| Command | What it does |
|:--|:--|
| `./qlp apply-check` | Apply each series on its base with GNU `patch -N`, as Armbian does |
| `./qlp edit`, `save`, `build` | Change patches as git commits and compile them, see above |
| `./qlp import --armbian <clone>` | Copy every family from armbian/build |
| `./qlp export --dest <checkout>` | Write the files back into an armbian/build checkout |
| `./qlp check --armbian <clone>` | Fail if anything differs from armbian/build |

[docs/reference.md](docs/reference.md) lists every command, the folder layout and the pull request labels.

## Documentation

- [docs/tracker.md](docs/tracker.md): what the nightly run does, the pull requests it opens, status issues and kernel bumps.
- [docs/ai.md](docs/ai.md): where the AI helps, the checks every answer goes through, board profiles, providers and token use.
- [docs/reference.md](docs/reference.md): commands, layout, labels and tests.
- [docs/operations.md](docs/operations.md): secrets, the App, schedules, branch protection and caches.
- [CONTRIBUTING.md](CONTRIBUTING.md): working on bot pull requests and sending your own.

## License

[GPL-2.0](LICENSE), same as the kernel. Every patch keeps its original author and Signed-off-by.

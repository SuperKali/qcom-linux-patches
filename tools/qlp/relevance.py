"""Paths no board of ours builds: other architectures and test-only trees. A commit touching only these is skipped
without asking the AI."""

OTHER_ARCH = ("arch/x86/", "arch/riscv/", "arch/powerpc/", "arch/mips/", "arch/loongarch/", "arch/s390/", "arch/sparc/",
              "arch/arm/", "arch/m68k/", "arch/parisc/", "arch/sh/", "arch/um/", "arch/xtensa/", "arch/alpha/", "arch/arc/",
              "arch/csky/", "arch/hexagon/", "arch/microblaze/", "arch/nios2/", "arch/openrisc/")
NOISE = ("tools/testing/", "Documentation/translations/", "samples/", "LICENSES/")

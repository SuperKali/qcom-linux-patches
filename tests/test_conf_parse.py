from qlp.armbian import parse_family_conf

CONF = '''
declare -g LINUXFAMILY="fam"
declare -g BOOTPATCHDIR="${BOOTPATCHDIR:-"u-boot-fam"}"

function helper() {
	case "${BRANCH}" in
		edge) KERNELBRANCH="tag:wrong" ;;
	esac
}

case $BRANCH in
	vendor)
		declare -g KERNEL_MAJOR_MINOR="7.0" # comment
		declare -g KERNELSOURCE='https://example.com/kernel.git'
		declare -g KERNELBRANCH='branch:linux-7.0.11'
		declare -g KERNELPATCHDIR='archive/fam-vendor'
		;;
	edge | current)
		declare -g KERNEL_MAJOR_MINOR="7.3"
		declare -g -i KERNEL_GIT_CACHE_TTL=120
		declare -g KERNELBRANCH="tag:v7.3.1"
		LINUXCONFIG="linux-${LINUXFAMILY}-${BRANCH}"
		;;
esac
'''


def test_branches_and_defaults():
    c = parse_family_conf(CONF)
    assert c.linuxfamily == "fam"
    v = c.resolve("vendor")
    assert v["KERNELBRANCH"] == "branch:linux-7.0.11"
    assert v["KERNELPATCHDIR"] == "archive/fam-vendor"
    assert v["LINUXCONFIG"] == "linux-fam-vendor"
    e = c.resolve("edge")
    assert e["KERNELBRANCH"] == "tag:v7.3.1"
    assert e["KERNELPATCHDIR"] == "archive/fam-7.3"
    assert e["LINUXCONFIG"] == "linux-fam-edge"
    assert "KERNELSOURCE" not in e


def test_default_expression_and_function_ignored():
    c = parse_family_conf(CONF)
    assert c.resolve("edge")["BOOTPATCHDIR"] == "u-boot-fam"
    assert c.resolve("edge")["KERNELBRANCH"] != "tag:wrong"

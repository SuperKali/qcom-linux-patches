from qlp import build

SECRETS = {"GH_TOKEN": "t", "GITHUB_TOKEN": "t", "QLP_AI_API_KEY": "k", "ACTIONS_RUNTIME_TOKEN": "t",
           "QLP_APP_PRIVATE_KEY": "k", "AWS_SECRET_ACCESS_KEY": "s", "CCACHE_SECRET": "s", "MY_KEY_FILE": "k"}


def _env(monkeypatch, extra: dict) -> None:
    for k, v in {**SECRETS, "PATH": "/usr/bin", "LANG": "C.UTF-8", "CCACHE_DIR": "/c", "RANDOM_VAR": "x", **extra}.items():
        monkeypatch.setenv(k, v)


def test_clean_env_drops_secrets_and_unlisted(monkeypatch):
    _env(monkeypatch, {})
    monkeypatch.delenv("QLP_BUILD_USER", raising=False)
    env = build.clean_env({"ARCH": "arm64", "SOME_TOKEN": "t"})
    assert not set(SECRETS) & set(env)
    assert "SOME_TOKEN" not in env and "RANDOM_VAR" not in env
    assert env["PATH"] == "/usr/bin" and env["LANG"] == "C.UTF-8" and env["CCACHE_DIR"] == "/c" and env["ARCH"] == "arm64"


def test_build_env_has_no_secrets(monkeypatch, tmp_path):
    _env(monkeypatch, {})
    env = build._env(tmp_path)
    assert not [k for k in env if build.SECRET_NAME.search(k)]
    assert env["CROSS_COMPILE"] == build.CROSS


def test_make_cmd_plain_without_build_user(monkeypatch):
    monkeypatch.delenv("QLP_BUILD_USER", raising=False)
    assert build.make_cmd("-s", "olddefconfig") == ["make", "-s", "olddefconfig"]


def test_make_cmd_drops_privileges_with_build_user(monkeypatch):
    _env(monkeypatch, {"QLP_BUILD_USER": "nobody", "TMPDIR": "/home/runner/tmp"})
    cmd = build.make_cmd("-j2", "prepare")
    assert cmd[:7] == ["sudo", "-n", "-u", "nobody", "-H", "--", "env"] and cmd[7] == "-i"
    assert cmd[-3:] == ["make", "-j2", "prepare"]
    assigned = dict(a.split("=", 1) for a in cmd[8:-3])
    assert not set(SECRETS) & set(assigned) and "QLP_BUILD_USER" not in assigned and "TMPDIR" not in assigned
    assert assigned["PATH"] == "/usr/bin" and assigned["HOME"] != "/home/runner"

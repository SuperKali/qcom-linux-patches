"""Log redaction and paste upload. A leak here would be public, so every pattern is tested."""

import io

import pytest

from qlp import log

SECRET = "zai-0123456789abcdef-SECRET"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("QLP_AI_API_KEY", SECRET)
    monkeypatch.setenv("QLP_APP_PRIVATE_KEY", "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAabcdefgh\n-----END RSA PRIVATE KEY-----")


@pytest.mark.parametrize("text", [
    f"key is {SECRET}",
    "push https://x-access-token:ghs_abcdefghijklmnopqrstuvwxyz0123@github.com/a/b.git",
    "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345",
    "token=github_pat_11ABCDEFGHIJKLMNOPQRSTUV_wxyz",
    "openai sk-proj-abcdefghijklmnopqrstuvwxyz",
    "jwt eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiIxMjM0NSJ9.c2lnbmF0dXJlc2lnbmF0dXJl",
    "MIIEowIBAAKCAQEAabcdefgh",
])
def test_redact_removes_secrets(text):
    out = log.redact(text)
    for needle in (SECRET, "ghs_", "abcdefghijklmnopqrstuvwxyz012345", "github_pat_", "sk-proj", "eyJhbGci", "MIIEow"):
        assert needle not in out


def test_redact_keeps_normal_text():
    text = "Applied 49/49 patches on 79a907609d53, msgid 20260907143349.317495-1-mani@kernel.org"
    assert log.redact(text) == text


def test_tee_writes_redacted_file(tmp_path):
    path = tmp_path / "qlp.log"
    tee = log.Tee(io.StringIO(), str(path))
    tee.write(f"\x1b[32mok\x1b[0m {SECRET}\n")
    tee.flush()
    data = path.read_text()
    assert "\x1b[32m" in data and SECRET not in data and "***" in data


def test_paste_uploads_redacted(tmp_path, monkeypatch):
    path = tmp_path / "qlp.log"
    path.write_text(f"\x1b[31merror\x1b[0m {SECRET}\n")
    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout):
        seen["url"], seen["data"], seen["ua"] = req.full_url, req.data.decode(), req.get_header("User-agent")
        return Resp(b"https://paste.superkali.me/abc\n")
    monkeypatch.setattr("urllib.request.urlopen", fake)
    assert log.paste(str(path)) == "https://paste.superkali.me/abc"
    assert seen["url"] == "https://paste.superkali.me/log" and seen["ua"] == "qlp/1.0"
    assert "\x1b[31m" in seen["data"] and SECRET not in seen["data"]


def test_messages_with_brackets_never_crash_the_log():
    with log.console.capture() as cap:
        log.error("make: *** [/w/Makefile:2230: .] Error 2")
        log.info("[green]ok[/] markup still works")
        log.warn("odd [/closing] and [unknown style] text")
        with log.group("subject with [brackets]"):
            pass
    out = cap.get()
    assert "[/w/Makefile:2230: .]" in out and "markup still works" in out and "[/closing]" in out


def test_header_hides_the_push_token():
    token = "eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiJnaXRodWIifQ.c2lnbmF0dXJl"
    with log.console.capture() as cap:
        log.header(f"pr --push-url https://x-access-token:{token}@github.com/a/b.git")
    out = cap.get()
    assert token not in out.replace("\n", "") and "https://***@github.com/a/b.git" in out.replace("\n", "")

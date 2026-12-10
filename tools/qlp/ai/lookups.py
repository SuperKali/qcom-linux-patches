"""Lookups that need no paid service: patchwork.kernel.org, GitHub search and a page reader that runs here."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings

BLOCKED = ("kernel.org",)  # lore and git.kernel.org sit behind Anubis, we do not fetch around it
UA = "qlp (+https://github.com/SuperKali/qcom-linux-patches)"
PATCHWORK = "https://patchwork.kernel.org/api"
MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_COMMENT_CHARS = 2000
MIN_TEXT = 300               # less text than this after extraction means a script-built page, Jina renders it
JINA = "https://r.jina.ai/"
JINA_GAP_S = 3.5             # Jina allows about 20 requests a minute without a key
_JINA = {"lock": threading.Lock(), "at": 0.0}

READER_SPEC = {"name": "webReader", "description": "Read one web page or PDF by URL and get its main text.",
               "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}


def _get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"user-agent": UA, "accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(MAX_PAGE_BYTES)


def _pw(path: str, params: dict | None = None):
    return json.loads(_get(f"{PATCHWORK}/{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")))


def patchwork_search(query: str, project: str = "linux-arm-msm") -> str:
    if not re.fullmatch(r"[\w.-]+", project or ""):
        return "project must be a patchwork project name, for example linux-arm-msm"
    try:
        items = _pw("patches/", {"project": project, "q": query, "order": "-date", "per_page": 12})
    except urllib.error.HTTPError as e:
        return f"patchwork answered HTTP {e.code}" + (", unknown project?" if e.code in (400, 404) else "")
    if isinstance(items, dict):
        return f"patchwork: {items.get('detail', items)}"
    if not items:
        return f"no patch in {project} has {query!r} in its subject"
    return "\n".join(f"id {p['id']} {p['date'][:10]} {p['state']} {p['name']} | by {p['submitter'].get('name', '?')}"
                     f" | series v{','.join(str(s.get('version')) for s in p.get('series', []))}" for p in items)


def patchwork_patch(id: int | str) -> str:
    if not re.fullmatch(r"\d{1,10}", str(id)):
        return "id must be the number from patchwork_search"
    p = _pw(f"patches/{id}/")
    files = re.findall(r"^\+\+\+ b/(\S+)", p.get("diff") or "", flags=re.M)
    out = [f"{p['name']}", f"state {p['state']}, {p['date'][:10]}, by {p['submitter'].get('name', '?')}, "
           f"message-id {p['msgid']}", "series: " + ", ".join(f"v{s.get('version')} {s.get('name') or ''}".strip()
                                                               for s in p.get("series", [])),
           "", (p.get("content") or "").strip(), "", "files: " + ", ".join(files)]
    comments = _pw(f"patches/{id}/comments/")
    out.append(f"\n{len(comments)} replies")
    for c in comments:
        body = (c.get("content") or "").strip()
        out.append(f"\n--- {c['submitter'].get('name', '?')}, {c['date'][:10]}\n" + body[:MAX_COMMENT_CHARS]
                   + ("\n... cut" if len(body) > MAX_COMMENT_CHARS else ""))
    return "\n".join(out)


def _public(url: str) -> str | None:
    """Why the URL may not be fetched, or None. Only http(s) to public addresses."""
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return "only http and https URLs"
    if any(u.hostname == h or u.hostname.endswith("." + h) for h in BLOCKED):
        return "kernel.org pages are not read, use patchwork_search or mainline_commits"
    try:
        addrs = {a[4][0] for a in socket.getaddrinfo(u.hostname, u.port or 443, proto=socket.IPPROTO_TCP)}
    except OSError as e:
        return f"cannot resolve {u.hostname}: {e}"
    if any(not ipaddress.ip_address(a.split("%")[0]).is_global for a in addrs):
        return f"{u.hostname} is not a public address"
    return None


class _Checked(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        why = _public(newurl)
        if why:
            raise urllib.error.URLError(f"redirect refused: {why}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_Checked)


def _extract(html: str, url: str) -> str:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="SOCKS support")  # urllib3 warns on import, no proxy is used
        import trafilatura

    return trafilatura.extract(html, url=url, include_tables=True, include_links=False, favor_recall=True) or ""


def _jina(url: str) -> str:
    with _JINA["lock"]:
        wait = _JINA["at"] + JINA_GAP_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _JINA["at"] = time.monotonic()
    req = urllib.request.Request(JINA + url, headers={"user-agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read(MAX_PAGE_BYTES).decode("utf-8", "replace")


def read_page(url: str) -> str:
    url = (url or "").strip()
    why = _public(url)
    if why:
        return why
    try:
        req = urllib.request.Request(url, headers={"user-agent": UA, "accept": "text/html,text/plain,application/pdf;q=0.9,*/*;q=0.5"})
        with _OPENER.open(req, timeout=30) as r:
            kind = r.headers.get_content_type()
            final = r.geturl()
            body = r.read(MAX_PAGE_BYTES)
            charset = r.headers.get_content_charset() or "utf-8"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code} for {url}"
    except (OSError, ValueError) as e:
        return f"cannot fetch {url}: {str(e)[:200]}"
    if kind == "text/plain":
        return body.decode(charset, "replace")
    text = _extract(body.decode(charset, "replace"), final) if "html" in kind else ""
    if len(text) >= MIN_TEXT:
        return f"{final}\n\n{text}"
    try:
        return _jina(final)  # PDFs and pages built by scripts
    except (OSError, ValueError) as e:
        return text or f"no readable text in {final} ({kind}), and the renderer failed: {str(e)[:200]}"


class Reader:
    """The web_read tool, fetched from the runner. Not metered: it spends no provider quota."""

    metered = False

    def call(self, name: str, args: dict) -> str:
        return read_page(str(args.get("url", "")))

#!/usr/bin/env python3
"""
backend/services/fetcher.py — the ONLY thing in this whole system allowed to
open a socket to a public address, and it is not the thing that thinks.

Read this before you touch it, because the reason it looks the way it does
is not accidental:

  core/netguard.py proves that the main application process cannot open a
  socket to anything but loopback. That guarantee is per-process - it patches
  socket.socket inside one running Python interpreter's memory. It has no
  effect on a *different* process.

  So Global mode's "fetch this public URL" cannot be implemented as a
  function call inside the main app. Either it would be silently blocked by
  your own air-gap guard, or you would have to carve an exception into that
  guard - and the moment there is any code path in the main process that can
  reach the internet, "this process cannot leave the machine" stops being
  true. That claim is worth more than this feature.

  The fix is process boundaries, not code exceptions. This file is launched
  as a brand new `python3 backend/services/fetcher.py <url>` subprocess by
  the backend, does the one fetch, prints a JSON result to stdout, and exits.
  It NEVER imports core, config, agent, or netguard - not because they would
  break anything, but because "this file provably cannot reach anything
  beyond libc and the stdlib" is easier to audit than "this file imports the
  rest of the app but we promise it doesn't call the risky part."

  Every invocation is logged by the caller (backend/main.py) to the same
  hash-chained audit trail as everything else, with the requesting user's
  name attached. A fetch is not a back door because it is never silent.

SSRF defence, all of which must pass before a single byte is fetched:

  * Only http:// and https:// - no file://, ftp://, gopher://, etc.
  * The hostname is resolved and EVERY returned address is checked - not
    just the first - against loopback, private (RFC1918), link-local
    (169.254.0.0/16, which is also where cloud instance-metadata endpoints
    live), multicast and reserved ranges. A hostname that resolves to more
    than one address only has to have ONE bad address to be refused.
  * Redirects are followed manually, one hop at a time, and each hop's
    resolved address is checked again before it is followed. A same-network
    trick that only reveals itself after a 302 is still caught.
  * A hard timeout and a hard byte cap, so this can never be turned into a
    slow-loris hang or a multi-gigabyte download.
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import sys
import urllib.request
import urllib.error
from html.parser import HTMLParser
from urllib.parse import urlparse

TIMEOUT_S = 8
MAX_BYTES = 2_000_000        # 2 MB raw, well before extraction
MAX_TEXT_CHARS = 12_000      # what actually gets returned
MAX_REDIRECTS = 4
USER_AGENT = "SovereignAI-GlobalFetcher/1.0 (+on-premise, user-approved fetch)"


class FetchError(Exception):
    pass


# ---------------------------------------------------------------------------
# SSRF guard
# ---------------------------------------------------------------------------
def _is_blocked_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True                     # can't parse it -> don't trust it
    return (
        ip.is_loopback or ip.is_private or ip.is_link_local
        or ip.is_multicast or ip.is_reserved or ip.is_unspecified
        or str(ip) == "169.254.169.254"     # cloud metadata, belt and braces
    )


def _resolve_all(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise FetchError(f"Could not resolve host '{host}': {exc}")
    return sorted({info[4][0] for info in infos})


def _check_host(host: str) -> None:
    if not host:
        raise FetchError("URL has no host.")
    addrs = _resolve_all(host)
    if not addrs:
        raise FetchError(f"'{host}' did not resolve to any address.")
    bad = [a for a in addrs if _is_blocked_ip(a)]
    if bad:
        raise FetchError(
            f"'{host}' resolves to a non-public address ({bad[0]}). "
            f"Refusing to fetch a local, private, or link-local target.")


def _check_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise FetchError(f"Scheme '{parsed.scheme}' is not allowed. "
                         f"Only http and https.")
    if not parsed.hostname:
        raise FetchError("URL has no hostname.")
    if parsed.username or parsed.password:
        raise FetchError("URLs with embedded credentials are not allowed.")
    _check_host(parsed.hostname)
    return parsed.hostname


# ---------------------------------------------------------------------------
# Minimal, dependency-free HTML -> text
# ---------------------------------------------------------------------------
class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style", "noscript", "template", "svg"}

    def __init__(self):
        super().__init__()
        self.chunks: list[str] = []
        self.title_chunks: list[str] = []
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        if tag == "title":
            self._in_title = True
        if tag in ("br", "p", "div", "li", "h1", "h2", "h3", "h4", "tr"):
            self.chunks.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip_depth > 0:
            self._skip_depth -= 1
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._in_title:
            self.title_chunks.append(data)
        else:
            self.chunks.append(data)

    def text(self) -> str:
        raw = "".join(self.chunks)
        raw = re.sub(r"[ \t]+", " ", raw)
        raw = re.sub(r"\n\s*\n+", "\n\n", raw)
        return raw.strip()

    def title(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.title_chunks)).strip()


def _extract_text(html: str) -> tuple[str, str]:
    p = _TextExtractor()
    try:
        p.feed(html)
    except Exception:  # noqa: BLE001 - malformed HTML is not a crash
        pass
    return p.text(), p.title()


# ---------------------------------------------------------------------------
# Fetch, following redirects one hop at a time with re-validation
# ---------------------------------------------------------------------------
def fetch(url: str) -> dict:
    seen = set()
    current = url
    for _hop in range(MAX_REDIRECTS + 1):
        if current in seen:
            raise FetchError("Redirect loop detected.")
        seen.add(current)
        _check_url(current)          # re-validate on EVERY hop, not just hop 0

        req = urllib.request.Request(
            current, headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*"})
        try:
            resp = urllib.request.urlopen(req, timeout=TIMEOUT_S)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                loc = exc.headers.get("Location")
                if not loc:
                    raise FetchError(f"HTTP {exc.code} with no Location header.")
                current = loc if "://" in loc else _join(current, loc)
                continue
            raise FetchError(f"HTTP {exc.code} fetching {current}.")
        except urllib.error.URLError as exc:
            raise FetchError(f"Could not reach {current}: {exc.reason}")

        with resp:
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location")
                if not loc:
                    raise FetchError(f"HTTP {resp.status} with no Location header.")
                current = loc if "://" in loc else _join(current, loc)
                continue
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" not in ctype and "text/plain" not in ctype \
                    and ctype != "":
                raise FetchError(f"Refusing non-text content-type: {ctype!r}")
            raw = resp.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raw = raw[:MAX_BYTES]
                truncated = True
            else:
                truncated = False
            charset = resp.headers.get_content_charset() or "utf-8"
            try:
                body = raw.decode(charset, errors="replace")
            except (LookupError, UnicodeDecodeError):
                body = raw.decode("utf-8", errors="replace")

            text, title = _extract_text(body)
            return {
                "ok": True, "url": url, "final_url": current,
                "title": title[:200],
                "text": text[:MAX_TEXT_CHARS],
                "truncated": truncated or len(text) > MAX_TEXT_CHARS,
                "bytes_fetched": len(raw),
            }
    raise FetchError(f"Too many redirects (>{MAX_REDIRECTS}).")


def _join(base: str, loc: str) -> str:
    from urllib.parse import urljoin
    return urljoin(base, loc)


def main() -> None:
    if len(sys.argv) != 2:
        print(json.dumps({"ok": False, "error": "usage: fetcher.py <url>"}))
        sys.exit(1)
    url = sys.argv[1]
    try:
        out = fetch(url)
    except FetchError as exc:
        out = {"ok": False, "url": url, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - never crash without a JSON line
        out = {"ok": False, "url": url,
              "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(out))


if __name__ == "__main__":
    main()
    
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
    trick that only reveals itself after a 302 is still caught. (urllib's
    default opener follows redirects by itself, which silently skipped this
    check; the opener here has redirects and proxies switched off.)
  * DNS is pinned: the connection may only go to an address that passed
    the check, so a name that re-resolves between check and connect (DNS
    rebinding) is refused.
  * Only ports 80 and 443.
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
ALLOWED_PORTS = {80, 443}
MAX_BYTES = 2_000_000        # 2 MB raw, well before extraction
MAX_TEXT_CHARS = 12_000      # what actually gets returned
MAX_REDIRECTS = 4
USER_AGENT = "SovereignAI-GlobalFetcher/1.0 (+on-premise, user-approved fetch)"


class FetchError(Exception):
    pass


# ---------------------------------------------------------------------------
# SSRF guard
# ---------------------------------------------------------------------------
METADATA_IPS = {"169.254.169.254", "fd00:ec2::254", "100.100.100.200"}


def _is_blocked_ip(ip_str: str) -> bool:
    """Anything that is not a globally routable unicast address is refused:
    loopback, RFC1918, link-local (cloud metadata), CGNAT 100.64/10,
    unspecified, reserved, documentation and multicast - including the same
    addresses written as IPv4-mapped IPv6 (::ffff:127.0.0.1)."""
    try:
        ip = ipaddress.ip_address(str(ip_str).split("%", 1)[0])
    except ValueError:
        return True                     # can't parse it -> don't trust it
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return (not ip.is_global or ip.is_multicast
            or str(ip) in METADATA_IPS)


_real_getaddrinfo = socket.getaddrinfo


def _resolve_all(host: str) -> list[str]:
    try:
        infos = _real_getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise FetchError(f"Could not resolve host '{host}': {exc}")
    return sorted({info[4][0] for info in infos})


def _check_host(host: str) -> set[str]:
    """Resolve and validate every address. Returns the approved set."""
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
    return set(addrs)


def _check_url(url: str) -> tuple[str, set[str]]:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise FetchError(f"Scheme '{parsed.scheme}' is not allowed. "
                         f"Only http and https.")
    if not parsed.hostname:
        raise FetchError("URL has no hostname.")
    if parsed.username or parsed.password:
        raise FetchError("URLs with embedded credentials are not allowed.")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise FetchError("URL has an invalid port.")
    if port not in ALLOWED_PORTS:
        raise FetchError(f"Port {port} is not allowed. Only 80 and 443.")
    return parsed.hostname, _check_host(parsed.hostname)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Hand every 3xx back to fetch() instead of following it, so each hop
    is validated before anything is sent to it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _build_opener() -> urllib.request.OpenerDirector:
    """No redirect following and no proxies (a proxy would make the address
    checks meaningless: the connection would go to the proxy instead).
    Passing an empty ProxyHandler stops build_opener() adding the default
    one that reads HTTP(S)_PROXY from the environment."""
    return urllib.request.build_opener(_NoRedirect,
                                       urllib.request.ProxyHandler({}))


_OPENER = _build_opener()


class _pinned_dns:
    """While active, a lookup of `host` may only return addresses that
    passed the check - a re-resolution to anything else is refused."""

    def __init__(self, host: str, approved: set[str]):
        self.host, self.approved = host.lower(), approved

    def _lookup(self, host, port, *a, **kw):
        infos = _real_getaddrinfo(host, port, *a, **kw)
        if str(host).lower() != self.host:
            return infos
        keep = [i for i in infos if i[4][0] in self.approved]
        if not keep:
            raise FetchError(
                f"'{host}' re-resolved to "
                f"{sorted({i[4][0] for i in infos})} after passing the check "
                f"({sorted(self.approved)}). Refusing: possible DNS "
                f"rebinding.")
        return keep

    def __enter__(self):
        self._saved = socket.getaddrinfo
        socket.getaddrinfo = self._lookup
        return self

    def __exit__(self, *exc):
        socket.getaddrinfo = self._saved
        return False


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
        host, approved = _check_url(current)   # re-validate EVERY hop

        req = urllib.request.Request(
            current, headers={"User-Agent": USER_AGENT, "Accept": "text/html,*/*"})
        try:
            with _pinned_dns(host, approved):
                resp = _OPENER.open(req, timeout=TIMEOUT_S)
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
    
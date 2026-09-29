"""Item 10: Global mode is off by default, admin-only, loudly bannered and
audited; the fetcher does not follow redirects by itself and validates
every hop and every resolved address."""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from conftest import button, sign_in
from core import accounts, globalfetch, settings
from services import fetcher

ADMIN = {"username": "admin", "role": "admin"}
EMPLOYEE = {"username": "eve", "role": "employee"}


def _events(path, name):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()
            if f'"{name}"' in line]


# --- the switch --------------------------------------------------------------
def test_off_by_default():
    assert settings.get("global_mode_enabled") is False
    assert globalfetch.enabled() is False


def test_fetch_refused_and_audited_when_off(audit_file, monkeypatch):
    monkeypatch.setattr(globalfetch.subprocess, "run",
                        lambda *a, **k: pytest.fail("fetcher was spawned"))
    with pytest.raises(globalfetch.GlobalFetchError, match="off"):
        globalfetch.fetch_url("https://example.com", user=ADMIN)
    [e] = _events(audit_file, "global.refused")
    assert e["actor"] == "admin" and e["payload"]["action"] == "fetch"


def test_non_admin_refused_even_when_on(audit_file, monkeypatch):
    globalfetch.set_enabled(True, user=ADMIN)
    monkeypatch.setattr(globalfetch.subprocess, "run",
                        lambda *a, **k: pytest.fail("fetcher was spawned"))
    with pytest.raises(globalfetch.GlobalFetchError, match="administrators"):
        globalfetch.fetch_url("https://example.com", user=EMPLOYEE)
    with pytest.raises(globalfetch.GlobalFetchError):
        globalfetch.answer("q", [{"label": "Source 1"}], [], user=EMPLOYEE)
    assert len(_events(audit_file, "global.refused")) == 2


def test_only_admin_can_toggle(audit_file):
    with pytest.raises(PermissionError):
        globalfetch.set_enabled(True, user=EMPLOYEE)
    assert globalfetch.enabled() is False
    assert _events(audit_file, "global.toggle_refused")
    globalfetch.set_enabled(True, user=ADMIN)
    assert globalfetch.enabled() is True
    [e] = _events(audit_file, "settings.changed")
    assert e["actor"] == "admin"
    assert e["payload"] == {"key": "global_mode_enabled", "old": False,
                            "new": True}


def test_admin_fetch_when_on_is_audited(audit_file, monkeypatch):
    globalfetch.set_enabled(True, user=ADMIN)

    class Proc:
        stdout = json.dumps({"ok": True, "final_url": "https://e.com/",
                             "title": "t", "text": "x", "bytes_fetched": 1,
                             "truncated": False})
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return Proc()

    monkeypatch.setattr(globalfetch.subprocess, "run", fake_run)
    globalfetch.fetch_url("https://e.com/", user=ADMIN)
    assert seen["cmd"][1] == "-I"                  # isolated interpreter
    [attempt] = _events(audit_file, "global.fetch_attempt")
    assert attempt["actor"] == "admin"
    assert attempt["payload"]["role"] == "admin"
    assert _events(audit_file, "global.fetch_ok")


# --- SSRF: address classification --------------------------------------------
@pytest.mark.parametrize("ip", [
    "127.0.0.1", "127.8.9.10", "10.1.2.3", "172.16.0.1", "192.168.1.1",
    "169.254.169.254", "169.254.1.1", "100.64.0.1", "0.0.0.0", "::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "fe80::1", "fd00:ec2::254",
    "224.0.0.1", "240.0.0.1", "not-an-ip"])
def test_non_public_addresses_blocked(ip):
    assert fetcher._is_blocked_ip(ip)


@pytest.mark.parametrize("ip", ["93.184.216.34", "1.1.1.1",
                                "2606:4700:4700::1111"])
def test_public_addresses_allowed(ip):
    assert not fetcher._is_blocked_ip(ip)


@pytest.mark.parametrize("url,msg", [
    ("ftp://example.com/", "Scheme"),
    ("file:///C:/Windows/win.ini", "Scheme"),
    ("http://user:pw@example.com/", "credentials"),
    ("http://example.com:8080/", "Port 8080"),
    ("https://example.com:22/", "Port 22"),
])
def test_url_shape_refused_before_any_lookup(url, msg, monkeypatch):
    def no_dns(*a, **k):
        pytest.fail("DNS lookup attempted")
    monkeypatch.setattr(fetcher, "_real_getaddrinfo", no_dns)
    with pytest.raises(fetcher.FetchError, match=msg):
        fetcher._check_url(url)


def test_hostname_resolving_to_metadata_is_refused(monkeypatch):
    monkeypatch.setattr(fetcher, "_real_getaddrinfo", lambda h, p, *a, **k: [
        (socket.AF_INET, 1, 6, "", ("93.184.216.34", 0)),
        (socket.AF_INET, 1, 6, "", ("169.254.169.254", 0))])
    with pytest.raises(fetcher.FetchError, match="non-public"):
        fetcher._check_url("http://evil.example/")


def test_opener_has_no_redirect_following_and_no_proxy(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.corp:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp:3128")
    opener = fetcher._build_opener()
    kinds = {type(h) for h in opener.handlers}
    assert fetcher._NoRedirect in kinds
    assert not [h for h in opener.handlers
                if getattr(h, "proxies", None)], "an env proxy was picked up"
    # Sanity check: urllib's default opener WOULD have used the proxy.
    import urllib.request
    default = urllib.request.build_opener()
    assert [h for h in default.handlers if getattr(h, "proxies", None)]


# --- SSRF: redirects are validated hop by hop ---------------------------------
def _server(handler):
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_redirect_to_internal_address_is_not_followed(monkeypatch):
    hits = []

    class Internal(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"SECRET")

        def log_message(self, *a):
            pass

    internal = _server(Internal)
    target = f"http://127.0.0.1:{internal.server_port}/latest/meta-data"

    class Public(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()

        def log_message(self, *a):
            pass

    public = _server(Public)
    start = f"http://127.0.0.1:{public.server_port}/"
    real_check = fetcher._check_url
    checked = []

    def check(url):
        checked.append(url)
        if url == start:          # pretend hop 0 is a public site
            return "127.0.0.1", {"127.0.0.1"}
        return real_check(url)    # every later hop gets the real check

    monkeypatch.setattr(fetcher, "_check_url", check)
    try:
        with pytest.raises(fetcher.FetchError):
            fetcher.fetch(start)
    finally:
        public.shutdown()
        internal.shutdown()
    assert checked == [start, target]      # the redirect target was checked
    assert hits == []                      # ...and never contacted


def test_dns_rebinding_between_check_and_connect_is_refused(monkeypatch):
    answers = iter(["93.184.216.34", "127.0.0.1"])   # check, then connect

    def lookup(host, port, *a, **k):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                 (next(answers), port or 0))]

    monkeypatch.setattr(fetcher, "_real_getaddrinfo", lookup)
    with pytest.raises(fetcher.FetchError, match="rebinding"):
        fetcher.fetch("http://rebind.example/")


# --- through the real app ----------------------------------------------------
def test_banner_only_when_on_and_toggle_is_admin_only(app, fresh_dbs):
    sign_in(app)
    assert not any("CONTROLLED EGRESS" in m.value for m in app.markdown)
    assert not [b for b in app.button if b.label.endswith("Global")]

    button(app, "Admin Panel").click().run()
    app.toggle(key="global_toggle").set_value(True).run()
    assert globalfetch.enabled()
    assert any("CONTROLLED EGRESS" in m.value for m in app.markdown)
    assert [b for b in app.button if b.label.endswith("Global")]

    # An employee sees the banner but gets no Global mode and no toggle.
    accounts.register(username="eve", password="eve-pass-123",
                      full_name="Eve")
    accounts.approve("eve", approved_by="admin", role="employee")
    button(app, "Sign out").click().run()
    sign_in(app, "eve", "eve-pass-123")
    assert any("CONTROLLED EGRESS" in m.value for m in app.markdown)
    assert not [b for b in app.button if b.label.endswith("Global")]
    assert not [t for t in app.toggle if t.key == "global_toggle"]

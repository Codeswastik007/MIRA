"""Item 17: one source of truth for egress numbers; every block is audited;
0.0.0.0 is not a permitted destination."""

import json
import re
import socket

import pytest

import config
from conftest import button, sign_in
from core import netguard


@pytest.fixture
def guard(audit_file):
    netguard.install()
    assert netguard.is_active()
    return audit_file


def _blocked_events(path):
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines()
            if '"airgap.blocked"' in l]


def test_wildcards_are_not_permitted_destinations():
    assert "0.0.0.0" not in config.AIRGAP_ALLOWED_HOSTS
    assert "" not in config.AIRGAP_ALLOWED_HOSTS
    assert not netguard._is_local("0.0.0.0")
    assert not netguard._is_local("")


def _attempts():
    tcp = socket.socket()
    with pytest.raises(netguard.EgressBlocked):
        tcp.connect(("1.1.1.1", 443))
    assert tcp.connect_ex(("9.9.9.9", 53)) != 0
    with pytest.raises(netguard.EgressBlocked):
        tcp.connect(("0.0.0.0", 80))
    tcp.close()
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    with pytest.raises(netguard.EgressBlocked):
        udp.sendto(b"x", ("8.8.8.8", 53))       # no connect() involved
    udp.close()
    with pytest.raises(socket.gaierror):
        socket.getaddrinfo("checkip.amazonaws.com", 443)
    return 5


def test_every_blocked_attempt_is_counted_and_audited(guard):
    before = netguard.status()
    n = _attempts()
    after = netguard.status()
    assert after["external_attempts_blocked"] - \
        before["external_attempts_blocked"] == n
    assert after["dns_lookups_blocked"] - before["dns_lookups_blocked"] == 1
    events = _blocked_events(guard)
    assert len(events) == n
    assert {e["payload"]["kind"] for e in events} == {"tcp", "udp", "dns"}
    assert after["audit_failures"] == before["audit_failures"]


def test_loopback_and_passive_lookups_still_work(guard):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    c = socket.socket()
    c.connect(srv.getsockname())            # loopback: allowed
    c.close()
    srv.close()
    assert socket.getaddrinfo(None, 0)      # bind-style lookup, no DNS
    assert _blocked_events(guard) == []


def test_attestation_renders_the_snapshot_it_is_given(guard):
    _attempts()
    snap = netguard.status()
    text = netguard.attestation_text(snap)
    assert f"External attempts blocked   : " \
           f"{snap['external_attempts_blocked']}" in text
    assert f"  of which DNS lookups      : {snap['dns_lookups_blocked']}" \
        in text
    assert "0.0.0.0" not in text


def _num(pattern, text):
    m = re.search(pattern, text, re.S)
    assert m, pattern
    return int(m.group(1))


def test_security_tiles_attestation_and_status_bar_agree(app, guard):
    sign_in(app)
    button(app, "Security").click().run()
    button(app, "Attempt an outbound connection").click().run()
    assert not app.exception

    html = "\n".join(m.value for m in app.markdown)
    tile = _num(r'<div class="v"[^>]*>(\d+)</div><div class="k">Blocked '
                r'outbound</div>', html)
    bar = _num(r'<div class="k">Egress</div><div class="v"[^>]*>(\d+) '
               r'blocked</div>', html)
    attest = _num(r"External attempts blocked\s+:\s+(\d+)",
                  "\n".join(c.value for c in app.code))
    assert tile == bar == attest
    assert tile >= 2              # the probe's TCP + DNS attempts
    assert len(_blocked_events(guard)) >= 2

"""_client_ip: the caller's address, as rate limits, signup and objects see it.

Objects read it as request["_client_ip"]; the server always sets it, so a
caller cannot supply its own. Behind trusted proxies the address is the
X-Forwarded-For entry DBBASIC_TRUSTED_PROXY_HOPS from the right: entries
further left were written by the client.
"""
import json

import object_server
from test_object_server import request, write_source

ECHO = (
    "def GET(request):\n    return {'ip': request['_client_ip']}\n"
    "def POST(request):\n    return {'ip': request['_client_ip']}\n"
)


def _echo(tmp_path, monkeypatch):
    root = tmp_path / "objects"
    write_source(root / "probe" / "ip.py", ECHO)
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(root))
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(tmp_path / "data"))
    monkeypatch.setenv(object_server.TRUSTED_IN_PROCESS_OBJECTS_ENV, "probe_ip")


def _ip(**kwargs):
    status, _, payload = request("/objects/probe_ip", **kwargs)
    assert status == 200, payload
    return payload["ip"]


def test_an_object_sees_the_peer_address(tmp_path, monkeypatch):
    _echo(tmp_path, monkeypatch)
    assert _ip(client=("203.0.113.7", 5000)) == "203.0.113.7"


def test_a_caller_cannot_supply_its_own_address(tmp_path, monkeypatch):
    _echo(tmp_path, monkeypatch)
    ip = _ip(method="POST", client=("203.0.113.7", 5000),
             body=json.dumps({"_client_ip": "10.9.9.9"}).encode())
    assert ip == "203.0.113.7"


def test_proxy_headers_are_ignored_unless_trusted(tmp_path, monkeypatch):
    _echo(tmp_path, monkeypatch)
    ip = _ip(client=("127.0.0.1", 5000),
             headers=[("x-forwarded-for", "198.51.100.1"), ("x-real-ip", "198.51.100.2")])
    assert ip == "127.0.0.1"


def test_behind_one_proxy_the_rightmost_entry_is_the_client(tmp_path, monkeypatch):
    _echo(tmp_path, monkeypatch)
    monkeypatch.setenv(object_server.RATE_LIMIT_TRUST_PROXY_HEADERS_ENV, "true")
    # The client wrote 10.0.0.1 itself; the proxy appended what it saw.
    ip = _ip(client=("127.0.0.1", 5000),
             headers=[("x-forwarded-for", "10.0.0.1, 198.51.100.4")])
    assert ip == "198.51.100.4"


def test_more_hops_reach_further_left(tmp_path, monkeypatch):
    _echo(tmp_path, monkeypatch)
    monkeypatch.setenv(object_server.RATE_LIMIT_TRUST_PROXY_HEADERS_ENV, "true")
    monkeypatch.setenv(object_server.TRUSTED_PROXY_HOPS_ENV, "2")
    ip = _ip(client=("127.0.0.1", 5000),
             headers=[("x-forwarded-for", "10.0.0.1, 198.51.100.4, 192.0.2.9")])
    assert ip == "198.51.100.4"


def test_an_overwriting_proxy_still_works(tmp_path, monkeypatch):
    # Caddy's default: it replaces the header with the one address it saw.
    _echo(tmp_path, monkeypatch)
    monkeypatch.setenv(object_server.RATE_LIMIT_TRUST_PROXY_HEADERS_ENV, "true")
    assert _ip(client=("127.0.0.1", 5000),
               headers=[("x-forwarded-for", "198.51.100.5")]) == "198.51.100.5"


def test_a_header_value_that_is_not_an_address_is_ignored(tmp_path, monkeypatch):
    _echo(tmp_path, monkeypatch)
    monkeypatch.setenv(object_server.RATE_LIMIT_TRUST_PROXY_HEADERS_ENV, "true")
    ip = _ip(client=("127.0.0.1", 5000),
             headers=[("x-forwarded-for", "<script>"), ("x-real-ip", "not an ip")])
    assert ip == "127.0.0.1"


def test_ipv6_is_normalised(tmp_path, monkeypatch):
    _echo(tmp_path, monkeypatch)
    monkeypatch.setenv(object_server.RATE_LIMIT_TRUST_PROXY_HEADERS_ENV, "true")
    assert _ip(client=("127.0.0.1", 5000),
               headers=[("x-forwarded-for", "2001:DB8:0:0::1")]) == "2001:db8::1"


def test_a_bad_hop_count_falls_back_to_one(monkeypatch):
    monkeypatch.setenv(object_server.TRUSTED_PROXY_HOPS_ENV, "lots")
    assert object_server._trusted_proxy_hops() == 1
    monkeypatch.setenv(object_server.TRUSTED_PROXY_HOPS_ENV, "0")
    assert object_server._trusted_proxy_hops() == 1

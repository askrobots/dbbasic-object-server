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


# --- from the security review of the first version -------------------------

def test_proxy_values_with_a_port_still_name_the_client():
    # Refusing them would put every client in the proxy's one bucket.
    assert object_server._valid_ip("198.51.100.7:5678") == "198.51.100.7"
    assert object_server._valid_ip("[2001:db8::1]:443") == "2001:db8::1"
    assert object_server._valid_ip("[2001:db8::1]") == "2001:db8::1"
    assert object_server._valid_ip("2001:db8::1") == "2001:db8::1"
    assert object_server._valid_ip("unknown") is None
    assert object_server._valid_ip("") is None


def test_user_code_cannot_hand_a_callee_an_address_of_its_choosing(tmp_path):
    import time
    import object_sandbox

    session = object_sandbox._Session(
        "u_5_x", None, tmp_path, {"user_id": "5"}, time.monotonic() + 5, 1 << 20,
        client_ip="198.51.100.20")
    sent = session._payload({"_client_ip": "203.0.113.9", "_identity": {"user_id": "admin"}})
    assert sent["_client_ip"] == "198.51.100.20"
    assert sent["_identity"] == {"user_id": "5"}

    outside_a_request = object_sandbox._Session(
        "u_5_x", None, tmp_path, None, time.monotonic() + 5, 1 << 20)
    assert outside_a_request._payload({"_client_ip": "203.0.113.9"})["_client_ip"] is None


def test_a_stored_schedule_or_queue_payload_carries_no_caller(monkeypatch):
    import object_daemon

    seen = {}

    class Ok:
        ok = True
        result = {"ran": True}
        error = None

    def fake_execute(runtime, request):
        seen["payload"] = request.payload
        return Ok()

    monkeypatch.setattr(object_daemon, "execute_object", fake_execute)
    object_daemon._execute_target(None, "basics_counter", "POST", {
        "_client_ip": "203.0.113.9",
        "_identity": {"user_id": "admin", "roles": ["admin"]},
        "amount": 3,
    })
    assert seen["payload"]["_client_ip"] is None
    assert "_identity" not in seen["payload"]
    assert seen["payload"]["amount"] == 3


def test_a_shared_object_is_not_told_the_grantees_address(tmp_path, monkeypatch):
    from test_user_object_sharing import USER_1, USER_2, call, make_box

    make_box(tmp_path, monkeypatch, enforce=False)
    (tmp_path / "objects" / "users" / "1" / "ip.py").write_text(
        "def GET(request):\n    return {'ip': request['_client_ip']}\n")
    granted = call("PUT", "/objects/u_1_ip?shares=true", USER_1, {"user_id": 2})
    assert granted["status"] == 200, granted

    owner = call("GET", "/objects/u_1_ip", USER_1)
    grantee = call("GET", "/objects/u_1_ip", USER_2)
    assert owner["status"] == 200 and owner["json"]["ip"] == "127.0.0.1", owner
    assert grantee["status"] == 200 and grantee["json"]["ip"] is None, grantee


def test_fewer_forwarded_entries_than_hops_falls_back_to_the_peer(tmp_path, monkeypatch):
    """Two hops trusted but one entry present: the entry is the client's own
    write, so it is not believed; the socket peer is used."""
    _echo(tmp_path, monkeypatch)
    monkeypatch.setenv(object_server.RATE_LIMIT_TRUST_PROXY_HEADERS_ENV, "true")
    monkeypatch.setenv(object_server.TRUSTED_PROXY_HOPS_ENV, "2")
    ip = _ip(client=("203.0.113.7", 5000),
             headers=[("x-forwarded-for", "10.9.9.9")])
    assert ip == "203.0.113.7"

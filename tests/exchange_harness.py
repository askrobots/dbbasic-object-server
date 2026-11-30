"""Two companies' boxes in one process, wired by an in-process transport.

Each box is a scripts/try_package Sandbox (its own data directory, objects
directory, admin token and users, enforcement on). The server reads its data
directory from the environment, so a call to a box runs with that box's
environment set, and the previous one is put back afterwards -- including
when box A's object, mid-request, calls box B through the transport, which is
why the transport runs B's request on its own thread (A's event loop is busy
running A's object) while A waits.

The transport replaces object_exchange's urllib transport: a request for
https://<domain>/... is answered by the box with that domain through the real
ASGI app, raw bytes in and out. No socket is opened; `no_sockets` makes any
attempt fail the test.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import threading
import urllib.parse
from typing import Any

import pytest

import object_exchange
import object_server
from scripts.try_package import Sandbox, _asgi

_ENV = (object_server.DATA_DIR_ENV, object_server.ADMIN_TOKEN_ENV, "DBBASIC_OBJECTS_DIR",
        object_server.PERMISSION_ENFORCEMENT_ENV, object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV)


class Box:
    def __init__(self, sandbox: Sandbox, domain: str, name: str):
        self.sandbox = sandbox
        self.domain = domain
        self.name = name
        self.env = {object_server.DATA_DIR_ENV: str(sandbox.data_dir),
                    object_server.ADMIN_TOKEN_ENV: sandbox.admin_token,
                    "DBBASIC_OBJECTS_DIR": str(sandbox.objects_dir),
                    object_server.PERMISSION_ENFORCEMENT_ENV: "true",
                    object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV: "true"}

    @property
    def data_dir(self):
        return self.sandbox.data_dir

    @contextlib.contextmanager
    def active(self):
        saved = {name: os.environ.get(name) for name in _ENV}
        os.environ.update(self.env)
        try:
            yield self
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def call(self, user: str, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        with self.active():
            return self.sandbox.call(user, method, path, body)

    def add_user(self, user: str, roles=()):
        with self.active():
            return self.sandbox.add_user(user, roles=roles)

    def admin(self, op: str, user: str = "owner", **fields) -> tuple[int, Any]:
        return self.call(user, "POST", "/objects/action_exchange_admin", {"op": op, **fields})

    def records(self, collection: str, user: str = "admin") -> list[dict[str, Any]]:
        status, body = self.call(user, "GET", f"/collections/{collection}/records?limit=500")
        assert status == 200, (collection, status, body)
        return body["records"]

    def deliver(self) -> dict[str, Any]:
        status, body = self.call("admin", "POST", "/objects/system_exchange_deliver", {})
        assert status == 200, body
        return body

    def send(self, collection: str, record_id: str, user: str = "owner", **extra):
        return self.call(user, "POST", "/objects/action_exchange_send",
                         {"collection": collection, "record_id": record_id, **extra})


class Network:
    """domain -> Box; `transport` is installed as object_exchange's transport."""

    def __init__(self):
        self.boxes: dict[str, Box] = {}
        self.requests: list[tuple[str, str]] = []
        self.down: set[str] = set()
        self.tamper = None  # optional callable(bytes) -> bytes applied to POST bodies

    def add(self, box: Box) -> Box:
        self.boxes[box.domain] = box
        return box

    def transport(self, method: str, url: str, body: bytes, headers) -> tuple[int, bytes]:
        parts = urllib.parse.urlsplit(url)
        assert parts.scheme == "https", url
        self.requests.append((method, url))
        box = self.boxes.get(parts.hostname or "")
        if box is None or box.domain in self.down:
            raise object_exchange.TransportError(f"no route to {parts.hostname}")
        if self.tamper and method == "POST":
            body = self.tamper(body)
        result: dict[str, Any] = {}

        def run():
            try:
                with box.active():
                    result["value"] = asyncio.run(_asgi(
                        parts.path, method, parts.query, body, list(dict(headers).items())))
            except BaseException as exc:  # surfaced in the caller's thread
                result["error"] = exc

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        if "error" in result:
            raise result["error"]
        return result["value"]


@contextlib.contextmanager
def no_sockets():
    """Fail loudly if anything in the exchange tries the real network."""
    def refuse(*args, **kwargs):
        raise AssertionError("the exchange tests must not open a network connection")

    saved = (socket.socket.connect, socket.socket.connect_ex, socket.create_connection,
             socket.getaddrinfo)
    socket.socket.connect = refuse
    socket.socket.connect_ex = refuse
    socket.create_connection = refuse
    socket.getaddrinfo = refuse
    try:
        yield
    finally:
        (socket.socket.connect, socket.socket.connect_ex, socket.create_connection,
         socket.getaddrinfo) = saved


@contextlib.contextmanager
def two_companies(packages_buyer, packages_seller=None, *, buyer="shop.example",
                  seller="supplier.example"):
    """A buyer's box and a seller's box, each set up for exchange, with an
    `owner` (role owner) and a `clerk` user, not yet connected.

    Skips the calling test when the `exchange` extra is not installed: every
    box generates a signing key at setup, which needs `cryptography`. CI
    installs the extra, but a plain `.[test]` install must still give a
    green run, not a page of setup errors."""
    if not object_exchange.available():
        pytest.skip("needs the exchange extra: pip install -e '.[exchange]'")
    network = Network()
    with contextlib.ExitStack() as stack:
        stack.enter_context(no_sockets())
        boxes = []
        for name, domain, packages in (("buyer", buyer, packages_buyer),
                                       ("seller", seller, packages_seller or packages_buyer)):
            saved = {name_: os.environ.get(name_) for name_ in _ENV}
            sandbox = stack.enter_context(Sandbox(["app-exchange", *packages]))
            box = network.add(Box(sandbox, domain, name))
            # Leave the process environment as it was; each call sets its own.
            for name_, value in saved.items():
                if value is None:
                    os.environ.pop(name_, None)
                else:
                    os.environ[name_] = value
            # The business's owner is also its staff: invoice money,
            # payments and order status are role:manager's (app-invoices
            # 0.15.0, app-payments 0.8.0), and the owner runs the books.
            box.add_user("owner", roles=["owner", "manager"])
            box.add_user("clerk")
            status, body = box.admin("setup", domain=domain,
                                     company_name=f"{name.title()} Ltd")
            assert status == 200, body
            boxes.append(box)
        object_exchange.set_transport(network.transport)
        stack.callback(object_exchange.set_transport, None)
        yield network, boxes[0], boxes[1]


def connect(buyer: Box, seller: Box) -> None:
    status, body = buyer.admin("connect", domain=seller.domain)
    assert status == 200, body
    pending = [p for p in seller.records("trading_partners") if p["domain"] == buyer.domain]
    assert pending and pending[0]["status"] == "pending", pending
    status, body = seller.admin("accept", partner_id=pending[0]["id"])
    assert status == 200, body
    for box, other in ((buyer, seller), (seller, buyer)):
        row = [p for p in box.records("trading_partners") if p["domain"] == other.domain][0]
        assert row["status"] == "connected", (box.name, row)

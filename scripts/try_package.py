#!/usr/bin/env python3
"""Try a package: install it into a scratch data directory, make users with
roles, and call the app as each of them with permission enforcement ON.

    python scripts/try_package.py app-notes \\
        --user ann --user bob:auditor \\
        --call 'ann POST /collections/notes/records {"title": "hi", "owner_id": "ann"}' \\
        --call 'bob GET /collections/notes/records' \\
        --call 'admin GET /collections/notes/records'

Each `--call` is `USER METHOD PATH [JSON BODY]`. USER is a name given to
`--user` (`name` or `name:role,role`), `admin` (the admin token) or `anon`
(no credentials). PATH may carry a query string, and `$last_id` stands for the
id of the record the previous call returned (so a create can be followed by an
update of that record). The output is the status and the JSON answer, one
block per call, so a change to a schema or a rules file can be checked by
reading what the API says for the people it matters to.

Why this exists. A schema or a rules file is only half-checked by reading it:
the other half is what the API does for a person with that role, with the
engine deciding, and every route here is gated differently when enforcement
is off. This runs the real ASGI app in this process (no port, no server left
running, no network), against a throwaway data directory, with the same
settings a production box has. Nothing outside the scratch directory is
written, and the process environment is put back afterwards.

`--brief` prints one line per call (`USER METHOD PATH -> STATUS`, plus the
error and its code when the answer has one) instead of the whole JSON: use it
when you are checking twenty calls, and drop it to read one answer in full.

`--rows 'USER ROUTE'` shows what a seeded page's list blocks would put on
screen for that person: the row title and subtitle each list block labels its
rows with. The page itself is drawn in the browser by JavaScript, which this
script does not run (and must not: no JS engine), so rows are computed here
by a Python mirror of the rules in packages/app-theme/objects/site/list.py
(`title_field` / `subtitle_field` / `subtitle_label`, else the first of the
default title fields). tests/test_try_package.py pins the mirror's default
field order against that file. It is a check on the data and the labels, not
a screenshot: layout, filters typed into the search box and a table mode's
cell formatting are not reproduced (a table-mode collection prints its
`list_fields` columns instead). Routes with a `{capture}` are matched by
pattern. Pages are served only with DBBASIC_ENABLE_SITE_ROUTES=true on a real
server; this does not need it, because it reads the `views` records directly.

What it does NOT do: run the daemon, so no schedules, no attention rollup and
no event handlers fire (they are off on a stock install too; see AGENTS.md);
and it does not start a server. `--data-dir DIR` keeps the data where you can
look at it (and point a real server at it); without it a temporary directory
is made and removed.

From Python (this is what tests/test_try_package.py does):

    with Sandbox(["app-notes"]) as box:
        box.add_user("ann")
        box.add_user("bob", roles=["auditor"])
        status, body = box.call("ann", "POST", "/collections/notes/records",
                                {"title": "hi", "owner_id": "ann"})
        # after editing the package's files on disk, install the new version
        # over the same data (an upgrade): box.reinstall("app-notes")

Standard library and this repository only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import object_api_keys  # noqa: E402
import object_identity  # noqa: E402
import object_packages  # noqa: E402
import object_server  # noqa: E402

# Everything the sandbox sets on the process, restored on exit.
_ENV = (
    object_server.DATA_DIR_ENV,
    object_server.ADMIN_TOKEN_ENV,
    object_server.PERMISSION_ENFORCEMENT_ENV,
    object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV,
    "DBBASIC_OBJECTS_DIR",
)


class SandboxError(Exception):
    """A setup problem the caller can fix: an unknown package, user or call."""


def package_order(package_ids: Iterable[str], root: Path) -> list[str]:
    """The packages to install, each after the packages it depends on.

    A dependency that is not in `root` is left out (the manifest's
    `dependencies` is declared, not resolved, by the installer), so a
    package with an outside dependency still installs.
    """
    ordered: list[str] = []

    def visit(package_id: str, trail: tuple[str, ...]) -> None:
        if package_id in ordered:
            return
        manifest = root / package_id / object_packages.MANIFEST_FILE
        if not manifest.is_file():
            raise SandboxError(f"no package {package_id!r} under {root}")
        if package_id in trail:
            return
        for dependency in json.loads(manifest.read_text()).get("dependencies", []):
            dep_id = dependency if isinstance(dependency, str) else dependency.get("id")
            if dep_id and (root / dep_id / object_packages.MANIFEST_FILE).is_file():
                visit(dep_id, trail + (package_id,))
        ordered.append(package_id)

    for package_id in package_ids:
        visit(package_id, ())
    return ordered


class Sandbox:
    """A scratch data directory with packages installed, users, and enforcement on."""

    def __init__(
        self,
        packages: Iterable[str],
        *,
        packages_dir: Path | str | None = None,
        data_dir: Path | str | None = None,
        enforce: bool = True,
    ) -> None:
        self.packages_dir = Path(packages_dir) if packages_dir else REPO / "packages"
        self.requested = list(packages)
        self.enforce = enforce
        self._given_data_dir = Path(data_dir) if data_dir else None
        self._tmp: str | None = None
        self._saved: dict[str, str | None] = {}
        self.data_dir: Path
        self.objects_dir: Path
        self.admin_token = "try-" + secrets.token_urlsafe(18)
        self.tokens: dict[str, str] = {}
        self.installed: list[str] = []

    # -- lifecycle ---------------------------------------------------------

    def __enter__(self) -> "Sandbox":
        self._tmp = tempfile.mkdtemp(prefix="dbbasic-try-")
        base = self._given_data_dir or Path(self._tmp) / "data"
        base.mkdir(parents=True, exist_ok=True)
        self.data_dir = base
        self.objects_dir = Path(self._tmp) / "objects"
        self.objects_dir.mkdir()
        self._saved = {name: os.environ.get(name) for name in _ENV}
        os.environ[object_server.DATA_DIR_ENV] = str(self.data_dir)
        os.environ[object_server.ADMIN_TOKEN_ENV] = self.admin_token
        os.environ["DBBASIC_OBJECTS_DIR"] = str(self.objects_dir)
        if self.enforce:
            os.environ[object_server.PERMISSION_ENFORCEMENT_ENV] = "true"
            os.environ[object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV] = "true"
        else:
            os.environ.pop(object_server.PERMISSION_ENFORCEMENT_ENV, None)
            os.environ.pop(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, None)
        try:
            for package_id in package_order(self.requested, self.packages_dir):
                object_packages.install_package(
                    package_id,
                    root=self.packages_dir,
                    base_dir=self.data_dir,
                    object_roots=[self.objects_dir],
                )
                self.installed.append(package_id)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        for name, value in self._saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None

    def reinstall(self, package_id: str) -> dict[str, Any]:
        """Install `package_id` again over the data already here, as an upgrade
        (`allow_replace`): edit the package's files first, then call this, then
        look at what the old records and the new schema now say."""
        return object_packages.install_package(
            package_id,
            root=self.packages_dir,
            base_dir=self.data_dir,
            object_roots=[self.objects_dir],
            allow_replace=True,
        )

    # -- people ------------------------------------------------------------

    def add_user(self, user_id: str, roles: Iterable[str] = ()) -> str:
        """Create a user with these roles and an API key; return the key.

        Roles are what a rule's `principal: "role:<name>"` matches. They live
        on the user record (`data/identity/users.tsv`); a policy's
        `user_roles` map is the other place to assign them.
        """
        object_identity.create_user(
            {"user_id": user_id, "roles": list(roles)}, base_dir=self.data_dir
        )
        _, token = object_api_keys.create_api_key(user_id, "try", base_dir=self.data_dir)
        self.tokens[user_id] = token
        return token

    # -- calling -----------------------------------------------------------

    def headers(self, user: str | None) -> list[tuple[str, str]]:
        headers = [("content-type", "application/json")]
        if user in (None, "anon"):
            return headers
        if user == "admin":
            return headers + [("authorization", f"Token {self.admin_token}")]
        if user not in self.tokens:
            known = ", ".join(sorted(self.tokens) + ["admin", "anon"])
            raise SandboxError(f"unknown user {user!r} (known: {known})")
        return headers + [("authorization", f"Bearer {self.tokens[user]}")]

    def call(
        self,
        user: str | None,
        method: str,
        path: str,
        body: Any = None,
    ) -> tuple[int, Any]:
        """Call the app as `user`. Returns (status, parsed JSON or text)."""
        route, _, query = path.partition("?")
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        status, payload = asyncio.run(
            _asgi(route, method.upper(), query, raw, self.headers(user))
        )
        try:
            return status, json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return status, payload.decode("utf-8", errors="replace")


async def _asgi(
    path: str, method: str, query: str, body: bytes, headers: list[tuple[str, str]]
) -> tuple[int, bytes]:
    messages: list[dict[str, Any]] = []
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query.encode("utf-8"),
        "headers": [(b"accept", b"application/json")]
        + [(name.encode("latin-1"), value.encode("latin-1")) for name, value in headers],
        "client": ("127.0.0.1", 12345),
    }
    await object_server.app(scope, receive, send)
    start = next(m for m in messages if m["type"] == "http.response.start")
    return start["status"], b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body"
    )


# The label a list row gets when its block names no `title_field`: the first of
# these that is non-empty, then the id. A mirror of `cardTitle` in
# packages/app-theme/objects/site/list.py (a test compares the two).
AUTO_TITLE_FIELDS = ("title", "name", "label", "subject", "body", "text",
                     "content", "message", "description", "email", "id")
DEFAULT_ROW_CAP = 50


def row_title(block: dict[str, Any], record: dict[str, Any]) -> str:
    field = block.get("title_field")
    if field:
        value = record.get(field)
        return "(none)" if value in (None, "") else str(value)
    for name in AUTO_TITLE_FIELDS:
        if record.get(name):
            return str(record[name])
    return "(untitled)"


def row_subtitle(block: dict[str, Any], record: dict[str, Any],
                 types: dict[str, str] | None = None) -> str:
    """A mirror of the subtitle in packages/app-views/objects/site/view_render.py:
    a blank value draws no line, and a boolean field (per the schema) reads Yes/No."""
    field = block.get("subtitle_field")
    if not field:
        return ""
    value = record.get(field)
    if value is None or str(value).strip() == "":
        return ""
    if (types or {}).get(field) == "boolean":
        value = "Yes" if str(value) == "true" else "No"
    label = f"{block['subtitle_label']}: " if block.get("subtitle_label") else ""
    return f"{label}{value}"


def _route_matches(route: str, path: str) -> bool:
    pattern = "^" + re.sub(r"\\\{\w+(?::\w+)?\\\}", "[^/]+", re.escape(route)) + "$"
    return re.match(pattern, path) is not None


def view_rows(box: "Sandbox", user: str, route: str) -> list[str]:
    """Lines describing what each `list` block of the page at `route` would
    draw for `user` (see the docstring at the top of this file)."""
    _, views = box.call("admin", "GET", "/collections/views/records?limit=500")
    records = views.get("records", []) if isinstance(views, dict) else []
    matches = [v for v in records if v.get("route") and _route_matches(v["route"], route)]
    if not matches:
        return [f"no view has the route {route} (is app-views installed, and the view seeded?)"]
    view = sorted(matches, key=lambda v: ("{" in v["route"], v["route"]))[0]
    try:
        blocks = json.loads(view.get("blocks") or "[]")
    except ValueError as exc:
        return [f"view {view.get('id')}: its blocks are not valid JSON: {exc}"]
    lines = [f"view {view.get('id')} ({view['route']}): {view.get('title', '')}"]
    for block in blocks:
        if not isinstance(block, dict) or block.get("kind") != "list":
            lines.append(f"  [{block.get('kind') if isinstance(block, dict) else '?'} block: not previewed]")
            continue
        collection = block.get("collection", "")
        query = "limit=500" + "".join(
            f"&{k}={v}" for k, v in (block.get("where") or {}).items())
        status, body = box.call(user, "GET", f"/collections/{collection}/records?{query}")
        if status != 200 or not isinstance(body, dict):
            lines.append(f"  [list {collection}: {user} gets {status}; the page would say \"Not available\"]")
            continue
        rows = list(body.get("records", []))
        _, schema = box.call(user, "GET", f"/api/schema/{collection}")
        schema_body = schema.get("schema") if isinstance(schema, dict) else None
        schema_body = schema_body if isinstance(schema_body, dict) else {}
        views_cfg = schema_body.get("views") or {}
        field_types = {f.get("name"): str(f.get("type") or "").lower()
                       for f in schema_body.get("fields", []) if isinstance(f, dict)}
        mode = views_cfg.get("list_mode", "")
        sort_field = block.get("sort_by") or "created_at"
        reverse = not (block.get("sort_by") and block.get("sort_dir") == "asc") and block.get("sort") not in ("oldest", "asc")
        rows.sort(key=lambda r: str(r.get(sort_field) or ""), reverse=reverse)
        cap = block.get("row_limit") if block.get("row_limit") is not None else DEFAULT_ROW_CAP
        lines.append(f"  list {collection} as {user}: {len(rows)} row(s), mode {mode or 'cards'}")
        if mode in ("board", "tree", "calendar"):
            lines.append(f"    (the {mode} mode draws these rows another way; not previewed)")
            continue
        if mode == "table":
            columns = views_cfg.get("list_fields") or [f["name"] for f in schema_body.get("fields", [])]
            lines.append("    columns: " + " | ".join(columns) + "  (a table ignores title_field/subtitle_field)")
            for record in rows[:cap]:
                lines.append("    " + " | ".join(str(record.get(c, "")) for c in columns))
        else:
            for record in rows[:cap]:
                subtitle = row_subtitle(block, record, field_types)
                lines.append(f"    {row_title(block, record)}" + (f"  /  {subtitle}" if subtitle else ""))
        if len(rows) > cap:
            lines.append(f"    ... {len(rows) - cap} more behind 'Show all'")
    return lines


def brief_line(user: str, method: str, path: str, status: int, payload: Any) -> str:
    """`USER METHOD PATH -> STATUS`, plus the error and its code when there is one."""
    line = f"{user} {method.upper()} {path} -> {status}"
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            code, message = error.get("code"), error.get("message")
        else:
            code, message = payload.get("code"), error
        detail = " ".join(str(part) for part in (code, message) if part)
        if detail:
            line += f"  {detail}"
    return line


def parse_call(text: str) -> tuple[str, str, str, Any]:
    """`USER METHOD PATH [JSON]` -> (user, method, path, body or None)."""
    parts = text.strip().split(None, 3)
    if len(parts) < 3:
        raise SandboxError(f"a call is 'USER METHOD PATH [JSON]', got {text!r}")
    user, method, path = parts[:3]
    body = None
    if len(parts) == 4:
        try:
            body = json.loads(parts[3])
        except ValueError as exc:
            raise SandboxError(f"the body of {text!r} is not JSON: {exc}") from exc
    return user, method, path, body


def parse_user(text: str) -> tuple[str, list[str]]:
    user_id, _, roles = text.partition(":")
    return user_id, [role for role in roles.split(",") if role]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install packages into a scratch data directory and call them as users, "
        "with permission enforcement on. See the top of this file."
    )
    parser.add_argument("packages", nargs="+", help="package ids under the packages directory")
    parser.add_argument("--user", action="append", default=[], metavar="NAME[:ROLE,ROLE]",
                        help="create a user (repeatable); roles are what rules call role:<name>")
    parser.add_argument("--call", action="append", default=[], metavar="'USER METHOD PATH [JSON]'",
                        help="a request to make (repeatable); USER is a --user name, admin or anon")
    parser.add_argument("--packages-dir", type=Path, default=None,
                        help="where the packages are (default: packages/ in this repository)")
    parser.add_argument("--data-dir", type=Path, default=None,
                        help="keep the data here instead of in a temporary directory")
    parser.add_argument("--brief", action="store_true",
                        help="one line per call: 'USER METHOD PATH -> STATUS' and the error, if any")
    parser.add_argument("--rows", action="append", default=[], metavar="'USER ROUTE'",
                        help="print the row titles/subtitles the page at ROUTE would list for USER (repeatable)")
    parser.add_argument("--no-enforce", action="store_true",
                        help="leave permission enforcement off (only the admin token gets in)")
    args = parser.parse_args(argv)

    try:
        with Sandbox(args.packages, packages_dir=args.packages_dir,
                     data_dir=args.data_dir, enforce=not args.no_enforce) as box:
            print(f"installed: {', '.join(box.installed)}")
            print(f"data dir: {box.data_dir}")
            for text in args.user:
                user_id, roles = parse_user(text)
                box.add_user(user_id, roles)
                print(f"user {user_id}: roles {roles or '-'}")
            exit_code = 0
            last_id = ""
            for text in args.call:
                user, method, path, body = parse_call(text)
                path = path.replace("$last_id", last_id)
                status, payload = box.call(user, method, path, body)
                if isinstance(payload, dict) and isinstance(payload.get("record"), dict):
                    last_id = str(payload["record"].get("id") or last_id)
                if args.brief:
                    print(brief_line(user, method, path, status, payload))
                else:
                    print(f"\n{user} {method.upper()} {path}" + (f" {json.dumps(body)}" if body is not None else ""))
                    print(f"-> {status}")
                    print(payload if isinstance(payload, str) else json.dumps(payload, indent=2, sort_keys=True))
                if status >= 500:
                    exit_code = 1
            for text in args.rows:
                parts = text.split()
                if len(parts) != 2:
                    raise SandboxError(f"--rows is 'USER ROUTE', got {text!r}")
                print()
                print("\n".join(view_rows(box, parts[0], parts[1])))
            return exit_code
    except (SandboxError, object_packages.PackageInstallError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

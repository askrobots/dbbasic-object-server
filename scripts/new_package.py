#!/usr/bin/env python3
"""Write a minimal working package: the first step of authoring one.

    python scripts/new_package.py app-tickets
    python scripts/new_package.py app-tickets --dir /tmp/my-packages

It creates `packages/app-tickets/` (or `--dir`/app-tickets) holding a manifest,
one collection schema (`tickets`: a required title, notes, an owner), the
permission rules that let each signed-in person manage only their own rows, a
seeded list page at `/tickets` (a `views` row and a `site_routes` row) and a
menu entry. It installs as it stands and passes the checks in
tests/test_dron_schema.py; then you change it. The workflow it starts is in
docs/package-authoring.md ("Start From A Scaffold").

The collection name is the package id without a leading `app-`, with dashes
turned into underscores. `--collection NAME` overrides it. This refuses to
write over a directory that exists.

Standard library only; it writes nothing outside the new directory.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ID_PATTERN = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")


class ScaffoldError(Exception):
    """A problem with what was asked for, said in a sentence."""


def collection_for(package_id: str) -> str:
    name = package_id[4:] if package_id.startswith("app-") else package_id
    return name.replace("-", "_")


def _dump(value: object) -> str:
    return json.dumps(value, indent=2) + "\n"


def files_for(package_id: str, collection: str) -> dict[str, str]:
    """Relative path -> file text, for the whole package."""
    title = collection.replace("_", " ").title()
    manifest = {
        "dron": "0.2",
        "id": package_id,
        "name": title,
        "version": "0.1.0",
        "description": f"{title}, each owned by one person",
        "compatibility": {"dbbasic_object_server": ">=0.1.0"},
        "dependencies": ["app-nav", "app-views"],
        "objects": [],
        "schemas": [{"collection": collection, "path": f"schemas/{collection}.json"}],
        "permissions": [{"path": "permissions/rules.json"}],
        "seed": [
            {"collection": "views", "path": "seed/views.tsv"},
            {"collection": "site_routes", "path": "seed/site_routes.tsv"},
        ],
        "migrations": [],
        "nav": [{"id": collection, "label": title, "path": f"/{collection}", "group": "Work"}],
    }
    schema = {
        "name": collection,
        "title": title,
        "version": 1,
        "fields": [
            {"name": "id"},
            {"name": "title", "type": "text", "required": True},
            {"name": "notes", "type": "textarea"},
            {"name": "owner_id", "type": "text"},
        ],
        "forms": {"default": {"fields": ["title", "notes"]}},
        "views": {"list_fields": ["title"]},
        "search": {"fields": ["title", "notes"]},
    }
    rules = {
        "rules": [
            {"effect": "allow", "principal": "registered",
             "actions": ["create", "read", "update", "delete"],
             "collection": collection, "row_filter": {"owner_id": "$user_id"},
             "reason": "people manage their own rows"},
        ]
    }
    blocks = json.dumps([{"kind": "list", "collection": collection, "search": True,
                          "sort": True, "add": True, "owner_scoped": True,
                          "title_field": "title", "subtitle_field": "notes"}])
    views = ("id\ttitle\troute\tlayout\tblocks\towner_id\tis_public\tpinned\tcreated_at\n"
             f"view_{collection}\t{title}\t/{collection}\tsingle\t{blocks}\t\ttrue\tfalse\t2026-01-01T00:00:00\n")
    routes = ("id\tpattern\tobject_id\tpriority\n"
              f"route_{collection}\t/{collection}\tsite_view_render\t20\n")
    return {
        "dbbasic-package.json": _dump(manifest),
        f"schemas/{collection}.json": _dump(schema),
        "permissions/rules.json": _dump(rules),
        "seed/views.tsv": views,
        "seed/site_routes.tsv": routes,
    }


def create_package(package_id: str, *, packages_dir: Path | str | None = None,
                   collection: str | None = None) -> Path:
    """Write the package and return its directory."""
    if not ID_PATTERN.match(package_id):
        raise ScaffoldError(
            f"{package_id!r} is not a package id: lower-case words joined by dashes, such as app-tickets")
    collection = collection or collection_for(package_id)
    if not NAME_PATTERN.match(collection):
        raise ScaffoldError(f"{collection!r} is not a collection name: lower-case letters, digits and underscores")
    root = Path(packages_dir) if packages_dir else REPO / "packages"
    target = root / package_id
    if target.exists():
        raise ScaffoldError(f"{target} already exists; pick another id or remove it")
    for relative, text in files_for(package_id, collection).items():
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write a minimal working package. See the top of this file.")
    parser.add_argument("package_id", help="the new package's id, such as app-tickets")
    parser.add_argument("--dir", type=Path, default=None, help="the packages directory (default: packages/ here)")
    parser.add_argument("--collection", default=None, help="the collection's name (default: from the id)")
    args = parser.parse_args(argv)
    try:
        target = create_package(args.package_id, packages_dir=args.dir, collection=args.collection)
    except ScaffoldError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    collection = args.collection or collection_for(args.package_id)
    print(f"wrote {target}")
    print("try it (from this repository, with the packages directory it was written to):")
    print(f"  python scripts/try_package.py {args.package_id} --user ann --brief \\")
    print(f"    --call 'ann POST /collections/{collection}/records "
          f"{{\"title\": \"first\", \"owner_id\": \"ann\"}}' \\")
    print(f"    --call 'ann GET /collections/{collection}/records' --rows 'ann /{collection}'")
    return 0


if __name__ == "__main__":
    sys.exit(main())

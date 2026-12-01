#!/usr/bin/env python3
"""Copy objects from the OLD askrobots object server into this one.

Read-only against the old server (HTTP GET only), offline write into the new
server's objects dir + data dir.  See docs/migrating-from-object-primitive.md.

    DBBASIC_OLD_AUTH='Basic <b64>' python scripts/migrate_from_object_primitive.py \
        --old-url http://old:8001 --auth-env DBBASIC_OLD_AUTH \
        --objects-dir ./objects --data-dir ./data            # dry run
    ... --apply                                               # write + verify

The auth header VALUE is read from an environment variable or a file and is
never accepted on the command line and never printed.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import csv  # noqa: E402

import object_namespace  # noqa: E402
import object_state  # noqa: E402
import object_versions  # noqa: E402


class FetchError(Exception):
    pass


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# ---------------------------------------------------------------- old server

class OldServer:
    def __init__(self, base_url: str, auth_header: str | None, timeout: float = 30):
        self.base = base_url.rstrip("/")
        self.auth = auth_header
        self.timeout = timeout

    def get(self, path: str, **query) -> dict:
        url = f"{self.base}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        req = urllib.request.Request(url, method="GET")
        if self.auth:
            req.add_header("Authorization", self.auth)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = str(json.loads(exc.read().decode()).get("error", "")).splitlines()[0][:160]
            except Exception:
                pass
            raise FetchError(f"GET {path} -> HTTP {exc.code}" + (f": {detail}" if detail else "")) from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise FetchError(f"GET {path} failed: {type(exc).__name__}") from None

    def list_objects(self) -> list[dict]:
        return self.get("/objects", format="json").get("objects", [])

    def fetch(self, object_id: str) -> dict:
        """Everything about one object: source, state, versions with content."""
        p = f"/objects/{object_id}"
        source = self.get(p, source="true", format="json")["source"]
        state = self.get(p, state="true").get("state", {})
        hist = self.get(p, versions="true", limit=100000).get("versions", [])
        versions = []
        for meta in sorted(hist, key=lambda v: v["version_id"]):
            full = self.get(p, version=meta["version_id"]).get("version", {})
            versions.append({
                "version_id": meta["version_id"],
                "timestamp": meta.get("timestamp", ""),
                "author": meta.get("author", ""),
                "message": meta.get("message", ""),
                "content": full.get("content", ""),
            })
        return {"source": source, "state": state, "versions": versions}


# ---------------------------------------------------------------- state text

def encode_state_value(value) -> str:
    """Text this server's state.tsv stores for an old JSON value."""
    if isinstance(value, (dict, list, bool)) or value is None:
        return json.dumps(value)
    return str(value)


def state_problem(key: str, text: str) -> str | None:
    if not key or any(c in key for c in "\t\r\n"):
        return f"state key {key!r} is not storable"
    if any(c in text for c in "\t\r\n"):
        return f"state value for {key!r} contains a tab/newline (state.tsv cannot hold it)"
    return None


def expected_state(state: dict) -> dict:
    """What this server will read back after we store `state`."""
    return {k: object_state._coerce_value(encode_state_value(v)) for k, v in state.items()}


# ---------------------------------------------------------------- target

class Target:
    def __init__(self, objects_dir: Path, data_dir: Path):
        self.objects = Path(objects_dir)
        self.data = Path(data_dir)

    def source_path(self, object_id: str) -> Path:
        if not object_namespace.validate_object_id(object_id):
            raise ValueError(f"invalid object id {object_id!r}")
        parsed = object_namespace.parse_user_object_id(object_id)
        if parsed:
            p = self.objects / "users" / str(parsed[0]) / f"{parsed[1]}.py"
        elif "_" in object_id:
            cat, name = object_id.split("_", 1)
            p = self.objects / cat / f"{name}.py"
        else:
            p = self.objects / f"{object_id}.py"
        if object_namespace.object_id_from_path(p, self.objects) != object_id:
            raise ValueError(f"object id {object_id!r} does not round-trip to a path")
        return p

    def existing_source(self, object_id: str) -> tuple[Path, str] | None:
        found = object_namespace.resolve_object_id(object_id, roots=[self.objects])
        if found is None:
            return None
        return Path(found), Path(found).read_text()

    def state(self, object_id: str) -> dict:
        return object_state.get_object_state(object_id, base_dir=self.data)

    def versions(self, object_id: str) -> list[dict]:
        mgr = object_versions.VersionManager(self.data)
        out = []
        for v in reversed(mgr.get_history(object_id)):
            full = mgr.get_version(object_id, v["version_id"]) or v
            out.append(full)
        return out


def write_versions(target: Target, object_id: str, versions: list[dict], replace: bool) -> None:
    mgr = object_versions.VersionManager(target.data)
    d = mgr._object_dir(object_id, create=True)
    if replace:
        for f in d.glob("v*.txt"):
            f.unlink()
        meta = d / object_versions.METADATA_FILE
        if meta.exists():
            meta.unlink()
    with (d / object_versions.METADATA_FILE).open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=object_versions.METADATA_FIELDS, delimiter="\t")
        w.writeheader()
        for v in versions:
            (d / f"v{v['version_id']}.txt").write_text(v["content"])
            w.writerow({
                "version_id": v["version_id"], "timestamp": v["timestamp"],
                "author": v["author"], "message": v["message"],
                "hash": mgr._compute_hash(v["content"]), "correlation_id": "",
            })


def write_source(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text)
    tmp.replace(path)


# ---------------------------------------------------------------- planning

def select(entries: list[dict], only: list[str], exclude: list[str]) -> list[dict]:
    def hit(e, pats):
        return any(fnmatch.fnmatch(e["object_id"], p) or fnmatch.fnmatch(e.get("path", ""), p) for p in pats)
    return [e for e in entries if (not only or hit(e, only)) and not (exclude and hit(e, exclude))]


def plan_object(old: dict, target: Target, object_id: str, overwrite: bool) -> dict:
    """Classify one object: create | identical | fill | conflict | error."""
    item = {"object_id": object_id, "state_keys": len(old["state"]),
            "versions": len(old["versions"]), "notes": []}
    try:
        target.source_path(object_id)
    except ValueError as exc:
        return {**item, "action": "error", "reason": str(exc)}
    for k, v in old["state"].items():
        prob = state_problem(k, encode_state_value(v))
        if prob:
            return {**item, "action": "error", "reason": prob}
        if isinstance(v, str) and expected_state({k: v})[k] != v:
            item["notes"].append(f"state {k!r}: string {v!r} reads back as a number here")
        if isinstance(v, (bool, dict, list)) or v is None:
            item["notes"].append(f"state {k!r}: {type(v).__name__} stored as JSON text")
    existing = target.existing_source(object_id)
    if existing is None:
        return {**item, "action": "create"}
    _, tsrc = existing
    tstate, tvers = target.state(object_id), target.versions(object_id)
    same_src = sha(tsrc) == sha(old["source"])
    want_state = expected_state(old["state"])
    state_ok = tstate == want_state
    old_hashes = [sha(v["content"]) for v in old["versions"]]
    t_hashes = [sha(v["content"]) for v in tvers]
    vers_ok = t_hashes == old_hashes
    if same_src and state_ok and vers_ok:
        return {**item, "action": "identical"}
    conflicts = []
    if not same_src:
        conflicts.append("source differs")
    if tstate and not state_ok:
        conflicts.append("state differs")
    if tvers and not vers_ok:
        conflicts.append("versions differ")
    if conflicts:
        return {**item, "action": "overwrite" if overwrite else "conflict", "reason": ", ".join(conflicts)}
    return {**item, "action": "fill", "reason": "source identical; filling missing state/versions"}


def apply_object(old: dict, target: Target, object_id: str, action: str) -> None:
    replace = action == "overwrite"
    existing = target.existing_source(object_id)
    write_source(existing[0] if existing else target.source_path(object_id), old["source"])
    new_state = {k: encode_state_value(v) for k, v in old["state"].items()}
    mgr = object_state.ObjectStateManager(object_id, target.data, load=False)
    if new_state or replace:
        mgr.update(new_state, after_set=(lambda s: [k for k in s if k not in new_state]) if replace else None)
    if old["versions"]:
        write_versions(target, object_id, old["versions"], replace=True)


def verify_object(server: OldServer, target: Target, object_id: str) -> list[str]:
    old = server.fetch(object_id)
    problems = []
    ex = target.existing_source(object_id)
    if ex is None:
        return ["missing in target"]
    if sha(ex[1]) != sha(old["source"]):
        problems.append("source hash differs")
    if target.state(object_id) != expected_state(old["state"]):
        problems.append("state differs")
    got = [(v["version_id"], sha(v["content"]), v["author"], v["message"], v["timestamp"]) for v in target.versions(object_id)]
    want = [(v["version_id"], sha(v["content"]), v["author"], v["message"], v["timestamp"]) for v in old["versions"]]
    if got != want:
        problems.append("versions differ")
    return problems


# ---------------------------------------------------------------- main

def read_auth(args) -> str | None:
    if args.auth_env:
        val = os.environ.get(args.auth_env)
        if not val:
            raise SystemExit(f"environment variable {args.auth_env} is empty or unset")
        return val.strip()
    if args.auth_file:
        return Path(args.auth_file).read_text().strip()
    return None


def main(argv=None, out=print) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--old-url", required=True)
    ap.add_argument("--auth-env", help="env var holding the full Authorization header value")
    ap.add_argument("--auth-file", help="file holding the full Authorization header value")
    ap.add_argument("--objects-dir", required=True)
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--apply", action="store_true", help="write (default is a dry run)")
    ap.add_argument("--overwrite", action="store_true", help="replace conflicting target objects")
    ap.add_argument("--only", action="append", default=[], metavar="GLOB")
    ap.add_argument("--exclude", action="append", default=[], metavar="GLOB")
    ap.add_argument("--report", default="migration-report.json")
    args = ap.parse_args(argv)

    server = OldServer(args.old_url, read_auth(args))
    target = Target(Path(args.objects_dir), Path(args.data_dir))
    try:
        entries = select(server.list_objects(), args.only, args.exclude)
    except FetchError as exc:
        out(f"error: {exc}")
        return 2
    out(f"{'APPLY' if args.apply else 'DRY RUN'}: {len(entries)} object(s) selected")

    plan, fetched = [], {}
    for e in entries:
        oid = e["object_id"]
        try:
            fetched[oid] = server.fetch(oid)
        except (FetchError, KeyError) as exc:
            plan.append({"object_id": oid, "action": "error", "reason": f"fetch failed: {exc}",
                         "state_keys": 0, "versions": 0, "notes": []})
            continue
        item = plan_object(fetched[oid], target, oid, args.overwrite)
        item["path"] = e.get("path")
        item["owner"] = e.get("owner")
        plan.append(item)
    for p in plan:
        extra = f"  ({p['reason']})" if p.get("reason") else ""
        out(f"  {p['action']:<9} {p['object_id']}  state_keys={p['state_keys']} versions={p['versions']}{extra}")
        for n in p["notes"]:
            out(f"            note: {n}")

    counts: dict[str, int] = {}
    for p in plan:
        counts[p["action"]] = counts.get(p["action"], 0) + 1
    out("summary: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))

    report = {"apply": args.apply, "old_url": args.old_url, "plan": plan, "verify": None}
    rc = 0
    if args.apply:
        for p in plan:
            if p["action"] in ("create", "fill", "overwrite"):
                apply_object(fetched[p["object_id"]], target, p["object_id"], p["action"])
        out("verifying ...")
        results = {}
        for p in plan:
            if p["action"] in ("create", "fill", "overwrite", "identical"):
                try:
                    results[p["object_id"]] = verify_object(server, target, p["object_id"])
                except FetchError as exc:
                    results[p["object_id"]] = [f"verify fetch failed: {exc}"]
        bad = {k: v for k, v in results.items() if v}
        out(f"verified {len(results)} object(s): {len(results) - len(bad)} match, {len(bad)} mismatch")
        for k, v in bad.items():
            out(f"  MISMATCH {k}: {'; '.join(v)}")
        report["verify"] = results
        if bad:
            rc = 1
    if counts.get("error"):
        rc = rc or 1
    Path(args.report).write_text(json.dumps(report, indent=2))
    out(f"report written to {args.report}")
    return rc


if __name__ == "__main__":
    sys.exit(main())

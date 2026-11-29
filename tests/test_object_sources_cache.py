"""iter_object_sources keeps its listing only while the directories prove it current.

The listing is a recursive glob (about 16 ms on a 57-package install) that
ran on every page routed through the site_routes table. It is now re-used
while every directory it walked still has the same stat. The server is not
the only writer of object files (other workers, the daemon, the package
installer, an operator's editor), so nothing here relies on being told about
a write: every test changes the disk directly and asks again.

`_list_object_sources` is the uncached listing, unchanged from before the
cache existed, so it is the oracle throughout.
"""

import os
import random
import shutil
import threading
import time
from pathlib import Path

import pytest

import object_namespace
from object_namespace import iter_object_sources, resolve_object_id

SOURCE = "def GET(request):\n    return {}\n"


def write(path: Path, text: str = SOURCE) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def settle() -> None:
    """Wait until a listing taken now may be kept (see _SOURCES_CACHE_RACY_NS)."""
    time.sleep(object_namespace._SOURCES_CACHE_RACY_NS / 1e9 + 0.03)


def ids(root: Path) -> list[str]:
    return [source.object_id for source in iter_object_sources([root])]


def uncached(root: Path) -> list:
    return object_namespace._list_object_sources([root], object_namespace.get_override_root())


@pytest.fixture
def listings(monkeypatch):
    """Counts real directory listings, so a test can tell a re-used listing
    from a fresh one."""
    calls = []
    real = object_namespace._list_object_sources

    def counting(roots, override_root):
        calls.append(1)
        return real(roots, override_root)

    monkeypatch.setattr(object_namespace, "_list_object_sources", counting)
    return calls


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "objects"
    write(root / "site" / "home.py")
    write(root / "site" / "about.py")
    write(root / "action" / "nav_entries.py")
    write(root / "deep" / "er" / "thing.py")
    write(root / "users" / "42" / "deals.py")
    write(root / "rootlevel.py")
    return root


def test_a_settled_tree_is_listed_once_and_every_caller_gets_its_own_list(root, listings):
    settle()
    first = iter_object_sources([root])
    assert len(listings) == 1
    second = iter_object_sources([root])
    third = iter_object_sources([root])
    assert len(listings) == 1, "an unchanged tree must not be listed again"
    assert first == second == third
    assert first is not second and second is not third
    assert [s.object_id for s in first] == [
        "action_nav_entries", "deep_er_thing", "rootlevel", "site_about", "site_home", "u_42_deals",
    ]
    # The cache must not hand out its own list: a caller that sorts or
    # filters in place would otherwise change what the next request sees.
    expected = list(first)
    first.clear()  # the list the listing call itself returned
    second.clear()
    third.reverse()
    assert iter_object_sources([root]) == expected
    assert len(listings) == 1


def test_the_cached_listing_is_what_an_uncached_listing_returns(root):
    settle()
    assert iter_object_sources([root]) == uncached(root)
    assert iter_object_sources([root]) == uncached(root)


def test_an_object_file_created_is_in_the_next_listing(root, listings):
    """Installing a package, or an operator dropping a file in, with no
    hook into this process."""
    settle()
    assert "site_new" not in ids(root)
    write(root / "site" / "new.py")
    assert "site_new" in ids(root)
    assert iter_object_sources([root]) == uncached(root)


def test_an_object_file_deleted_is_gone_from_the_next_listing(root):
    settle()
    assert "site_about" in ids(root)
    (root / "site" / "about.py").unlink()
    assert "site_about" not in ids(root)
    assert resolve_object_id("site_about", [root]) is None


def test_an_object_file_renamed_is_seen_under_its_new_name(root):
    settle()
    assert "site_about" in ids(root)
    (root / "site" / "about.py").rename(root / "site" / "contact.py")
    listed = ids(root)
    assert "site_about" not in listed and "site_contact" in listed


def test_a_file_in_a_new_directory_is_in_the_next_listing(root):
    """The new directory was not walked when the listing was taken; its
    parent's stat is what gives it away."""
    settle()
    ids(root)
    write(root / "webhook" / "stripe.py")
    assert "webhook_stripe" in ids(root)
    settle()
    ids(root)
    write(root / "deep" / "er" / "est" / "leaf.py")
    assert "deep_er_est_leaf" in ids(root)
    settle()
    ids(root)
    write(root / "users" / "7" / "ledger.py")
    assert "u_7_ledger" in ids(root)


def test_a_file_created_deep_in_an_existing_directory_is_in_the_next_listing(root):
    settle()
    ids(root)
    write(root / "deep" / "er" / "other.py")
    assert "deep_er_other" in ids(root)


def test_a_removed_directory_takes_its_objects_out_of_the_next_listing(root):
    settle()
    assert "deep_er_thing" in ids(root)
    shutil.rmtree(root / "deep")
    assert "deep_er_thing" not in ids(root)
    assert iter_object_sources([root]) == uncached(root)


def test_a_deep_object_resolves_and_stops_resolving_with_its_file(root):
    """resolve_object_id falls back to the listing for an id whose path is
    not the conventional one. A stale listing there serves a page for an
    object that was removed, or 404s one that was just installed."""
    settle()
    assert resolve_object_id("deep_er_thing", [root]) == root / "deep" / "er" / "thing.py"
    assert resolve_object_id("deep_er_fresh", [root]) is None
    write(root / "deep" / "er" / "fresh.py")
    assert resolve_object_id("deep_er_fresh", [root]) == root / "deep" / "er" / "fresh.py"
    (root / "deep" / "er" / "thing.py").unlink()
    assert resolve_object_id("deep_er_thing", [root]) is None


def test_two_changes_in_the_same_instant_are_both_seen(root, listings):
    """The racy window: a listing taken right after a change is not kept,
    because a second change inside the filesystem's timestamp granularity
    would leave the directory's stat exactly as it was."""
    settle()
    ids(root)
    write(root / "site" / "one.py")
    before = len(listings)
    assert "site_one" in ids(root)
    assert "site_one" in ids(root)
    assert len(listings) == before + 2, "a listing taken inside the racy window must not be re-used"
    write(root / "site" / "two.py")
    listed = ids(root)
    assert "site_two" in listed
    (root / "site" / "one.py").unlink()
    assert "site_one" not in ids(root)
    assert len(listings) == before + 4
    settle()
    ids(root)
    again = len(listings)
    ids(root)
    assert len(listings) == again, "once the tree has settled the listing is kept again"


def test_a_tree_holding_a_symlink_is_never_cached(root, listings, tmp_path):
    """What a link resolves to is decided outside the directories walked,
    so no stat of them can vouch for the listing."""
    outside = write(tmp_path / "elsewhere" / "linked.py")
    os.symlink(outside, root / "site" / "linked.py")
    settle()
    for _ in range(3):
        assert iter_object_sources([root]) == uncached(root)
    assert len(listings) == 6  # 3 here + 3 from the oracle: none re-used


def test_a_root_swapped_for_another_directory_is_listed_afresh(root, tmp_path):
    settle()
    assert "site_home" in ids(root)
    other = tmp_path / "other"
    write(other / "billing" / "run.py")
    settle()
    root.rename(tmp_path / "old-objects")
    other.rename(root)
    assert ids(root) == ["billing_run"]


def test_a_root_swapped_for_a_directory_with_the_same_times_is_told_apart_by_inode(tmp_path, monkeypatch):
    """On a filesystem with coarse timestamps two directories can carry the
    same mtime and ctime. Simulated here by reporting fixed times for every
    directory, which leaves inode and device as the only difference."""
    first = tmp_path / "first"
    second = tmp_path / "second"
    write(first / "site" / "in_first.py")
    write(second / "site" / "in_second.py")
    root = tmp_path / "objects"

    class FixedTimes:
        def __getattr__(self, name):
            return getattr(os, name)

        def stat(self, path, **kwargs):
            real = os.stat(path, **kwargs)

            class Info:
                st_mode, st_ino, st_dev = real.st_mode, real.st_ino, real.st_dev
                st_mtime_ns = st_ctime_ns = 1_000_000_000

            return Info

    monkeypatch.setattr(object_namespace, "os", FixedTimes())
    first.rename(root)
    assert ids(root) == ["site_in_first"]
    assert ids(root) == ["site_in_first"]
    root.rename(first)
    second.rename(root)
    assert ids(root) == ["site_in_second"]


def test_a_missing_root_lists_nothing_until_it_exists(tmp_path):
    root = tmp_path / "objects"
    assert ids(root) == []
    settle()
    assert ids(root) == []
    write(root / "site" / "home.py")
    assert ids(root) == ["site_home"]
    shutil.rmtree(root)
    assert ids(root) == []


def test_a_relative_root_follows_the_working_directory(tmp_path, monkeypatch):
    """Roots default to the relative path "objects". Two directories of
    that name must never share a listing."""
    write(tmp_path / "a" / "objects" / "site" / "in_a.py")
    write(tmp_path / "b" / "objects" / "site" / "in_b.py")
    settle()
    monkeypatch.chdir(tmp_path / "a")
    assert [s.object_id for s in iter_object_sources([Path("objects")])] == ["site_in_a"]
    assert [s.object_id for s in iter_object_sources([Path("objects")])] == ["site_in_a"]
    monkeypatch.chdir(tmp_path / "b")
    assert [s.object_id for s in iter_object_sources([Path("objects")])] == ["site_in_b"]


def test_the_override_root_setting_is_part_of_what_is_cached(root, tmp_path, monkeypatch):
    """`kind` depends on DBBASIC_OVERRIDES_DIR, and a handler under the
    override root never fires (AGENTS.md), so a listing taken under one
    setting must not answer for another."""
    overrides = tmp_path / "overrides"
    write(overrides / "site" / "home.py")
    settle()
    monkeypatch.delenv(object_namespace.OVERRIDES_DIR_ENV, raising=False)
    assert {s.kind for s in iter_object_sources([overrides])} == {"system"}
    monkeypatch.setenv(object_namespace.OVERRIDES_DIR_ENV, str(overrides))
    assert {s.kind for s in iter_object_sources([overrides])} == {"override"}
    assert [s.kind for s in iter_object_sources()][0] == "override"
    monkeypatch.delenv(object_namespace.OVERRIDES_DIR_ENV)
    assert {s.kind for s in iter_object_sources([overrides])} == {"system"}


def test_a_directory_whose_mtime_is_set_back_after_a_change_is_still_noticed(root):
    """rsync -a and tar restore directory mtimes. ctime cannot be set, so
    it is in the signature."""
    settle()
    ids(root)
    before = os.stat(root / "site")
    write(root / "site" / "restored.py")
    os.utime(root / "site", ns=(before.st_atime_ns, before.st_mtime_ns))
    assert os.stat(root / "site").st_mtime_ns == before.st_mtime_ns
    assert "site_restored" in ids(root)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
def test_a_directory_made_unreadable_drops_out_like_an_uncached_listing(root):
    settle()
    assert "deep_er_thing" in ids(root)
    os.chmod(root / "deep" / "er", 0)
    try:
        assert iter_object_sources([root]) == uncached(root)
    finally:
        os.chmod(root / "deep" / "er", 0o755)
    assert "deep_er_thing" in ids(root)


def test_a_random_run_of_changes_never_disagrees_with_an_uncached_listing(tmp_path):
    """Create, delete, rename, add and remove directories, sometimes inside
    the racy window and sometimes after the tree has settled, and compare
    with the uncached listing after every step."""
    rng = random.Random(20261128)
    root = tmp_path / "objects"
    write(root / "site" / "home.py")
    dirs = ["site", "action", "deep/er", "users/3", "hook", "webhook/in"]
    names = ["a", "b", "c", "d"]
    for step in range(120):
        directory = root / rng.choice(dirs)
        target = directory / f"{rng.choice(names)}.py"
        move = rng.random()
        if move < 0.45:
            write(target)
        elif move < 0.70:
            target.unlink(missing_ok=True)
        elif move < 0.82 and target.exists():
            target.rename(directory / f"{rng.choice(names)}.py")
        elif move < 0.90:
            shutil.rmtree(directory, ignore_errors=True)
        if rng.random() < 0.12:
            settle()
        assert iter_object_sources([root]) == uncached(root), f"step {step}"
        if rng.random() < 0.5:
            assert iter_object_sources([root]) == uncached(root), f"step {step} (second look)"


def test_listing_from_several_threads_while_files_come_and_go(root):
    """Threaded workers share the cache. No listing may raise, name a file
    that never existed, or miss one that was there the whole time; and the
    last word must be the truth."""
    stop = threading.Event()
    problems: list[str] = []
    stable = {"action_nav_entries", "deep_er_thing", "rootlevel", "site_about", "site_home", "u_42_deals"}
    churn = {f"hook_t{n}" for n in range(8)}

    def reader() -> None:
        while not stop.is_set():
            try:
                seen = {source.object_id for source in iter_object_sources([root])}
            except Exception as exc:  # noqa: BLE001
                problems.append(repr(exc))
                return
            if not stable <= seen or not seen <= stable | churn:
                problems.append(f"impossible listing: {sorted(seen)}")
                return

    def writer() -> None:
        for round_ in range(40):
            name = f"t{round_ % 8}"
            write(root / "hook" / f"{name}.py")
            if round_ % 3 == 0:
                time.sleep(0.07)
            (root / "hook" / f"{name}.py").unlink()

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for thread in threads:
        thread.start()
    writer()
    stop.set()
    for thread in threads:
        thread.join()
    assert problems == []
    assert {s.object_id for s in iter_object_sources([root])} == stable
    settle()
    assert {s.object_id for s in iter_object_sources([root])} == stable

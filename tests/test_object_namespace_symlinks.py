"""Symlink containment in object source listing and lookup.

The listing resolves each root once per call and each file on its own, and
the lookup skips missing candidates before resolving them. These tests pin
that a source file reached through a link that leaves its root is still
refused, including a link swapped in after an earlier call had answered,
and that a root changed through the environment is honoured on the next call.
"""

import os
from pathlib import Path

import object_namespace


def write_object(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("def GET(request):\n    return {'status': 'ok'}\n")
    return path


def listed_ids(roots):
    return [source.object_id for source in object_namespace.iter_object_sources(roots)]


def test_file_link_out_of_root_is_not_listed_or_resolved(tmp_path):
    root = tmp_path / "objects"
    write_object(root / "basics" / "counter.py")
    outside = write_object(tmp_path / "elsewhere" / "evil.py")
    (root / "basics" / "evil.py").symlink_to(outside)

    assert listed_ids([root]) == ["basics_counter"]
    assert object_namespace.resolve_object_id("basics_evil", [root]) is None


def test_link_swapped_in_after_first_answer_is_still_refused(tmp_path):
    root = tmp_path / "objects"
    write_object(root / "basics" / "counter.py")
    target = root / "basics" / "evil.py"
    write_object(target)

    assert listed_ids([root]) == ["basics_counter", "basics_evil"]
    assert object_namespace.resolve_object_id("basics_evil", [root]) == target

    outside = write_object(tmp_path / "elsewhere" / "evil.py")
    target.unlink()
    target.symlink_to(outside)

    assert listed_ids([root]) == ["basics_counter"]
    assert object_namespace.resolve_object_id("basics_evil", [root]) is None


def test_directory_link_out_of_root_is_not_listed_or_resolved(tmp_path):
    root = tmp_path / "objects"
    write_object(root / "basics" / "counter.py")
    write_object(tmp_path / "elsewhere" / "evil.py")
    (root / "loot").symlink_to(tmp_path / "elsewhere", target_is_directory=True)

    assert object_namespace.resolve_object_id("loot_evil", [root]) is None
    assert "loot_evil" not in listed_ids([root])


def test_root_reached_through_a_link_still_lists_its_own_files(tmp_path):
    real_root = tmp_path / "real_objects"
    write_object(real_root / "basics" / "counter.py")
    linked_root = tmp_path / "objects"
    linked_root.symlink_to(real_root, target_is_directory=True)

    assert listed_ids([linked_root]) == ["basics_counter"]
    assert (
        object_namespace.resolve_object_id("basics_counter", [linked_root])
        == linked_root / "basics" / "counter.py"
    )


def test_root_changed_through_environment_is_used_on_next_call(tmp_path, monkeypatch):
    first = tmp_path / "first"
    second = tmp_path / "second"
    write_object(first / "basics" / "counter.py")
    write_object(second / "basics" / "timer.py")

    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(first))
    monkeypatch.delenv("DBBASIC_OVERRIDES_DIR", raising=False)
    assert listed_ids(None) == ["basics_counter"]
    assert object_namespace.resolve_object_id("basics_counter") == first / "basics" / "counter.py"

    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(second))
    assert listed_ids(None) == ["basics_timer"]
    assert object_namespace.resolve_object_id("basics_counter") is None
    assert object_namespace.resolve_object_id("basics_timer") == second / "basics" / "timer.py"


def test_root_link_retargeted_between_calls_follows_the_new_target(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    write_object(first / "basics" / "counter.py")
    write_object(second / "basics" / "timer.py")
    root = tmp_path / "objects"
    root.symlink_to(first, target_is_directory=True)

    assert listed_ids([root]) == ["basics_counter"]

    root.unlink()
    os.symlink(second, root, target_is_directory=True)

    assert listed_ids([root]) == ["basics_timer"]
    assert object_namespace.resolve_object_id("basics_counter", [root]) is None
    assert object_namespace.resolve_object_id("basics_timer", [root]) == root / "basics" / "timer.py"

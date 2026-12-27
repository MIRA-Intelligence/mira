import json
from unittest.mock import patch
from pathlib import Path

import pytest

from mira_engine.projects import (
    ProjectDirectoryExistsError,
    ProjectRegistry,
    slugify_project_id,
    validate_project_id,
)


def test_project_registry_persists_custom_project_dir(tmp_path: Path) -> None:
    workspace_file = tmp_path / ".mira" / "workspace.json"
    legacy_index = tmp_path / ".mira" / "ui" / "project-dirs.json"
    projects_root = tmp_path / "default-projects"
    chosen_parent = tmp_path / "chosen"

    registry = ProjectRegistry(
        projects_root,
        workspace_path=workspace_file,
        legacy_index_path=legacy_index,
    )
    ref = registry.create_project(
        project_id="my-study",
        display_name="My Study",
        project_parent_dir=chosen_parent,
    )

    assert ref.project_id == "my-study"
    assert ref.project_dir == (chosen_parent / "my-study").resolve()
    assert (ref.project_dir / ".mira" / "project.json").is_file()

    payload = json.loads(workspace_file.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["projects"][0]["id"] == "my-study"
    assert payload["projects"][0]["project_dir"] == str(ref.project_dir)

    restarted = ProjectRegistry(
        projects_root,
        workspace_path=workspace_file,
        legacy_index_path=legacy_index,
    )
    assert restarted.resolve("my-study").project_dir == ref.project_dir


def test_project_registry_can_hide_legacy_project_without_deleting_files(tmp_path: Path) -> None:
    workspace_file = tmp_path / ".mira" / "workspace.json"
    legacy_index = tmp_path / ".mira" / "ui" / "project-dirs.json"
    projects_root = tmp_path / "default-projects"
    project_dir = projects_root / "PRJ-HIDE"
    project_dir.mkdir(parents=True)

    registry = ProjectRegistry(
        projects_root,
        workspace_path=workspace_file,
        legacy_index_path=legacy_index,
    )
    assert [ref.project_id for ref in registry.list_projects()] == ["PRJ-HIDE"]

    registry.drop_project_dir_registration("PRJ-HIDE", hide=True)

    assert project_dir.is_dir()
    assert registry.list_projects() == []

    restarted = ProjectRegistry(
        projects_root,
        workspace_path=workspace_file,
        legacy_index_path=legacy_index,
    )
    assert restarted.list_projects() == []

    restarted.register_project_dir("PRJ-HIDE", project_dir)
    assert [ref.project_id for ref in restarted.list_projects()] == ["PRJ-HIDE"]


def test_project_registry_merges_updates_from_stale_instances(tmp_path: Path) -> None:
    workspace_file = tmp_path / ".mira" / "workspace.json"
    legacy_index = tmp_path / ".mira" / "ui" / "project-dirs.json"
    projects_root = tmp_path / "default-projects"
    project_a = tmp_path / "external" / "a"
    project_b = tmp_path / "external" / "b"
    project_a.mkdir(parents=True)
    project_b.mkdir(parents=True)

    first = ProjectRegistry(
        projects_root,
        workspace_path=workspace_file,
        legacy_index_path=legacy_index,
    )
    second = ProjectRegistry(
        projects_root,
        workspace_path=workspace_file,
        legacy_index_path=legacy_index,
    )

    first.register_project_dir("a", project_a)
    second.register_project_dir("b", project_b)

    payload = json.loads(workspace_file.read_text(encoding="utf-8"))
    assert {project["id"] for project in payload["projects"]} == {"a", "b"}
    assert set(json.loads(legacy_index.read_text(encoding="utf-8"))) == {"a", "b"}


def test_project_registry_concurrent_delete_is_not_resurrected(tmp_path: Path) -> None:
    workspace_file = tmp_path / ".mira" / "workspace.json"
    legacy_index = tmp_path / ".mira" / "ui" / "project-dirs.json"
    projects_root = tmp_path / "default-projects"
    project_a = tmp_path / "external" / "a"
    project_b = tmp_path / "external" / "b"
    project_a.mkdir(parents=True)
    project_b.mkdir(parents=True)

    seed = ProjectRegistry(
        projects_root,
        workspace_path=workspace_file,
        legacy_index_path=legacy_index,
    )
    seed.register_project_dir("a", project_a)
    stale = ProjectRegistry(
        projects_root,
        workspace_path=workspace_file,
        legacy_index_path=legacy_index,
    )
    remover = ProjectRegistry(
        projects_root,
        workspace_path=workspace_file,
        legacy_index_path=legacy_index,
    )

    remover.drop_project_dir_registration("a")
    stale.register_project_dir("b", project_b)

    payload = json.loads(workspace_file.read_text(encoding="utf-8"))
    assert {project["id"] for project in payload["projects"]} == {"b"}


def test_project_registry_supports_unicode_project_names(tmp_path: Path) -> None:
    registry = ProjectRegistry(
        tmp_path / "default",
        workspace_path=tmp_path / "workspace.json",
        legacy_index_path=tmp_path / "index.json",
    )

    ref = registry.create_project(
        project_id="医学影像项目",
        display_name="医学影像项目",
    )

    assert ref.project_id == "医学影像项目"
    assert ref.project_dir.name == "医学影像项目"


def test_project_id_validation_rejects_path_separators() -> None:
    with pytest.raises(ValueError):
        validate_project_id("../outside")

    with pytest.raises(ValueError):
        validate_project_id("alpha:ui:PRJ-X")


def test_slugify_project_id_preserves_readable_name() -> None:
    assert slugify_project_id("  Lung CT Baseline  ") == "lung-ct-baseline"
    assert slugify_project_id("医学影像 项目") == "医学影像-项目"
    assert slugify_project_id("Alpha: Beta") == "alpha-beta"


@pytest.mark.parametrize("with_files", [False, True])
def test_existing_directory_requires_confirmation_and_preserves_files(tmp_path: Path, with_files: bool) -> None:
    registry = ProjectRegistry(
        tmp_path / "projects",
        workspace_path=tmp_path / "workspace.json",
        legacy_index_path=tmp_path / "index.json",
    )
    target = tmp_path / "chosen" / "study"
    target.mkdir(parents=True)
    if with_files:
        (target / "data").mkdir()
        (target / "data" / "scan.nii.gz").write_bytes(b"original scan\x00\xff")
        (target / "notes.md").write_text("User research notes")
        (target / ".mira").mkdir()
        (target / ".mira" / "user-notes.txt").write_text("Keep hidden files too")
    before = {p.relative_to(target): p.read_bytes() for p in target.rglob("*") if p.is_file()}

    with pytest.raises(ProjectDirectoryExistsError) as error:
        registry.create_project(project_id="study", display_name="Study", project_parent_dir=target.parent)
    assert error.value.project_dir == target
    assert not registry.workspace_path.exists()
    assert not (target / ".mira" / "project.json").exists()

    ref = registry.create_project(
        project_id="study", display_name="Study", project_parent_dir=target.parent,
        allow_existing_dir=True,
    )
    assert ref.project_dir == target
    assert all((target / path).read_bytes() == data for path, data in before.items())
    restarted = ProjectRegistry(
        registry.projects_root,
        workspace_path=registry.workspace_path,
        legacy_index_path=registry.legacy_index_path,
    )
    assert restarted.resolve("study").project_dir == target
    with pytest.raises(ProjectDirectoryExistsError):
        restarted.create_project(project_id="study", display_name="Study", project_dir=target)
    reopened = restarted.create_project(
        project_id="study", display_name="Study", project_dir=target, allow_existing_dir=True,
    )
    assert reopened.project_dir == target
    assert len(restarted.list_projects()) == 1
    assert all((target / path).read_bytes() == data for path, data in before.items())


def test_reusing_directory_does_not_overwrite_another_projects_metadata(tmp_path: Path) -> None:
    registry = ProjectRegistry(tmp_path / "projects", workspace_path=tmp_path / "workspace.json",
                               legacy_index_path=tmp_path / "index.json")
    target = tmp_path / "chosen" / "study"
    meta_path = target / ".mira" / "project.json"
    meta_path.parent.mkdir(parents=True)
    original = b'{"id": "another-project", "display_name": "Original"}'
    meta_path.write_bytes(original)
    with pytest.raises(FileExistsError):
        registry.create_project(project_id="study", display_name="Study", project_dir=target,
                                allow_existing_dir=True)
    assert meta_path.read_bytes() == original
    assert not registry.workspace_path.exists()


def test_reusing_directory_rejects_a_regular_file(tmp_path: Path) -> None:
    registry = ProjectRegistry(tmp_path / "projects", workspace_path=tmp_path / "workspace.json",
                               legacy_index_path=tmp_path / "index.json")
    target = tmp_path / "study"
    target.write_bytes(b"keep this file")
    with pytest.raises(FileExistsError):
        registry.create_project(project_id="study", display_name="Study", project_dir=target,
                                allow_existing_dir=True)
    assert target.read_bytes() == b"keep this file"


def test_register_project_dir_is_a_no_op_when_already_registered(tmp_path: Path) -> None:
    workspace_file = tmp_path / ".mira" / "workspace.json"
    legacy_index = tmp_path / ".mira" / "ui" / "project-dirs.json"
    registry = ProjectRegistry(
        tmp_path / "projects",
        workspace_path=workspace_file,
        legacy_index_path=legacy_index,
    )
    ref = registry.create_project(project_id="again", display_name="Again")
    before = workspace_file.stat().st_mtime_ns

    with patch.object(ProjectRegistry, "save", side_effect=AssertionError("must not persist")):
        with patch.object(ProjectRegistry, "save_legacy_index", side_effect=AssertionError("must not persist")):
            same = registry.register_project_dir("again", ref.project_dir)

    assert same.project_dir == ref.project_dir
    assert workspace_file.stat().st_mtime_ns == before


def test_discovery_recovers_moved_project_by_metadata_and_respects_removal(tmp_path: Path) -> None:
    root = tmp_path / "G" / "MIRA_data"
    moved = root / "projects" / "renamed"
    meta = moved / ".mira" / "project.json"
    meta.parent.mkdir(parents=True)
    meta.write_text(json.dumps({
        "id": "original", "project_dir": "D:/old/original", "display_name": "原始项目",
        "knowledge_bases": ["papers"], "agent_profile": "research",
    }), encoding="utf-8")
    unrelated = root / "original"
    unrelated.mkdir()
    workspace = tmp_path / "workspace.json"
    index = tmp_path / "project-dirs.json"

    registry = ProjectRegistry(root, workspace_path=workspace, legacy_index_path=index)
    [ref] = registry.list_projects()
    assert ref.project_id == "original"
    assert ref.metadata["display_name"] == "原始项目"
    assert ref.metadata["knowledge_bases"] == ["papers"]
    assert registry.resolve("original").project_dir == moved.resolve()
    with pytest.raises(FileNotFoundError):
        registry.resolve("renamed")
    with pytest.raises(ValueError):
        registry.resolve("renamed", create=True)
    assert json.loads(meta.read_text(encoding="utf-8"))["id"] == "original"
    assert not (unrelated / ".mira").exists()
    assert json.loads(index.read_text(encoding="utf-8")) == {"original": str(moved.resolve())}
    with patch.object(registry, "save", side_effect=AssertionError("unexpected reindex")):
        assert registry.list_projects() == [ref]

    registry.drop_project_dir_registration("original", hide=True)
    # A stale legacy index must not undo the user's removal on restart.
    index.write_text(json.dumps({"original": str(moved)}), encoding="utf-8")
    restarted = ProjectRegistry(root, workspace_path=workspace, legacy_index_path=index)
    assert restarted.list_projects() == []
    assert meta.is_file()


def test_v050_projects_beside_empty_projects_folder_survive_reindex(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    for directory in (".mira", "chats", "cron", "logs", "memory", "projects", "skills", "PRJ-0001"):
        (root / directory).mkdir(parents=True)
    (root / "helper.py").write_text("# not a project")
    expected = {
        "PRJ-0002": "PRJ-0002-中文研究",
        "PRJ-0003-示例": "PRJ-0003-示例",
        "2027测试-study": "2027测试-study",
    }
    for project_id, folder in expected.items():
        marker = root / folder / ".mira" / "project.json"
        marker.parent.mkdir(parents=True)
        marker.write_text(json.dumps({
            "schema_version": 1, "id": project_id, "display_name": folder,
            "project_dir": str(root / folder),
        }, ensure_ascii=False), encoding="utf-8")
    expected["PRJ-0001"] = "PRJ-0001"  # Predates project.json.
    for _ in range(2):  # First open with a fresh profile, then restart.
        registry = ProjectRegistry(root, workspace_path=tmp_path / "workspace.json",
                                   legacy_index_path=tmp_path / "project-dirs.json")
        assert {p.project_id: p.project_dir for p in registry.list_projects()} == {
            key: (root / folder).resolve() for key, folder in expected.items()
        }
        for key, folder in expected.items():
            assert registry.resolve(key).metadata["display_name"] == folder
        assert not list((root / "projects").iterdir())


def test_discovery_ignores_unmarked_invalid_and_nested_directories(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    (root / "projects" / "data").mkdir(parents=True)
    for name, data in [
        ("broken", b"{"), ("bad-encoding", b"\xff"), ("missing", b"{}"),
        ("invalid", b'{"id":"../escape"}'), ("wrong-type", b'{"id":123}'),
        ("chats/chat-1", b'{"id":"chat-1"}'),
    ]:
        marker = root / name / ".mira" / "project.json"
        marker.parent.mkdir(parents=True)
        marker.write_bytes(data)
    registry = ProjectRegistry(root, workspace_path=tmp_path / "workspace.json",
                               legacy_index_path=tmp_path / "index.json")
    assert registry.list_projects() == []
    assert not (root / "projects" / "data" / ".mira").exists()
    assert (root / "broken" / ".mira" / "project.json").read_bytes() == b"{"


def test_discovery_skips_links_to_external_project_metadata(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    outside = tmp_path / "outside"
    marker = outside / ".mira" / "project.json"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b'{"id":"outside"}')
    (root / "nested").mkdir(parents=True)
    try:
        (root / "projects").symlink_to(tmp_path, target_is_directory=True)
        (root / "link").symlink_to(outside, target_is_directory=True)
        (root / "nested" / ".mira").symlink_to(marker.parent, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    registry = ProjectRegistry(root, workspace_path=tmp_path / "workspace.json",
                               legacy_index_path=tmp_path / "index.json")
    assert registry.list_projects() == []
    assert marker.read_bytes() == b'{"id":"outside"}'

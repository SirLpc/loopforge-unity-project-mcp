import json

import pytest

from conftest import git


SCRIPT = "a1" * 16
PREFAB = "b2" * 16
ASSEMBLY = "c3" * 16
UNKNOWN = "d4" * 16
BUILTIN = "0000000000000000f000000000000000"
STORE = "client/Assets/Prefabs/Store.prefab"
SCRIPT_PATH = "client/Assets/Scripts/InventoryManager.cs"
ASSEMBLY_PATH = "client/Assets/Scripts/Shared.asmdef"
ANIMATION = "client/Assets/Animations/Walk.Anim"
CONTROLLER = "client/Packages/com.test.local/Walk.controller"
RAW_ANIMATION = "client/Assets/Animations/Raw.anim"
LFS_CONTROLLER = "client/Assets/Animations/Pointer.controller"
PLAIN_CONTROLLER = "client/Assets/Animations/Plain.controller"


@pytest.fixture
def asset_project(settings, reference):
    from unity_project_mcp.project import Project

    paths = {
        STORE: (
            "%YAML 1.1\n--- !u!114 &8123456789012345\nMonoBehaviour:\n"
            f"  m_Script: {{fileID : 11500000, guid : {SCRIPT}, type : 3}}\n"
            f"  m_Unknown: {{fileID: -400,\n    guid: {UNKNOWN}, type: 3}}\n"
            f"  m_Material: {{fileID: 123, guid: {BUILTIN}, type: 0}}\n"
            "  m_Local: {fileID: 8123456789012345}\n  m_Unbound: {fileID: 17}\n  m_Empty: {fileID: 0}\n"
            f"  # m_Comment: {{fileID: 9, guid: {SCRIPT}, type: 3}}\n"
            f"  m_String: \"{{fileID: 8, guid: {SCRIPT}, type: 3}}\"\n"
        ),
        ANIMATION: (
            "%YAML 1.1\n--- !u!74 &7400000\nAnimationClip:\n  m_Name: WalkFixture\n"
            f"  m_Script: {{fileID: 11500000, guid: {SCRIPT}, type: 3}}\n"
        ),
        CONTROLLER: (
            "%YAML 1.1\n--- !u!91 &9100000\nAnimatorController:\n  m_Name: WalkFixture\n"
            f"  m_Script: {{fileID: 11500000, guid: {SCRIPT}, type: 3}}\n"
        ),
        RAW_ANIMATION: f"WalkFixture {{fileID: 1, guid: {SCRIPT}}}\n".encode() + b"\x00\xff",
        LFS_CONTROLLER: f"version https://git-lfs.github.com/spec/v1\noid sha256:{'0' * 64}\nsize 2000000\n",
        PLAIN_CONTROLLER: "plain text fixture\n",
        STORE + ".meta": f"fileFormatVersion: 2\nguid: {PREFAB}\n",
        SCRIPT_PATH + ".meta": f"fileFormatVersion: 2\nguid: {SCRIPT}\nMonoImporter:\n",
        ASSEMBLY_PATH: json.dumps({"name": "Game.Shared"}),
        ASSEMBLY_PATH + ".meta": f"fileFormatVersion: 2\nguid: {ASSEMBLY}\n",
        "client/Assets/Scripts/Main.asmdef": json.dumps({
            "name": "Game.Main", "references": ["Game.Shared", f"GUID:{ASSEMBLY}", "Missing.Assembly"],
            "includePlatforms": ["Editor"], "excludePlatforms": [], "defineConstraints": ["UNITY_EDITOR"],
        }),
        "client/Packages/com.test.local/UseShared.asmref": json.dumps({"reference": f"GUID:{ASSEMBLY}"}),
        "client/Packages/com.test.local/Sample.asset": "%YAML 1.1\n--- !u!1 &1\n",
        "client/Packages/com.test.local/Sample.asset.meta": f"fileFormatVersion: 2\nguid: {'e5' * 16}\n",
        "server/Other.asset": f"%YAML 1.1\n--- !u!1 &1\n  m_Script: {{fileID: 1, guid: {SCRIPT}}}\n",
        "server/Other.asset.meta": f"fileFormatVersion: 2\nguid: {UNKNOWN}\n",
    }
    for rel, value in paths.items():
        target = reference / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(value.encode() if isinstance(value, str) else value)
    git(reference, "add", "--", *paths)
    git(reference, "commit", "-qm", "Add Unity asset references")
    return Project(settings)


def invoke(project, name, **arguments):
    result = project.invoke(name, **arguments)
    assert result["success"], result
    return result


def test_reverse_asset_scan_returns_matches_before_timeout(asset_project, monkeypatch):
    from unity_project_mcp.errors import ProjectError

    grep_files = asset_project.git.grep_files

    def interrupted_grep(*args, **kwargs):
        yield from grep_files(*args, **kwargs)
        raise ProjectError("SEARCH_TIMEOUT", "Search interrupted")

    monkeypatch.setattr(asset_project.git, "grep_files", interrupted_grep)
    result = invoke(asset_project, "get_asset_references", path=SCRIPT_PATH, direction="reverse", source_path=STORE)
    assert result["meta"]["truncated"] and result["meta"]["partial_reason"] == "SEARCH_TIMEOUT"
    assert [(row["path"], row["line"], row["file_id"]) for row in result["data"]] == [(STORE, 4, 11500000)]


def test_guid_index_uses_baseline_and_external_cache(asset_project, settings, reference):
    from unity_project_mcp.project import Project

    result = invoke(asset_project, "find_asset_by_guid", guid=SCRIPT.upper(), expected_commit=asset_project.commit)
    found, = result["data"]
    assert found["asset_path"] == SCRIPT_PATH and found["meta_path"] == SCRIPT_PATH + ".meta"
    cache, = list(asset_project.state_dir.glob("guid-*.json"))
    assert not cache.is_relative_to(reference)
    assert json.loads(cache.read_text(encoding="utf-8"))["commit"] == asset_project.commit
    assert invoke(Project(settings), "find_asset_by_guid", guid=SCRIPT)["data"] == result["data"]
    assert invoke(asset_project, "find_asset_by_guid", guid=UNKNOWN)["data"][0]["status"] == "unresolved_guid"
    local = invoke(asset_project, "find_asset_by_guid", guid="e5" * 16)["data"][0]
    assert local["asset_path"].startswith("client/Packages/")
    assert asset_project.invoke("find_asset_by_guid", guid="--help")["error"]["code"] == "INVALID_ARGUMENT"


def test_forward_asset_references_include_file_ids_and_uncertainty(asset_project):
    rows = invoke(asset_project, "get_asset_references", path=STORE)["data"]
    assert len(rows) == 6
    by_status = {row["status"]: row for row in rows}
    script = by_status["resolved_asset_guid"]
    assert (script["path"], script["line"], script["file_id"], script["asset_path"]) == (STORE, 4, 11500000, SCRIPT_PATH)
    assert not script["file_id_verified"]
    assert by_status["unresolved_guid"]["file_id"] == -400
    assert "package_unavailable" in by_status["unresolved_guid"]["possible_reasons"]
    assert by_status["builtin_resource"]["guid"] == BUILTIN
    assert by_status["local_file_id"]["file_id_verified"]
    assert not by_status["unresolved_file_id"]["file_id_verified"]


@pytest.mark.parametrize("path", [ANIMATION, CONTROLLER])
def test_read_file_accepts_unity_animation_yaml(asset_project, path):
    result = invoke(asset_project, "read_file", path=path.upper(), start_line=4, end_line=4)
    assert result["meta"]["path"] == path
    assert result["data"] == [{"line": 4, "text": "  m_Name: WalkFixture", "truncated": False}]


@pytest.mark.parametrize(("path", "extension"), [(ANIMATION, "ANIM"), (CONTROLLER, ".CONTROLLER")])
def test_search_code_accepts_explicit_unity_animation_extensions(asset_project, path, extension):
    result = invoke(asset_project, "search_code", path=path, extensions=[extension], query="WalkFixture")
    hit, = result["data"]
    assert (hit["path"], hit["line"]) == (path, 4)
    assert invoke(asset_project, "search_code", query="WalkFixture")["data"] == []


@pytest.mark.parametrize("path", [ANIMATION, CONTROLLER])
def test_forward_asset_references_accept_unity_animation_yaml(asset_project, path):
    hit, = invoke(asset_project, "get_asset_references", path=path)["data"]
    assert (hit["path"], hit["line"], hit["asset_path"]) == (path, 5, SCRIPT_PATH)
    assert hit["status"] == "resolved_asset_guid"


@pytest.mark.parametrize(("path", "code"), [(RAW_ANIMATION, "BINARY_FILE"), (LFS_CONTROLLER, "GIT_LFS_POINTER")])
@pytest.mark.parametrize("tool", ["read_file", "search_code", "get_asset_references"])
def test_unity_animation_tools_reject_non_text_assets(asset_project, path, code, tool):
    arguments = {"query": "fixture", "extensions": [path.rpartition(".")[2]]} if tool == "search_code" else {}
    result = asset_project.invoke(tool, path=path, **arguments)
    assert result["error"]["code"] == code


def test_forward_asset_reference_error_explains_supported_text_formats(asset_project):
    result = asset_project.invoke("get_asset_references", path=PLAIN_CONTROLLER)
    assert result["error"]["code"] == "UNSUPPORTED_SERIALIZATION"
    assert ".anim" in result["error"]["message"] and ".controller" in result["error"]["message"]


@pytest.fixture
def expanded_asset_project(settings, reference, asset_project):
    from unity_project_mcp.project import Project

    paths = {
        "client/Assets/Materials/Example.Mat": "%YAML 1.1\n--- !u!21 &2100000\nMaterial:\n",
        "client/Assets/Materials/Levels.mixer": "%YAML 1.1\n--- !u!241 &24100000\nAudioMixerController:\n",
        "client/Assets/Materials/Trees.spriteatlasv2": "%YAML 1.1\n--- !u!638013454 &1\nSpriteAtlasAsset:\n",
        "client/Assets/Materials/Character.overridecontroller": "%YAML 1.1\n--- !u!221 &1\nAnimatorOverrideController:\n",
        "client/Assets/Materials/Plain.mat": "Material:\n",
        "client/Assets/Materials/Ground.shadergraph": "{\"name\": \"Graph\"}\n",
    }
    for rel, content in paths.items():
        target = reference / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{content}  m_Target: {{fileID: 11500000, guid: {SCRIPT}, type: 3}}\n",
                          encoding="utf-8", newline="\n")
    git(reference, "add", "--", *paths)
    git(reference, "commit", "-qm", "Add more Unity asset formats")
    return Project(settings)


@pytest.mark.parametrize("name", ["Example.Mat", "Levels.mixer", "Trees.spriteatlasv2", "Character.overridecontroller"])
def test_forward_asset_references_accept_expanded_unity_yaml_formats(expanded_asset_project, name):
    path = f"client/Assets/Materials/{name}"
    hit, = invoke(expanded_asset_project, "get_asset_references", path=path.upper())["data"]
    assert (hit["path"], hit["line"], hit["asset_path"]) == (path, 4, SCRIPT_PATH)


def test_scoped_reverse_search_includes_expanded_unity_yaml_formats(expanded_asset_project):
    arguments = {"path": SCRIPT_PATH, "direction": "reverse"}
    scoped = invoke(expanded_asset_project, "get_asset_references", source_path="client/Assets/Materials", **arguments)
    assert {row["path"].rsplit("/", 1)[1] for row in scoped["data"]} == {
        "Example.Mat", "Levels.mixer", "Trees.spriteatlasv2", "Character.overridecontroller",
    }
    assert scoped["meta"]["skipped_files"] == 1
    assert [row["path"] for row in invoke(expanded_asset_project, "get_asset_references", **arguments)["data"]] == [STORE]


def test_expanded_asset_extension_requires_unity_yaml_header(expanded_asset_project):
    result = expanded_asset_project.invoke("get_asset_references", path="client/Assets/Materials/Plain.mat")
    assert result["error"]["code"] == "UNSUPPORTED_SERIALIZATION"
    assert "Could not identify Unity text serialization" in result["error"]["message"]


def test_reverse_asset_references_use_serialization_candidates(asset_project):
    rows = invoke(asset_project, "get_asset_references", path=SCRIPT_PATH, direction="reverse")["data"]
    hit, = rows
    assert (hit["path"], hit["line"], hit["confidence"]) == (STORE, 4, "serialized_candidate")


@pytest.mark.parametrize(("source_path", "canonical", "expected"), [
    (r"CLIENT\assets\Animations", "client/Assets/Animations", [ANIMATION]),
    ("client/assets/animations/walk.anim", ANIMATION, [ANIMATION]),
    ("client/Packages/com.test.local", "client/Packages/com.test.local", [CONTROLLER]),
    (CONTROLLER, CONTROLLER, [CONTROLLER]),
    ("client/Assets/Prefabs", "client/Assets/Prefabs", [STORE]),
    ("client/Assets/Scripts", "client/Assets/Scripts", []),
])
def test_reverse_asset_references_use_explicit_source_scope(asset_project, source_path, canonical, expected):
    result = invoke(asset_project, "get_asset_references", path=SCRIPT_PATH, direction="reverse", source_path=source_path)
    assert [row["path"] for row in result["data"]] == expected
    assert result["meta"]["source_path"] == canonical


@pytest.mark.parametrize(("source_path", "code"), [
    ("client", "PATH_NOT_ALLOWED"),
    ("client/Docs", "PATH_NOT_ALLOWED"),
    ("server/Other.asset", "PATH_NOT_ALLOWED"),
    ("client/Assets/.env.local", "PATH_NOT_ALLOWED"),
    ("client/Assets/../Packages", "PATH_OUTSIDE_PROJECT"),
    ("client/Assets/NotTracked", "FILE_NOT_FOUND"),
])
def test_reverse_asset_references_reject_invalid_source_scope(asset_project, source_path, code):
    result = asset_project.invoke("get_asset_references", path=SCRIPT_PATH, direction="reverse", source_path=source_path)
    assert result["error"]["code"] == code


def test_forward_asset_references_reject_source_scope(asset_project):
    result = asset_project.invoke("get_asset_references", path=STORE, source_path="client/Assets")
    assert result["error"]["code"] == "INVALID_ARGUMENT"


@pytest.mark.parametrize("filename, error_code", [("raw.asset", "BINARY_FILE"), ("lfs.asset", "GIT_LFS_POINTER")])
def test_asset_reference_errors_are_explicit(project, filename, error_code):
    result = project.invoke("get_asset_references", path=f"client/Assets/{filename}")
    assert result["error"]["code"] == error_code


def test_assembly_metadata_resolves_name_and_guid(asset_project):
    result = invoke(asset_project, "get_assembly_info", path="client/Assets/Scripts/Main.asmdef")
    main, = result["data"]
    assert main["name"] == "Game.Main" and main["include_platforms"] == ["Editor"]
    assert main["define_constraints"] == ["UNITY_EDITOR"]
    by_reference = {item["reference"]: item for item in main["references"]}
    assert by_reference["Game.Shared"]["path"] == ASSEMBLY_PATH
    assert by_reference[f"GUID:{ASSEMBLY}"]["path"] == ASSEMBLY_PATH
    assert by_reference["Missing.Assembly"]["status"] == "unresolved"
    ref, = invoke(asset_project, "get_assembly_info", path="client/Packages/com.test.local/UseShared.asmref")["data"]
    assert ref["kind"] == "asmref" and ref["references"][0]["path"] == ASSEMBLY_PATH


def test_git_history_and_diff_do_not_expose_denied_paths(settings, reference):
    from unity_project_mcp.project import Project

    initial = git(reference, "rev-parse", "HEAD")
    for rel, content, title in (
        ("server/Remote.cs", "denied sibling change\n", "Denied sibling change"),
        ("client/Assets/.env.local", "SECRET=new-secret\n", "Denied credentials change"),
        ("client/Docs/Inventory.md", "# Inventory\nBusiness rules updated.\n", "Update Inventory docs"),
    ):
        (reference / rel).write_text(content, encoding="utf-8", newline="\n")
        git(reference, "add", "--", rel)
        git(reference, "commit", "-qm", title)
    project = Project(settings)
    history = invoke(project, "get_git_log")["data"]
    assert [item["subject"] for item in history] == ["Update Inventory docs", "Initial Unity fixture"]
    assert history[0]["commit"] == project.commit
    assert invoke(project, "get_git_log", path=r"CLIENT\DOCS", limit=1)["meta"]["truncated"]
    patch = invoke(project, "get_git_diff", from_commit=initial, to_commit=project.commit)
    entry, = patch["data"]
    assert entry["path"] == "client/Docs/Inventory.md" and "+Business rules updated." in entry["patch"]
    assert "new-secret" not in str(patch) and "Remote.cs" not in str(patch)
    assert invoke(project, "get_git_diff", from_commit=initial, to_commit=project.commit, max_lines=2)["meta"]["truncated"]
    assert project.invoke("get_git_diff", from_commit="HEAD~1", to_commit=project.commit)["error"]["code"] == "INVALID_COMMIT"
    assert project.invoke("get_git_log", path="client/Assets/.env.local")["error"]["code"] == "PATH_NOT_ALLOWED"


@pytest.mark.parametrize(("name", "kind"), [
    ("Actions.inputactions", "text"), ("ReadMe", "text"), ("Example.mat", "text"),
    ("UnknownFile", "binary_or_unsupported"), ("Binary.plist", "binary_file"),
])
def test_git_diff_uses_supported_text_formats(settings, reference, name, kind):
    from unity_project_mcp.project import Project

    initial = git(reference, "rev-parse", "HEAD")
    path = f"client/Assets/{name}"
    content = b"bplist00\x00\xff" if name == "Binary.plist" else b"added format fixture\n"
    (reference / path).write_bytes(content)
    git(reference, "add", "--", path)
    git(reference, "commit", "-qm", "Add fixture format")
    project = Project(settings)
    diff, = invoke(project, "get_git_diff", from_commit=initial, to_commit=project.commit, path=path)["data"]
    assert diff["kind"] == kind
    if kind == "text":
        assert "+added format fixture" in diff["patch"]
    else:
        assert diff["patch"] == ""


def test_history_supports_deleted_and_dash_prefixed_file(settings, reference):
    from unity_project_mcp.project import Project

    initial = git(reference, "rev-parse", "HEAD")
    path = "client/Assets/Scripts/-Other.cs"
    git(reference, "rm", "--", path)
    git(reference, "commit", "-qm", "Remove example script")
    project = Project(settings)
    assert invoke(project, "get_git_log", path=path)["data"][0]["subject"] == "Remove example script"
    diff, = invoke(project, "get_git_diff", from_commit=initial, to_commit=project.commit, path=path)["data"]
    assert diff["path"] == path and diff["status"] == "D"


def test_diff_file_to_directory_does_not_include_denied_descendants(settings, reference):
    from unity_project_mcp.project import Project

    rel = "client/Assets/Switch[1].txt"
    path = reference / rel
    path.write_text("former file\n", encoding="utf-8")
    git(reference, "--literal-pathspecs", "add", "--", rel)
    git(reference, "commit", "-qm", "Add fixture file")
    before = git(reference, "rev-parse", "HEAD")
    git(reference, "--literal-pathspecs", "rm", "--", rel)
    path.mkdir()
    (path / ".env.local").write_text("test-credential-must-not-appear\n", encoding="utf-8")
    (path / "visible.txt").write_text("visible child\n", encoding="utf-8")
    git(reference, "--literal-pathspecs", "add", "--", rel)
    git(reference, "commit", "-qm", "Replace fixture file with directory")
    project = Project(settings)
    diff = invoke(project, "get_git_diff", from_commit=before, to_commit=project.commit)
    rows = {row["path"]: row for row in diff["data"]}
    assert set(rows) == {rel, rel + "/visible.txt"}
    assert "former file" in rows[rel]["patch"] and "visible child" not in rows[rel]["patch"]
    assert "test-credential-must-not-appear" not in str(diff) and ".env.local" not in str(diff)

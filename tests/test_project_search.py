import pytest

from conftest import git
from unity_project_mcp.errors import ProjectError
from unity_project_mcp.project import Project


@pytest.fixture
def searchable_project(settings, reference):
    additions = {
        "client/Assets/Scripts/Comments.cs": (
            "// class InventoryManager {}\n"
            "public class Existing {} /* unused example:\n"
            "public class InventoryManager {}\n*/\n"
        ),
        "client/Assets/Scripts/Strings.cs": (
            'class Strings {\nconst string Verbatim = @"example\n'
            'class InventoryManager {}\n";\n'
            'const string Raw = """\nclass InventoryManager {}\n""";\n}\n'
        ),
        "client/Assets/Tests/EditMode/InventoryManagerTests.cs": (
            "class InventoryManagerTests {\n    void UsesInventoryManager() {}\n}\n"
        ),
        "client/Assets/Settings/Motion.asset": (
            "%YAML 1.1\n--- !u!114 &1\nMonoBehaviour:\n  followThreshold: Straße\n"
        ),
        "client/Docs/Road.md": "# Straße\n".encode("utf-16"),
    }
    for path, content in additions.items():
        file = reference / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
    git(reference, "add", "--", *additions)
    git(reference, "commit", "-qm", "Add discovery fixtures")
    return Project(settings)


def search(project, query, **kwargs):
    return project.invoke("search_project", query=query, expected_commit=project.commit, **kwargs)


def test_search_project_ranks_and_paginates(searchable_project):
    result = search(searchable_project, "InventoryManager")
    assert result["success"], result
    rows = result["data"]
    assert (rows[0]["kind"], rows[0]["match"], rows[0]["path"], rows[0]["line"]) == (
        "definition", "declaration_candidate", "client/Assets/Scripts/InventoryManager.cs", 2,
    )
    assert not any(row["path"].endswith(("/Comments.cs", "/Strings.cs")) for row in rows)
    tests = search(searchable_project, "InventoryManager", kinds=["test"])
    assert [(row["kind"], row["path"]) for row in tests["data"]] == [
        ("test", "client/Assets/Tests/EditMode/InventoryManagerTests.cs"),
    ]
    first = search(searchable_project, "InventoryManager", limit=1)
    cursor = first["meta"]["next_cursor"]
    assert cursor
    second = search(searchable_project, "inventorymanager", cursor=cursor)
    assert first["data"] + second["data"] == rows
    assert second["meta"]["next_cursor"] is None
    assert search(searchable_project, "InventoryManager", cursor=cursor, kinds=["test"])["error"]["code"] == "INVALID_CURSOR"


def test_search_project_reads_config_without_exposing_excluded_content(searchable_project):
    result = search(searchable_project, "STRASSE", kinds=["config", "documentation"])
    assert result["success"], result
    assert {(row["path"], row["line"]) for row in result["data"]} == {
        ("client/Assets/Settings/Motion.asset", 4),
        ("client/Docs/Road.md", 1),
    }
    assert result["meta"]["skipped_files"] >= 2
    config, = search(searchable_project, "followThreshold")["data"]
    assert (config["kind"], config["line"], config["text"]) == ("config", 4, "  followThreshold: Straße")
    blocked = search(searchable_project, "SECRET", path="client/Assets/.env.local")
    assert blocked["error"]["code"] == "PATH_NOT_ALLOWED"
    manifest = search(searchable_project, "com.test.remote", path="client/Packages/manifest.json")
    package, = manifest["data"]
    assert "example.invalid" in package["text"] and "user:password" not in package["text"]
    assert "token=secret" not in package["text"]
    missing = searchable_project.invoke("search_project", query="Inventory")
    mismatch = searchable_project.invoke("search_project", query="Inventory", expected_commit="0" * 40)
    assert missing["error"]["code"] == "INVALID_ARGUMENT"
    assert mismatch["error"]["code"] == "COMMIT_MISMATCH"


def test_search_project_reports_incomplete_ranking(searchable_project, monkeypatch):
    first = search(searchable_project, "Inventory", limit=1)
    cursor = first["meta"]["next_cursor"]
    assert cursor

    def interrupted_blobs(_entries, *, deadline):
        raise ProjectError("SEARCH_TIMEOUT", "Fixture scan ran out of time")

    monkeypatch.setattr(searchable_project.git, "blobs", interrupted_blobs)
    partial = search(searchable_project, "Inventory")
    assert partial["success"] and partial["data"]
    assert partial["meta"]["truncated"] and partial["meta"]["partial_reason"] == "SEARCH_TIMEOUT"
    assert partial["meta"]["next_cursor"] is None
    resume = search(searchable_project, "Inventory", cursor=cursor)
    assert resume["error"]["code"] == "SEARCH_TIMEOUT"

import pytest

from conftest import git
from unity_project_mcp.project import Project


PREFAB_PATH = "client/Assets/Prefabs/Buttons.prefab"
SCRIPT_PATH = "client/Assets/Scripts/ClickHandler.cs"
SCRIPT_GUID = "ab" * 16
PREFAB = f"""%YAML 1.1
--- !u!1 &1
GameObject:
  m_Component:
  - component: {{fileID: 10}}
  m_Name: Canvas
  m_IsActive: 1
--- !u!224 &10
RectTransform:
  m_GameObject: {{fileID: 1}}
  m_Father: {{fileID: 0}}
--- !u!1 &9007199254740993
GameObject:
  m_Component:
  - component: {{fileID: 20}}
  - component: {{fileID: 21}}
  - component: {{fileID: 22}}
  m_Name: Buy
  m_IsActive: 0
--- !u!224 &20
RectTransform:
  m_GameObject: {{fileID: 9007199254740993}}
  m_Father: {{fileID: 10}}
--- !u!114 &21
MonoBehaviour:
  m_GameObject: {{fileID: 9007199254740993}}
  m_Enabled: 1
  m_Script: {{fileID: 11500000, guid: {SCRIPT_GUID},
    type: 3}}
  m_Interactable: 0
  m_OnClick:
    m_PersistentCalls:
      m_Calls:
      - m_Target: {{fileID: 22}}
        m_MethodName: OnBuy
        m_CallState: 2
  m_OnCancel:
    m_PersistentCalls:
      m_Calls: []
--- !u!114 &22
MonoBehaviour:
  m_GameObject: {{fileID: 9007199254740993}}
  m_Script: {{fileID: 11500000, guid: {SCRIPT_GUID}, type: 3}}
  m_Delegates:
  - eventID: 4
    callback:
      m_PersistentCalls:
        m_Calls:
        - m_Target: {{fileID: 22}}
          m_MethodName: OnPointerClick
          m_CallState: 2
--- !u!1 &-7
GameObject:
  m_Component:
  - component: {{fileID: 30}}
  m_Name: Buy
  m_IsActive: 1
--- !u!4 &30
Transform:
  m_GameObject: {{fileID: -7}}
  m_Father: {{fileID: 10}}
--- !u!1 &3
GameObject:
  m_Component:
  - component: {{fileID: 40}}
  m_Name: Cycle
--- !u!4 &40
Transform:
  m_GameObject: {{fileID: 3}}
  m_Father: {{fileID: 40}}
"""


def commit_assets(reference, files):
    for path, text in files.items():
        target = reference / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    git(reference, "add", "--", *files)
    git(reference, "commit", "-qm", "Add Unity object fixtures")


@pytest.fixture
def object_project(settings, reference):
    commit_assets(reference, {
        PREFAB_PATH: PREFAB,
        SCRIPT_PATH: "class ClickHandler {}\n",
        SCRIPT_PATH + ".meta": f"fileFormatVersion: 2\nguid: {SCRIPT_GUID}\n",
        "client/Assets/Prefabs/Unsupported.prefab": "plain text\n",
    })
    return Project(settings)


def inspect(project, path=PREFAB_PATH, **arguments):
    return project.invoke("get_unity_asset_objects", path=path, expected_commit=project.commit, **arguments)


def test_object_paths_are_selectable_and_ambiguous_names_keep_ids(object_project):
    ambiguous = inspect(object_project, object_path="Canvas/Buy")
    assert ambiguous["success"], ambiguous
    assert ambiguous["meta"]["selection"] == "ambiguous"
    assert {row["file_id"] for row in ambiguous["data"]} == {"9007199254740993", "-7"}
    selected = inspect(object_project, file_id="9007199254740993")
    assert selected["data"][0]["object_path"] == "Canvas/Buy"
    assert selected["data"][0]["active_self"] is False
    first = inspect(object_project, limit=1)
    cursor = first["meta"]["next_cursor"]
    rest = inspect(object_project, cursor=cursor)
    assert [row["file_id"] for row in first["data"] + rest["data"]] == ["1", "9007199254740993", "-7", "3"]
    assert rest["meta"]["next_cursor"] is None
    assert inspect(object_project, cursor=cursor, file_id="-7")["error"]["code"] == "INVALID_CURSOR"
    assert inspect(object_project, object_path="Canvas", file_id="-7")["error"]["code"] == "INVALID_ARGUMENT"
    assert inspect(object_project, file_id="17")["error"]["code"] == "OBJECT_NOT_FOUND"
    assert inspect(object_project, path="client/Assets/.env.local")["error"]["code"] == "PATH_NOT_ALLOWED"
    unsupported = inspect(object_project, path="client/Assets/Prefabs/Unsupported.prefab")
    assert unsupported["error"]["code"] == "UNSUPPORTED_SERIALIZATION"
    cycle = inspect(object_project, file_id="3")["data"][0]
    assert cycle["object_path"] is None and cycle["hierarchy_status"] == "cycle"


def test_component_script_fields_and_persistent_listener(object_project):
    selected = inspect(object_project, file_id="9007199254740993")
    assert selected["success"], selected
    rows = selected["data"]
    component = next(row for row in rows if row["kind"] == "component" and row["file_id"] == "21")
    assert component["enabled"] is True
    assert (component["script"]["path"], component["script"]["guid"]) == (SCRIPT_PATH, SCRIPT_GUID)
    field = next(row for row in rows if row["kind"] == "field" and row["field"] == "m_Interactable")
    assert field["value"] == "0" and field["line"] == PREFAB.splitlines().index("  m_Interactable: 0") + 1
    listeners = [row for row in rows if row["kind"] == "event_listener"]
    assert [(row["field"], row["method_name"]) for row in listeners] == [
        ("m_OnClick", "OnBuy"), ("m_Delegates", "OnPointerClick"),
    ]
    clicked = listeners[0]
    assert clicked["call_state"] == 2
    assert clicked["line"] == PREFAB.splitlines().index("        m_MethodName: OnBuy") + 1
    assert clicked["target"]["file_id"] == "22" and clicked["target"]["path"] == PREFAB_PATH
    assert clicked["target"]["line"] == PREFAB.splitlines().index("--- !u!114 &22") + 1
    empty = next(row for row in rows if row["kind"] == "field" and row["field"] == "m_OnCancel")
    assert empty["value"] == [] and empty["line"] == PREFAB.splitlines().index("      m_Calls: []") + 1

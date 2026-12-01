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
    assert clicked["target"]["script"]["path"] == SCRIPT_PATH
    empty = next(row for row in rows if row["kind"] == "field" and row["field"] == "m_OnCancel")
    assert empty["value"] == [] and empty["line"] == PREFAB.splitlines().index("      m_Calls: []") + 1


def test_serialized_scalar_content_cannot_be_reported_as_an_event(settings, reference):
    expanded = PREFAB.replace("  m_Interactable: 0\n", """
  m_Interactable: 0
  m_Text: The purchase confirmation message is long enough to wrap
    in the serialized UI.
  example: |
    m_PersistentCalls:
      m_Calls:
      - m_Target: {fileID: 22}
        m_MethodName: FakeExample
        m_CallState: 2
  m_EditorClassIdentifier:
  <OnBuy>k__BackingField:
    m_PersistentCalls:
      m_Calls:
      - m_Target: {fileID: 22}
        m_MethodName: BackingFieldCallback
        m_CallState: 2
  "a: quoted key":
    m_PersistentCalls:
      m_Calls:
      - m_Target: {fileID: 22}
        m_MethodName: QuotedKeyCallback
        m_CallState: 2
""")
    commit_assets(reference, {PREFAB_PATH: expanded})
    result = inspect(Project(settings), file_id="9007199254740993", limit=100)
    assert result["success"], result
    rows = result["data"]
    text = next(row for row in rows if row["kind"] == "field" and row["field"] == "m_Text")
    assert text["value"] == "The purchase confirmation message is long enough to wrap in the serialized UI."
    literal = next(row for row in rows if row["kind"] == "field" and row["field"] == "example")
    assert literal["status"] == "multiline_scalar_requires_read_file" and literal["truncated"]
    events = [(row["field"], row["method_name"]) for row in rows if row["kind"] == "event_listener"]
    assert events == [
        ("<OnBuy>k__BackingField", "BackingFieldCallback"), ("a: quoted key", "QuotedKeyCallback"),
        ("m_OnClick", "OnBuy"), ("m_Delegates", "OnPointerClick"),
    ]


def test_empty_persistent_listener_is_attached_to_its_event_id(settings, reference):
    expanded = PREFAB.replace("  - eventID: 4\n", """  - eventID: 5
    callback:
      m_PersistentCalls:
        m_Calls: []
  - eventID: 4
""")
    commit_assets(reference, {PREFAB_PATH: expanded})
    rows = inspect(Project(settings), file_id="9007199254740993")["data"]
    empty = next(row for row in rows if row.get("field") == "m_Delegates" and row["kind"] == "field")
    listener = next(row for row in rows if row.get("field") == "m_Delegates" and row["kind"] == "event_listener")
    assert (empty["event_id"], empty["value"], listener["event_id"]) == ("5", [], "4")


SCENE_PATH = "client/Assets/Scenes/Shop.unity"
SOURCE_PATH = "client/Assets/Prefabs/Source.prefab"
OTHER_PATH = "client/Assets/Prefabs/Other.prefab"
SOURCE_GUID = "c1" * 16
OTHER_GUID = "c2" * 16
DENIED_GUID = "c3" * 16
SCENE = f"""%YAML 1.1
--- !u!1001 &81
PrefabInstance:
  m_Modification:
    m_TransformParent: {{fileID: 0}}
    m_Modifications:
    - target: {{fileID: 9007199254740993, guid: {SOURCE_GUID}, type: 3}}
      propertyPath: m_Interactable
      value: 0
      objectReference: {{fileID: 0}}
    - target: {{fileID: 9007199254740993, guid: {SOURCE_GUID}, type: 3}}
      propertyPath: visualTarget
      value:
      objectReference: {{fileID: -6}}
    - target: {{fileID: 777, guid: {SOURCE_GUID}, type: 3}}
      propertyPath: missingAnchor
      value: 1
      objectReference: {{fileID: 0}}
    - target: {{fileID: 9007199254740993, guid: {OTHER_GUID}, type: 3}}
      propertyPath: indirect
      value: 1
      objectReference: {{fileID: 0}}
    - target: {{fileID: 9007199254740993, guid: {DENIED_GUID}, type: 3}}
      propertyPath: unavailable
      value: 1
      objectReference: {{fileID: 0}}
    - target: {{fileID: 9007199254740993}}
      propertyPath: missingGuid
      value: 1
      objectReference: {{fileID: 0}}
    m_RemovedComponents: []
  m_SourcePrefab: {{fileID: 100100000, guid: {SOURCE_GUID}, type: 3}}
--- !u!1 &-6 stripped
GameObject:
  m_CorrespondingSourceObject: {{fileID: 8, guid: {SOURCE_GUID}, type: 3}}
  m_PrefabInstance: {{fileID: 81}}
"""
SOURCE = """%YAML 1.1
--- !u!1 &8
GameObject:
  m_Component:
  - component: {fileID: 9007199254740993}
  m_Name: SourceButton
--- !u!114 &9007199254740993
MonoBehaviour:
  m_GameObject: {fileID: 8}
  m_Interactable: 1
"""


@pytest.fixture
def prefab_project(settings, reference):
    commit_assets(reference, {
        SCENE_PATH: SCENE,
        SOURCE_PATH: SOURCE,
        OTHER_PATH: SOURCE.replace("SourceButton", "OtherButton"),
        SOURCE_PATH + ".meta": f"guid: {SOURCE_GUID}\n",
        OTHER_PATH + ".meta": f"guid: {OTHER_GUID}\n",
        "client/Assets/.env.hidden.prefab": SOURCE,
        "client/Assets/.env.hidden.prefab.meta": f"guid: {DENIED_GUID}\n",
    })
    return Project(settings)


def test_prefab_instance_resolves_only_the_named_source_guid(prefab_project):
    result = inspect(prefab_project, SCENE_PATH, file_id="81")
    assert result["success"], result
    instance, *overrides = result["data"]
    assert instance["source_prefab"]["path"] == SOURCE_PATH
    override = overrides[0]
    assert override["kind"] == "prefab_override" and override["path"] == SCENE_PATH
    assert override["property_path"] == "m_Interactable" and override["value"] == "0"
    assert override["line"] == SCENE.splitlines().index("      propertyPath: m_Interactable") + 1
    assert override["target"]["path"] == SOURCE_PATH and override["target"]["file_id"] == "9007199254740993"
    assert override["target"]["file_id_verified"] and override["target"]["line"] == 7
    assert overrides[1]["object_reference"]["file_id"] == "-6"
    assert overrides[1]["object_reference"]["file_id_verified"]

    stripped, *related = inspect(prefab_project, SCENE_PATH, file_id="-6")["data"]
    assert stripped["stripped"] and stripped["prefab_instance_file_id"] == "81"
    assert stripped["source_object"]["path"] == SOURCE_PATH and stripped["source_object"]["line"] == 2
    assert [row["property_path"] for row in related] == ["m_Interactable", "visualTarget"]


def test_unresolved_prefab_targets_keep_the_override_source(prefab_project):
    first = inspect(prefab_project, SCENE_PATH, file_id="81", limit=2)
    cursor = first["meta"]["next_cursor"]
    assert cursor
    rest = inspect(prefab_project, SCENE_PATH, file_id="81", cursor=cursor)
    assert first["data"] + rest["data"] == inspect(prefab_project, SCENE_PATH, file_id="81")["data"]
    rows = {row["property_path"]: row for row in rest["data"]}
    assert rows["missingAnchor"]["target"]["status"] == "unresolved_file_id"
    assert rows["missingAnchor"]["target"]["path"] == SOURCE_PATH
    assert rows["indirect"]["target"]["status"] == "indirect_prefab_source"
    assert rows["indirect"]["target"]["path"] == OTHER_PATH and not rows["indirect"]["target"]["file_id_verified"]
    assert rows["unavailable"]["target"]["status"] == "unresolved_guid"
    assert "path" not in rows["unavailable"]["target"]
    assert rows["missingGuid"]["target"]["status"] == "missing_target_guid"
    assert all(row["line"] > 0 and row["path"] == SCENE_PATH for row in rows.values())

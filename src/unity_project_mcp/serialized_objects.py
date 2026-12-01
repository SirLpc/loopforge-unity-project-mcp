import json
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from time import monotonic
from typing import TYPE_CHECKING

from .assets import BUILTINS, FILE_ID, GUID, ZERO_GUID, unity_yaml
from .errors import ProjectError
from .models import Page
from .process import QUERY_DEADLINE
from .textfiles import text_lines

if TYPE_CHECKING:
    from .assets import Assets


HEADER = re.compile(r"--- !u!([0-9]+) &(-?[0-9]{1,20})(?:[ \t]+(stripped))?[ \t]*\Z")
MEMBER = re.compile(r"""^( *)(- +)?("(?:\\.|[^"\\])*"|'(?:''|[^'])*'|[^\s:#][^:]*?):(?=[ \t]|$)[ \t]*(.*)$""")
BLOCK_SCALAR = re.compile(r"[|>][0-9+-]{0,2}(?:[ \t]+#.*)?\Z")
ASSET_EXTENSIONS = frozenset({".prefab", ".unity"})
TRANSFORMS = frozenset({4, 224})
OBJECTS = frozenset({1, 1001})
BOOKKEEPING = frozenset({
    "m_GameObject", "m_Script", "m_Enabled", "m_Name", "m_EditorClassIdentifier", "m_EditorHideFlags",
    "m_ObjectHideFlags", "m_PrefabAsset", "m_CorrespondingSourceObject", "m_PrefabInstance", "serializedVersion",
})


@dataclass(frozen=True)
class Member:
    key: str
    value: str
    indent: int
    item: bool
    line: int
    opaque: bool = False


@dataclass
class Block:
    class_id: int
    file_id: str
    line: int
    stripped: bool
    name: str | None = None
    sections: dict[str, list[Member]] = field(default_factory=dict)

    def get(self, key: str) -> Member | None:
        section = self.sections.get(key)
        return section[0] if section else None


def _check_deadline() -> None:
    deadline = QUERY_DEADLINE.get()
    if deadline is not None and monotonic() >= deadline:
        raise ProjectError("SEARCH_TIMEOUT", "Asset inspection exceeded its time limit")


def _scalar_span(lines: list[tuple[int, str]], index: int, value: str, key_indent: int) -> tuple[str, int, bool]:
    opaque = BLOCK_SCALAR.fullmatch(value.strip()) is not None
    parts = [value]
    blank_lines = 0
    while index < len(lines):
        _check_deadline()
        line = lines[index][1]
        stripped = line.strip()
        if not stripped:
            blank_lines += 1
        elif len(line) - len(line.lstrip(" ")) <= key_indent:
            break
        elif not opaque:
            parts.extend(("\n" * blank_lines if blank_lines else " ", stripped))
            blank_lines = 0
        index += 1
    return "".join(parts), index, opaque


def _members(lines: list[tuple[int, str]]):
    index = 0
    while index < len(lines):
        _check_deadline()
        number, line = lines[index]
        index += 1
        match = MEMBER.fullmatch(line)
        if not match:
            continue
        indent, item = len(match[1]), bool(match[2])
        key, value = _unquote(match[3].strip()), match[4]
        opaque = False
        if value:
            # An inline value owns its indented continuation lines, including
            # wrapped PPtrs and plain strings. Block scalars remain opaque.
            value, index, opaque = _scalar_span(lines, index, value, indent + len(match[2] or ""))
        yield Member(key, value, indent, item, number, opaque)


def _load_sections(block: Block, lines: list[tuple[int, str]]) -> None:
    members = iter(_members(lines))
    first = next(members, None)
    if first and first.indent == 0 and not first.value:
        block.name = first.key
        first = next(members, None)
    if first is None:
        return
    root_indent = first.indent
    section = [first]
    block.sections[first.key] = section
    for member in members:
        if not member.item and member.indent == root_indent:
            section = [member]
            block.sections[member.key] = section
        else:
            section.append(member)


def _blocks(text: str) -> dict[str, Block]:
    if not unity_yaml(text):
        raise ProjectError("UNSUPPORTED_SERIALIZATION", "Use a Unity text serialized scene or Prefab")
    blocks = {}
    current = None
    lines = []
    for number, line in enumerate(text_lines(text), 1):
        _check_deadline()
        if match := HEADER.fullmatch(line):
            if current is not None:
                _load_sections(current, lines)
            file_id = str(int(match[2]))
            if file_id in blocks:
                raise ProjectError("INVALID_DATA", "The serialized asset contains a duplicate FileID")
            current = Block(int(match[1]), file_id, number, bool(match[3]))
            blocks[file_id] = current
            lines = []
        elif current is not None:
            lines.append((number, line))
    if current is None:
        raise ProjectError("UNSUPPORTED_SERIALIZATION", "No Unity object blocks could be read")
    _load_sections(current, lines)
    return blocks


def _unquote(value: str) -> str:
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    if value.startswith('"'):
        try:
            decoded = json.loads(value)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
    return value


def _scalar(member: Member | None) -> str | None:
    if member is None or not member.value or member.opaque:
        return None
    return _unquote(member.value.strip())


def _flag(member: Member | None) -> bool | None:
    value = _scalar(member)
    return value == "1" if value in {"0", "1"} else None


def _reference(member: Member | None) -> dict | None:
    if member is None:
        return None
    match = re.fullmatch(r"\{([^{}]{1,1024})\}(?:[ \t]+#.*)?", member.value.strip())
    if not match:
        return None
    fields = {}
    for pair in match[1].split(","):
        key, delimiter, value = pair.partition(":")
        if delimiter:
            fields[key.strip()] = value.strip()
    file_id = fields.get("fileID", "")
    if not FILE_ID.fullmatch(file_id):
        return None
    result = {"file_id": str(int(file_id))}
    if guid := fields.get("guid"):
        result["guid"] = guid.lower()
    return result


def _local_id(reference: dict | None) -> str | None:
    if reference is not None and reference.get("guid") in {None, ZERO_GUID}:
        return reference["file_id"]
    return None


def _contents(members: list[Member], start: int):
    indent = members[start].indent
    for member in members[start + 1:]:
        if member.indent < indent or (member.indent == indent and not member.item):
            break
        yield member


def _items(members):
    indent = None
    item = None
    for member in members:
        if member.item and (indent is None or member.indent == indent):
            if item:
                yield item
            indent = member.indent
            item = {member.key: member}
        elif item is not None and not member.item and member.indent == indent + 2:
            item[member.key] = member
    if item:
        yield item


class ObjectQuery:
    def __init__(self, assets: "Assets", path: str, blocks: dict[str, Block]):
        self.assets = assets
        self.project = assets.project
        self.path = path
        self.blocks = blocks
        self.guid_cache = {}
        self.source_cache: dict[str, tuple[dict[str, Block], str | None]] = {}

    def _row(self, block: Block, kind: str, line: int | None = None, **details) -> dict:
        _check_deadline()
        return {"kind": kind, "path": self.path, "line": line or block.line,
                "file_id": block.file_id, **details}

    def _guid(self, guid: str) -> dict:
        if guid not in self.guid_cache:
            if not GUID.fullmatch(guid):
                location = {"status": "malformed_guid"}
            elif guid in BUILTINS:
                location = {"status": "builtin_resource"}
            else:
                found = next(self.assets._locations(guid), {})
                location = {"status": found.get("status", "unresolved_guid")}
                if found.get("asset_path"):
                    location["path"] = found["asset_path"]
                if found.get("meta_path"):
                    location["meta_path"] = found["meta_path"]
            self.guid_cache[guid] = location
        return self.guid_cache[guid]

    def _target(self, reference: dict) -> dict:
        file_id = reference["file_id"]
        guid = reference.get("guid")
        if file_id == "0":
            return {**reference, "status": "null_reference"}
        if guid not in {None, ZERO_GUID}:
            return {**reference, **self._guid(guid), "file_id_verified": False}
        target = self.blocks.get(file_id)
        if target is None:
            return {**reference, "status": "unresolved_file_id"}
        return {**reference, "status": "local_file_id", "path": self.path, "line": target.line,
                "class_id": target.class_id, "file_id_verified": True}

    def _components(self, obj: Block, blocks: dict[str, Block] | None = None):
        if blocks is None:
            blocks = self.blocks
        for item in obj.sections.get("m_Component", ())[1:]:
            if item.item and item.key == "component":
                if reference := _reference(item):
                    yield item, reference, blocks.get(_local_id(reference))

    def _source_blocks(self, path: str) -> tuple[dict[str, Block], str | None]:
        if path == self.path:
            return {}, "cyclic_prefab_source"
        if PurePosixPath(path.casefold()).suffix not in ASSET_EXTENSIONS:
            return {}, "unsupported_serialization"
        if path not in self.source_cache:
            try:
                self.source_cache[path] = (_blocks(self.project.text(self.project.entry(path))), None)
            except ProjectError as exc:
                if exc.code not in {"FILE_NOT_FOUND", "PATH_NOT_ALLOWED", "FILE_TOO_LARGE", "GIT_LFS_POINTER",
                                    "BINARY_FILE", "UNSUPPORTED_SERIALIZATION", "INVALID_DATA"}:
                    raise
                self.source_cache[path] = ({}, exc.code.casefold())
        return self.source_cache[path]

    def _direct_source_target(self, reference: dict, source: dict | None) -> dict:
        guid = reference.get("guid")
        if guid in {None, ZERO_GUID}:
            return {**reference, "status": "missing_target_guid", "file_id_verified": False}
        target = self._target(reference)
        if target["status"] != "resolved_asset":
            return target
        if source is None or guid != source.get("guid"):
            return {**target, "status": "indirect_prefab_source"}
        blocks, error = self._source_blocks(target["path"])
        if error:
            return {**target, "status": error}
        block = blocks.get(reference["file_id"])
        if block is None:
            return {**target, "status": "unresolved_file_id"}
        return {**target, "line": block.line, "class_id": block.class_id, "file_id_verified": True,
                "status": "stripped_source_object" if block.stripped else "source_file_id"}

    def _prefab_instance(self, obj: Block) -> Block | None:
        instance = self.blocks.get(_local_id(_reference(obj.get("m_PrefabInstance"))))
        return instance if instance and instance.class_id == 1001 else None

    def _overrides(self, instance: Block, source: dict | None, targets: set[str] | None = None):
        members = instance.sections.get("m_Modification", [])
        index = next((i for i, member in enumerate(members) if member.key == "m_Modifications"), None)
        if index is None:
            return
        for item in _items(_contents(members, index)):
            property_member = item.get("propertyPath")
            if property_member is None:
                continue
            reference = _reference(item.get("target"))
            if targets is not None and (
                reference is None or source is None or reference.get("guid") != source.get("guid")
                or reference["file_id"] not in targets
            ):
                continue
            target = self._direct_source_target(reference, source) if reference else {"status": "invalid_target"}
            object_reference = _reference(item.get("objectReference"))
            property_path = self.project._line(property_member.line, _scalar(property_member) or "", group_size=2)
            value = _scalar(item.get("value"))
            clipped = self.project._line(property_member.line, value, group_size=2) if value is not None else None
            yield self._row(
                instance, "prefab_override", property_member.line, property_path=property_path["text"], target=target,
                value=clipped["text"] if clipped else None,
                object_reference=self._target(object_reference) if object_reference else None,
                truncated=property_path["truncated"] or bool(clipped and clipped["truncated"]),
            )

    def _hierarchy(self, obj: Block) -> tuple[str | None, str]:
        seen = set()
        names = []
        while obj is not None:
            _check_deadline()
            if obj.file_id in seen:
                return None, "cycle"
            seen.add(obj.file_id)
            if obj.stripped:
                return None, "stripped_object"
            name = _scalar(obj.get("m_Name"))
            if name is None:
                return None, "missing_name"
            names.append(name)
            transforms = [block for _, _, block in self._components(obj)
                          if block and block.class_id in TRANSFORMS
                          and _local_id(_reference(block.get("m_GameObject"))) == obj.file_id]
            if len(transforms) != 1:
                return None, "unresolved_transform"
            parent_id = _local_id(_reference(transforms[0].get("m_Father")))
            if parent_id == "0":
                return "/".join(reversed(names)), "resolved"
            parent = self.blocks.get(parent_id)
            if parent is None or parent.class_id not in TRANSFORMS or parent.stripped:
                return None, "unresolved_parent"
            obj = self.blocks.get(_local_id(_reference(parent.get("m_GameObject"))))
            if obj is not None and obj.class_id != 1:
                return None, "unresolved_parent"
        return None, "unresolved_parent"

    def overview(self, obj: Block) -> dict:
        if obj.class_id == 1001:
            source = _reference(obj.get("m_SourcePrefab"))
            return self._row(obj, "prefab_instance", source_prefab=self._target(source) if source else None)
        path, hierarchy_status = self._hierarchy(obj)
        row = self._row(obj, "game_object", name=_scalar(obj.get("m_Name")), object_path=path,
                        hierarchy_status=hierarchy_status, active_self=_flag(obj.get("m_IsActive")),
                        stripped=obj.stripped)
        if instance := self._prefab_instance(obj):
            row["prefab_instance_file_id"] = instance.file_id
        if reference := _reference(obj.get("m_CorrespondingSourceObject")):
            if reference["file_id"] != "0":
                row["source_object"] = self._target(reference)
        return row

    def _event_target(self, reference: dict) -> dict:
        target = self._target(reference)
        if target["status"] == "local_file_id":
            block = self.blocks[reference["file_id"]]
            if script := _reference(block.get("m_Script")):
                target["script"] = self._target(script)
        return target

    def _events(self, block: Block, section: list[Member]):
        event_id = None
        for index, member in enumerate(section):
            if member.key == "eventID" and member.item:
                event_id = _scalar(member)
            if member.key != "m_PersistentCalls" or member.value:
                continue
            calls = next(iter(_contents(section, index)), None)
            if calls is None or calls.key != "m_Calls":
                continue
            name = section[0].key
            if calls.value == "[]":
                yield self._row(block, "field", calls.line, field=name, value=[], status="serialized_empty_calls",
                                event_id=event_id)
                continue
            for item in _items(_contents(section, index + 1)):
                method = item.get("m_MethodName")
                target = _reference(item.get("m_Target"))
                state = _scalar(item.get("m_CallState"))
                yield self._row(
                    block, "event_listener", (method or item.get("m_Target") or calls).line,
                    field=name, method_name=_scalar(method), call_state=int(state) if state in {"0", "1", "2"} else None,
                    target=self._event_target(target) if target else None, event_id=event_id,
                )

    def _fields(self, block: Block):
        for name, section in block.sections.items():
            member = section[0]
            if member.opaque:
                yield self._row(block, "field", member.line, field=name, value=None, truncated=True,
                                status="multiline_scalar_requires_read_file")
                continue
            if not member.value:
                yield from self._events(block, section)
                continue
            if name in BOOKKEEPING:
                continue
            if reference := _reference(member):
                yield self._row(block, "field", member.line, field=name, reference=self._target(reference))
            elif not member.value.startswith(("{", "[")):
                value = self.project._line(member.line, _scalar(member) or "")
                yield self._row(block, "field", member.line, field=name,
                                value=value["text"], truncated=value["truncated"])

    def details(self, obj: Block):
        row = self.overview(obj)
        if obj.class_id == 1001:
            yield row
            yield from self._overrides(obj, _reference(obj.get("m_SourcePrefab")))
            return
        instance = self._prefab_instance(obj)
        corresponding = _reference(obj.get("m_CorrespondingSourceObject"))
        source = _reference(instance.get("m_SourcePrefab")) if instance else None
        if instance and corresponding and corresponding["file_id"] != "0":
            row["source_object"] = self._direct_source_target(corresponding, source)
        yield row
        for item, reference, component in self._components(obj):
            if component is None:
                yield self._row(obj, "field", item.line, field="m_Component", reference=self._target(reference))
                continue
            owner = _local_id(_reference(component.get("m_GameObject")))
            if owner != obj.file_id:
                yield self._row(obj, "field", item.line, field="m_Component",
                                reference={**self._target(reference), "status": "unverified_component_owner"})
                continue
            script = _reference(component.get("m_Script"))
            yield self._row(component, "component", object_file_id=obj.file_id, class_id=component.class_id,
                            component_type=component.name, enabled=_flag(component.get("m_Enabled")),
                            script=self._target(script) if script else None)
            yield from self._fields(component)
        resolved = row.get("source_object")
        if instance and resolved and resolved.get("status") == "source_file_id":
            blocks, _ = self._source_blocks(resolved["path"])
            source_obj = blocks[resolved["file_id"]]
            targets = {source_obj.file_id}
            targets.update(component.file_id for _, _, component in self._components(source_obj, blocks)
                           if component and _local_id(_reference(component.get("m_GameObject"))) == source_obj.file_id)
            yield from self._overrides(instance, source, targets)


def read_asset_objects(assets: "Assets", path: str, object_path: str | None = None,
                       file_id: str | None = None, limit: int | None = None, cursor: str | None = None) -> Page:
    project = assets.project
    limit = project._limit(limit)
    entry = project.entry(path)
    if PurePosixPath(entry.path.casefold()).suffix not in ASSET_EXTENSIONS:
        raise ProjectError("UNSUPPORTED_SERIALIZATION", "Use a Unity text serialized .unity or .prefab")
    if object_path is not None and file_id is not None:
        raise ProjectError("INVALID_ARGUMENT", "Select either object_path or file_id")
    if file_id is not None:
        if not FILE_ID.fullmatch(file_id):
            raise ProjectError("INVALID_ARGUMENT", "Use a decimal FileID string")
        file_id = str(int(file_id))
    binding = ("asset_objects", entry.path.casefold(), object_path, file_id)
    project.pagination.offset(binding, cursor)
    query = ObjectQuery(assets, entry.path, _blocks(project.text(entry)))
    objects = (obj for obj in query.blocks.values() if obj.class_id in OBJECTS)
    selection = "all"
    if object_path is None and file_id is None:
        rows = (query.overview(obj) for obj in objects)
    else:
        if file_id is not None:
            selected = [obj for obj in objects if obj.file_id == file_id]
        else:
            selected = [obj for obj in objects if obj.class_id == 1 and query._hierarchy(obj)[0] == object_path]
        if not selected:
            raise ProjectError("OBJECT_NOT_FOUND", "The asset has no GameObject or Prefab instance matching the selector")
        selection = "selected" if len(selected) == 1 else "ambiguous"
        rows = query.details(selected[0]) if len(selected) == 1 else (query.overview(obj) for obj in selected)
    page = project.pagination.page(rows, limit, binding=binding, cursor=cursor)
    page.details.update(selection=selection, analysis="serialized_objects")
    page.truncated |= any(row.get("truncated", False) for row in page.data)
    return page

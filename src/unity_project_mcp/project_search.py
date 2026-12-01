import heapq
import re
from itertools import repeat
from operator import itemgetter
from pathlib import PurePosixPath
from time import monotonic
from typing import TYPE_CHECKING, Literal

from .errors import ProjectError
from .models import Page
from .security import ensure_no_links
from .textfiles import decode_text, is_text_path, text_lines

if TYPE_CHECKING:
    from .git import Entry
    from .project import Project


SearchKind = Literal["file", "definition", "config", "test", "documentation"]
KIND_RANK = {kind: rank for rank, kind in enumerate(("definition", "config", "test", "documentation", "file"))}
CONFIG_EXTENSIONS = frozenset({
    ".asset", ".asmdef", ".asmref", ".cfg", ".config", ".csv", ".ini", ".inputactions", ".json",
    ".plist", ".toml", ".tsv", ".xml", ".yaml", ".yml",
})
DOC_EXTENSIONS = frozenset({".md", ".markdown", ".rst", ".txt"})
TEST_DIRECTORIES = frozenset({"test", "tests", "localtests"})
TEST_ATTRIBUTE = re.compile(r"^[ \t]*\[(?:[\w.]+\.)?(?:Test|TestCase|TestCaseSource|TestFixture|UnityTest)(?=[(,\] \t])", re.M)
TYPE_DECLARATION = re.compile(
    r"^(?:\[[^]\n]*\][ \t]*)*"
    r"(?:(?:public|internal|protected|private|file|new|unsafe|static|abstract|sealed|partial|readonly|ref)[ \t]+)*"
    r"(?:class|struct|interface|enum|record(?:[ \t]+(?:class|struct))?)[ \t]+(?P<name>@?[^\W\d]\w*)"
)
NON_CODE_START = re.compile(r"""//|/\*|\$?@"|@\$"|(?P<raw>"{3,})|["']""")
VERBATIM_STRING = re.compile(r'(?:""|[^"])*(?:"|\Z)')
QUOTED_LITERALS = {
    '"': re.compile(r'(?:\\[^\n]|[^"\\\n])*"?'),
    "'": re.compile(r"(?:\\[^\n]|[^'\\\n])*'?"),
}


def _content_kinds(path: PurePosixPath, settings_dir: PurePosixPath, selected: tuple[str, ...]) -> set[str]:
    kinds = set()
    if path.suffix == ".cs":
        kinds.update(("definition", "test"))
    if path.suffix in CONFIG_EXTENSIONS or (path.is_relative_to(settings_dir) and is_text_path(path.as_posix())):
        kinds.add("config")
    if path.suffix in DOC_EXTENSIONS or path.name in {"readme", "changelog"}:
        kinds.add("documentation")
    return kinds.intersection(selected)


def _code_text(text: str, deadline: float) -> str:
    """Mask comment and string spans while keeping declaration line numbers."""
    parts = []
    start = 0
    while marker := NON_CODE_START.search(text, start):
        _check_deadline(deadline)
        parts.append(text[start:marker.start()])
        token = marker[0]
        if token == "//":
            end = text.find("\n", marker.end())
        elif token == "/*" or marker["raw"]:
            delimiter = "*/" if token == "/*" else token
            end = text.find(delimiter, marker.end())
            if end >= 0:
                end += len(delimiter)
        elif token in QUOTED_LITERALS:
            end = QUOTED_LITERALS[token].match(text, marker.end()).end()
        else:
            end = VERBATIM_STRING.match(text, marker.end()).end()
        start = len(text) if end < 0 else end
        parts.append(" " + "\n" * text.count("\n", marker.start(), start) + " ")
    parts.append(text[start:])
    return "".join(parts)


def _ranked_text_rows(project: "Project", entry: "Entry", text: str, kinds: set[str],
                      needle: str, word: re.Pattern, deadline: float):
    if needle not in text.casefold():
        return
    path_key = entry.path.casefold()
    if "test" in kinds:
        test_path = PurePosixPath(path_key)
        if not (TEST_DIRECTORIES.intersection(test_path.parts[:-1])
                or test_path.name.endswith(("tests.cs", "test.cs")) or TEST_ATTRIBUTE.search(text)):
            kinds.remove("test")
    best = {}
    code_lines = text_lines(_code_text(text, deadline)) if "definition" in kinds else repeat("")
    for number, (line, code) in enumerate(zip(text_lines(text), code_lines), 1):
        _check_deadline(deadline)
        folded = line.casefold()
        if needle not in folded:
            continue
        for kind in kinds:
            if kind == "definition":
                declaration = TYPE_DECLARATION.match(code.lstrip())
                if not declaration:
                    continue
                identifier = declaration["name"].lstrip("@").casefold()
                if needle not in identifier:
                    continue
                exact = needle == identifier
                match = "declaration_candidate"
            else:
                exact = word.search(folded) is not None
                match = "text"
            rank = (not exact, KIND_RANK[kind], path_key, number)
            if kind not in best or rank < best[kind][0]:
                row = project._line(number, line)
                row.update(kind=kind, match=match, path=entry.path)
                best[kind] = (rank, row)
    if best:
        ensure_no_links(project.repository_root, entry.path)
        yield from best.values()


def _check_deadline(deadline: float) -> None:
    if monotonic() >= deadline:
        raise ProjectError("SEARCH_TIMEOUT", "Search exceeded its time limit")


def search_project(project: "Project", query: str, path: str | None = None,
                   kinds: list[SearchKind] | None = None, limit: int | None = None,
                   cursor: str | None = None) -> Page:
    needle = query.casefold()
    scope, limit = project._scope(path), project._limit(limit)
    selected = tuple(sorted(KIND_RANK if kinds is None else set(kinds)))
    if not selected or not KIND_RANK.keys() >= set(selected):
        raise ProjectError("INVALID_ARGUMENT", "Select at least one supported search kind")
    binding = ("project_search", scope, needle, selected)
    offset = project.pagination.offset(binding, cursor)
    word = re.compile(rf"(?<!\w){re.escape(needle)}(?!\w)")
    deadline = project._search_deadline()
    settings_dir = PurePosixPath(project.unity_path.casefold(), "projectsettings")
    skipped = 0
    interrupted = None

    def content_entries():
        nonlocal skipped
        for entry in project._files_in(scope):
            _check_deadline(deadline)
            if not _content_kinds(PurePosixPath(entry.path.casefold()), settings_dir, selected):
                continue
            if entry.size > project.limits.max_text_file_bytes:
                skipped += 1
            else:
                yield entry

    def rows():
        nonlocal skipped, interrupted
        try:
            if "file" in selected:
                for entry in project._files_in(scope):
                    _check_deadline(deadline)
                    key = entry.path.casefold()
                    if needle in key:
                        ensure_no_links(project.repository_root, entry.path)
                        filename = PurePosixPath(key)
                        exact = needle in {key, filename.name, filename.stem}
                        yield (not exact, KIND_RANK["file"], key, 0), {
                            "kind": "file", "match": "path", "path": entry.path,
                        }
            if selected != ("file",):
                for entry, raw in project.git.blobs(content_entries(), deadline=deadline):
                    _check_deadline(deadline)
                    try:
                        text = decode_text(raw)
                    except ProjectError as exc:
                        if exc.code not in {"BINARY_FILE", "GIT_LFS_POINTER"}:
                            raise
                        skipped += 1
                        continue
                    text = project._redact_file_text(entry, text)
                    entry_kinds = _content_kinds(PurePosixPath(entry.path.casefold()), settings_dir, selected)
                    yield from _ranked_text_rows(project, entry, text, entry_kinds, needle, word, deadline)
        except ProjectError as exc:
            if exc.code != "SEARCH_TIMEOUT" or cursor is not None:
                raise
            interrupted = exc

    # Keep only the candidates necessary to materialize this page plus lookahead.
    ranked = heapq.nsmallest(offset + limit + 1, rows(), key=itemgetter(0))
    if interrupted is not None and not ranked:
        raise interrupted
    page = project.pagination.page((row for _, row in ranked), limit, binding=binding, cursor=cursor)
    page.details.update(kinds=list(selected), skipped_files=skipped)
    page.truncated |= bool(skipped or any(row.get("truncated") for row in page.data))
    if interrupted is not None:
        page.truncated = True
        page.next_cursor = None
        page.details["partial_reason"] = interrupted.code
    return page

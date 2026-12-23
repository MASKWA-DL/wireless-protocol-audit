"""Syntax-aware source ranges. All internal intervals are zero-based, half-open."""

import re
from bisect import bisect_right
from functools import lru_cache
from importlib import import_module
from pathlib import Path

MAX_WINDOW_CHARS = 14_000
WINDOW_LINES = 76
WINDOW_STEP = 60

_DEFINITIONS = {
    "function_definition", "class_definition", "decorated_definition",
    "template_declaration", "class_specifier", "struct_specifier", "union_specifier",
    "enum_specifier", "type_definition",
}
_SCOPES = {
    "module", "translation_unit", "declaration_list", "field_declaration_list",
    "compound_statement", "block", "preproc_if", "preproc_ifdef", "preproc_else",
    "preproc_elif", "preproc_elifdef",
}
_CONTAINERS = _SCOPES | {"namespace_definition", "linkage_specification", "ERROR"}
_CPP_HEADER = re.compile(rb"(?m)^[ \t]*(?:template\s*<|(?:class|namespace)\s+\w+)")
_OPEN = re.compile(r'\s*(?:#\s*(?:if|ifdef|ifndef|else|elif)\b|(?:inline\s+)?namespace\b|extern\s+"C"\s*\{)')
_CLOSE = re.compile(r"\s*(?:#\s*endif\b|}\s*;?\s*(?://.*)?$)")


@lru_cache(maxsize=3)
def _grammar(language):
    from tree_sitter import Language
    return Language(import_module("tree_sitter_" + language).language())


def _parse(language, data):
    from tree_sitter import Parser
    return Parser(_grammar(language)).parse(data).root_node


def _end(node):
    # A preprocessor directive can end at column zero of the next line.
    row, column = node.end_point
    return row + bool(column)


def _boundaries(root, offsets, limit):
    """Find outer definitions and safe secondary cuts inside large blocks."""
    units, cuts = [], {}
    stack = [(root, 0, False)]
    while stack:
        node, depth, inside = stack.pop()
        start, end = node.start_point.row, _end(node)
        if not inside and node.type in _DEFINITIONS:
            # Keep a contiguous documentation comment with the declaration.
            previous = node.prev_named_sibling
            while previous is not None and previous.type == "comment" and _end(previous) == start:
                before = previous.prev_named_sibling
                if before is not None and _end(before) > previous.start_point.row:
                    break
                start = previous.start_point.row
                previous = before
            if units and start < units[-1][1]:
                # Two definitions sharing a physical line cannot be quoted separately.
                units[-1] = (units[-1][0], max(end, units[-1][1]), "definitions")
            else:
                units.append((start, end, node.type))
            inside = True
        if inside and node.type not in _SCOPES and offsets[end] - offsets[start] <= limit + 1:
            continue
        if not inside and node.type not in _CONTAINERS:
            continue
        children = node.named_children
        if node.type in _SCOPES:
            for child in children:
                if child.type != "comment":
                    boundary = _end(child)
                    cuts[boundary] = min(depth, cuts.get(boundary, depth))
        stack.extend((child, depth + 1, inside) for child in reversed(children))
    # A comment-only footer belongs with the final definition if it fits.
    if units and root.named_child_count:
        start, end, kind = units[-1]
        last = root.named_child(root.named_child_count - 1)
        if last.type == "comment" and offsets[_end(last)] - offsets[start] <= limit + 1:
            prev = last
            while prev is not None and prev.type == "comment":
                prev = prev.prev_named_sibling
            if prev is not None and _end(prev) == end:
                units[-1] = (start, _end(last), kind)
    return units, cuts


def _attach_wrappers(units, lines, offsets, limit):
    """Avoid standalone windows containing only a guard or namespace brace."""
    cursor = 0
    for i, (start, end, kind) in enumerate(units):
        following = units[i + 1][0] if i + 1 < len(units) else len(lines)
        for row in range(end, following):
            if not lines[row].strip():
                continue
            if not _CLOSE.match(lines[row]) or offsets[row + 1] - offsets[start] > limit + 1:
                break
            end = row + 1
        for row in range(start - 1, cursor - 1, -1):
            if not lines[row].strip():
                continue
            if not _OPEN.match(lines[row]) or offsets[end] - offsets[row] > limit + 1:
                break
            start = row
        yield start, end, kind
        cursor = end


def source_segments(file, lines, *, limit=MAX_WINDOW_CHARS):
    """Return parser diagnostics and (start, end, kind) ranges in source order."""
    suffix = Path(file).suffix.lower()
    language = {".py": "python", ".c": "c", ".h": "c"}.get(suffix, "cpp")
    offsets = [0]
    for i, line in enumerate(lines, 1):
        if len(line) > limit and line.strip():
            raise ValueError(f"Review a smaller excerpt of {file}, starting near line {i}.")
        offsets.append(offsets[-1] + len(line) + 1)

    # Match the exact splitlines() numbering used for quoting and editing.
    data = ("\n".join(lines) + "\n").encode("utf-8")
    if suffix == ".h" and _CPP_HEADER.search(data):
        language = "cpp"
    info = {"language": language, "segmentation": "cst"}
    try:
        root = _parse(language, data)
        if suffix == ".h" and language == "c" and root.has_error:
            try:
                cpp = _parse("cpp", data)
            except (ImportError, OSError, ValueError, RuntimeError):
                pass  # Keep the available C tree.
            else:
                if not cpp.has_error:
                    root, info["language"] = cpp, "cpp"
    except (ImportError, OSError, ValueError, RuntimeError) as error:
        root = None
        info["fallback_reason"] = str(error)

    ranges = []
    if root is None or root.is_error:
        info["segmentation"] = "lines"
        info.setdefault("fallback_reason", "unparsed")
        start = 0
        while start < len(lines):
            end = min(start + WINDOW_LINES, bisect_right(offsets, offsets[start] + limit + 1) - 1)
            end = max(start + 1, end)
            ranges.append((start, end, "lines"))
            if end == len(lines):
                break
            start = min(start + WINDOW_STEP, end)
        return info, ranges

    if root.has_error:
        info["segmentation"] = "cst_partial"
    units, cuts = _boundaries(root, offsets, limit)

    def emit(start, end, kind):
        while start < end:
            stop = bisect_right(offsets, offsets[start] + limit + 1, start, end + 1) - 1
            if stop == end:
                ranges.append((start, end, kind))
                break
            # Prefer the shallowest statement boundary, then the latest one.
            choices = (i for i in range(start + 1, stop + 1) if i in cuts)
            split = min(choices, key=lambda i: (cuts[i], -i), default=None)
            stop = split or max(start + 1, stop)
            ranges.append((start, stop, "statements" if split else "lines"))
            start = stop

    cursor = 0
    for start, end, kind in _attach_wrappers(units, lines, offsets, limit):
        emit(cursor, start, "other")
        emit(start, end, kind)
        cursor = end
    emit(cursor, len(lines), "other")
    return info, ranges

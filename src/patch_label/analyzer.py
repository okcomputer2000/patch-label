from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from .dataset import discover_candidate_example
from .patching import Hunk, apply_context_patch, parse_unified_patch

try:
    import z3
except ImportError:  # pragma: no cover - exercised when the optional solver is absent
    z3 = None

try:
    from tree_sitter import Language, Parser
    import tree_sitter_java
except ImportError:  # pragma: no cover - dependency is installed by the project
    Language = None
    Parser = None
    tree_sitter_java = None


@dataclass(frozen=True, slots=True)
class PatchUnit:
    index: int
    header: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    old_lines: tuple[str, ...]
    new_lines: tuple[str, ...]
    applied_line: int | None
    source_file: str | None
    old_changed_ranges: tuple[tuple[int, int], ...]
    new_changed_ranges: tuple[tuple[int, int], ...]
    old_applied_line: int | None = None
    old_actual_changed_ranges: tuple[tuple[int, int], ...] = ()
    new_actual_changed_ranges: tuple[tuple[int, int], ...] = ()
    edit_shifts: tuple[tuple[int, int], ...] = ()

    @property
    def old_end(self) -> int:
        return self.old_start + max(self.old_count, 1) - 1

    @property
    def new_end(self) -> int:
        return self.new_start + max(self.new_count, 1) - 1

    @property
    def effective_old_start(self) -> int:
        if self.old_applied_line is not None:
            return self.old_applied_line
        if self.applied_line is not None:
            return self.applied_line
        return self.old_start

    @property
    def effective_old_end(self) -> int:
        span = len(self.old_lines) if self.old_lines else self.old_count
        return self.effective_old_start + max(span, 1) - 1

    @property
    def effective_new_start(self) -> int:
        return self.applied_line if self.applied_line is not None else self.new_start

    @property
    def effective_new_end(self) -> int:
        span = len(self.new_lines) if self.new_lines else self.new_count
        return self.effective_new_start + max(span, 1) - 1

    @property
    def new_line_delta(self) -> int:
        if self.old_lines or self.new_lines:
            return len(self.new_lines) - len(self.old_lines)
        return self.new_count - self.old_count


def _is_non_code_line(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith(("//", "/*", "*", "*/"))


def _anchor_lines_for_insertion(
    anchors: list[int],
    context_lines: list[tuple[int, str]],
) -> list[int]:
    if not anchors:
        return []
    context_by_line = {line_no: text for line_no, text in context_lines}
    code_context_lines = [line_no for line_no, text in context_lines if not _is_non_code_line(text)]
    result: list[int] = []
    for anchor in sorted(set(anchors)):
        result.append(max(1, anchor - 1))
        result.append(anchor)
        anchor_text = context_by_line.get(anchor)
        if anchor_text is not None and _is_non_code_line(anchor_text):
            after = [line_no for line_no in code_context_lines if line_no >= anchor]
            before = [line_no for line_no in code_context_lines if line_no < anchor]
            if after:
                result.append(after[0])
            elif before:
                result.append(before[-1])
    return sorted(set(result))


def _hunk_numbers(hunk: Hunk) -> tuple[int, int, int, int]:
    match = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", hunk.header)
    if match is None:
        raise ValueError(f"Unsupported hunk header: {hunk.header}")
    old_start, old_count, new_start, new_count = match.groups()
    return int(old_start), int(old_count or 1), int(new_start), int(new_count or 1)


def load_patch_units(patch_file: Path, manifest_file: Path | None = None) -> list[PatchUnit]:
    hunks = parse_unified_patch(patch_file)
    manifest_hunks: dict[int, dict[str, Any]] = {}
    if manifest_file is not None and manifest_file.is_file():
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        manifest_hunks = {int(item["hunk"]): item for item in manifest.get("hunks", [])}
    units: list[PatchUnit] = []
    prior_deltas: dict[str, list[tuple[int, int]]] = {}
    for index, hunk in enumerate(hunks, start=1):
        old_start, old_count, new_start, new_count = _hunk_numbers(hunk)
        applied = manifest_hunks.get(index, {})
        applied_line = int(applied["line"]) if applied.get("line") is not None else None
        source_file = applied.get("source_file")
        source_key = str(source_file or hunk.source_path or "").replace("\\", "/")
        delta = len(hunk.new_lines) - len(hunk.old_lines)
        if applied_line is not None:
            prior_shift = sum(
                prev_delta
                for prev_new_start, prev_delta in prior_deltas.get(source_key, [])
                if prev_new_start < applied_line
            )
            old_base = max(1, applied_line - prior_shift)
            new_base = applied_line
            prior_deltas.setdefault(source_key, []).append((applied_line, delta))
        else:
            old_base = old_start
            new_base = new_start
        old_line = old_base
        new_line = new_base
        old_changed: list[int] = []
        new_changed: list[int] = []
        old_deleted_texts: list[str] = []
        new_added_texts: list[str] = []
        insert_old_anchors: list[int] = []
        delete_new_anchors: list[int] = []
        old_context_lines: list[tuple[int, str]] = []
        new_context_lines: list[tuple[int, str]] = []
        edit_shifts: list[tuple[int, int]] = []
        run_old = 0
        run_new = 0
        for line in hunk.lines:
            prefix = line[:1]
            content = line[1:]
            if prefix == "-":
                old_changed.append(old_line)
                old_deleted_texts.append(content)
                delete_new_anchors.append(new_line)
                run_old += 1
                old_line += 1
            elif prefix == "+":
                new_changed.append(new_line)
                new_added_texts.append(content)
                insert_old_anchors.append(old_line)
                run_new += 1
                new_line += 1
            else:
                if run_old or run_new:
                    if run_new != run_old:
                        edit_shifts.append((new_line - 1, run_new - run_old))
                    run_old = 0
                    run_new = 0
                old_context_lines.append((old_line, content))
                new_context_lines.append((new_line, content))
                old_line += 1
                new_line += 1
        if run_old or run_new:
            if run_new != run_old:
                edit_shifts.append((new_line - 1, run_new - run_old))
        old_actual_changed = list(old_changed)
        new_actual_changed = list(new_changed)
        if not old_changed and insert_old_anchors:
            old_changed = _anchor_lines_for_insertion(insert_old_anchors, old_context_lines)
        elif (
            old_changed
            and all(_is_non_code_line(text) for text in old_deleted_texts)
            and any(not _is_non_code_line(text) for text in new_added_texts)
        ):
            code_after = [
                line_no
                for line_no, text in old_context_lines
                if line_no > max(old_changed) and not _is_non_code_line(text)
            ]
            code_before = [
                line_no
                for line_no, text in old_context_lines
                if line_no < min(old_changed) and not _is_non_code_line(text)
            ]
            if code_after:
                old_changed = sorted(set([*old_changed, code_after[0]]))
            elif code_before:
                old_changed = sorted(set([*old_changed, code_before[-1]]))
        if not new_changed and delete_new_anchors:
            new_changed = _anchor_lines_for_insertion(delete_new_anchors, new_context_lines)
        units.append(PatchUnit(
            index=index,
            header=hunk.header,
            old_start=old_start,
            old_count=old_count,
            new_start=new_start,
            new_count=new_count,
            old_lines=hunk.old_lines,
            new_lines=hunk.new_lines,
            applied_line=applied_line,
            source_file=source_file,
            old_changed_ranges=_ranges(old_changed),
            new_changed_ranges=_ranges(new_changed),
            old_applied_line=old_base if applied_line is not None else None,
            old_actual_changed_ranges=_ranges(old_actual_changed),
            new_actual_changed_ranges=_ranges(new_actual_changed),
            edit_shifts=tuple(edit_shifts),
        ))
    return units


def _ranges(lines: list[int]) -> tuple[tuple[int, int], ...]:
    if not lines:
        return ()
    result: list[tuple[int, int]] = []
    start = previous = lines[0]
    for line in lines[1:]:
        if line != previous + 1:
            result.append((start, previous))
            start = line
        previous = line
    result.append((start, previous))
    return tuple(result)


def _line_interval(node: dict[str, Any]) -> tuple[int, int] | None:
    start, end = node.get("start_line"), node.get("end_line")
    if not isinstance(start, int) or not isinstance(end, int) or start < 0 or end < 0:
        return None
    return start, max(start, end)


def _overlaps(node: dict[str, Any], start: int, end: int) -> bool:
    interval = _line_interval(node)
    return interval is not None and interval[0] <= end and start <= interval[1]


def _path_labels(document: dict[str, Any], wanted: str) -> list[dict[str, Any]]:
    by_id = {path["id"]: path for path in document.get("path_set", [])}
    return [
        {"path": by_id[item["path_id"]], "label": item}
        for item in document.get("labels", [])
        if item.get("label") == wanted and item.get("path_id") in by_id
    ]


def _path_test_ids(
    document: dict[str, Any], path_id: str, wanted: str
) -> set[str]:
    return {
        str(item["test_id"])
        for item in document.get("labels", [])
        if item.get("path_id") == path_id
        and item.get("label") == wanted
        and item.get("test_id")
    }


def _normalize_test_selector(value: str) -> str:
    return re.sub(r"\[[^\]]*\]$", "", value.strip())


def _trigger_test_set(document: dict[str, Any]) -> set[str]:
    raw = document.get("metadata", {}).get("tests.trigger", [])
    if isinstance(raw, str):
        items = [part.strip() for part in raw.splitlines() if part.strip()]
    elif isinstance(raw, list):
        items = [str(part).strip() for part in raw if str(part).strip()]
    else:
        items = []
    result: set[str] = set()
    for item in items:
        result.add(item)
        result.add(_normalize_test_selector(item))
    return result


def _filter_baseline_noise_false_labels(
    buggy: dict[str, Any], patched: dict[str, Any]
) -> list[str]:
    """Filter false labels from non-trigger tests that fail identically in both phases."""
    triggers = _trigger_test_set(buggy) | _trigger_test_set(patched)
    if not triggers:
        return []

    def reports(doc: dict[str, Any]) -> dict[str, str]:
        failed = {row.get("test_id") for row in doc.get("labels", []) if row.get("label") == "false"}
        return {
            row["test"]["selector"]: row["failure_report_sha256"]
            for row in doc.get("tests", [])
            if row.get("execution_status") == "failed" and row.get("failure_report_sha256")
            and row.get("test", {}).get("selector") in failed
            and row["test"].get("granularity", "method") == "method"
            and not any(_normalize_test_selector(name) in triggers for name in row.get("failing_tests", []))
        }

    before, after = reports(buggy), reports(patched)
    noise_tests = sorted(
        name for name, digest in before.items()
        if _normalize_test_selector(name) not in triggers and after.get(name) == digest
    )
    if not noise_tests:
        return []
    noise_set = set(noise_tests)
    for document in (buggy, patched):
        document["labels"] = [
            item
            for item in document.get("labels", [])
            if not (
                item.get("label") == "false"
                and item.get("test_id")
                and item["test_id"] in noise_set
            )
        ]
    return noise_tests


def _node_key(node: dict[str, Any]) -> tuple[Any, ...]:
    interval = _line_interval(node)
    return interval if interval is not None else (node.get("virtual"), node.get("id", "").rsplit(":", 1)[-1])


def _path_signature(document: dict[str, Any], path: dict[str, Any], unit: PatchUnit | None = None) -> tuple[Any, ...]:
    nodes = {node["id"]: node for node in document["graph"]["nodes"]}
    values: list[Any] = [path.get("method_id")]
    for node_id in path.get("nodes", []):
        node = nodes.get(node_id, {"id": node_id})
        if unit is not None:
            start, end = unit.new_start, unit.new_end
            if _overlaps(node, start, end):
                values.append(("PATCH",))
                continue
        values.append(_node_key(node))
    return tuple(values)


def _unit_class_name(unit: PatchUnit) -> str:
    source_file = unit.source_file or ""
    return Path(source_file.replace("\\", "/")).stem if source_file else ""


def _node_matches_unit_file(node: dict[str, Any], unit: PatchUnit) -> bool:
    class_name = _unit_class_name(unit)
    if not class_name:
        return True
    simple = str(node.get("class_name", "")).rsplit(".", 1)[-1]
    return not simple or simple == class_name or simple.startswith(f"{class_name}$")


def _nodes_by_id(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    cached = document.get("_nodes_by_id_cache")
    if isinstance(cached, dict):
        return cached
    nodes = {node["id"]: node for node in document["graph"]["nodes"]}
    document["_nodes_by_id_cache"] = nodes
    return nodes


def _outside_signature(
    document: dict[str, Any],
    path: dict[str, Any],
    units: list[PatchUnit],
    *,
    patched: bool = False,
) -> tuple[Any, ...]:
    nodes = _nodes_by_id(document)
    values: list[Any] = [path.get("method_id")]
    for node_id in path.get("nodes", []):
        node = nodes.get(node_id, {"id": node_id})
        relevant_units = [unit for unit in units if _node_matches_unit_file(node, unit)]
        if patched:
            if any(
                _overlaps(node, start, end)
                for unit in relevant_units
                for start, end in unit.new_actual_changed_ranges
            ):
                continue
            interval = _line_interval(node)
            if interval is not None:
                shift = sum(
                    delta
                    for unit in relevant_units
                    for end_line, delta in unit.edit_shifts
                    if end_line < interval[0]
                )
                values.append((interval[0] - shift, interval[1] - shift))
            else:
                values.append(_node_key(node))
        else:
            if any(
                _overlaps(node, start, end)
                for unit in relevant_units
                for start, end in unit.old_actual_changed_ranges
            ):
                continue
            values.append(_node_key(node))
    return tuple(values)


def _path_touches_units(document: dict[str, Any], path: dict[str, Any], units: list[PatchUnit]) -> bool:
    nodes = _nodes_by_id(document)
    path_nodes = [nodes[node_id] for node_id in path.get("nodes", []) if node_id in nodes]
    return any(
        any(
            any(_overlaps(node, start, end) for start, end in unit.old_changed_ranges)
            for unit in units
        )
        for node in path_nodes
    )


def _path_touches_any_unit(
    document: dict[str, Any], path: dict[str, Any], units: list[PatchUnit], *, patched: bool
) -> bool:
    return any(_path_touches_unit(document, path, unit, patched=patched) for unit in units)


def _unit_matching_node_ids(
    document: dict[str, Any], unit: PatchUnit, *, patched: bool
) -> set[str]:
    ranges = unit.new_changed_ranges if patched else unit.old_changed_ranges
    if not ranges:
        return set()
    cache = document.setdefault("_unit_match_cache", {})
    cache_key = (
        unit.index,
        patched,
        unit.source_file,
        ranges,
        unit.effective_new_start if patched else unit.effective_old_start,
    )
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    graph_nodes = document.get("graph", {}).get("nodes", [])
    direct = [
        node
        for node in graph_nodes
        if not node.get("virtual")
        and _node_matches_unit_file(node, unit)
        and any(_overlaps(node, start, end) for start, end in ranges)
    ]
    if direct:
        non_clinit = [
            node for node in direct if "#<clinit>(" not in str(node.get("method_id", ""))
        ]
        if non_clinit:
            filtered: list[dict[str, Any]] = []
            for node in direct:
                if "#<clinit>(" in str(node.get("method_id", "")):
                    interval = _line_interval(node)
                    if interval is not None and (interval[1] - interval[0]) > 20:
                        continue
                filtered.append(node)
            direct = filtered or non_clinit
        matched = {str(node["id"]) for node in direct}
        cache[cache_key] = matched
        return matched

    # Fallback for changed lines that fall on multi-line statement continuations
    # or closing braces without their own bytecode LineNumberTable entry:
    # snap to the nearest preceding executable node within the hunk context window.
    win_start = unit.effective_new_start if patched else unit.effective_old_start
    first_change = min(start for start, _ in ranges)
    preceding: list[tuple[int, int, str]] = []
    for node in graph_nodes:
        if node.get("virtual") or not _node_matches_unit_file(node, unit):
            continue
        if "#<clinit>(" in str(node.get("method_id", "")):
            continue
        interval = _line_interval(node)
        if interval is None:
            continue
        if win_start <= interval[0] <= first_change:
            preceding.append((interval[1], interval[0], str(node["id"])))
    if not preceding:
        matched = set()
        cache[cache_key] = matched
        return matched
    best_end, best_start, _ = max(preceding)
    matched = {
        node_id
        for end, start, node_id in preceding
        if end == best_end and start == best_start
    }
    cache[cache_key] = matched
    return matched


def _path_touches_unit(
    document: dict[str, Any], path: dict[str, Any], unit: PatchUnit, *, patched: bool
) -> bool:
    matching_ids = _unit_matching_node_ids(document, unit, patched=patched)
    if not matching_ids:
        return False
    return any(node_id in matching_ids for node_id in path.get("nodes", []))


def _document_source_root(document: dict[str, Any]) -> Path | None:
    metadata = document.get("metadata", {})
    for recorded_root in (document.get("_analysis_source_root"), metadata.get("patch_label.source_root")):
        if recorded_root:
            root = Path(str(recorded_root))
            if root.is_dir():
                return root
    class_dir = metadata.get("dir.src.classes")
    classpath = metadata.get("cp.test", "")
    if class_dir and classpath:
        for entry in classpath.split(os.pathsep):
            candidate = Path(entry)
            if candidate.name in {"build", "classes"}:
                root = candidate.parent / str(class_dir)
                if root.is_dir():
                    return root
    patch_application = document.get("patch_application") or {}
    source_parts = tuple(Path(str(class_dir)).parts) if class_dir else ()
    for hunk in patch_application.get("hunks", []):
        source_file = Path(str(hunk.get("source_file", "")))
        parts = source_file.parts
        if source_parts:
            for index in range(len(parts) - len(source_parts) + 1):
                if parts[index : index + len(source_parts)] == source_parts:
                    root = Path(*parts[:index], *source_parts)
                    if root.is_dir():
                        return root
    return None


def _path_is_sat(document: dict[str, Any], path: dict[str, Any]) -> dict[str, Any]:
    edges = {(edge["source"], edge["target"]) for edge in document["graph"].get("edges", [])}
    path_edges = list(zip(path.get("nodes", []), path.get("nodes", [])[1:]))
    missing = [edge for edge in path_edges if edge not in edges]
    if missing:
        return {"sat": False, "solver": "structural", "missing_edges": missing}
    if z3 is None:
        return {"sat": True, "solver": "structural", "constraints": len(path_edges)}
    atoms: dict[str, Any] = {}
    variables: dict[str, Any] = {}
    axioms: list[Any] = []
    formula, evidence = _path_constraint(
        document, path, _document_source_root(document), atoms, variables, axioms=axioms
    )
    solved = _solve_formula(formula, atoms, variables, axioms=axioms)
    solved.update({
        "solver": "z3-source-expressions-with-abstract-fallback"
        if any(item.get("constraint_type") == "source_expression" for item in evidence)
        else "z3-abstract-branches",
        "edge_constraints": evidence,
    })
    return solved


def _modified_nodes(document: dict[str, Any], unit: PatchUnit, *, patched: bool) -> list[dict[str, Any]]:
    matching_ids = _unit_matching_node_ids(document, unit, patched=patched)
    if not matching_ids:
        return []
    return [
        node
        for node in document["graph"]["nodes"]
        if str(node.get("id")) in matching_ids
    ]


def _branch_evidence(buggy: dict[str, Any], patched: dict[str, Any], units: list[PatchUnit]) -> dict[str, Any]:
    old_nodes = {node["id"]: node for unit in units for node in _modified_nodes(buggy, unit, patched=False)}
    new_nodes = {node["id"]: node for unit in units for node in _modified_nodes(patched, unit, patched=True)}
    old_out: dict[tuple[Any, Any], int] = {}
    new_out: dict[tuple[Any, Any], int] = {}
    for document, selected, output in ((buggy, old_nodes, old_out), (patched, new_nodes, new_out)):
        outgoing: dict[str, set[str]] = {}
        for edge in document["graph"].get("edges", []):
            outgoing.setdefault(edge["source"], set()).add(edge["target"])
        for node in selected.values():
            key = (str(node.get("method_id", "")), _node_key(node))
            output[key] = max(output.get(key, 0), len(outgoing.get(node["id"], set())))
    increased_pairs = [
        (method_id, node_key)
        for (method_id, node_key), degree in new_out.items()
        if degree > old_out.get((method_id, node_key), 0) and degree > 1
    ]
    increased = [node_key for _, node_key in increased_pairs]
    increased_methods = sorted({method_id for method_id, _ in increased_pairs if method_id})
    return {
        "new_branch": bool(increased),
        "increased_branch_nodes": [list(key) for key in increased],
        "increased_branch_methods": increased_methods,
        "old_modified_node_count": len(old_nodes),
        "new_modified_node_count": len(new_nodes),
    }


def _classify_branch_target(
    target_node: dict[str, Any], expression: dict[str, Any]
) -> str | None:
    if expression.get("source_file") == "<patch-unit>":
        return None
    interval = _line_interval(target_node)
    if interval is None:
        target_id = str(target_node.get("id", ""))
        if target_id.endswith(":EXIT"):
            return "false"
        return None
    t_start, t_end = interval
    cond_start = int(expression["start_line"])
    cond_end = int(expression["end_line"])
    stmt_start = int(expression["statement_start_line"])
    stmt_end = int(expression["statement_end_line"])
    if t_end < stmt_start or t_start > stmt_end:
        return "false"

    body_start = expression.get("body_start_line")
    body_end = expression.get("body_end_line")
    alt_start = expression.get("alternative_start_line")
    alt_end = expression.get("alternative_end_line")

    overlaps_body = (
        body_start is not None
        and body_end is not None
        and t_start <= body_end
        and body_start <= t_end
    )
    overlaps_alt = (
        alt_start is not None
        and alt_end is not None
        and t_start <= alt_end
        and alt_start <= t_end
    )
    if overlaps_alt and not overlaps_body:
        return "false"
    if overlaps_alt and overlaps_body and body_end is not None and t_start > body_end:
        return "false"
    if overlaps_body:
        if cond_start <= t_start and t_end <= cond_end:
            return None
        outside_cond_in_body = (
            (t_start < cond_start and t_start >= body_start)
            or (t_end > cond_end and t_end <= body_end)
            or (t_start > cond_end and t_start <= body_end)
            or (t_end < cond_start and t_end >= body_start)
        )
        if outside_cond_in_body:
            return "true"
    return None


def _branch_choice(
    document: dict[str, Any],
    source: str,
    edge: dict[str, Any],
    outgoing: list[dict[str, Any]],
    expression: dict[str, Any] | None = None,
) -> tuple[str, str] | None:
    if len(outgoing) < 2:
        return None
    nodes = {node["id"]: node for node in document.get("graph", {}).get("nodes", [])}
    node = nodes.get(source, {"id": source})
    predicate = f"{node.get('method_id', '')}:{_node_key(node)}"
    ordered = sorted(outgoing, key=lambda item: (item.get("target", ""), item.get("kind", "")))
    kind = edge.get("kind")
    if kind in {"jump", "fallthrough"}:
        if expression is not None:
            direct = _classify_branch_target(nodes.get(edge.get("target", ""), {}), expression)
            if direct is not None:
                polarity = direct
            else:
                sibling_polarities = {
                    _classify_branch_target(nodes.get(other.get("target", ""), {}), expression)
                    for other in outgoing
                    if other is not edge and other.get("kind") in {"jump", "fallthrough"}
                }
                sibling_polarities.discard(None)
                if len(sibling_polarities) == 1:
                    other_pol = next(iter(sibling_polarities))
                    polarity = "false" if other_pol == "true" else "true"
                elif expression.get("statement_type") == "do_statement":
                    polarity = "true" if kind == "jump" else "false"
                else:
                    polarity = "false" if kind == "jump" else "true"
        else:
            polarity = "true" if kind == "jump" else "false"
    elif kind == "switch-case":
        polarity = f"case:{ordered.index(edge)}"
    elif kind == "switch-default":
        polarity = "default"
    else:
        polarity = f"edge:{ordered.index(edge)}"
    return predicate, polarity


def _java_parser() -> Any | None:
    if Language is None or Parser is None or tree_sitter_java is None:
        return None
    return Parser(Language(tree_sitter_java.language()))


def _body_line_range(body_node: Any | None) -> tuple[int | None, int | None]:
    if body_node is None:
        return None, None
    if body_node.type == "block":
        statements = [
            child
            for child in body_node.named_children
            if child.type not in {"line_comment", "block_comment", "comment"}
        ]
        if statements:
            return statements[0].start_point[0] + 1, statements[-1].end_point[0] + 1
    return body_node.start_point[0] + 1, body_node.end_point[0] + 1


def _branch_record(node: Any, condition: Any, source: bytes, source_file: str) -> dict[str, Any]:
    body_field = "consequence" if node.type == "if_statement" else "body"
    body_start, body_end = _body_line_range(node.child_by_field_name(body_field))
    alt_node = node.child_by_field_name("alternative") if node.type == "if_statement" else None
    alt_start, alt_end = _body_line_range(alt_node)
    return {
        "node": condition,
        "source": source,
        "statement_type": node.type,
        "start_line": condition.start_point[0] + 1,
        "end_line": condition.end_point[0] + 1,
        "statement_start_line": node.start_point[0] + 1,
        "statement_end_line": node.end_point[0] + 1,
        "body_start_line": body_start,
        "body_end_line": body_end,
        "alternative_start_line": alt_start,
        "alternative_end_line": alt_end,
        "source_file": source_file,
    }


_SOURCE_CONDITIONS_CACHE: dict[tuple[str, int, int], dict[int, list[dict[str, Any]]]] = {}


def _source_conditions(source_file: Path) -> dict[int, list[dict[str, Any]]]:
    """Extract branch conditions with tree-sitter source locations.

    The parser supplies Java syntax nodes and therefore handles nested calls,
    strings, comments, and multiline expressions without trying to tokenize
    Java with regular expressions.
    """
    if not source_file.is_file():
        return {}
    try:
        stat = source_file.stat()
    except OSError:
        return {}
    cache_key = (str(source_file.resolve()), stat.st_mtime_ns, stat.st_size)
    cached = _SOURCE_CONDITIONS_CACHE.get(cache_key)
    if cached is not None:
        return cached
    parser = _java_parser()
    if parser is None:
        return {}
    source = source_file.read_bytes()
    tree = parser.parse(source)
    conditions: dict[int, list[dict[str, Any]]] = {}
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in {"if_statement", "while_statement", "do_statement", "for_statement"}:
            condition = node.child_by_field_name("condition")
            if condition is not None:
                record = _branch_record(node, condition, source, str(source_file))
                conditions.setdefault(node.start_point[0] + 1, []).append(record)
        stack.extend(reversed(node.named_children))
    _SOURCE_CONDITIONS_CACHE[cache_key] = conditions
    return conditions


def _condition_from_lines(lines: tuple[str, ...]) -> dict[str, Any] | None:
    parser = _java_parser()
    if parser is None:
        return None
    body = "".join(lines)
    source = f"class __PatchLabel__ {{ void __condition__() {{\n{body}\n}} }}".encode()
    tree = parser.parse(source)
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in {"if_statement", "while_statement", "do_statement", "for_statement"}:
            condition = node.child_by_field_name("condition")
            if condition is not None:
                return _branch_record(node, condition, source, "<patch-unit>")
        stack.extend(reversed(node.named_children))
    return None


def _resolve_source_file_for_class(source_root: Path, class_name: str) -> Path | None:
    if not class_name:
        return None
    parts = class_name.split(".")
    pkg, simple = parts[:-1], parts[-1]
    if not simple:
        return None
    candidate_simple = simple
    while candidate_simple:
        candidate = source_root / Path(*pkg, candidate_simple).with_suffix(".java")
        if candidate.is_file():
            return candidate
        cut = candidate_simple.rfind("$")
        if cut <= 0:
            break
        candidate_simple = candidate_simple[:cut]
    return None


def _source_file_for_node(source_root: Path | None, node: dict[str, Any]) -> Path | None:
    if source_root is None:
        return None
    return _resolve_source_file_for_class(source_root, str(node.get("class_name", "")))


def _condition_for_node(
    source_root: Path | None,
    node: dict[str, Any],
    cache: dict[Path, dict[int, list[dict[str, Any]]]],
) -> dict[str, Any] | None:
    source_file = _source_file_for_node(source_root, node)
    interval = _line_interval(node)
    if source_file is None or interval is None:
        return None
    if source_file not in cache:
        cache[source_file] = _source_conditions(source_file)
    candidates = [
        record
        for records in cache[source_file].values()
        for record in records
        if record["statement_start_line"] <= interval[1]
        and interval[0] <= record["statement_end_line"]
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda record: (
            not (
                record["start_line"] <= interval[1]
                and interval[0] <= record["end_line"]
            ),
            abs(record["start_line"] - interval[0]),
            record["statement_end_line"] - record["statement_start_line"],
        ),
    )


def _node_text(node: Any, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace").strip()


_JAVA_CHAR_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "b": "\b",
    "f": "\f",
    "'": "'",
    '"': '"',
    "\\": "\\",
}


def _unescape_java_sequence(body: str, start: int) -> tuple[str, int] | None:
    if start >= len(body):
        return None
    ch = body[start]
    if ch != "\\":
        return ch, start + 1
    if start + 1 >= len(body):
        return None
    nxt = body[start + 1]
    if nxt in _JAVA_CHAR_ESCAPES:
        return _JAVA_CHAR_ESCAPES[nxt], start + 2
    if nxt == "u":
        idx = start + 1
        while idx < len(body) and body[idx] == "u":
            idx += 1
        hex_digits = body[idx : idx + 4]
        if len(hex_digits) == 4 and all(c in "0123456789abcdefABCDEF" for c in hex_digits):
            return chr(int(hex_digits, 16)), idx + 4
        return None
    if "0" <= nxt <= "7":
        octal = nxt
        idx = start + 2
        max_len = 3 if nxt <= "3" else 2
        while len(octal) < max_len and idx < len(body) and "0" <= body[idx] <= "7":
            octal += body[idx]
            idx += 1
        return chr(int(octal, 8)), idx
    return None


def _parse_java_char_literal(text: str) -> int | None:
    if len(text) < 3 or not (text.startswith("'") and text.endswith("'")):
        return None
    body = text[1:-1]
    parsed = _unescape_java_sequence(body, 0)
    if parsed is None or parsed[1] != len(body):
        return None
    return ord(parsed[0])


def _parse_java_string_literal(text: str) -> str | None:
    if len(text) >= 6 and text.startswith('"""') and text.endswith('"""'):
        body = text[3:-3]
    elif len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        body = text[1:-1]
    else:
        return None
    chars: list[str] = []
    idx = 0
    while idx < len(body):
        parsed = _unescape_java_sequence(body, idx)
        if parsed is None:
            return None
        ch, idx = parsed
        chars.append(ch)
    return "".join(chars)


def _parse_java_float_literal(text: str, *, hex_float: bool = False) -> Any | None:
    cleaned = text.replace("_", "")
    if cleaned and cleaned[-1] in {"f", "F", "d", "D"}:
        cleaned = cleaned[:-1]
    if not cleaned:
        return None
    try:
        if hex_float:
            frac = Fraction(float.fromhex(cleaned))
        else:
            frac = Fraction(cleaned)
    except (ValueError, OverflowError):
        return None
    return z3.RealVal(f"{frac.numerator}/{frac.denominator}")


def _java_integral_width(node: Any, source: bytes) -> int | None:
    """Width after Java integer promotion. Do not narrow unknown long values."""
    if node is None:
        return None
    if node.type.endswith("_integer_literal"):
        return 64 if _node_text(node, source).endswith(("l", "L")) else 32
    if node.type == "character_literal":
        return 32
    if node.type in {"parenthesized_expression", "unary_expression"}:
        return _java_integral_width(_named_child(node), source)
    if node.type == "binary_expression":
        left = _java_integral_width(node.child_by_field_name("left"), source)
        right = _java_integral_width(node.child_by_field_name("right"), source)
        if _java_operator(node, source) in {"<<", ">>", ">>>"}:
            return left
        if 64 in (left, right):
            return 64
        return 32 if left == right == 32 else None
    if node.type == "method_invocation":
        obj, name, args = _method_call_parts(node, source)
        if obj is not None and _node_text(obj, source).split(".")[-1] in {"Math", "StrictMath", "FastMath"}:
            if name == "abs" and len(args) == 1:
                return _java_integral_width(args[0], source)
    declared = None
    if node.type == "cast_expression":
        declared = node.child_by_field_name("type")
    elif node.type == "identifier":
        parent = node.parent
        while parent and parent.type not in {"method_declaration", "constructor_declaration", "lambda_expression"}:
            parent = parent.parent
        params = parent.child_by_field_name("parameters") if parent else None
        for param in params.named_children if params else ():
            name = param.child_by_field_name("name")
            if name and _node_text(name, source) == _node_text(node, source):
                declared = param.child_by_field_name("type")
                break
    if declared:
        return {"byte": 32, "short": 32, "int": 32, "char": 32, "long": 64}.get(_node_text(declared, source))
    return None


def _signed_integer(value: Any, width: int | None) -> Any:
    if width is None or not z3.is_int(value):
        return value
    half = 1 << (width - 1)
    return z3.simplify((value + half) % (2 * half) - half)


def _integer_cast(value: Any, target: str) -> Any:
    if z3.is_real(value):
        # Java first rounds towards zero and saturates to int (or long).
        limit = 1 << (63 if target == "long" else 31)
        truncated = z3.If(value < 0, -z3.ToInt(-value), z3.ToInt(value))
        value = z3.If(value >= limit, limit - 1, z3.If(value < -limit, -limit, truncated))
    if target == "char":
        return value % 65536
    return _signed_integer(value, {"byte": 8, "short": 16, "int": 32, "long": 64}[target])


def _integer_quotient(left: Any, right: Any) -> Any:
    # Java truncates towards zero. Z3 integer division rounds differently.
    magnitude = z3.Abs(left) / z3.Abs(right)
    return z3.If((left < 0) == (right < 0), magnitude, -magnitude)


def _java_literal(node: Any, source: bytes) -> Any | None:
    node_type = node.type
    raw = _node_text(node, source)
    if node_type == "character_literal":
        code = _parse_java_char_literal(raw)
        return z3.IntVal(code) if code is not None else None
    if node_type == "string_literal":
        value = _parse_java_string_literal(raw)
        return z3.StringVal(value) if value is not None else None
    if node_type == "decimal_floating_point_literal":
        return _parse_java_float_literal(raw, hex_float=False)
    if node_type == "hex_floating_point_literal":
        return _parse_java_float_literal(raw, hex_float=True)
    text = raw.replace("_", "")
    suffix = text[-1:] if text else ""
    if suffix in {"l", "L"}:
        text = text[:-1]
    if not text:
        return None
    try:
        if text.startswith(("0x", "0X")):
            return _signed_integer(z3.IntVal(int(text[2:], 16)), _java_integral_width(node, source))
        if text.startswith(("0b", "0B")):
            return _signed_integer(z3.IntVal(int(text[2:], 2)), _java_integral_width(node, source))
        if len(text) > 1 and text.startswith("0") and text.isdigit():
            return _signed_integer(z3.IntVal(int(text, 8)), _java_integral_width(node, source))
        if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
            return z3.IntVal(int(text))
    except ValueError:
        return None
    return None


def _java_operator(node: Any, source: bytes) -> str | None:
    operator = next((child for child in node.children if not child.is_named), None)
    return _node_text(operator, source) if operator is not None else None


def _z3_sort_name(expr: Any) -> str:
    if z3 is None:
        return "other"
    if z3.is_bool(expr):
        return "bool"
    if z3.is_int(expr):
        return "int"
    if z3.is_real(expr):
        return "real"
    if z3.is_string(expr):
        return "string"
    return "other"


def _coerce_numeric_pair(left: Any, right: Any) -> tuple[Any, Any] | None:
    ls, rs = _z3_sort_name(left), _z3_sort_name(right)
    if ls == "int" and rs == "int":
        return left, right
    if ls == "real" and rs == "real":
        return left, right
    if ls == "int" and rs == "real":
        return z3.ToReal(left), right
    if ls == "real" and rs == "int":
        return left, z3.ToReal(right)
    return None


def _align_pair(left: Any, right: Any) -> tuple[Any, Any] | None:
    ls, rs = _z3_sort_name(left), _z3_sort_name(right)
    if ls == rs and ls != "other":
        return left, right
    return _coerce_numeric_pair(left, right)


def _method_call_parts(node: Any, source: bytes) -> tuple[Any | None, str | None, list[Any]]:
    obj = node.child_by_field_name("object")
    name_node = node.child_by_field_name("name")
    args_node = node.child_by_field_name("arguments")
    name = _node_text(name_node, source) if name_node is not None else None
    args = list(args_node.named_children) if args_node is not None else []
    return obj, name, args


def _unwrap_parens_and_casts(node: Any) -> Any:
    current = node
    while current is not None:
        if current.type == "parenthesized_expression":
            nxt = current.child_by_field_name("expression") or _named_child(current)
            if nxt is None:
                break
            current = nxt
        elif current.type == "cast_expression":
            nxt = (
                current.child_by_field_name("value")
                or current.child_by_field_name("expression")
                or (current.named_children[-1] if current.named_children else None)
            )
            if nxt is None:
                break
            current = nxt
        else:
            break
    return current


def _java_sort_hint(node: Any, source: bytes) -> str | None:
    node_type = node.type
    if node_type in {"true", "false", "true_literal", "false_literal", "instanceof_expression"}:
        return "bool"
    if node_type == "string_literal":
        return "string"
    if node_type in {"decimal_floating_point_literal", "hex_floating_point_literal"}:
        return "real"
    if node_type in {
        "decimal_integer_literal",
        "hex_integer_literal",
        "octal_integer_literal",
        "binary_integer_literal",
        "character_literal",
    }:
        return "int"
    if node_type == "null_literal":
        return None
    if node_type == "parenthesized_expression":
        inner = node.child_by_field_name("expression") or _named_child(node)
        return _java_sort_hint(inner, source) if inner is not None else None
    if node_type == "cast_expression":
        cast_type = node.child_by_field_name("type")
        if cast_type is not None:
            type_name = _node_text(cast_type, source).rsplit(".", 1)[-1]
            if type_name in {"boolean", "Boolean"}:
                return "bool"
            if type_name in {"double", "Double", "float", "Float"}:
                return "real"
            if type_name in {"int", "Integer", "long", "Long", "short", "Short", "byte", "Byte", "char", "Character"}:
                return "int"
            if type_name == "String":
                return "string"
        inner = node.child_by_field_name("value") or node.child_by_field_name("expression")
        return _java_sort_hint(inner, source) if inner is not None else None
    if node_type == "ternary_expression":
        cons = node.child_by_field_name("consequence")
        alt = node.child_by_field_name("alternative")
        hints = {
            _java_sort_hint(child, source)
            for child in (cons, alt)
            if child is not None
        }
        hints.discard(None)
        if "real" in hints:
            return "real"
        if "string" in hints:
            return "string"
        if "bool" in hints:
            return "bool"
        if "int" in hints:
            return "int"
        return None
    if node_type == "unary_expression":
        op = _java_operator(node, source)
        if op == "!":
            return "bool"
        if op == "~":
            return "int"
        if op in {"+", "-"}:
            operand = node.child_by_field_name("operand") or _named_child(node)
            if operand is not None and _java_sort_hint(operand, source) == "real":
                return "real"
            return "int"
    if node_type in {"binary_expression", "infix_expression"}:
        operator = _java_operator(node, source)
        if operator in {"&&", "||", "<", "<=", ">", ">=", "==", "!="}:
            return "bool"
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        lh = _java_sort_hint(left, source) if left is not None else None
        rh = _java_sort_hint(right, source) if right is not None else None
        if operator in {"&", "|", "^"}:
            return "bool" if "bool" in {lh, rh} else "int"
        if operator in {"<<", ">>", ">>>"}:
            return "int"
        if operator == "+":
            if "string" in {lh, rh}:
                return "string"
            if "real" in {lh, rh}:
                return "real"
            return "int"
        if operator in {"-", "*", "/", "%"}:
            return "real" if "real" in {lh, rh} else "int"
    if node_type == "method_invocation":
        obj, name, args = _method_call_parts(node, source)
        if name in {
            "equals",
            "equalsIgnoreCase",
            "startsWith",
            "endsWith",
            "contains",
            "isEmpty",
            "isNotEmpty",
            "isBlank",
            "isNotBlank",
            "isDigit",
            "isLetter",
            "isLetterOrDigit",
            "isJavaIdentifierStart",
            "isJavaIdentifierPart",
            "isWhitespace",
            "isSpaceChar",
            "isUpperCase",
            "isLowerCase",
            "booleanValue",
        }:
            return "bool"
        if name in {"length", "size", "indexOf", "charAt", "intValue", "longValue", "shortValue", "byteValue"}:
            return "int"
        if name in {"doubleValue", "floatValue"}:
            return "real"
        if name in {"abs", "min", "max"} and obj is not None:
            recv_short = _node_text(obj, source).rsplit(".", 1)[-1]
            if recv_short in {"Math", "FastMath", "StrictMath"}:
                if any(_java_sort_hint(arg, source) == "real" for arg in args):
                    return "real"
                return "int"
        if name in {"toLowerCase", "toUpperCase", "trim", "substring", "toString"}:
            return "string"
    if node_type == "field_access":
        if _node_text(node, source).endswith(".length"):
            return "int"
    return None


def _infer_sort(
    node: Any,
    source: bytes,
    variables: dict[str, Any],
    occurrence: int,
) -> str | None:
    hint = _java_sort_hint(node, source)
    if hint is not None:
        return hint
    unwrapped = _unwrap_parens_and_casts(node)
    if unwrapped.type in {"identifier", "field_access"}:
        name = _node_text(unwrapped, source)
        for sort in ("string", "real", "bool", "int"):
            if f"{name}:{sort}@{occurrence}" in variables:
                return sort
    return None


def _java_variable(
    name: str,
    variables: dict[str, Any],
    occurrence: int,
    sort: str,
) -> Any:
    key = f"{name}:{sort}@{occurrence}"
    safe_name = "value_" + hashlib.sha1(key.encode()).hexdigest()[:16]
    if sort == "bool":
        constructor = z3.Bool
    elif sort == "real":
        constructor = z3.Real
    elif sort == "string":
        constructor = z3.String
    else:
        constructor = z3.Int
    return variables.setdefault(key, constructor(safe_name))


def _null_var(
    expr_text: str,
    variables: dict[str, Any],
    occurrence: int,
) -> Any:
    return _java_variable(f"null:{expr_text}", variables, occurrence, "bool")


def _null_expr(
    node: Any,
    source: bytes,
    variables: dict[str, Any],
    occurrence: int,
) -> Any:
    unwrapped = _unwrap_parens_and_casts(node)
    if unwrapped.type == "null_literal":
        return z3.BoolVal(True)
    if unwrapped.type in {
        "string_literal",
        "object_creation_expression",
        "array_creation_expression",
        "class_literal",
        "this",
    }:
        return z3.BoolVal(False)
    return _null_var(_node_text(unwrapped, source), variables, occurrence)


def _record_axiom(axioms: list[Any] | None, expr: Any) -> None:
    if axioms is not None:
        axioms.append(expr)


def _sync_string_size(
    recv_node: Any,
    source: bytes,
    str_expr: Any,
    variables: dict[str, Any],
    occurrence: int,
    axioms: list[Any] | None,
) -> None:
    unwrapped = _unwrap_parens_and_casts(recv_node)
    if unwrapped.type in {"identifier", "field_access"}:
        recv_text = _node_text(unwrapped, source)
        size_key = f"{recv_text}.size():int@{occurrence}"
        if size_key in variables:
            _record_axiom(axioms, variables[size_key] == z3.Length(str_expr))


def _z3_equals_ignore_case_literal(str_expr: Any, lit: str) -> Any:
    clauses: list[Any] = [z3.Length(str_expr) == len(lit)]
    for idx, ch in enumerate(lit):
        sub = z3.SubString(str_expr, idx, 1)
        lo, hi = ch.lower(), ch.upper()
        if lo != hi and len(lo) == 1 and len(hi) == 1:
            clauses.append(z3.Or(sub == z3.StringVal(lo), sub == z3.StringVal(hi)))
        else:
            clauses.append(sub == z3.StringVal(ch))
    return z3.And(*clauses)


def _z3_uninterpreted_int_op(op_name: str, left: Any, right: Any) -> Any:
    fn = z3.Function(op_name, z3.IntSort(), z3.IntSort(), z3.IntSort())
    return fn(left, right)


def _java_atom(
    node: Any,
    source: bytes,
    atoms: dict[str, Any],
    variables: dict[str, Any],
    occurrence: int,
    sort: str,
    unsupported: set[str],
) -> Any:
    text = _node_text(node, source)
    unsupported.add(f"{node.type}:{text}")
    if sort != "bool":
        return _java_variable(text, variables, occurrence, sort)
    key = f"condition:{text}@{occurrence}"
    return atoms.setdefault(
        key, z3.Bool("condition_" + hashlib.sha1(key.encode()).hexdigest()[:16])
    )


def _named_child(node: Any, index: int = 0) -> Any | None:
    children = list(node.named_children)
    return children[index] if len(children) > index else None


def _translate_method_invocation(
    node: Any,
    source: bytes,
    atoms: dict[str, Any],
    variables: dict[str, Any],
    occurrence: int,
    result_sort: str,
    unsupported: set[str],
    axioms: list[Any] | None,
) -> Any | None:
    obj, name, args = _method_call_parts(node, source)
    if name is None:
        return None
    recv_text = _node_text(obj, source) if obj is not None else ""
    recv_short = recv_text.rsplit(".", 1)[-1] if recv_text else ""

    # Math.abs / FastMath.abs / StrictMath.abs and min / max
    if recv_short in {"Math", "FastMath", "StrictMath"}:
        if name == "abs" and len(args) == 1:
            arg_sort = _infer_sort(args[0], source, variables, occurrence) or (
                result_sort if result_sort in {"int", "real"} else "int"
            )
            val = _java_expression(
                args[0], source, atoms, variables, occurrence,
                expected_sort=arg_sort, unsupported=unsupported, axioms=axioms,
            )
            if z3.is_int(val):
                return _signed_integer(z3.Abs(val), _java_integral_width(args[0], source))
            if z3.is_real(val):
                return z3.If(val >= z3.RealVal(0), val, -val)
            return None
        if name in {"min", "max"} and len(args) == 2:
            arg_sort = (
                "real"
                if "real" in {
                    _infer_sort(args[0], source, variables, occurrence),
                    _infer_sort(args[1], source, variables, occurrence),
                    result_sort,
                }
                else "int"
            )
            a_val = _java_expression(
                args[0], source, atoms, variables, occurrence,
                expected_sort=arg_sort, unsupported=unsupported, axioms=axioms,
            )
            b_val = _java_expression(
                args[1], source, atoms, variables, occurrence,
                expected_sort=arg_sort, unsupported=unsupported, axioms=axioms,
            )
            aligned = _coerce_numeric_pair(a_val, b_val)
            if aligned is not None:
                a_al, b_al = aligned
                return z3.If(a_al <= b_al, a_al, b_al) if name == "min" else z3.If(a_al >= b_al, a_al, b_al)
            return None

    # Character.is* predicates
    if recv_short == "Character" and len(args) == 1 and name in {
        "isDigit",
        "isLetter",
        "isLetterOrDigit",
        "isJavaIdentifierStart",
        "isJavaIdentifierPart",
        "isWhitespace",
        "isSpaceChar",
        "isUpperCase",
        "isLowerCase",
    }:
        c_val = _java_expression(
            args[0], source, atoms, variables, occurrence,
            expected_sort="int", unsupported=unsupported, axioms=axioms,
        )
        if not z3.is_int(c_val):
            return None
        is_digit = z3.And(c_val >= 48, c_val <= 57)
        is_upper = z3.And(c_val >= 65, c_val <= 90)
        is_lower = z3.And(c_val >= 97, c_val <= 122)
        is_letter = z3.Or(is_upper, is_lower)
        if name == "isDigit":
            return is_digit
        if name == "isUpperCase":
            return is_upper
        if name == "isLowerCase":
            return is_lower
        if name == "isLetter":
            return is_letter
        if name == "isLetterOrDigit":
            return z3.Or(is_letter, is_digit)
        if name == "isJavaIdentifierStart":
            return z3.Or(is_letter, c_val == 36, c_val == 95)
        if name == "isJavaIdentifierPart":
            return z3.Or(is_letter, is_digit, c_val == 36, c_val == 95)
        if name == "isWhitespace":
            return z3.Or(
                c_val == 32,
                c_val == 9,
                c_val == 10,
                c_val == 11,
                c_val == 12,
                c_val == 13,
                c_val == 28,
                c_val == 29,
                c_val == 30,
                c_val == 31,
            )
        if name == "isSpaceChar":
            return c_val == 32

    # StringUtils.isEmpty / isNotEmpty / isBlank / isNotBlank
    if recv_short == "StringUtils" and len(args) == 1 and name in {
        "isEmpty",
        "isNotEmpty",
        "isBlank",
        "isNotBlank",
    }:
        arg_node = args[0]
        s_val = _java_expression(
            arg_node, source, atoms, variables, occurrence,
            expected_sort="string", unsupported=unsupported, axioms=axioms,
        )
        if not z3.is_string(s_val):
            return None
        _sync_string_size(arg_node, source, s_val, variables, occurrence, axioms)
        is_null = _null_expr(arg_node, source, variables, occurrence)
        is_empty = z3.Or(is_null, z3.Length(s_val) == 0)
        if name == "isEmpty":
            return is_empty
        if name == "isNotEmpty":
            return z3.Not(is_empty)
        blank_flag = _java_variable(f"blank:{_node_text(arg_node, source)}", variables, occurrence, "bool")
        is_blank = z3.Or(is_empty, blank_flag)
        return is_blank if name == "isBlank" else z3.Not(is_blank)

    if obj is None:
        return None

    # Numeric/boolean wrapper unboxing
    if len(args) == 0 and name in {"intValue", "longValue", "shortValue", "byteValue"}:
        return _java_expression(
            obj, source, atoms, variables, occurrence,
            expected_sort="int", unsupported=unsupported, axioms=axioms,
        )
    if len(args) == 0 and name in {"doubleValue", "floatValue"}:
        return _java_expression(
            obj, source, atoms, variables, occurrence,
            expected_sort="real", unsupported=unsupported, axioms=axioms,
        )
    if len(args) == 0 and name == "booleanValue":
        return _java_expression(
            obj, source, atoms, variables, occurrence,
            expected_sort="bool", unsupported=unsupported, axioms=axioms,
        )

    # length() / size() / isEmpty()
    if len(args) == 0 and name == "length":
        s_val = _java_expression(
            obj, source, atoms, variables, occurrence,
            expected_sort="string", unsupported=unsupported, axioms=axioms,
        )
        if not z3.is_string(s_val):
            return None
        _sync_string_size(obj, source, s_val, variables, occurrence, axioms)
        return z3.Length(s_val)

    if len(args) == 0 and name == "size":
        size_var = _java_variable(f"{recv_text}.size()", variables, occurrence, "int")
        _record_axiom(axioms, size_var >= 0)
        unwrapped_obj = _unwrap_parens_and_casts(obj)
        if unwrapped_obj.type in {"identifier", "field_access"}:
            str_key = f"{_node_text(unwrapped_obj, source)}:string@{occurrence}"
            if str_key in variables:
                _record_axiom(axioms, size_var == z3.Length(variables[str_key]))
        return size_var

    if len(args) == 0 and name == "isEmpty":
        unwrapped_obj = _unwrap_parens_and_casts(obj)
        obj_hint = _infer_sort(obj, source, variables, occurrence)
        if obj_hint == "string":
            s_val = _java_expression(
                obj, source, atoms, variables, occurrence,
                expected_sort="string", unsupported=unsupported, axioms=axioms,
            )
            if z3.is_string(s_val):
                _sync_string_size(obj, source, s_val, variables, occurrence, axioms)
                return z3.Length(s_val) == 0
        size_var = _java_variable(f"{_node_text(unwrapped_obj, source)}.size()", variables, occurrence, "int")
        _record_axiom(axioms, size_var >= 0)
        return size_var == 0

    # equals / equalsIgnoreCase
    if len(args) == 1 and name == "equals":
        arg = args[0]
        if _unwrap_parens_and_casts(arg).type == "null_literal":
            return z3.BoolVal(False)
        obj_sort = _infer_sort(obj, source, variables, occurrence)
        arg_sort = _infer_sort(arg, source, variables, occurrence)
        if "string" in {obj_sort, arg_sort}:
            eq_sort = "string"
        elif "real" in {obj_sort, arg_sort}:
            eq_sort = "real"
        elif "bool" in {obj_sort, arg_sort}:
            eq_sort = "bool"
        else:
            eq_sort = "int"
        left_val = _java_expression(
            obj, source, atoms, variables, occurrence,
            expected_sort=eq_sort, unsupported=unsupported, axioms=axioms,
        )
        right_val = _java_expression(
            arg, source, atoms, variables, occurrence,
            expected_sort=eq_sort, unsupported=unsupported, axioms=axioms,
        )
        aligned = _align_pair(left_val, right_val)
        if aligned is None:
            return None
        left_al, right_al = aligned
        if eq_sort == "string":
            if z3.is_string(left_al):
                _sync_string_size(obj, source, left_al, variables, occurrence, axioms)
            if z3.is_string(right_al):
                _sync_string_size(arg, source, right_al, variables, occurrence, axioms)
        guards: list[Any] = []
        obj_null = _null_expr(obj, source, variables, occurrence)
        arg_null = _null_expr(arg, source, variables, occurrence)
        if not z3.is_false(obj_null):
            guards.append(z3.Not(obj_null))
        if not z3.is_false(arg_null):
            guards.append(z3.Not(arg_null))
        eq_expr = left_al == right_al
        return z3.And(*guards, eq_expr) if guards else eq_expr

    if len(args) == 1 and name == "equalsIgnoreCase":
        arg = args[0]
        if _unwrap_parens_and_casts(arg).type == "null_literal":
            return z3.BoolVal(False)
        obj_unwrapped = _unwrap_parens_and_casts(obj)
        arg_unwrapped = _unwrap_parens_and_casts(arg)
        obj_lit = _parse_java_string_literal(_node_text(obj_unwrapped, source)) if obj_unwrapped.type == "string_literal" else None
        arg_lit = _parse_java_string_literal(_node_text(arg_unwrapped, source)) if arg_unwrapped.type == "string_literal" else None
        if obj_lit is not None and arg_lit is not None:
            return z3.BoolVal(obj_lit.lower() == arg_lit.lower())
        if obj_lit is not None:
            other_val = _java_expression(
                arg, source, atoms, variables, occurrence,
                expected_sort="string", unsupported=unsupported, axioms=axioms,
            )
            if not z3.is_string(other_val):
                return None
            _sync_string_size(arg, source, other_val, variables, occurrence, axioms)
            other_null = _null_expr(arg, source, variables, occurrence)
            match_expr = _z3_equals_ignore_case_literal(other_val, obj_lit)
            return match_expr if z3.is_false(other_null) else z3.And(z3.Not(other_null), match_expr)
        if arg_lit is not None:
            other_val = _java_expression(
                obj, source, atoms, variables, occurrence,
                expected_sort="string", unsupported=unsupported, axioms=axioms,
            )
            if not z3.is_string(other_val):
                return None
            _sync_string_size(obj, source, other_val, variables, occurrence, axioms)
            other_null = _null_expr(obj, source, variables, occurrence)
            match_expr = _z3_equals_ignore_case_literal(other_val, arg_lit)
            return match_expr if z3.is_false(other_null) else z3.And(z3.Not(other_null), match_expr)
        left_val = _java_expression(
            obj, source, atoms, variables, occurrence,
            expected_sort="string", unsupported=unsupported, axioms=axioms,
        )
        right_val = _java_expression(
            arg, source, atoms, variables, occurrence,
            expected_sort="string", unsupported=unsupported, axioms=axioms,
        )
        if not (z3.is_string(left_val) and z3.is_string(right_val)):
            return None
        _sync_string_size(obj, source, left_val, variables, occurrence, axioms)
        _sync_string_size(arg, source, right_val, variables, occurrence, axioms)
        eq_ic = z3.Function("java_equals_ignore_case", z3.StringSort(), z3.StringSort(), z3.BoolSort())
        pred = eq_ic(left_val, right_val)
        _record_axiom(axioms, z3.Implies(left_val == right_val, pred))
        _record_axiom(axioms, z3.Implies(pred, z3.Length(left_val) == z3.Length(right_val)))
        obj_null = _null_expr(obj, source, variables, occurrence)
        arg_null = _null_expr(arg, source, variables, occurrence)
        guards = [z3.Not(g) for g in (obj_null, arg_null) if not z3.is_false(g)]
        return z3.And(*guards, pred) if guards else pred

    # startsWith / endsWith / contains / indexOf / charAt
    if name == "startsWith" and len(args) in {1, 2}:
        s_val = _java_expression(
            obj, source, atoms, variables, occurrence,
            expected_sort="string", unsupported=unsupported, axioms=axioms,
        )
        prefix_val = _java_expression(
            args[0], source, atoms, variables, occurrence,
            expected_sort="string", unsupported=unsupported, axioms=axioms,
        )
        if not (z3.is_string(s_val) and z3.is_string(prefix_val)):
            return None
        _sync_string_size(obj, source, s_val, variables, occurrence, axioms)
        if len(args) == 1:
            return z3.PrefixOf(prefix_val, s_val)
        off_val = _java_expression(
            args[1], source, atoms, variables, occurrence,
            expected_sort="int", unsupported=unsupported, axioms=axioms,
        )
        if not z3.is_int(off_val):
            return None
        return z3.And(
            off_val >= 0,
            off_val <= z3.Length(s_val),
            z3.PrefixOf(prefix_val, z3.SubString(s_val, off_val, z3.Length(s_val) - off_val)),
        )

    if name == "endsWith" and len(args) == 1:
        s_val = _java_expression(
            obj, source, atoms, variables, occurrence,
            expected_sort="string", unsupported=unsupported, axioms=axioms,
        )
        suffix_val = _java_expression(
            args[0], source, atoms, variables, occurrence,
            expected_sort="string", unsupported=unsupported, axioms=axioms,
        )
        if not (z3.is_string(s_val) and z3.is_string(suffix_val)):
            return None
        _sync_string_size(obj, source, s_val, variables, occurrence, axioms)
        return z3.SuffixOf(suffix_val, s_val)

    if name == "contains" and len(args) == 1:
        s_val = _java_expression(
            obj, source, atoms, variables, occurrence,
            expected_sort="string", unsupported=unsupported, axioms=axioms,
        )
        sub_val = _java_expression(
            args[0], source, atoms, variables, occurrence,
            expected_sort="string", unsupported=unsupported, axioms=axioms,
        )
        if not (z3.is_string(s_val) and z3.is_string(sub_val)):
            return None
        _sync_string_size(obj, source, s_val, variables, occurrence, axioms)
        return z3.Contains(s_val, sub_val)

    if name == "indexOf" and len(args) in {1, 2}:
        s_val = _java_expression(
            obj, source, atoms, variables, occurrence,
            expected_sort="string", unsupported=unsupported, axioms=axioms,
        )
        if not z3.is_string(s_val):
            return None
        _sync_string_size(obj, source, s_val, variables, occurrence, axioms)
        needle_node = args[0]
        needle_unwrapped = _unwrap_parens_and_casts(needle_node)
        if needle_unwrapped.type == "character_literal":
            code = _parse_java_char_literal(_node_text(needle_unwrapped, source))
            if code is None:
                return None
            needle_val = z3.StringVal(chr(code))
        elif _infer_sort(needle_node, source, variables, occurrence) == "int" and hasattr(z3, "StrFromCode"):
            ch_int = _java_expression(
                needle_node, source, atoms, variables, occurrence,
                expected_sort="int", unsupported=unsupported, axioms=axioms,
            )
            if not z3.is_int(ch_int):
                return None
            needle_val = z3.StrFromCode(ch_int)
        else:
            needle_val = _java_expression(
                needle_node, source, atoms, variables, occurrence,
                expected_sort="string", unsupported=unsupported, axioms=axioms,
            )
            if not z3.is_string(needle_val):
                return None
        if len(args) == 2:
            from_idx = _java_expression(
                args[1], source, atoms, variables, occurrence,
                expected_sort="int", unsupported=unsupported, axioms=axioms,
            )
            if not z3.is_int(from_idx):
                return None
        else:
            from_idx = z3.IntVal(0)
        return z3.IndexOf(s_val, needle_val, from_idx)

    if name == "charAt" and len(args) == 1 and hasattr(z3, "StrToCode"):
        s_val = _java_expression(
            obj, source, atoms, variables, occurrence,
            expected_sort="string", unsupported=unsupported, axioms=axioms,
        )
        idx_val = _java_expression(
            args[0], source, atoms, variables, occurrence,
            expected_sort="int", unsupported=unsupported, axioms=axioms,
        )
        if not (z3.is_string(s_val) and z3.is_int(idx_val)):
            return None
        _sync_string_size(obj, source, s_val, variables, occurrence, axioms)
        return z3.StrToCode(z3.SubString(s_val, idx_val, 1))

    return None


def _java_expression(
    node: Any,
    source: bytes,
    atoms: dict[str, Any],
    variables: dict[str, Any],
    occurrence: int,
    expected_sort: str | None = None,
    unsupported: set[str] | None = None,
    axioms: list[Any] | None = None,
) -> Any:
    """Translate Java expressions to Z3 with exact stdlib/grammar modeling and safe fallback."""
    unsupported = unsupported if unsupported is not None else set()
    node_type = node.type
    result_sort = expected_sort or _infer_sort(node, source, variables, occurrence) or "int"
    if node_type == "parenthesized_expression":
        inner = node.child_by_field_name("expression") or _named_child(node)
        return (
            _java_expression(
                inner,
                source,
                atoms,
                variables,
                occurrence,
                expected_sort=expected_sort,
                unsupported=unsupported,
                axioms=axioms,
            )
            if inner is not None
            else _java_atom(
                node, source, atoms, variables, occurrence, result_sort, unsupported
            )
        )
    if node_type in {"true", "true_literal"}:
        return z3.BoolVal(True)
    if node_type in {"false", "false_literal"}:
        return z3.BoolVal(False)
    if node_type in {
        "decimal_integer_literal",
        "hex_integer_literal",
        "octal_integer_literal",
        "binary_integer_literal",
        "character_literal",
        "decimal_floating_point_literal",
        "hex_floating_point_literal",
        "string_literal",
    }:
        literal = _java_literal(node, source)
        if literal is not None:
            if expected_sort == "real" and z3.is_int(literal):
                return z3.ToReal(literal)
            return literal
        return _java_atom(
            node, source, atoms, variables, occurrence, result_sort, unsupported
        )
    if node_type == "null_literal":
        if result_sort == "bool":
            return z3.BoolVal(False)
        if result_sort == "real":
            return z3.RealVal(0)
        if result_sort == "string":
            return _java_variable("__null__", variables, occurrence, "string")
        return z3.IntVal(0)
    if node_type == "identifier":
        return _java_variable(
            _node_text(node, source), variables, occurrence, result_sort
        )
    if node_type == "field_access":
        text = _node_text(node, source)
        var = _java_variable(text, variables, occurrence, result_sort)
        if text.endswith(".length") and z3.is_int(var):
            _record_axiom(axioms, var >= 0)
        return var
    if node_type == "array_access":
        array_node = node.child_by_field_name("array")
        index_node = node.child_by_field_name("index")
        if array_node is not None and index_node is not None:
            elem_sort = result_sort if result_sort in {"int", "real", "bool", "string"} else "int"
            z3_elem_sort = {
                "bool": z3.BoolSort(),
                "real": z3.RealSort(),
                "string": z3.StringSort(),
            }.get(elem_sort, z3.IntSort())
            arr_text = _node_text(array_node, source)
            arr_key = f"array:{arr_text}:{elem_sort}@{occurrence}"
            arr_name = "arr_" + hashlib.sha1(arr_key.encode()).hexdigest()[:16]
            arr_var = variables.setdefault(arr_key, z3.Array(arr_name, z3.IntSort(), z3_elem_sort))
            idx_val = _java_expression(
                index_node,
                source,
                atoms,
                variables,
                occurrence,
                expected_sort="int",
                unsupported=unsupported,
                axioms=axioms,
            )
            if z3.is_int(idx_val):
                return z3.Select(arr_var, idx_val)
        return _java_atom(
            node, source, atoms, variables, occurrence, result_sort, unsupported
        )
    if node_type == "instanceof_expression":
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        if left is not None and right is not None:
            left_text = _node_text(_unwrap_parens_and_casts(left), source)
            right_text = _node_text(right, source)
            unsupported.add(f"instanceof_expression:{_node_text(node, source)}")
            key = f"instanceof:{left_text}:{right_text}@{occurrence}"
            inst_var = atoms.setdefault(
                key, z3.Bool("inst_" + hashlib.sha1(key.encode()).hexdigest()[:16])
            )
            left_null = _null_expr(left, source, variables, occurrence)
            return inst_var if z3.is_false(left_null) else z3.And(z3.Not(left_null), inst_var)
        return _java_atom(
            node, source, atoms, variables, occurrence, "bool", unsupported
        )
    if node_type == "ternary_expression":
        cond = node.child_by_field_name("condition")
        cons = node.child_by_field_name("consequence")
        alt = node.child_by_field_name("alternative")
        if cond is not None and cons is not None and alt is not None:
            cond_val = _java_expression(
                cond, source, atoms, variables, occurrence,
                expected_sort="bool", unsupported=unsupported, axioms=axioms,
            )
            branch_sort = expected_sort or _infer_sort(node, source, variables, occurrence) or "int"
            cons_val = _java_expression(
                cons, source, atoms, variables, occurrence,
                expected_sort=branch_sort, unsupported=unsupported, axioms=axioms,
            )
            alt_val = _java_expression(
                alt, source, atoms, variables, occurrence,
                expected_sort=branch_sort, unsupported=unsupported, axioms=axioms,
            )
            aligned = _align_pair(cons_val, alt_val)
            if z3.is_bool(cond_val) and aligned is not None:
                return z3.If(cond_val, aligned[0], aligned[1])
        return _java_atom(
            node, source, atoms, variables, occurrence, result_sort, unsupported
        )
    if node_type == "method_invocation":
        translated = _translate_method_invocation(
            node, source, atoms, variables, occurrence, result_sort, unsupported, axioms
        )
        if translated is not None:
            if expected_sort == "real" and z3.is_int(translated):
                return z3.ToReal(translated)
            if expected_sort is None or _z3_sort_name(translated) == expected_sort:
                return translated
            if expected_sort == "bool" and not z3.is_bool(translated):
                return _java_atom(
                    node, source, atoms, variables, occurrence, result_sort, unsupported
                )
            return translated
        return _java_atom(
            node, source, atoms, variables, occurrence, result_sort, unsupported
        )
    if node_type in {"binary_expression", "infix_expression"}:
        left = node.child_by_field_name("left")
        right = node.child_by_field_name("right")
        symbol = _java_operator(node, source)
        if left is None or right is None or symbol is None:
            return _java_atom(
                node, source, atoms, variables, occurrence, result_sort, unsupported
            )
        left_unwrapped = _unwrap_parens_and_casts(left)
        right_unwrapped = _unwrap_parens_and_casts(right)
        if symbol in {"==", "!="} and (
            left_unwrapped.type == "null_literal" or right_unwrapped.type == "null_literal"
        ):
            if left_unwrapped.type == "null_literal" and right_unwrapped.type == "null_literal":
                return z3.BoolVal(symbol == "==")
            other = right if left_unwrapped.type == "null_literal" else left
            is_null = _null_expr(other, source, variables, occurrence)
            return is_null if symbol == "==" else z3.Not(is_null)

        left_hint = _infer_sort(left, source, variables, occurrence)
        right_hint = _infer_sort(right, source, variables, occurrence)
        if symbol in {"&&", "||"}:
            operand_sort = "bool"
        elif symbol in {"&", "|", "^"}:
            if expected_sort == "bool" or ("bool" in {left_hint, right_hint} and not ({"int", "real", "string"} & {left_hint, right_hint})):
                operand_sort = "bool"
            else:
                operand_sort = "int"
        elif symbol in {"<<", ">>", ">>>"}:
            operand_sort = "int"
        elif symbol in {"<", "<=", ">", ">=", "-", "*", "/", "%"}:
            operand_sort = "real" if "real" in {left_hint, right_hint} else "int"
        elif symbol == "+":
            if "string" in {left_hint, right_hint}:
                operand_sort = "string"
            elif "real" in {left_hint, right_hint}:
                operand_sort = "real"
            else:
                operand_sort = "int"
        elif symbol in {"==", "!="}:
            if "string" in {left_hint, right_hint}:
                operand_sort = "string"
            elif "real" in {left_hint, right_hint}:
                operand_sort = "real"
            elif "bool" in {left_hint, right_hint}:
                operand_sort = "bool"
            else:
                operand_sort = "int"
        else:
            operand_sort = result_sort

        left_value = _java_expression(
            left,
            source,
            atoms,
            variables,
            occurrence,
            expected_sort=operand_sort,
            unsupported=unsupported,
            axioms=axioms,
        )
        right_value = _java_expression(
            right,
            source,
            atoms,
            variables,
            occurrence,
            expected_sort=operand_sort,
            unsupported=unsupported,
            axioms=axioms,
        )
        try:
            if symbol == "&&" and z3.is_bool(left_value) and z3.is_bool(right_value):
                return z3.And(left_value, right_value)
            if symbol == "||" and z3.is_bool(left_value) and z3.is_bool(right_value):
                return z3.Or(left_value, right_value)
            if symbol in {"&", "|", "^"} and z3.is_bool(left_value) and z3.is_bool(right_value):
                if symbol == "&":
                    return z3.And(left_value, right_value)
                if symbol == "|":
                    return z3.Or(left_value, right_value)
                return z3.Xor(left_value, right_value)
            if symbol == "&" and z3.is_int(left_value) and z3.is_int(right_value):
                if z3.is_int_value(right_value):
                    mask = right_value.as_long()
                    if mask == 0:
                        return z3.IntVal(0)
                    if mask > 0 and (mask & (mask + 1)) == 0:
                        return left_value % z3.IntVal(mask + 1)
                if z3.is_int_value(left_value):
                    mask = left_value.as_long()
                    if mask == 0:
                        return z3.IntVal(0)
                    if mask > 0 and (mask & (mask + 1)) == 0:
                        return right_value % z3.IntVal(mask + 1)
                unsupported.add(f"binary_expression:{_node_text(node, source)}")
                return _z3_uninterpreted_int_op("java_bit_and", left_value, right_value)
            if symbol == "|" and z3.is_int(left_value) and z3.is_int(right_value):
                unsupported.add(f"binary_expression:{_node_text(node, source)}")
                return _z3_uninterpreted_int_op("java_bit_or", left_value, right_value)
            if symbol == "^" and z3.is_int(left_value) and z3.is_int(right_value):
                unsupported.add(f"binary_expression:{_node_text(node, source)}")
                return _z3_uninterpreted_int_op("java_bit_xor", left_value, right_value)
            if symbol == "<<" and z3.is_int(left_value) and z3.is_int(right_value):
                if z3.is_int_value(right_value):
                    shift = right_value.as_long()
                    if 0 <= shift <= 30:
                        return left_value * z3.IntVal(1 << shift)
                unsupported.add(f"binary_expression:{_node_text(node, source)}")
                return _z3_uninterpreted_int_op("java_shl", left_value, right_value)
            if symbol == ">>" and z3.is_int(left_value) and z3.is_int(right_value):
                if z3.is_int_value(right_value):
                    shift = right_value.as_long()
                    if shift == 0:
                        return left_value
                    if 1 <= shift <= 30:
                        return left_value / z3.IntVal(1 << shift)
                unsupported.add(f"binary_expression:{_node_text(node, source)}")
                return _z3_uninterpreted_int_op("java_shr", left_value, right_value)
            if symbol == ">>>" and z3.is_int(left_value) and z3.is_int(right_value):
                if z3.is_int_value(right_value):
                    shift = right_value.as_long()
                    if shift == 0:
                        return left_value
                    if 1 <= shift <= 30:
                        return z3.If(
                            left_value >= 0,
                            left_value / z3.IntVal(1 << shift),
                            _z3_uninterpreted_int_op("java_ushr", left_value, right_value),
                        )
                unsupported.add(f"binary_expression:{_node_text(node, source)}")
                return _z3_uninterpreted_int_op("java_ushr", left_value, right_value)
            if symbol == "+" and z3.is_string(left_value) and z3.is_string(right_value):
                return z3.Concat(left_value, right_value)
            if symbol in {"==", "!="}:
                aligned = _align_pair(left_value, right_value)
                if aligned is not None:
                    l_al, r_al = aligned
                    return (l_al == r_al) if symbol == "==" else (l_al != r_al)
            if symbol in {"<", "<=", ">", ">=", "+", "-", "*", "/"}:
                aligned = _coerce_numeric_pair(left_value, right_value)
                if aligned is not None:
                    l_al, r_al = aligned
                    if symbol == "<":
                        return l_al < r_al
                    if symbol == "<=":
                        return l_al <= r_al
                    if symbol == ">":
                        return l_al > r_al
                    if symbol == ">=":
                        return l_al >= r_al
                    if symbol == "+":
                        return _signed_integer(l_al + r_al, _java_integral_width(node, source))
                    if symbol == "-":
                        return _signed_integer(l_al - r_al, _java_integral_width(node, source))
                    if symbol == "*":
                        return _signed_integer(l_al * r_al, _java_integral_width(node, source))
                    if symbol == "/":
                        if z3.is_int(l_al) and z3.is_int(r_al):
                            return _signed_integer(_integer_quotient(l_al, r_al), _java_integral_width(node, source))
                        return l_al / r_al
            if symbol == "%" and z3.is_int(left_value) and z3.is_int(right_value):
                return left_value - right_value * _integer_quotient(left_value, right_value)
        except (TypeError, z3.Z3Exception):
            return _java_atom(
                node, source, atoms, variables, occurrence, result_sort, unsupported
            )
        return _java_atom(
            node, source, atoms, variables, occurrence, result_sort, unsupported
        )
    if node_type in {"unary_expression", "update_expression"}:
        operand = node.child_by_field_name("operand") or _named_child(node)
        symbol = _java_operator(node, source)
        if operand is not None and symbol is not None:
            if symbol == "!":
                operand_sort = "bool"
            elif symbol == "~":
                operand_sort = "int"
            else:
                op_hint = _infer_sort(operand, source, variables, occurrence)
                operand_sort = "real" if (op_hint == "real" or expected_sort == "real") else "int"
            value = _java_expression(
                operand,
                source,
                atoms,
                variables,
                occurrence,
                expected_sort=operand_sort,
                unsupported=unsupported,
                axioms=axioms,
            )
            if symbol == "!" and z3.is_bool(value):
                return z3.Not(value)
            if symbol == "-" and (z3.is_int(value) or z3.is_real(value)):
                return _signed_integer(-value, _java_integral_width(node, source))
            if symbol == "+" and (z3.is_int(value) or z3.is_real(value)):
                return value
            if symbol == "~" and z3.is_int(value):
                return -value - 1
        return _java_atom(
            node, source, atoms, variables, occurrence, result_sort, unsupported
        )
    if node_type == "cast_expression":
        cast_type = node.child_by_field_name("type")
        expression = (
            node.child_by_field_name("value")
            or node.child_by_field_name("expression")
            or (node.named_children[-1] if node.named_children else None)
        )
        if expression is not None:
            target_sort = _java_sort_hint(node, source) or result_sort
            inner_sort = _infer_sort(expression, source, variables, occurrence)
            value = _java_expression(
                expression,
                source,
                atoms,
                variables,
                occurrence,
                expected_sort=inner_sort or target_sort,
                unsupported=unsupported,
                axioms=axioms,
            )
            if target_sort == "real" and z3.is_int(value):
                return z3.ToReal(value)
            target = _node_text(cast_type, source) if cast_type else ""
            if target in {"byte", "char", "short", "int", "long"} and z3.is_arith(value):
                return _integer_cast(value, target)
            return value
    return _java_atom(
        node, source, atoms, variables, occurrence, result_sort, unsupported
    )


def _seed_variable_sorts(
    root: Any,
    source: bytes,
    variables: dict[str, Any],
    occurrence: int,
) -> None:
    """Pre-register unambiguous string/real variable sorts before top-down translation."""
    stack = [root]
    while stack:
        node = stack.pop()
        node_type = node.type
        if node_type in {"binary_expression", "infix_expression"}:
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None and right is not None:
                lh = _java_sort_hint(left, source)
                rh = _java_sort_hint(right, source)
                for target_sort in ("string", "real"):
                    if lh == target_sort and rh is None:
                        unwrapped = _unwrap_parens_and_casts(right)
                        if unwrapped.type in {"identifier", "field_access"}:
                            _java_variable(_node_text(unwrapped, source), variables, occurrence, target_sort)
                    elif rh == target_sort and lh is None:
                        unwrapped = _unwrap_parens_and_casts(left)
                        if unwrapped.type in {"identifier", "field_access"}:
                            _java_variable(_node_text(unwrapped, source), variables, occurrence, target_sort)
        elif node_type == "method_invocation":
            obj, name, args = _method_call_parts(node, source)
            if obj is not None and name in {
                "length", "startsWith", "endsWith", "contains", "indexOf", "charAt",
                "equalsIgnoreCase", "toLowerCase", "toUpperCase", "trim", "substring",
            }:
                unwrapped = _unwrap_parens_and_casts(obj)
                if unwrapped.type in {"identifier", "field_access"}:
                    _java_variable(_node_text(unwrapped, source), variables, occurrence, "string")
            if obj is not None and name in {"equals", "equalsIgnoreCase"} and len(args) == 1:
                if _java_sort_hint(obj, source) == "string":
                    unwrapped = _unwrap_parens_and_casts(args[0])
                    if unwrapped.type in {"identifier", "field_access"}:
                        _java_variable(_node_text(unwrapped, source), variables, occurrence, "string")
                elif _java_sort_hint(args[0], source) == "string":
                    unwrapped = _unwrap_parens_and_casts(obj)
                    if unwrapped.type in {"identifier", "field_access"}:
                        _java_variable(_node_text(unwrapped, source), variables, occurrence, "string")
        stack.extend(node.named_children)


def _path_constraint(
    document: dict[str, Any],
    path: dict[str, Any],
    source_root: Path | None,
    atoms: dict[str, Any],
    variables: dict[str, Any],
    condition_overrides: dict[str, dict[str, Any]] | None = None,
    axioms: list[Any] | None = None,
) -> tuple[Any, list[dict[str, Any]]]:
    outgoing: dict[str, list[dict[str, Any]]] = {}
    for edge in document.get("graph", {}).get("edges", []):
        outgoing.setdefault(edge["source"], []).append(edge)
    nodes = {node["id"]: node for node in document.get("graph", {}).get("nodes", [])}
    source_cache: dict[Path, dict[int, list[dict[str, Any]]]] = {}
    terms: list[Any] = []
    evidence: list[dict[str, Any]] = []
    occurrences: dict[Any, int] = {}
    local_axioms: list[Any] = []
    target_axioms = axioms if axioms is not None else local_axioms
    path_nodes = path.get("nodes", [])
    for source, target in zip(path_nodes, path_nodes[1:]):
        candidates = [edge for edge in outgoing.get(source, []) if edge.get("target") == target]
        if not candidates:
            evidence.append({"source": source, "target": target, "missing": True})
            continue
        edge = candidates[0]
        source_expression = _condition_for_node(
            source_root, nodes.get(source, {}), source_cache
        )
        expression = (condition_overrides or {}).get(source) or source_expression
        polarity_expression = source_expression or expression
        choice = _branch_choice(
            document, source, edge, outgoing[source], expression=polarity_expression
        )
        item = {"source": source, "target": target, "kind": edge.get("kind")}
        if choice is None:
            evidence.append(item)
            continue
        predicate, polarity = choice
        if expression is not None and polarity in {"true", "false"}:
            condition_node = expression["node"]
            condition_source = expression["source"]
            condition_text = _node_text(condition_node, condition_source)
            occ_key = (
                expression["source_file"],
                expression["start_line"],
                expression["end_line"],
                condition_text,
            )
            occurrence = occurrences.get(occ_key, 0)
            occurrences[occ_key] = occurrence + 1
            unsupported: set[str] = set()
            _seed_variable_sorts(condition_node, condition_source, variables, occurrence)
            condition = _java_expression(
                condition_node,
                condition_source,
                atoms,
                variables,
                occurrence,
                expected_sort="bool",
                unsupported=unsupported,
                axioms=target_axioms,
            )
            if not z3.is_bool(condition):
                condition = _java_atom(
                    condition_node,
                    condition_source,
                    atoms,
                    variables,
                    occurrence,
                    "bool",
                    unsupported,
                )
            term = condition if polarity == "true" else z3.Not(condition)
            item.update(
                {
                    "predicate": condition_text,
                    "predicate_lines": [
                        expression["start_line"],
                        expression["end_line"],
                    ],
                    "polarity": polarity,
                    "constraint_type": "source_expression",
                    "precision": "abstracted" if unsupported else "exact_subset",
                    "unsupported_expressions": sorted(unsupported),
                    "source_file": expression["source_file"],
                }
            )
        else:
            occ_key = ("abstract", predicate)
            occurrence = occurrences.get(occ_key, 0)
            occurrences[occ_key] = occurrence + 1
            key = f"{predicate}@{occurrence}={polarity}"
            term = atoms.setdefault(key, z3.Bool("branch_" + hashlib.sha1(key.encode()).hexdigest()[:16]))
            item.update(
                {
                    "predicate": predicate,
                    "polarity": polarity,
                    "constraint_type": "abstract_branch",
                    "precision": "abstracted",
                }
            )
        terms.append(term)
        evidence.append(item)
    if axioms is None and local_axioms:
        all_terms = [*local_axioms, *terms]
        return (z3.And(*all_terms) if all_terms else z3.BoolVal(True)), evidence
    return (z3.And(*terms) if terms else z3.BoolVal(True)), evidence


def _solve_formula(
    formula: Any,
    atoms: dict[str, Any],
    variables: dict[str, Any] | None = None,
    axioms: list[Any] | None = None,
) -> dict[str, Any]:
    solver = z3.Solver()
    solver.set("timeout", 2500)
    if axioms:
        solver.add(*axioms)
    solver.add(formula)
    status = solver.check()
    model: dict[str, Any] = {}
    if status == z3.sat:
        assignment = solver.model()
        for text, variable in atoms.items():
            model[text] = z3.is_true(assignment.eval(variable, model_completion=True))
        for text, variable in (variables or {}).items():
            value = assignment.eval(variable, model_completion=True)
            if z3.is_true(value):
                model[text] = True
            elif z3.is_false(value):
                model[text] = False
            elif z3.is_int_value(value):
                model[text] = value.as_long()
            elif z3.is_string_value(value):
                model[text] = value.as_string()
            elif z3.is_rational_value(value):
                model[text] = str(value.as_fraction())
            else:
                model[text] = str(value)
    return {
        "status": str(status),
        "sat": status == z3.sat,
        "model": model,
        "smt2": solver.sexpr(),
    }


def _constraint_quality(evidence: list[dict[str, Any]], *, require_exact: bool = False) -> dict[str, Any]:
    constraints = [item for item in evidence if item.get("constraint_type")]
    exact = [
        item
        for item in constraints
        if item.get("constraint_type") == "source_expression"
        and item.get("precision") == "exact_subset"
    ]
    abstracted = [item for item in constraints if item not in exact]
    return {
        "constraint_count": len(constraints),
        "exact_source_constraint_count": len(exact),
        "abstracted_constraint_count": len(abstracted),
        "has_abstracted_fallback": bool(abstracted),
        "sufficient_for_confirmation": bool(constraints) and (not require_exact or not abstracted),
    }


def _boundary_constraint_quality(
    old_evidence: list[dict[str, Any]], new_evidence: list[dict[str, Any]]
) -> dict[str, Any]:
    def fingerprint(item: dict[str, Any]) -> tuple[Any, ...] | None:
        if not item.get("constraint_type"):
            return None
        return (
            item.get("constraint_type"),
            item.get("predicate"),
            item.get("polarity"),
            item.get("precision"),
        )

    old_items = [fingerprint(item) for item in old_evidence]
    new_items = [fingerprint(item) for item in new_evidence]
    old_counts = Counter(item for item in old_items if item is not None)
    new_counts = Counter(item for item in new_items if item is not None)
    old_changed = list((old_counts - new_counts).elements())
    new_changed = list((new_counts - old_counts).elements())
    changed = [*old_changed, *new_changed]
    has_abstracted = any(
        item[0] != "source_expression" or item[3] != "exact_subset"
        for item in changed
    )
    return {
        "sufficient_for_confirmation": bool(changed),
        "has_abstracted_fallback": has_abstracted,
        "old_changed_constraints": [list(item) for item in old_changed],
        "new_changed_constraints": [list(item) for item in new_changed],
        "common_constraint_count": sum((old_counts & new_counts).values()),
    }


def _extract_symbolic_outputs(
    lines: tuple[str, ...],
    atoms: dict[str, Any],
    variables: dict[str, Any],
    axioms: list[Any] | None = None,
) -> list[dict[str, Any]]:
    parser = _java_parser()
    if parser is None:
        return []
    body = "".join(lines)
    source = f"class __PatchLabel__ {{ Object __output__() {{\n{body}\n}} }}".encode()
    tree = parser.parse(source)
    outputs: list[dict[str, Any]] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        expression = None
        channel = None
        if node.type == "return_statement":
            expression = _named_child(node)
            channel = "return"
        elif node.type == "assignment_expression":
            operator = node.child_by_field_name("operator")
            if operator is not None and _node_text(operator, source) == "=":
                expression = node.child_by_field_name("right")
                left = node.child_by_field_name("left")
                if left is not None:
                    channel = f"assign:{_node_text(left, source)}"
        elif node.type == "method_invocation":
            name = node.child_by_field_name("name")
            if name is not None and _node_text(name, source) in {
                "add",
                "append",
                "put",
                "remove",
                "set",
            }:
                channel = f"effect:{_node_text(node, source)}"
        if channel is not None:
            if expression is None:
                outputs.append(
                    {
                        "channel": channel,
                        "text": _node_text(node, source),
                        "expression": None,
                        "unsupported": ["side_effect_call"],
                    }
                )
            else:
                unsupported: set[str] = set()
                sort = _infer_sort(expression, source, variables, 0) or "int"
                symbolic = _java_expression(
                    expression,
                    source,
                    atoms,
                    variables,
                    0,
                    expected_sort=sort,
                    unsupported=unsupported,
                    axioms=axioms,
                )
                outputs.append(
                    {
                        "channel": channel,
                        "text": _node_text(expression, source),
                        "expression": symbolic,
                        "unsupported": sorted(unsupported),
                    }
                )
        stack.extend(reversed(node.named_children))
    return outputs


def _variant_constraint(
    units: list[PatchUnit],
    reverted: int | None,
    *,
    document: dict[str, Any] | None = None,
    path: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = {
        "constraints": "patched path with one patch unit restored to its old condition",
        "solver": {"status": "unavailable", "sat": None, "model": {}, "smt2": ""},
    }
    if document is None or path is None or reverted is None:
        return result
    structural = _path_is_sat(document, path)
    result["path_id"] = path.get("id")
    result["structural_path"] = structural
    if not structural.get("sat", False):
        result["solver"] = {"status": "unsat", "sat": False, "model": {}, "smt2": ""}
        return result
    unit = next((item for item in units if item.index == reverted), None)
    if unit is None:
        return result
    old_condition = _condition_from_lines(unit.old_lines)
    new_condition = _condition_from_lines(unit.new_lines)
    if new_condition is not None and old_condition is None:
        result["reason"] = "old_condition_not_recovered"
        return result
    nodes = {node["id"]: node for node in document.get("graph", {}).get("nodes", [])}
    overrides: dict[str, dict[str, Any]] = {}
    if old_condition is not None:
        for node_id in path.get("nodes", []):
            node = nodes.get(node_id)
            if node is not None and _node_matches_unit_file(node, unit) and any(
                _overlaps(node, start, end) for start, end in unit.new_changed_ranges
            ):
                overrides[node_id] = old_condition
        if not overrides:
            result["reason"] = "reverted_condition_not_mapped_to_path"
            return result
    atoms: dict[str, Any] = {}
    variables: dict[str, Any] = {}
    axioms: list[Any] = []
    formula, evidence = _path_constraint(
        document,
        path,
        _document_source_root(document),
        atoms,
        variables,
        condition_overrides=overrides,
        axioms=axioms,
    )
    solved = _solve_formula(formula, atoms, variables, axioms=axioms)
    result["solver"] = solved
    result["edge_constraints"] = evidence
    result["reverted_condition"] = (
        _node_text(old_condition["node"], old_condition["source"])
        if old_condition is not None
        else None
    )
    result["condition_override_nodes"] = sorted(overrides)
    return result


def _variant_outputs(
    units: list[PatchUnit],
    reverted: int | None,
    atoms: dict[str, Any],
    variables: dict[str, Any],
    axioms: list[Any] | None = None,
) -> list[dict[str, Any]]:
    return [
        output
        for unit in units
        for output in _extract_symbolic_outputs(
            unit.old_lines if unit.index == reverted else unit.new_lines,
            atoms,
            variables,
            axioms=axioms,
        )
    ]


def _compare_symbolic_outputs(
    full: list[dict[str, Any]],
    variant: list[dict[str, Any]],
    axioms: list[Any] | None = None,
) -> dict[str, Any]:
    if not full and not variant:
        return {"status": "unavailable", "equivalent": None, "reason": "no_symbolic_output"}
    full_channels = [item["channel"] for item in full]
    variant_channels = [item["channel"] for item in variant]
    if full_channels != variant_channels:
        return {
            "status": "different_output_channels",
            "equivalent": False,
            "full_channels": full_channels,
            "variant_channels": variant_channels,
        }
    unsupported = sorted(
        {
            value
            for item in [*full, *variant]
            for value in item["unsupported"]
        }
    )
    has_side_effect = any(
        item["expression"] is None or "side_effect_call" in item["unsupported"]
        for item in [*full, *variant]
    )
    if has_side_effect:
        return {
            "status": "unavailable",
            "equivalent": None,
            "reason": "unsupported_symbolic_output",
            "unsupported_expressions": unsupported,
            "full": [{"channel": item["channel"], "text": item["text"]} for item in full],
            "variant": [
                {"channel": item["channel"], "text": item["text"]} for item in variant
            ],
        }
    differences: list[Any] = []
    for old, new in zip(full, variant):
        aligned = _align_pair(old["expression"], new["expression"])
        if aligned is None:
            return {
                "status": "unavailable",
                "equivalent": None,
                "reason": "incompatible_symbolic_output_sorts",
                "unsupported_expressions": unsupported,
                "full": [{"channel": item["channel"], "text": item["text"]} for item in full],
                "variant": [
                    {"channel": item["channel"], "text": item["text"]} for item in variant
                ],
            }
        differences.append(aligned[0] != aligned[1])
    solver = z3.Solver()
    solver.set("timeout", 2500)
    if axioms:
        solver.add(*axioms)
    solver.add(z3.Or(*differences) if differences else z3.BoolVal(False))
    status = solver.check()
    return {
        "status": str(status),
        "equivalent": status == z3.unsat,
        "has_abstracted_fallback": bool(unsupported),
        "unsupported_expressions": unsupported,
        "full": [{"channel": item["channel"], "text": item["text"]} for item in full],
        "variant": [
            {"channel": item["channel"], "text": item["text"]} for item in variant
        ],
        "equivalence_query": "OR(symbolic_output_full != symbolic_output_variant)",
        "smt2": solver.sexpr(),
    }


def _root_cause_test(buggy: dict[str, Any], patched: dict[str, Any], units: list[PatchUnit]) -> dict[str, Any]:
    old_false = [
        item for item in _path_labels(buggy, "false")
        if _path_touches_any_unit(buggy, item["path"], units, patched=False)
    ]
    patched_paths = patched.get("path_set", [])
    new_false = [
        item for item in _path_labels(patched, "false")
        if _path_touches_any_unit(patched, item["path"], units, patched=True)
    ]
    new_signatures = {
        _path_signature(patched, item["path"]): item for item in new_false
    }
    for item in old_false:
        signature = _path_signature(buggy, item["path"])
        if signature in new_signatures:
            return {
                "label": True,
                "status": "confirmed",
                "stopped_after": "same_false_path",
                "evidence": {
                    "reason": "same_false_path_after_patch",
                    "old_path_id": item["path"]["id"],
                    "patched_path_id": new_signatures[signature]["path"]["id"],
                    "path_signature": list(signature),
                    "sat": _path_is_sat(patched, new_signatures[signature]["path"]),
                },
            }
    branch = _branch_evidence(buggy, patched, units)
    inconclusive_candidates: list[dict[str, Any]] = []
    if branch["new_branch"]:
        branch_methods = set(branch.get("increased_branch_methods", []))
        old_outside = {
            _outside_signature(buggy, item["path"], units, patched=False)
            for item in old_false
            if not branch_methods or item["path"].get("method_id") in branch_methods
        }
        for path in patched_paths:
            if branch_methods and path.get("method_id") not in branch_methods:
                continue
            if _outside_signature(patched, path, units, patched=True) in old_outside and _path_touches_any_unit(
                patched, path, units, patched=True
            ):
                reachability = _path_is_sat(patched, path)
                quality = _constraint_quality(reachability.get("edge_constraints", []), require_exact=True)
                if not reachability.get("sat", False):
                    continue
                if not quality["sufficient_for_confirmation"]:
                    inconclusive_candidates.append(
                        {
                            "patched_path_id": path["id"],
                            "sat": reachability,
                            "constraint_quality": quality,
                        }
                    )
                    continue
                return {
                    "label": True,
                    "status": "confirmed",
                    "stopped_after": "old_false_path_reachable_after_new_branch",
                    "evidence": {
                        "branch": branch,
                        "patched_path_id": path["id"],
                        "sat": reachability,
                        "constraint_quality": quality,
                    },
                }
    if inconclusive_candidates:
        return {
            "label": None,
            "status": "inconclusive",
            "stopped_after": "only_abstracted_reachability_witnesses",
            "evidence": {
                "branch": branch,
                "candidates": inconclusive_candidates,
            },
        }
    return {
        "label": False,
        "status": "not_confirmed",
        "stopped_after": "no_false_path_witness",
        "evidence": {"branch": branch, "old_false_paths": len(old_false), "patched_false_paths": len(new_false)},
    }


def _boundary_test(buggy: dict[str, Any], patched: dict[str, Any], units: list[PatchUnit]) -> dict[str, Any]:
    branch = _branch_evidence(buggy, patched, units)
    old_false = _path_labels(buggy, "false")
    patched_false_labels = _path_labels(patched, "false")
    has_patched_false = bool(patched_false_labels)
    inconclusive_candidates: list[dict[str, Any]] = []
    first_confirmed_boundary: dict[str, Any] | None = None
    patched_by_outside_sig: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for path in patched.get("path_set", []):
        if _path_touches_any_unit(patched, path, units, patched=True):
            sig = _outside_signature(patched, path, units, patched=True)
            patched_by_outside_sig.setdefault(sig, []).append(path)
    for old_item in old_false:
        old_impacted = [
            unit.index for unit in units
            if _path_touches_unit(buggy, old_item["path"], unit, patched=False)
        ]
        if not old_impacted:
            continue
        old_sig = _outside_signature(buggy, old_item["path"], units, patched=False)
        patched_paths = patched_by_outside_sig.get(old_sig, [])
        if not patched_paths:
            continue
        old_test_ids = _path_test_ids(
            buggy, str(old_item["path"]["id"]), "false"
        )
        atoms: dict[str, Any] = {}
        variables: dict[str, Any] = {}
        old_axioms: list[Any] = []
        old_constraint, old_evidence = _path_constraint(
            buggy,
            old_item["path"],
            _document_source_root(buggy),
            atoms,
            variables,
            axioms=old_axioms,
        )
        for patched_path in patched_paths:
            patched_false_test_ids = (
                _path_test_ids(patched, str(patched_path.get("id")), "false")
                if has_patched_false
                else set()
            )
            shared_failing_tests = sorted(old_test_ids & patched_false_test_ids)
            if first_confirmed_boundary is not None and not shared_failing_tests:
                continue
            candidate_atoms = dict(atoms)
            candidate_variables = dict(variables)
            candidate_axioms = list(old_axioms)
            new_constraint, new_evidence = _path_constraint(
                patched,
                patched_path,
                _document_source_root(patched),
                candidate_atoms,
                candidate_variables,
                axioms=candidate_axioms,
            )
            changed_quality = _boundary_constraint_quality(
                old_evidence, new_evidence
            )
            if not changed_quality["sufficient_for_confirmation"]:
                continue
            new_impacted = [
                unit.index for unit in units
                if _path_touches_unit(patched, patched_path, unit, patched=True)
            ] or list(old_impacted)
            old_only = z3.And(old_constraint, z3.Not(new_constraint))
            new_only = z3.And(z3.Not(old_constraint), new_constraint)
            old_only_res = _solve_formula(
                old_only, candidate_atoms, candidate_variables, axioms=candidate_axioms
            )
            new_only_res = _solve_formula(
                new_only, candidate_atoms, candidate_variables, axioms=candidate_axioms
            )
            if old_only_res["sat"]:
                solver_res = old_only_res
            elif new_only_res["sat"]:
                solver_res = new_only_res
            else:
                solver_res = {
                    "status": "unknown"
                    if "unknown" in {old_only_res["status"], new_only_res["status"]}
                    else "unsat",
                    "sat": False,
                    "model": {},
                    "smt2": old_only_res["smt2"],
                }
            boundary = {
                "formula": "(C_old AND NOT C_new) OR (NOT C_old AND C_new)",
                "formula_symbols": "(C_old ∧ ¬C_new) ∨ (¬C_old ∧ C_new)",
                "constraint_source": "source_expressions_with_abstract_fallback",
                "old_constraints": old_evidence,
                "new_constraints": new_evidence,
                "old_constraint_quality": _constraint_quality(old_evidence),
                "new_constraint_quality": _constraint_quality(new_evidence),
                "changed_constraint_quality": changed_quality,
                "directions": {
                    "old_only": old_only_res,
                    "new_only": new_only_res,
                },
                "solver": solver_res,
            }
            candidate = {
                "old_false_path_id": old_item["path"]["id"],
                "patched_path_id": patched_path.get("id"),
                "patch_units_on_old_false_path": old_impacted,
                "patch_units_on_patched_path": new_impacted,
                "shared_failing_tests": shared_failing_tests,
                "boundary": boundary,
            }
            if solver_res["sat"]:
                if shared_failing_tests:
                    return {
                        "label": True,
                        "status": "confirmed",
                        "stopped_after": "v2_failing_test_remains_in_changed_boundary",
                        "evidence": {
                            "branch": branch,
                            "boundary_variant": "v2_buggy_input_not_fully_repaired",
                            "path_reaches_modified_unit": True,
                            **candidate,
                        },
                    }
                confirmed_result = {
                    "label": True,
                    "status": "confirmed",
                    "stopped_after": "changed_boundary_satisfiable",
                    "evidence": {
                        "branch": branch,
                        "boundary_variant": "changed_boundary_satisfiable",
                        "path_reaches_modified_unit": True,
                        **candidate,
                    },
                }
                if not has_patched_false:
                    return confirmed_result
                if first_confirmed_boundary is None:
                    first_confirmed_boundary = confirmed_result

    if has_patched_false and any(
        _path_touches_any_unit(buggy, item["path"], units, patched=False)
        for item in old_false
    ):
        patched_false_by_sig: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
        for patched_item in patched_false_labels:
            if _path_touches_any_unit(patched, patched_item["path"], units, patched=True):
                sig = _outside_signature(patched, patched_item["path"], units, patched=True)
                patched_false_by_sig.setdefault(sig, []).append(patched_item)
        for old_item in _path_labels(buggy, "true"):
            if not _path_touches_any_unit(
                buggy, old_item["path"], units, patched=False
            ):
                continue
            old_test_ids = _path_test_ids(
                buggy, str(old_item["path"]["id"]), "true"
            )
            old_true_sig = _outside_signature(buggy, old_item["path"], units, patched=False)
            for patched_item in patched_false_by_sig.get(old_true_sig, []):
                shared_regression_tests = sorted(
                    old_test_ids
                    & _path_test_ids(
                        patched, str(patched_item["path"]["id"]), "false"
                    )
                )
                if not shared_regression_tests:
                    continue
                atoms: dict[str, Any] = {}
                variables: dict[str, Any] = {}
                axioms: list[Any] = []
                old_constraint, old_evidence = _path_constraint(
                    buggy,
                    old_item["path"],
                    _document_source_root(buggy),
                    atoms,
                    variables,
                    axioms=axioms,
                )
                new_constraint, new_evidence = _path_constraint(
                    patched,
                    patched_item["path"],
                    _document_source_root(patched),
                    atoms,
                    variables,
                    axioms=axioms,
                )
                quality = _boundary_constraint_quality(old_evidence, new_evidence)
                if not quality["sufficient_for_confirmation"]:
                    continue
                old_only_res = _solve_formula(
                    z3.And(old_constraint, z3.Not(new_constraint)), atoms, variables, axioms=axioms
                )
                solved = (
                    old_only_res
                    if old_only_res["sat"]
                    else _solve_formula(
                        z3.And(z3.Not(old_constraint), new_constraint), atoms, variables, axioms=axioms
                    )
                )
                if solved["sat"]:
                    return {
                        "label": True,
                        "status": "confirmed",
                        "stopped_after": "v1_passing_test_regressed_in_changed_boundary",
                        "evidence": {
                            "branch": branch,
                            "boundary_variant": "v1_safe_input_incorrectly_changed",
                            "old_true_path_id": old_item["path"]["id"],
                            "patched_false_path_id": patched_item["path"]["id"],
                            "shared_regression_tests": shared_regression_tests,
                            "boundary": {
                                "formula": "(C_old AND NOT C_new) OR (NOT C_old AND C_new)",
                                "formula_symbols": "(C_old ∧ ¬C_new) ∨ (¬C_old ∧ C_new)",
                                "old_constraints": old_evidence,
                                "new_constraints": new_evidence,
                                "changed_constraint_quality": quality,
                                "solver": solved,
                            },
                        },
                    }
    if first_confirmed_boundary is not None:
        return first_confirmed_boundary
    if inconclusive_candidates:
        return {
            "label": None,
            "status": "inconclusive",
            "stopped_after": "boundary_change_without_semantic_failure_witness",
            "evidence": {
                "branch": branch,
                "old_false_paths": len(old_false),
                "candidates": inconclusive_candidates,
            },
        }
    return {
        "label": False,
        "status": "not_confirmed",
        "stopped_after": "no_modified_false_path_or_unsat_boundary",
        "evidence": {"branch": branch, "old_false_paths": len(old_false)},
    }


def _unit_brace_profile(unit: PatchUnit) -> tuple[int, bool]:
    """Return (net_brace_delta, is_closing_brace_only_hunk) for a PatchUnit."""
    old_text = "".join(unit.old_lines)
    new_text = "".join(unit.new_lines)
    old_clean = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*.*?\*/', "", old_text, flags=re.S)
    new_clean = re.sub(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*.*?\*/', "", new_text, flags=re.S)
    net_delta = (new_clean.count("{") - new_clean.count("}")) - (old_clean.count("{") - old_clean.count("}"))
    old_non_brace = re.sub(r"[{}\s]+", "", old_clean)
    new_non_brace = re.sub(r"[{}\s]+", "", new_clean)
    brace_only = old_non_brace == new_non_brace and net_delta != 0
    return net_delta, brace_only


def _is_single_brace_wrapped_unit(units: list[PatchUnit]) -> bool:
    if len(units) < 2:
        return False
    classes = {_unit_class_name(unit) for unit in units}
    if len(classes) > 1:
        return False
    profiles = [_unit_brace_profile(unit) for unit in units]
    non_brace_only = [delta for delta, brace_only in profiles if not brace_only]
    brace_only_deltas = [delta for delta, brace_only in profiles if brace_only]
    return (
        len(non_brace_only) == 1
        and non_brace_only[0] != 0
        and bool(brace_only_deltas)
        and sum(delta for delta, _ in profiles) == 0
    )


def _strip_comments_and_whitespace(lines: list[str]) -> str:
    text = "\n".join(lines)
    out: list[str] = []
    i = 0
    n = len(text)
    in_str: str | None = None
    while i < n:
        ch = text[i]
        if in_str is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
        elif ch in ('"', "'"):
            in_str = ch
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
        else:
            if not ch.isspace():
                out.append(ch)
            i += 1
    return "".join(out)


def _is_format_or_comment_only_unit(unit: PatchUnit) -> bool:
    return _strip_comments_and_whitespace(unit.old_lines) == _strip_comments_and_whitespace(
        unit.new_lines
    )


def _overrepair_test(buggy: dict[str, Any], patched: dict[str, Any], units: list[PatchUnit]) -> dict[str, Any]:
    if len(units) < 2:
        return {"label": False, "status": "not_confirmed", "stopped_after": "single_patch_unit", "evidence": {"unit_count": len(units)}}
    ignored_format_units = [u.index for u in units if _is_format_or_comment_only_unit(u)]
    semantic_units = [u for u in units if not _is_format_or_comment_only_unit(u)]
    extra_ev: dict[str, Any] = {}
    if ignored_format_units:
        extra_ev["semantic_unit_count"] = len(semantic_units)
        extra_ev["ignored_format_only_units"] = ignored_format_units
    if len(semantic_units) < 2:
        return {
            "label": False,
            "status": "not_confirmed",
            "stopped_after": "single_semantic_patch_unit",
            "evidence": {"unit_count": len(units), **extra_ev},
        }
    if _is_single_brace_wrapped_unit(semantic_units):
        return {
            "label": False,
            "status": "not_confirmed",
            "stopped_after": "single_logical_patch_unit",
            "evidence": {
                "unit_count": len(units),
                "reason": "brace_paired_single_control_wrapper",
                **extra_ev,
            },
        }
    old_false = [item["path"] for item in _path_labels(buggy, "false")]
    if not old_false:
        return {"label": False, "status": "not_confirmed", "stopped_after": "no_bug_paths", "evidence": {"unit_count": len(units), **extra_ev}}
    unused: list[int] = []
    touched_by_unit: dict[str, list[str]] = {}
    for unit in semantic_units:
        path_ids = [
            str(path.get("id")) for path in old_false
            if _path_touches_unit(buggy, path, unit, patched=False)
        ]
        touched_by_unit[str(unit.index)] = path_ids
        touched = bool(path_ids)
        if not touched:
            unused.append(unit.index)
    if unused:
        return {
            "label": True,
            "status": "confirmed",
            "stopped_after": "patch_unit_not_on_false_path",
            "evidence": {
                "unused_patch_units": unused,
                "paths_by_patch_unit": touched_by_unit,
                "unit_count": len(units),
                "criterion": "patch_unit_not_on_any_original_false_path",
                **extra_ev,
            },
        }
    attempts: list[dict[str, Any]] = []
    unavailable_output = False
    for unit in semantic_units:
        witness_paths = [
            path for path in old_false
            if _path_touches_unit(buggy, path, unit, patched=False)
        ]
        witness_path = witness_paths[0] if witness_paths else None
        witness_sig = (
            _outside_signature(buggy, witness_path, units, patched=False)
            if witness_path is not None
            else None
        )
        patched_witness = next(
            (
                path
                for path in patched.get("path_set", [])
                if witness_path is not None
                and _path_touches_unit(patched, path, unit, patched=True)
                and _outside_signature(patched, path, units, patched=True) == witness_sig
            ),
            None,
        )
        reachability = _variant_constraint(
            semantic_units,
            reverted=unit.index,
            document=patched if patched_witness is not None else None,
            path=patched_witness,
        )
        attempt: dict[str, Any] = {
            "reverted_patch_unit": unit.index,
            "active_patch_units": [item.index for item in semantic_units if item.index != unit.index],
            "reset_from": "all_patch_units_applied",
            "false_path_ids": [path.get("id") for path in witness_paths],
            "patched_witness_path_id": (
                patched_witness.get("id") if patched_witness is not None else None
            ),
            "reachability": reachability,
        }
        if reachability["solver"]["sat"] is False:
            attempt["decision"] = "skip_unreachable"
            attempts.append(attempt)
            continue
        if reachability["solver"]["sat"] is None:
            unavailable_output = True
            attempt["decision"] = "inconclusive_reachability"
            attempts.append(attempt)
            continue
        output_atoms: dict[str, Any] = {}
        output_variables: dict[str, Any] = {}
        output_axioms: list[Any] = []
        full_outputs = _variant_outputs(
            semantic_units,
            reverted=None,
            atoms=output_atoms,
            variables=output_variables,
            axioms=output_axioms,
        )
        variant_outputs = _variant_outputs(
            semantic_units,
            reverted=unit.index,
            atoms=output_atoms,
            variables=output_variables,
            axioms=output_axioms,
        )
        comparison = _compare_symbolic_outputs(
            full_outputs, variant_outputs, axioms=output_axioms
        )
        attempt["symbolic_output"] = comparison
        if comparison["equivalent"] is True:
            attempt["decision"] = "redundant"
            attempts.append(attempt)
            return {
                "label": True,
                "status": "confirmed",
                "stopped_after": "reachable_rollback_with_equivalent_output",
                "evidence": {
                    "unit_count": len(units),
                    "confirmed_patch_unit": unit.index,
                    "attempts": attempts,
                    **extra_ev,
                },
            }
        if comparison["equivalent"] is None:
            unavailable_output = True
            attempt["decision"] = "inconclusive_output"
        else:
            attempt["decision"] = "output_changed"
        attempts.append(attempt)
    return {
        "label": None if unavailable_output else False,
        "status": "inconclusive" if unavailable_output else "not_confirmed",
        "stopped_after": "all_patch_units_checked",
        "evidence": {"unit_count": len(units), "attempts": attempts, **extra_ev},
    }


def analyze_pair(
    key: str,
    patch_file: Path,
    buggy_file: Path,
    patched_file: Path,
    patched_manifest: Path | None = None,
    buggy_source_root: Path | None = None,
    patched_source_root: Path | None = None,
) -> dict[str, Any]:
    buggy = json.loads(buggy_file.read_text(encoding="utf-8"))
    patched = json.loads(patched_file.read_text(encoding="utf-8"))
    if buggy_source_root is not None and buggy_source_root.is_dir():
        buggy["_analysis_source_root"] = str(buggy_source_root)
    if patched_source_root is not None and patched_source_root.is_dir():
        patched["_analysis_source_root"] = str(patched_source_root)
    units = load_patch_units(patch_file, patched_manifest)
    filtered_noise_tests = _filter_baseline_noise_false_labels(buggy, patched)
    return {
        "schema_version": "1.1",
        "example": key,
        "patch_file": str(patch_file),
        "patch_units": [asdict(unit) for unit in units],
        "filtered_baseline_noise_tests": filtered_noise_tests,
        "tests": {
            "root_cause_not_fixed": _root_cause_test(buggy, patched, units),
            "boundary_incomplete": _boundary_test(buggy, patched, units),
            "overrepair": _overrepair_test(buggy, patched, units),
        },
        "solver": "z3" if z3 is not None else "structural-fallback",
        "constraint_model": {
            "scope": "source-level branch expressions mapped to CFG edges with target-line polarity resolution when matching worktree source is available",
            "fallback": "unsupported project methods and expressions are abstracted to stable Z3 symbols with precision/has_abstracted_fallback markers retained in evidence",
            "symbolic_values": "Boolean, integer, character, real, string, array, null-state, bitwise/shift, ternary, and high-frequency Java standard library calls are modeled by Z3",
            "symbolic_outputs": "return and assignment expressions are parsed from Java AST nodes and compared with Z3; memory side-effect calls remain inconclusive",
        },
    }


def _one_result(root: Path, key: str, phase: str) -> Path | None:
    candidates = sorted(
        (root / key / phase / "runs").glob("*/experiment.json"),
        key=lambda path: (path.stat().st_mtime, path.parent.name),
    )
    return candidates[-1] if candidates else None


def _result_source_root(
    state_dir: Path,
    dataset_version: str,
    key: str,
    phase: str,
    result_file: Path,
) -> Path | None:
    document = json.loads(result_file.read_text(encoding="utf-8"))
    source_dir = document.get("metadata", {}).get("dir.src.classes")
    fingerprint = document.get("run_fingerprint") or result_file.parent.name
    if not source_dir or not fingerprint:
        return None
    candidate = (
        state_dir
        / "worktrees-v2"
        / dataset_version
        / key
        / phase
        / str(fingerprint)
        / str(source_dir)
    )
    if candidate.is_dir():
        return candidate
    phase_root = state_dir / "worktrees-v2" / dataset_version / key / phase
    alternatives = sorted(
        (path / str(source_dir) for path in phase_root.iterdir()),
        key=lambda path: path.stat().st_mtime if path.is_dir() else -1,
        reverse=True,
    ) if phase_root.is_dir() else []
    return next((path for path in alternatives if path.is_dir()), None)


def _patched_source_copy(
    temporary_root: Path,
    buggy_source_root: Path,
    patch_file: Path,
    class_names: list[str],
) -> Path | None:
    patched_root = temporary_root / hashlib.sha1(str(patch_file).encode()).hexdigest()
    copied: list[Path] = []
    for class_name in class_names:
        source = _resolve_source_file_for_class(buggy_source_root, class_name)
        if source is None:
            continue
        destination = patched_root / source.relative_to(buggy_source_root)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        copied.append(destination)
    if not copied:
        return None
    apply_context_patch(patch_file, copied)
    return patched_root


def _analysis_report_cell(test_name: str, result: dict[str, Any]) -> str:
    status = str(result.get("status", "unknown"))
    stopped = str(result.get("stopped_after", ""))
    evidence = result.get("evidence", {})
    detail = stopped
    if status == "confirmed" and test_name == "root_cause_not_fixed":
        detail = str(evidence.get("reason") or stopped)
        old_path = evidence.get("old_path_id")
        patched_path = evidence.get("patched_path_id")
        if old_path or patched_path:
            detail += f" ({old_path or '?'} -> {patched_path or '?'})"
    elif status == "confirmed" and test_name == "boundary_incomplete":
        boundary = evidence.get("boundary", {})
        model = boundary.get("solver", {}).get("model", {})
        if evidence.get("boundary_variant") == "v1_safe_input_incorrectly_changed":
            detail = (
                f"v1 regression: {evidence.get('old_true_path_id', '?')} -> "
                f"{evidence.get('patched_false_path_id', '?')}; tests "
                f"{evidence.get('shared_regression_tests', [])}; model "
                f"{json.dumps(model, ensure_ascii=False, sort_keys=True)}"
            )
        elif evidence.get("shared_failing_tests"):
            detail = (
                f"v2 still failing: {evidence.get('old_false_path_id', '?')} -> "
                f"{evidence.get('patched_path_id', '?')}; tests "
                f"{evidence.get('shared_failing_tests', [])}; model "
                f"{json.dumps(model, ensure_ascii=False, sort_keys=True)}"
            )
        else:
            detail = (
                f"boundary changed: {evidence.get('old_false_path_id', '?')} -> "
                f"{evidence.get('patched_path_id', '?')}; model "
                f"{json.dumps(model, ensure_ascii=False, sort_keys=True)}"
            )
    elif status == "confirmed" and test_name == "overrepair":
        unit = evidence.get("confirmed_patch_unit")
        unused = evidence.get("unused_patch_units")
        detail = f"redundant unit {unit}" if unit is not None else f"units outside false paths {unused}"
    return f"**{status}** — {detail}".replace("|", "\\|")


def analyze_results(
    results_dir: Path,
    dataset_dir: Path,
    output_file: Path,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    pairs: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="patch-label-analysis-") as temporary:
        temporary_root = Path(temporary)
        for dataset_root in sorted(results_dir.glob("D4JV*")):
            for example_root in sorted(dataset_root.iterdir() if dataset_root.is_dir() else []):
                if not example_root.is_dir():
                    continue
                key = example_root.name
                buggy_file = _one_result(dataset_root, key, "buggy")
                patched_file = _one_result(dataset_root, key, "patched")
                if not buggy_file or not patched_file:
                    continue
                patch_file = dataset_dir / dataset_root.name / key / "thinkrepair.patch"
                if not patch_file.is_file():
                    candidate = discover_candidate_example(dataset_dir / key)
                    if candidate is None or candidate.dataset_version != dataset_root.name:
                        continue
                    patch_file = candidate.patch_file
                manifest = patched_file.parent / "patch-application.json"
                buggy_source_root = (
                    _result_source_root(
                        state_dir, dataset_root.name, key, "buggy", buggy_file
                    )
                    if state_dir is not None
                    else None
                )
                patched_source_root = (
                    _result_source_root(
                        state_dir, dataset_root.name, key, "patched", patched_file
                    )
                    if state_dir is not None
                    else None
                )
                if patched_source_root is None and buggy_source_root is not None:
                    document = json.loads(patched_file.read_text(encoding="utf-8"))
                    patched_source_root = _patched_source_copy(
                        temporary_root,
                        buggy_source_root,
                        patch_file,
                        list(document.get("metadata", {}).get("classes.modified", [])),
                    )
                pairs.append(
                    analyze_pair(
                        key,
                        patch_file,
                        buggy_file,
                        patched_file,
                        manifest,
                        buggy_source_root,
                        patched_source_root,
                    )
                )
    document = {"schema_version": "1.1", "count": len(pairs), "results": pairs}
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(json.dumps(document, indent=2, ensure_ascii=False), encoding="utf-8")
    report_lines = [
        "# Patch-label static patch analysis",
        "",
        "Labels are conservative: `confirmed` means the stated evidence was found; `not_confirmed` means the criterion was not found; `inconclusive` means the available CFG/path data cannot prove the criterion.",
        "",
        "| Example | Root cause not fixed | Boundary incomplete | Overrepair |",
        "| --- | --- | --- | --- |",
    ]
    for result in pairs:
        tests = result["tests"]
        report_lines.append(
            f"| {result['example']} | "
            f"{_analysis_report_cell('root_cause_not_fixed', tests['root_cause_not_fixed'])} | "
            f"{_analysis_report_cell('boundary_incomplete', tests['boundary_incomplete'])} | "
            f"{_analysis_report_cell('overrepair', tests['overrepair'])} |"
        )
    report_lines.extend(
        [
            "",
            "The table shows each early-stop decision and its compact witness. Complete predicates, path constraints, SMT-LIB formulas, models, and rollback attempts are retained in the adjacent JSON file.",
            "",
        ]
    )
    output_file.with_suffix(".md").write_text("\n".join(report_lines), encoding="utf-8")
    return document

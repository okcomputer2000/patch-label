import json
import shutil
from pathlib import Path

import pytest
import z3

from patch_label.analyzer import (
    _analysis_report_cell,
    _boundary_constraint_quality,
    _compare_symbolic_outputs,
    _constraint_quality,
    _extract_symbolic_outputs,
    _outside_signature,
    _path_constraint,
    _path_is_sat,
    _path_touches_unit,
    analyze_pair,
    analyze_results,
    load_patch_units,
)
from patch_label.experiment import _failure_report_digest
from patch_label.java_helper import build_helper
from patch_label.process import run_command


def _document(label: str, *, changed: bool = False) -> dict:
    method = "sample.Foo#run()V"
    nodes = [
        {"id": f"{method}:ENTRY", "method_id": method, "class_name": "sample.Foo", "virtual": True, "start_line": -1, "end_line": -1},
        {"id": f"{method}:B0", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 10, "end_line": 10},
        {"id": f"{method}:EXIT", "method_id": method, "class_name": "sample.Foo", "virtual": True, "start_line": -1, "end_line": -1},
    ]
    path = {"id": "path:one", "method_id": method, "nodes": [node["id"] for node in nodes], "kind": "bounded-entry-exit"}
    return {
        "graph": {
            "nodes": nodes,
            "edges": [
                {"source": nodes[0]["id"], "target": nodes[1]["id"]},
                {"source": nodes[1]["id"], "target": nodes[2]["id"]},
            ],
        },
        "path_set": [path],
        "labels": [{"path_id": path["id"], "label": label}],
    }


def test_analyze_pair_confirms_same_false_path_and_keeps_evidence(tmp_path: Path) -> None:
    patch = tmp_path / "thinkrepair.patch"
    patch.write_text(
        "--- original/Foo.java\n+++ repaired/Foo.java\n@@ -10,1 +10,1 @@\n-old();\n+new();\n",
        encoding="utf-8",
    )
    buggy = tmp_path / "buggy.json"
    patched = tmp_path / "patched.json"
    buggy.write_text(json.dumps(_document("false")), encoding="utf-8")
    patched.write_text(json.dumps(_document("false")), encoding="utf-8")
    result = analyze_pair("Foo-1", patch, buggy, patched)
    test = result["tests"]["root_cause_not_fixed"]
    assert test["label"] is True
    assert test["status"] == "confirmed"
    assert test["stopped_after"] == "same_false_path"
    assert test["evidence"]["sat"]["sat"] is True


def test_analyze_results_keeps_candidate_patches_for_the_same_bug_separate(tmp_path: Path) -> None:
    dataset_dir = tmp_path / "dataset"
    results_dir = tmp_path / "results"
    examples = {
        "ARJA_Foo-1_P0001": (Path("ARJA_Foo-1_P0001/candidate.patch"), "false"),
        "ARJA_Foo-1_P0002": (Path("ARJA_Foo-1_P0002/candidate.txt"), "true"),
        "Foo-1": (Path("D4JV1.2/Foo-1/thinkrepair.patch"), "false"),
    }
    for key, (relative_patch, patched_label) in examples.items():
        patch = dataset_dir / relative_patch
        patch.parent.mkdir(parents=True)
        patch.write_text(
            "--- a/sample/Foo.java\n+++ b/sample/Foo.java\n@@ -10,1 +10,1 @@\n-old();\n+new();\n",
            encoding="utf-8",
        )
        for phase, label in (("buggy", "false"), ("patched", patched_label)):
            phase_dir = results_dir / "D4JV1.2" / key / phase / "runs" / "fake-fingerprint"
            phase_dir.mkdir(parents=True)
            (phase_dir / "experiment.json").write_text(json.dumps(_document(label)), encoding="utf-8")

    report = analyze_results(results_dir, dataset_dir, results_dir / "analysis.json")

    assert report["count"] == 3
    result_by_key = {record["example"]: record for record in report["results"]}
    assert set(result_by_key) == set(examples)
    for key, (relative_patch, patched_label) in examples.items():
        result = result_by_key[key]
        assert Path(result["patch_file"]) == dataset_dir / relative_patch
        assert result["tests"]["root_cause_not_fixed"]["label"] is (patched_label == "false")


def test_patch_unit_uses_applied_source_coordinates_for_both_versions(
    tmp_path: Path,
) -> None:
    patch = tmp_path / "thinkrepair.patch"
    patch.write_text(
        "--- original/Foo.java\n+++ repaired/Foo.java\n"
        "@@ -5,2 +5,2 @@\n-old();\n+new();\n context();\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "patch-application.json"
    manifest.write_text(
        json.dumps({"hunks": [{"hunk": 1, "line": 200, "source_file": "Foo.java"}]}),
        encoding="utf-8",
    )
    unit = load_patch_units(patch, manifest)[0]
    assert unit.old_changed_ranges == ((200, 200),)
    assert unit.new_changed_ranges == ((200, 200),)


def test_analyze_pair_reports_inconclusive_multi_unit_overrepair(tmp_path: Path) -> None:
    patch = tmp_path / "thinkrepair.patch"
    patch.write_text(
        "--- original/Foo.java\n+++ repaired/Foo.java\n"
        "@@ -10,1 +10,1 @@\n-old();\n+new();\n"
        "@@ -10,1 +10,1 @@\n-old2();\n+new2();\n",
        encoding="utf-8",
    )
    buggy = tmp_path / "buggy.json"
    patched = tmp_path / "patched.json"
    buggy.write_text(json.dumps(_document("false")), encoding="utf-8")
    patched.write_text(json.dumps(_document("true")), encoding="utf-8")
    result = analyze_pair("Foo-1", patch, buggy, patched)
    test = result["tests"]["overrepair"]
    assert test["status"] == "inconclusive"
    assert test["stopped_after"] == "all_patch_units_checked"


def test_path_sat_uses_abstract_branch_polarity() -> None:
    method = "sample.Foo#run()V"
    entry, branch, taken, exit_node = [f"{method}:{name}" for name in ("ENTRY", "B0", "B1", "EXIT")]
    document = {
        "graph": {
            "nodes": [
                {"id": entry, "method_id": method, "virtual": True, "start_line": -1, "end_line": -1},
                {"id": branch, "method_id": method, "virtual": False, "start_line": 10, "end_line": 10},
                {"id": taken, "method_id": method, "virtual": False, "start_line": 11, "end_line": 11},
                {"id": exit_node, "method_id": method, "virtual": True, "start_line": -1, "end_line": -1},
            ],
            "edges": [
                {"source": entry, "target": branch, "kind": "entry"},
                {"source": branch, "target": taken, "kind": "jump"},
                {"source": branch, "target": exit_node, "kind": "fallthrough"},
                {"source": taken, "target": exit_node, "kind": "exit"},
            ],
        }
    }
    result = _path_is_sat(document, {"id": "path:branch", "nodes": [entry, branch, taken, exit_node]})
    assert result["sat"] is True
    assert result["solver"] == "z3-abstract-branches"
    assert result["edge_constraints"][1]["polarity"] == "true"


def test_source_condition_enrichment_models_integer_comparison(tmp_path: Path) -> None:
    source_root = tmp_path / "src" / "sample"
    source_root.mkdir(parents=True)
    source_file = source_root / "Foo.java"
    source_file.write_text("if (a < 5) {\n}\n", encoding="utf-8")
    method = "sample.Foo#run()V"
    entry, branch, taken, exit_node = [f"{method}:{name}" for name in ("ENTRY", "B0", "B1", "EXIT")]
    document = {
        "metadata": {"dir.src.classes": "src", "cp.test": str(tmp_path / "build")},
        "graph": {
            "nodes": [
                {"id": entry, "method_id": method, "class_name": "sample.Foo", "virtual": True, "start_line": -1, "end_line": -1},
                {"id": branch, "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 1, "end_line": 1},
                {"id": taken, "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 2, "end_line": 2},
                {"id": exit_node, "method_id": method, "class_name": "sample.Foo", "virtual": True, "start_line": -1, "end_line": -1},
            ],
            "edges": [
                {"source": entry, "target": branch, "kind": "entry"},
                {"source": branch, "target": taken, "kind": "jump"},
                {"source": branch, "target": exit_node, "kind": "fallthrough"},
                {"source": taken, "target": exit_node, "kind": "exit"},
            ],
        },
    }
    variables = {}
    formula, evidence = _path_constraint(
        document,
        {"nodes": [entry, branch, taken, exit_node]},
        source_root.parent,
        {},
        variables,
    )
    assert "5" in str(formula)
    assert "a:int@0" in variables
    assert evidence[1]["constraint_type"] == "source_expression"
    assert evidence[1]["predicate"] == "(a < 5)"
    json.dumps(evidence)


def test_source_condition_models_boolean_composition(tmp_path: Path) -> None:
    source_root = tmp_path / "src" / "sample"
    source_root.mkdir(parents=True)
    (source_root / "Foo.java").write_text(
        "if (enabled && amount < 5) {\n}\n", encoding="utf-8"
    )
    method = "sample.Foo#run()V"
    entry, branch, taken, exit_node = [
        f"{method}:{name}" for name in ("ENTRY", "B0", "B1", "EXIT")
    ]
    document = {
        "graph": {
            "nodes": [
                {"id": entry, "method_id": method, "class_name": "sample.Foo", "virtual": True, "start_line": -1, "end_line": -1},
                {"id": branch, "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 1, "end_line": 1},
                {"id": taken, "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 2, "end_line": 2},
                {"id": exit_node, "method_id": method, "class_name": "sample.Foo", "virtual": True, "start_line": -1, "end_line": -1},
            ],
            "edges": [
                {"source": entry, "target": branch, "kind": "entry"},
                {"source": branch, "target": taken, "kind": "jump"},
                {"source": branch, "target": exit_node, "kind": "fallthrough"},
                {"source": taken, "target": exit_node, "kind": "exit"},
            ],
        }
    }
    variables = {}
    formula, evidence = _path_constraint(
        document,
        {"nodes": [entry, branch, taken, exit_node]},
        source_root.parent,
        {},
        variables,
    )
    assert "enabled:bool@0" in variables
    assert "amount:int@0" in variables
    assert "And" in str(formula)
    assert evidence[1]["precision"] == "exact_subset"


def _analyze_boundary_case(
    tmp_path: Path,
    *,
    old_condition: str,
    new_condition: str,
    old_label: str,
    new_label: str,
    old_test_id: str | None,
    new_test_id: str | None,
    branch_kind: str = "jump",
    old_extra_labels: tuple[tuple[str, str | None], ...] = (),
    new_extra_labels: tuple[tuple[str, str | None], ...] = (),
) -> dict:
    patch = tmp_path / "thinkrepair.patch"
    patch.write_text(
        "--- original/Foo.java\n+++ repaired/Foo.java\n"
        f"@@ -1,1 +1,1 @@\n-if ({old_condition}) {{\n+if ({new_condition}) {{\n",
        encoding="utf-8",
    )
    buggy_root = tmp_path / "buggy-src"
    patched_root = tmp_path / "patched-src"
    for root, condition in (
        (buggy_root, old_condition),
        (patched_root, new_condition),
    ):
        source = root / "sample" / "Foo.java"
        source.parent.mkdir(parents=True)
        source.write_text(f"if ({condition}) {{\n}}\n", encoding="utf-8")

    method = "sample.Foo#run()V"
    entry, branch, taken, exit_node = [
        f"{method}:{name}" for name in ("ENTRY", "B0", "B1", "EXIT")
    ]
    nodes = [
        {"id": entry, "method_id": method, "class_name": "sample.Foo", "virtual": True, "start_line": -1, "end_line": -1},
        {"id": branch, "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 1, "end_line": 1},
        {"id": taken, "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 2, "end_line": 2},
        {"id": exit_node, "method_id": method, "class_name": "sample.Foo", "virtual": True, "start_line": -1, "end_line": -1},
    ]
    path_nodes = (
        [entry, branch, taken, exit_node]
        if branch_kind == "jump"
        else [entry, branch, exit_node]
    )
    path = {"id": "path:branch", "method_id": method, "nodes": path_nodes}
    graph = {
        "nodes": nodes,
        "edges": [
            {"source": entry, "target": branch, "kind": "entry"},
            {"source": branch, "target": taken, "kind": "jump"},
            {"source": branch, "target": exit_node, "kind": "fallthrough"},
            {"source": taken, "target": exit_node, "kind": "exit"},
        ],
    }
    buggy_doc = {
        "graph": graph,
        "path_set": [path],
        "labels": [
            {"path_id": path["id"], "label": old_label, "test_id": old_test_id},
            *(
                {"path_id": path["id"], "label": label, "test_id": test_id}
                for label, test_id in old_extra_labels
            ),
        ],
    }
    patched_doc = {
        "graph": graph,
        "path_set": [path],
        "labels": [
            {"path_id": path["id"], "label": new_label, "test_id": new_test_id},
            *(
                {"path_id": path["id"], "label": label, "test_id": test_id}
                for label, test_id in new_extra_labels
            ),
        ],
    }
    buggy = tmp_path / "buggy.json"
    patched = tmp_path / "patched.json"
    buggy.write_text(json.dumps(buggy_doc), encoding="utf-8")
    patched.write_text(json.dumps(patched_doc), encoding="utf-8")

    return analyze_pair(
        "Foo-1",
        patch,
        buggy,
        patched,
        buggy_source_root=buggy_root,
        patched_source_root=patched_root,
    )


def test_boundary_label_uses_exact_source_constraints(tmp_path: Path) -> None:
    result = _analyze_boundary_case(
        tmp_path,
        old_condition="a < 5",
        new_condition="a <= 5",
        old_label="false",
        new_label="false",
        old_test_id="sample.FooTest::boundary",
        new_test_id="sample.FooTest::boundary",
    )
    boundary = result["tests"]["boundary_incomplete"]
    assert boundary["status"] == "confirmed"
    assert boundary["stopped_after"] == "v2_failing_test_remains_in_changed_boundary"
    assert boundary["evidence"]["shared_failing_tests"] == [
        "sample.FooTest::boundary"
    ]
    assert boundary["evidence"]["boundary"]["solver"]["sat"] is True
    assert boundary["evidence"]["boundary"]["solver"]["model"]["a:int@0"] == 5


def test_boundary_change_without_patched_failure_confirms_changed_boundary(
    tmp_path: Path,
) -> None:
    result = _analyze_boundary_case(
        tmp_path,
        old_condition="dataset != null",
        new_condition="dataset == null",
        old_label="false",
        new_label="untested",
        old_test_id="sample.FooTest::bug",
        new_test_id=None,
        branch_kind="fallthrough",
    )
    boundary = result["tests"]["boundary_incomplete"]
    assert boundary["label"] is True
    assert boundary["status"] == "confirmed"
    assert boundary["stopped_after"] == "changed_boundary_satisfiable"
    assert boundary["evidence"]["shared_failing_tests"] == []
    assert boundary["evidence"]["boundary"]["solver"]["sat"] is True
    cell = _analysis_report_cell("boundary_incomplete", boundary)
    assert "boundary changed:" in cell
    assert "tests []" not in cell


def test_boundary_confirms_passing_test_regression(tmp_path: Path) -> None:
    result = _analyze_boundary_case(
        tmp_path,
        old_condition="a < 5",
        new_condition="a <= 5",
        old_label="false",
        new_label="false",
        old_test_id="sample.FooTest::originalBug",
        new_test_id="sample.FooTest::regression",
        old_extra_labels=(("true", "sample.FooTest::regression"),),
    )
    boundary = result["tests"]["boundary_incomplete"]
    assert boundary["label"] is True
    assert boundary["status"] == "confirmed"
    assert boundary["stopped_after"] == "v1_passing_test_regressed_in_changed_boundary"
    assert boundary["evidence"]["shared_regression_tests"] == [
        "sample.FooTest::regression"
    ]


def test_overrepair_confirms_symbolically_equivalent_rollback(tmp_path: Path) -> None:
    patch = tmp_path / "thinkrepair.patch"
    patch.write_text(
        "--- original/Foo.java\n+++ repaired/Foo.java\n"
        "@@ -10,1 +10,1 @@\n-return a + 0;\n+return a;\n"
        "@@ -10,1 +10,1 @@\n-old2();\n+new2();\n",
        encoding="utf-8",
    )
    buggy = tmp_path / "buggy.json"
    patched = tmp_path / "patched.json"
    buggy.write_text(json.dumps(_document("false")), encoding="utf-8")
    patched.write_text(json.dumps(_document("true")), encoding="utf-8")
    result = analyze_pair("Foo-1", patch, buggy, patched)
    overrepair = result["tests"]["overrepair"]
    assert overrepair["status"] == "confirmed"
    assert overrepair["stopped_after"] == "reachable_rollback_with_equivalent_output"
    assert overrepair["evidence"]["confirmed_patch_unit"] == 1


def test_overrepair_stops_when_a_unit_misses_all_original_false_paths(tmp_path: Path) -> None:
    patch = tmp_path / "thinkrepair.patch"
    patch.write_text(
        "--- original/Foo.java\n+++ repaired/Foo.java\n"
        "@@ -10,1 +10,1 @@\n-old();\n+new();\n"
        "@@ -20,1 +20,1 @@\n-old2();\n+new2();\n",
        encoding="utf-8",
    )
    buggy = tmp_path / "buggy.json"
    patched = tmp_path / "patched.json"
    buggy.write_text(json.dumps(_document("false")), encoding="utf-8")
    patched.write_text(json.dumps(_document("true")), encoding="utf-8")
    result = analyze_pair("Foo-1", patch, buggy, patched)
    test = result["tests"]["overrepair"]
    assert test["status"] == "confirmed"
    assert test["stopped_after"] == "patch_unit_not_on_false_path"
    assert test["evidence"]["unused_patch_units"] == [2]


def test_real_javac_cfg_branch_polarity_for_all_control_structures(tmp_path: Path) -> None:
    if shutil.which("javac") is None or shutil.which("java") is None:
        pytest.skip("javac/java not available in PATH")
    repo_root = Path.cwd()
    helper = build_helper(repo_root, repo_root / ".patch-label")
    src_root = tmp_path / "src"
    java_file = src_root / "demo" / "Branches.java"
    java_file.parent.mkdir(parents=True)
    java_file.write_text(
        """package demo;
public class Branches {
    public int simpleIf(int x) {
        int r = 0;
        if (x > 0) {
            r = 1;
        }
        return r;
    }
    public int ifElse(int x) {
        if (x > 0) {
            return 1;
        } else {
            return -1;
        }
    }
    public int whileLoop(int x) {
        int s = 0;
        while (x > 0) {
            s += x;
            x--;
        }
        return s;
    }
    public int forLoop(int n) {
        int s = 0;
        for (int i = 0; i < n; i++) {
            s += i;
        }
        return s;
    }
    public int doWhileLoop(int x) {
        int s = 0;
        do {
            s += x;
            x++;
        } while (x < 10);
        return s;
    }
}
""",
        encoding="utf-8",
    )
    classes = tmp_path / "classes"
    classes.mkdir()
    run_command(["javac", "--release", "8", "-g", "-d", str(classes), str(java_file)], cwd=repo_root)
    includes = tmp_path / "includes.txt"
    includes.write_text("demo.Branches\n", encoding="utf-8")
    graph_file = tmp_path / "graph.json"
    run_command(
        ["java", "-cp", str(helper), "patchlabel.cfg.GraphCli", str(graph_file), str(includes), str(classes)],
        cwd=repo_root,
    )
    graph = json.loads(graph_file.read_text(encoding="utf-8"))
    document = {"graph": graph}
    nodes = {node["id"]: node for node in graph["nodes"]}

    def branch_edges(method_name: str) -> list[tuple[dict, dict, str]]:
        out_by_src: dict[str, list[dict]] = {}
        for edge in graph["edges"]:
            if nodes[edge["source"]]["method_name"] == method_name:
                out_by_src.setdefault(edge["source"], []).append(edge)
        results = []
        for src, outs in out_by_src.items():
            if len(outs) >= 2 and {e["kind"] for e in outs} >= {"jump", "fallthrough"}:
                for edge in outs:
                    _, ev = _path_constraint(document, {"nodes": [src, edge["target"]]}, src_root, {}, {})
                    results.append((nodes[edge["target"]], edge, ev[0]["polarity"]))
        return results

    # simpleIf: line 6 is inside if body (true), line 8 is after if (false)
    simple = {target["start_line"]: pol for target, _, pol in branch_edges("simpleIf")}
    assert simple[6] == "true"
    assert simple[8] == "false"

    # ifElse: line 12 is consequence (true), line 14 is else (false)
    ifelse = {target["start_line"]: pol for target, _, pol in branch_edges("ifElse")}
    assert ifelse[12] == "true"
    assert ifelse[14] == "false"

    # whileLoop: line 20 is loop body (true), line 23 is after loop (false)
    wloop = {target["start_line"]: pol for target, _, pol in branch_edges("whileLoop")}
    assert wloop[20] == "true"
    assert wloop[23] == "false"

    # forLoop: B2 covers body line 28 (true), line 30 is after loop (false)
    floop = {(target["start_line"], target["end_line"]): pol for target, _, pol in branch_edges("forLoop")}
    assert any(end == 28 and pol == "true" for (_, end), pol in floop.items())
    assert any(start == 30 and pol == "false" for (start, _), pol in floop.items())

    # doWhileLoop: back-edge jump into body (line 35) is true; fallthrough to line 38 is false
    dloop = {edge["kind"]: pol for _, edge, pol in branch_edges("doWhileLoop")}
    assert dloop["jump"] == "true"
    assert dloop["fallthrough"] == "false"


def test_loop_revisit_across_distinct_blocks_uses_incrementing_occurrences(tmp_path: Path) -> None:
    src_root = tmp_path / "src"
    java_file = src_root / "sample" / "Loop.java"
    java_file.parent.mkdir(parents=True)
    java_file.write_text(
        "class Loop {\n  void run(int x) {\n    while (x > 0) {\n      x--;\n    }\n    int y = x;\n  }\n}\n",
        encoding="utf-8",
    )
    method = "sample.Loop#run(I)V"
    entry, h1, body, h2, after, exit_node = [
        f"{method}:{n}" for n in ("ENTRY", "B1", "B2", "B3", "B4", "EXIT")
    ]
    document = {
        "graph": {
            "nodes": [
                {"id": entry, "method_id": method, "class_name": "sample.Loop", "virtual": True, "start_line": -1, "end_line": -1},
                {"id": h1, "method_id": method, "class_name": "sample.Loop", "virtual": False, "start_line": 3, "end_line": 3},
                {"id": body, "method_id": method, "class_name": "sample.Loop", "virtual": False, "start_line": 4, "end_line": 4},
                {"id": h2, "method_id": method, "class_name": "sample.Loop", "virtual": False, "start_line": 3, "end_line": 3},
                {"id": after, "method_id": method, "class_name": "sample.Loop", "virtual": False, "start_line": 6, "end_line": 6},
                {"id": exit_node, "method_id": method, "class_name": "sample.Loop", "virtual": True, "start_line": -1, "end_line": -1},
            ],
            "edges": [
                {"source": entry, "target": h1, "kind": "entry"},
                {"source": h1, "target": body, "kind": "fallthrough"},
                {"source": h1, "target": after, "kind": "jump"},
                {"source": body, "target": h2, "kind": "jump"},
                {"source": h2, "target": body, "kind": "fallthrough"},
                {"source": h2, "target": after, "kind": "jump"},
                {"source": after, "target": exit_node, "kind": "exit"},
            ],
        },
        "_analysis_source_root": str(src_root),
    }
    sat = _path_is_sat(document, {"id": "p", "nodes": [entry, h1, body, h2, after, exit_node]})
    assert sat["sat"] is True
    assert "x:int@0" in sat["model"]
    assert "x:int@1" in sat["model"]
    assert sat["model"]["x:int@0"] > 0
    assert sat["model"]["x:int@1"] <= 0


def _solve_condition(tmp_path: Path, expr: str) -> tuple[z3.CheckSatResult, list[dict], dict]:
    src_root = tmp_path / "src"
    java_file = src_root / "sample" / "Expr.java"
    java_file.parent.mkdir(parents=True, exist_ok=True)
    java_file.write_text(f"class Expr {{\n  void f() {{\n    if ({expr}) {{\n      int ok = 1;\n    }}\n    int after = 0;\n  }}\n}}\n", encoding="utf-8")
    method = "sample.Expr#f()V"
    entry, branch, body, after, exit_node = [
        f"{method}:{n}" for n in ("ENTRY", "B0", "B1", "B2", "EXIT")
    ]
    doc = {
        "graph": {
            "nodes": [
                {"id": entry, "method_id": method, "class_name": "sample.Expr", "virtual": True, "start_line": -1, "end_line": -1},
                {"id": branch, "method_id": method, "class_name": "sample.Expr", "virtual": False, "start_line": 3, "end_line": 3},
                {"id": body, "method_id": method, "class_name": "sample.Expr", "virtual": False, "start_line": 4, "end_line": 4},
                {"id": after, "method_id": method, "class_name": "sample.Expr", "virtual": False, "start_line": 6, "end_line": 6},
                {"id": exit_node, "method_id": method, "class_name": "sample.Expr", "virtual": True, "start_line": -1, "end_line": -1},
            ],
            "edges": [
                {"source": entry, "target": branch, "kind": "entry"},
                {"source": branch, "target": body, "kind": "fallthrough"},
                {"source": branch, "target": after, "kind": "jump"},
                {"source": body, "target": after, "kind": "fallthrough"},
                {"source": after, "target": exit_node, "kind": "exit"},
            ],
        }
    }
    atoms: dict = {}
    variables: dict = {}
    axioms: list = []
    formula, evidence = _path_constraint(
        doc, {"nodes": [entry, branch, body, after, exit_node]}, src_root, atoms, variables, axioms=axioms
    )
    solver = z3.Solver()
    solver.add(*axioms, formula)
    return solver.check(), evidence, variables


def test_grammar_char_float_string_null_ternary_bitwise_array_cast_instanceof(tmp_path: Path) -> None:
    # Character literals + escapes
    status, ev, _ = _solve_condition(tmp_path / "c1", "ch == '0' && ch == '\\u0030' && '\\n' == 10 && '\\0' == 0")
    assert status == z3.sat
    assert ev[1]["unsupported_expressions"] == []

    # Decimal/hex float literals + int/real promotion without sort mismatch
    status, ev, _ = _solve_condition(tmp_path / "c2", "x > 0.0 && x < 1.5f && n == 1 && n < x && 0x1.0p1 == 2.0")
    assert status == z3.sat
    assert ev[1]["unsupported_expressions"] == []

    # String literal + null safety
    status, ev, _ = _solve_condition(tmp_path / "c3", 'str == null && "true".equals(str)')
    assert status == z3.unsat
    assert ev[1]["unsupported_expressions"] == []

    status, ev, _ = _solve_condition(tmp_path / "c4", 'str != null && "true".equals(str) && str.startsWith("tr")')
    assert status == z3.sat
    assert ev[1]["unsupported_expressions"] == []

    # Ternary + unary ~ / +
    status, ev, _ = _solve_condition(tmp_path / "c5", "(a > 0 ? a : -a) == 5 && ~b == -1 && +b == 0")
    assert status == z3.sat
    assert ev[1]["unsupported_expressions"] == []

    # Bitwise & / << / >> / % and boolean & / | / ^
    status, ev, _ = _solve_condition(tmp_path / "c6", "(u & 1) == 1 && (u % 2) == 1 && (r << 3) == 16 && (r >> 1) == 1 && (flagA ^ flagB)")
    assert status == z3.sat
    assert ev[1]["unsupported_expressions"] == []

    # Array access congruence without unsupported flag
    status, ev, _ = _solve_condition(tmp_path / "c7", "start == end - 1 && buf[start] != buf[end - 1]")
    assert status == z3.unsat
    assert ev[1]["unsupported_expressions"] == []

    # Cast expression extracts value, not type
    status, ev, _ = _solve_condition(tmp_path / "c8", "(long) x == x && x == 2.5")
    assert status == z3.unsat
    assert ev[1]["unsupported_expressions"] == []

    # instanceof_expression guarantees null -> false
    status, ev, _ = _solve_condition(tmp_path / "c9", "v == null && (v instanceof Comparable<?>)")
    assert status == z3.unsat


def test_stdlib_math_character_string_collection_exact_semantics(tmp_path: Path) -> None:
    # Math / FastMath / StrictMath abs, min, max + unboxing
    status, ev, _ = _solve_condition(tmp_path / "s1", "Math.abs(x) < 0")
    assert status == z3.unsat
    assert ev[1]["unsupported_expressions"] == []

    status, ev, _ = _solve_condition(tmp_path / "s2", "FastMath.abs(x - mean) <= 0.5 && num.intValue() == Math.max(1, 2)")
    assert status == z3.sat
    assert ev[1]["unsupported_expressions"] == []

    # Character.is*
    status, ev, _ = _solve_condition(tmp_path / "s3", "Character.isDigit('7') && Character.isLetter('Z') && Character.isJavaIdentifierStart('$') && Character.isWhitespace('\\t')")
    assert status == z3.sat
    assert ev[1]["unsupported_expressions"] == []

    status, ev, _ = _solve_condition(tmp_path / "s4", "Character.isDigit('a')")
    assert status == z3.unsat

    # length() / size() non-negativity and isEmpty() equivalence in both orders
    status, ev, _ = _solve_condition(tmp_path / "s5", "values.size() < 0")
    assert status == z3.unsat
    status, ev, _ = _solve_condition(tmp_path / "s6", "(values.size() == 0) != values.isEmpty()")
    assert status == z3.unsat
    status, ev, _ = _solve_condition(tmp_path / "s7", "values.isEmpty() != (values.size() == 0)")
    assert status == z3.unsat
    status, ev, _ = _solve_condition(tmp_path / "s8", "msg.isEmpty() != (msg.length() == 0)")
    assert status == z3.unsat

    # StringUtils.isEmpty
    status, ev, _ = _solve_condition(tmp_path / "s9", "s == null && !StringUtils.isEmpty(s)")
    assert status == z3.unsat

    # startsWith / endsWith / contains / indexOf / charAt / equalsIgnoreCase
    status, ev, _ = _solve_condition(tmp_path / "s10", 'str.startsWith("0x") && str.startsWith("-0x")')
    assert status == z3.unsat
    status, ev, _ = _solve_condition(tmp_path / "s11", 'str.startsWith("0x") && str.charAt(0) != \'0\'')
    assert status == z3.unsat
    status, ev, _ = _solve_condition(tmp_path / "s12", 'str.equalsIgnoreCase("TrUe") && str.length() != 4')
    assert status == z3.unsat
    status, ev, _ = _solve_condition(tmp_path / "s13", 'str.indexOf(\':\') == 1 && str.endsWith("z") && str.contains(":")')
    assert status == z3.sat
    assert ev[1]["unsupported_expressions"] == []


def test_abstracted_business_method_allowed_by_quality_gates(tmp_path: Path) -> None:
    result = _analyze_boundary_case(
        tmp_path,
        old_condition="shouldVisit(node)",
        new_condition="shouldVisit(node) && isSubtype(that)",
        old_label="false",
        new_label="true",
        old_test_id="sample.FooTest::bug",
        new_test_id="sample.FooTest::bug",
    )
    boundary = result["tests"]["boundary_incomplete"]
    assert boundary["label"] is True
    assert boundary["status"] == "confirmed"
    quality = boundary["evidence"]["boundary"]["changed_constraint_quality"]
    assert quality["sufficient_for_confirmation"] is True
    assert quality["has_abstracted_fallback"] is True
    path_quality = _constraint_quality(boundary["evidence"]["boundary"]["new_constraints"])
    assert path_quality["sufficient_for_confirmation"] is True
    assert path_quality["has_abstracted_fallback"] is True


def test_pure_addition_hunk_anchors_buggy_path_and_multi_hunk_manifest_offsets(tmp_path: Path) -> None:
    patch = tmp_path / "pure_add.patch"
    patch.write_text(
        "--- original/Foo.java\n+++ repaired/Foo.java\n"
        "@@ -10,3 +10,6 @@\n"
        " int a = 1;\n"
        "+if (a < 0) {\n"
        "+    return 0;\n"
        "+}\n"
        " int b = 2;\n"
        " return a + b;\n"
        "@@ -20,2 +23,3 @@\n"
        "-oldCall();\n"
        "+newCall();\n"
        "+extraCall();\n"
        " done();\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "patch-application.json"
    manifest.write_text(
        json.dumps(
            {
                "hunks": [
                    {"hunk": 1, "line": 100, "source_file": "sample/Foo.java"},
                    {"hunk": 2, "line": 113, "source_file": "sample/Foo.java"},
                ]
            }
        ),
        encoding="utf-8",
    )
    units = load_patch_units(patch, manifest)
    assert units[0].old_changed_ranges == ((100, 101),)
    assert units[0].old_actual_changed_ranges == ()
    assert units[0].new_changed_ranges == ((101, 103),)
    # Hunk 2 manifest line is 113 in patched file; subtracting hunk 1 delta (+3) gives buggy line 110
    assert units[1].old_applied_line == 110
    assert units[1].old_changed_ranges == ((110, 110),)
    assert units[1].new_changed_ranges == ((113, 114),)

    method = "sample.Foo#run()I"
    buggy_doc = {
        "graph": {
            "nodes": [
                {"id": f"{method}:B0", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 100, "end_line": 101},
                {"id": f"{method}:B1", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 110, "end_line": 110},
            ],
            "edges": [],
        }
    }
    buggy_path = {"id": "p0", "method_id": method, "nodes": [f"{method}:B0", f"{method}:B1"]}
    assert _path_touches_unit(buggy_doc, buggy_path, units[0], patched=False) is True
    assert _path_touches_unit(buggy_doc, buggy_path, units[1], patched=False) is True


def test_outside_signature_aligns_line_shifts_without_erasing_unchanged_context(tmp_path: Path) -> None:
    patch = tmp_path / "shift.patch"
    patch.write_text(
        "--- original/Foo.java\n+++ repaired/Foo.java\n"
        "@@ -10,4 +10,7 @@\n"
        " int pre = 1;\n"
        "-if (x < 0) {\n"
        "+if (x <= 0) {\n"
        "+    log(x);\n"
        "+    count++;\n"
        "+    return -1;\n"
        " }\n"
        " return x;\n",
        encoding="utf-8",
    )
    units = load_patch_units(patch)
    method = "sample.Foo#run(I)I"
    buggy_doc = {
        "graph": {
            "nodes": [
                {"id": f"{method}:B0", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 10, "end_line": 10},
                {"id": f"{method}:B1", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 11, "end_line": 11},
                {"id": f"{method}:B2", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 13, "end_line": 13},
                {"id": f"{method}:B3", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 20, "end_line": 22},
            ],
            "edges": [],
        }
    }
    patched_doc = {
        "graph": {
            "nodes": [
                {"id": f"{method}:B0", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 10, "end_line": 10},
                {"id": f"{method}:B1", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 11, "end_line": 14},
                {"id": f"{method}:B2", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 16, "end_line": 16},
                {"id": f"{method}:B3", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 23, "end_line": 25},
            ],
            "edges": [],
        }
    }
    buggy_path = {"method_id": method, "nodes": [f"{method}:B0", f"{method}:B1", f"{method}:B2", f"{method}:B3"]}
    patched_path = {"method_id": method, "nodes": [f"{method}:B0", f"{method}:B1", f"{method}:B2", f"{method}:B3"]}
    buggy_sig = _outside_signature(buggy_doc, buggy_path, units, patched=False)
    patched_sig = _outside_signature(patched_doc, patched_path, units, patched=True)
    # Unchanged context lines (10,10) and (13,13) are preserved (NOT erased!) and shifted lines match!
    assert buggy_sig == (method, (10, 10), (13, 13), (20, 22))
    assert patched_sig == buggy_sig


def test_overrepair_symbolic_outputs_use_axioms_and_keep_side_effects_inconclusive() -> None:
    atoms: dict = {}
    variables: dict = {}
    axioms: list = []
    full = _extract_symbolic_outputs(("return list.isEmpty();\n",), atoms, variables, axioms=axioms)
    variant = _extract_symbolic_outputs(("return list.size() == 0;\n",), atoms, variables, axioms=axioms)
    eq = _compare_symbolic_outputs(full, variant, axioms=axioms)
    assert eq["equivalent"] is True

    # Array access + bitwise shift + character literal
    atoms2: dict = {}
    variables2: dict = {}
    axioms2: list = []
    f2 = _extract_symbolic_outputs(("result = (result << 3) + (buf[i] - '0');\n",), atoms2, variables2, axioms=axioms2)
    v2 = _extract_symbolic_outputs(("result = (result * 8) + (buf[i] - 48);\n",), atoms2, variables2, axioms=axioms2)
    eq2 = _compare_symbolic_outputs(f2, v2, axioms=axioms2)
    assert eq2["equivalent"] is True

    # Memory side effect call stays unavailable -> inconclusive
    atoms3: dict = {}
    variables3: dict = {}
    f3 = _extract_symbolic_outputs(("sb.append(x);\n",), atoms3, variables3)
    v3 = _extract_symbolic_outputs(("sb.append(x);\n",), atoms3, variables3)
    eq3 = _compare_symbolic_outputs(f3, v3)
    assert eq3["status"] == "unavailable"
    assert eq3["equivalent"] is None


def test_baseline_noise_non_trigger_failures_filtered_while_trigger_failures_preserved(tmp_path: Path) -> None:
    patch = tmp_path / "p.patch"
    patch.write_text(
        "--- a/sample/Foo.java\n+++ b/sample/Foo.java\n@@ -10,1 +10,1 @@\n-old();\n+new();\n",
        encoding="utf-8",
    )
    buggy_doc = _document("false")
    patched_doc = _document("true")
    buggy_doc["metadata"] = {"tests.trigger": ["sample.FooTest::testRealBug"]}
    patched_doc["metadata"] = {"tests.trigger": ["sample.FooTest::testRealBug"]}
    buggy_doc["labels"] = [
        {"path_id": "path:one", "label": "false", "test_id": "sample.FooTest::testRealBug"},
        {"path_id": "path:one", "label": "false", "test_id": "sample.NoiseTest::testSuiteOrder"},
    ]
    patched_doc["labels"] = [
        {"path_id": "path:one", "label": "true", "test_id": "sample.FooTest::testRealBug"},
        {"path_id": "path:one", "label": "false", "test_id": "sample.NoiseTest::testSuiteOrder"},
    ]
    for doc in (buggy_doc, patched_doc):
        doc["tests"] = [
            {
                "test": {"selector": item["test_id"]},
                "execution_status": "failed",
                "failure_report_sha256": _failure_report_digest(
                    f"--- {item['test_id']}\njava.lang.AssertionError: expected 5\n".encode()
                ),
            }
            for item in doc["labels"] if item["label"] == "false"
        ]
    bf = tmp_path / "buggy.json"
    pf = tmp_path / "patched.json"
    bf.write_text(json.dumps(buggy_doc), encoding="utf-8")
    pf.write_text(json.dumps(patched_doc), encoding="utf-8")

    result = analyze_pair("Foo-1", patch, bf, pf)
    assert result["filtered_baseline_noise_tests"] == ["sample.NoiseTest::testSuiteOrder"]
    assert result["tests"]["root_cause_not_fixed"]["status"] == "not_confirmed"

    # Real trigger test still failing in patched must NOT be filtered out
    patched_doc["labels"][0]["label"] = "false"
    pf.write_text(json.dumps(patched_doc), encoding="utf-8")
    result2 = analyze_pair("Foo-1", patch, bf, pf)
    assert result2["filtered_baseline_noise_tests"] == ["sample.NoiseTest::testSuiteOrder"]
    assert result2["tests"]["root_cause_not_fixed"]["status"] == "confirmed"
    assert result2["tests"]["root_cause_not_fixed"]["stopped_after"] == "same_false_path"


def test_multiline_continuation_fallback_and_clinit_exclusion(tmp_path: Path) -> None:
    patch = tmp_path / "ml.patch"
    patch.write_text(
        "--- a/sample/Foo.java\n+++ b/sample/Foo.java\n"
        "@@ -262,5 +262,5 @@\n"
        " return (a == 1 &&\n"
        "         b == 2 &&\n"
        "-        c == 3 &&\n"
        "+        c == 4 &&\n"
        "         d == 5);\n",
        encoding="utf-8",
    )
    units = load_patch_units(patch)
    # Continuation line 264 has no direct CFG node; enclosing statement node starts at 262
    method = "sample.Foo#run()Z"
    clinit = "sample.Foo#<clinit>()V"
    doc = {
        "graph": {
            "nodes": [
                {"id": f"{clinit}:B0", "method_id": clinit, "class_name": "sample.Foo", "virtual": False, "start_line": 10, "end_line": 400},
                {"id": f"{method}:B0", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 262, "end_line": 262},
            ],
            "edges": [],
        }
    }
    # When only wide <clinit> overlaps 264, direct match picks <clinit>; when real node exists, wide <clinit> is dropped
    doc_real = {
        "graph": {
            "nodes": [
                {"id": f"{clinit}:B0", "method_id": clinit, "class_name": "sample.Foo", "virtual": False, "start_line": 10, "end_line": 400},
                {"id": f"{method}:B0", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 264, "end_line": 264},
            ],
            "edges": [],
        }
    }
    assert _path_touches_unit(doc_real, {"nodes": [f"{clinit}:B0"]}, units[0], patched=False) is False
    assert _path_touches_unit(doc_real, {"nodes": [f"{method}:B0"]}, units[0], patched=False) is True

    # Pure multiline continuation fallback (no node on 264 at all) snaps to preceding node 262 in hunk window
    doc_ml = {
        "graph": {
            "nodes": [
                {"id": f"{method}:B0", "method_id": method, "class_name": "sample.Foo", "virtual": False, "start_line": 262, "end_line": 262},
            ],
            "edges": [],
        }
    }
    assert _path_touches_unit(doc_ml, {"nodes": [f"{method}:B0"]}, units[0], patched=False) is True


def test_overrepair_collapses_brace_paired_single_control_wrapper(tmp_path: Path) -> None:
    patch = tmp_path / "wrap.patch"
    patch.write_text(
        "--- a/sample/Foo.java\n+++ b/sample/Foo.java\n"
        "@@ -10,3 +10,4 @@\n"
        " int x = 1;\n"
        "+if (x > 0) {\n"
        " work(x);\n"
        "@@ -30,2 +31,3 @@\n"
        " }\n"
        "+}\n"
        " return x;\n",
        encoding="utf-8",
    )
    bf = tmp_path / "buggy.json"
    pf = tmp_path / "patched.json"
    bf.write_text(json.dumps(_document("false")), encoding="utf-8")
    pf.write_text(json.dumps(_document("true")), encoding="utf-8")
    result = analyze_pair("Foo-1", patch, bf, pf)
    ov = result["tests"]["overrepair"]
    assert ov["status"] == "not_confirmed"
    assert ov["stopped_after"] == "single_logical_patch_unit"


def test_dollar_prefixed_top_level_class_resolution(tmp_path: Path) -> None:
    from patch_label.analyzer import (
        PatchUnit,
        _node_matches_unit_file,
        _resolve_source_file_for_class,
    )

    java_file = tmp_path / "com" / "google" / "gson" / "internal" / "$Gson$Types.java"
    java_file.parent.mkdir(parents=True)
    java_file.write_text("package com.google.gson.internal; public class $Gson$Types {}\n", encoding="utf-8")

    assert _resolve_source_file_for_class(tmp_path, "com.google.gson.internal.$Gson$Types") == java_file
    assert (
        _resolve_source_file_for_class(
            tmp_path, "com.google.gson.internal.$Gson$Types$ParameterizedTypeImpl"
        )
        == java_file
    )

    unit = PatchUnit(
        index=1,
        header="@@ -1,1 +1,1 @@",
        old_start=1,
        old_count=1,
        new_start=1,
        new_count=1,
        old_lines=[],
        new_lines=[],
        applied_line=1,
        source_file="com/google/gson/internal/$Gson$Types.java",
        old_changed_ranges=((1, 1),),
        new_changed_ranges=((1, 1),),
    )
    assert _node_matches_unit_file({"class_name": "com.google.gson.internal.$Gson$Types"}, unit)
    assert _node_matches_unit_file(
        {"class_name": "com.google.gson.internal.$Gson$Types$ParameterizedTypeImpl"}, unit
    )
    assert not _node_matches_unit_file({"class_name": "com.google.gson.internal.Other"}, unit)


def test_overrepair_ignores_format_and_comment_only_units(tmp_path: Path) -> None:
    from patch_label.analyzer import PatchUnit, _is_format_or_comment_only_unit

    patch = tmp_path / "fmt.patch"
    patch.write_text(
        "--- a/sample/Foo.java\n+++ b/sample/Foo.java\n"
        "@@ -10,3 +10,4 @@\n"
        " int x = 1;\n"
        "+if (x > 0) { x = 2; }\n"
        " return x;\n"
        "@@ -30,4 +31,3 @@\n"
        " // typo occured\n"
        "-// typo occured\n"
        "+// typo occurred\n"
        "-\n"
        " return 0;\n",
        encoding="utf-8",
    )
    bf = tmp_path / "buggy.json"
    pf = tmp_path / "patched.json"
    bf.write_text(json.dumps(_document("false")), encoding="utf-8")
    pf.write_text(json.dumps(_document("true")), encoding="utf-8")
    result = analyze_pair("Foo-2", patch, bf, pf)
    ov = result["tests"]["overrepair"]
    assert ov["status"] == "not_confirmed"
    assert ov["stopped_after"] == "single_semantic_patch_unit"
    assert ov["evidence"]["ignored_format_only_units"] == [2]

    # String literal changes containing whitespace or // must NOT be treated as format-only
    str_unit = PatchUnit(
        index=1,
        header="@@ -1,1 +1,1 @@",
        old_start=1,
        old_count=1,
        new_start=1,
        new_count=1,
        old_lines=['String s = "a // b";\n'],
        new_lines=['String s = "a // c";\n'],
        applied_line=1,
        source_file="sample/Foo.java",
        old_changed_ranges=((1, 1),),
        new_changed_ranges=((1, 1),),
    )
    assert _is_format_or_comment_only_unit(str_unit) is False


@pytest.mark.parametrize("expr", [
    "2147483647 + 1 < 0", "-3 / 2 == -1", "-3 % 2 == -1",
    "(byte) 256 == 0", "Math.abs(-2147483648) < 0", "(int)(-1.5) == -1",
    "3 / -2 == -1", "3 % -2 == 1", "-3 % -2 == -1", "(-2147483648 / -1) == -2147483648",
    "0xffffffff == -1", "0xffffffffL == 4294967295L", "(char)-1 == 65535",
    "(short)65535 == -1", "(byte) 128 == -128", "(int)1e12 == 2147483647",
    "2147483647 + 1L == 2147483648L", "9223372036854775807L + 1L < 0",
    "Math.abs(-9223372036854775808L) < 0", "65536 * 65536 == 0",
    "((int) 1 - 2147483647 - 3) == 2147483647",
])
def test_java_integer_semantics(tmp_path: Path, expr: str) -> None:
    for condition, expected in [(expr, z3.sat), (f"!({expr})", z3.unsat)]:
        status, evidence, _ = _solve_condition(tmp_path, condition)
        assert status == expected
        assert evidence[1]["precision"] == "exact_subset"


def test_new_branch_reachability_needs_exact_conditions(tmp_path: Path, monkeypatch) -> None:
    from patch_label import analyzer

    patch = tmp_path / "p.patch"
    patch.write_text("--- a/Foo.java\n+++ b/Foo.java\n@@ -10 +10 @@\n-old();\n+new();\n")
    units = load_patch_units(patch)
    monkeypatch.setattr(analyzer, "_branch_evidence", lambda *_: {"new_branch": True})
    condition = {"constraint_type": "source_expression", "precision": "abstracted"}
    monkeypatch.setattr(analyzer, "_path_is_sat", lambda *_: {"sat": True, "edge_constraints": [condition]})
    assert analyzer._root_cause_test(_document("false"), _document("true"), units)["status"] == "inconclusive"
    condition["precision"] = "exact_subset"
    assert analyzer._root_cause_test(_document("false"), _document("true"), units)["status"] == "confirmed"


def test_non_trigger_same_test_different_or_missing_report_is_preserved() -> None:
    from patch_label.analyzer import _filter_baseline_noise_false_labels

    def document(report):
        doc = _document("false")
        doc["metadata"] = {"tests.trigger": ["T::original"]}
        doc["labels"][0]["test_id"] = "T::extra"
        doc["tests"] = [{"test": {"selector": "T::extra"}, "execution_status": "failed",
                         "failure_report_sha256": _failure_report_digest(report)}]
        return doc

    for other in (b"--- T::extra\nNullPointerException\n", b"--- T::extra\n", b""):
        old = document(b"--- T::extra\nAssertionError\n")
        new = document(other)
        assert _filter_baseline_noise_false_labels(old, new) == []
        assert old["labels"] and new["labels"]

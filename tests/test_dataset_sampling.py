from pathlib import Path

from patch_label.dataset import discover_examples
from patch_label.patching import apply_context_patch, dataset_patch_classes, parse_unified_patch
from patch_label.sampling import select_paired_tests
from patch_label.cli import build_parser


def test_discovery_distinguishes_patch_candidates_for_same_bug(tmp_path):
    for name in ("ARJA_Chart-1_P0001", "ARJA_Chart-1_P0002", "TBar_Closure-21-P---_P0120"):
        directory = tmp_path / name
        directory.mkdir()
        (directory / (name + ".patch")).write_text("patch")
    examples = discover_examples(tmp_path)
    assert len({example.key for example in examples}) == 3
    assert [(example.project, example.bug_id) for example in examples] == [
        ("Chart", 1), ("Chart", 1), ("Closure", 21)]
    assert all(example.dataset_version == "D4JV1.2" for example in examples)


def test_git_multifile_patch_resolves_identical_context_by_filename(tmp_path):
    patch = tmp_path / "candidate.txt"
    content = []
    sources = []
    for name in ("One", "Two"):
        source = tmp_path / "src" / (name + ".java")
        source.parent.mkdir(exist_ok=True)
        source.write_text("return 1;\n")
        sources.append(source)
        content.append(f"diff --git a/src/{name}.java b/src/{name}.java\n"
                       f"index 000..111 100644\n--- a/src/{name}.java\n+++ b/src/{name}.java\n"
                       "@@ -1 +1 @@\n-return 1;\n+return 2;\n")
    patch.write_text("".join(content) + "\n")
    assert dataset_patch_classes(patch, tmp_path, "src") == ["One", "Two"]
    apply_context_patch(patch, sources)
    assert all(source.read_text() == "return 2;\n" for source in sources)


def baseline(failures=(), complete=True, count=100):
    return {"tests": [{"selector": f"Test::test{i}", "class_name": "Test", "method_name": f"test{i}",
                       "display_name": f"test{i}", "granularity": "method"} for i in range(count)],
            "failing_tests": list(failures), "complete": complete}


def test_union_keeps_new_patched_failure_and_old_buggy_failure_and_samples_once():
    selection = select_paired_tests(baseline(["Test::test0"]), baseline(["Test::test1"]),
                                    fraction=.2, seed=42)
    assert selection["failed_union"] == ["Test::test0", "Test::test1"]
    assert selection["jointly_passing_count"] == 98
    assert len(selection["sampled_passing"]) == 20
    assert len(selection["selected_tests"]) == 22
    assert set(selection["sampled_passing"]).isdisjoint(selection["failed_union"])
    again = select_paired_tests(baseline(["Test::test0"]), baseline(["Test::test1"]), fraction=.2, seed=42)
    assert again == selection


def test_incomplete_baseline_cannot_silently_drop_any_test():
    selection = select_paired_tests(baseline(complete=False), baseline(), fraction=.2, seed=42)
    assert len(selection["selected_tests"]) == 100
    assert len(selection["uncertain_kept"]) == 100


def test_unknown_failure_name_cannot_be_dropped():
    selection = select_paired_tests(baseline(["Missing::test"]), baseline(), fraction=.2, seed=42)
    assert len(selection["selected_tests"]) == 100


def test_differing_discovery_keeps_missing_test_in_shared_set():
    selection = select_paired_tests(baseline(count=9), baseline(count=10), fraction=0, seed=42)
    assert selection["uncertain_kept"] == ["Test::test9"]
    assert [test["selector"] for test in selection["selected_tests"]] == ["Test::test9"]


def test_class_level_and_parameterized_failures_are_kept():
    selection = select_paired_tests(baseline(["Test::test1[0]"]), baseline(), fraction=0, seed=42)
    assert selection["failed_union"] == ["Test::test1"]
    selection = select_paired_tests(baseline(["Test"]), baseline(), fraction=0, seed=42)
    assert len(selection["selected_tests"]) == 100


def test_cli_exposes_reproducible_paired_sampling():
    args = build_parser().parse_args([
        "run", "--passing-test-fraction", "0.2", "--sampling-seed", "42",
        "--baseline-timeout", "7200",
    ])
    assert args.passing_test_fraction == .2
    assert args.sampling_seed == 42
    assert args.baseline_timeout == 7200

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

from .control_flow import assess_control_flow
from .io import read_json, write_json
from .patching import apply_context_patch, class_source_candidates
from .process import CommandError, run_command

SAMPLING_POLICY = "paired-all-failures-shared-passing-sample-v1"


def normalize_selector(value: str) -> str:
    return re.sub(r"\[[^\]]*\]$", "", value.strip())


def select_paired_tests(buggy: dict[str, Any], patched: dict[str, Any], *,
                        fraction: float, seed: int) -> dict[str, Any]:
    if not 0 <= fraction <= 1:
        raise ValueError("Passing fraction must be in [0, 1]")
    by_phase = [{item["selector"]: item for item in baseline["tests"]}
                for baseline in (buggy, patched)]
    universe = by_phase[0] | by_phase[1]
    failed = set()
    uncertain = set()
    for baseline, tests in zip((buggy, patched), by_phase):
        failures = {normalize_selector(value) for value in baseline.get("failing_tests", [])}
        matched = set()
        for selector, test in tests.items():
            if selector in failures or test["class_name"] in failures:
                failed.add(selector)
                matched.add(selector if selector in failures else test["class_name"])
        if not baseline.get("complete") or failures - matched:
            uncertain.update(tests)
        uncertain.update(set(universe) - tests.keys())
    passing = sorted(set(universe) - failed - uncertain)
    # Hash ranking is stable across process order, machines and Python versions.
    ranked = sorted(passing, key=lambda selector: (
        hashlib.sha256(f"{seed}\0{selector}".encode()).hexdigest(), selector
    ))
    sample = set(ranked[:math.ceil(len(passing) * fraction)])
    chosen = failed | uncertain | sample
    return {
        "policy": SAMPLING_POLICY, "passing_fraction": fraction, "seed": seed,
        "population": len(universe), "failed_union": sorted(failed),
        "uncertain_kept": sorted(uncertain), "jointly_passing_count": len(passing),
        "sampled_passing": sorted(sample),
        "selected_tests": [universe[selector] for selector in sorted(chosen)],
        "rounding": "ceil", "sampling_unit": "normalized test method selector",
        "baseline_complete": {"buggy": buggy.get("complete", False),
                              "patched": patched.get("complete", False)},
        "discovery_errors": buggy.get("discovery_errors", []) + patched.get("discovery_errors", []),
        "discovery_skips": buggy.get("discovery_skips", []) + patched.get("discovery_skips", []),
    }


@contextmanager
def _baseline_lock(path: Path):
    # Production runs are Linux; serialize only duplicate baseline calculations.
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _classify(runner, example, checkout, metadata, phase, directory):
    revision = run_command(["git", "-C", str(runner.d4j.root), "rev-parse", "HEAD"],
                           cwd=runner.config.repo_root).stdout.strip()
    identity = {
        "policy": SAMPLING_POLICY, "project": example.project, "bug_id": example.bug_id,
        "version": example.dataset_version, "defects4j_revision": revision,
        "java_home": str(runner.d4j.java_home), "phase": phase,
        "tests_all": metadata["tests.all"], "timeout": runner.config.baseline_timeout,
        "helper_sha256": hashlib.sha256(runner.helper_jar.read_bytes()).hexdigest(),
        "patch_sha256": hashlib.sha256(example.patch_file.read_bytes()).hexdigest() if phase == "patched" else None,
    }
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    cache_root = runner.config.state_dir / "baseline-classification" / key
    with _baseline_lock(cache_root / "lock"):
        cache = cache_root / "baseline.json"
        if cache.is_file():
            baseline = read_json(cache)
            write_json(directory / "baseline.json", baseline)
            return baseline
        tests, errors, skips = runner._discover_tests(checkout, metadata | {"patch_label.test_scope": "all"})
        failing_file = checkout / "failing_tests"
        failing_file.unlink(missing_ok=True)
        try:
            result = runner.d4j.invoke(["test"], cwd=checkout,
                                       timeout=runner.config.baseline_timeout, check=False)
        except CommandError as error:
            result = error.result
        log = result.stdout + "\n" + result.stderr
        (cache_root / "baseline.log").write_text(log, encoding="utf-8")
        failures = [line[4:].strip() for line in failing_file.read_text(errors="replace").splitlines()
                    if line.startswith("--- ")] if failing_file.is_file() else []
        totals = re.findall(r"Failing tests:\s*(\d+)", log)
        complete = (result.return_code == 0 and bool(totals)
                    and int(totals[-1]) == len(failures) and not errors and bool(tests))
        baseline = {
            "identity": identity, "complete": complete,
            "return_code": result.return_code, "failing_tests": failures,
            "tests": [test.to_dict() for test in tests],
            "discovery_errors": errors, "discovery_skips": skips,
            "log": str(cache_root / "baseline.log"),
        }
        write_json(cache, baseline)
        write_json(directory / "baseline.json", baseline)
        return baseline


def build_paired_selection(runner, example, checkout, metadata, output_dir):
    cache_key = (example.dataset_version, example.key, example.patch_file.read_bytes())
    decisions = getattr(runner, "_paired_sampling_cache", {})
    if cache_key in decisions:
        return decisions[cache_key]
    sources = class_source_candidates(checkout, metadata["dir.src.classes"], metadata["classes.modified"])
    originals = {path: path.read_bytes() for path in sources}
    comparison = output_dir / "control-flow-comparison"
    before = {}
    graphs = {}
    baselines = {}
    try:
        for phase in ("buggy", "patched"):
            directory = comparison / phase
            directory.mkdir(parents=True, exist_ok=True)
            if phase == "patched":
                application = apply_context_patch(example.patch_file, sources)
                write_json(comparison / "patch-application.json", application)
            runner._clean_comparison_binaries(checkout, metadata)
            result = runner.d4j.compile(checkout, timeout=runner.config.compile_timeout)
            (directory / "compile.log").write_text(result.output, encoding="utf-8")
            graphs[phase] = runner._build_graph(checkout, metadata, directory)
            before[phase] = {path.relative_to(checkout).as_posix(): path.read_bytes() for path in sources}
            baselines[phase] = _classify(runner, example, checkout, metadata, phase, directory)
    finally:
        for path, value in originals.items():
            path.write_bytes(value)
        runner._clean_comparison_binaries(checkout, metadata)
    selection = select_paired_tests(baselines["buggy"], baselines["patched"],
                                    fraction=runner.config.passing_test_fraction,
                                    seed=runner.config.sampling_seed)
    control_flow = assess_control_flow(before["buggy"], before["patched"], graphs["buggy"], graphs["patched"])
    selection.update({
        "control_flow": control_flow, "status": control_flow["status"],
        "effective_scope": "paired-all-false-and-sampled-true",
        "reason": "teacher_requested_shared_sample_keeps_failures_from_either_phase",
        "baseline_identity": {phase: baselines[phase]["identity"] for phase in baselines},
        "relevant_test_source": "defects4j export -p tests.relevant",
        "relevant_test_classes": metadata.get("tests.relevant", []),
        "scope_override": "paired failure-preserving sampling supersedes relevant restriction",
    })
    decisions[cache_key] = selection
    runner._paired_sampling_cache = decisions
    return selection

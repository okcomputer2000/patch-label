from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .defects4j import Defects4J, split_classpath, split_exported_list
from .control_flow import POLICY_VERSION, assess_control_flow
from .graph import enumerate_static_paths, label_graph
from .io import read_json, read_json_gz, write_json, write_json_gz
from .java_helper import build_bootstrap_support, build_helper, install_runtime_support
from .models import Example, Phase, TestCase, TestResult
from .patching import apply_context_patch, class_source_candidates, dataset_patch_classes
from .process import CommandError, run_command
from .test_discovery import discover_test_cases
from .report import write_human_reports


@dataclass(slots=True)
class ExperimentConfig:
    repo_root: Path
    dataset_dir: Path
    defects4j_dir: Path
    state_dir: Path
    output_dir: Path
    test_scope: Literal["auto", "all", "relevant", "trigger"] = "auto"
    max_tests: int | None = None
    compile_timeout: float = 1800
    test_timeout: float = 600
    discovery_timeout: float = 600
    max_trace_events: int = 5_000_000
    max_loop_visits: int = 2
    max_paths_per_method: int = 1000
    fresh: bool = False
    resume: bool = True
    expected_defects4j_tag: str | None = None
    java_major: int = 11
    passing_test_fraction: float | None = None
    sampling_seed: int = 20261122
    baseline_timeout: float = 3600


class ExperimentError(RuntimeError):
    pass


def _safe_name(value: str) -> str:
    digest = hashlib.sha1(value.encode()).hexdigest()[:12]
    readable = "".join(character if character.isalnum() else "_" for character in value)[:80]
    return f"{readable}-{digest}"


def _write_log(path: Path, stdout: str, stderr: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(stdout + ("\n--- STDERR ---\n" if stderr else "") + stderr, encoding="utf-8")


def _parse_trace_files(trace_dir: Path) -> tuple[list[str], list[dict[str, Any]], int]:
    paths = sorted(trace_dir.glob("trace-*.tsv"))
    traces: list[dict[str, Any]] = []
    dropped_events = 0
    for path in paths:
        events_by_thread: dict[str, list[tuple[int, str]]] = {}
        metadata: dict[str, str] = {}
        content = path.read_text(encoding="utf-8", errors="replace")
        lines = content.splitlines()
        incomplete_tail = 0
        for index, line in enumerate(lines):
            if not line:
                continue
            if line.startswith("# "):
                key, _, value = line[2:].partition("\t")
                metadata[key] = value
                continue
            parts = line.split("\t", 2)
            if len(parts) != 3:
                if index == len(lines) - 1 and not content.endswith(("\n", "\r")):
                    incomplete_tail = 1
                    continue
                raise ExperimentError(f"Malformed trace event in {path}: {line!r}")
            try:
                sequence = int(parts[0])
            except ValueError:
                raise ExperimentError(f"Invalid trace sequence in {path}: {line!r}") from None
            events_by_thread.setdefault(parts[1], []).append((sequence, parts[2]))
        if metadata.get("trace_truncated") not in {"true", "false"}:
            raise ExperimentError(f"Missing trace integrity metadata in {path}")
        try:
            file_dropped = int(metadata["dropped_events"])
        except (KeyError, ValueError):
            raise ExperimentError(f"Invalid dropped event count in {path}") from None
        if file_dropped < 0 or (file_dropped > 0) != (metadata["trace_truncated"] == "true"):
            raise ExperimentError(f"Inconsistent trace integrity metadata in {path}")
        dropped_events += file_dropped + incomplete_tail
        for thread_id, events in sorted(events_by_thread.items()):
            traces.append({
                "file": path.name,
                "thread_id": thread_id,
                "nodes": [node_id for _, node_id in sorted(events)],
            })
    return [path.name for path in paths], traces, dropped_events


class ExperimentRunner:
    def __init__(self, config: ExperimentConfig):
        for name in ("max_tests", "max_trace_events", "max_loop_visits", "max_paths_per_method"):
            value = getattr(config, name)
            if value is not None and value < 1:
                raise ExperimentError(f"{name} must be at least 1")
        for name in ("compile_timeout", "test_timeout", "discovery_timeout", "baseline_timeout"):
            if getattr(config, name) <= 0:
                raise ExperimentError(f"{name} must be positive")
        self.config = config
        if config.passing_test_fraction is not None and not 0 <= config.passing_test_fraction <= 1:
            raise ExperimentError("passing_test_fraction must be between 0 and 1")
        self.d4j = Defects4J(config.defects4j_dir, java_major=config.java_major,
                             state_dir=config.state_dir)
        if config.expected_defects4j_tag is not None:
            actual_tag = run_command(
                ["git", "-C", str(config.defects4j_dir), "describe", "--tags", "--exact-match"],
                cwd=config.repo_root, check=False,
            ).stdout.strip()
            if actual_tag != config.expected_defects4j_tag:
                raise ExperimentError(
                    f"{config.defects4j_dir} must be {config.expected_defects4j_tag}; found {actual_tag or 'untagged revision'}"
                )
        if not self.d4j.initialized:
            raise ExperimentError(
                f"Defects4J is not initialized: {config.defects4j_dir}"
            )
        if self.d4j.java_home is None:
            raise ExperimentError(f"Java {config.java_major} JDK not found for {config.defects4j_dir}")
        self.helper_jar = build_helper(config.repo_root, config.state_dir,
                                       release=7 if config.java_major == 7 else 8)

    def _run_fingerprint(self, example: Example, phase: Phase) -> str:
        digest = hashlib.sha256()
        for root, pattern in ((self.config.repo_root / "src", "*.py"),
                              (self.config.repo_root / "java" / "src", "*.java")):
            for path in sorted(root.rglob(pattern)):
                digest.update(path.relative_to(self.config.repo_root).as_posix().encode("utf-8"))
                digest.update(path.read_bytes())
        for path in (self.config.repo_root / "pyproject.toml", example.patch_file, self.helper_jar):
            digest.update(path.read_bytes())
        dependency_dir = self.config.state_dir / "dependencies"
        if dependency_dir.is_dir():
            for path in sorted(dependency_dir.glob("*.jar")):
                digest.update(path.name.encode("utf-8"))
                digest.update(path.read_bytes())
        revision = run_command(
            ["git", "-C", str(self.config.defects4j_dir), "rev-parse", "HEAD"],
            cwd=self.config.repo_root,
        ).stdout.strip()
        java_version = run_command([str(self.d4j.java_home / "bin" / "java"), "-version"],
                                   cwd=self.config.repo_root).output.strip()
        identity = {
            "schema_version": "2.0",
            "example": f"{example.dataset_version}/{example.key}",
            "phase": phase,
            "defects4j_revision": revision,
            "defects4j_tag": self.config.expected_defects4j_tag,
            "java_home": str(self.d4j.java_home),
            "java_version": java_version,
            "test_scope": self.config.test_scope,
            "passing_test_fraction": self.config.passing_test_fraction,
            "sampling_seed": self.config.sampling_seed,
            "baseline_timeout": self.config.baseline_timeout,
            "test_selection_policy": POLICY_VERSION,
            "max_tests": self.config.max_tests,
            "compile_timeout": self.config.compile_timeout,
            "test_timeout": self.config.test_timeout,
            "discovery_timeout": self.config.discovery_timeout,
            "max_trace_events": self.config.max_trace_events,
            "max_loop_visits": self.config.max_loop_visits,
            "max_paths_per_method": self.config.max_paths_per_method,
            "inputs_sha256": digest.hexdigest(),
        }
        return hashlib.sha256(json.dumps(identity, sort_keys=True).encode("utf-8")).hexdigest()

    def run(self, example: Example, phases: list[Phase]) -> list[Path]:
        outputs: list[Path] = []
        for phase in phases:
            outputs.append(self.run_phase(example, phase))
        return outputs

    def run_phase(self, example: Example, phase: Phase) -> Path:
        fingerprint = self._run_fingerprint(example, phase)
        output_dir = (self.config.output_dir / example.dataset_version / example.key
                      / phase / "runs" / fingerprint)
        final_file = output_dir / "experiment.json"
        manifest_file = output_dir / "run-manifest.json"
        manifest_matches = False
        if manifest_file.is_file():
            try:
                manifest_matches = read_json(manifest_file).get("run_fingerprint") == fingerprint
            except (ValueError, OSError, AttributeError):
                pass
        if self.config.resume and not self.config.fresh and manifest_matches and final_file.is_file():
            try:
                if read_json(final_file).get("run_fingerprint") == fingerprint:
                    return final_file
            except (ValueError, OSError, AttributeError):
                pass
        rebuild = self.config.fresh or not self.config.resume
        if output_dir.exists() and not manifest_matches and not rebuild:
            raise ExperimentError(f"Run directory has no matching manifest: {output_dir}; use --fresh to rebuild it")
        if rebuild and output_dir.exists():
            if not output_dir.resolve().is_relative_to(self.config.output_dir.resolve()):
                raise ExperimentError(f"Refusing to delete unmanaged output directory: {output_dir}")
            shutil.rmtree(output_dir)

        checkout = (self.config.state_dir / "worktrees-v2" / example.dataset_version
                    / example.key / phase / fingerprint)
        # A partial previous run may have already applied the patch. Always restore
        # the original checkout before rebuilding an incomplete phase.
        self.d4j.checkout(example, checkout, fresh=checkout.exists())
        self.d4j.prepare_legacy_dependencies(checkout)
        output_dir.mkdir(parents=True, exist_ok=True)
        write_json(manifest_file, {"schema_version": "2.0", "run_fingerprint": fingerprint})
        metadata = self._metadata(checkout)
        if example.sample_id:
            metadata["classes.modified.defects4j"] = list(metadata["classes.modified"])
            metadata["classes.modified"] = sorted(set(metadata["classes.modified"]) | set(
                dataset_patch_classes(example.patch_file, checkout, metadata["dir.src.classes"])
            ))
        metadata["patch_label.checkout"] = str(checkout.resolve())
        if metadata.get("dir.src.classes"):
            metadata["patch_label.source_root"] = str(
                (checkout / metadata["dir.src.classes"]).resolve()
            )

        selection = self._select_test_scope(example, checkout, metadata, output_dir)
        metadata["patch_label.test_scope"] = selection["effective_scope"]
        if "selected_tests" in selection:
            metadata["patch_label.selected_tests"] = selection["selected_tests"]
            metadata["patch_label.discovery_errors"] = selection.get("discovery_errors", [])
            metadata["patch_label.discovery_skips"] = selection.get("discovery_skips", [])
        write_json(output_dir / "control-flow-decision.json", selection)

        patch_manifest: dict[str, Any] | None = None
        if phase == "patched":
            candidates = class_source_candidates(
                checkout,
                metadata["dir.src.classes"],
                metadata["classes.modified"],
            )
            patch_manifest = apply_context_patch(example.patch_file, candidates)
            write_json(output_dir / "patch-application.json", patch_manifest)

        compile_result = self.d4j.compile(checkout, timeout=self.config.compile_timeout)
        _write_log(output_dir / "compile.log", compile_result.stdout, compile_result.stderr)
        graph = self._build_graph(checkout, metadata, output_dir)
        tests, discovery_errors, discovery_skips = self._discover_tests(checkout, metadata)
        if self.config.max_tests is not None:
            tests = tests[: self.config.max_tests]
        write_json(
            output_dir / "test-manifest.json",
            {
                "scope": selection["effective_scope"],
                "requested_scope": self.config.test_scope,
                "selection": selection,
                "count": len(tests),
                "tests": [test.to_dict() for test in tests],
                "discovery_errors": discovery_errors,
                "discovery_skips": discovery_skips,
            },
        )

        test_results: list[dict[str, Any]] = []
        if tests:
            install_runtime_support(self.helper_jar, checkout / metadata["dir.bin.classes"])
            runtime_dir = Path(tempfile.mkdtemp(prefix=f"patch-label-{example.key}-{phase}-"))
            try:
                runtime_jar = runtime_dir / "patch-label-agent.jar"
                shutil.copy2(self.helper_jar, runtime_jar)
                bootstrap_jar = build_bootstrap_support(
                    runtime_jar, runtime_dir / "patch-label-bootstrap.jar"
                )
                includes_file = runtime_dir / "includes.txt"
                includes_file.write_text(
                    "\n".join(metadata["classes.modified"]) + "\n", encoding="utf-8"
                )
                consecutive_errors = 0
                for test in tests:
                    result = self._run_or_load_test(
                        checkout,
                        output_dir,
                        runtime_dir,
                        runtime_jar,
                        bootstrap_jar,
                        includes_file,
                        test,
                        fingerprint,
                    )
                    execution_status = result["execution_status"]
                    if execution_status == "timed_out":
                        stem = _safe_name(test.selector)
                        retry_dir = output_dir / "test-retries"
                        retry_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(
                            output_dir / "tests" / f"{stem}.json.gz",
                            retry_dir / f"{stem}-first-timeout.json.gz",
                        )
                        self._restore_after_timeout(
                            example, phase, checkout, metadata, output_dir, test, 1
                        )
                        result = self._run_or_load_test(
                            checkout,
                            output_dir,
                            runtime_dir,
                            runtime_jar,
                            bootstrap_jar,
                            includes_file,
                            test,
                            fingerprint,
                        )
                        result["timeout_retries"] = 1
                        write_json_gz(output_dir / "tests" / f"{stem}.json.gz", result)
                        execution_status = result["execution_status"]
                        if execution_status == "timed_out":
                            self._restore_after_timeout(
                                example, phase, checkout, metadata, output_dir, test, 2
                            )
                    trace_artifact = f"tests/{_safe_name(test.selector)}.json.gz"
                    test_results.append({
                        key: value for key, value in result.items() if key != "traces"
                    } | {"trace_artifact": trace_artifact})
                    del result
                    consecutive_errors = consecutive_errors + 1 if execution_status == "error" else 0
                    if consecutive_errors >= 3:
                        raise ExperimentError(
                            f"{example.key} {phase}: three consecutive test execution errors "
                            f"(last: {test.selector}); stopped to prevent cascading failures"
                        )
            finally:
                shutil.rmtree(runtime_dir, ignore_errors=True)

        static_paths, truncations = enumerate_static_paths(
            graph,
            max_loop_visits=self.config.max_loop_visits,
            max_paths_per_method=self.config.max_paths_per_method,
        )
        labels = label_graph(
            graph, static_paths,
            (read_json_gz(output_dir / "tests" / f"{_safe_name(test.selector)}.json.gz")
             for test in tests),
            discovery_incomplete=bool(discovery_errors),
        )
        document = {
            "schema_version": "2.0",
            "run_fingerprint": fingerprint,
            "generated_at_epoch_seconds": time.time(),
            "example": example.to_dict(),
            "phase": phase,
            "defects4j_tag": self.config.expected_defects4j_tag,
            "configuration": {
                "test_scope": selection["effective_scope"],
                "requested_test_scope": self.config.test_scope,
                "passing_test_fraction": self.config.passing_test_fraction,
                "sampling_seed": self.config.sampling_seed,
                "max_tests": self.config.max_tests,
                "max_loop_visits": self.config.max_loop_visits,
                "max_paths_per_method": self.config.max_paths_per_method,
            },
            "metadata": metadata,
            "test_selection": selection,
            "patch_application": patch_manifest,
            "graph": graph,
            **labels,
            "path_enumeration_truncations": truncations,
            "tests": test_results,
            "test_discovery_errors": discovery_errors,
            "test_discovery_skips": discovery_skips,
            "artifacts": {
                "human_report": "report.md",
                "complete_cfg_dot": "cfg.dot",
                "complete_cfg_json": "graph.json",
                "complete_path_table": "paths.csv",
            },
            "summary": {
                "node_count": len(graph["nodes"]),
                "edge_count": len(graph["edges"]),
                "static_path_count": len(static_paths),
                "bounded_static_path_count": len(static_paths),
                "complete_path_count": len(labels["path_set"]),
                "observed_path_addition_count": sum(
                    path["kind"] == "observed-entry-exit" for path in labels["path_set"]
                ),
                "label_count": len(labels["labels"]),
                "test_count": len(test_results),
                "passing_test_count": sum(result["status"] == "true" for result in test_results),
                "failing_test_count": sum(result["execution_status"] == "failed" for result in test_results),
                "timed_out_test_count": sum(result["execution_status"] == "timed_out" for result in test_results),
                "errored_test_count": sum(result["execution_status"] == "error" for result in test_results),
                "unobserved_node_count": len(labels["coverage"]["unobserved_nodes"]),
                "unobserved_edge_count": len(labels["coverage"]["unobserved_edges"]),
                "evidence_issue_count": len(labels["evidence_issues"]),
                "trace_truncated_test_count": sum(result["trace_truncated"] for result in test_results),
                "dropped_event_count": sum(result["dropped_events"] for result in test_results),
                "true_path_label_count": sum(label["label"] == "true" for label in labels["labels"]),
                "false_path_label_count": sum(label["label"] == "false" for label in labels["labels"]),
                "untested_path_label_count": sum(label["label"] == "untested" for label in labels["labels"]),
                "unknown_path_label_count": sum(label["label"] == "unknown" for label in labels["labels"]),
            },
        }
        write_json(final_file, document)
        write_human_reports(document, output_dir)
        return final_file

    def _restore_after_timeout(
        self,
        example: Example,
        phase: Phase,
        checkout: Path,
        metadata: dict[str, Any],
        output_dir: Path,
        test: TestCase,
        attempt: int,
    ) -> None:
        """Rebuild a checkout after killing a timed-out Defects4J process tree."""
        self.d4j.checkout(example, checkout, fresh=True)
        if phase == "patched":
            candidates = class_source_candidates(
                checkout, metadata["dir.src.classes"], metadata["classes.modified"]
            )
            apply_context_patch(example.patch_file, candidates)
        restored = self._metadata(checkout)
        if example.sample_id:
            restored["classes.modified"] = sorted(set(restored["classes.modified"]) | set(
                dataset_patch_classes(example.patch_file, checkout, restored["dir.src.classes"])
            ))
        for key in ("dir.bin.classes", "classes.modified"):
            if restored[key] != metadata[key]:
                raise ExperimentError(f"Metadata changed while restoring {example.key}: {key}")
        compiled = self.d4j.compile(checkout, timeout=self.config.compile_timeout)
        _write_log(
            output_dir / "timeout-recovery" / f"{_safe_name(test.selector)}-{attempt}.log",
            compiled.stdout,
            compiled.stderr,
        )
        install_runtime_support(self.helper_jar, checkout / metadata["dir.bin.classes"])

    def _select_test_scope(
        self, example: Example, checkout: Path, metadata: dict[str, Any], output_dir: Path,
    ) -> dict[str, Any]:
        if self.config.passing_test_fraction is not None:
            from .sampling import build_paired_selection
            return build_paired_selection(self, example, checkout, metadata, output_dir)
        if self.config.test_scope != "auto":
            return {"policy": POLICY_VERSION, "status": "explicit_override",
                    "effective_scope": self.config.test_scope,
                    "reason": "explicit_test_scope"}
        cache = getattr(self, "_control_flow_cache", {})
        cache_key = (example.dataset_version, example.key, example.patch_file.read_bytes())
        if cache_key in cache:
            return dict(cache[cache_key])
        sources = class_source_candidates(
            checkout, metadata["dir.src.classes"], metadata["classes.modified"]
        )
        originals = {source: source.read_bytes() for source in sources}
        comparison_dir = output_dir / "control-flow-comparison"
        comparison_dir.mkdir(parents=True, exist_ok=True)
        decision: dict[str, Any]
        try:
            baseline_dir = comparison_dir / "buggy"
            baseline_dir.mkdir(exist_ok=True)
            self._clean_comparison_binaries(checkout, metadata)
            compiled = self.d4j.compile(checkout, timeout=self.config.compile_timeout)
            _write_log(baseline_dir / "compile.log", compiled.stdout, compiled.stderr)
            before_graph = self._build_graph(checkout, metadata, baseline_dir)
            before_sources = {source.relative_to(checkout).as_posix(): value
                              for source, value in originals.items()}
            application = apply_context_patch(example.patch_file, sources)
            write_json(comparison_dir / "patch-application.json", application)
            patched_dir = comparison_dir / "patched"
            patched_dir.mkdir(exist_ok=True)
            self._clean_comparison_binaries(checkout, metadata)
            compiled = self.d4j.compile(checkout, timeout=self.config.compile_timeout)
            _write_log(patched_dir / "compile.log", compiled.stdout, compiled.stderr)
            after_graph = self._build_graph(checkout, metadata, patched_dir)
            after_sources = {source.relative_to(checkout).as_posix(): source.read_bytes()
                             for source in originals}
            decision = assess_control_flow(before_sources, after_sources, before_graph, after_graph)
        except (RuntimeError, OSError, ValueError) as error:
            decision = {"policy": POLICY_VERSION, "status": "unknown",
                        "effective_scope": "all", "reason": "preflight_failed",
                        "error": str(error)}
            if isinstance(error, CommandError):
                _write_log(comparison_dir / "failure.log", error.result.stdout, error.result.stderr)
        finally:
            for source, content in originals.items():
                source.write_bytes(content)
            self._clean_comparison_binaries(checkout, metadata)
        if decision["effective_scope"] == "relevant" and not metadata.get("tests.relevant"):
            decision = decision | {"effective_scope": "all", "reason": "empty_defects4j_relevant_tests"}
        decision["relevant_test_source"] = "defects4j export -p tests.relevant"
        decision["relevant_test_classes"] = metadata.get("tests.relevant", [])
        cache[cache_key] = decision
        self._control_flow_cache = cache
        return dict(decision)

    @staticmethod
    def _clean_comparison_binaries(checkout: Path, metadata: dict[str, Any]) -> None:
        for property_name in ("dir.bin.classes", "dir.bin.tests"):
            binary_dir = (checkout / metadata[property_name]).resolve()
            if binary_dir == checkout.resolve() or not binary_dir.is_relative_to(checkout.resolve()):
                raise ExperimentError(f"Unsafe compiled directory for control-flow comparison: {binary_dir}")
            source_dir = (checkout / metadata["dir.src.classes"]).resolve()
            if source_dir.is_relative_to(binary_dir):
                raise ExperimentError(f"Compiled directory contains sources: {binary_dir}")
            if binary_dir.exists():
                shutil.rmtree(binary_dir)

    def _metadata(self, checkout: Path) -> dict[str, Any]:
        names = [
            "classes.modified",
            "dir.src.classes",
            "dir.bin.classes",
            "dir.bin.tests",
            "cp.test",
            "tests.all",
            "tests.relevant",
            "tests.trigger",
        ]
        if self.config.expected_defects4j_tag == "v1.2.0":
            names.remove("dir.bin.tests")  # Not exported by Defects4J 1.2.
        values = {name: self.d4j.export(checkout, name) for name in names}
        for name in ("classes.modified", "tests.all", "tests.relevant", "tests.trigger"):
            values[name] = split_exported_list(values[name])
        if "dir.bin.tests" not in values:
            test_classes = values["tests.all"]
            matches = [entry for entry in split_classpath(values["cp.test"])
                       if Path(entry).is_dir() and any(
                           (Path(entry) / (class_name.replace(".", "/") + ".class")).is_file()
                           for class_name in test_classes)]
            if len(matches) != 1:
                raise ExperimentError(
                    f"Cannot uniquely identify compiled test directory from cp.test: {matches}"
                )
            values["dir.bin.tests"] = matches[0]
        return values

    def _build_graph(
        self,
        checkout: Path,
        metadata: dict[str, Any],
        output_dir: Path,
    ) -> dict[str, Any]:
        include_file = checkout / ".patch-label-classes.txt"
        graph_file = checkout / ".patch-label-graph.json"
        include_file.write_text("\n".join(metadata["classes.modified"]) + "\n", encoding="utf-8")
        try:
            result = run_command(
                [
                    str(self.d4j.java_home / "bin" / "java"),
                    "-cp",
                    str(self.helper_jar),
                    "patchlabel.cfg.GraphCli",
                    str(graph_file),
                    str(include_file),
                    metadata["dir.bin.classes"],
                ],
                cwd=checkout,
                timeout=600,
            )
            _write_log(output_dir / "graph.log", result.stdout, result.stderr)
            graph = json.loads(graph_file.read_text(encoding="utf-8"))
        finally:
            include_file.unlink(missing_ok=True)
            graph_file.unlink(missing_ok=True)
        if graph.get("missing_classes"):
            raise ExperimentError(
                "Compiled class files are missing for: " + ", ".join(graph["missing_classes"])
            )
        write_json(output_dir / "graph.json", graph)
        return graph

    def _discover_tests(
        self, checkout: Path, metadata: dict[str, Any]
    ) -> tuple[list[TestCase], list[dict[str, str]], list[dict[str, str]]]:
        if "patch_label.selected_tests" in metadata:
            return ([TestCase(**test) for test in metadata["patch_label.selected_tests"]],
                    metadata.get("patch_label.discovery_errors", []),
                    metadata.get("patch_label.discovery_skips", []))
        property_name = {
            "all": "tests.all",
            "relevant": "tests.relevant",
            "trigger": "tests.trigger",
        }[metadata.get("patch_label.test_scope", self.config.test_scope)]
        if property_name == "tests.trigger":
            tests: list[TestCase] = []
            for selector in metadata[property_name]:
                class_name, separator, method_name = selector.partition("::")
                tests.append(
                    TestCase(
                        selector=selector,
                        class_name=class_name,
                        method_name=method_name if separator else None,
                        display_name=selector,
                        granularity="method" if separator else "class",
                    )
                )
            return sorted(tests, key=lambda test: test.selector), [], []
        return discover_test_cases(
            self.helper_jar,
            checkout,
            metadata[property_name],
            binary_classes_dir=metadata["dir.bin.classes"],
            binary_tests_dir=metadata["dir.bin.tests"],
            test_classpath=metadata["cp.test"],
            timeout=self.config.discovery_timeout,
            java_executable=str(self.d4j.java_home / "bin" / "java"),
        )

    def _run_or_load_test(
        self,
        checkout: Path,
        output_dir: Path,
        runtime_dir: Path,
        runtime_jar: Path,
        bootstrap_jar: Path,
        includes_file: Path,
        test: TestCase,
        fingerprint: str,
    ) -> dict[str, Any]:
        stem = _safe_name(test.selector)
        result_file = output_dir / "tests" / f"{stem}.json.gz"
        if result_file.is_file() and self.config.resume and not self.config.fresh:
            try:
                cached = read_json_gz(result_file)
                if (cached.get("run_fingerprint") == fingerprint
                        and cached.get("execution_status") in {"passed", "failed"}):
                    return cached
            except (ValueError, OSError, AttributeError):
                pass

        trace_dir = runtime_dir / "traces" / stem
        if trace_dir.exists():
            shutil.rmtree(trace_dir)
        trace_dir.mkdir(parents=True)
        properties = runtime_dir / f"agent-{stem}.properties"
        properties.write_text(
            f"outputDir={trace_dir}\n"
            f"includesFile={includes_file}\n"
            f"bootstrapJar={bootstrap_jar}\n"
            f"testClass={test.class_name}\n"
            f"testMethod={test.method_name or ''}\n"
            f"maxEvents={self.config.max_trace_events}\n",
            encoding="utf-8",
        )
        option = f"-javaagent:{runtime_jar}={properties}"
        timed_out = False
        try:
            command_result, failures = self.d4j.test(
                checkout,
                test.selector,
                java_tool_options=option,
                timeout=self.config.test_timeout,
            )
        except CommandError as exc:
            command_result = exc.result
            failures = []
            timed_out = True
        trace_names, traces, dropped_events = _parse_trace_files(trace_dir)
        status: Literal["true", "false"] = (
            "true" if command_result.return_code == 0 and not failures else "false"
        )
        if timed_out:
            execution_status = "timed_out"
        elif status == "true":
            execution_status = "passed"
        elif failures:
            execution_status = "failed"
        else:
            execution_status = "error"
        result = TestResult(
            test=test,
            status=status,
            execution_status=execution_status,
            return_code=command_result.return_code,
            duration_seconds=command_result.duration_seconds,
            failing_tests=failures,
            trace_files=trace_names,
            traces=traces,
            trace_truncated=dropped_events > 0,
            dropped_events=dropped_events,
            run_fingerprint=fingerprint,
            output_tail=command_result.output[-12000:],
        ).to_dict()
        if execution_status == "failed":
            report = checkout / "failing_tests"
            if report.is_file():
                digest = _failure_report_digest(report.read_bytes())
                if digest:
                    result["failure_report_sha256"] = digest
        _write_log(
            output_dir / "test-logs" / f"{stem}.log",
            command_result.stdout,
            command_result.stderr,
        )
        write_json_gz(result_file, result)
        return result


def _failure_report_digest(report: bytes) -> str | None:
    """A list of test names alone cannot establish identical failures."""
    lines = report.splitlines()
    if not lines or not lines[0].startswith(b"--- "):
        return None
    for index, line in enumerate(lines):
        if line.startswith(b"--- ") and (
            index + 1 == len(lines) or not lines[index + 1].strip()
            or lines[index + 1].startswith(b"--- ")
        ):
            return None
    return hashlib.sha256(report).hexdigest()

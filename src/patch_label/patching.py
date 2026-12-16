from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

HUNK_RE = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_count>\d+))? "
    r"\+(?P<new_start>\d+)(?:,(?P<new_count>\d+))? @@"
)


class PatchApplyError(RuntimeError):
    pass


def _read_source_lines(source_file: Path) -> tuple[list[str], str]:
    data = source_file.read_bytes()
    try:
        encoding = "utf-8"
        text = data.decode(encoding)
    except UnicodeDecodeError:
        encoding = "iso-8859-1"
        text = data.decode(encoding)
    return text.splitlines(keepends=True), encoding


@dataclass(frozen=True, slots=True)
class Hunk:
    header: str
    lines: tuple[str, ...]
    source_path: str | None = None

    @property
    def old_lines(self) -> tuple[str, ...]:
        return tuple(line[1:] for line in self.lines if line[:1] in {" ", "-"})

    @property
    def new_lines(self) -> tuple[str, ...]:
        return tuple(line[1:] for line in self.lines if line[:1] in {" ", "+"})


def parse_unified_patch(patch_file: Path) -> list[Hunk]:
    text = patch_file.read_text(encoding="utf-8")
    hunks: list[Hunk] = []
    header: str | None = None
    lines: list[str] = []
    source_path: str | None = None
    for raw_line in text.splitlines(keepends=True):
        if raw_line.startswith(("--- ", "diff --git ", "index ")):
            if header is not None:
                hunks.append(Hunk(header, tuple(lines), source_path))
                header, lines = None, []
            if raw_line.startswith("--- "):
                source_path = raw_line[4:].strip().split("\t")[0]
            continue
        if raw_line.startswith("+++ "):
            continue
        if raw_line.startswith("@@ "):
            if header is not None:
                hunks.append(Hunk(header, tuple(lines), source_path))
            header = raw_line.rstrip("\r\n")
            if HUNK_RE.match(header) is None:
                raise PatchApplyError(f"Unsupported hunk header in {patch_file}: {header}")
            lines = []
        elif header is not None:
            if raw_line.startswith("\\ No newline at end of file"):
                continue
            if not raw_line.strip() and raw_line[:1] not in {" ", "+", "-"}:
                continue  # Trailing blank separator outside the unified hunk.
            if raw_line[:1] not in {" ", "+", "-"}:
                raise PatchApplyError(f"Unsupported patch line in {patch_file}: {raw_line!r}")
            lines.append(raw_line)
    if header is not None:
        hunks.append(Hunk(header, tuple(lines), source_path))
    if not hunks:
        raise PatchApplyError(f"No hunks found in {patch_file}")
    return hunks


def _normalized(line: str) -> str:
    return " ".join(line.strip().split())


def _find_matches(source: list[str], needle: tuple[str, ...], normalized: bool) -> list[int]:
    if not needle:
        return []
    expected = [_normalized(line) for line in needle] if normalized else [line.rstrip("\r\n") for line in needle]
    matches: list[int] = []
    for start in range(0, len(source) - len(needle) + 1):
        candidate = source[start : start + len(needle)]
        actual = [_normalized(line) for line in candidate] if normalized else [line.rstrip("\r\n") for line in candidate]
        if actual == expected:
            matches.append(start)
    return matches


def apply_context_patch(patch_file: Path, source_files: list[Path]) -> dict[str, object]:
    hunks = parse_unified_patch(patch_file)
    source_encodings: dict[Path, str] = {}
    contents: dict[Path, list[str]] = {}
    for source_file in source_files:
        if source_file.is_file():
            contents[source_file], source_encodings[source_file] = _read_source_lines(source_file)
    if not contents:
        raise PatchApplyError("No candidate Java source files were found")

    applied: list[dict[str, object]] = []
    touched: set[Path] = set()
    for hunk_number, hunk in enumerate(hunks, start=1):
        if hunk.old_lines == hunk.new_lines:
            continue  # No-op hunk (e.g., encoding artifact in comment)
        candidates: list[tuple[Path, int, str]] = []
        restricted = contents
        if hunk.source_path:
            hint = hunk.source_path.lstrip("/")
            if hint.startswith(("a/", "b/")):
                hint = hint[2:]
            if "/buggy/" in hint:
                hint = hint.split("/buggy/", 1)[1]
            matching = {path: source for path, source in contents.items()
                        if path.as_posix().endswith("/" + hint)}
            if matching:
                restricted = matching
        for source_file, source in restricted.items():
            candidates.extend((source_file, start, "exact") for start in _find_matches(source, hunk.old_lines, False))
        if not candidates:
            for source_file, source in restricted.items():
                candidates.extend(
                    (source_file, start, "whitespace-normalized")
                    for start in _find_matches(source, hunk.old_lines, True)
                )
        if len(candidates) != 1:
            detail = ", ".join(f"{path}:{start + 1} ({mode})" for path, start, mode in candidates)
            raise PatchApplyError(
                f"Hunk {hunk_number} must match exactly one location; found {len(candidates)}"
                + (f": {detail}" if detail else "")
            )
        source_file, start, mode = candidates[0]
        source = contents[source_file]
        replacement = list(hunk.new_lines)
        if replacement and hunk.old_lines:
            orig_last = source[start + len(hunk.old_lines) - 1]
            if orig_last.endswith("\r\n") and not replacement[-1].endswith(("\r\n", "\n")):
                replacement[-1] += "\r\n"
            elif orig_last.endswith("\n") and not replacement[-1].endswith(("\r\n", "\n")):
                replacement[-1] += "\n"
        source[start : start + len(hunk.old_lines)] = replacement
        touched.add(source_file)
        applied.append(
            {
                "hunk": hunk_number,
                "header": hunk.header,
                "source_file": str(source_file),
                "line": start + 1,
                "match_mode": mode,
            }
        )

    for source_file in touched:
        source_file.write_bytes("".join(contents[source_file]).encode(source_encodings[source_file]))
    return {
        "patch_file": str(patch_file),
        "touched_files": sorted(str(path) for path in touched),
        "hunks": applied,
    }


def class_source_candidates(checkout: Path, source_dir: str, class_names: list[str]) -> list[Path]:
    root = checkout / source_dir
    candidates: list[Path] = []
    for class_name in class_names:
        outer_name = class_name.split("$", 1)[0]
        candidate = root / Path(*outer_name.split(".")).with_suffix(".java")
        if candidate.is_file() and candidate not in candidates:
            candidates.append(candidate)
    if candidates:
        return candidates
    return sorted(root.rglob("*.java"))


def dataset_patch_classes(patch_file: Path, checkout: Path, source_dir: str) -> list[str]:
    """Resolve dataset_1 file headers without trusting absolute/traversal paths."""
    root = (checkout / source_dir).resolve()
    result = set()
    for hunk in parse_unified_patch(patch_file):
        if not hunk.source_path:
            raise PatchApplyError("Dataset patch must identify each source file")
        parts = Path(hunk.source_path.replace("\\", "/")).as_posix().split("/")
        matches = []
        for index in range(len(parts)):
            suffix = Path(*parts[index:])
            if suffix.is_absolute() or ".." in suffix.parts:
                continue
            candidate = (root / suffix).resolve()
            if candidate.is_relative_to(root) and candidate.is_file() and candidate.suffix == ".java":
                matches.append(candidate)
        matches = sorted(set(matches))
        if len(matches) != 1:
            raise PatchApplyError(f"Cannot uniquely resolve patch source: {hunk.source_path}")
        result.add(matches[0].relative_to(root).with_suffix("").as_posix().replace("/", "."))
    return sorted(result)

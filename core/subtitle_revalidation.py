"""Read-only subtitle revalidation, risk ranking, and revision audit reports.

The module never edits the supplied subtitle in place. It writes review
artifacts and revision copies into a dedicated directory, leaving the final
subtitle, ASS, translation cache, diagnostics, and burn inputs untouched.
"""

from __future__ import annotations

import csv
import difflib
import hashlib
import html
import io
import json
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence


SRT_TIMING_RE = re.compile(
    r"(?P<start>\d{1,2}:\d{2}:\d{2}[,.]\d{1,3})\s*-->\s*"
    r"(?P<end>\d{1,2}:\d{2}:\d{2}[,.]\d{1,3})"
)
ASS_TIME_RE = re.compile(r"^(?P<h>\d+):(?P<m>\d{2}):(?P<s>\d{2})[.](?P<cs>\d{1,3})$")
ASS_TAG_RE = re.compile(r"\{[^}]*\}")
KANA_RE = re.compile(r"[\u3040-\u30ff]")
HAN_RE = re.compile(r"[\u3400-\u9fff]")
REPEATED_PUNCT_RE = re.compile(r"([!?！？，、])\1{1,}")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
MD5_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)
BURN_TAG_RE = re.compile(r"_b([0-9a-f]{8})$", re.IGNORECASE)

SEVERITY_ORDER = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
SEVERITY_BASE = {"P0": 1000, "P1": 700, "P2": 400, "P3": 100}
TRANSLATION_BATCH_SIZE = 12

REVIEW_HEADERS = (
    "cue_id", "index", "format", "field", "start", "end",
    "old_text", "new_text", "reason_code", "reason", "risk_codes",
)
EDIT_FIELDS = {"source_text", "translated_text", "start", "end"}


@dataclass
class SubtitleCue:
    cue_id: str
    index: int
    start_ms: int
    end_ms: int
    source_text: str
    translated_text: str
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class SubtitleDocument:
    path: Path
    format: str
    cues: list[SubtitleCue]
    raw: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def expects_translation(self) -> bool:
        return any(cue.translated_text.strip() for cue in self.cues)

    def cue_by_id(self) -> dict[str, SubtitleCue]:
        return {cue.cue_id: cue for cue in self.cues}


@dataclass(frozen=True)
class ReviewFinding:
    code: str
    severity: str
    title: str
    reason: str
    cue_ids: tuple[str, ...] = ()
    start_ms: int | None = None
    end_ms: int | None = None
    field_name: str = "project"
    scope: str = "cue"
    source_text: str = ""
    translated_text: str = ""
    evidence_source: str = ""
    evidence_count: int = 1
    score: int = 0

    def sorted_key(self) -> tuple[int, int, int, str]:
        return (
            SEVERITY_ORDER.get(self.severity, 9),
            -self.score,
            self.start_ms if self.start_ms is not None else -1,
            self.code,
        )


@dataclass(frozen=True)
class RevisionEdit:
    cue_id: str
    field_name: str
    old_text: str
    new_text: str
    reason_code: str = "manual_fix"
    reason: str = ""


@dataclass(frozen=True)
class RevisionChange:
    cue_id: str
    index: int
    field_name: str
    old_start: str
    new_start: str
    old_end: str
    new_end: str
    old_text: str
    new_text: str
    reason_code: str
    reason: str
    char_ops: tuple[dict[str, Any], ...]
    char_diff: str


@dataclass
class ScanResult:
    revision: str
    input_path: Path
    source_path: Path | None
    output_dir: Path
    findings_tsv: Path
    findings_html: Path
    findings_json: Path
    review_tsv: Path
    findings: list[ReviewFinding]
    coverage: dict[str, Any]


@dataclass
class ApplyResult:
    revision: str
    reviewed_file: Path
    diff_tsv: Path
    diff_html: Path
    changes: list[RevisionChange]
    published_file: Path | None = None


def timestamp_to_ms(value: str) -> int:
    text = str(value or "").strip()
    match = ASS_TIME_RE.match(text)
    if match:
        fraction_ms = int(match.group("cs").ljust(3, "0")[:3])
        return (
            int(match.group("h")) * 3_600_000
            + int(match.group("m")) * 60_000
            + int(match.group("s")) * 1000
            + fraction_ms
        )
    if ":" not in text:
        try:
            return int(round(float(text) * 1000))
        except ValueError:
            pass
    normalized = text.replace(",", ".")
    hours, minutes, seconds = normalized.split(":")
    whole, fraction = (seconds.split(".", 1) + ["0"])[:2]
    fraction_ms = int((fraction + "000")[:3])
    return int(hours) * 3_600_000 + int(minutes) * 60_000 + int(whole) * 1000 + fraction_ms


def format_srt_ms(value: int | float) -> str:
    total = max(0, int(round(float(value))))
    hours, remainder = divmod(total, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"


def format_ass_ms(value: int | float) -> str:
    total = max(0, int(round(float(value))))
    hours, remainder = divmod(total, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{milliseconds // 10:02d}"


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def base_fingerprint(path: str | Path) -> str:
    """Short fingerprint of the subtitle a revision copy was derived from."""
    return sha256_file(path)[:8].lower()


def published_revision_path(reviewed_file: Path, base_file: Path) -> Path:
    """Name a revision copy so the burn step can tell which base it belongs to."""
    return reviewed_file.with_name(
        f"{reviewed_file.stem}_b{base_fingerprint(base_file)}{reviewed_file.suffix}"
    )


def pick_burn_ass(
    candidates: "list[str | Path] | tuple[str | Path, ...]",
    priority: "Any" = None,
    ) -> "tuple[Path | None, list[str]]":
    """Choose the ASS to burn, preferring a revision copy whose base still matches.

    Revision copies are written next to the task as ``..._校对版_<rev>_b<hash8>.ass``.
    When the base subtitle is regenerated (for example by 极速重绘) the hash no
    longer matches, so the stale revision is skipped and reported instead of being
    burned silently.
    """
    paths = [Path(item) for item in candidates]
    paths = [item for item in paths if item.is_file()]
    sort_key = priority or (lambda item: (0, item.stat().st_mtime))
    tagged: list[tuple[Path, str]] = []
    plain: list[Path] = []
    for item in paths:
        match = BURN_TAG_RE.search(item.stem)
        if match:
            tagged.append((item, match.group(1).lower()))
        else:
            plain.append(item)
    base_by_hash: dict[str, Path] = {}
    for item in plain:
        try:
            base_by_hash[base_fingerprint(item)] = item
        except OSError:
            continue
    notes: list[str] = []
    valid: list[Path] = []
    for item, tag in tagged:
        if tag in base_by_hash:
            valid.append(item)
        else:
            notes.append(f"{item.name}：校对版对应的基础字幕已被替换，本次不使用。")
    pool = valid or plain
    if not pool:
        return None, notes
    return max(pool, key=sort_key), notes
def parse_subtitle(path: str | Path, format_hint: str = "auto") -> SubtitleDocument:
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"字幕文件不存在: {source}")
    fmt = format_hint.lower().lstrip(".")
    if fmt == "auto":
        fmt = source.suffix.lower().lstrip(".")
    if fmt == "srt":
        return parse_srt(source)
    if fmt == "ass":
        return parse_ass(source)
    if fmt == "tsv":
        return parse_tsv(source)
    raise ValueError(f"不支持的字幕格式: {source.suffix or format_hint}")


def parse_srt(path: Path) -> SubtitleDocument:
    path = Path(path).resolve()
    data = path.read_bytes()
    content = data.decode("utf-8-sig", errors="replace")
    return _parse_srt_content(
        content,
        path=path,
        had_bom=data.startswith(b"\xef\xbb\xbf"),
        newline="\r\n" if "\r\n" in content else "\n",
    )


def _parse_srt_content(
    content: str,
    *,
    path: Path,
    had_bom: bool = False,
    newline: str = "\n",
) -> SubtitleDocument:
    cues: list[SubtitleCue] = []
    for position, block in enumerate(re.split(r"\r?\n\s*\r?\n", content.strip()), start=1):
        if not block.strip():
            continue
        lines = [line.rstrip() for line in block.splitlines()]
        timing_index = next((i for i, line in enumerate(lines) if SRT_TIMING_RE.search(line)), None)
        if timing_index is None:
            continue
        match = SRT_TIMING_RE.search(lines[timing_index])
        if match is None:
            continue
        text_lines = [line.strip() for line in lines[timing_index + 1 :] if line.strip()]
        index_text = lines[timing_index - 1].strip() if timing_index > 0 else str(position)
        index_value = int(index_text) if index_text.isdigit() else position
        source_text, translated_text, source_lines, translated_lines = _split_bilingual_lines(text_lines)
        cues.append(
            SubtitleCue(
                cue_id=f"c{position:06d}",
                index=index_value,
                start_ms=timestamp_to_ms(match.group("start")),
                end_ms=timestamp_to_ms(match.group("end")),
                source_text=source_text,
                translated_text=translated_text,
                raw={
                    "index_text": index_text,
                    "time_line": lines[timing_index],
                    "text_lines": text_lines,
                    "source_line_indices": source_lines,
                    "translated_line_indices": translated_lines,
                },
            )
        )
    if not cues:
        raise ValueError(f"SRT 中没有解析出字幕块: {path}")
    return SubtitleDocument(
        path=path,
        format="srt",
        cues=cues,
        raw={"had_bom": had_bom, "newline": newline},
    )


def parse_ass(path: Path) -> SubtitleDocument:
    path = Path(path).resolve()
    data = path.read_bytes()
    lines = data.decode("utf-8-sig", errors="replace").splitlines()
    in_events = False
    event_format: list[str] | None = None
    cues: list[SubtitleCue] = []
    warnings: list[str] = []
    for line_index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_events = stripped.casefold() == "[events]"
            continue
        if not in_events:
            continue
        if stripped.casefold().startswith("format:"):
            event_format = [part.strip() for part in stripped.split(":", 1)[1].split(",")]
            continue
        if not stripped.casefold().startswith(("dialogue:", "comment:")):
            continue
        if event_format is None:
            warnings.append("ASS Events 缺少 Format 行，已跳过事件。")
            break
        prefix, body = line.split(":", 1)
        parts = body.lstrip().split(",", len(event_format) - 1)
        if len(parts) != len(event_format):
            continue
        field_map = {name.casefold(): index for index, name in enumerate(event_format)}
        try:
            start_ms = timestamp_to_ms(parts[field_map["start"]])
            end_ms = timestamp_to_ms(parts[field_map["end"]])
        except (KeyError, ValueError):
            continue
        text_position = field_map["text"]
        groups = _ass_text_groups(parts[text_position])
        source_group_indices, translated_group_indices = _choose_ass_group_indices(groups)
        if len(groups) > 2:
            warnings.append(f"ASS 第 {line_index + 1} 行存在多组文本，角色识别可能需要人工确认。")
        cue_id = f"c{len(cues) + 1:06d}"
        cues.append(
            SubtitleCue(
                cue_id=cue_id,
                index=len(cues) + 1,
                start_ms=start_ms,
                end_ms=end_ms,
                source_text=_join_group_text([groups[i] for i in source_group_indices]),
                translated_text=_join_group_text([groups[i] for i in translated_group_indices]),
                raw={
                    "line_index": line_index,
                    "prefix": prefix,
                    "event_format": event_format,
                    "parts": parts,
                    "text_position": text_position,
                    "groups": groups,
                    "source_group_indices": source_group_indices,
                    "translated_group_indices": translated_group_indices,
                },
            )
        )
    if not cues:
        raise ValueError(f"ASS 中没有解析出 Dialogue 事件: {path}")
    return SubtitleDocument(
        path=path,
        format="ass",
        cues=cues,
        raw={
            "lines": lines,
            "had_bom": data.startswith(b"\xef\xbb\xbf"),
            "newline": "\r\n" if b"\r\n" in data else "\n",
        },
        warnings=warnings,
    )


def parse_tsv(path: Path) -> SubtitleDocument:
    path = Path(path).resolve()
    data = path.read_bytes()
    text = data.decode("utf-8-sig", errors="replace")
    rows = list(csv.reader(io.StringIO(text), delimiter="\t"))
    rows = [row for row in rows if any(cell.strip() for cell in row)]
    if not rows:
        raise ValueError(f"TSV 为空: {path}")
    header = [cell.strip().lstrip("\ufeff") for cell in rows[0]]
    header_map = {name.casefold(): index for index, name in enumerate(header)}
    if {"field", "new_text"}.issubset(header_map) or "severity" in header_map:
        raise ValueError("这是校对/审计表，不是字幕 TSV；请选择字幕源文件。")
    legacy = not any(name in header_map for name in ("start", "start_ms", "start_time"))
    if legacy:
        header = ["index", "start", "end", "jp", "zh"]
        header_map = {name.casefold(): index for index, name in enumerate(header)}
        data_rows = rows
    else:
        data_rows = rows[1:]
    cue_id_col = _first_existing(header_map, "cue_id", "id", "index")
    start_col = _first_existing(header_map, "start", "start_ms", "start_time")
    end_col = _first_existing(header_map, "end", "end_ms", "end_time")
    source_col = _first_existing(header_map, "source", "source_text", "jp", "japanese")
    translated_col = _first_existing(header_map, "translated", "translated_text", "zh", "chinese", "translation")
    if start_col is None or end_col is None:
        raise ValueError("TSV 缺少 start/end 列。")
    start_ms_col = "ms" in header[start_col].casefold()
    end_ms_col = "ms" in header[end_col].casefold()
    cues: list[SubtitleCue] = []
    for row_number, row in enumerate(data_rows, start=1):
        if len(row) <= max(start_col, end_col):
            continue
        try:
            start_ms = _parse_tsv_time(row[start_col], millisecond_column=start_ms_col)
            end_ms = _parse_tsv_time(row[end_col], millisecond_column=end_ms_col)
        except ValueError:
            continue
        raw_index = row[cue_id_col].strip() if cue_id_col is not None and cue_id_col < len(row) else str(row_number)
        cues.append(
            SubtitleCue(
                cue_id=f"c{row_number:06d}",
                index=int(raw_index) if raw_index.isdigit() else row_number,
                start_ms=start_ms,
                end_ms=end_ms,
                source_text=row[source_col].strip() if source_col is not None and source_col < len(row) else "",
                translated_text=row[translated_col].strip() if translated_col is not None and translated_col < len(row) else "",
                raw={"row": list(row), "row_number": row_number, "header": header, "legacy": legacy},
            )
        )
    if not cues:
        raise ValueError(f"TSV 中没有解析出字幕行: {path}")
    return SubtitleDocument(
        path=path,
        format="tsv",
        cues=cues,
        raw={
            "header": header,
            "legacy": legacy,
            "had_bom": data.startswith(b"\xef\xbb\xbf"),
            "newline": "\r\n" if b"\r\n" in data else "\n",
        },
    )


def pair_source_text(document: SubtitleDocument, source_path: str | Path | None) -> SubtitleDocument:
    if not source_path:
        return document
    source = Path(source_path).expanduser().resolve()
    if source == document.path:
        return document
    source_doc = parse_subtitle(source, "srt")
    by_index = {cue.index: cue for cue in source_doc.cues}
    for target in document.cues:
        if target.source_text.strip():
            continue
        direct = by_index.get(target.index)
        if direct is not None and abs(target.start_ms - direct.start_ms) <= 1500:
            target.source_text = direct.source_text
            continue
        best: SubtitleCue | None = None
        best_overlap = 0
        for candidate in source_doc.cues:
            overlap = max(0, min(target.end_ms, candidate.end_ms) - max(target.start_ms, candidate.start_ms))
            if overlap > best_overlap:
                best = candidate
                best_overlap = overlap
        if best is not None and best_overlap > 0:
            target.source_text = best.source_text
    _repair_translation_from_source(document, source_doc)
    return document


def _repair_translation_from_source(document: SubtitleDocument, source_doc: SubtitleDocument) -> None:
    """Split cues whose Chinese line was swallowed by the source column.

    The writer emits ``japanese line`` + ``chinese line`` inside one SRT cue.
    Lines such as ``啊...聖児さん`` carry a few kana and can fool the generic
    line classifier, so when the source subtitle is available we remove the
    known source lines and keep the remainder as the translation.
    """
    by_index = {cue.index: cue for cue in source_doc.cues}
    for cue in document.cues:
        if cue.translated_text.strip():
            continue
        text_lines = cue.raw.get("text_lines")
        if not isinstance(text_lines, list) or len(text_lines) < 2:
            continue
        source_cue = by_index.get(cue.index)
        if source_cue is None or abs(cue.start_ms - source_cue.start_ms) > 1500:
            continue
        source_lines = [line.strip() for line in source_cue.source_text.splitlines() if line.strip()]
        if not source_lines:
            continue
        remaining = [line.strip() for line in text_lines if line.strip()]
        for source_line in source_lines:
            key = _normalize_audit_text(source_line)
            hit = next(
                (index for index, line in enumerate(remaining) if key and _normalize_audit_text(line) == key),
                None,
            )
            if hit is None:
                remaining = []
                break
            remaining.pop(hit)
        if not remaining:
            continue
        cue.source_text = "\n".join(source_lines)
        cue.translated_text = "\n".join(remaining)


def scan_task(
    input_path: str | Path,
    *,
    source_path: str | Path | None = None,
    diagnostics_path: str | Path | None = None,
    translation_cache_path: str | Path | None = None,
    api_trace_path: str | Path | None = None,
    output_dir: str | Path | None = None,
    format_hint: str = "auto",
) -> ScanResult:
    input_file = Path(input_path).expanduser().resolve()
    document = pair_source_text(parse_subtitle(input_file, format_hint), source_path)
    source_file = Path(source_path).expanduser().resolve() if source_path else None
    target_dir = _resolve_review_dir(input_file, output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    revision = sha256_file(input_file)[:10]
    diagnostics_file, diagnostics_auto = _resolve_optional_input(
        diagnostics_path,
        _guess_diagnostics_path(source_file or (input_file if input_file.suffix.lower() == ".srt" else None)),
    )
    cache_file, cache_auto = _resolve_optional_input(
        translation_cache_path,
        _guess_sidecar_path(source_file or input_file, "_翻译缓存.json"),
    )
    trace_file, trace_auto = _resolve_optional_input(
        api_trace_path,
        _guess_sidecar_path(source_file or input_file, "_api_trace.json"),
    )
    diagnostics, diagnostics_meta = _load_diagnostics(diagnostics_file, source_file)
    cache_analysis = _load_translation_cache(cache_file)
    trace_analysis = _load_api_trace(trace_file)
    findings = build_findings(
        document,
        diagnostics=diagnostics,
        diagnostics_meta=diagnostics_meta,
        cache_analysis=cache_analysis,
        trace_analysis=trace_analysis,
    )
    findings.sort(key=ReviewFinding.sorted_key)
    coverage = {
        "input_path": str(input_file),
        "input_format": document.format,
        "input_sha256": sha256_file(input_file),
        "cue_count": len(document.cues),
        "source_path": str(source_file) if source_file else "",
        "diagnostics_path": str(diagnostics_file) if diagnostics_file else "",
        "diagnostics_auto_discovered": diagnostics_auto,
        "diagnostics": diagnostics_meta,
        "translation_cache_path": str(cache_file) if cache_file else "",
        "translation_cache_auto_discovered": cache_auto,
        "translation_cache": cache_analysis,
        "api_trace_path": str(trace_file) if trace_file else "",
        "api_trace_auto_discovered": trace_auto,
        "api_trace": trace_analysis,
        "document_warnings": list(document.warnings),
    }
    stem = _safe_stem(input_file.stem)
    findings_tsv = target_dir / f"{stem}_可疑行_{revision}.tsv"
    findings_html = target_dir / f"{stem}_可疑行_{revision}.html"
    findings_json = target_dir / f"{stem}_可疑行_{revision}.json"
    review_tsv = target_dir / f"{stem}_校对表_{revision}.tsv"
    _write_findings_tsv(findings_tsv, findings)
    _write_findings_html(findings_html, findings, coverage, input_file)
    _write_json_atomic(
        findings_json,
        {
            "schema_version": 1,
            "revision": revision,
            "generated_at_utc": _utc_now(),
            "coverage": coverage,
            "findings": [_finding_to_dict(item) for item in findings],
        },
    )
    write_review_sheet(document, review_tsv, revision=revision, findings=findings)
    return ScanResult(
        revision=revision,
        input_path=input_file,
        source_path=source_file,
        output_dir=target_dir,
        findings_tsv=findings_tsv,
        findings_html=findings_html,
        findings_json=findings_json,
        review_tsv=review_tsv,
        findings=findings,
        coverage=coverage,
    )


def build_findings(
    document: SubtitleDocument,
    *,
    diagnostics: dict[str, Any] | None = None,
    diagnostics_meta: dict[str, Any] | None = None,
    cache_analysis: dict[str, Any] | None = None,
    trace_analysis: dict[str, Any] | None = None,
) -> list[ReviewFinding]:
    findings: list[ReviewFinding] = []
    findings.extend(_basic_findings(document))
    findings.extend(_diagnostic_findings(document, diagnostics or {}, diagnostics_meta or {}))
    findings.extend(_translation_findings(document))
    findings.extend(_cache_findings(document, cache_analysis or {}))
    findings.extend(_trace_findings(document, trace_analysis or {}))
    for warning in document.warnings:
        findings.append(
            ReviewFinding(
                code="format_parse_warning",
                severity="P2",
                title="字幕格式存在角色歧义",
                reason=warning,
                evidence_source="subtitle_parser",
                score=SEVERITY_BASE["P2"] + 20,
            )
        )
    seen: set[tuple[str, tuple[str, ...], str]] = set()
    unique: list[ReviewFinding] = []
    for item in findings:
        key = (item.code, item.cue_ids, item.reason)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def write_review_sheet(
    document: SubtitleDocument,
    output_path: str | Path,
    *,
    revision: str = "",
    findings: Sequence[ReviewFinding] = (),
) -> Path:
    target = Path(output_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    risks_by_cue: dict[str, list[str]] = {}
    for finding in findings:
        for cue_id in finding.cue_ids:
            risks_by_cue.setdefault(cue_id, []).append(f"{finding.severity}:{finding.code}")
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter="\t", quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    writer.writerow(REVIEW_HEADERS)
    for cue in document.cues:
        risk_codes = ",".join(dict.fromkeys(risks_by_cue.get(cue.cue_id, [])))
        for field_name, value in (("source_text", cue.source_text), ("translated_text", cue.translated_text)):
            writer.writerow(
                (
                    cue.cue_id, cue.index, document.format, field_name,
                    format_srt_ms(cue.start_ms), format_srt_ms(cue.end_ms),
                    value, value, "", "", risk_codes,
                )
            )
    _write_text_atomic(target, stream.getvalue(), encoding="utf-8-sig")
    _ = revision
    return target


def read_revision_edits(path: str | Path) -> list[RevisionEdit]:
    edit_path = Path(path).expanduser().resolve()
    if not edit_path.is_file():
        raise FileNotFoundError(f"校对表不存在: {edit_path}")
    text = edit_path.read_text(encoding="utf-8-sig", errors="replace")
    rows = [row for row in csv.reader(io.StringIO(text), delimiter="\t") if any(cell.strip() for cell in row)]
    if not rows:
        return []
    header = [cell.strip() for cell in rows[0]]
    header_map = {name.casefold(): index for index, name in enumerate(header)}
    has_headers = any(name in header_map for name in ("cue_id", "field", "new_text", "index"))
    if not has_headers:
        edits: list[RevisionEdit] = []
        for row in rows:
            if len(row) < 2 or not row[0].strip().isdigit():
                continue
            edits.append(
                RevisionEdit(
                    cue_id=f"c{int(row[0].strip()):06d}",
                    field_name="translated_text",
                    old_text="",
                    new_text=row[1],
                )
            )
        return edits
    cue_col = _first_existing(header_map, "cue_id")
    index_col = _first_existing(header_map, "index")
    field_col = _first_existing(header_map, "field", "field_name")
    old_col = _first_existing(header_map, "old_text", "old", "current_text")
    new_col = _first_existing(header_map, "new_text", "new", "corrected_text", "text")
    reason_code_col = _first_existing(header_map, "reason_code")
    reason_col = _first_existing(header_map, "reason")
    if new_col is None:
        raise ValueError("校对表缺少 new_text 列。")
    edits = []
    for row_number, row in enumerate(rows[1:], start=2):
        def cell(index: int | None) -> str:
            return row[index] if index is not None and index < len(row) else ""

        cue_id = cell(cue_col).strip()
        if not cue_id and cell(index_col).strip().isdigit():
            cue_id = f"c{int(cell(index_col).strip()):06d}"
        field_name = cell(field_col).strip() or "translated_text"
        old_text = cell(old_col)
        new_text = cell(new_col)
        if not cue_id:
            if new_text.strip():
                raise ValueError(f"校对表第 {row_number} 行有 new_text，但缺少 cue_id/index。")
            continue
        if field_name not in EDIT_FIELDS:
            raise ValueError(f"校对表第 {row_number} 行的 field 不受支持: {field_name}")
        if old_text == new_text:
            continue
        edits.append(
            RevisionEdit(
                cue_id=cue_id,
                field_name=field_name,
                old_text=old_text,
                new_text=new_text,
                reason_code=cell(reason_code_col).strip() or "manual_fix",
                reason=cell(reason_col).strip(),
            )
        )
    return edits


def apply_review_edits(
    input_path: str | Path,
    edits_path: str | Path,
    *,
    output_dir: str | Path | None = None,
    source_path: str | Path | None = None,
    format_hint: str = "auto",
    publish_dir: str | Path | None = None,
) -> ApplyResult:
    input_file = Path(input_path).expanduser().resolve()
    edits_file = Path(edits_path).expanduser().resolve()
    document = pair_source_text(parse_subtitle(input_file, format_hint), source_path)
    edits = read_revision_edits(edits_file)
    cue_map = document.cue_by_id()
    target_dir = _resolve_review_dir(input_file, output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    revision = hashlib.sha256(
        (sha256_file(input_file) + sha256_file(edits_file)).encode("ascii")
    ).hexdigest()[:10]
    changes: list[RevisionChange] = []
    seen_edits: set[tuple[str, str]] = set()
    touched_cue_ids: set[str] = set()
    for edit in edits:
        cue = cue_map.get(edit.cue_id)
        if cue is None:
            raise ValueError(f"找不到 cue_id={edit.cue_id}；请用本次扫描生成的校对表。")
        key = (edit.cue_id, edit.field_name)
        if key in seen_edits:
            raise ValueError(f"cue_id={edit.cue_id} 的 {edit.field_name} 出现重复修改。")
        seen_edits.add(key)
        old_start = format_srt_ms(cue.start_ms)
        old_end = format_srt_ms(cue.end_ms)
        old_value = _field_value(cue, edit.field_name)
        if edit.old_text and _normalize_audit_text(edit.old_text) != _normalize_audit_text(old_value):
            raise ValueError(
                f"cue_id={edit.cue_id} 的旧文已变化，拒绝覆盖。"
                f"校对表 old_text={edit.old_text!r}，当前值={old_value!r}。"
            )
        if CONTROL_RE.search(edit.new_text):
            raise ValueError(f"cue_id={edit.cue_id} 的新文包含控制字符。")
        if edit.field_name in {"start", "end"}:
            try:
                new_ms = timestamp_to_ms(edit.new_text)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"cue_id={edit.cue_id} 的时间码无效: {edit.new_text!r}") from exc
            if new_ms < 0:
                raise ValueError(f"cue_id={edit.cue_id} 的时间码不能为负数: {edit.new_text!r}")
            if edit.field_name == "start":
                cue.start_ms = new_ms
            else:
                cue.end_ms = new_ms
        elif edit.field_name == "source_text":
            cue.source_text = edit.new_text
        else:
            cue.translated_text = edit.new_text
        touched_cue_ids.add(cue.cue_id)
        new_start = format_srt_ms(cue.start_ms)
        new_end = format_srt_ms(cue.end_ms)
        new_value = _field_value(cue, edit.field_name)
        char_ops, char_diff = character_diff(old_value, new_value)
        changes.append(
            RevisionChange(
                cue_id=cue.cue_id,
                index=cue.index,
                field_name=edit.field_name,
                old_start=old_start,
                new_start=new_start,
                old_end=old_end,
                new_end=new_end,
                old_text=old_value,
                new_text=new_value,
                reason_code=edit.reason_code,
                reason=edit.reason,
                char_ops=tuple(char_ops),
                char_diff=char_diff,
            )
        )
    for cue_id in touched_cue_ids:
        cue = cue_map[cue_id]
        if cue.start_ms < 0 or cue.end_ms <= cue.start_ms:
            raise ValueError(
                f"cue_id={cue_id} 修改后的时间码无效："
                f"{format_srt_ms(cue.start_ms)} -> {format_srt_ms(cue.end_ms)}。"
            )
    stem = _safe_stem(input_file.stem)
    reviewed_file = target_dir / f"{stem}_校对版_{revision}{input_file.suffix}"
    if reviewed_file.resolve() == input_file:
        raise ValueError("目标路径与原字幕相同；本工具禁止原地覆盖。")
    _write_text_atomic(
        reviewed_file,
        _render_document(document),
        encoding="utf-8-sig" if bool(document.raw.get("had_bom", True)) else "utf-8",
    )
    diff_tsv = target_dir / f"{stem}_修改对比_{revision}.tsv"
    diff_html = target_dir / f"{stem}_修改对比_{revision}.html"
    _write_diff_tsv(diff_tsv, revision, changes)
    _write_diff_html(diff_html, revision, changes, input_file, reviewed_file)
    published_file: Path | None = None
    if publish_dir is not None:
        publish_root = Path(publish_dir).expanduser().resolve()
        publish_root.mkdir(parents=True, exist_ok=True)
        published_file = publish_root / published_revision_path(reviewed_file, input_file).name
        if published_file.resolve() != reviewed_file.resolve():
            published_file.write_bytes(reviewed_file.read_bytes())
    return ApplyResult(
        revision=revision,
        reviewed_file=reviewed_file,
        diff_tsv=diff_tsv,
        diff_html=diff_html,
        changes=changes,
        published_file=published_file,
    )


def character_diff(old: str, new: str) -> tuple[list[dict[str, Any]], str]:
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    ops: list[dict[str, Any]] = []
    summary: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        ops.append(
            {
                "op": tag,
                "old": old[i1:i2],
                "new": new[j1:j2],
                "old_range": [i1, i2],
                "new_range": [j1, j2],
            }
        )
        if tag == "equal":
            summary.append(old[i1:i2])
        elif tag == "delete":
            summary.append(f"[-{old[i1:i2]}-]")
        elif tag == "insert":
            summary.append(f"{{+{new[j1:j2]}+}}")
        else:
            summary.append(f"[-{old[i1:i2]}-]{{+{new[j1:j2]}+}}")
    return ops, "".join(summary)


def _basic_findings(document: SubtitleDocument) -> list[ReviewFinding]:
    findings: list[ReviewFinding] = []
    seen_ids: set[str] = set()
    for cue in document.cues:
        if cue.cue_id in seen_ids:
            findings.append(
                _cue_finding(
                    cue, "duplicate_cue_id", "P0", "字幕编号重复",
                    f"cue_id={cue.cue_id} 在文档中重复出现，修订回写可能指向错误行。",
                    "subtitle_parser", 120,
                )
            )
        seen_ids.add(cue.cue_id)
        if cue.end_ms <= cue.start_ms:
            findings.append(
                _cue_finding(
                    cue, "invalid_timing", "P0", "时间码顺序无效",
                    f"结束时间 {format_srt_ms(cue.end_ms)} 不晚于开始时间 {format_srt_ms(cue.start_ms)}。",
                    "timing_check", 150,
                )
            )
        elif cue.end_ms - cue.start_ms > 18_000:
            findings.append(
                _cue_finding(
                    cue, "timing_long_cue", "P1", "单条字幕持续时间过长",
                    f"持续 {(cue.end_ms - cue.start_ms) / 1000:.1f} 秒，可能吞并了后续人声。",
                    "timing_check", min(80, int((cue.end_ms - cue.start_ms - 18_000) / 1000)),
                )
            )
        text = f"{cue.source_text}\n{cue.translated_text}".strip()
        if not text or not re.search(r"[\w\u3400-\u9fff\u3040-\u30ff]", text, flags=re.UNICODE):
            findings.append(
                _cue_finding(
                    cue, "empty_text", "P0", "字幕行为空",
                    "该时间码没有可显示的文字。", "subtitle_parser", 100,
                )
            )
        if CONTROL_RE.search(text):
            findings.append(
                _cue_finding(
                    cue, "control_character", "P1", "字幕含不可见控制字符",
                    "文本含 NUL 或其它控制字符，可能导致播放器/ASS 渲染异常。",
                    "text_check", 60,
                )
            )
    for left, right in zip(document.cues, document.cues[1:]):
        overlap = left.end_ms - right.start_ms
        if overlap > 120:
            findings.append(
                ReviewFinding(
                    code="timing_overlap",
                    severity="P2",
                    title="相邻字幕时间重叠",
                    reason=f"两条字幕重叠 {overlap} ms，请确认是否应缩短或移动时间码。",
                    cue_ids=(left.cue_id, right.cue_id),
                    start_ms=right.start_ms,
                    end_ms=left.end_ms,
                    field_name="timing",
                    source_text=f"{left.source_text}\n{right.source_text}",
                    translated_text=f"{left.translated_text}\n{right.translated_text}",
                    evidence_source="timing_check",
                    evidence_count=2,
                    score=SEVERITY_BASE["P2"] + 40,
                )
            )
    return findings


def _translation_findings(document: SubtitleDocument) -> list[ReviewFinding]:
    findings: list[ReviewFinding] = []
    exact_span = 0
    for position, cue in enumerate(document.cues):
        source = cue.source_text.strip()
        translated = cue.translated_text.strip()
        if document.expects_translation and source and not translated:
            findings.append(
                _cue_finding(
                    cue, "translation_missing", "P1", "译文缺失",
                    "当前文档包含译文列，但这一行没有中文文本。",
                    "translation_check", 80,
                )
            )
        if source and translated and _normalize_audit_text(source) == _normalize_audit_text(translated):
            findings.append(
                _cue_finding(
                    cue, "translation_not_changed", "P1", "译文与原文相同",
                    "译文没有发生语言转换，可能是回退到原文或角色识别错误。",
                    "translation_check", 90,
                )
            )
        if translated and _kana_ratio(translated) >= 0.45:
            findings.append(
                _cue_finding(
                    cue, "translation_has_kana", "P1", "译文中残留大量假名",
                    "中文行含较高比例日文假名，可能是原文和译文角色颠倒。",
                    "translation_check", 70,
                )
            )
        if REPEATED_PUNCT_RE.search(translated or source):
            findings.append(
                _cue_finding(
                    cue, "repeated_punctuation", "P2", "重复标点异常",
                    "连续重复标点可能是大模型排版残留，也可能是有意强调。",
                    "text_check", 10,
                )
            )
        if _has_unbalanced_pairs(translated):
            findings.append(
                _cue_finding(
                    cue, "unbalanced_quote", "P2", "引号或括号不配对",
                    "文本中的中文/英文引号或括号数量不配对。",
                    "text_check", 20,
                )
            )
        duration = max(1, cue.end_ms - cue.start_ms)
        visible_chars = len(re.sub(r"\s+", "", text_without_ass_tags(translated or source)))
        if visible_chars >= 18 and duration < 1100:
            findings.append(
                _cue_finding(
                    cue, "density_too_high", "P2", "字幕阅读密度过高",
                    f"{visible_chars} 个可见字符落在 {duration} ms 内，人工阅读可能来不及。",
                    "timing_text_check", 50,
                )
            )
        if position and translated:
            previous = document.cues[position - 1]
            if (
                previous.translated_text.strip() == translated
                and _normalize_audit_text(previous.source_text) != _normalize_audit_text(source)
                and min(len(_normalize_audit_text(source)), len(_normalize_audit_text(previous.source_text))) >= 4
            ):
                exact_span += 1
            else:
                exact_span = 0
        else:
            exact_span = 0
        if exact_span == 2:
            span = document.cues[position - 2 : position + 1]
            findings.append(
                ReviewFinding(
                    code="translation_consecutive_duplicate",
                    severity="P2",
                    title="不同原文得到相同译文",
                    reason="连续三条不同原文使用完全相同的译文，可能是翻译串行或批处理重复。",
                    cue_ids=tuple(item.cue_id for item in span),
                    start_ms=span[0].start_ms,
                    end_ms=span[-1].end_ms,
                    field_name="translated_text",
                    translated_text=translated,
                    evidence_source="translation_check",
                    evidence_count=len(span),
                    score=SEVERITY_BASE["P2"] + 70,
                )
            )
            exact_span = 0
    return findings


def _diagnostic_findings(
    document: SubtitleDocument,
    diagnostics: dict[str, Any],
    meta: dict[str, Any],
) -> list[ReviewFinding]:
    if not diagnostics:
        return []
    findings: list[ReviewFinding] = []
    if meta.get("stale"):
        findings.append(
            ReviewFinding(
                code="diagnostics_stale",
                severity="P2",
                title="识别诊断与当前原文不一致",
                reason=(
                    "诊断文件的 source_srt_sha256 与当前原文不同；仍按时间和文本做线索映射，"
                    "但置信度证据可能已过期。"
                ),
                evidence_source="asr_diagnostics",
                score=SEVERITY_BASE["P2"] + 30,
            )
        )
    if meta.get("evidence_source") == "cached-srt-text-only":
        findings.append(
            ReviewFinding(
                code="diagnostics_basic_only",
                severity="P3",
                title="诊断没有原始识别置信度",
                reason="当前诊断来自缓存文本检查，只能发现重复/名单/时长模式，不能证明识别置信度。",
                evidence_source="asr_diagnostics",
                score=SEVERITY_BASE["P3"] + 10,
            )
        )
    records = diagnostics.get("segments")
    if not isinstance(records, list):
        records = diagnostics.get("candidates")
    if not isinstance(records, list):
        return findings
    cue_reasons: dict[str, set[str]] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        reasons = record.get("review_reasons")
        if not isinstance(reasons, list):
            continue
        for cue in _match_record_to_cues(document, record):
            cue_reasons.setdefault(cue.cue_id, set()).update(str(item) for item in reasons if str(item).strip())
    grouped: dict[str, list[SubtitleCue]] = {}
    reason_by_code: dict[str, str] = {}
    for cue in document.cues:
        for reason in cue_reasons.get(cue.cue_id, set()):
            code, _severity, _title = _diagnostic_reason_code(reason)
            grouped.setdefault(code, []).append(cue)
            reason_by_code.setdefault(code, reason)
    cue_order = {cue.cue_id: position for position, cue in enumerate(document.cues)}
    for code, cues in grouped.items():
        unique_cues = sorted({cue.cue_id: cue for cue in cues}.values(), key=lambda item: cue_order[item.cue_id])
        spans: list[list[SubtitleCue]] = []
        for cue in unique_cues:
            if not spans:
                spans.append([cue])
                continue
            previous = spans[-1][-1]
            if cue_order[cue.cue_id] == cue_order[previous.cue_id] + 1 and cue.start_ms - previous.end_ms <= 1500:
                spans[-1].append(cue)
            else:
                spans.append([cue])
        for span in spans:
            reason = reason_by_code[code]
            _code, severity, title = _diagnostic_reason_code(reason)
            evidence_count = len(span)
            findings.append(
                ReviewFinding(
                    code=code,
                    severity=severity,
                    title=title,
                    reason=reason if evidence_count == 1 else f"{reason}（连续 {evidence_count} 条）",
                    cue_ids=tuple(cue.cue_id for cue in span),
                    start_ms=span[0].start_ms,
                    end_ms=span[-1].end_ms,
                    field_name="source_text",
                    source_text=_join_unique(cue.source_text for cue in span),
                    translated_text=_join_unique(cue.translated_text for cue in span),
                    evidence_source="asr_diagnostics",
                    evidence_count=evidence_count,
                    score=_scored(severity, evidence_count, 20),
                )
            )
    return findings


def _cache_findings(document: SubtitleDocument, cache: dict[str, Any]) -> list[ReviewFinding]:
    ambiguous = cache.get("ambiguous_sources")
    if not isinstance(ambiguous, dict):
        return []
    grouped: dict[str, list[SubtitleCue]] = {}
    for cue in document.cues:
        key = _normalize_audit_text(cue.source_text)
        variants = ambiguous.get(key)
        if not key or not isinstance(variants, list) or len(variants) < 2:
            continue
        grouped.setdefault(key, []).append(cue)
    findings: list[ReviewFinding] = []
    for key, cues in grouped.items():
        variants = ambiguous.get(key)
        if not isinstance(variants, list):
            continue
        first = cues[0]
        variant_preview = " / ".join(_preview(str(item), 30) for item in variants[:3])
        findings.append(
            ReviewFinding(
                code="translation_cache_variants",
                severity="P3",
                title="翻译缓存存在多种译文",
                reason=(
                    f"同一原文在缓存中出现 {len(variants)} 种译文：{variant_preview}；"
                    f"当前字幕 {len(cues)} 处复用该原文，缓存命中只证明结果可复用，不证明当前译文正确。"
                ),
                cue_ids=tuple(cue.cue_id for cue in cues),
                start_ms=min(cue.start_ms for cue in cues),
                end_ms=max(cue.end_ms for cue in cues),
                field_name="translated_text",
                scope="source",
                source_text=first.source_text,
                translated_text=first.translated_text,
                evidence_source="translation_cache",
                evidence_count=len(variants),
                score=_scored("P3", len(variants), 10 + min(20, len(cues))),
            )
        )
    return findings


def _trace_findings(document: SubtitleDocument, trace: dict[str, Any]) -> list[ReviewFinding]:
    if not trace:
        return []
    findings: list[ReviewFinding] = []
    calls = trace.get("calls")
    if isinstance(calls, list):
        errors_by_batch: dict[int, list[dict[str, Any]]] = {}
        for call in calls:
            if not isinstance(call, dict) or call.get("event") != "error":
                continue
            try:
                batch = int(call.get("batch") or 0)
            except (TypeError, ValueError):
                continue
            if batch > 0:
                errors_by_batch.setdefault(batch, []).append(call)
        for batch, batch_errors in sorted(errors_by_batch.items()):
            start = (batch - 1) * TRANSLATION_BATCH_SIZE
            span = document.cues[start : start + TRANSLATION_BATCH_SIZE]
            if not span:
                continue
            messages = _join_unique(str(item.get("message") or "")[:240] for item in batch_errors)
            recovered = all(cue.translated_text.strip() for cue in span)
            span_label = f"{span[0].cue_id}–{span[-1].cue_id}（{len(span)} 条）"
            findings.append(
                ReviewFinding(
                    code="translation_api_error",
                    severity="P3" if recovered else "P1",
                    title="翻译批次曾报接口错误但已恢复" if recovered else "翻译批次记录过接口错误",
                    reason=(
                        f"API trace 第 {batch} 批（{span_label}）出现 {len(batch_errors)} 次错误；{messages}"
                        + ("；该批次字幕最终都有译文，错误发生在重试之前。" if recovered else "")
                    ),
                    cue_ids=tuple(cue.cue_id for cue in span),
                    start_ms=span[0].start_ms,
                    end_ms=span[-1].end_ms,
                    field_name="translated_text",
                    scope="batch",
                    source_text=_preview(span[0].source_text),
                    translated_text=_preview(span[0].translated_text),
                    evidence_source="api_trace",
                    evidence_count=len(batch_errors),
                    score=_scored("P3" if recovered else "P1", len(batch_errors), 10 if recovered else 50),
                )
            )
    if str(trace.get("status") or "").casefold() == "failed":
        findings.append(
            ReviewFinding(
                code="translation_trace_failed",
                severity="P2",
                title="翻译任务追踪以失败结束",
                reason=str(trace.get("final_error") or "API trace 的 status=failed，请结合缓存与失败批次复核。")[:500],
                evidence_source="api_trace",
                score=SEVERITY_BASE["P2"] + 60,
            )
        )
    if int(trace.get("lyric_gap_warnings") or 0) > 0 or int(trace.get("lyric_alignment_warnings") or 0) > 0:
        findings.append(
            ReviewFinding(
                code="translation_alignment_warning",
                severity="P2",
                title="翻译追踪记录了歌词对齐警告",
                reason=(
                    f"lyric_gap_warnings={int(trace.get('lyric_gap_warnings') or 0)}, "
                    f"lyric_alignment_warnings={int(trace.get('lyric_alignment_warnings') or 0)}。"
                ),
                evidence_source="api_trace",
                score=SEVERITY_BASE["P2"] + 80,
            )
        )
    details = trace.get("lyric_gap_details")
    if isinstance(details, list):
        by_index = {cue.index: cue for cue in document.cues}
        for detail in details:
            if not isinstance(detail, dict):
                continue
            try:
                cue = by_index.get(int(detail.get("cue_index") or 0))
            except (TypeError, ValueError):
                cue = None
            if cue is None:
                continue
            findings.append(
                _cue_finding(
                    cue, "translation_opening_gap", "P2", "疑似开头歌词整体顺移",
                    "参考歌词首句未识别，当前字幕从后续句开始；需结合音频确认时间轴。",
                    "api_trace", 100,
                )
            )
    requested = str(trace.get("requested_model") or trace.get("configured_model") or "").strip()
    returned_models = trace.get("returned_models")
    if requested and isinstance(returned_models, list):
        unexpected = [str(item) for item in returned_models if str(item).strip() and str(item) != requested]
        if unexpected:
            findings.append(
                ReviewFinding(
                    code="translation_model_mismatch",
                    severity="P3",
                    title="翻译服务返回了不同模型名",
                    reason=f"请求 {requested}，实际返回 {', '.join(unexpected)}；请确认服务路由。",
                    evidence_source="api_trace",
                    score=SEVERITY_BASE["P3"] + 30,
                )
            )
    return findings


def _load_diagnostics(path: Path | None, source_path: Path | None) -> tuple[dict[str, Any], dict[str, Any]]:
    if path is None or not path.is_file():
        return {}, {"available": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        return {}, {"available": True, "valid": False, "error": str(exc), "path": str(path)}
    if not isinstance(data, dict):
        return {}, {"available": True, "valid": False, "error": "JSON 顶层不是对象", "path": str(path)}
    source_hash = data.get("source_srt_sha256")
    current_hash = sha256_file(source_path) if source_path and source_path.is_file() else ""
    return data, {
        "available": True,
        "valid": True,
        "path": str(path),
        "policy": str(data.get("policy") or ""),
        "evidence_source": str(data.get("evidence_source") or ""),
        "source_srt_sha256": str(source_hash or ""),
        "current_source_sha256": current_hash,
        "stale": bool(source_hash and current_hash and str(source_hash) != current_hash),
        "summary": data.get("summary") if isinstance(data.get("summary"), dict) else {},
    }


def _load_translation_cache(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {"available": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        return {"available": True, "valid": False, "error": str(exc), "path": str(path)}
    if not isinstance(data, dict):
        return {"available": True, "valid": False, "error": "缓存顶层不是对象", "path": str(path)}
    variants_by_source: dict[str, set[str]] = {}
    warnings: list[str] = []
    pair_count = 0
    valid_batches = 0
    invalid_batches = 0
    for key, payload in data.items():
        if not isinstance(payload, str) or not payload.strip():
            invalid_batches += 1
            continue
        try:
            parsed = _parse_srt_content(payload, path=path, newline="\n")
        except ValueError:
            invalid_batches += 1
            warnings.append(f"缓存键 {str(key)[:12]} 的 SRT 无法解析。")
            continue
        valid_batches += 1
        for cue in parsed.cues:
            source_key = _normalize_audit_text(cue.source_text)
            translated = cue.translated_text.strip()
            if not source_key or not translated:
                continue
            pair_count += 1
            variants_by_source.setdefault(source_key, set()).add(translated)
    ambiguous = {
        source: sorted(variants)
        for source, variants in variants_by_source.items()
        if len(variants) > 1
    }
    invalid_keys = [str(key) for key in data if not MD5_RE.match(str(key))]
    if invalid_keys:
        warnings.append(f"发现 {len(invalid_keys)} 个非 MD5 缓存键。")
    return {
        "available": True,
        "valid": True,
        "path": str(path),
        "batch_count": len(data),
        "valid_batch_count": valid_batches,
        "invalid_batch_count": invalid_batches,
        "pair_count": pair_count,
        "ambiguous_source_count": len(ambiguous),
        "ambiguous_sources": ambiguous,
        "warnings": warnings[:20],
    }


def _load_api_trace(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {"available": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        return {"available": True, "valid": False, "error": str(exc), "path": str(path)}
    if not isinstance(data, dict):
        return {"available": True, "valid": False, "error": "追踪顶层不是对象", "path": str(path)}
    result = dict(data)
    result["available"] = True
    result["valid"] = True
    result["path"] = str(path)
    return result


def _match_record_to_cues(document: SubtitleDocument, record: dict[str, Any]) -> list[SubtitleCue]:
    try:
        index = int(record.get("index") or 0)
    except (TypeError, ValueError):
        index = 0
    text = str(record.get("text") or "").strip()
    normalized = _normalize_audit_text(text)
    for cue in document.cues:
        if cue.index == index and (
            not normalized
            or not cue.source_text
            or _similar_text(normalized, _normalize_audit_text(cue.source_text)) >= 0.45
        ):
            return [cue]
    try:
        start_ms = int(round(float(record.get("start") or 0) * 1000))
        end_ms = int(round(float(record.get("end") or 0) * 1000))
    except (TypeError, ValueError):
        return []
    candidates = []
    for cue in document.cues:
        overlap = max(0, min(end_ms, cue.end_ms) - max(start_ms, cue.start_ms))
        if overlap > 0:
            candidates.append((overlap, cue))
    if not candidates:
        return []
    candidates.sort(key=lambda item: item[0], reverse=True)
    best_overlap, best = candidates[0]
    if normalized and best.source_text and _similar_text(normalized, _normalize_audit_text(best.source_text)) < 0.35:
        if len(candidates) > 1 or best_overlap < max(1, (end_ms - start_ms) // 2):
            return []
    return [best]


def _diagnostic_reason_code(reason: str) -> tuple[str, str, str]:
    if "没有清晰人声" in reason:
        return "asr_no_speech", "P1", "ASR 判断可能没有人声"
    if "把握较低" in reason:
        return "asr_low_confidence", "P1", "ASR 文字置信度低"
    if "重复度异常" in reason:
        return "asr_compression", "P1", "ASR 压缩比异常"
    if "制作名单" in reason:
        return "asr_credit_metadata", "P1", "疑似制作名单幻觉"
    if "孤立单字" in reason:
        return "asr_isolated_char", "P2", "孤立单字可能截断"
    if "持续" in reason and "秒" in reason:
        return "asr_long_cue", "P1", "ASR 长段吞并人声"
    if "同一句连续出现" in reason:
        return "asr_repeated_text", "P1", "ASR 同一句连续重复"
    if "高度相似" in reason:
        return "asr_adjacent_duplicate", "P2", "相邻字幕高度相似"
    if "短口头语" in reason:
        return "asr_generic_phrase", "P2", "器乐段疑似口头语幻觉"
    return "asr_review", "P2", "ASR 建议人工复听"


def _render_document(document: SubtitleDocument) -> str:
    if document.format == "srt":
        blocks = []
        for cue in document.cues:
            index_text = str(cue.raw.get("index_text") or cue.index)
            time_line = f"{format_srt_ms(cue.start_ms)} --> {format_srt_ms(cue.end_ms)}"
            blocks.append("\n".join([index_text, time_line, *_compose_srt_lines(cue)]))
        return "\n\n".join(blocks) + "\n"
    if document.format == "ass":
        lines = list(document.raw.get("lines") or [])
        for cue in document.cues:
            line_index = int(cue.raw.get("line_index", -1))
            if line_index < 0 or line_index >= len(lines):
                continue
            event_format = list(cue.raw.get("event_format") or [])
            parts = list(cue.raw.get("parts") or [])
            field_map = {name.casefold(): index for index, name in enumerate(event_format)}
            if "start" in field_map:
                parts[field_map["start"]] = format_ass_ms(cue.start_ms)
            if "end" in field_map:
                parts[field_map["end"]] = format_ass_ms(cue.end_ms)
            text_position = int(cue.raw.get("text_position", len(parts) - 1))
            parts[text_position] = _compose_ass_text(cue)
            lines[line_index] = f"{cue.raw.get('prefix', 'Dialogue')}: " + ",".join(parts)
        newline = str(document.raw.get("newline") or "\n")
        return newline.join(lines) + newline
    if document.format == "tsv":
        header = list(document.raw.get("header") or [])
        header_map = {name.casefold(): index for index, name in enumerate(header)}
        source_col = _first_existing(header_map, "source", "source_text", "jp", "japanese")
        translated_col = _first_existing(header_map, "translated", "translated_text", "zh", "chinese", "translation")
        start_col = _first_existing(header_map, "start", "start_ms", "start_time")
        end_col = _first_existing(header_map, "end", "end_ms", "end_time")
        rows = [header]
        for cue in document.cues:
            row = list(cue.raw.get("row") or [""] * len(header))
            row.extend([""] * max(0, len(header) - len(row)))
            if source_col is not None:
                row[source_col] = cue.source_text
            if translated_col is not None:
                row[translated_col] = cue.translated_text
            if start_col is not None:
                row[start_col] = _format_tsv_time(cue.start_ms, "ms" in header[start_col].casefold())
            if end_col is not None:
                row[end_col] = _format_tsv_time(cue.end_ms, "ms" in header[end_col].casefold())
            rows.append(row)
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, delimiter="\t", quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
        writer.writerows(rows)
        return stream.getvalue()
    raise ValueError(f"无法回写字幕格式: {document.format}")


def _compose_srt_lines(cue: SubtitleCue) -> list[str]:
    original = list(cue.raw.get("text_lines") or [])
    source_indices = [index for index in (cue.raw.get("source_line_indices") or []) if 0 <= index < len(original)]
    translated_indices = [index for index in (cue.raw.get("translated_line_indices") or []) if 0 <= index < len(original)]
    source_lines = cue.source_text.splitlines() if cue.source_text else []
    translated_lines = cue.translated_text.splitlines() if cue.translated_text else []
    if translated_lines and not translated_indices and len(original) == 2 and len(source_indices) == 1:
        translated_indices = [1 - source_indices[0]]
    role_indices = set(source_indices) | set(translated_indices)
    if not role_indices:
        return [*source_lines, *translated_lines]
    first_slot = min(role_indices)
    if source_indices and translated_indices:
        source_first = min(source_indices) < min(translated_indices)
    else:
        source_first = bool(source_indices)
    role_lines = [*source_lines, *translated_lines] if source_first else [*translated_lines, *source_lines]
    result: list[str] = []
    inserted = False
    for index, line in enumerate(original):
        if index == first_slot:
            result.extend(role_lines)
            inserted = True
        if index in role_indices:
            continue
        result.append(line)
    if not inserted:
        result.extend(role_lines)
    return [line for line in result if line.strip()]


def _compose_ass_text(cue: SubtitleCue) -> str:
    original = list(cue.raw.get("groups") or [])
    source_indices = [index for index in (cue.raw.get("source_group_indices") or []) if 0 <= index < len(original)]
    translated_indices = [index for index in (cue.raw.get("translated_group_indices") or []) if 0 <= index < len(original)]
    source_new = cue.source_text.splitlines() if cue.source_text else []
    translated_new = cue.translated_text.splitlines() if cue.translated_text else []
    if translated_new and not translated_indices and len(original) == 2 and len(source_indices) == 1:
        translated_indices = [1 - source_indices[0]]
    if source_indices:
        prefix = _leading_ass_tags(original[min(source_indices)])
        source_new = [prefix + line for line in source_new]
    if translated_indices:
        prefix = _leading_ass_tags(original[min(translated_indices)])
        translated_new = [prefix + line for line in translated_new]
    role_indices = set(source_indices) | set(translated_indices)
    if not role_indices:
        groups = [*source_new, *translated_new]
    else:
        first_slot = min(role_indices)
        source_first = (
            min(source_indices) < min(translated_indices)
            if source_indices and translated_indices
            else bool(source_indices)
        )
        role_groups = [*source_new, *translated_new] if source_first else [*translated_new, *source_new]
        groups = []
        inserted = False
        for index, group in enumerate(original):
            if index == first_slot:
                groups.extend(role_groups)
                inserted = True
            if index in role_indices:
                continue
            groups.append(group)
        if not inserted:
            groups.extend(role_groups)
    return "\\N".join(group.strip() for group in groups if group.strip())


def _leading_ass_tags(text: str) -> str:
    match = re.match(r"^(?:\{[^}]*\})+", str(text or ""))
    return match.group(0) if match else ""


def _split_bilingual_lines(lines: Sequence[str]) -> tuple[str, str, list[int], list[int]]:
    if not lines:
        return "", "", [], []
    kana_indices = [index for index, line in enumerate(lines) if KANA_RE.search(text_without_ass_tags(line))]
    if len(lines) == 2 and len(kana_indices) == 1:
        other = 1 - kana_indices[0]
        translated_indices = [other] if HAN_RE.search(text_without_ass_tags(lines[other])) else []
        source_text = lines[kana_indices[0]].strip()
        translated_text = lines[other].strip() if translated_indices else ""
        return source_text, translated_text, kana_indices, translated_indices
    classifications = [_classify_subtitle_line(line) for line in lines]
    source_indices = [index for index, role in enumerate(classifications) if role == "source"]
    translated_indices = [index for index, role in enumerate(classifications) if role == "translated"]
    if not translated_indices and len(lines) > 1 and source_indices:
        translated_indices = [index for index in range(len(lines)) if index not in source_indices]
    source_text = "\n".join(lines[index].strip() for index in source_indices if lines[index].strip())
    translated_text = "\n".join(lines[index].strip() for index in translated_indices if lines[index].strip())
    return source_text, translated_text, source_indices, translated_indices


def _classify_subtitle_line(text: str) -> str:
    clean = text_without_ass_tags(text).strip()
    if not clean:
        return "empty"
    kana = len(KANA_RE.findall(clean))
    han = len(HAN_RE.findall(clean))
    if _kana_ratio(clean) >= 0.25:
        return "source"
    if kana and han >= 2 and han >= kana * 3:
        # Chinese lines keep Japanese names or quoted terms such as "聖児さん".
        return "translated"
    if kana:
        return "source"
    if _looks_chinese(clean):
        return "translated"
    return "source"


def _ass_text_groups(raw_text: str) -> list[str]:
    groups = re.split(r"(?:\\N|\\n|\r?\n)", raw_text)
    groups = [group for group in groups if group.strip()]
    return groups or ([raw_text] if raw_text.strip() else [])


def _choose_ass_groups(groups: Sequence[str]) -> tuple[list[str], list[str]]:
    source_indices, translated_indices = _choose_ass_group_indices(groups)
    return [groups[index] for index in source_indices], [groups[index] for index in translated_indices]


def _choose_ass_group_indices(groups: Sequence[str]) -> tuple[list[int], list[int]]:
    kana_indices = [index for index, group in enumerate(groups) if KANA_RE.search(text_without_ass_tags(group))]
    if len(groups) == 2 and len(kana_indices) == 1:
        other = 1 - kana_indices[0]
        translated_indices = [other] if HAN_RE.search(text_without_ass_tags(groups[other])) else []
        return kana_indices, translated_indices
    roles = [_classify_subtitle_line(group) for group in groups]
    source_indices = [index for index, role in enumerate(roles) if role == "source"]
    translated_indices = [index for index, role in enumerate(roles) if role == "translated"]
    if not translated_indices and len(groups) > 1 and source_indices:
        translated_indices = [index for index in range(len(groups)) if index not in source_indices]
    return source_indices, translated_indices


def _join_group_text(groups: Sequence[str]) -> str:
    cleaned = [text_without_ass_tags(group).strip() for group in groups]
    return "\n".join(group for group in cleaned if group)


def _join_unique(values: Iterable[str]) -> str:
    return "\n".join(dict.fromkeys(value.strip() for value in values if value and value.strip()))


def _preview(text: str, limit: int = 80) -> str:
    clean = " / ".join(line.strip() for line in str(text or "").splitlines() if line.strip())
    return clean if len(clean) <= limit else clean[:limit].rstrip() + "…"


def _first_existing(header_map: dict[str, int], *names: str) -> int | None:
    for name in names:
        if name.casefold() in header_map:
            return header_map[name.casefold()]
    return None


def _parse_tsv_time(value: str, *, millisecond_column: bool) -> int:
    text = str(value or "").strip()
    if not text:
        raise ValueError("empty time")
    if ":" not in text:
        number = float(text)
        return int(round(number if millisecond_column else number * 1000))
    return timestamp_to_ms(text)


def _format_tsv_time(value: int, millisecond_column: bool) -> str:
    return str(int(value)) if millisecond_column else format_srt_ms(value)


def _resolve_review_dir(input_file: Path, output_dir: str | Path | None) -> Path:
    if output_dir:
        target = Path(output_dir).expanduser().resolve()
    else:
        parent = input_file.parent
        target = parent.parent / "review" if parent.name.casefold() == "subtitles" else parent / "review"
    if target == input_file or target.is_file():
        raise ValueError(f"输出目录无效或指向字幕文件: {target}")
    return target


def _guess_diagnostics_path(source_path: Path | None) -> Path | None:
    if source_path is None:
        return None
    return source_path.with_name(f"{source_path.stem}_识别诊断.json")


def _guess_sidecar_path(base_path: Path, suffix: str) -> Path:
    return base_path.with_name(f"{base_path.stem}{suffix}")


def _resolve_optional_input(explicit: str | Path | None, guessed: Path | None) -> tuple[Path | None, bool]:
    if explicit:
        path = Path(explicit).expanduser().resolve()
        return (path if path.is_file() else None), False
    if guessed is not None and guessed.is_file():
        return guessed.resolve(), True
    return None, False


def _write_findings_tsv(path: Path, findings: Sequence[ReviewFinding]) -> None:
    headers = (
        "severity", "score", "code", "scope", "title", "cue_ids", "start", "end",
        "field", "source_text", "translated_text", "evidence_source",
        "evidence_count", "reason",
    )
    rows = [
        (
            item.severity,
            item.score,
            item.code,
            item.scope,
            item.title,
            ",".join(item.cue_ids),
            format_srt_ms(item.start_ms) if item.start_ms is not None else "",
            format_srt_ms(item.end_ms) if item.end_ms is not None else "",
            item.field_name,
            item.source_text,
            item.translated_text,
            item.evidence_source,
            item.evidence_count,
            item.reason,
        )
        for item in findings
    ]
    _write_tsv_atomic(path, headers, rows, excel_safe=True)


def _write_diff_tsv(path: Path, revision: str, changes: Sequence[RevisionChange]) -> None:
    headers = (
        "revision", "cue_id", "index", "field", "old_start", "new_start",
        "old_end", "new_end", "old_text", "new_text", "reason_code",
        "reason", "char_diff",
    )
    rows = [
        (
            revision,
            item.cue_id,
            item.index,
            item.field_name,
            item.old_start,
            item.new_start,
            item.old_end,
            item.new_end,
            item.old_text,
            item.new_text,
            item.reason_code,
            item.reason,
            item.char_diff,
        )
        for item in changes
    ]
    _write_tsv_atomic(path, headers, rows, excel_safe=True)


def _cue_label(cue_ids: Sequence[str], limit: int = 3) -> str:
    if not cue_ids:
        return ""
    if len(cue_ids) <= limit:
        return ", ".join(cue_ids)
    return f"{cue_ids[0]}–{cue_ids[-1]}（{len(cue_ids)} 条）"


def _scope_badge(scope: str) -> str:
    labels = {"batch": "批次级", "source": "同源聚合"}
    label = labels.get(scope)
    return f"<span class='scope'>{label}</span>" if label else ""


def _write_findings_html(
    path: Path,
    findings: Sequence[ReviewFinding],
    coverage: dict[str, Any],
    input_file: Path,
) -> None:
    counts = {severity: sum(1 for item in findings if item.severity == severity) for severity in SEVERITY_ORDER}
    body_rows = []
    for item in findings:
        time_code = ""
        if item.start_ms is not None:
            time_code = f"{format_srt_ms(item.start_ms)} → {format_srt_ms(item.end_ms or item.start_ms)}"
        cue_label = _cue_label(item.cue_ids)
        scope_badge = _scope_badge(item.scope)
        body_rows.append(
            "<tr>"
            f"<td><span class='sev {item.severity.lower()}'>{html.escape(item.severity)}</span></td>"
            f"<td class='num'>{item.score}</td>"
            f"<td class='mono'>{html.escape(time_code)}</td>"
            f"<td class='mono'>{html.escape(cue_label)}</td>"
            f"<td><strong>{html.escape(item.title)}</strong>{scope_badge}"
            f"<div class='code'>{html.escape(item.code)}</div></td>"
            f"<td class='text'>{_nl(html.escape(item.source_text))}</td>"
            f"<td class='text'>{_nl(html.escape(item.translated_text))}</td>"
            f"<td>{html.escape(item.reason)}<div class='evidence'>{html.escape(item.evidence_source)} · "
            f"evidence={item.evidence_count}</div></td>"
            "</tr>"
        )
    coverage_rows = "".join(
        f"<dt>{html.escape(str(key))}</dt><dd>{html.escape(_short_json(value))}</dd>"
        for key, value in coverage.items()
        if key not in {"translation_cache", "api_trace", "diagnostics"}
    )
    body = f"""
    <header>
      <div>
        <p class="eyebrow">UTASYNC SUBTITLE REVALIDATION</p>
        <h1>字幕可疑行清单</h1>
        <p class="subtitle">{html.escape(input_file.name)} · {len(findings)} 条发现 · 只读扫描</p>
      </div>
      <div class="scoreboard">
        <div><b>{counts['P0']}</b><span>P0</span></div>
        <div><b>{counts['P1']}</b><span>P1</span></div>
        <div><b>{counts['P2']}</b><span>P2</span></div>
        <div><b>{counts['P3']}</b><span>P3</span></div>
      </div>
    </header>
    <section class="panel">
      <h2>扫描范围</h2>
      <dl class="coverage">{coverage_rows}</dl>
    </section>
    <section class="panel table-panel">
      <table>
        <thead><tr><th>级别</th><th>分数</th><th>时间码</th><th>Cue</th><th>风险</th><th>原文</th><th>译文</th><th>原因</th></tr></thead>
        <tbody>{''.join(body_rows) or '<tr><td colspan="8" class="empty">未发现可疑行。</td></tr>'}</tbody>
      </table>
    </section>
    """
    _write_text_atomic(path, _html_document("字幕二次校验报告", body), encoding="utf-8")


def _write_diff_html(
    path: Path,
    revision: str,
    changes: Sequence[RevisionChange],
    input_file: Path,
    reviewed_file: Path,
) -> None:
    rows = []
    for item in changes:
        rows.append(
            "<tr>"
            f"<td class='mono'>{html.escape(item.cue_id)}</td>"
            f"<td>{html.escape(item.field_name)}</td>"
            f"<td class='mono'>{html.escape(item.old_start)}<br>→ {html.escape(item.new_start)}</td>"
            f"<td class='mono'>{html.escape(item.old_end)}<br>→ {html.escape(item.new_end)}</td>"
            f"<td class='text'>{_nl(html.escape(item.old_text))}</td>"
            f"<td class='text'>{_nl(html.escape(item.new_text))}</td>"
            f"<td class='text diff'>{_character_diff_html(item.char_ops)}</td>"
            f"<td><strong>{html.escape(item.reason_code)}</strong><div>{html.escape(item.reason)}</div></td>"
            "</tr>"
        )
    body = f"""
    <header>
      <div>
        <p class="eyebrow">UTASYNC SUBTITLE REVISION AUDIT</p>
        <h1>字幕修改前后对比</h1>
        <p class="subtitle">revision {html.escape(revision)} · {len(changes)} 处改动</p>
      </div>
      <div class="filepair">
        <span>输入</span><code>{html.escape(input_file.name)}</code>
        <span>校对副本</span><code>{html.escape(reviewed_file.name)}</code>
      </div>
    </header>
    <section class="panel table-panel">
      <table>
        <thead><tr><th>Cue</th><th>字段</th><th>开始时间</th><th>结束时间</th><th>旧文</th><th>新文</th><th>字符级差异</th><th>原因</th></tr></thead>
        <tbody>{''.join(rows) or '<tr><td colspan="8" class="empty">本次没有实际改动。</td></tr>'}</tbody>
      </table>
    </section>
    <section class="panel note">
      <strong>安全边界</strong>
      <p>原字幕、ASS、翻译缓存、识别诊断与压制流程均未修改。本页对应的字幕文件是独立校对副本。</p>
    </section>
    """
    _write_text_atomic(path, _html_document("字幕修改对比", body), encoding="utf-8")


def _html_document(title: str, body: str) -> str:
    css = """
:root{color-scheme:dark;--bg:#0b0f14;--panel:#121922;--line:#263241;--text:#e9eef5;--muted:#93a1b3;--p0:#ff5f68;--p1:#ff9f43;--p2:#e8cf5b;--p3:#65c7f7;--green:#55d68b}
*{box-sizing:border-box}body{margin:0;background:linear-gradient(180deg,#0b0f14,#101722 42%,#0b0f14);color:var(--text);font:14px/1.55 "Microsoft YaHei","Segoe UI",sans-serif}
header{display:flex;justify-content:space-between;align-items:flex-end;gap:28px;padding:34px 38px 26px;border-bottom:1px solid var(--line);background:#0e141c}
h1{margin:4px 0 5px;font-size:28px;letter-spacing:0}h2{margin:0 0 16px;font-size:16px}p{margin:0}
.eyebrow{color:var(--green);font:700 11px/1.2 Consolas,monospace;letter-spacing:1.6px}.subtitle{color:var(--muted)}
.scoreboard{display:flex;gap:8px}.scoreboard div{min-width:58px;padding:8px 10px;border:1px solid var(--line);border-radius:6px;background:#141d28;text-align:center}
.scoreboard b{display:block;font:700 22px/1.1 Consolas,monospace}.scoreboard span{color:var(--muted);font:700 10px/1.4 Consolas,monospace}
.panel{margin:20px 28px;padding:20px;border:1px solid var(--line);border-radius:8px;background:var(--panel)}.table-panel{padding:0;overflow:auto}
table{width:100%;border-collapse:collapse;min-width:1120px}th{position:sticky;top:0;z-index:1;padding:11px 10px;background:#17212c;color:#b9c6d6;text-align:left;font-size:11px;border-bottom:1px solid var(--line)}
td{padding:11px 10px;border-bottom:1px solid #202b38;vertical-align:top}tr:hover td{background:#151f2b}
.text{white-space:pre-wrap;word-break:break-word;max-width:340px}.mono,.code,.evidence{font-family:Consolas,monospace}.mono{white-space:nowrap;font-size:12px}
.code,.evidence{color:var(--muted);font-size:10px;margin-top:3px}.num{font:700 12px Consolas,monospace}
.sev{display:inline-block;min-width:30px;padding:2px 6px;border-radius:4px;text-align:center;font:700 11px Consolas,monospace;color:#080b10}
.sev.p0{background:var(--p0)}.sev.p1{background:var(--p1)}.sev.p2{background:var(--p2)}.sev.p3{background:var(--p3)}
del{background:#4c2027;color:#ffc0c5;text-decoration:line-through}ins{background:#17432c;color:#bff3d2;text-decoration:none}
.empty{padding:32px;text-align:center;color:var(--muted)}.coverage{display:grid;grid-template-columns:minmax(180px,260px) 1fr;gap:8px 18px;margin:0}
.coverage dt{color:var(--muted);overflow-wrap:anywhere}.coverage dd{margin:0;overflow-wrap:anywhere}
.filepair{display:grid;grid-template-columns:auto minmax(140px,1fr);gap:5px 12px;color:var(--muted)}.filepair code{color:var(--text)}
.note strong{color:var(--green)}.note p{margin-top:6px;color:var(--muted)}
@media(max-width:760px){header{align-items:flex-start;flex-direction:column;padding:24px 18px}.panel{margin:14px}.coverage{grid-template-columns:1fr}}
"""
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{html.escape(title)}</title><style>{css}</style></head>"
        f"<body>{body}</body></html>"
    )


def _character_diff_html(ops: Sequence[dict[str, Any]]) -> str:
    parts = []
    for op in ops:
        kind = str(op.get("op") or "")
        old = html.escape(str(op.get("old") or ""))
        new = html.escape(str(op.get("new") or ""))
        if kind == "equal":
            parts.append(old)
        elif kind == "delete":
            parts.append(f"<del>{old}</del>")
        elif kind == "insert":
            parts.append(f"<ins>{new}</ins>")
        else:
            parts.append(f"<del>{old}</del><ins>{new}</ins>")
    return "".join(parts)


def _cue_finding(
    cue: SubtitleCue,
    code: str,
    severity: str,
    title: str,
    reason: str,
    evidence_source: str,
    extra_score: int = 0,
) -> ReviewFinding:
    return ReviewFinding(
        code=code,
        severity=severity,
        title=title,
        reason=reason,
        cue_ids=(cue.cue_id,),
        start_ms=cue.start_ms,
        end_ms=cue.end_ms,
        field_name="project",
        source_text=cue.source_text,
        translated_text=cue.translated_text,
        evidence_source=evidence_source,
        evidence_count=1,
        score=_scored(severity, 1, extra_score),
    )


def _scored(severity: str, evidence_count: int, extra_score: int = 0) -> int:
    evidence_bonus = int(round(18 * math.log2(max(1, evidence_count) + 1)))
    return SEVERITY_BASE.get(severity, 0) + evidence_bonus + max(0, int(extra_score))


def _field_value(cue: SubtitleCue, field_name: str) -> str:
    if field_name == "source_text":
        return cue.source_text
    if field_name == "translated_text":
        return cue.translated_text
    if field_name == "start":
        return format_srt_ms(cue.start_ms)
    if field_name == "end":
        return format_srt_ms(cue.end_ms)
    raise ValueError(f"不支持的字段: {field_name}")


def _finding_to_dict(item: ReviewFinding) -> dict[str, Any]:
    return {
        "code": item.code,
        "severity": item.severity,
        "title": item.title,
        "reason": item.reason,
        "cue_ids": list(item.cue_ids),
        "start_ms": item.start_ms,
        "end_ms": item.end_ms,
        "field": item.field_name,
        "scope": item.scope,
        "source_text": item.source_text,
        "translated_text": item.translated_text,
        "evidence_source": item.evidence_source,
        "evidence_count": item.evidence_count,
        "score": item.score,
    }


def text_without_ass_tags(text: str) -> str:
    return ASS_TAG_RE.sub("", str(text or ""))


def _kana_ratio(text: str) -> float:
    clean = text_without_ass_tags(text)
    japanese = len(KANA_RE.findall(clean))
    han = len(HAN_RE.findall(clean))
    ascii_letters = len(re.findall(r"[A-Za-z]", clean))
    denominator = japanese + han + ascii_letters
    return japanese / denominator if denominator else 0.0


def _looks_chinese(text: str) -> bool:
    clean = text_without_ass_tags(text).strip()
    if not clean or KANA_RE.search(clean):
        return False
    markers = "的了是在我你他她它这那吗吧着过就也还很们把被给没到说么为与和及"
    marker_count = sum(1 for char in clean if char in markers)
    punctuation_count = sum(1 for char in clean if char in "，。！？；：、“”‘’（）")
    return marker_count >= 1 or punctuation_count >= 1


def _normalize_audit_text(text: str) -> str:
    return re.sub(r"[\W_]+", "", text_without_ass_tags(text or ""), flags=re.UNICODE).casefold()


def _similar_text(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    return difflib.SequenceMatcher(None, left, right, autojunk=False).ratio()


def _has_unbalanced_pairs(text: str) -> bool:
    pairs = (("“", "”"), ("「", "」"), ("『", "』"), ("（", "）"), ("(", ")"), ("[", "]"), ("【", "】"))
    return any(text.count(left) != text.count(right) for left, right in pairs)


def _safe_stem(stem: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", stem).strip(" .")
    return cleaned or "subtitle"


def _write_tsv_atomic(
    path: Path,
    headers: Sequence[str],
    rows: Iterable[Sequence[object]],
    *,
    excel_safe: bool,
) -> None:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter="\t", quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    writer.writerow([_excel_guard(value) if excel_safe else value for value in headers])
    for row in rows:
        writer.writerow([_excel_guard(value) if excel_safe else value for value in row])
    _write_text_atomic(path, stream.getvalue(), encoding="utf-8-sig")


def _excel_guard(value: object) -> object:
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    _write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_text_atomic(path: Path, content: str, *, encoding: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temp.write_text(content, encoding=encoding, newline="")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _nl(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def _short_json(value: object) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))[:600]
    return str(value)

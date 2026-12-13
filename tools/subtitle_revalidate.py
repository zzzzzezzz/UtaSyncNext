"""CLI for read-only subtitle revalidation and audited revision copies."""

from __future__ import annotations

import argparse
import os
import sys
import webbrowser
from pathlib import Path


NEXT_ROOT = Path(__file__).resolve().parents[1]
if str(NEXT_ROOT) not in sys.path:
    sys.path.insert(0, str(NEXT_ROOT))

from core.subtitle_revalidation import apply_review_edits, scan_task  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="UtaSyncNext 字幕二次校验：只生成风险报告、校对表和独立修订副本，不原地覆盖。"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="读取字幕、诊断、翻译缓存与 API trace，生成风险清单")
    _add_common_paths(scan)
    scan.add_argument("--diagnostics", help="识别诊断 JSON；省略时按原文 SRT 自动查找")
    scan.add_argument("--translation-cache", help="翻译缓存 JSON；省略时自动查找 *_翻译缓存.json")
    scan.add_argument("--api-trace", help="翻译 API trace JSON；省略时自动查找 *_api_trace.json")
    scan.add_argument("--format", default="auto", choices=("auto", "srt", "ass", "tsv"))
    scan.add_argument("--open-report", action="store_true", help="生成后打开 HTML 风险报告")

    apply = sub.add_parser("apply", help="按校对表生成独立修订副本与前后对比报告")
    _add_common_paths(apply)
    apply.add_argument("--edits", required=True, help="由 scan 生成并编辑后的校对表 TSV")
    apply.add_argument("--format", default="auto", choices=("auto", "srt", "ass", "tsv"))
    apply.add_argument("--publish-dir", help="再把校对版复制一份到该目录（压制只读 subtitles 目录）")
    apply.add_argument("--open-report", action="store_true", help="生成后打开 HTML 修改对比")

    args = parser.parse_args(argv)
    try:
        if args.command == "scan":
            result = scan_task(
                args.input,
                source_path=args.source,
                diagnostics_path=args.diagnostics,
                translation_cache_path=args.translation_cache,
                api_trace_path=args.api_trace,
                output_dir=args.output_dir,
                format_hint=args.format,
            )
            counts = {level: sum(1 for item in result.findings if item.severity == level) for level in ("P0", "P1", "P2", "P3")}
            print(
                f"findings={len(result.findings)} "
                f"P0={counts['P0']} P1={counts['P1']} P2={counts['P2']} P3={counts['P3']}"
            )
            print(f"findings_tsv={result.findings_tsv}")
            print(f"findings_html={result.findings_html}")
            print(f"findings_json={result.findings_json}")
            print(f"review_tsv={result.review_tsv}")
            if args.open_report:
                _open_path(result.findings_html)
            return 0

        result = apply_review_edits(
            args.input,
            args.edits,
            output_dir=args.output_dir,
            source_path=args.source,
            format_hint=args.format,
            publish_dir=args.publish_dir,
        )
        print(f"revision={result.revision} changes={len(result.changes)}")
        print(f"reviewed_file={result.reviewed_file}")
        if result.published_file:
            print(f"published_file={result.published_file}")
        print(f"diff_tsv={result.diff_tsv}")
        print(f"diff_html={result.diff_html}")
        if args.open_report:
            _open_path(result.diff_html)
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


def _add_common_paths(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--input", required=True, help="SRT/ASS/TSV 字幕文件")
    parser.add_argument("--source", help="可选原文 SRT；用于补全译文文件缺失的日文列")
    parser.add_argument("--output-dir", help="报告与副本目录；默认 output/<任务>/review 或字幕旁 review")


def _open_path(path: Path) -> None:
    if hasattr(os, "startfile"):
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        webbrowser.open(path.as_uri())


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import csv
import hashlib
import json
import sys
import tempfile
from pathlib import Path


NEXT_ROOT = Path(__file__).resolve().parents[1]
if str(NEXT_ROOT) not in sys.path:
    sys.path.insert(0, str(NEXT_ROOT))

from core.asr_diagnostics import build_asr_diagnostics  # noqa: E402
from core.subtitle_revalidation import (  # noqa: E402
    apply_review_edits,
    base_fingerprint,
    pair_source_text,
    parse_ass,
    parse_srt,
    parse_tsv,
    pick_burn_ass,
    read_revision_edits,
    scan_task,
)
from tools import subtitle_revalidate as revalidate_cli  # noqa: E402
from ui import output_actions as output_actions_module  # noqa: E402
from ui.output_actions import OutputActionRunner  # noqa: E402


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="utasyncnext-revalidate-") as temp_dir:
        root = Path(temp_dir)
        source_srt = root / "sample_极致打轴.srt"
        bilingual = root / "sample_双语字幕.srt"
        diagnostics = root / "sample_极致打轴_识别诊断.json"
        cache = root / "sample_极致打轴_翻译缓存.json"
        trace = root / "sample_极致打轴_api_trace.json"
        source_srt.write_text(
            _srt(
                [
                    "君の声が聞こえる",
                    "音がする",
                    "音がする",
                    "音がする",
                    "作詞・作曲・編曲 中島美穂",
                    "これは普通の歌詞です",
                    "聖児さんって言ってんだ",
                    "つまりそういうこと",
                ]
            ),
            encoding="utf-8",
        )
        bilingual.write_text(
            _srt(
                [
                    "我听见你的声音\n君の声が聞こえる",
                    "声音\n音がする",
                    "声音\n音がする",
                    "声音\n音がする",
                    "制作名单\n作詞・作曲・編曲 中島美穂",
                    "这是普通的歌词\nこれは普通の歌詞です",
                    "あそうそう聖児さん呼び 聖児さんって言ってんだ\n啊对对对叫聖児 我第一次说\"聖児さん\"呢",
                    "つまりそういうこと\n也就是说...",
                ]
            ),
            encoding="utf-8",
        )
        records = [
            _diag(1, 0, 4, "君の声が聞こえる"),
            _diag(2, 4, 7, "音がする"),
            _diag(3, 7, 10, "音がする"),
            _diag(4, 10, 13, "音がする"),
            _diag(5, 13, 16, "作詞・作曲・編曲 中島美穂"),
            _diag(6, 16, 20, "これは普通の歌詞です"),
            _diag(7, 20, 24, "聖児さんって言ってんだ"),
            _diag(8, 24, 27, "つまりそういうこと"),
        ]
        report = build_asr_diagnostics(records, source_srt=str(source_srt))
        report["source_srt_sha256"] = _sha256(source_srt)
        diagnostics.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        cache.write_text(
            json.dumps(
                {
                    hashlib.md5(b"first").hexdigest(): _srt(["君の声が聞こえる\n我听见你的声音"]),
                    hashlib.md5(b"second").hexdigest(): _srt(["君の声が聞こえる\n我能听见你的声音"]),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        trace.write_text(
            json.dumps(
                {
                    "status": "failed",
                    "requested_model": "model-a",
                    "returned_models": ["model-b"],
                    "lyric_gap_warnings": 0,
                    "calls": [{"event": "error", "batch": 1, "message": "HTTP 429"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        original_bytes = bilingual.read_bytes()
        result = scan_task(
            bilingual,
            source_path=source_srt,
            diagnostics_path=diagnostics,
            translation_cache_path=cache,
            api_trace_path=trace,
            output_dir=root / "review",
        )
        _require(bilingual.read_bytes() == original_bytes, "扫描修改了原字幕")
        _require(result.findings_tsv.is_file() and result.findings_html.is_file(), "风险报告缺失")
        _require(result.review_tsv.is_file(), "校对表缺失")
        _require(result.findings[0].severity == "P0" or result.findings[0].severity == "P1", "风险未优先排序")
        repeated = [item for item in result.findings if item.code == "asr_repeated_text"]
        _require(len(repeated) == 1 and repeated[0].evidence_count == 3, "连续 ASR 证据没有聚合")
        _require(any(item.code == "translation_cache_variants" for item in result.findings), "缓存多译文未标出")
        _require(any(item.code == "translation_api_error" for item in result.findings), "API 错误批次未映射")
        _require(any(item.code == "translation_cache_variants" for item in result.findings), "缓存证据未进入清单")
        _require(
            all(item.severity == "P3" for item in result.findings if item.code == "translation_api_error"),
            "已恢复的 API 错误批次未降级",
        )
        parsed = pair_source_text(parse_srt(bilingual), source_srt)
        _require(
            parsed.cues[6].translated_text.strip() == '啊对对对叫聖児 我第一次说"聖児さん"呢',
            "含日文人名的中文行被误判为原文",
        )
        _require(not any(item.code == "repeated_punctuation" for item in result.findings), "正常省略号被误报")
        _require(not any(item.cue_ids == ("c000007",) for item in result.findings), "中文行含日文名时误报译文缺失")

        edits_path = root / "edits.tsv"
        _write_edit_rows(
            edits_path,
            [
                ("c000001", "translated_text", "我听见你的声音", "我终于听见了你的声音", "human_review"),
                ("c000002", "start", "00:00:06,000", "00:00:06,100", "timing_fix"),
            ],
        )
        _require(len(read_revision_edits(edits_path)) == 2, "校对表解析失败")
        applied = apply_review_edits(bilingual, edits_path, output_dir=root / "review", source_path=source_srt)
        _require(bilingual.read_bytes() == original_bytes, "回写修改了原字幕")
        _require(applied.reviewed_file.is_file(), "安全副本未生成")
        _require(applied.diff_tsv.is_file() and applied.diff_html.is_file(), "修改对比报告缺失")
        reviewed = parse_srt(applied.reviewed_file)
        _require(reviewed.cues[0].source_text == "君の声が聞こえる", "回写交换了中日角色")
        _require(reviewed.cues[0].translated_text == "我终于听见了你的声音", "译文未回写")
        _require(reviewed.cues[1].start_ms == 6100, "时间码未回写")
        diff_html = applied.diff_html.read_text(encoding="utf-8")
        _require("<del>" in diff_html and "<ins>" in diff_html, "HTML 缺少字符级差异")

        english_source = root / "english_source.srt"
        english_bilingual = root / "english_bilingual.srt"
        english_source.write_text(_srt(["君の声が聞こえる", "深井 バイザウェイ"]), encoding="utf-8")
        english_bilingual.write_text(
            _srt(["君の声が聞こえる\n我听见你的声音", "バイザウェイ\nBy the way"]), encoding="utf-8"
        )
        english_scan = scan_task(
            english_bilingual, source_path=english_source, output_dir=root / "review_english_scan"
        )
        _require(
            any(item.code == "translation_missing" and item.cue_ids == ("c000002",) for item in english_scan.findings),
            "英文译文未被标为缺少中文",
        )
        english_edits = root / "english_edits.tsv"
        _write_edit_rows(
            english_edits,
            [("c000002", "translated_text", "", "顺便说一句", "missing_translation")],
        )
        english_applied = apply_review_edits(
            english_bilingual, english_edits, output_dir=root / "review_english", source_path=english_source
        )
        english_text = english_applied.reviewed_file.read_text(encoding="utf-8")
        _require("By the way" not in english_text, "英文译文行未被替换")
        _require("顺便说一句" in english_text, "中文译文未写入修订副本")
        _require(
            parse_srt(english_applied.reviewed_file).cues[1].translated_text == "顺便说一句",
            "英文译文行的修订未正确识别",
        )

        stale_edits = root / "stale_edits.tsv"
        _write_edit_rows(
            stale_edits,
            [("c000001", "translated_text", "旧版译文", "不应写入", "human_review")],
        )
        _expect_error(
            lambda: apply_review_edits(bilingual, stale_edits, output_dir=root / "review", source_path=source_srt),
            "旧文已变化",
            "过期校对表未被拒绝",
        )
        _require(bilingual.read_bytes() == original_bytes, "拒绝过期校对表时修改了原字幕")

        invalid_timing = root / "invalid_timing.tsv"
        _write_edit_rows(
            invalid_timing,
            [("c000001", "start", "00:00:03,000", "00:00:07,000", "timing_fix")],
        )
        _expect_error(
            lambda: apply_review_edits(bilingual, invalid_timing, output_dir=root / "review", source_path=source_srt),
            "时间码无效",
            "无效时间轴未被拒绝",
        )

        ass = root / "sample.ass"
        ass.write_text(_ass("我听见你的声音\\N君の声が聞こえる"), encoding="utf-8")
        ass_doc = parse_ass(ass)
        _require(ass_doc.cues[0].source_text == "君の声が聞こえる", "ASS 中日角色识别错误")
        _require(ass_doc.cues[0].translated_text == "我听见你的声音", "ASS 译文识别错误")
        ass_original = ass.read_bytes()
        ass_edits = root / "ass_edits.tsv"
        _write_edit_rows(ass_edits, [("c000001", "translated_text", "我听见你的声音", "我听见了你的声音", "human_review")])
        ass_applied = apply_review_edits(ass, ass_edits, output_dir=root / "review")
        _require(ass.read_bytes() == ass_original, "ASS 回写修改了原文件")
        ass_text = ass_applied.reviewed_file.read_text(encoding="utf-8")
        _require("Style: Default" in ass_text and "我听见了你的声音\\N君の声が聞こえる" in ass_text, "ASS 样式或文本未保留")

        publish_dir = root / "subtitles"
        ass_published = apply_review_edits(ass, ass_edits, output_dir=root / "review", publish_dir=publish_dir)
        _require(ass_published.published_file is not None, "未生成可压制的校对版副本")
        published = ass_published.published_file
        assert published is not None
        _require(published.parent.resolve() == publish_dir.resolve(), "校对版副本写到了错误的目录")
        _require(
            published.name.endswith(f"_b{base_fingerprint(ass)}{published.suffix}"),
            "校对版副本缺少基础字幕指纹",
        )
        _require(published.read_bytes() == ass_published.reviewed_file.read_bytes(), "校对版副本内容与修订结果不一致")
        _require(ass.read_bytes() == ass_original, "发布校对版副本时修改了原 ASS")

        priority = lambda path: (0, path.stat().st_mtime)
        chosen, notes = pick_burn_ass([ass, published], priority)
        _require(chosen == published and not notes, "压制未优先选择有效的校对版")
        ass.write_text(ass.read_text(encoding="utf-8").replace("君の声が聞こえる", "君の声"), encoding="utf-8")
        chosen, notes = pick_burn_ass([ass, published], priority)
        _require(chosen == ass and notes, "基础字幕更换后仍使用了过期的校对版")

        tsv = root / "legacy.tsv"
        tsv.write_text("1\t00:00:01,000\t00:00:03,000\t君の声が聞こえる\t我听见你的声音\n", encoding="utf-8")
        tsv_doc = parse_tsv(tsv)
        _require(tsv_doc.cues[0].source_text == "君の声が聞こえる", "TSV 日文列识别失败")
        _require(tsv_doc.cues[0].translated_text == "我听见你的声音", "TSV 中文列识别失败")

        cli_output = root / "cli_review"
        opened_reports: list[Path] = []
        original_open_path = revalidate_cli._open_path
        revalidate_cli._open_path = opened_reports.append
        try:
            scan_code = revalidate_cli.main(
                [
                    "scan",
                    "--input", str(bilingual),
                    "--source", str(source_srt),
                    "--diagnostics", str(diagnostics),
                    "--translation-cache", str(cache),
                    "--api-trace", str(trace),
                    "--output-dir", str(cli_output),
                    "--format", "srt",
                    "--open-report",
                ]
            )
            _require(scan_code == 0, "CLI scan 返回失败")
            _require(opened_reports and opened_reports[-1].is_file(), "CLI scan --open-report 未打开风险报告")
            _require(opened_reports[-1].suffix.lower() == ".html", "CLI scan 打开的不是 HTML 风险报告")
            apply_code = revalidate_cli.main(
                [
                    "apply",
                    "--input", str(bilingual),
                    "--edits", str(edits_path),
                    "--source", str(source_srt),
                    "--output-dir", str(cli_output),
                    "--format", "srt",
                    "--open-report",
                ]
            )
            _require(apply_code == 0, "CLI apply 返回失败")
            _require(opened_reports[-1].is_file() and opened_reports[-1].suffix.lower() == ".html", "CLI apply --open-report 未打开修改对比")
            _require(bilingual.read_bytes() == original_bytes, "CLI apply 修改了原字幕")
        finally:
            revalidate_cli._open_path = original_open_path

        app_root_dir = root / "app"
        media = root / "ui_sample.mp4"
        subtitle_dir = app_root_dir / "output" / media.stem / "subtitles"
        subtitle_dir.mkdir(parents=True)
        media.write_bytes(b"fixture")
        ui_source = subtitle_dir / f"{media.stem}_极致打轴.srt"
        ui_translated = subtitle_dir / f"{media.stem}_极致打轴_双语字幕.srt"
        ui_source.write_text(_srt(["君の声が聞こえる"]), encoding="utf-8")
        ui_translated.write_text(_srt(["君の声が聞こえる\n我听见你的声音"]), encoding="utf-8")
        ui_original = ui_translated.read_bytes()

        class WorkspaceStub:
            def update_outputs(self, artifacts: dict[str, str]) -> None:
                self.artifacts = artifacts

        class HostStub:
            def __init__(self) -> None:
                self.media_path = str(media)
                self.last_outputs: dict[str, str] = {}
                self.workspace = WorkspaceStub()
                self.log = ""

            def append_log(self, text: str) -> None:
                self.log += text

        original_app_root = output_actions_module.app_root
        output_actions_module.app_root = lambda: app_root_dir
        try:
            host = HostStub()
            runner = OutputActionRunner(host)
            ui_result = runner.revalidate_existing_outputs(open_report=False)
        finally:
            output_actions_module.app_root = original_app_root
        _require(ui_result is not None and ui_result.findings_html.is_file(), "UI 二次校验入口未生成报告")
        _require(ui_result.output_dir == app_root_dir / "output" / media.stem / "review", "UI 报告目录不在安全区域")
        _require(ui_translated.read_bytes() == ui_original, "UI 二次校验修改了成品字幕")
        _require(host.last_outputs.get("review_tsv") == str(ui_result.review_tsv), "UI 未保留校对表路径")

    print("PASS: subtitle revalidation is read-only, ranked, grouped, and auditable")
    return 0


def _srt(lines: list[str]) -> str:
    blocks = []
    for index, text in enumerate(lines, start=1):
        start = index * 3
        end = start + 3
        blocks.append(f"{index}\n00:00:{start:02d},000 --> 00:00:{end:02d},000\n{text}")
    return "\n\n".join(blocks) + "\n"


def _ass(text: str) -> str:
    return (
        "[Script Info]\nScriptType: v4.00+\n\n[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,48,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        f"Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{text}\n"
    )


def _diag(index: int, start: float, end: float, text: str) -> dict[str, object]:
    return {
        "index": index,
        "start": start,
        "end": end,
        "text": text,
        "avg_logprob": -0.2,
        "no_speech_prob": 0.1,
        "compression_ratio": 1.1,
    }


def _write_edit_rows(path: Path, rows: list[tuple[str, str, str, str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(("cue_id", "field", "old_text", "new_text", "reason_code"))
        writer.writerows(rows)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _expect_error(callback, expected: str, message: str) -> None:
    try:
        callback()
    except ValueError as exc:
        _require(expected in str(exc), message)
        return
    raise AssertionError(message)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


if __name__ == "__main__":
    raise SystemExit(main())

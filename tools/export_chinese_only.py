"""Export a Chinese-only SRT and ASS from an existing bilingual subtitle.

The bilingual SRT keeps the Japanese line first and the Chinese line after it.
This tool reuses the same ASS config path as the app so the exported style
matches what the pipeline would produce for "纯中文字幕".
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.ass_config import build_ass_config
from core.ass_maker import ASSMaker, ASS_PRESETS
from core.subtitle_policy import apply_layout_policy, resolve_subtitle_layout

KANA = re.compile(r"[\u3040-\u30ff]")
TIME_LINE = re.compile(r"^\d{2}:\d{2}:\d{2},\d{3} --> \d{2}:\d{2}:\d{2},\d{3}$")


def split_blocks(text: str) -> list[tuple[str, str, list[str]]]:
    blocks: list[tuple[str, str, list[str]]] = []
    for raw in re.split(r"\n\s*\n", text.strip()):
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if len(lines) < 3:
            continue
        index, time_line = lines[0], lines[1]
        if "-->" not in time_line or not TIME_LINE.match(time_line):
            continue
        blocks.append((index, time_line, lines[2:]))
    return blocks


def pick_chinese(lines: list[str]) -> tuple[str, bool]:
    cleaned = [line for line in lines if line.strip()]
    if not cleaned:
        return "", False
    if len(cleaned) > 1:
        return cleaned[-1], False
    only = cleaned[0]
    return only, bool(KANA.search(only))


def convert(srt_path: Path) -> tuple[Path, int, list[int]]:
    blocks = split_blocks(srt_path.read_text(encoding="utf-8-sig", errors="ignore"))
    if not blocks:
        raise SystemExit(f"没有解析出字幕块: {srt_path}")

    out_lines: list[str] = []
    kana_left: list[int] = []
    for index, time_line, text_lines in blocks:
        text, leftover = pick_chinese(text_lines)
        if leftover:
            kana_left.append(int(index) if index.isdigit() else -1)
        out_lines.append(f"{index}\n{time_line}\n{text}\n")

    stem = srt_path.stem
    if "_双语字幕" in stem:
        out_stem = stem.replace("_双语字幕", "_纯中文字幕")
    else:
        out_stem = f"{stem}_纯中文字幕"
    out_path = srt_path.with_name(f"{out_stem}.srt")
    out_path.write_text("\n".join(out_lines), encoding="utf-8-sig")
    return out_path, len(blocks), kana_left


def build_ass(srt_path: Path, settings_path: Path | None, media_path: str | None) -> str:
    settings: dict[str, object] = {}
    if settings_path and settings_path.is_file():
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    config = build_ass_config(ASS_PRESETS, settings)
    if media_path:
        layout_policy = resolve_subtitle_layout(media_path, settings)
        config = apply_layout_policy(config, layout_policy, settings)
    return ASSMaker(str(srt_path)).generate_ass(config)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Chinese-only SRT and ASS from a bilingual SRT.")
    parser.add_argument("--srt", required=True, help="来源双语 SRT")
    parser.add_argument("--settings", help="user_settings.json，用于复用当前字幕样式")
    parser.add_argument("--media", help="原视频路径，用于画幅安全区判断")
    args = parser.parse_args()

    source = Path(args.srt)
    chinese_srt, cue_count, kana_left = convert(source)
    ass_path = build_ass(chinese_srt, Path(args.settings) if args.settings else None, args.media)
    print(f"cues={cue_count} kana_left={len(kana_left)}")
    if kana_left:
        print("kana_cues=" + ",".join(str(x) for x in kana_left[:20]))
    print(chinese_srt)
    print(ass_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

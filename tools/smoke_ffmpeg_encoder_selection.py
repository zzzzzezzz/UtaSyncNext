from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ui.log_formatter import format_console_line  # noqa: E402
from utils import ffmpeg_tools  # noqa: E402


ENCODERS = [
    ("NVIDIA 显卡", "h264_nvenc", ["-preset", "fast", "-pix_fmt", "yuv420p", "-cq", "22"]),
    ("Intel 核显", "h264_qsv", ["-preset", "fast", "-global_quality", "22", "-pix_fmt", "nv12"]),
    (
        "AMD 显卡",
        "h264_amf",
        ["-quality", "speed", "-rc", "cqp", "-qp_i", "22", "-qp_p", "22", "-qp_b", "22", "-pix_fmt", "yuv420p"],
    ),
    ("CPU 兼容模式", "libx264", ["-preset", "superfast", "-crf", "22", "-threads", "4"]),
]

ENCODER_LIST_OUTPUT = """
 V..... h264_nvenc           NVIDIA NVENC H.264 encoder
 V..... h264_qsv             H.264 / AVC / MPEG-4 AVC Intel Quick Sync Video
 V..... h264_amf             AMD AMF H.264 Encoder
 V..... libx264              libx264 H.264 / AVC
"""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def main() -> int:
    summary = ffmpeg_tools._summarize_ffmpeg_failure(
        [
            "[h264_nvenc @ 000] Cannot load nvEncodeAPI64.dll",
            "[vost#0:0/h264_nvenc @ 000] Error while opening encoder - maybe incorrect parameters",
            "Conversion failed!",
        ],
        1,
    )
    _require("nvEncodeAPI64.dll" in summary, f"error summary lost the NVENC detail: {summary}")
    _require(summary != "Conversion failed!", "generic FFmpeg trailer should not win over the real error")

    unknown = ffmpeg_tools._summarize_ffmpeg_failure(
        [
            "[vost#0:0/h264_nvenc @ 000] Error while opening encoder - maybe incorrect parameters",
            "Unknown encoder 'h264_nvenc'",
            "Conversion failed!",
        ],
        1,
    )
    _require("Unknown encoder" in unknown, f"unknown encoder reason was lost: {unknown}")

    formatted = format_console_line("[压制探测] 已选择Intel 核显。\n")
    _require(formatted == "压制：已选择Intel 核显。\n", f"unexpected formatted probe line: {formatted}")

    original_safe_run = ffmpeg_tools.safe_run
    calls: list[list[str]] = []

    def fake_safe_run(cmd: list[str], timeout: int | None = None, capture: bool = True) -> SimpleNamespace:
        calls.append(list(cmd))
        if "-encoders" in cmd:
            return SimpleNamespace(returncode=0, stdout=ENCODER_LIST_OUTPUT)
        if "h264_nvenc" in cmd:
            return SimpleNamespace(
                returncode=1,
                stdout="[h264_nvenc @ 000] Cannot load nvEncodeAPI64.dll\nConversion failed!\n",
            )
        if "h264_qsv" in cmd:
            return SimpleNamespace(returncode=0, stdout="")
        return SimpleNamespace(returncode=1, stdout="Conversion failed!\n")

    ffmpeg_tools.safe_run = fake_safe_run  # type: ignore[assignment]
    try:
        ranked, skipped = ffmpeg_tools._rank_ffmpeg_encoders(ENCODERS)
        _require(ranked and ranked[0][1] == "h264_qsv", f"expected QSV selection, got {ranked}")
        _require(
            [item[1] for item in ranked] == ["h264_qsv", "h264_amf", "libx264"],
            f"unexpected fallback order after NVENC probe failure: {ranked}",
        )
        _require(any("nvEncodeAPI64.dll" in item for item in skipped), "probe failure detail was not retained")
        probe_cmd = next(cmd for cmd in calls if "h264_qsv" in cmd and "null" in cmd)
        _require("color=c=black:s=640x360:r=10:d=0.2" in probe_cmd, f"probe input changed: {probe_cmd}")
        _require(probe_cmd[-3:] == ["-f", "null", "-"], f"probe output changed: {probe_cmd}")
        _require("nv12" in probe_cmd, f"QSV probe lost its pixel format: {probe_cmd}")
    finally:
        ffmpeg_tools.safe_run = original_safe_run  # type: ignore[assignment]

    def fake_all_hardware_fail(cmd: list[str], timeout: int | None = None, capture: bool = True) -> SimpleNamespace:
        if "-encoders" in cmd:
            return SimpleNamespace(returncode=0, stdout=ENCODER_LIST_OUTPUT)
        if "libx264" in cmd:
            return SimpleNamespace(returncode=0, stdout="")
        return SimpleNamespace(returncode=1, stdout="[encoder @ 000] No capable devices found\nConversion failed!\n")

    ffmpeg_tools.safe_run = fake_all_hardware_fail  # type: ignore[assignment]
    try:
        ranked, skipped = ffmpeg_tools._rank_ffmpeg_encoders(ENCODERS)
        _require([item[1] for item in ranked] == ["libx264"], f"CPU should be the final fallback: {ranked}")
        _require(len(skipped) == 3, f"all three hardware failures should be recorded: {skipped}")
    finally:
        ffmpeg_tools.safe_run = original_safe_run  # type: ignore[assignment]

    if ffmpeg_tools.resolve_ffmpeg_tool("ffmpeg"):
        available = ffmpeg_tools._list_available_ffmpeg_encoders()
        if available and "libx264" in available:
            ok, reason = ffmpeg_tools._probe_ffmpeg_encoder(
                "libx264",
                ["-preset", "superfast", "-crf", "22", "-threads", "4"],
            )
            _require(ok, f"real libx264 probe failed: {reason}")

    print("PASS: encoder preflight chooses usable hardware, keeps fallback order, and preserves real FFmpeg errors")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

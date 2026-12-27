"""Build the portable FFmpeg/FFprobe engine asset and verify required codecs."""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import zipfile
from pathlib import Path


REQUIRED_ENCODERS = ("h264_nvenc", "h264_qsv", "h264_amf", "libx264")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ffmpeg", type=Path, required=True, help="Source ffmpeg.exe")
    parser.add_argument("--ffprobe", type=Path, required=True, help="Source ffprobe.exe")
    parser.add_argument("--license", type=Path, required=True, help="GPLv3 license text to bundle")
    parser.add_argument("--output", type=Path, required=True, help="Destination ZIP asset")
    args = parser.parse_args()

    ffmpeg = args.ffmpeg.resolve()
    ffprobe = args.ffprobe.resolve()
    license_path = args.license.resolve()
    output = args.output.resolve()
    for path in (ffmpeg, ffprobe, license_path):
        if not path.is_file():
            raise SystemExit(f"Required input is missing: {path}")

    version_output = _run(ffmpeg, "-version")
    probe_output = _run(ffprobe, "-version")
    encoders_output = _run(ffmpeg, "-hide_banner", "-encoders")
    filters_output = _run(ffmpeg, "-hide_banner", "-filters")
    license_output = _run(ffmpeg, "-L")

    missing_encoders = [
        name for name in REQUIRED_ENCODERS
        if not any(line.split()[1:2] == [name] for line in encoders_output.splitlines() if line.strip())
    ]
    if missing_encoders:
        raise SystemExit("FFmpeg build is missing required encoders: " + ", ".join(missing_encoders))
    if " subtitles " not in f" {filters_output} ":
        raise SystemExit("FFmpeg build is missing the subtitles/libass filter.")
    if "version" not in probe_output.lower():
        raise SystemExit("ffprobe did not return a version line.")

    version_line = version_output.splitlines()[0].strip()
    source_note = (
        "UtaSyncNext bundled FFmpeg/FFprobe\n"
        f"Version: {version_line}\n"
        "Binary source: https://www.gyan.dev/ffmpeg/builds/\n"
        "License: GPLv3-or-later (the build enables --enable-gpl --enable-version3)\n"
        "Corresponding source: https://www.gyan.dev/ffmpeg/builds/#sources and https://ffmpeg.org/download.html\n"
        f"ffmpeg.exe SHA256: {_file_sha256(ffmpeg)}\n"
        f"ffprobe.exe SHA256: {_file_sha256(ffprobe)}\n\n"
        "ffmpeg -L notice:\n"
        f"{license_output.strip()}\n"
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        output.unlink()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        _write_member(archive, "ffmpeg/bin/ffmpeg.exe", ffmpeg.read_bytes())
        _write_member(archive, "ffmpeg/bin/ffprobe.exe", ffprobe.read_bytes())
        _write_member(archive, "ffmpeg/LICENSE.txt", license_path.read_bytes())
        _write_member(archive, "ffmpeg/SOURCE.txt", source_note.encode("utf-8"))

    with zipfile.ZipFile(output) as archive:
        if archive.testzip() is not None:
            raise SystemExit(f"Generated ZIP failed integrity check: {output}")
        names = set(archive.namelist())
        required = {
            "ffmpeg/bin/ffmpeg.exe",
            "ffmpeg/bin/ffprobe.exe",
            "ffmpeg/LICENSE.txt",
            "ffmpeg/SOURCE.txt",
        }
        if not required.issubset(names):
            raise SystemExit("Generated FFmpeg ZIP is missing required members.")

    print(f"Wrote {output}")
    print(f"Size: {output.stat().st_size:,} bytes")
    print(f"SHA256: {_file_sha256(output)}")
    return 0


def _run(executable: Path, *args: str) -> str:
    completed = subprocess.run(
        [str(executable), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if completed.returncode != 0:
        raise SystemExit(f"{executable.name} {' '.join(args)} failed with code {completed.returncode}")
    return (completed.stdout or "") + (completed.stderr or "")


def _write_member(archive: zipfile.ZipFile, name: str, data: bytes) -> None:
    info = zipfile.ZipInfo(name, date_time=(2025, 9, 25, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


if __name__ == "__main__":
    raise SystemExit(main())

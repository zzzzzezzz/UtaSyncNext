"""Extract published engine parts and exercise the portable runtime."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parts", nargs="+", type=Path, help="Directories containing engine ZIP assets")
    parser.add_argument("--manifest", type=Path, help="Manifest whose assets must all be present")
    parser.add_argument("--output", type=Path, required=True, help="Disposable extraction directory")
    args = parser.parse_args()

    available: dict[str, Path] = {}
    for raw_dir in args.parts:
        for path in raw_dir.resolve().glob("*.zip"):
            available[path.name] = path
    if args.manifest:
        payload = json.loads(args.manifest.resolve().read_text(encoding="utf-8"))
        asset_names = [str(item["name"]) for item in payload.get("assets", [])]
        missing = [name for name in asset_names if name not in available]
        if missing:
            raise SystemExit("Manifest assets not found in supplied directories: " + ", ".join(missing))
        parts = [available[name] for name in asset_names]
    else:
        parts = [available[name] for name in sorted(available) if name.startswith("utasyncnext-engine-")]
    if not parts:
        raise SystemExit(f"No engine ZIP assets found in {args.parts}")
    output = args.output.resolve()
    if output.exists():
        shutil.rmtree(output)
    engine_root = output / ".engine"
    engine_root.mkdir(parents=True)
    for part in parts:
        with zipfile.ZipFile(part) as archive:
            for member in archive.infolist():
                relative = PurePosixPath(member.filename)
                if relative.is_absolute() or ".." in relative.parts:
                    raise SystemExit(f"Unsafe archive member: {part.name}:{member.filename}")
            archive.extractall(engine_root)
        print(f"extracted {part.name} ({part.stat().st_size / 1024 / 1024 / 1024:.3f} GiB)")

    required = [
        engine_root / "python-runtime" / "python.exe",
        engine_root / "python-runtime" / "python._pth",
        engine_root / "Lib" / "site-packages" / "torch",
        engine_root / "Lib" / "site-packages" / "faster_whisper",
        engine_root / "Lib" / "site-packages" / "demucs",
        engine_root / "ffmpeg" / "bin" / "ffmpeg.exe",
        engine_root / "ffmpeg" / "bin" / "ffprobe.exe",
    ]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        raise SystemExit("Extracted engine is incomplete: " + "; ".join(missing))

    command = [
        str(engine_root / "python-runtime" / "python.exe"),
        "-c",
        "import torch, torchaudio, faster_whisper, demucs; "
        "print('torch=' + torch.__version__); "
        "print('cuda=' + str(torch.cuda.is_available())); print('imports=ok')",
    ]
    completed = subprocess.run(
        command,
        cwd=output,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=180,
    )
    print(completed.stdout or "")
    if completed.returncode:
        raise SystemExit(f"portable engine import failed with exit code {completed.returncode}")

    ffmpeg = engine_root / "ffmpeg" / "bin" / "ffmpeg.exe"
    encoders = subprocess.run(
        [str(ffmpeg), "-hide_banner", "-encoders"],
        cwd=output,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=60,
    )
    if encoders.returncode:
        raise SystemExit(f"bundled ffmpeg failed with exit code {encoders.returncode}")
    missing_encoders = [
        name
        for name in ("h264_nvenc", "h264_qsv", "h264_amf", "libx264")
        if name not in (encoders.stdout or "")
    ]
    if missing_encoders:
        raise SystemExit("bundled ffmpeg is missing encoders: " + ", ".join(missing_encoders))

    print(f"PASS: extracted {len(parts)} engine assets, imported runtime modules, and verified bundled FFmpeg")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

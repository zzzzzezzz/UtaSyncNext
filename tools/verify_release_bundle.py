"""Gate a UtaSyncNext release before publishing its basic ZIP and engine manifest."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

NEXT_ROOT = Path(__file__).resolve().parents[1]
if str(NEXT_ROOT) not in sys.path:
    sys.path.insert(0, str(NEXT_ROOT))

from utils.network_proxy import build_urllib_opener  # noqa: E402


REQUIRED_ENGINE_MARKERS = {
    "portable Python": "python-runtime/python.exe",
    "Python path file": "python-runtime/python._pth",
    "venv config": "pyvenv.cfg",
    "torch package": "lib/site-packages/torch/",
    "faster_whisper": "lib/site-packages/faster_whisper/",
    "ctranslate2": "lib/site-packages/ctranslate2/",
    "demucs": "lib/site-packages/demucs/",
    "torch CUDA runtime": "lib/site-packages/torch/lib/torch_cuda.dll",
    "CUDA runtime DLL": "lib/site-packages/torch/lib/cudart64_12.dll",
    "cuBLAS DLL": "lib/site-packages/torch/lib/cublas64_12.dll",
    "cuDNN DLL": "lib/site-packages/torch/lib/cudnn64_9.dll",
    "CTranslate2 cuDNN DLL": "lib/site-packages/ctranslate2/cudnn64_9.dll",
    "bundled ffmpeg": "ffmpeg/bin/ffmpeg.exe",
    "bundled ffprobe": "ffmpeg/bin/ffprobe.exe",
    "ffmpeg license": "ffmpeg/license.txt",
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--basic-zip", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--asset-dir", type=Path, action="append", default=[])
    parser.add_argument("--check-remote", action="store_true", help="Read ZIP directories through HTTP Range")
    args = parser.parse_args()

    failures: list[str] = []
    _verify_basic_zip(args.basic_zip.resolve(), failures)
    manifest = _load_manifest(args.manifest.resolve(), failures)
    if manifest:
        local_assets = _verify_local_assets(manifest, [path.resolve() for path in args.asset_dir], failures)
        names = _collect_archive_names(manifest, local_assets, args.check_remote, failures)
        _verify_engine_members(names, failures)
        if args.check_remote:
            for asset in manifest["assets"]:
                _verify_remote_size(asset, failures)

    if failures:
        print("RELEASE BUNDLE CHECK FAILED")
        for item in failures:
            print(f"- {item}")
        return 1

    print("RELEASE BUNDLE CHECK PASSED")
    print(f"- basic zip: {args.basic_zip} ({args.basic_zip.stat().st_size:,} bytes)")
    print(f"- manifest: {args.manifest}")
    print(f"- engine assets: {len(manifest['assets'])}")
    print(f"- engine total: {manifest['total_size']:,} bytes")
    print(f"- ffmpeg bundled: yes")
    print(f"- cuda runtime bundled: yes")
    return 0


def _verify_basic_zip(path: Path, failures: list[str]) -> None:
    if not path.is_file():
        failures.append(f"Basic ZIP is missing: {path}")
        return
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
    except Exception as exc:
        failures.append(f"Cannot read basic ZIP: {exc}")
        return
    normalized = [name.replace("\\", "/") for name in names]
    if "UtaSyncNext.exe" not in normalized:
        failures.append("Basic ZIP does not contain root UtaSyncNext.exe.")
    if not any(name.startswith("_internal/") for name in normalized):
        failures.append("Basic ZIP does not contain _internal/.")
    forbidden_roots = {".engine", "models_faster", ".cache", "output", "user_settings.json"}
    leaked = [
        name for name in normalized
        if name.split("/", 1)[0].lower() in forbidden_roots
    ]
    if leaked:
        failures.append("Basic ZIP leaked runtime/user content: " + ", ".join(leaked[:8]))
    heavy_segments = {"torch", "faster_whisper", "demucs", "ctranslate2"}
    heavy = [
        name for name in normalized
        if any(part.lower() in heavy_segments for part in PurePosixPath(name).parts)
    ]
    if heavy:
        failures.append("Basic ZIP contains heavy engine packages: " + ", ".join(heavy[:8]))


def _load_manifest(path: Path, failures: list[str]) -> dict | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        failures.append(f"Cannot read engine manifest: {exc}")
        return None
    assets = payload.get("assets") if isinstance(payload, dict) else None
    if not payload.get("version") or not isinstance(assets, list) or not assets:
        failures.append("Engine manifest lacks version or assets.")
        return None
    names: set[str] = set()
    declared_total = payload.get("total_size")
    actual_total = 0
    for index, asset in enumerate(assets):
        name = str(asset.get("name") or "")
        digest = str(asset.get("sha256") or "").lower()
        url = str(asset.get("url") or "")
        size = asset.get("size")
        if not name or name in names or not url:
            failures.append(f"Manifest asset {index} has invalid name or URL.")
        names.add(name)
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            failures.append(f"Manifest asset {name} has invalid SHA256.")
        if not isinstance(size, int) or size <= 0:
            failures.append(f"Manifest asset {name} has invalid size.")
        else:
            actual_total += size
    if isinstance(declared_total, int) and declared_total != actual_total:
        failures.append(f"Manifest total_size {declared_total} != asset sum {actual_total}.")
    return payload


def _verify_local_assets(manifest: dict, asset_dirs: list[Path], failures: list[str]) -> dict[str, Path]:
    available: dict[str, Path] = {}
    for directory in asset_dirs:
        if not directory.is_dir():
            failures.append(f"Asset directory is missing: {directory}")
            continue
        for path in directory.glob("*.zip"):
            available[path.name] = path
    required = {str(asset["name"]): asset for asset in manifest["assets"]}
    if asset_dirs:
        missing = sorted(name for name in required if name not in available)
        if missing:
            failures.append("Local asset directories are missing: " + ", ".join(missing))
    for name, asset in required.items():
        path = available.get(name)
        if not path:
            continue
        if path.stat().st_size != asset["size"]:
            failures.append(f"Local asset size differs: {name}")
            continue
        digest = _file_sha256(path)
        if digest != str(asset["sha256"]).lower():
            failures.append(f"Local asset SHA256 differs: {name}")
    return {name: path for name, path in available.items() if name in required}


def _collect_archive_names(
    manifest: dict,
    local_assets: dict[str, Path],
    check_remote: bool,
    failures: list[str],
) -> list[str]:
    names: list[str] = []
    for asset in manifest["assets"]:
        asset_name = str(asset["name"])
        local = local_assets.get(asset_name)
        try:
            if local:
                with zipfile.ZipFile(local) as archive:
                    names.extend(archive.namelist())
            elif check_remote:
                remote = _RemoteRangeFile(str(asset["url"]), int(asset["size"]))
                with zipfile.ZipFile(remote) as archive:
                    names.extend(archive.namelist())
            elif not local_assets:
                failures.append(f"No local or remote source available for {asset_name}")
            else:
                failures.append(f"Local asset missing for archive inspection: {asset_name}")
        except Exception as exc:
            failures.append(f"Cannot inspect ZIP directory for {asset_name}: {exc}")
    return [name.replace("\\", "/").lower() for name in names]


def _verify_engine_members(names: list[str], failures: list[str]) -> None:
    joined = "\n".join(names)
    exact_names = set(names)
    for label, marker in REQUIRED_ENGINE_MARKERS.items():
        lowered = marker.lower()
        if lowered.endswith("/"):
            ok = lowered in joined
        else:
            ok = lowered in exact_names
        if not ok:
            failures.append(f"Engine archive set is missing {label}: {marker}")
def _verify_remote_size(asset: dict, failures: list[str]) -> None:
    try:
        remote = _RemoteRangeFile(str(asset["url"]), int(asset["size"]))
    except Exception as exc:
        failures.append(f"Remote asset is not readable: {asset['name']}: {exc}")
        return
    if remote.size != int(asset["size"]):
        failures.append(
            f"Remote asset size differs: {asset['name']} ({remote.size} != {asset['size']})"
        )


class _RemoteRangeFile(io.RawIOBase):
    def __init__(self, url: str, expected_size: int | None = None) -> None:
        super().__init__()
        self.url = url
        self.pos = 0
        self._opener = build_urllib_opener("")
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "UtaSyncNext-release-verifier", "Range": "bytes=0-0"},
        )
        with self._opener.open(request, timeout=60) as response:
            status = getattr(response, "status", 200)
            content_range = response.headers.get("Content-Range") or ""
            if "/" in content_range:
                self.size = int(content_range.rsplit("/", 1)[1])
            elif status == 206 and expected_size is not None:
                self.size = expected_size
            else:
                self.size = int(response.headers.get("Content-Length") or 0)
            if self.size <= 0:
                raise RuntimeError("remote server did not expose asset size")

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            self.pos = offset
        elif whence == io.SEEK_CUR:
            self.pos += offset
        elif whence == io.SEEK_END:
            self.pos = self.size + offset
        else:
            raise ValueError("invalid whence")
        self.pos = max(0, min(self.pos, self.size))
        return self.pos

    def tell(self) -> int:
        return self.pos

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = self.size - self.pos
        if size == 0 or self.pos >= self.size:
            return b""
        end = min(self.pos + size, self.size) - 1
        request = urllib.request.Request(
            self.url,
            headers={"User-Agent": "UtaSyncNext-release-verifier", "Range": f"bytes={self.pos}-{end}"},
        )
        with self._opener.open(request, timeout=120) as response:
            if getattr(response, "status", 200) != 206:
                raise RuntimeError("remote asset server does not support byte-range reads")
            data = response.read()
        self.pos += len(data)
        return data


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


if __name__ == "__main__":
    raise SystemExit(main())

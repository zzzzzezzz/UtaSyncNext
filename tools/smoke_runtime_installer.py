from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import urllib.error
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import engine.runtime_installer as runtime_installer
from engine.runtime_installer import EngineAsset, EngineInstallError, EngineManifest, fetch_manifest, install_engine


class _FakeResponse:
    def __init__(self, body: bytes, *, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._body = body
        self._pos = 0
        self.status = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = len(self._body) - self._pos
        end = min(len(self._body), self._pos + size)
        chunk = self._body[self._pos:end]
        self._pos = end
        return chunk


def _write_engine_archive(path: Path) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr("Scripts/python.exe", b"fake-python")
        zipped.writestr("Lib/site-packages/torch/__init__.py", b"__version__ = 'test'\n")
        zipped.writestr("Lib/site-packages/faster_whisper/__init__.py", b"__version__ = 'test'\n")
        zipped.writestr("Lib/site-packages/demucs/__init__.py", b"__version__ = 'test'\n")
        zipped.writestr("python-runtime/python.exe", b"portable-python")
        zipped.writestr("python-runtime/python._pth", b".\nLib\nDLLs\n")
        zipped.writestr("ffmpeg/bin/ffmpeg.exe", b"ffmpeg")
        zipped.writestr("ffmpeg/bin/ffprobe.exe", b"ffprobe")


def _run_recovery_tests() -> None:
    original_root = os.environ.get("UTASYNCNEXT_APP_ROOT")
    original_open_url = runtime_installer._open_url
    original_delay = runtime_installer._RETRY_DELAY_SECONDS
    runtime_installer._RETRY_DELAY_SECONDS = 0
    try:
        with tempfile.TemporaryDirectory(prefix="utasync-installer-recovery-") as raw_root:
            root = Path(raw_root)
            source = root / "source-engine.zip"
            _write_engine_archive(source)
            valid = source.read_bytes()
            digest = hashlib.sha256(valid).hexdigest()
            corrupt = bytearray(valid)
            corrupt[len(corrupt) // 2] ^= 0xFF
            cut = len(valid) // 2

            def manifest_for(version: str) -> EngineManifest:
                asset = EngineAsset(source.name, "https://example.invalid/engine.zip", digest, len(valid))
                return EngineManifest(version, (asset,), len(valid), "https://example.invalid/manifest.json")

            case1 = root / "case1"
            case1.mkdir()
            os.environ["UTASYNCNEXT_APP_ROOT"] = str(case1)
            responses = iter((bytes(corrupt), valid))
            calls1 = []

            def open_corrupt(request, timeout=0, proxy_url=""):
                calls1.append(request)
                return _FakeResponse(next(responses))

            runtime_installer._open_url = open_corrupt
            messages1: list[str] = []
            installed1 = install_engine(
                manifest_for("recovery-corrupt"),
                progress_cb=lambda text, ratio: messages1.append(text),
                target_root=case1 / ".engine",
            )
            assert len(calls1) == 2, len(calls1)
            assert any("校验未通过" in text for text in messages1), messages1
            assert (installed1 / "Scripts" / "python.exe").read_bytes() == b"fake-python"
            cached1 = case1 / ".cache" / "engine_downloads" / source.name
            assert hashlib.sha256(cached1.read_bytes()).hexdigest() == digest

            case2 = root / "case2"
            case2.mkdir()
            os.environ["UTASYNCNEXT_APP_ROOT"] = str(case2)
            calls2 = []

            def open_resume(request, timeout=0, proxy_url=""):
                calls2.append(request)
                range_value = request.get_header("Range")
                if len(calls2) == 1:
                    assert range_value is None, range_value
                    return _FakeResponse(valid[:cut], status=200)
                assert range_value == f"bytes={cut}-", range_value
                return _FakeResponse(
                    valid[cut:],
                    status=206,
                    headers={"Content-Range": f"bytes {cut}-{len(valid) - 1}/{len(valid)}"},
                )

            runtime_installer._open_url = open_resume
            messages2: list[str] = []
            installed2 = install_engine(
                manifest_for("recovery-resume"),
                progress_cb=lambda text, ratio: messages2.append(text),
                target_root=case2 / ".engine",
            )
            assert len(calls2) == 2, len(calls2)
            assert any("续传" in text for text in messages2), messages2
            assert (installed2 / "Scripts" / "python.exe").read_bytes() == b"fake-python"

            case3 = root / "case3"
            case3.mkdir()
            os.environ["UTASYNCNEXT_APP_ROOT"] = str(case3)
            downloads3 = case3 / ".cache" / "engine_downloads"
            downloads3.mkdir(parents=True)
            (downloads3 / (source.name + ".part")).write_bytes(valid[:cut])
            calls3 = []

            def open_wrong_range(request, timeout=0, proxy_url=""):
                calls3.append(request)
                range_value = request.get_header("Range")
                if range_value is not None:
                    return _FakeResponse(
                        valid[cut:],
                        status=206,
                        headers={"Content-Range": f"bytes 0-{len(valid) - cut - 1}/{len(valid)}"},
                    )
                return _FakeResponse(valid, status=200)

            runtime_installer._open_url = open_wrong_range
            installed3 = install_engine(
                manifest_for("recovery-range"),
                target_root=case3 / ".engine",
            )
            assert len(calls3) == 2, len(calls3)
            assert calls3[0].get_header("Range") == f"bytes={cut}-"
            assert calls3[1].get_header("Range") is None
            assert (installed3 / "Scripts" / "python.exe").read_bytes() == b"fake-python"

            case4 = root / "case4"
            case4.mkdir()
            os.environ["UTASYNCNEXT_APP_ROOT"] = str(case4)
            calls4 = []

            def open_always_corrupt(request, timeout=0, proxy_url=""):
                calls4.append(request)
                return _FakeResponse(bytes(corrupt), status=200)

            runtime_installer._open_url = open_always_corrupt
            try:
                install_engine(
                    manifest_for("recovery-fail"),
                    target_root=case4 / ".engine",
                )
            except EngineInstallError as exc:
                assert "已自动清理损坏文件并重新下载 1 次仍未通过校验" in str(exc), str(exc)
            else:
                raise AssertionError("persistently corrupt download should fail")
            assert len(calls4) == 2, len(calls4)
            downloads4 = case4 / ".cache" / "engine_downloads"
            assert not (downloads4 / source.name).exists()
            assert not (downloads4 / (source.name + ".part")).exists()
    finally:
        runtime_installer._open_url = original_open_url
        runtime_installer._RETRY_DELAY_SECONDS = original_delay
        if original_root is None:
            os.environ.pop("UTASYNCNEXT_APP_ROOT", None)
        else:
            os.environ["UTASYNCNEXT_APP_ROOT"] = original_root


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="utasync-runtime-installer-") as raw_root:
        root = Path(raw_root)
        archive = root / "engine-part-1.zip"
        _write_engine_archive(archive)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        manifest_path = root / "manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "version": "smoke",
                    "assets": [
                        {
                            "name": archive.name,
                            "url": archive.as_uri(),
                            "sha256": digest,
                            "size": archive.stat().st_size,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        previous_root = os.environ.get("UTASYNCNEXT_APP_ROOT")
        os.environ["UTASYNCNEXT_APP_ROOT"] = str(root)
        original_urlopen = runtime_installer.urllib.request.urlopen

        # The model manager's proxy field must also reach the engine manifest
        # request.  Use a local file URI so the smoke stays offline while still
        # exercising the explicit-opener path.
        proxy_calls: list[str] = []
        original_build_opener = runtime_installer.build_urllib_opener

        class _ProxyForwardingOpener:
            def open(self, request, timeout=0):
                return original_urlopen(request, timeout=timeout)

        def capture_proxy(value: str):
            proxy_calls.append(value)
            return _ProxyForwardingOpener()

        try:
            manifest = fetch_manifest(manifest_path.as_uri())
            install_engine(manifest)
            installed = root / ".engine"
            assert (installed / "Scripts" / "python.exe").read_bytes() == b"fake-python"
            assert (installed / "Lib" / "site-packages" / "faster_whisper" / "__init__.py").exists()
            assert (installed / "ffmpeg" / "bin" / "ffmpeg.exe").exists()

            original_open_url = runtime_installer._open_url

            def reject_network(*_args, **_kwargs):
                raise AssertionError("verified cached engine archive should be reused without network")

            runtime_installer._open_url = reject_network  # type: ignore[assignment]
            try:
                install_engine(manifest, target_root=root / ".engine-reused")
            finally:
                runtime_installer._open_url = original_open_url  # type: ignore[assignment]
            assert (root / ".engine-reused" / "ffmpeg" / "bin" / "ffprobe.exe").is_file()
            (root / ".cache" / "engine_downloads" / archive.name).unlink()
            runtime_installer.build_urllib_opener = capture_proxy
            proxied_manifest = fetch_manifest(manifest_path.as_uri(), proxy_url="10808")
            assert proxied_manifest.version == "smoke"
            proxy_target = root / ".engine.proxy"
            install_engine(proxied_manifest, target_root=proxy_target, proxy_url="10808")
            assert (proxy_target / "Scripts" / "python.exe").read_bytes() == b"fake-python"
            # One opener is built for the manifest and one for the ZIP asset;
            # both must receive the same user-entered proxy value.
            assert proxy_calls == ["10808", "10808"]
        finally:
            runtime_installer.build_urllib_opener = original_build_opener
            if previous_root is None:
                os.environ.pop("UTASYNCNEXT_APP_ROOT", None)
            else:
                os.environ["UTASYNCNEXT_APP_ROOT"] = previous_root

    def missing_manifest(*_args, **_kwargs):
        raise urllib.error.HTTPError("https://example.invalid/manifest.json", 404, "Not Found", {}, None)

    runtime_installer.urllib.request.urlopen = missing_manifest
    original_build_opener = runtime_installer.build_urllib_opener

    class _MissingManifestOpener:
        def open(self, *_args, **_kwargs):
            return missing_manifest()

    runtime_installer.build_urllib_opener = lambda _value: _MissingManifestOpener()
    try:
        try:
            fetch_manifest("https://example.invalid/manifest.json")
        except EngineInstallError as exc:
            assert exc.status_code == 404
        else:
            raise AssertionError("a missing manifest should preserve HTTP status 404")
    finally:
        runtime_installer.build_urllib_opener = original_build_opener
        runtime_installer.urllib.request.urlopen = original_urlopen
    _run_recovery_tests()
    print("PASS: runtime installer downloads, verifies, recovers from corrupt or partial downloads, and installs")


if __name__ == "__main__":
    main()

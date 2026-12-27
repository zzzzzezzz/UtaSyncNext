from __future__ import annotations

import hashlib
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from io import TextIOBase
from pathlib import Path, PurePosixPath
from typing import Callable, Iterator

from engine.cache_env import apply_next_cache_env
from engine.model_registry import find_complete_snapshot, next_models_root
from utils.network_proxy import ProxyConfigError, build_urllib_opener, normalize_proxy_url


SOURCE_OFFICIAL = "HuggingFace 官方源"
SOURCE_MIRROR = "HF Mirror 镜像源"
SOURCE_CUSTOM = "自定义源"

MODEL_SOURCES = {
    SOURCE_OFFICIAL: None,
    SOURCE_MIRROR: "https://hf-mirror.com",
    SOURCE_CUSTOM: None,
}

MODEL_REPOS = {
    "large-v2": "Systran/faster-whisper-large-v2",
    "large-v3": "Systran/faster-whisper-large-v3",
    # Systran does not publish a repository with this name. This is the
    # public CTranslate2 conversion used for faster-whisper turbo.
    "large-v3-turbo": "deepdml/faster-whisper-large-v3-turbo-ct2",
    "medium": "Systran/faster-whisper-medium",
    "small": "Systran/faster-whisper-small",
    "base": "Systran/faster-whisper-base",
}


class ModelDownloadError(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelDownloadPreflight:
    model_name: str
    repo_id: str
    endpoint: str | None
    file_count: int
    total_size: int | None


@dataclass(frozen=True)
class _RemoteSibling:
    filename: str
    size: int | None
    sha256: str | None


@dataclass(frozen=True)
class _RemoteSnapshot:
    revision: str
    siblings: tuple[_RemoteSibling, ...]
    total_size: int | None


def download_model(
    model_name: str,
    source_name: str = SOURCE_OFFICIAL,
    custom_endpoint: str = "",
    proxy_url: str = "",
    progress_cb: Callable[[str], None] | None = None,
) -> Path:
    repo_id = MODEL_REPOS.get(model_name)
    if not repo_id:
        raise ModelDownloadError(f"不支持的模型：{model_name}")

    endpoint = _resolve_endpoint(source_name, custom_endpoint)
    proxy = _normalize_proxy_url(proxy_url)

    model_root = next_models_root()
    model_root.mkdir(parents=True, exist_ok=True)

    if progress_cb:
        source_label = endpoint or "https://huggingface.co"
        proxy_label = f" | proxy={proxy}" if proxy else ""
        progress_cb(f"正在连接模型仓库：{repo_id} | {source_label}{proxy_label}")

    try:
        if endpoint:
            snapshot_path = _download_snapshot_direct(
                repo_id=repo_id,
                model_root=model_root,
                endpoint=endpoint,
                proxy=proxy,
                progress_cb=progress_cb,
            )
        else:
            snapshot_path = _download_snapshot_from_hub(repo_id, model_root, None, proxy)
    except Exception as exc:
        if endpoint and source_name in {SOURCE_MIRROR, SOURCE_CUSTOM}:
            if progress_cb:
                if source_name == SOURCE_MIRROR:
                    progress_cb("HF Mirror 直连下载失败，正在自动切换 HuggingFace 官方源重试...")
                else:
                    progress_cb("自定义源直连下载失败，正在尝试 HuggingFace Hub 客户端...")
            try:
                snapshot_path = _download_snapshot_from_hub(
                    repo_id,
                    model_root,
                    None if source_name == SOURCE_MIRROR else endpoint,
                    proxy,
                )
            except Exception as fallback_exc:
                label = "官方源重试" if source_name == SOURCE_MIRROR else "自定义源客户端重试"
                raise ModelDownloadError(f"模型下载失败：直连下载失败：{exc}；{label}也失败：{fallback_exc}") from fallback_exc
        else:
            raise ModelDownloadError(f"模型下载失败：{exc}") from exc

    verified = find_complete_snapshot(model_name, model_root)
    if not verified:
        raise ModelDownloadError("模型下载结束，但完整性校验未通过。请重试或清理半成品后再下载。")

    if progress_cb:
        progress_cb(f"{model_name} 下载完成")
    return verified or snapshot_path


def preflight_model_download(
    model_name: str,
    source_name: str = SOURCE_OFFICIAL,
    custom_endpoint: str = "",
    proxy_url: str = "",
    cache_dir: Path | None = None,
) -> ModelDownloadPreflight:
    repo_id = MODEL_REPOS.get(model_name)
    if not repo_id:
        raise ModelDownloadError(f"不支持的模型：{model_name}")

    endpoint = _resolve_endpoint(source_name, custom_endpoint)
    proxy = _normalize_proxy_url(proxy_url)
    if endpoint:
        try:
            remote = _fetch_remote_snapshot(repo_id, endpoint, proxy)
            return ModelDownloadPreflight(
                model_name=model_name,
                repo_id=repo_id,
                endpoint=endpoint,
                file_count=len(remote.siblings),
                total_size=remote.total_size,
            )
        except Exception as exc:
            if source_name != SOURCE_MIRROR:
                raise ModelDownloadError(f"模型源预检失败：{exc}") from exc

    hub_endpoint = None if source_name == SOURCE_MIRROR else endpoint
    dry_run_files = _preflight_from_hub(repo_id, cache_dir, hub_endpoint, proxy)
    sizes = [_dry_run_file_size(item) for item in dry_run_files]
    known_sizes = [size for size in sizes if size is not None]
    total_size = sum(known_sizes) if len(known_sizes) == len(sizes) else None
    return ModelDownloadPreflight(
        model_name=model_name,
        repo_id=repo_id,
        endpoint=hub_endpoint,
        file_count=len(dry_run_files),
        total_size=total_size,
    )


def _resolve_endpoint(source_name: str, custom_endpoint: str) -> str | None:
    if source_name == SOURCE_CUSTOM:
        endpoint = custom_endpoint.strip().rstrip("/")
        if not endpoint:
            raise ModelDownloadError("已选择自定义源，但没有填写 endpoint。")
        if not endpoint.startswith(("http://", "https://")):
            raise ModelDownloadError("自定义源必须以 http:// 或 https:// 开头。")
        return endpoint
    return MODEL_SOURCES.get(source_name)


def _normalize_proxy_url(proxy_url: str) -> str | None:
    try:
        return normalize_proxy_url(proxy_url) or None
    except ProxyConfigError as exc:
        raise ModelDownloadError(str(exc)) from exc


def _missing_huggingface_hub_message(action: str) -> str:
    return (
        f"缺少 huggingface_hub，无法{action}。\n\n"
        f"当前 Python：{sys.executable}\n"
        "请在 Next 独立环境中安装依赖：\n"
        "powershell -ExecutionPolicy Bypass -File UtaSyncNext\\tools\\bootstrap_venv.ps1\n\n"
        "如果已经创建过 .venv，也可以运行：\n"
        "UtaSyncNext\\.venv\\Scripts\\python.exe -m pip install -r UtaSyncNext\\requirements-ui.txt"
    )


def _download_snapshot_from_hub(
    repo_id: str,
    model_root: Path,
    endpoint: str | None,
    proxy: str | None,
) -> Path:
    try:
        from huggingface_hub import snapshot_download
    except ImportError as exc:
        raise ModelDownloadError(_missing_huggingface_hub_message("在线下载模型")) from exc
    _disable_hub_symlinks()
    return _snapshot_download(
        snapshot_download=snapshot_download,
        repo_id=repo_id,
        model_root=model_root,
        endpoint=endpoint,
        proxy=proxy,
    )


def _preflight_from_hub(
    repo_id: str,
    cache_dir: Path | None,
    endpoint: str | None,
    proxy: str | None,
) -> list[object]:
    try:
        from huggingface_hub import snapshot_download
    except ImportError as exc:
        raise ModelDownloadError(_missing_huggingface_hub_message("预检模型下载")) from exc
    _disable_hub_symlinks()
    try:
        with _temporary_proxy_env(proxy):
            files = snapshot_download(
                repo_id=repo_id,
                cache_dir=str(cache_dir or next_models_root()),
                endpoint=endpoint,
                local_files_only=False,
                dry_run=True,
            )
    except Exception as exc:
        raise ModelDownloadError(f"模型源预检失败：{exc}") from exc
    return list(files)


def _download_snapshot_direct(
    *,
    repo_id: str,
    model_root: Path,
    endpoint: str,
    proxy: str | None,
    progress_cb: Callable[[str], None] | None,
) -> Path:
    """Download a complete HuggingFace snapshot without the Hub HTTP client.

    Some mirrors respond with HTTP 308 redirects that the Python 3.10 urllib
    used by the portable runtime does not follow by default.  This path uses
    the 308-aware opener, writes resumable ``.part`` files, and keeps the
    standard ``models--org--repo/snapshots/<revision>`` cache layout so the
    existing completeness checks and model scanner keep working.
    """
    opener = build_urllib_opener(proxy or "")
    remote = _fetch_remote_snapshot(repo_id, endpoint, proxy or "", opener=opener)
    if not remote.siblings:
        raise ModelDownloadError(f"模型仓库没有可下载文件：{repo_id}")

    cache_dir = _snapshot_cache_dir(model_root, repo_id)
    snapshot_dir = cache_dir / "snapshots" / remote.revision
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    ref_path = cache_dir / "refs" / "main"
    ref_path.parent.mkdir(parents=True, exist_ok=True)
    ref_path.write_text(remote.revision, encoding="ascii")

    total_files = len(remote.siblings)
    for index, sibling in enumerate(remote.siblings, start=1):
        if progress_cb:
            progress_cb(f"正在下载模型 {index}/{total_files}：{sibling.filename}")
        _download_direct_file(
            opener=opener,
            endpoint=endpoint,
            repo_id=repo_id,
            revision=remote.revision,
            sibling=sibling,
            snapshot_dir=snapshot_dir,
            progress_cb=progress_cb,
        )
    return snapshot_dir


def _fetch_remote_snapshot(
    repo_id: str,
    endpoint: str,
    proxy: str,
    *,
    opener: urllib.request.OpenerDirector | None = None,
) -> _RemoteSnapshot:
    client = opener or build_urllib_opener(proxy)
    path = urllib.parse.quote(repo_id, safe="/")
    url = f"{endpoint.rstrip('/')}/api/models/{path}?blobs=true"
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "UtaSyncNext/model-downloader",
            "Accept": "application/json",
        },
    )
    try:
        with client.open(request, timeout=60) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ModelDownloadError(f"读取模型仓库信息失败：HTTP {exc.code} {exc.reason}") from exc
    except Exception as exc:
        raise ModelDownloadError(f"读取模型仓库信息失败：{exc}") from exc
    return _parse_remote_snapshot(payload)


def _parse_remote_snapshot(payload: object) -> _RemoteSnapshot:
    if not isinstance(payload, dict):
        raise ModelDownloadError("模型仓库信息格式无效。")
    revision = str(payload.get("sha") or "").strip()
    if not revision or any(char not in "0123456789abcdefABCDEF" for char in revision):
        raise ModelDownloadError("模型仓库信息缺少有效修订号。")
    raw_siblings = payload.get("siblings")
    if not isinstance(raw_siblings, list):
        raise ModelDownloadError("模型仓库信息缺少文件清单。")

    siblings: list[_RemoteSibling] = []
    for raw in raw_siblings:
        if not isinstance(raw, dict):
            continue
        filename = str(raw.get("rfilename") or "").strip()
        if not filename:
            continue
        lfs = raw.get("lfs") if isinstance(raw.get("lfs"), dict) else {}
        size = _optional_positive_int(raw.get("size"))
        if size is None:
            size = _optional_positive_int(lfs.get("size"))
        digest = str(lfs.get("sha256") or lfs.get("oid") or "").strip().lower()
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            digest = ""
        siblings.append(_RemoteSibling(filename=filename, size=size, sha256=digest or None))

    total_size = sum(item.size or 0 for item in siblings) if siblings and all(item.size is not None for item in siblings) else None
    return _RemoteSnapshot(revision=revision.lower(), siblings=tuple(siblings), total_size=total_size)


def _download_direct_file(
    *,
    opener: urllib.request.OpenerDirector,
    endpoint: str,
    repo_id: str,
    revision: str,
    sibling: _RemoteSibling,
    snapshot_dir: Path,
    progress_cb: Callable[[str], None] | None,
) -> None:
    relative = PurePosixPath(sibling.filename)
    if relative.is_absolute() or ".." in relative.parts:
        raise ModelDownloadError(f"模型文件路径无效：{sibling.filename}")
    target = (snapshot_dir / Path(*relative.parts)).resolve()
    root = snapshot_dir.resolve()
    if target != root and root not in target.parents:
        raise ModelDownloadError(f"模型文件路径越界：{sibling.filename}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if _file_matches_sibling(target, sibling):
        return

    part = target.with_suffix(target.suffix + ".part")
    if part.exists() and sibling.size is not None and part.stat().st_size >= sibling.size:
        if part.stat().st_size == sibling.size and _file_matches_sibling(part, sibling):
            os.replace(part, target)
            return
        part.unlink(missing_ok=True)

    encoded_repo = urllib.parse.quote(repo_id, safe="/")
    encoded_file = urllib.parse.quote(sibling.filename, safe="/")
    url = f"{endpoint.rstrip('/')}/{encoded_repo}/resolve/{revision}/{encoded_file}"
    last_error: Exception | None = None
    for attempt in range(1, 4):
        try:
            _download_direct_file_once(
                opener=opener,
                url=url,
                part=part,
                sibling=sibling,
                progress_cb=progress_cb,
            )
            break
        except ModelDownloadError:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and _file_matches_sibling(part, sibling):
                os.replace(part, target)
                return
            if 400 <= exc.code < 500 and exc.code not in {408, 429}:
                raise ModelDownloadError(f"下载模型文件失败：{sibling.filename}：HTTP {exc.code}") from exc
            last_error = exc
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
            last_error = exc
        if attempt < 3:
            time.sleep(attempt * 2)
    else:
        raise ModelDownloadError(f"下载模型文件失败：{sibling.filename}：{last_error}")

    if not _file_matches_sibling(part, sibling):
        part.unlink(missing_ok=True)
        raise ModelDownloadError(f"模型文件校验失败：{sibling.filename}")
    os.replace(part, target)


def _download_direct_file_once(
    *,
    opener: urllib.request.OpenerDirector,
    url: str,
    part: Path,
    sibling: _RemoteSibling,
    progress_cb: Callable[[str], None] | None,
) -> None:
    resume_from = part.stat().st_size if part.exists() else 0
    headers = {
        "User-Agent": "UtaSyncNext/model-downloader",
        "Accept-Encoding": "identity",
    }
    if resume_from:
        headers["Range"] = f"bytes={resume_from}-"
    request = urllib.request.Request(url, headers=headers)
    with opener.open(request, timeout=90) as response:
        status = getattr(response, "status", 200)
        if resume_from and status != 206:
            resume_from = 0
        content_length = _optional_positive_int(response.headers.get("Content-Length"))
        expected_total = sibling.size
        if expected_total is None and content_length:
            expected_total = resume_from + content_length
        mode = "ab" if resume_from else "wb"
        written = resume_from
        last_report = written
        with part.open(mode) as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
                written += len(chunk)
                if expected_total and written > expected_total:
                    raise OSError(f"模型文件超过预期大小：{written} > {expected_total}")
                if progress_cb and written - last_report >= 16 * 1024 * 1024:
                    last_report = written
                    progress_cb(f"正在下载：{sibling.filename}（{written / 1024 / 1024:.0f} MB）")
        if expected_total and written < expected_total:
            raise OSError(f"模型文件下载不完整：{written} / {expected_total} bytes")


def _snapshot_cache_dir(model_root: Path, repo_id: str) -> Path:
    return model_root / f"models--{repo_id.replace('/', '--')}"


def _file_matches_sibling(path: Path, sibling: _RemoteSibling) -> bool:
    try:
        if not path.is_file():
            return False
        if sibling.size is not None and path.stat().st_size != sibling.size:
            return False
        if sibling.sha256:
            return _file_sha256(path) == sibling.sha256
        return True
    except OSError:
        return False


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def _optional_positive_int(value: object) -> int | None:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _snapshot_download(
    snapshot_download,
    repo_id: str,
    model_root: Path,
    endpoint: str | None,
    proxy: str | None,
) -> Path:
    with _temporary_proxy_env(proxy):
        _disable_hub_symlinks()
        return Path(
            snapshot_download(
                repo_id=repo_id,
                cache_dir=str(model_root),
                endpoint=endpoint,
                local_files_only=False,
                max_workers=2,
            )
        )


def _disable_hub_symlinks() -> None:
    """Force HuggingFace Hub caches to copy files instead of creating symlinks.

    huggingface_hub only catches PermissionError while creating snapshot
    links, but Windows reports missing symlink privilege as WinError 1314
    (ERROR_PRIVILEGE_NOT_HELD), which can surface as a plain OSError.  Setting
    the official disable switch avoids the failure for standard Windows users.
    """
    os.environ["HF_HUB_DISABLE_SYMLINKS"] = "1"
    try:
        from huggingface_hub import constants as hub_constants
    except Exception:
        return
    hub_constants.HF_HUB_DISABLE_SYMLINKS = True


@contextmanager
def _temporary_proxy_env(proxy_url: str | None) -> Iterator[None]:
    keys = [
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "HF_HOME",
        "HUGGINGFACE_HUB_CACHE",
        "HF_HUB_CACHE",
        "TRANSFORMERS_CACHE",
        "XDG_CACHE_HOME",
    ]
    # Keep large model payloads inside the configured HuggingFace cache_dir.
    # hf-xet may stage chunks in the user-level cache first, which makes our
    # Next-local progress monitor look frozen.
    keys.extend(("HF_HUB_DISABLE_XET", "HF_HUB_DISABLE_SYMLINKS", "HF_HUB_DISABLE_PROGRESS_BARS"))
    previous = {key: os.environ.get(key) for key in keys}
    previous_stdout = sys.stdout
    previous_stderr = sys.stderr
    try:
        apply_next_cache_env()
        # PyInstaller's windowed bootloader sets stdout/stderr to None. The
        # Hub's tqdm/file-download path writes to stderr even when its UI is
        # hidden, which otherwise surfaces as: NoneType has no attribute write.
        os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
        os.environ["HF_HUB_DISABLE_SYMLINKS"] = "1"
        if sys.stdout is None:
            sys.stdout = _NullWriter()
        if sys.stderr is None:
            sys.stderr = _NullWriter()
        if proxy_url:
            for key in ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"]:
                os.environ[key] = proxy_url
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        sys.stdout = previous_stdout
        sys.stderr = previous_stderr


def _dry_run_file_size(item: object) -> int | None:
    for attr in ("file_size", "size", "expected_size"):
        value = getattr(item, attr, None)
        if isinstance(value, int):
            return value
    return None


class _NullWriter(TextIOBase):
    """File-like sink for windowed/frozen processes without console streams."""

    def write(self, text: str) -> int:
        return len(text or "")

    def flush(self) -> None:
        return None

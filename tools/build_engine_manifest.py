from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a SHA256 manifest for split UtaSyncNext engine ZIP assets.")
    parser.add_argument("asset_dir", type=Path, help="Directory containing engine ZIP assets")
    parser.add_argument("output", type=Path, help="Manifest JSON path")
    parser.add_argument("--version", required=True, help="Engine runtime version")
    parser.add_argument("--base-url", required=True, help="Public URL prefix for assets")
    parser.add_argument(
        "--extra-asset",
        type=Path,
        action="append",
        default=[],
        help="Additional engine ZIP asset (repeatable), for example the bundled FFmpeg part",
    )
    parser.add_argument(
        "--extra-base-url",
        default="",
        help="Public URL prefix for --extra-asset files; defaults to --base-url",
    )
    args = parser.parse_args()

    asset_dir = args.asset_dir.resolve()
    assets: list[dict[str, object]] = []
    for path in sorted(asset_dir.glob("*.zip")):
        assets.append(_asset_entry(path, args.base_url))
    extra_base_url = args.extra_base_url or args.base_url
    existing_names = {str(item["name"]) for item in assets}
    for raw_path in args.extra_asset:
        path = raw_path.resolve()
        if not path.is_file():
            raise SystemExit(f"Extra asset not found: {path}")
        if path.name in existing_names:
            raise SystemExit(f"Duplicate asset name: {path.name}")
        assets.append(_asset_entry(path, extra_base_url))
        existing_names.add(path.name)
    if not assets:
        raise SystemExit(f"No ZIP assets found in {asset_dir}")

    payload = {
        "version": args.version,
        "total_size": sum(item["size"] for item in assets),
        "assets": assets,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {args.output} with {len(assets)} assets")
    return 0


def _asset_entry(path: Path, base_url: str) -> dict[str, object]:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "name": path.name,
        "url": f"{base_url.rstrip('/')}/{path.name}",
        "size": path.stat().st_size,
        "sha256": digest.hexdigest(),
    }


if __name__ == "__main__":
    raise SystemExit(main())

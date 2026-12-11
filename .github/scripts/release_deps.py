#!/usr/bin/env python3
"""将冷静态依赖以分片原子 Release 托管在公开构建仓库，零占用 10 GB Actions Cache。"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import os

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

# 单分片控制在 1.5 GiB 以内，远低于 GitHub Release 2 GiB 单文件限制。
DEFAULT_CHUNK_BYTES = 1500 * 1024 * 1024
MANIFEST_NAME = "manifest.json"
COPY_BUFFER_BYTES = 4 * 1024 * 1024


class CorruptBundleError(RuntimeError):
    """Confirmed integrity failure in a downloaded dependency Release."""

    def __init__(self, message: str, *, tag: str = "") -> None:
        super().__init__(message)
        self.tag = tag


def _is_not_found(result: subprocess.CompletedProcess[str]) -> bool:
    combined = f"{result.stderr}\n{result.stdout}"
    return "HTTP 404" in combined or '"status": "404"' in combined or "Not Found" in combined


def _is_complete_release(release: dict) -> bool:
    assets = {a["name"] for a in release.get("assets", [])}
    return MANIFEST_NAME in assets


def _run_gh(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:4])} failed: {result.stderr.strip()}")
    return result


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(COPY_BUFFER_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _fetch_release_by_tag(
    repo: str,
    tag: str,
    *,
    require_manifest: bool = True,
) -> dict | None:
    last_error = None
    for attempt in range(1, 4):
        result = _run_gh(["api", f"repos/{repo}/releases/tags/{tag}"], check=False)
        if result.returncode == 0:
            payload = json.loads(result.stdout)
            if require_manifest and not _is_complete_release(payload):
                return None
            return payload
        if _is_not_found(result):
            return None
        last_error = RuntimeError(
            f"gh api repos/{repo}/releases/tags/{tag} failed: {result.stderr.strip()}"
        )
        if attempt < 3:
            time.sleep(attempt * 5)
    raise last_error


def _list_releases(repo: str) -> list[dict]:
    result = _run_gh(
        ["api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"],
        check=False,
    )
    if result.returncode != 0:
        return []
    pages = json.loads(result.stdout) if result.stdout.strip() else []
    return [item for page in pages for item in page]


def find_matching_release(
    repo: str,
    tag: str,
    fallback_prefix: str = "",
) -> tuple[str, dict | None]:
    exact = _fetch_release_by_tag(repo, tag)
    if exact is not None:
        return "exact", exact
    if not fallback_prefix:
        return "miss", None
    candidates = []
    for release in _list_releases(repo):
        name = release.get("tag_name", "")
        if not name.startswith(fallback_prefix):
            continue
        if not _is_complete_release(release):
            continue
        candidates.append(release)
    if not candidates:
        return "miss", None
    candidates.sort(key=lambda r: r.get("created_at", ""), reverse=True)
    return "fallback", candidates[0]


def probe_release(repo: str, prefix: str, suffix: str) -> str | None:
    if not prefix or not suffix:
        return None
    candidates = []
    for release in _list_releases(repo):
        name = release.get("tag_name", "")
        if not (name.startswith(prefix) and name.endswith(suffix)):
            continue
        if not _is_complete_release(release):
            continue
        candidates.append(release)
    if not candidates:
        return None
    candidates.sort(key=lambda r: r.get("created_at", ""), reverse=True)
    return candidates[0]["tag_name"]


def _run_gh_retry(args: list[str], *, attempts: int = 3) -> subprocess.CompletedProcess[str]:
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            return _run_gh(args, check=True)
        except RuntimeError as error:
            last_error = error
            if attempt < attempts:
                print(
                    f"Retrying gh {args[0]} ({attempt}/{attempts}): {error}",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(attempt * 5)
    raise last_error


def _download_asset(repo: str, tag: str, name: str, destination: Path) -> Path:
    _run_gh_retry([
        "release", "download", tag,
        "--repo", repo,
        "--pattern", name,
        "--dir", str(destination),
        "--clobber",
    ])
    return destination / name


def download_bundle(
    *,
    repo: str,
    tag: str,
    output_dir: Path,
    fallback_prefix: str = "",
    workers: int = 4,
) -> tuple[str, str]:
    hit, release = find_matching_release(repo, tag, fallback_prefix)
    if release is None:
        return "miss", ""
    matched_tag = release["tag_name"]
    assets_by_name = {a["name"]: a for a in release.get("assets", [])}
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = _download_asset(repo, matched_tag, MANIFEST_NAME, output_dir)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CorruptBundleError(
            f"Invalid manifest JSON for {matched_tag}: {error}",
            tag=matched_tag,
        ) from error
    chunks = manifest.get("chunks", [])
    if not chunks:
        raise CorruptBundleError(f"Manifest has no chunks for {matched_tag}", tag=matched_tag)
    for entry in chunks:
        asset = assets_by_name.get(entry["name"])
        if asset is None:
            raise CorruptBundleError(
                f"Missing chunk asset {entry['name']} in {matched_tag}",
                tag=matched_tag,
            )
        if "size" in asset and asset["size"] != entry["size"]:
            raise CorruptBundleError(
                f"Asset size mismatch for {entry['name']} in {matched_tag}: "
                f"expected {entry['size']}, got {asset['size']}",
                tag=matched_tag,
            )

    def fetch_and_verify(entry: dict) -> None:
        part = _download_asset(repo, matched_tag, entry["name"], output_dir)
        actual_size = part.stat().st_size
        if actual_size != entry["size"]:
            raise CorruptBundleError(
                f"Chunk size mismatch for {entry['name']}: expected {entry['size']}, got {actual_size}",
                tag=matched_tag,
            )
        actual_sha = _sha256_file(part)
        if actual_sha != entry["sha256"]:
            raise CorruptBundleError(
                f"Chunk SHA-256 mismatch for {entry['name']}",
                tag=matched_tag,
            )

    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(chunks)))) as pool:
        list(pool.map(fetch_and_verify, chunks))
    return hit, matched_tag


def split_archive(input_file: Path, staging_dir: Path, chunk_bytes: int = DEFAULT_CHUNK_BYTES) -> dict:
    if not input_file.is_file():
        raise FileNotFoundError(f"Archive not found: {input_file}")
    if chunk_bytes <= 0:
        raise ValueError("chunk_bytes must be positive")
    staging_dir.mkdir(parents=True, exist_ok=True)
    chunks = []
    total = 0
    index = 0
    with input_file.open("rb") as src:
        while True:
            part_name = f"bundle.part-{index:03d}"
            part_path = staging_dir / part_name
            digest = hashlib.sha256()
            written = 0
            with part_path.open("wb") as dst:
                while written < chunk_bytes:
                    to_read = min(COPY_BUFFER_BYTES, chunk_bytes - written)
                    data = src.read(to_read)
                    if not data:
                        break
                    dst.write(data)
                    digest.update(data)
                    written += len(data)
            if written == 0:
                part_path.unlink(missing_ok=True)
                break
            chunks.append({"name": part_name, "size": written, "sha256": digest.hexdigest()})
            total += written
            index += 1
    if not chunks:
        raise ValueError(f"Archive is empty: {input_file}")
    return {"total_bytes": total, "chunks": chunks}


def prune_old_releases(repo: str, prefix: str, keep_tag: str, keep: int) -> list[str]:
    if not prefix or keep <= 0:
        return []
    family = [r for r in _list_releases(repo) if r.get("tag_name", "").startswith(prefix)]
    family.sort(key=lambda r: r.get("created_at", ""), reverse=True)
    kept_others = 0
    removed = []
    for release in family:
        name = release["tag_name"]
        if name == keep_tag:
            continue
        if _is_complete_release(release) and kept_others < keep - 1:
            kept_others += 1
            continue
        print(f"Pruning old dependency release {name}", file=sys.stderr, flush=True)
        result = _run_gh(
            ["release", "delete", name, "--repo", repo, "--yes", "--cleanup-tag"],
            check=False,
        )
        if result.returncode == 0:
            removed.append(name)
        else:
            print(
                f"::warning::Failed to prune dependency release {name}: {result.stderr.strip()}",
                file=sys.stderr,
                flush=True,
            )
    return removed


def upload_bundle(
    *,
    repo: str,
    tag: str,
    prefix: str,
    input_file: Path,
    keep: int = 2,
    chunk_bytes: int = DEFAULT_CHUNK_BYTES,
    replace: bool = False,
) -> dict:
    # 确认远端状态：非 404 错误直接抛出，已存在完整同 tag 资产时除非显式要求修复否则跳过。
    existing = _fetch_release_by_tag(repo, tag, require_manifest=False)
    if existing is not None and _is_complete_release(existing) and not replace:
        print(f"Dependency release {tag} already exists; skipping upload.", file=sys.stderr, flush=True)
        return {"skipped": True, "tag": tag}

    with tempfile.TemporaryDirectory(prefix="deps-upload-") as tmp:
        staging = Path(tmp)
        manifest = split_archive(input_file, staging, chunk_bytes=chunk_bytes)
        manifest["tag"] = tag
        manifest_path = staging / MANIFEST_NAME
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        # 仅在确认存在半成品或显式替换损坏 Release 时才先删除，再上传全部分片并以 manifest 提交。
        if existing is not None:
            _run_gh(["release", "delete", tag, "--repo", repo, "--yes", "--cleanup-tag"], check=True)
        _run_gh([
            "release", "create", tag,
            "--repo", repo,
            "--prerelease",
            "--title", tag,
            "--notes", f"Automated prebuilt dependency bundle ({manifest['total_bytes']} bytes).",
        ])
        for entry in manifest["chunks"]:
            _run_gh_retry([
                "release", "upload", tag, str(staging / entry["name"]),
                "--repo", repo, "--clobber",
            ])
        _run_gh_retry([
            "release", "upload", tag, str(manifest_path),
            "--repo", repo, "--clobber",
        ])
    prune_old_releases(repo, prefix, keep_tag=tag, keep=keep)
    return manifest


def reassemble_stream(input_dir: Path, out_stream) -> int:
    manifest_path = input_dir / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    total = 0
    for entry in manifest["chunks"]:
        part = input_dir / entry["name"]
        with part.open("rb") as src:
            while True:
                data = src.read(COPY_BUFFER_BYTES)
                if not data:
                    break
                out_stream.write(data)
                total += len(data)
    out_stream.flush()
    return total


def _write_outputs(values: dict[str, str]) -> None:
    target = os.environ.get("GITHUB_OUTPUT")
    if not target:
        return
    with Path(target).open("a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    dl = sub.add_parser("download")
    dl.add_argument("--repo", required=True)
    dl.add_argument("--tag", required=True)
    dl.add_argument("--output-dir", type=Path, required=True)
    dl.add_argument("--fallback-prefix", default="")

    pr = sub.add_parser("probe")
    pr.add_argument("--repo", required=True)
    pr.add_argument("--tag", default="")
    pr.add_argument("--prefix", default="")
    pr.add_argument("--input-hash", default="")

    ul = sub.add_parser("upload")
    ul.add_argument("--repo", required=True)
    ul.add_argument("--tag", required=True)
    ul.add_argument("--prefix", required=True)
    ul.add_argument("--input-file", type=Path, required=True)
    ul.add_argument("--keep", type=int, default=2)
    ul.add_argument("--replace", action="store_true")

    rs = sub.add_parser("reassemble")
    rs.add_argument("--input-dir", type=Path, required=True)

    args = parser.parse_args()
    try:
        if args.command == "download":
            corrupt = "false"
            try:
                hit, matched = download_bundle(
                    repo=args.repo,
                    tag=args.tag,
                    output_dir=args.output_dir,
                    fallback_prefix=args.fallback_prefix,
                )
            except CorruptBundleError as error:
                print(f"::warning::Release dependency bundle is corrupt: {error}", file=sys.stderr)
                shutil.rmtree(args.output_dir, ignore_errors=True)
                hit, matched = "miss", ""
                corrupt = "true" if error.tag == args.tag else "false"
            except Exception as error:
                print(f"::warning::Release dependency download failed: {error}", file=sys.stderr)
                shutil.rmtree(args.output_dir, ignore_errors=True)
                hit, matched = "miss", ""
            print(
                f"Release dependency lookup: hit={hit} tag={matched or 'none'} corrupt={corrupt}",
                file=sys.stderr,
            )
            _write_outputs({"hit": hit, "matched_tag": matched, "corrupt": corrupt})
            return 0
        if args.command == "probe":
            try:
                if args.tag:
                    exact = _fetch_release_by_tag(args.repo, args.tag)
                    matched = exact["tag_name"] if exact is not None else None
                else:
                    matched = probe_release(
                        repo=args.repo,
                        prefix=args.prefix,
                        suffix=f"-{args.input_hash}" if args.input_hash else "",
                    )
            except Exception as error:
                print(f"::warning::Release dependency probe failed: {error}", file=sys.stderr)
                matched = None
            found = "true" if matched else "false"
            print(f"Release dependency probe: found={found} tag={matched or 'none'}", file=sys.stderr)
            _write_outputs({"found": found, "matched_tag": matched or ""})
            return 0
        if args.command == "upload":
            upload_bundle(
                repo=args.repo,
                tag=args.tag,
                prefix=args.prefix,
                input_file=args.input_file,
                keep=args.keep,
                replace=args.replace,
            )
            return 0
        if sys.platform == "win32":
            import msvcrt

            msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
        reassemble_stream(args.input_dir, sys.stdout.buffer)
        return 0
    except Exception as error:
        print(f"release_deps error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

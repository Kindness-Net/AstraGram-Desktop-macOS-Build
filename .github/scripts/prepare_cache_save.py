"""Prune one cache family and enforce repo 10 GB quota before saving."""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import os

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
from datetime import datetime
import json
from pathlib import Path
import subprocess


def github_api(endpoint, *, paginate=False, method="GET"):
    command = ["gh", "api", "--method", method, endpoint]
    if paginate:
        command += ["--paginate", "--slurp"]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8")
    if result.returncode:
        # Concurrent eviction can remove a cache between listing and deletion.
        if method == "DELETE" and "HTTP 404" in result.stderr:
            return None
        raise RuntimeError(f"GitHub cache API {method} failed: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def cache_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def select_stale(caches, *, prefix, key, ref, started_at):
    if not prefix.endswith("-") or prefix.count("-") < 2:
        raise ValueError("A cache family including the architecture is required")
    if key == prefix or not key.startswith(prefix) or not ref.startswith("refs/"):
        raise ValueError("Invalid cache key or ref")
    family = [c for c in caches if c["ref"] == ref and c["key"].startswith(prefix)]
    if any(cache_time(c["created_at"]) > cache_time(started_at) for c in family):
        raise RuntimeError("A newer build has already saved this cache family")
    family.sort(key=lambda cache: cache_time(cache["created_at"]))
    return [c["id"] for c in family if c["key"] != key], any(
        c["key"] == key for c in family
    )


def estimate_payload_bytes(paths):
    """估算待上传目录体积，按目录原始大小做保守上界。"""
    total = 0
    for root in paths:
        if root.is_file():
            total += root.stat().st_size
            continue
        for entry in root.rglob("*"):
            try:
                if entry.is_file() and not entry.is_symlink():
                    total += entry.stat().st_size
            except OSError:
                continue
    return total


def select_evictions(caches, *, deleted_ids, retire_prefixes, protected_prefixes, max_repo_bytes, incoming_bytes, ref):
    """先清理已退役前缀，再在接近 10 GB 上限时按最久未访问顺序清理非保护条目。"""
    remaining = [c for c in caches if c["id"] not in deleted_ids]
    to_delete = []
    seen = set(deleted_ids)

    for cache in list(remaining):
        if cache.get("ref") == ref and any(cache["key"].startswith(p) for p in retire_prefixes):
            to_delete.append(cache["id"])
            seen.add(cache["id"])

    if not max_repo_bytes or max_repo_bytes <= 0:
        return to_delete

    survivors = [c for c in remaining if c["id"] not in seen]
    used = sum(int(c.get("size_in_bytes") or 0) for c in survivors)
    if used + incoming_bytes <= max_repo_bytes:
        return to_delete

    # 优先清理未受保护且最久未访问的缓存，避免触发 GitHub 随机淘汰热缓存。
    evictable = [
        c for c in survivors
        if not any(c["key"].startswith(p) for p in protected_prefixes)
    ]
    evictable.sort(key=lambda c: cache_time(c.get("last_accessed_at") or c["created_at"]))
    for cache in evictable:
        if used + incoming_bytes <= max_repo_bytes:
            break
        to_delete.append(cache["id"])
        used -= int(cache.get("size_in_bytes") or 0)
    return to_delete


def prepare_save(
    *,
    repository,
    run_id,
    attempt,
    prefix,
    key,
    ref,
    paths,
    api=github_api,
    retire_prefixes=(),
    protected_prefixes=(),
    max_repo_bytes=0,
    estimated_bytes=None,
):
    # Never delete the only remote copy if there is no local replacement.
    for path in paths:
        if not path.is_dir() or not any(path.iterdir()):
            raise ValueError(f"Missing or empty cache directory: {path}")
    if not paths:
        raise ValueError("At least one cache directory is required")
    run = api(f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}")
    # Snapshot all pages before deleting; deletion otherwise shifts pagination.
    pages = api(f"repos/{repository}/actions/caches?per_page=100", paginate=True)
    caches = [cache for page in pages for cache in page["actions_caches"]]
    stale, exists = select_stale(
        caches, prefix=prefix, key=key, ref=ref, started_at=run["run_started_at"]
    )
    incoming = (
        estimated_bytes
        if estimated_bytes is not None
        else (0 if exists else estimate_payload_bytes(paths))
    )
    extra = select_evictions(
        caches,
        deleted_ids=set(stale),
        retire_prefixes=tuple(retire_prefixes),
        protected_prefixes=tuple(protected_prefixes) + (prefix,),
        max_repo_bytes=max_repo_bytes,
        incoming_bytes=incoming,
        ref=ref,
    )
    for cache_id in stale + extra:
        print(f"Deleting old cache {cache_id} ({ref}, {prefix})")
        api(f"repos/{repository}/actions/caches/{cache_id}", method="DELETE")
    return not exists


def retire_prefixes_only(*, repository, ref, retire_prefixes, api=github_api):
    """直接清理已退役前缀的旧缓存条目，不触发新缓存上传。"""
    if not ref.startswith("refs/"):
        raise ValueError("Invalid ref")
    prefixes = tuple(p for p in retire_prefixes if p)
    if not prefixes:
        return []
    pages = api(f"repos/{repository}/actions/caches?per_page=100", paginate=True)
    caches = [cache for page in pages for cache in page["actions_caches"]]
    removed = []
    for cache in caches:
        if cache.get("ref") == ref and any(cache["key"].startswith(p) for p in prefixes):
            cache_id = cache["id"]
            print(f"Retiring legacy cache {cache_id} ({ref}, {cache['key']})")
            api(f"repos/{repository}/actions/caches/{cache_id}", method="DELETE")
            removed.append(cache_id)
    return removed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix")
    parser.add_argument("--key")
    parser.add_argument("--retire-only", action="store_true")
    parser.add_argument("--retire-prefix", action="append", default=[])
    parser.add_argument("--protect-prefix", action="append", default=[])
    parser.add_argument("--max-repo-bytes", type=int, default=0)
    parser.add_argument("--estimated-bytes", type=int)
    parser.add_argument("paths", nargs="*", type=Path)
    args = parser.parse_args()
    if args.retire_only:
        try:
            retire_prefixes_only(
                repository=os.environ["GITHUB_REPOSITORY"],
                ref=os.environ["GITHUB_REF"],
                retire_prefixes=args.retire_prefix,
            )
        except (RuntimeError, ValueError, KeyError, OSError) as error:
            message = str(error).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
            print(f"::warning::Legacy cache retirement skipped: {message}")
        return
    if not args.prefix or not args.key or not args.paths:
        parser.error("--prefix, --key, and at least one path are required unless --retire-only is set")
    ready = False
    try:
        ready = prepare_save(
            repository=os.environ["GITHUB_REPOSITORY"],
            run_id=os.environ["GITHUB_RUN_ID"],
            attempt=os.environ["GITHUB_RUN_ATTEMPT"],
            ref=os.environ["GITHUB_REF"],
            prefix=args.prefix,
            key=args.key,
            paths=args.paths,
            retire_prefixes=args.retire_prefix,
            protected_prefixes=args.protect_prefix,
            max_repo_bytes=args.max_repo_bytes,
            estimated_bytes=args.estimated_bytes,
        )
    except (RuntimeError, ValueError, KeyError, OSError) as error:
        message = str(error).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::warning::Cache upload skipped: {message}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"save={str(ready).lower()}\n")


if __name__ == "__main__":
    main()

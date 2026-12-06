#!/usr/bin/env python3
"""计算子模块指纹与 Rust 静态库指纹，并用压缩包复用全部 40+ 子模块工作树。"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import os

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse
import hashlib
from pathlib import Path
import subprocess


def gitlink_entries(repo_root: Path) -> list[tuple[str, str]]:
    """读取主仓库 HEAD 中全部 160000 子模块条目（路径与精确 SHA）。"""
    output = subprocess.check_output(
        ["git", "ls-tree", "-r", "HEAD"],
        cwd=repo_root,
        text=True,
        encoding="utf-8",
    )
    entries = []
    for line in output.splitlines():
        meta, sep, path = line.partition("\t")
        if not sep:
            continue
        parts = meta.split()
        if len(parts) >= 3 and parts[0] == "160000" and parts[1] == "commit":
            entries.append((path, parts[2]))
    entries.sort()
    return entries


def submodules_hash(entries: list[tuple[str, str]]) -> str:
    payload = "\n".join(f"{path} {sha}" for path, sha in entries) + "\n"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def rust_widget_hash(repo_root: Path, entries: list[tuple[str, str]], extra: str = "") -> str:
    wanted = {
        "Telegram/ThirdParty/twidget",
        "Telegram/ThirdParty/widget-sandbox",
        "Telegram/ThirdParty/nova-safe",
    }
    digest = hashlib.sha256()
    for path, sha in entries:
        if path in wanted:
            digest.update(f"{path}={sha}\n".encode("utf-8"))
    for rel in (
        "Telegram/cmake/build_widget_helper_rust.cmake",
        "Telegram/cmake/lib_widget_helper_rust.cmake",
    ):
        target = repo_root / rel
        if target.is_file():
            digest.update(f"{rel}\n".encode("utf-8"))
            digest.update(target.read_bytes())
    if extra:
        digest.update(extra.encode("utf-8"))
    return digest.hexdigest()[:32]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    fp = sub.add_parser("fingerprints")
    fp.add_argument("--repo", type=Path, required=True)
    fp.add_argument("--rust-extra", default="")
    fp.add_argument("--paths-file", type=Path)

    args = parser.parse_args()
    entries = gitlink_entries(args.repo)
    sub_hash = submodules_hash(entries)
    rust_hash = rust_widget_hash(args.repo, entries, extra=args.rust_extra)
    if args.paths_file is not None:
        args.paths_file.parent.mkdir(parents=True, exist_ok=True)
        args.paths_file.write_text(
            "\n".join(path for path, _ in entries) + "\n",
            encoding="utf-8",
            newline="\n",
        )
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as handle:
            handle.write(f"submodules_hash={sub_hash}\n")
            handle.write(f"rust_hash={rust_hash}\n")
            handle.write(f"submodule_count={len(entries)}\n")
    print(f"submodules_hash={sub_hash} rust_hash={rust_hash} count={len(entries)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

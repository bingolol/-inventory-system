#!/usr/bin/env python3
"""Move files/directories by a JSON map and rewrite path references.

moves.json::

    {
      "moves": {
        "docs/guide.md": "docs/ref/guide.md",
        "docs/templates": "docs/op/templates"
      }
    }

A key may be a file or a directory. Directory keys move every tracked file
below them. Explicit file keys win over directory keys.

Usage::

    python reorg_docs.py --moves moves.json --plan
    python reorg_docs.py --moves moves.json --apply [--allow-dirty]

``--plan`` validates sources/targets and counts references; writes nothing.
``--apply`` uses ``git mv``, rewrites Markdown links (recomputing relative
depth), rewrites plain path strings in tracked text files, and removes empty
source directories.

Files under ``HISTORY_PREFIX`` keep their body verbatim — an old path quoted in
an archived record is part of the record — so only their links are recomputed.
Point that constant elsewhere if a project archives under a different folder.
"""
from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import subprocess
import sys
from urllib.parse import unquote

TEXT_SUFFIXES = (
    ".md", ".py", ".js", ".jsx", ".ts", ".tsx", ".vue",
    ".yaml", ".yml", ".ps1", ".bat", ".cmd", ".json",
    ".toml", ".ini", ".txt", ".rst", ".html", ".htm", ".css", ".scss",
)
MAX_TEXT_BYTES = 2 * 1024 * 1024
# 历史区的旧路径常是叙述本身的一部分，只重算链接，不替换正文文字。
# 用 --history-prefix 覆盖；前后两处判断都算（搬进去的和本来就在里面的）。
HISTORY_PREFIX = "docs/历史/"

SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
LINK_RE = re.compile(
    r"(\[[^\]]*\]\()([^)\s]+)((?:\s+[\"'][^\"']*[\"'])?\))")
REF_RE = re.compile(r"^(\s*\[[^\]]+\]:\s*)(\S+)(.*)$", re.M)


def git(root: str, *args: str) -> subprocess.CompletedProcess:
    """Run a git command with UTF-8 output and unquoted Chinese paths."""
    return subprocess.run(
        ["git", "-C", root, "-c", "core.quotepath=false", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def tracked_files(root: str) -> list[str]:
    """Every path git tracks, as posix-style relative strings."""
    proc = git(root, "ls-files", "-z")
    if proc.returncode != 0:
        raise SystemExit("不是 git 仓库或 git 不可用")
    return [p for p in proc.stdout.split("\0") if p]


def fs_path(root: str, rel: str) -> str:
    """Turn a repo-relative posix path into an absolute OS path."""
    return os.path.join(root, *rel.split("/"))


def is_text(rel: str) -> bool:
    """Whether the extension is one we rewrite (code, config, docs)."""
    return rel.endswith(TEXT_SUFFIXES)


def read_text(root: str, rel: str) -> str | None:
    """Read a file as UTF-8; ``None`` when binary, oversize, or unreadable."""
    path = fs_path(root, rel)
    try:
        if os.path.getsize(path) > MAX_TEXT_BYTES:
            return None
        with open(path, encoding="utf-8", newline="") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return None


def write_text(root: str, rel: str, text: str) -> None:
    """Write UTF-8 without translating newlines, creating parent directories."""
    path = fs_path(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def load_moves(path: str) -> dict[str, str]:
    """Read ``{"moves": {...}}`` (or a bare map) into a normalised old->new dict."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except OSError as exc:
        raise SystemExit(f"读不到 moves 文件：{path}（{exc.strerror}）")
    except json.JSONDecodeError as exc:
        raise SystemExit(
            f"moves 文件不是合法 JSON：{path} 第 {exc.lineno} 行 {exc.msg}")
    raw = data.get("moves", data)
    if not isinstance(raw, dict):
        raise SystemExit("moves.json 必须是对象或包含 moves 对象")
    moves: dict[str, str] = {}
    for old, new in raw.items():
        old = str(old).replace("\\", "/").strip("/")
        new = str(new).replace("\\", "/").strip("/")
        if not old or not new:
            raise SystemExit(f"无效映射：{old!r} -> {new!r}")
        if old == new:
            continue
        if new == old or new.startswith(old + "/"):
            raise SystemExit(f"不支持把目录/文件搬进自身：{old} -> {new}")
        moves[old] = new
    return moves


def build_mapping(
    moves: dict[str, str], tracked: list[str]
) -> tuple[dict[str, str], dict[str, str]]:
    """Expand the move map to every tracked file; explicit file keys win."""
    explicit: dict[str, str] = {}
    dir_keys: dict[str, str] = {}
    for old, new in moves.items():
        if old in tracked:
            explicit[old] = new
        elif any(p.startswith(old + "/") for p in tracked):
            dir_keys[old] = new
        else:
            raise SystemExit(f"源路径不存在或未入库：{old}")

    mapping: dict[str, str] = {}
    for rel in tracked:
        if rel in explicit:
            mapping[rel] = explicit[rel]
            continue
        for old in sorted(dir_keys, key=len, reverse=True):
            if rel.startswith(old + "/"):
                mapping[rel] = dir_keys[old] + rel[len(old):]
                break
        else:
            mapping[rel] = rel
    return mapping, explicit


def validate_targets(root: str, mapping: dict[str, str]) -> None:
    """Refuse to run when a target already exists or two sources collide."""
    seen: dict[str, str] = {}
    for old, new in mapping.items():
        if old == new:
            continue
        if os.path.exists(fs_path(root, new)):
            raise SystemExit(f"目标已存在：{new}（来自 {old}）")
        if new in seen:
            raise SystemExit(f"两个源指向同一目标：{seen[new]} / {old} -> {new}")
        seen[new] = old


def dirty_paths(root: str, paths: list[str]) -> list[str]:
    """Return ``git status`` entries for any affected path with local changes."""
    bad: list[str] = []
    unique = sorted(set(paths))
    for i in range(0, len(unique), 40):
        chunk = unique[i:i + 40]
        proc = git(root, "status", "--porcelain", "--", *chunk)
        if proc.returncode != 0:
            continue
        bad.extend(line for line in proc.stdout.splitlines() if line.strip())
    return bad


def map_path(
    resolved: str, moved: dict[str, str], dir_keys: dict[str, str]
) -> tuple[str, bool]:
    """Map a resolved repo path through the moves; flag whether it changed."""
    if resolved in moved:
        return moved[resolved], True
    for old in sorted(dir_keys, key=len, reverse=True):
        if resolved == old or resolved.startswith(old + "/"):
            return dir_keys[old] + resolved[len(old):], True
    return resolved, False


def rewrite_target(
    target: str,
    old_rel: str,
    new_rel: str,
    moved: dict[str, str],
    dir_keys: dict[str, str],
) -> str:
    """Rewrite one link target, recomputing relative depth from the new location.

    Covers the three cases that break naive string replacement: target moved,
    source moved, and both moved.
    """
    if not target or target.startswith("<") or target.startswith("#"):
        return target
    if SCHEME_RE.match(target):
        return target

    path_part, separator, anchor = target.partition("#")
    if not path_part:
        return target

    trailing = path_part.endswith("/")
    root_style = path_part.startswith("/")
    raw_path = unquote(path_part)
    if root_style:
        resolved = posixpath.normpath(raw_path.lstrip("/"))
    else:
        resolved = posixpath.normpath(
            posixpath.join(posixpath.dirname(old_rel), raw_path))

    mapped, changed = map_path(resolved, moved, dir_keys)
    source_moved = posixpath.dirname(old_rel) != posixpath.dirname(new_rel)
    if not changed and not source_moved:
        return target

    if root_style:
        out = "/" + mapped
    else:
        out = posixpath.relpath(
            mapped, posixpath.dirname(new_rel) or ".")
    if trailing and not out.endswith("/"):
        out += "/"
    return out + (separator + anchor if separator else "")


def rewrite_markdown(
    text: str,
    old_rel: str,
    new_rel: str,
    moved: dict[str, str],
    dir_keys: dict[str, str],
) -> str:
    """Rewrite inline links and reference definitions in one Markdown document."""
    def inline(match: re.Match) -> str:
        """Keep the link text, rewrite the target."""
        return (match.group(1)
                + rewrite_target(match.group(2), old_rel, new_rel,
                                 moved, dir_keys)
                + match.group(3))

    def reference(match: re.Match) -> str:
        """Same rewrite for ``[label]: target`` definition lines."""
        return (match.group(1)
                + rewrite_target(match.group(2), old_rel, new_rel,
                                 moved, dir_keys)
                + match.group(3))

    text = LINK_RE.sub(inline, text)
    return REF_RE.sub(reference, text)


def replace_plain(text: str, moves: dict[str, str]) -> str:
    """Replace bare path strings (YAML titles, comments, prose) in one file."""
    for old in sorted(moves, key=len, reverse=True):
        new = moves[old]
        pattern = re.compile(
            r"(?<![\w./\\-])" + re.escape(old) + r"(?![\w-])")
        text = pattern.sub(lambda _match: new, text)
    return text


def count_references(root: str, files: list[str], keys: list[str]) -> dict[str, int]:
    """How many times each move key appears across tracked text files."""
    counts = {key: 0 for key in keys}
    for rel in files:
        if not is_text(rel):
            continue
        text = read_text(root, rel)
        if text is None:
            continue
        for key in keys:
            counts[key] += text.count(key)
    return counts


def prune_empty_dirs(root: str, old_paths: list[str]) -> None:
    """Remove directories left empty after the move (git does not track them)."""
    candidates: set[str] = set()
    for old in old_paths:
        parent = posixpath.dirname(old)
        while parent and parent != ".":
            candidates.add(parent)
            parent = posixpath.dirname(parent)
    for old in sorted(candidates, key=len, reverse=True):
        base = fs_path(root, old)
        if not os.path.isdir(base):
            continue
        try:
            if not os.listdir(base):
                os.rmdir(base)
        except OSError:
            pass


def main() -> int:
    """Validate the move map, then plan or apply it; 0 ok, 2 refused as dirty."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--moves", required=True, help="JSON move map")
    parser.add_argument("--root", default=".", help="repository root")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="validate, no writes")
    mode.add_argument("--apply", action="store_true", help="perform the move")
    parser.add_argument("--allow-dirty", action="store_true",
                        help="apply even when affected paths have local changes")
    parser.add_argument("--history-prefix", default=HISTORY_PREFIX,
                        metavar="PREFIX",
                        help="paths under PREFIX keep their body verbatim; "
                             f"only their links are rewritten "
                             f"(default: {HISTORY_PREFIX})")
    args = parser.parse_args()

    root = os.path.abspath(args.root)
    moves = load_moves(args.moves)
    tracked = tracked_files(root)
    mapping, explicit = build_mapping(moves, tracked)
    changed = {old: new for old, new in mapping.items() if old != new}
    dir_keys = {old: new for old, new in moves.items() if old not in explicit}

    validate_targets(root, mapping)

    dirty = dirty_paths(root, list(changed) + list(changed.values()))
    if args.plan:
        print(f"moves: {len(changed)} files "
              f"({len(explicit)} explicit, {len(changed) - len(explicit)} via dirs)")
        for old, new in list(changed.items())[:20]:
            print(f"  {old} -> {new}")
        if len(changed) > 20:
            print(f"  ... {len(changed) - 20} more")
        counts = count_references(root, tracked, list(moves))
        for key, count in sorted(counts.items(), key=lambda kv: -kv[1]):
            print(f"references: {key} = {count}")
        if dirty:
            print("WARNING: affected paths have local changes "
                  f"({len(dirty)} entries); --apply will refuse without "
                  "--allow-dirty")
            for line in dirty[:5]:
                print(f"  {line}")
        return 0

    if dirty and not args.allow_dirty:
        print("拒绝执行：受影响路径有未提交改动；先提交/清理，"
              "或确认后加 --allow-dirty")
        for line in dirty[:10]:
            print(f"  {line}")
        return 2

    contents: dict[str, str] = {}
    skipped_binary = 0
    for rel in tracked:
        if not is_text(rel):
            continue
        text = read_text(root, rel)
        if text is None:
            skipped_binary += 1
            continue
        contents[rel] = text

    for old, new in changed.items():
        os.makedirs(os.path.dirname(fs_path(root, new)), exist_ok=True)
        proc = git(root, "mv", old, new)
        if proc.returncode != 0:
            raise SystemExit(f"git mv 失败：{old} -> {new}\n{proc.stderr}")

    rewritten = 0
    history = args.history_prefix.strip("/") + "/"
    for old_rel, original in contents.items():
        new_rel = mapping.get(old_rel, old_rel)
        text = original
        if old_rel.endswith(".md"):
            text = rewrite_markdown(text, old_rel, new_rel, changed, dir_keys)
        # 搬进历史区的文件，正文也算档案：源位置和目标位置任一个在历史区都保护。
        in_history = (old_rel.startswith(history)
                      or new_rel.startswith(history))
        if not in_history:
            text = replace_plain(text, moves)
        if text != original or new_rel != old_rel:
            write_text(root, new_rel, text)
            rewritten += 1

    prune_empty_dirs(root, list(changed))

    print(f"moved: {len(changed)} files "
          f"({len(explicit)} explicit, {len(changed) - len(explicit)} via dirs)")
    print(f"rewritten: {rewritten} text files")
    if skipped_binary:
        print(f"skipped non-UTF-8/oversize: {skipped_binary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

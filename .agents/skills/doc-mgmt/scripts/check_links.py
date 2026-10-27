#!/usr/bin/env python3
"""Check relative links and anchors in Markdown files.

Usage:
    python check_links.py [--root PATH] [--no-git] [--all] [--scope PREFIX ...]

Scans root-level Markdown, everything under ``docs/``, and the skills under
``.agents/skills/`` (use ``--all`` to drop the scope restriction). Files
tracked by git are used when available; ``--no-git`` walks the tree instead.

``--all`` means "every Markdown file this filesystem knows about", so the two
modes differ by construction: with git it is every *tracked* file, with
``--no-git`` every file on disk, which includes untracked scratch folders.
Use git mode unless the directory is not a repository.

External URLs are ignored. Reports missing files and missing ``#anchors``.

A leading ``/`` is resolved against the repository root, which is what a local
preview does. Site-root links copied from GitHub (``/owner/repo/blob/...``) are
therefore reported as missing under ``--all``; they are not broken on GitHub.

Exit code: 0 = clean, 1 = broken links found.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import unicodedata
from urllib.parse import unquote

SKIP_DIRS = {
    ".git", "node_modules", "dist", "build", ".venv", "venv",
    "__pycache__", ".pytest_cache", ".mypy_cache",
}
# 默认检查范围：根目录 md 之外，只扫这两个前缀。用 --scope 可整体替换，
# 例如别的项目把文档放在 doc/ 而不是 docs/。
DEFAULT_SCOPES = ("docs", ".agents/skills")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
REF_RE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*(\S+)")
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def slug(text: str) -> str:
    """Approximate GitHub's heading anchor slug (keeps CJK and ``-_``)."""
    out = []
    for ch in text.strip().lower():
        if ch in "-_ ":
            out.append(ch)
        elif ch.isalnum():
            out.append(ch)
        elif unicodedata.category(ch).startswith("M"):
            out.append(ch)
    return "".join(out).replace(" ", "-")


def heading_text(raw: str) -> str:
    """Strip inline markup, keeping the text that GitHub keeps in the anchor.

    Inline code contributes its *content* verbatim: ``## 用 `--all` 参数``
    anchors to ``#用---all-参数``. Its content is parked behind placeholders
    first, otherwise ``[a](b)`` or ``*x*`` inside code would be stripped as if
    it were Markdown.
    """
    parked: list[str] = []

    def park(match: re.Match) -> str:
        parked.append(match.group(0).replace("`", ""))
        return f"\x00{len(parked) - 1}\x00"

    raw = INLINE_CODE_RE.sub(park, raw)
    raw = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", raw)
    raw = re.sub(r"(\*\*|__)(.*?)\1", r"\2", raw)
    raw = raw.replace("*", "")
    for index, code in enumerate(parked):
        raw = raw.replace(f"\x00{index}\x00", code)
    return raw.strip()


def anchors_of(path: str) -> set[str]:
    """Return every anchor GitHub would generate for the headings in a file."""
    anchors: dict[str, int] = {}
    in_fence = False
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            text = line.rstrip("\r\n")
            if FENCE_RE.match(text):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            match = HEADING_RE.match(text)
            if not match:
                continue
            base = slug(heading_text(match.group(2)))
            if not base:
                continue
            seen = anchors.get(base, 0)
            anchors[base] = seen + 1
            if seen:
                anchors[f"{base}-{seen}"] = 1
    return set(anchors)


def git_markdown_files(
    root: str, all_files: bool, scopes: tuple[str, ...]
) -> list[str] | None:
    """Tracked Markdown via ``git ls-files``; ``None`` when git is unusable."""
    try:
        proc = subprocess.run(
            ["git", "-C", root, "-c", "core.quotepath=false",
             "ls-files", "-z", "--", "*.md"],
            capture_output=True,
        )
    except FileNotFoundError:
        return None
    if proc.returncode != 0:
        return None
    files = [p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p]
    return [p for p in files if in_scope(p, all_files, scopes)]


def in_scope(rel: str, all_files: bool, scopes: tuple[str, ...]) -> bool:
    """Whether a Markdown path belongs to the checked set.

    Root-level files are always in scope; everything else must sit under one of
    ``scopes``. ``.agents/skills/`` is a default scope on purpose: the doc-mgmt
    skill documents itself, and an unchecked skill is exactly where broken
    links survive. ``--all`` drops the restriction entirely.
    """
    if all_files or "/" not in rel:
        return True
    return any(rel.startswith(scope.strip("/") + "/") for scope in scopes)


def walk_markdown_files(
    root: str, all_files: bool, scopes: tuple[str, ...]
) -> list[str]:
    """Collect Markdown by walking the tree (fallback without git)."""
    # 范围里出现的隐藏目录必须能走进去，否则 .agents 这类目录会被整体跳过。
    hidden_scopes = {s.split("/")[0] for s in scopes if s.startswith(".")}
    found: list[str] = []
    for base, dirs, names in os.walk(root):
        dirs[:] = sorted(
            d for d in dirs
            if d not in SKIP_DIRS
            and (all_files or not d.startswith(".") or d in hidden_scopes)
        )
        for name in names:
            if name.endswith(".md"):
                rel = os.path.relpath(os.path.join(base, name), root)
                found.append(rel.replace(os.sep, "/"))
    return sorted(p for p in found if in_scope(p, all_files, scopes))


def check(root: str, files: list[str]) -> list[str]:
    """Return ``file:line: PROBLEM target`` strings for every broken reference."""
    errors: list[str] = []
    anchor_cache: dict[str, set[str]] = {}

    for rel in files:
        path = os.path.join(root, rel)
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError as exc:
            errors.append(f"{rel}:0: READ ERROR {exc}")
            continue

        in_fence = False
        for lineno, line in enumerate(lines, 1):
            if FENCE_RE.match(line):
                in_fence = not in_fence
                continue
            if in_fence:
                continue

            clean = INLINE_CODE_RE.sub("", line)
            targets = LINK_RE.findall(clean) + REF_RE.findall(clean)
            for target in targets:
                target = target.strip()
                if (not target or target.startswith("<")
                        or SCHEME_RE.match(target)):
                    continue

                file_part, _, fragment = target.partition("#")
                fragment = unquote(fragment)

                if target.startswith("#"):
                    dest_rel = rel
                    dest = path
                else:
                    raw = unquote(file_part)
                    if raw.startswith("/"):
                        dest = os.path.normpath(
                            os.path.join(root, raw.lstrip("/")))
                    else:
                        dest = os.path.normpath(
                            os.path.join(os.path.dirname(path), raw))
                    dest_rel = os.path.relpath(dest, root).replace(os.sep, "/")

                if not os.path.exists(dest):
                    errors.append(f"{rel}:{lineno}: MISSING FILE {target}")
                    continue

                if fragment and dest.lower().endswith(".md"):
                    if dest not in anchor_cache:
                        anchor_cache[dest] = anchors_of(dest)
                    if fragment not in anchor_cache[dest]:
                        errors.append(
                            f"{rel}:{lineno}: MISSING ANCHOR "
                            f"#{fragment} -> {dest_rel}")

    return errors


def main() -> int:
    """Parse arguments, run the check, print a summary; 1 when anything is broken."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    parser.add_argument("--no-git", action="store_true",
                        help="walk the tree instead of using git ls-files")
    parser.add_argument("--all", action="store_true",
                        help="check every tracked Markdown file, ignoring scopes")
    parser.add_argument("--scope", action="append", metavar="PREFIX",
                        help="check Markdown under PREFIX (repeatable); "
                             "root-level files are always checked. "
                             "default: " + ", ".join(DEFAULT_SCOPES))
    args = parser.parse_args()

    root = os.path.abspath(args.root)
    scopes = tuple(args.scope) if args.scope else DEFAULT_SCOPES
    # `--scope .`（或空串）意思就是全仓，等同于 --all，避免退化成只查根目录。
    all_files = args.all or any(s.strip("/") in ("", ".") for s in scopes)
    files = None if args.no_git else git_markdown_files(root, all_files, scopes)
    if files is None:
        files = walk_markdown_files(root, all_files, scopes)

    errors = check(root, files)
    print(f"files: {len(files)}  errors: {len(errors)}")
    for error in errors:
        print(error)
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())

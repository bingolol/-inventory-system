#!/usr/bin/env python3
"""工具地图的清单层生成脚本。

地图分两层，这里是下面那层：

- `mcp_server/tool_map.py`（手写）：动线、分岔判据、接入口、状态语义、已知缺口。给判断。
- `mcp_server/tool_map_index.py`（本脚本生成）：全量工具按动线归组。给清单。

清单只写**工具名与归组**，不抄描述与参数：每个工具的描述本来就在 `tools/list`
里，助手手里有一份，再抄一遍既贵又会漂。清单补的是契约里没有的那个维度——
「这些工具该按什么顺序用、哪几个属于同一步」。

工具增删、改名或换组之后不重新生成，`--check` 与 tests/unit/test_tool_map.py
都会报错。

用法：
    python scripts/generate_tool_map.py          # 生成并落盘
    python scripts/generate_tool_map.py --check  # 只校验落盘与代码一致
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

OUTPUT = REPO_ROOT / "mcp_server" / "tool_map_index.py"

# 一行不超过这个宽度，纯粹为了 diff 好读。
WRAP = 92


def _write_specs() -> set[str]:
    """当前会话里注册为 WriteTool 规格的工具名（写身份的唯一来源）。"""
    from mcp_server import tools
    from mcp_server.tool_spec import WriteTool

    return {value.operation for value in vars(tools).values() if isinstance(value, WriteTool)}


def _wrap(names: list[str], indent: str = "") -> list[str]:
    """把工具名按宽度折行，用 ` · ` 连接，保持组内顺序。"""
    lines: list[str] = []
    current = indent
    for index, name in enumerate(names):
        token = f"`{name}`"
        separator = " · " if index else ""
        if len(current) + len(separator) + len(token) > WRAP and index:
            lines.append(current.rstrip())
            current = indent + token
        else:
            current += separator + token
    if current.strip():
        lines.append(current.rstrip())
    return lines


def render() -> str:
    """生成 mcp_server/tool_map_index.py 的完整内容。"""
    from mcp_server import tools
    from mcp_server.tool_map import FLOWS

    templates = {t["name"]: t for t in tools.TOOL_TEMPLATES}
    writes = _write_specs()

    listed = [name for _title, _note, names in FLOWS for name in names]
    duplicates = sorted({name for name in listed if listed.count(name) > 1})
    if duplicates:
        raise SystemExit(f"FLOWS 里重复登记: {duplicates}")
    unknown = sorted(set(listed) - set(templates))
    if unknown:
        raise SystemExit(f"FLOWS 引用了不存在的工具: {unknown}")
    missing = sorted(set(templates) - set(listed))
    if missing:
        raise SystemExit(f"以下工具没有归入任何流程，请补进 FLOWS: {missing}")

    write_count = sum(1 for name in templates if name in writes)
    total = len(templates)

    body: list[str] = []
    body.append("## 全量工具按动线归组")
    body.append("")
    body.append(
        f"共 {total} 个工具：写 {write_count} / 读 {total - write_count}。"
        "这里只给名字和归组——按顺序看，同一步该用哪几个就在一起。"
        "参数、合法值、返回结构以运行时契约为准，不在这张图上。"
    )
    body.append("")
    for title, note, names in FLOWS:
        body.append(f"**{title}**（{len(names)}）")
        body.append("")
        body.append(note + "。")
        body.append("")
        body.extend(_wrap(names))
        body.append("")
    inventory = "\n".join(body).rstrip() + "\n"

    header = f'''"""工具清单（生成文件，不要手改）。

由 `python scripts/generate_tool_map.py` 从 `mcp_server.tools` 的运行时契约与
`mcp_server.tool_map.FLOWS` 生成。工具增删、改名或换归组之后必须重新生成；
`--check` 与 `tests/unit/test_tool_map.py` 都会比对落盘内容与代码是否一致。

正文在 `mcp_server/tool_map.py`，这里只是它的附录。
"""
from __future__ import annotations

TOOL_COUNT = {total}
WRITE_COUNT = {write_count}

TOOL_INVENTORY = """\\
{inventory}"""
'''
    return header


def main() -> int:
    parser = argparse.ArgumentParser(description="生成工具清单并校验漂移")
    parser.add_argument("--check", action="store_true", help="只校验，不写盘")
    args = parser.parse_args()

    content = render()
    if args.check:
        current = OUTPUT.read_text(encoding="utf-8") if OUTPUT.exists() else ""
        if current != content:
            print(f"{OUTPUT.relative_to(REPO_ROOT)} 与当前工具契约不一致，"
                  "请运行 python scripts/generate_tool_map.py")
            return 1
        print("工具清单与工具契约一致")
        return 0

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(content, encoding="utf-8", newline="\n")
    print(f"已写出 {OUTPUT.relative_to(REPO_ROOT)}（{len(content.splitlines())} 行）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

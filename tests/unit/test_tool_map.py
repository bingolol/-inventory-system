"""工具地图的护栏：清单必须与契约同步，地图里点到的东西必须真实存在。

地图分两层，判据各不相同：

- `mcp_server/tool_map_index.py` 是生成文件，判据是「与运行时工具契约逐字一致」，
  靠重跑生成器比对，人工不必来回看；
- `mcp_server/tool_map.py` 是手写文件，判据是「引用不悬空」——地图里凡是用反引号
  点名的工具，都必须在工具契约里真实存在。写地图时最容易犯的错不是写错流程，
  而是顺手写一个听起来很合理、实际不存在的工具名，助手照着调就是一次空调用。

还有一条比上面两条更要紧的：这份地图得**真的能被助手拿到**。地图放在文件里、
没挂成工具，等于没写——所以第一组用例检查的是挂载，不是内容。
"""
import importlib.util
import re
from pathlib import Path

import pytest

import models  # noqa: F401  —— 确认测试跑在项目环境里，路径由 conftest 保证

REPO_ROOT = Path(__file__).resolve().parents[2]
GENERATOR = REPO_ROOT / "scripts" / "generate_tool_map.py"
INDEX_FILE = REPO_ROOT / "mcp_server" / "tool_map_index.py"
MANUALS = ("expense.md", "purchase-sales.md", "invoice.md",
           "settlement.md", "asset-inventory.md", "period-tax.md")


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_tool_map", GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def generator():
    return _load_generator()


@pytest.fixture(scope="module")
def tool_names():
    from mcp_server import tools

    return {template["name"] for template in tools.TOOL_TEMPLATES}


@pytest.fixture(scope="module")
def map_module():
    from mcp_server import tool_map

    return tool_map


# ---------------------------------------------------------------- 挂载：能被拿到

def test_tool_map_is_registered_as_tool(tool_names):
    """地图必须是助手看得见的工具，否则读者拿不到。"""
    assert "get_tool_map" in tool_names, "get_tool_map 没进 TOOL_TEMPLATES"

    from mcp_server import tools

    assert "get_tool_map" in tools.TOOL_HANDLERS, "get_tool_map 没进 TOOL_HANDLERS"
    template = next(t for t in tools.TOOL_TEMPLATES if t["name"] == "get_tool_map")
    schema = template["inputSchema"]
    assert schema["properties"] == {}, "地图不该要参数：要参数就多了个猜的门槛"
    assert template["description"].startswith("只读："), "只读工具的描述以「只读：」开头"


def test_tool_returns_the_whole_map(map_module):
    result = map_module.render()

    assert len(result) > 3000, "地图太短，大概只剩标题"
    for title, _note, _names in map_module.FLOWS:
        assert title in result, f"地图正文缺动线「{title}」"
    assert "全量工具按动线归组" in result, "地图缺附录清单"


def test_handler_returns_map_without_account_context(map_module):
    """地图是静态文本，不该因为没选账本就调不出来。"""
    from mcp_server import tools

    payload = tools.get_tool_map({})

    assert payload["ok"] is True
    assert payload["tool_map"] == map_module.render()


# ---------------------------------------------------------------- 清单：与契约同步

def _index_names(text):
    return set(re.findall(r"`([a-z][a-z0-9_]*)`", text))


def test_index_lists_every_tool_exactly_once(tool_names, map_module):
    listed = [name for _title, _note, names in map_module.FLOWS for name in names]

    assert len(listed) == len(set(listed)), (
        f"FLOWS 里有重复登记：{sorted({n for n in listed if listed.count(n) > 1})}"
    )
    assert set(listed) == tool_names, (
        f"归组与契约不一致：缺 {sorted(tool_names - set(listed))}，"
        f"多 {sorted(set(listed) - tool_names)}"
    )
    assert _index_names(INDEX_FILE.read_text(encoding="utf-8")) == tool_names


def test_index_matches_generator_output(generator):
    """漂移判据：落盘清单必须等于此刻重新生成的内容。"""
    current = INDEX_FILE.read_text(encoding="utf-8")

    assert current == generator.render(), (
        "tool_map_index.py 与当前工具契约不一致，请运行 "
        "python scripts/generate_tool_map.py"
    )


def test_every_flow_group_has_tools(map_module):
    for title, note, names in map_module.FLOWS:
        assert names, f"流程「{title}」没有登记任何工具"
        assert note, f"流程「{title}」缺一句说明"


def test_every_flow_has_a_way_out(map_module):
    """只读工具不该被塞进写动线里冒充业务动作。"""
    from mcp_server.tool_spec import WriteTool
    from mcp_server import tools

    writes = {value.operation for value in vars(tools).values()
              if isinstance(value, WriteTool)}
    grouped = {name for _title, _note, names in map_module.FLOWS for name in names}

    assert writes <= grouped, f"写工具没归入任何动线：{sorted(writes - grouped)}"


# ---------------------------------------------------------------- 正文：引用不悬空

def test_map_cites_only_real_tools(tool_names, map_module):
    """地图里反引号点名的工具必须存在；其余反引号内容走白名单。

    白名单只放「不是工具、但地图必须点名的东西」：状态值、字段名、通配前缀、
    手册名。新增条目要能说清为什么它不是工具。
    """
    allowed = {
        # 状态与字段
        "dry_run", "dry_run=true", "pending_confirmation", "confirm_token",
        "approved=false", "payment_method", "true", "false",
        # 字段名：get_report_fill_list 回执里的候选版本线索，不是可调用的工具
        "compare_version_id",
        # 通配前缀：正文讲的是「这一类」，不是某一个工具
        "add_*", "list_*", "reverse_*", "delete_*",
        # 手册与技能
        "finance-agent", "references/", *MANUALS,
    }
    cited = set(re.findall(r"`([^`\n]+)`", map_module.PROSE))

    # `basis` is not a tool name: it is a mandatory, nonempty real-evidence
    # input to this specifically named tool. If the runtime contract changes or
    # the prose loses its association, the reference must fail rather than hide.
    from mcp_server import tools
    switch = next(t for t in tools.TOOL_TEMPLATES if t["name"] == "switch_taxpayer_type")
    schema = switch["inputSchema"]
    assert "basis" in schema["required"]
    assert schema["properties"]["basis"]["type"] == "string"
    assert schema["properties"]["basis"]["minLength"] >= 1
    assert re.search(r"`switch_taxpayer_type`[^\n]*`basis`", map_module.PROSE)
    allowed.add("basis")

    unknown = sorted(cited - allowed - tool_names)
    assert not unknown, f"地图里点名了不存在的工具或未登记的词：{unknown}"


def test_map_points_at_manuals(map_module):
    for manual in MANUALS:
        assert manual in map_module.PROSE, f"地图缺少指向 {manual} 的入口"


def test_map_states_known_coverage_gaps(map_module):
    """已知缺口写在图上，助手才不至于拿别的工具凑。"""
    text = map_module.PROSE

    assert "银行对账" in text and "没有工具" in text
    assert "第一个账户" in text


def test_map_says_contract_wins(map_module):
    """地图不是权威：参数与合法值必须以契约为准，冲突要报出来。"""
    assert "以运行时契约为准" in map_module.PROSE
    assert "冲突" in map_module.PROSE

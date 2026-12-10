"""utils.dataclass_compat 单元测试：验证 Python 3.8 兼容路径与 3.10+ 原生语义对齐。"""
from __future__ import annotations

import dataclasses
import inspect
import sys

import pytest

from utils import dataclass_compat
from utils.dataclass_compat import _apply_kw_only_compat, dataclass
from helpers import field


def _decorate_as_py38(monkeypatch, **kwargs):
    """在 Python 3.10+ 环境中通过 monkeypatch 强制走 3.8 兼容分支。"""
    monkeypatch.setattr(dataclass_compat.sys, "version_info", (3, 8, 10, "final", 0))
    return dataclass(**kwargs)


class TestKwOnlyStandalone:
    """无基类的 @dataclass(kw_only=True) 在 3.8 兼容路径下的语义。"""

    def test_kwargs_and_defaults_with_non_default_after_default(self, monkeypatch):
        @(_decorate_as_py38(monkeypatch, kw_only=True))
        class Sample:
            label: str = "default-label"
            required_id: int
            tags: list[str] = dataclasses.field(default_factory=list)
            seen_post_init: bool = dataclasses.field(init=False, default=False)

            def __post_init__(self):
                self.seen_post_init = True

        a = Sample(required_id=1)
        b = Sample(required_id=2, label="custom")
        a.tags.append("x")

        assert a.label == "default-label"
        assert a.required_id == 1
        assert a.tags == ["x"]
        assert a.seen_post_init is True
        assert b.label == "custom"
        assert b.tags == []  # default_factory 独立实例化，不共享可变列表
        assert dataclasses.is_dataclass(Sample)
        assert dataclasses.asdict(b)["required_id"] == 2
        c = dataclasses.replace(b, label="replaced")
        assert c.label == "replaced"
        assert c.required_id == 2
        assert c != b

    def test_positional_args_rejected(self, monkeypatch):
        @(_decorate_as_py38(monkeypatch, kw_only=True))
        class StrictKw:
            a: int = 0
            b: str = "ok"

        with pytest.raises(TypeError, match=r"takes 1 positional argument"):
            StrictKw(1)

        with pytest.raises(TypeError, match=r"takes 1 positional argument"):
            StrictKw(1, "ok")

        with pytest.raises(TypeError, match=r"takes 1 positional argument"):
            StrictKw(1, b="ok")

    def test_missing_required_and_unexpected_kw_rejected(self, monkeypatch):
        @(_decorate_as_py38(monkeypatch, kw_only=True))
        class StrictKw:
            a: int = 1
            b: str

        with pytest.raises(TypeError, match="required keyword-only"):
            StrictKw(a=2)

        with pytest.raises(TypeError, match="unexpected keyword"):
            StrictKw(b="hi", extra=99)

    def test_frozen_with_kw_only(self, monkeypatch):
        @(_decorate_as_py38(monkeypatch, kw_only=True, frozen=True))
        class FrozenKw:
            code: str = "C0"
            value: int

        obj = FrozenKw(value=10)
        assert obj.code == "C0"
        assert obj.value == 10
        with pytest.raises(dataclasses.FrozenInstanceError):
            obj.value = 20
        with pytest.raises(TypeError, match=r"takes 1 positional argument"):
            FrozenKw("C0", value=10)


class TestKwOnlyWithBaseDataclass:
    """单层继承普通 @dataclass 基类（对齐 Command 基类 + 31 个命令子类形状）。"""

    def test_base_fields_positional_or_kw_and_sub_fields_kw_only(self, monkeypatch):
        @dataclasses.dataclass
        class BaseCmd:
            account_id: int
            operator: str

        @(_decorate_as_py38(monkeypatch, kw_only=True))
        class SubCmd(BaseCmd):
            name: str = ""
            kind: str
            note: str = "n/a"

        # 1. 全关键字传参
        c1 = SubCmd(account_id=7, operator="boss", kind="sale")
        assert (c1.account_id, c1.operator, c1.name, c1.kind, c1.note) == (7, "boss", "", "sale", "n/a")

        # 2. 基类字段位置传参 + 子类字段关键字传参（与 Python 3.10+ 原生一致）
        c2 = SubCmd(7, "boss", kind="sale", name="order-1")
        assert c2.name == "order-1"
        assert c2.account_id == 7

        # 3. 试图把子类字段当第 3 个位置实参传入 → 必须拒绝（即使必填关键字已齐）
        with pytest.raises(TypeError, match=r"takes 3 positional arguments"):
            SubCmd(7, "boss", "order-1", kind="sale")

        # 4. 重复给同一基类字段传位置 + 关键字 → 必须拒绝
        with pytest.raises(TypeError, match="multiple values"):
            SubCmd(7, "boss", account_id=2, kind="sale")

        # 5. 签名参数类别校验：基类 POSITIONAL_OR_KEYWORD，子类 KEYWORD_ONLY
        sig = inspect.signature(SubCmd.__init__)
        assert sig.parameters["account_id"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        assert sig.parameters["operator"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        assert sig.parameters["name"].kind is inspect.Parameter.KEYWORD_ONLY
        assert sig.parameters["kind"].kind is inspect.Parameter.KEYWORD_ONLY

    def test_parity_with_native_py310(self):
        assert sys.version_info >= (3, 10), "本对拍用例运行在开发/构建机 Python 3.10+ 环境"
        @dataclasses.dataclass
        class Base:
            account_id: int
            operator: str

        @dataclasses.dataclass(kw_only=True)
        class NativeSub(Base):
            name: str = ""
            kind: str

        class CompatSub(Base):
            name: str = ""
            kind: str

        CompatSub = _apply_kw_only_compat(CompatSub)

        n1 = NativeSub(account_id=7, operator="u", kind="k")
        c1 = CompatSub(account_id=7, operator="u", kind="k")
        assert dataclasses.asdict(n1) == dataclasses.asdict(c1)

        n2 = NativeSub(7, "u", kind="k", name="x")
        c2 = CompatSub(7, "u", kind="k", name="x")
        assert dataclasses.asdict(n2) == dataclasses.asdict(c2)

        for cls in (NativeSub, CompatSub):
            with pytest.raises(TypeError, match=r"takes 3 positional arguments"):
                cls(7, "u", "x", kind="k")


class TestPassthroughModes:
    """普通 @dataclass 与 3.10+ 公共入口直通。"""

    def test_plain_dataclass_on_py38_passthrough(self, monkeypatch):
        monkeypatch.setattr(dataclass_compat.sys, "version_info", (3, 8, 10, "final", 0))

        @dataclass
        class Plain:
            x: int
            y: str = "y"

        @dataclass(frozen=True)
        class FrozenPlain:
            x: int

        p = Plain(10)
        assert (p.x, p.y) == (10, "y")
        fp = FrozenPlain(5)
        assert fp.x == 5
        with pytest.raises(dataclasses.FrozenInstanceError):
            fp.x = 6

    def test_public_decorator_on_current_python(self):
        @dataclass(kw_only=True)
        class CurrentKw:
            opt: str = "d"
            req: int

        obj = CurrentKw(req=42)
        assert (obj.opt, obj.req) == ("d", 42)
        with pytest.raises(TypeError):
            CurrentKw("d", 42)

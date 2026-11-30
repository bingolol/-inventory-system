"""Python 3.8–3.9 的 ``dataclass(kw_only=True)`` 兼容封装。

Python 3.10+ 直接转发标准库 ``dataclasses.dataclass``；
Python 3.8–3.9 在 ``kw_only=True`` 时以 ``init=False`` 调用标准库生成字段元数据与
``__repr__``/``__eq__``/``frozen`` 等方法（避开 3.8 位置参数顺序限制），再按原生
3.10+ 语义构造 ``__init__``：基类继承的非 ``kw_only`` 字段仍接受位置或关键字实参，
本类声明的字段强制仅关键字实参，同时支持默认值、``default_factory``、``frozen``
与 ``__post_init__``。
"""
from __future__ import annotations

import dataclasses
import inspect
import sys
from typing import Any, Callable, Optional

_MISSING = dataclasses.MISSING
_FIELD = dataclasses._FIELD
_FIELD_INITVAR = dataclasses._FIELD_INITVAR


def _build_kw_only_init(
    cls: type,
    *,
    frozen: bool,
    own_kw_only_names: frozenset[str],
) -> Callable[..., None]:
    """按 Python 3.10+ ``kw_only=True`` 语义为类生成 ``__init__``。"""
    all_fields = list(cls.__dataclass_fields__.values())
    pos_or_kw_fields = []
    kw_only_fields = []
    non_init_fields = []
    initvar_names = []

    for f in all_fields:
        is_kw = f.name in own_kw_only_names
        if f._field_type is _FIELD_INITVAR:
            initvar_names.append(f.name)
            if is_kw:
                kw_only_fields.append(f)
            else:
                pos_or_kw_fields.append(f)
        elif f._field_type is _FIELD:
            if not f.init:
                non_init_fields.append(f)
            elif is_kw:
                kw_only_fields.append(f)
            else:
                pos_or_kw_fields.append(f)

    # 非 kw_only 的继承位置参数字段仍遵循无默认值不得跟在有默认值之后的约束
    seen_default = False
    for f in pos_or_kw_fields:
        has_default = f.default is not _MISSING or f.default_factory is not _MISSING
        if has_default:
            seen_default = True
        elif seen_default:
            raise TypeError(f"non-default argument {f.name!r} follows default argument")

    pos_names = tuple(f.name for f in pos_or_kw_fields)
    kw_set = frozenset(f.name for f in kw_only_fields)
    valid_names = frozenset(pos_names) | kw_set
    all_init_fields = tuple(pos_or_kw_fields + kw_only_fields)
    non_init_tuple = tuple(non_init_fields)
    initvar_tuple = tuple(initvar_names)
    has_post_init = hasattr(cls, "__post_init__")
    max_pos = len(pos_names)
    qual_init = f"{cls.__qualname__}.__init__"

    def __init__(self: Any, *args: Any, **kwargs: Any) -> None:
        if len(args) > max_pos:
            allowed = max_pos + 1
            given = len(args) + 1
            unit = "argument" if allowed == 1 else "arguments"
            verb = "was" if given == 1 else "were"
            raise TypeError(
                f"{qual_init}() takes {allowed} positional {unit} but {given} {verb} given"
            )

        bound: dict[str, Any] = {}
        for name, val in zip(pos_names, args):
            bound[name] = val

        for key, val in kwargs.items():
            if key not in valid_names:
                raise TypeError(f"{qual_init}() got an unexpected keyword argument {key!r}")
            if key in bound:
                raise TypeError(f"{qual_init}() got multiple values for argument {key!r}")
            bound[key] = val

        missing_pos = []
        missing_kw = []
        resolved: dict[str, Any] = {}
        for f in all_init_fields:
            if f.name in bound:
                resolved[f.name] = bound[f.name]
            elif f.default is not _MISSING:
                resolved[f.name] = f.default
            elif f.default_factory is not _MISSING:
                resolved[f.name] = f.default_factory()
            elif f.name in kw_set:
                missing_kw.append(f.name)
            else:
                missing_pos.append(f.name)

        if missing_pos:
            joined = ", ".join(repr(name) for name in missing_pos)
            raise TypeError(
                f"{qual_init}() missing {len(missing_pos)} required positional argument(s): {joined}"
            )
        if missing_kw:
            joined = ", ".join(repr(name) for name in missing_kw)
            raise TypeError(
                f"{qual_init}() missing {len(missing_kw)} required keyword-only argument(s): {joined}"
            )

        setter = object.__setattr__ if frozen else setattr
        for f in all_init_fields:
            if f._field_type is _FIELD:
                setter(self, f.name, resolved[f.name])
        for f in non_init_tuple:
            if f.default_factory is not _MISSING:
                setter(self, f.name, f.default_factory())
            elif f.default is not _MISSING:
                setter(self, f.name, f.default)

        if has_post_init:
            post_args = [resolved[name] for name in initvar_tuple]
            self.__post_init__(*post_args)

    params = [inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    default_factory_sentinel = getattr(dataclasses, "_HAS_DEFAULT_FACTORY", inspect.Parameter.empty)
    for f in pos_or_kw_fields:
        default = (
            f.default
            if f.default is not _MISSING
            else (default_factory_sentinel if f.default_factory is not _MISSING else inspect.Parameter.empty)
        )
        params.append(inspect.Parameter(f.name, inspect.Parameter.POSITIONAL_OR_KEYWORD, default=default))
    for f in kw_only_fields:
        default = (
            f.default
            if f.default is not _MISSING
            else (default_factory_sentinel if f.default_factory is not _MISSING else inspect.Parameter.empty)
        )
        params.append(inspect.Parameter(f.name, inspect.Parameter.KEYWORD_ONLY, default=default))

    __init__.__signature__ = inspect.Signature(params)
    __init__.__qualname__ = qual_init
    return __init__


def _apply_kw_only_compat(
    cls: type,
    *,
    init: bool = True,
    repr: bool = True,
    eq: bool = True,
    order: bool = False,
    unsafe_hash: bool = False,
    frozen: bool = False,
) -> type:
    """在 Python < 3.10 下实现 ``@dataclass(kw_only=True)``（亦供跨版本单测直调）。"""
    own_declared = frozenset(cls.__dict__.get("__annotations__", {}).keys())
    inherited_kw: set[str] = set()
    for base in cls.__mro__[1:]:
        inherited_kw.update(getattr(base, "_compat_kw_only_fields", ()))
    kw_only_names = frozenset(inherited_kw) | own_declared
    has_custom_init = "__init__" in cls.__dict__

    cls = dataclasses.dataclass(
        cls,
        init=False,
        repr=repr,
        eq=eq,
        order=order,
        unsafe_hash=unsafe_hash,
        frozen=frozen,
    )

    cls._compat_kw_only_fields = kw_only_names

    if init and not has_custom_init:
        cls.__init__ = _build_kw_only_init(
            cls,
            frozen=frozen,
            own_kw_only_names=kw_only_names,
        )

    return cls


def dataclass(
    cls: Optional[type] = None,
    /,
    *,
    init: bool = True,
    repr: bool = True,
    eq: bool = True,
    order: bool = False,
    unsafe_hash: bool = False,
    frozen: bool = False,
    kw_only: bool = False,
) -> Any:
    """兼容 Python 3.8+ 的 ``dataclass`` 装饰器。"""

    def wrap(target: type) -> type:
        if sys.version_info >= (3, 10):
            return dataclasses.dataclass(
                target,
                init=init,
                repr=repr,
                eq=eq,
                order=order,
                unsafe_hash=unsafe_hash,
                frozen=frozen,
                kw_only=kw_only,
            )
        if not kw_only:
            return dataclasses.dataclass(
                target,
                init=init,
                repr=repr,
                eq=eq,
                order=order,
                unsafe_hash=unsafe_hash,
                frozen=frozen,
            )
        return _apply_kw_only_compat(
            target,
            init=init,
            repr=repr,
            eq=eq,
            order=order,
            unsafe_hash=unsafe_hash,
            frozen=frozen,
        )

    if cls is None:
        return wrap
    return wrap(cls)

"""#343 月结闸门必答项：结构断言。

全部注册命令必须显式声明 business_date_field——点号路径、callable 或
NO_BUSINESS_DATE（带理由）——不存在「忘写就静默不受管」的第三态。
"""
from commands.base import _UNDECLARED, get_registered_commands


def test_every_registered_command_declares_business_date():
    import main  # noqa: F401  完整应用导入触发全部命令模块注册

    cmds = get_registered_commands()
    assert len(cmds) >= 100, f"注册命令数异常: {len(cmds)}"
    undeclared = [
        cls.__name__ for cls in cmds
        if getattr(cls, 'business_date_field', _UNDECLARED) is _UNDECLARED
    ]
    assert not undeclared, f"未声明 business_date_field 的命令: {undeclared}"

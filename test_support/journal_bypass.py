"""构造历史遗留形态（收付款已冲、凭证未冲）的测试专用旁路。

生产函数 reverse_single_receipt / reverse_single_payment 不再保留跳过凭证红冲的开关；
需要复现旧代码遗留数据的用例，在上下文里临时替换 commands.reversal_ops.reverse_journal，
退出即恢复，不污染生产签名。
"""
from contextlib import contextmanager


@contextmanager
def suppress_cash_journal_reversal():
    import commands.reversal_ops as reversal_ops

    original = reversal_ops.reverse_journal

    def _skip_journal(*args, **kwargs):
        return None

    reversal_ops.reverse_journal = _skip_journal
    try:
        yield
    finally:
        reversal_ops.reverse_journal = original

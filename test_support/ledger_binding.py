"""正向助手测试按公开发现结果构造选账入参，不拦截或改写真实调用。"""
from workspace import get_test_run_id


def discovered_test_selection(tools, arguments):
    """只给明确选择已存在账本的合成夹具用；旧请求/错误实例须原样发。"""
    assert get_test_run_id(), "选账夹具只能用于有独立测试身份的工作区"
    context = tools.get_connection_context({})
    assert arguments["instance_id"] == context["identity"]["instance_id"]
    selected = next(book for book in context["accounts"] if book["id"] == arguments["account_id"])
    assert len(selected["ledger_uid"]) == 32
    return {**arguments, "ledger_uid": selected["ledger_uid"]}

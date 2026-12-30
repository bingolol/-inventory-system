"""The actual committed operation stream determines what 'last' means.

Domain summaries may hydrate a candidate, never hide another operation or
establish commit order. Unknown, deleted, unsupported or legacy-only facts
stay visible but cannot be sent to a guessed reverse tool.
"""
from models import OperationLog


def recent_operation_candidates(db, account_id, summaries, limit):
    rows = db.query(OperationLog).filter_by(account_id=account_id).order_by(
        OperationLog.id.desc()).limit(limit).all()
    by_ref = {(row["type"], row["id"]): row for row in summaries}
    items = []
    seen = set()
    for log in rows:
        key = (log.entity_type, log.entity_id)
        summary = by_ref.get(key)
        result = dict(summary) if summary else {"type": log.entity_type, "id": log.entity_id}
        # A subsequent edit, cancellation, correction, deletion or unknown
        # command is a real newer business operation, not a reason to jump back.
        result.update({"operation_id": log.id, "operation": log.operation,
                       "record_created_at": result.get("created_at"),
                       "created_at": log.created_at.isoformat() if log.created_at else None,
                       "can_undo": bool(summary and summary.get("can_undo") and log.operation == "create" and log.created_at),
                       "source_status": "committed_operation"})
        if not result["can_undo"]:
            result.pop("undo_tool", None)
            result.pop("undo_param", None)
            result["undo_note"] = "此最近操作必须按原业务单据核对；未知或不支持快捷冲红时不跳到更早记录。"
        items.append(result)
        seen.add(key)
    # A historical business row without an operation log is not proof of the
    # latest successful user action. Surface it as unverified rather than
    # letting an older audited row win because this row lacks a log.
    watermark = items[0]["created_at"] if items else None
    unaudited = []
    for summary in summaries:
        key = (summary["type"], summary["id"])
        if key in seen:
            continue
        if watermark is not None and summary.get("created_at") and summary["created_at"] < watermark:
            continue
        result = dict(summary, operation_id=None, operation=None, can_undo=False,
                      source_status="original_operation_unverified")
        result.pop("undo_tool", None)
        result.pop("undo_param", None)
        result["undo_note"] = "无原次提交日志，无法确定是否最近业务；先核对原单。"
        unaudited.append(result)
    unaudited.sort(key=lambda row: row.get("created_at") or "", reverse=True)
    return (unaudited + items)[:limit]

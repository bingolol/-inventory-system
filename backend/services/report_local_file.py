"""助手只读取调用方明确指定的本机资料，不使用默认目录。"""
from __future__ import annotations

from pathlib import Path
from errors import BusinessError, ErrorCode
from services.report_evidence_reader import MAX_EVIDENCE_BYTES


def read_selected_file(file_path: str) -> tuple[bytes, str]:
    """有界读取明确路径，失败时不泄露本机路径或替换成其他文件。"""
    try:
        selected = Path(file_path)
        with selected.open('rb') as source:
            content = source.read(MAX_EVIDENCE_BYTES + 1)
    except (OSError, ValueError):
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID, data={'reason': '无法读取指定本机文件，请核对路径和权限'})
    if len(content) > MAX_EVIDENCE_BYTES:
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID, data={'reason': '指定文件超过8MB'})
    return content, selected.name

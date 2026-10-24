"""报表读取、保存及助手共用的内容标识。"""
import hashlib
import json


def report_fingerprint(report: dict) -> str:
    """绑定金额、期间和来源，排除标识字段自身，避免重复散列产生漂移。"""
    contents = {key: value for key, value in report.items() if key != 'prepared_fingerprint'}
    payload = json.dumps(contents, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()

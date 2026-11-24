"""#375 待核字段标签的跨语言契约：前端标签表必须覆盖后端 VERIFIABLE_FIELDS。

`unverified_fields` 由后端按「字段是否为空」派生，清单里的名字是后端字段名；
前端 api 层把它们翻成业务名后，页面用 `registrationFieldLabel` 取中文。
两边任一处漏项，界面就会直接显示英文/内部字段名（如 `source_evidence`）。

判据用后端真值（读源码里的 VERIFIABLE_FIELDS），不手抄第二份清单。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMANDS = REPO_ROOT / "backend" / "commands" / "tax_payment_registration_commands.py"
FRONTEND_UTIL = REPO_ROOT / "frontend" / "src" / "utils" / "taxPayment.js"
FRONTEND_API = REPO_ROOT / "frontend" / "src" / "api" / "taxDeclaration.js"


def _backend_verifiable_fields() -> list[str]:
    source = COMMANDS.read_text(encoding="utf-8")
    block = source.split("VERIFIABLE_FIELDS = (", 1)[1].split(")", 1)[0]
    return re.findall(r'"([^"]+)"', block)


def _frontend_field_labels() -> dict[str, str]:
    source = FRONTEND_UTIL.read_text(encoding="utf-8")
    block = source.split("REGISTRATION_FIELD_LABELS = {", 1)[1].split("}", 1)[0]
    return dict(re.findall(r"(\w+):\s*'([^']+)'", block))


def _frontend_registration_fields() -> dict[str, str]:
    source = FRONTEND_API.read_text(encoding="utf-8")
    block = source.split("const REGISTRATION_FIELDS = {", 1)[1].split("}", 1)[0]
    return dict(re.findall(r"(\w+):\s*'([^']+)'", block))


def test_backend_verifiable_fields_parsed():
    fields = _backend_verifiable_fields()
    assert len(fields) >= 5, fields
    assert "declared_amount_l1" in fields


def test_every_verifiable_field_has_business_name_and_label():
    """待核清单里的每个后端字段都必须能翻成业务名并有中文标签。"""
    backend_fields = _backend_verifiable_fields()
    business_of = _frontend_registration_fields()  # 业务名 → 后端名
    labels = _frontend_field_labels()              # 业务名 → 中文

    backend_to_business = {backend: business for business, backend in business_of.items()}
    missing = []
    for backend_field in backend_fields:
        business = backend_to_business.get(backend_field, backend_field)
        if business not in labels:
            missing.append((backend_field, business))
    assert not missing, (
        "待核字段缺中文标签，界面会显示内部字段名："
        + json.dumps(missing, ensure_ascii=False)
    )


def test_business_names_never_leak_backend_suffix():
    """业务名里不得出现 `_l1`：那说明翻译表少了一层，页面会拿到后端字段名。"""
    for business in _frontend_registration_fields():
        assert "_l1" not in business, f"业务名仍带分层后缀：{business}"


def test_no_l1_literal_in_register_and_surcharge_pages():
    """票面指定的两个页面里 `_l1` 命中为 0：读侧写侧都由 api 层翻译。

    射程只含 SurchargeDeclaration.vue 与 TaxPaymentRegister.vue。TaxReport.vue 的
    `vat_payable_l1` 是 `/api/tax/check` 的**请求参数名**（后端 TaxCheckInput 的
    extra='forbid'，改名即 422），不是响应键翻译，不属本票射程。
    """
    for page in (
        "frontend/src/views/SurchargeDeclaration.vue",
        "frontend/src/views/TaxPaymentRegister.vue",
    ):
        result = subprocess.run(
            ["git", "grep", "-n", "_l1", "--", page],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert result.returncode == 1, f"{page} 里仍有 _l1 引用：\n{result.stdout}"

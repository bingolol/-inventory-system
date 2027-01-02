"""#484 观察期试运行与放行条件：单元判据。

判据：
1. 每条规则处于只报告观察期，显式标注「试运行」，不显示全量通过；
2. 影响当前余额的历史错误持续显示（不把初次扫描错误余额当正确基准）；
3. 阻断条件覆盖：已证实漏冲、重复入账、对象错配、无法解释的内部差异、
   关键事实缺失或读取失败；
4. 仅缺外部调节表显示「未对账」不阻断；已有调节表未确认仍阻断；
5. 分类待确认与已证实账务错误分开显示，分类待确认不当作已证实错账。
"""
from services.reconciliation_business import business_check_view
from services.observation_period import (
    CONDITION_BANK_UNCONFIRMED,
    CONDITION_DUPLICATE_ENTRY,
    CONDITION_KEY_FACT_OR_READ_FAILURE,
    CONDITION_LABELS,
    CONDITION_MISSED_REVERSAL,
    CONDITION_OBJECT_MISMATCH,
    CONDITION_UNEXPLAINED_DIFFERENCE,
    OBSERVATION_LABEL,
    OBSERVATION_RULES,
    OBSERVATION_STATE,
    SKIP_KIND_HISTORICAL_CUTOFF,
    SKIP_KIND_KEY_FACT_MISSING,
    SKIP_KIND_READ_FAILURE,
    classify_item_condition,
    collect_current_balance_history_errors,
    evaluate_release_conditions,
    history_errors_note,
    observation_brief,
    observation_view,
)


def _item(category, *, root_cause="x", status="difference", **extra):
    row = {
        "key": f"funds:{category}:receipt:1",
        "section": "funds_counterparties",
        "category": category,
        "category_label": f"{category}标签",
        "root_cause": root_cause,
        "root_cause_label": f"{root_cause}原因",
        "status": status,
        "is_difference": status == "difference",
        "expected_value": "0.00",
        "actual_value": None,
        "difference_amount": None,
        "difference_direction": "overstated",
        "difference_direction_label": "多计",
        "source_document": {
            "kind": "receipt", "id": 1, "no": "收款 #1",
            "route": "/funds/transactions", "route_label": "收款 #1",
        },
        "related_vouchers": [],
        "related_transactions": [],
        "notes": [],
        "handling_entry": {"entries": []},
    }
    row.update(extra)
    return row


def _result(items, *, skipped=None):
    differences = sum(1 for i in items if i["status"] == "difference")
    pending = sum(1 for i in items if i["status"] == "pending_review")
    if differences:
        status = "differences_found"
    elif pending:
        status = "needs_review"
    else:
        status = "passed"
    return {
        "status": status,
        "items": items,
        "summary": {
            "total": len(items),
            "differences": differences,
            "pending": pending,
            "by_section": {},
            "by_direction": {"overstated": 0, "understated": 0},
        },
        "coverage": {
            "sections": ["销售、采购、退货", "库存成本", "资金与往来", "现金流", "期初与报表"],
            "skipped": list(skipped or []),
            "note": "核对只读，不改业务数据与报表原值。",
        },
        "ai_instruction": "status=passed 表示本次已核范围相符。",
    }


def _bank(state="not_started", *, blocking=False, label=None):
    labels = {
        "no_accounts": "无适用银行账户",
        "not_started": "未对账",
        "unconfirmed": "有调节表未确认",
        "confirmed": "已对账",
        "unavailable": "读取失败",
    }
    return {
        "key": "bank_reconciliation",
        "state": state,
        "state_label": label or labels[state],
        "blocking": blocking,
        "note": f"银行对账状态 {state}",
    }


class TestObservationPeriodRules:
    def test_每条规则显式标注试运行且只报告(self):
        view = observation_view()

        assert view["state"] == OBSERVATION_STATE == "trial_run"
        assert view["state_label"] == OBSERVATION_LABEL == "试运行"
        assert view["report_only"] is True
        assert view["blocking_enabled"] is False
        assert view["blocking_scope"] == "observation_rules"
        assert view["release_blocking_enabled"] is False
        assert "不参与月结阻断" in view["scope_note"]
        assert view["full_pass"] is False

    def test_放行条件启用时观察期规则与月结阻断分开口径(self):
        view = observation_view(enforce=True)

        assert view["report_only"] is True and view["blocking_enabled"] is False
        assert view["blocking_scope"] == "observation_rules"
        assert view["release_blocking_enabled"] is True
        assert "当前已启用月结阻断" in view["scope_note"]
        assert "试运行" in view["note"]
        assert "不显示全量通过" in view["note"]
        assert "不能把初次扫描得到的错误余额定为正确基准" in view["note"]
        assert len(view["rules"]) == len(OBSERVATION_RULES) == 5
        for rule in view["rules"]:
            assert rule["observation_state"] == OBSERVATION_STATE
            assert rule["observation_label"] == "试运行"
            assert rule["blocking_enabled"] is False
            assert rule["criteria"] == [
                "已知错例能检出", "正常样例不误拦", "历史差异有逐项处置路径",
            ]
            assert rule["disposal_endpoint"] == "/api/accounting/correction-list"

    def test_核对接口简报标明试运行且不宣称全量通过(self):
        brief = observation_brief()

        assert brief == {
            "trial_run": True,
            "observation_state": "trial_run",
            "observation_label": "试运行",
            "full_pass": False,
        }


class TestConditionClassification:
    def test_已证实漏冲(self):
        for root in (
            "receipt_voucher_active_after_reversal",
            "payment_voucher_active_after_reversal",
            "receipt_mirror_voucher_unexpected",
            "payment_mirror_voucher_unexpected",
            "cash_flow_voucher_active_after_reversal",
        ):
            item = _item("receipt_voucher", root_cause=root)
            assert classify_item_condition(item) == CONDITION_MISSED_REVERSAL

    def test_重复入账_金额翻倍或多张有效凭证(self):
        doubled = _item(
            "order_voucher_amount", expected_value="113.00",
            actual_value="226.00", difference_amount="113.00")
        assert classify_item_condition(doubled) == CONDITION_DUPLICATE_ENTRY

        multi_voucher = _item(
            "receipt_voucher", root_cause="receipt_voucher_amount_mismatch",
            expected_value="113.00", actual_value="169.00",
            related_vouchers=[{"id": 1}, {"id": 2}, {"id": 3}])
        assert classify_item_condition(multi_voucher) == CONDITION_DUPLICATE_ENTRY

    def test_对象错配_往来分户与账户来源不符(self):
        by_customer = _item(
            "receivable_by_customer", root_cause="receivable_by_customer_mismatch",
            expected_value="100.00", actual_value="50.00", difference_amount="50.00")
        assert classify_item_condition(by_customer) == CONDITION_OBJECT_MISMATCH

        wrong_account = _item(
            "receipt_bank_flow", root_cause="receipt_bank_flow_mismatch",
            expected_value="inflow 100.00", actual_value="inflow 100.00",
            notes=["银行账户不一致"])
        assert classify_item_condition(wrong_account) == CONDITION_OBJECT_MISMATCH

        wrong_source = _item(
            "payment_bank_flow", root_cause="payment_bank_flow_mismatch",
            notes=["流水来源未指向本单据"])
        assert classify_item_condition(wrong_source) == CONDITION_OBJECT_MISMATCH

        wrong_partner = _item(
            "order_voucher_partner", root_cause="order_voucher_partner_mismatch",
            expected_value="垫付人", actual_value="供应商 #1")
        assert classify_item_condition(wrong_partner) == CONDITION_OBJECT_MISMATCH

    def test_金额不一致归无法解释的内部差异(self):
        amount_only = _item(
            "receipt_bank_flow", root_cause="receipt_bank_flow_mismatch",
            expected_value="inflow 100.00", actual_value="inflow 80.00",
            difference_amount="20.00", notes=["金额不一致"])
        assert classify_item_condition(amount_only) == CONDITION_UNEXPLAINED_DIFFERENCE

        gl_mismatch = _item(
            "gl_bank_balance", root_cause="gl_bank_balance_mismatch",
            expected_value="0.00", actual_value="202.00", difference_amount="202.00")
        assert classify_item_condition(gl_mismatch) == CONDITION_UNEXPLAINED_DIFFERENCE

    def test_分类待确认不归入已证实错误(self):
        pending = _item("cash_flow_unclassified", status="pending_review",
                        root_cause="cash_flow_unclassified")
        assert classify_item_condition(pending) is None

    def test_阻断条件标签齐全(self):
        assert CONDITION_LABELS == {
            CONDITION_MISSED_REVERSAL: "已证实漏冲",
            CONDITION_DUPLICATE_ENTRY: "重复入账",
            CONDITION_OBJECT_MISMATCH: "对象错配",
            CONDITION_UNEXPLAINED_DIFFERENCE: "无法解释的内部差异",
            CONDITION_KEY_FACT_OR_READ_FAILURE: "关键事实缺失或读取失败",
            CONDITION_BANK_UNCONFIRMED: "已有调节表未确认",
        }


class TestReleaseConditions:
    def test_清洁样例放行条件就绪且未对账不阻断(self):
        business = business_check_view(_result([]))
        release = evaluate_release_conditions(business=business, bank=_bank("not_started"))

        assert release["observation_state"] == "trial_run"
        assert release["observation_label"] == "试运行"
        assert release["report_only"] is True
        assert release["blocking_enabled"] is False
        assert release["ready"] is True
        assert release["would_block_month_end"] is False
        assert release["blockers"] == []
        assert release["confirmed_error_count"] == 0
        assert release["pending_classification_count"] == 0
        assert release["pending_classification_separated"] is True
        assert release["bank"]["state"] == "not_started"
        assert release["bank"]["state_label"] == "未对账"
        assert release["bank"]["unreconciled"] is True
        assert release["bank"]["blocking"] is False
        assert "试运行" in release["note"]
        assert "不显示全量通过" in release["note"]

    def test_五类阻断条件全覆盖且写明原因(self):
        business = business_check_view(_result(
            [
                _item("receipt_voucher", root_cause="receipt_voucher_active_after_reversal",
                      expected_value="0.00", actual_value="202.00",
                      difference_amount="202.00"),
                _item("order_voucher_amount", root_cause="order_voucher_amount_mismatch",
                      expected_value="113.00", actual_value="226.00",
                      difference_amount="113.00"),
                _item("receivable_by_customer", root_cause="receivable_by_customer_mismatch",
                      expected_value="100.00", actual_value="50.00",
                      difference_amount="50.00"),
                _item("gl_bank_balance", root_cause="gl_bank_balance_mismatch",
                      expected_value="0.00", actual_value="202.00",
                      difference_amount="202.00"),
            ],
            skipped=[{
                "section": "orders",
                "object": "销售单 XS-1 商品 #9",
                "reason": "商品档案缺失，跳过出入库数量核对",
                "kind": SKIP_KIND_KEY_FACT_MISSING,
            }],
        ))
        release = evaluate_release_conditions(
            business=business, bank=_bank("not_started"),
            extra_read_errors=["银行对账状态读取失败：模拟读取异常"],
        )

        assert release["ready"] is False
        assert release["would_block_month_end"] is True
        conditions = [b["condition"] for b in release["blockers"]]
        assert conditions[:4] == [
            CONDITION_MISSED_REVERSAL,
            CONDITION_DUPLICATE_ENTRY,
            CONDITION_OBJECT_MISMATCH,
            CONDITION_UNEXPLAINED_DIFFERENCE,
        ]
        assert CONDITION_KEY_FACT_OR_READ_FAILURE in conditions
        by_condition = {b["condition"]: b for b in release["blockers"]}
        assert "已证实漏冲" in by_condition[CONDITION_MISSED_REVERSAL]["message"]
        assert "收款 #1" in by_condition[CONDITION_MISSED_REVERSAL]["message"]
        assert "重复入账" in by_condition[CONDITION_DUPLICATE_ENTRY]["message"]
        assert "对象错配" in by_condition[CONDITION_OBJECT_MISMATCH]["message"]
        assert "无法解释的内部差异" in by_condition[CONDITION_UNEXPLAINED_DIFFERENCE]["message"]
        key_fact = by_condition[CONDITION_KEY_FACT_OR_READ_FAILURE]["message"]
        assert "关键事实缺失" in key_fact
        assert "商品档案缺失" in key_fact
        assert "读取失败" in key_fact
        assert "银行对账状态读取失败" in key_fact
        assert release["confirmed_error_count"] == 4
        assert release["missing_key_fact_count"] == 1
        assert release["read_failure_count"] == 1
        for blocker in release["blockers"]:
            assert blocker["code"] == "OBSERVATION_BLOCKED"
            assert blocker["source"] == "services.observation_period.evaluate_release_conditions"
            assert blocker["enforced"] is False

    def test_业务核对未运行按读取失败阻断(self):
        business = business_check_view(None, error="业务核对未运行：数据读取失败")
        release = evaluate_release_conditions(business=business, bank=_bank("not_started"))

        assert release["ready"] is False
        blocker = next(b for b in release["blockers"]
                       if b["condition"] == CONDITION_KEY_FACT_OR_READ_FAILURE)
        assert "业务核对未运行" in blocker["message"]
        assert "数据读取失败" in blocker["message"]
        assert release["read_failure_count"] == 1

    def test_历史回放读取失败阻断(self):
        business = business_check_view(_result([]))
        release = evaluate_release_conditions(
            business=business, bank=_bank("not_started"),
            history_error="历史回放未运行：模拟异常")

        assert release["ready"] is False
        blocker = next(b for b in release["blockers"]
                       if b["condition"] == CONDITION_KEY_FACT_OR_READ_FAILURE)
        assert "历史回放未运行" in blocker["message"]

    def test_已有调节表未确认仍阻断(self):
        business = business_check_view(_result([]))
        release = evaluate_release_conditions(
            business=business, bank=_bank("unconfirmed", blocking=True))

        assert release["ready"] is False
        blocker = next(b for b in release["blockers"]
                       if b["condition"] == CONDITION_BANK_UNCONFIRMED)
        assert blocker["condition_label"] == "已有调节表未确认"
        assert "银行对账状态 unconfirmed" in blocker["message"]
        assert blocker["enforced"] is True
        assert release["enforced_blockers"] == [blocker]
        assert release["bank"]["blocking"] is True

    def test_银行对账读取失败阻断(self):
        business = business_check_view(_result([]))
        release = evaluate_release_conditions(
            business=business, bank=_bank("unavailable", blocking=True))

        assert release["ready"] is False
        blocker = next(b for b in release["blockers"]
                       if b["condition"] == CONDITION_KEY_FACT_OR_READ_FAILURE)
        assert "银行对账状态读取失败" in blocker["message"]

    def test_分类待确认不阻断且与已证实错误分开计数(self):
        business = business_check_view(_result([
            _item("cash_flow_unclassified", status="pending_review",
                  root_cause="cash_flow_unclassified"),
        ]))
        release = evaluate_release_conditions(business=business, bank=_bank("not_started"))

        assert release["ready"] is True
        assert release["blockers"] == []
        assert release["confirmed_error_count"] == 0
        assert release["pending_classification_count"] == 1
        assert release["pending_classification_separated"] is True

    def test_历史跳过快照属按截止日跳过不阻断(self):
        business = business_check_view(_result([], skipped=[{
            "section": "inventory_cost",
            "object": "库存明细剩余价值",
            "reason": "未提供库存缓存快照（按截止日期核对时跳过当前缓存）",
            "kind": SKIP_KIND_HISTORICAL_CUTOFF,
        }]))
        release = evaluate_release_conditions(business=business, bank=_bank("not_started"))

        assert release["ready"] is True
        assert release["blockers"] == []

    def test_读取失败跳过项阻断(self):
        business = business_check_view(_result([], skipped=[{
            "section": "cash_flow",
            "object": "现金流量表差额",
            "reason": "现金流量表取数未通过：缺少真相源字段",
            "kind": SKIP_KIND_READ_FAILURE,
        }]))
        release = evaluate_release_conditions(business=business, bank=_bank("not_started"))

        assert release["ready"] is False
        blocker = next(b for b in release["blockers"]
                       if b["condition"] == CONDITION_KEY_FACT_OR_READ_FAILURE)
        assert "现金流量表取数未通过" in blocker["message"]


class TestBusinessViewSeparation:
    def test_已证实错误与分类待确认分开且不显示全量通过(self):
        view = business_check_view(_result([
            _item("receipt_voucher", root_cause="receipt_voucher_active_after_reversal"),
            _item("cash_flow_unclassified", status="pending_review",
                  root_cause="cash_flow_unclassified", key="funds:cash_flow_unclassified:bank_entry:2"),
        ]))

        assert view["trial_run"] is True
        assert view["full_pass"] is False
        assert view["observation_state"] == "trial_run"
        assert view["observation_label"] == "试运行"
        assert len(view["items"]) == 2
        assert len(view["confirmed_errors"]) == 1
        assert len(view["pending_classification"]) == 1
        assert view["confirmed_error_count"] == 1
        assert view["pending_classification_count"] == 1
        assert view["confirmed_errors"][0]["blocking_condition"] == CONDITION_MISSED_REVERSAL
        assert view["confirmed_errors"][0]["blocking_condition_label"] == "已证实漏冲"
        assert view["pending_classification"][0]["status"] == "pending_review"
        assert "已证实账务错误 1 项" in view["note"]
        assert "分类待确认 1 项" in view["note"]
        assert "两类分开显示" in view["note"]
        assert "不等于已证实错账" in view["note"]

    def test_清洁视图提示观察期不显示全量通过(self):
        view = business_check_view(_result([]))

        assert view["state"] == "verified_in_scope"
        assert view["trial_run"] is True
        assert view["full_pass"] is False
        assert "试运行" in view["note"]
        assert "不显示全量通过" in view["note"]
        assert view["confirmed_errors"] == []
        assert view["pending_classification"] == []
        assert view["confirmed_error_count"] == 0
        assert view["pending_classification_count"] == 0

    def test_未运行计数为None且不冒充通过(self):
        view = business_check_view(None, error="业务核对读取失败")

        assert view["trial_run"] is True
        assert view["full_pass"] is False
        assert view["confirmed_errors"] == []
        assert view["pending_classification"] == []
        assert view["confirmed_error_count"] is None
        assert view["pending_classification_count"] is None
        assert view["history_error_count"] is None

    def test_历史错误随视图带出且持续显示(self):
        rows = [{
            "key": "funds:receipt_voucher:receipt:1",
            "category": "receipt_voucher",
            "category_label": "收款生效凭证金额",
            "blocking_condition": CONDITION_MISSED_REVERSAL,
            "blocking_condition_label": "已证实漏冲",
            "affects_current_balance": True,
        }]
        view = business_check_view(_result([]), history_errors=rows)

        assert view["history_errors"] == rows
        assert view["history_error_count"] == 1
        assert "持续显示" in view["history_note"]
        assert "不把初次扫描得到的错误余额当作正确基准" in view["history_note"]

    def test_历史回放失败不填零(self):
        view = business_check_view(
            _result([]), history_error="历史回放未运行：数据读取失败")

        assert view["history_errors"] == []
        assert view["history_error"] == "历史回放未运行：数据读取失败"
        assert view["history_error_count"] is None
        assert "历史回放未运行" in view["history_note"]


class TestHistoryErrors:
    def test_仅保留截至最新月仍活跃的历史错误(self):
        history = {
            "period": {"start_month": "2026-07", "end_month": "2026-07"},
            "months": [{"month": "2026-07"}],
            "anomalies": [
                {
                    "key": "funds:receipt_voucher:receipt:1",
                    "section": "funds_counterparties",
                    "section_label": "资金与往来",
                    "category": "receipt_voucher",
                    "category_label": "收款生效凭证金额",
                    "root_cause": "receipt_voucher_active_after_reversal",
                    "root_cause_label": "收款已冲销（存在红冲记录），但原收款凭证仍生效",
                    "source_document": {"kind": "receipt", "id": 1, "no": "收款 #1"},
                    "first_anomaly_month": "2026-06",
                    "first_anomaly_date": "2026-06-20",
                    "first_anomaly": {"basis": "依据收款 #1 核对", "handling_entry": {"entries": []}},
                    "status": "active",
                    "months": [{
                        "month": "2026-07", "lifecycle": "carried_over",
                        "lifecycle_label": "历史结转", "difference_amount": "202.00",
                        "difference_direction": "overstated",
                    }],
                },
                {
                    "key": "funds:receipt_voucher:receipt:2",
                    "category": "receipt_voucher",
                    "status": "corrected",
                    "months": [{
                        "month": "2026-07", "lifecycle": "corrected",
                        "lifecycle_label": "已更正", "difference_amount": "50.00",
                        "difference_direction": "overstated",
                    }],
                },
                {
                    "key": "funds:receipt_voucher:receipt:3",
                    "category": "receipt_voucher",
                    "status": "active",
                    "months": [{
                        "month": "2026-06", "lifecycle": "new",
                        "lifecycle_label": "当期新增", "difference_amount": "10.00",
                        "difference_direction": "overstated",
                    }],
                },
            ],
        }

        rows = collect_current_balance_history_errors(history)

        assert len(rows) == 1
        row = rows[0]
        assert row["key"] == "funds:receipt_voucher:receipt:1"
        assert row["affects_current_balance"] is True
        assert row["carried_over"] is True
        assert row["first_anomaly_month"] == "2026-06"
        assert row["last_seen_month"] == "2026-07"
        assert row["lifecycle"] == "carried_over"
        assert row["difference_amount"] == "202.00"
        assert row["blocking_condition"] == CONDITION_MISSED_REVERSAL
        assert row["blocking_condition_label"] == "已证实漏冲"
        assert "持续显示" in row["baseline_note"]
        assert "不把初次扫描得到的错误余额当作正确基准" in row["baseline_note"]

    def test_历史错误提示说明基准口径(self):
        note = history_errors_note(2)
        assert "2 项" in note
        assert "持续显示" in note
        assert "不把初次扫描得到的错误余额当作正确基准" in note

        empty_note = history_errors_note(0)
        assert "0 项" in empty_note
        assert "不把初次扫描得到的错误余额当作正确基准" in empty_note

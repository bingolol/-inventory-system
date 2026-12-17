"""按版本查说明时，不能把同月其他固定版本或未绑定的草稿混进来。"""
from helpers import get_account_id, make_headers


def test_version_scoped_explanation_list_matches_trace(client):
    headers = make_headers(account_id=get_account_id())
    target = "income_statement:IS-1"

    def get(path, **params):
        result = client.get("/api/" + path, headers=headers, params=params)
        assert result.status_code == 200, result.text
        return result.json()

    def post(path, **body):
        result = client.post("/api/" + path, headers=headers, json=body)
        assert result.status_code == 200, result.text
        return result.json()

    selection = {"report_type": "monthly", "date": "2026-11-30"}
    current = get("financial-reports/cwbb-xqykjzz", **selection)
    versions = [
        post("report-versions", **selection, basis_note=note,
             expected_fingerprint=current["prepared_fingerprint"])
        for note in ("本月内部试算版", "本月会计复核版")
    ]
    first, second = (v["id"] for v in versions)
    assert first != second
    assert versions[0]["snapshot_sha256"] == versions[1]["snapshot_sha256"]
    draft = post("report-explanations", version_id=second, target_key=target,
                 title="复核版说明", body_plain="仅适用于本月复核版。")
    anchor = draft["anchor_key"]
    unsaved = post("report-explanations", anchor_key=anchor, target_key=target,
                   title="实时表说明", body_plain="暂未绑定固定版本。")

    for version, expected in ((first, []), (second, [draft["id"]])):
        trace = get(f"report-versions/{version}/trace", statement="income_statement",
                    line="IS-1", column="period_amount")
        assert [row["id"] for row in trace["explanation_drafts"]] == expected
        rows = get("report-explanations", version_id=version, target_key=target)["items"]
        assert [row["id"] for row in rows] == expected
    assert not get("report-explanations", version_id=second, target_key="balance_sheet:BS-1")["items"]
    # 不指定版本的期间汇总保留原有范围。
    rows = get("report-explanations", anchor_key=anchor)["items"]
    assert {row["id"] for row in rows} == {draft["id"], unsaved["id"]}

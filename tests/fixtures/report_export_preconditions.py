"""Explicit prior-year source for synthetic tests whose subject is legal export."""


def save_prior_year_for_export(client, request_headers, *, prior_end="2025-12-31"):
    """Read actual same-book annual values and save them through the public version API."""
    response = client.get("/api/financial-reports/cwbb-xqykjzz", headers=request_headers,
                          params={"report_type": "annual", "date": prior_end})
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["period_end"] == prior_end
    assert report["precheck"]["ready"] is True, report["precheck"]
    saved = client.post("/api/report-versions", headers=request_headers, json={
        "report_type": "annual", "date": prior_end,
        "basis_note": "合成账套实际上一年度期末报表，供正式导出核对",
        "expected_fingerprint": report["prepared_fingerprint"],
    })
    assert saved.status_code == 200, saved.text
    result = saved.json()
    assert result["period_end"] == prior_end
    return result

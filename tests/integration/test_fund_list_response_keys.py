"""收款/付款列表响应键契约。

前端 FundTransactions.vue 通过 `apiFn = mode ? receiptsApi.getReceipts : paymentsApi.getPayments`
动态选函数，调用点无法被 test_api_response_keys 的静态比对关联，因此在这里用真实响应
把页面读取的 items / summary / total 三个键钉住。
"""

READ_KEYS = ("items", "summary", "total")


def test_payment_and_receipt_lists_contain_keys_read_by_page(client):
    for path in ("/api/payments", "/api/receipts"):
        response = client.get(path, params={"page": 1, "page_size": 5},
                              headers={"X-Account-ID": "1"})
        assert response.status_code == 200, f"{path}: {response.text}"
        body = response.json()
        missing = [key for key in READ_KEYS if key not in body]
        assert not missing, f"{path} 响应缺页面读取键 {missing}; 实际键 {sorted(body)}"
        assert isinstance(body["items"], list)

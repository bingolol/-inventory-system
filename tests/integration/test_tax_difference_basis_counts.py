"""An unverified declaration link is a reportable state, not a server error."""
import models
from helpers import make_headers


def test_unlinked_registration_counts_as_basis_review_without_posting(client, db, fresh_tables):
    headers = make_headers()
    declaration = client.post("/api/tax/income-tax-declaration", headers=headers, json={
        "period": "2026-Q3", "special_business_prepaid": "0",
        "actual_tax_payable": "100", "declared_prepaid_cumulative": "0",
        "reduction_amount": "0", "tax_supplement": "100",
    })
    assert declaration.status_code in (200, 201), declaration.text
    body = declaration.json()
    declaration_id = body["data"]["declaration"]["id"]
    registered = client.post("/api/tax/payment-registrations", headers=headers, json={
        "tax_type": "income_tax", "tax_period": "2026-Q3",
        "amount_l1": "100", "declared_amount_l1": "100",
    })
    assert registered.status_code in (200, 201), registered.text
    registration_id = registered.json()["data"]["id"]
    before = (db.query(models.Payment).count(), db.query(models.BankTransaction).count())

    def read():
        response = client.get("/api/tax/payment-differences", headers=headers)
        assert response.status_code == 200, response.text
        result = response.json()
        row = next(r for r in result["rows"] if r["tax_type"] == "income_tax"
                   and r["period"] == "2026-Q3")
        return result, row

    summary, row = read()
    assert row["status"] == "declaration_basis_review" and row["difference"] is None
    assert row["payment_version_evidence"]["registration_count_by_version"]["unknown"] == 1
    assert summary["counts"]["declaration_basis_review"] == 1
    wrong = client.patch(f"/api/tax/payment-registrations/{registration_id}",
                         headers=headers, json={"declaration_id": declaration_id + 1000,
                                                "declared_source_evidence": "合成申报回执"})
    assert wrong.status_code == 422, wrong.text
    no_evidence = client.patch(f"/api/tax/payment-registrations/{registration_id}",
                              headers=headers, json={"declaration_id": declaration_id})
    assert no_evidence.status_code == 422, no_evidence.text
    linked = client.patch(f"/api/tax/payment-registrations/{registration_id}",
                          headers=headers, json={"declaration_id": declaration_id,
                                                 "declared_source_evidence": "已核对的合成申报回执"})
    assert linked.status_code == 200, linked.text
    summary, row = read()
    assert row["status"] == "matched" and summary["counts"]["declaration_basis_review"] == 0
    assert row["payment_version_evidence"]["registration_count_by_version"]["current"] == 1
    assert (db.query(models.Payment).count(), db.query(models.BankTransaction).count()) == before

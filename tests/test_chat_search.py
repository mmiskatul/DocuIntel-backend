"""Chat search routing, with the database and the model replaced."""
import pytest

from app.models import chat_queries
from app.services import chat_search
from app.services.chat_search import Plan


def row(**kw):
    return {"document_id": "d1", "filename": "a.pdf", "status": "completed", "invoice_number": "INV-8821",
            "invoice_date": "2026-03-20", "supplier_name": "Northwind Traders", "total": 500.0, "currency": "USD",
            "needs_review": False, **kw}


def test_a_bare_invoice_number_is_looked_up_without_the_model(monkeypatch):
    monkeypatch.setattr(chat_search, "_planner", None)
    monkeypatch.setattr(chat_search, "ChatOpenAI", lambda **k: pytest.fail("the model must not be called"))
    assert chat_search.make_plan("INV-8821") == Plan(intent="lookup", identifier="INV-8821")


def test_exact_lookup_shows_only_the_requested_invoice_of_a_bundle(monkeypatch):
    monkeypatch.setattr(chat_search, "find_exact", lambda **k: [{"id": "d1"}])
    monkeypatch.setattr(chat_queries, "invoices_of_documents", lambda ids: [row(invoice_number="INV-1"), row()])
    result = chat_search.chat("inv8821")
    assert result["method"] == "Exact match" and [r["invoice_number"] for r in result["rows"]] == ["INV-8821"]
    assert "USD 500.00" in result["answer"]


def test_unknown_id_says_not_found_and_offers_no_similar_documents(monkeypatch):
    monkeypatch.setattr(chat_search, "find_exact", lambda **k: [])
    monkeypatch.setattr(chat_queries, "partial_invoice_numbers", lambda i: [])
    monkeypatch.setattr(chat_search, "semantic_hits", lambda *a: pytest.fail("no semantic fallback for an ID"))
    result = chat_search.chat("INV-0000")
    assert result["rows"] == [] and result["answer"].startswith("Not found")


def test_partial_number_is_labelled_partial(monkeypatch):
    monkeypatch.setattr(chat_search, "find_exact", lambda **k: [])
    monkeypatch.setattr(chat_queries, "partial_invoice_numbers", lambda i: [row()])
    assert chat_search.chat("8821")["method"] == "Partial match"


def test_totals_are_kept_apart_by_currency_and_typos_are_corrected(monkeypatch):
    seen = {}
    monkeypatch.setattr(chat_search, "make_plan", lambda m, p=None: Plan(intent="total", supplier="Nrothwind"))
    monkeypatch.setattr(chat_queries, "party_names", lambda c: ["Northwind Traders"])
    group = {"invoices": 2, "with_total": 2, "average": 50.0, "smallest": 40.0, "largest": 60.0, "unreviewed": 1}

    def aggregate(filters, by_supplier):
        seen.update(filters)
        return [{**group, "currency": "USD", "total_sum": 100.0}, {**group, "currency": "EUR", "total_sum": 70.0}]

    monkeypatch.setattr(chat_queries, "aggregate_invoices", aggregate)
    monkeypatch.setattr(chat_queries, "filter_invoices", lambda f: ([row()], 1))
    result = chat_search.chat("total paid to Nrothwind")
    assert seen["supplier"] == "Northwind Traders"
    assert "USD 100.00" in result["answer"] and "EUR 70.00" in result["answer"] and "need review" in result["answer"]
    assert "showing 'Northwind Traders'" in result["notes"][0]


def test_user_input_is_never_placed_in_the_sql():
    where, params = chat_queries.build_where({"supplier": "x'; DROP TABLE documents; --", "min_total": 5})
    assert "DROP" not in where and params == ["%x'; DROP TABLE documents; --%", 5]

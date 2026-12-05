"""Chat search: works out which kind of search a message needs and answers from the database.

The language model only turns the sentence into a small, validated plan. It never writes SQL, and numbers in
answers come from the database, not from the model.
"""
import difflib
import logging
from datetime import date
from typing import Any, Dict, List, Literal, Optional

from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from app.config import OPENAI_API_KEY
from app.models import chat_queries
from app.models.exact_lookup import find_exact
from app.services.rag_service import rag_search_and_answer
from app.services.search_service import is_identifier, semantic_hits

logger = logging.getLogger("docuintel.services.chat_search")


class Plan(BaseModel):
    intent: Literal["lookup", "filter", "total", "text", "meaning", "question", "cross_verify"] = Field(
        description="lookup: one specific invoice number or document id. filter: list invoices by supplier, customer, date, "
                    "amount, currency or review state. total: count, sum, average, smallest or largest over invoices. "
                    "text: an exact word or phrase inside documents. meaning: documents about a topic. "
                    "question: needs reading document text to answer. cross_verify: compare two documents.")
    identifier: Optional[str] = Field(default=None, description="Invoice number or document id, exactly as typed")
    supplier: Optional[str] = None
    customer: Optional[str] = None
    currency: Optional[str] = Field(default=None, description="Three-letter code, only if the user names a currency")
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    min_total: Optional[float] = None
    max_total: Optional[float] = None
    needs_review: Optional[bool] = None
    group_by_supplier: bool = False
    text: Optional[str] = Field(default=None, description="Words to look for (text, meaning or question)")


_PROMPT = ChatPromptTemplate.from_messages([
    ("system",
     "You turn a message about a company's invoices into a search plan. Today is {today}. "
     "Set only what the user asked for; never invent a name, number or date. "
     "Questions asking who, which or how many/much about suppliers, customers or amounts are total (set group_by_supplier "
     "when comparing suppliers) or filter, not meaning. meaning is only for documents about a subject. "
     "If the message continues the previous search ('only those over 500', 'and last month?'), return the previous plan "
     "with the change applied. If it starts a new subject, ignore the previous plan.\nPrevious plan: {previous}"),
    ("human", "{message}"),
])

_planner = None


def make_plan(message: str, previous: Optional[Plan] = None) -> Plan:
    text = message.strip()
    # A bare ID or invoice number needs no model: it is looked up exactly.
    if is_identifier(text):
        return Plan(intent="lookup", identifier=text.strip('"'))
    global _planner
    if _planner is None:
        _planner = _PROMPT | ChatOpenAI(model="gpt-4o-mini", temperature=0.0, api_key=OPENAI_API_KEY).with_structured_output(Plan)
    return _planner.invoke({
        "message": text, "today": date.today().isoformat(),
        "previous": previous.model_dump_json(exclude_none=True) if previous else "none",
    })


def _money(value: Optional[float], currency: Optional[str]) -> str:
    return "not stated" if value is None else f"{currency or ''} {value:,.2f}".strip()


def _filters(plan: Plan) -> Dict[str, Any]:
    f = plan.model_dump(include={"supplier", "customer", "currency", "date_from", "date_to", "min_total", "max_total", "needs_review"})
    return {k: (v.isoformat() if isinstance(v, date) else v) for k, v in f.items() if v not in (None, "", False)}


def _correct_spelling(filters: Dict[str, Any]) -> List[str]:
    """Replaces a supplier/customer name that matches nothing with the closest known name, and says so."""
    notes = []
    for key, column in (("supplier", "supplier_name"), ("customer", "customer_name")):
        typed = filters.get(key)
        if not typed:
            continue
        names = {n.lower(): n for n in chat_queries.party_names(column)}
        if any(typed.lower() in n for n in names):
            continue
        # compare with the whole name and with each word of it ("Nrothwind" -> "Northwind Traders Ltd")
        candidates = dict(names)
        for low, original in names.items():
            for word in low.split():
                if len(word) > 3:
                    candidates.setdefault(word, original)
        close = difflib.get_close_matches(typed.lower(), list(candidates), n=1, cutoff=0.75)
        if close:
            filters[key] = candidates[close[0]]
            notes.append(f"No {key} called '{typed}'; showing '{candidates[close[0]]}' instead.")
    return notes


def _describe(row: Dict[str, Any]) -> str:
    return (f"Invoice {row.get('invoice_number') or '(no number)'} from {row.get('supplier_name') or 'an unknown supplier'}, "
            f"dated {row.get('invoice_date') or 'unknown'}, total {_money(row.get('total'), row.get('currency'))}"
            + (" (still needs review)." if row.get("needs_review") else "."))


def _lookup(identifier: str) -> Dict[str, Any]:
    exact = find_exact(any_value=identifier, limit=20)
    if exact:
        rows = chat_queries.invoices_of_documents([str(m["id"]) for m in exact])
        norm = "".join(c for c in identifier.upper() if c.isalnum())
        # a bundle holds several invoices: show the one that was asked for
        same = [r for r in rows if "".join(c for c in str(r.get("invoice_number") or "").upper() if c.isalnum()) == norm]
        rows = same or rows
        if rows:
            answer = _describe(rows[0]) if len(rows) == 1 else f"{len(rows)} invoices match '{identifier}' exactly."
        else:
            answer = f"A document matches '{identifier}', but no invoice data was extracted from it."
        return {"method": "Exact match", "answer": answer, "rows": rows}
    partial = chat_queries.partial_invoice_numbers(identifier)
    if partial:
        return {"method": "Partial match", "rows": partial,
                "answer": f"Nothing is exactly '{identifier}'. These invoice numbers contain it; please check which one you mean."}
    return {"method": "Exact match", "rows": [], "answer": f"Not found: no document or invoice matches '{identifier}'."}


def _total(filters: Dict[str, Any], by_supplier: bool) -> Dict[str, Any]:
    groups = chat_queries.aggregate_invoices(filters, by_supplier)
    if not groups:
        return {"method": "Calculation", "answer": "No invoices match, so there is nothing to add up.", "rows": []}
    lines = []
    for g in groups:
        who = f"{g.get('supplier_name') or 'Unknown supplier'}: " if by_supplier else ""
        currency = g.get("currency")
        lines.append(f"{who}{g['invoices']} invoice(s), sum {_money(g['total_sum'], currency)}, average {_money(g['average'], currency)}, "
                     f"smallest {_money(g['smallest'], currency)}, largest {_money(g['largest'], currency)}")
        if g["with_total"] < g["invoices"]:
            lines.append(f"  {g['invoices'] - g['with_total']} of them have no total and are not in the sum.")
    unreviewed = sum(g["unreviewed"] for g in groups)
    if unreviewed:
        lines.append(f"Note: {unreviewed} invoice(s) in these figures still need review (they may include duplicates or wrong values).")
    rows, _ = chat_queries.filter_invoices(filters)
    return {"method": "Calculation", "answer": "\n".join(lines), "rows": rows}


def chat(message: str, previous: Optional[Plan] = None) -> Dict[str, Any]:
    plan = make_plan(message, previous)
    notes: List[str] = []

    if plan.intent == "lookup" and plan.identifier:
        result = _lookup(plan.identifier)
    elif plan.intent in ("filter", "total"):
        filters = _filters(plan)
        notes = _correct_spelling(filters)
        if plan.date_from or plan.date_to:
            notes.append("Invoices whose date could not be read are not included in a date search.")
        if plan.intent == "total":
            result = _total(filters, plan.group_by_supplier)
        else:
            rows, count = chat_queries.filter_invoices(filters)
            answer = "No invoices match." if not count else f"{count} invoice(s) match." + (f" Showing {len(rows)}." if count > len(rows) else "")
            result = {"method": "Filter", "answer": answer, "rows": rows}
        result["searched"] = filters
    elif plan.intent == "text":
        words = plan.text or message
        rows = chat_queries.full_text(words)
        result = {"method": "Text search", "rows": rows, "searched": {"text": words},
                  "answer": f"{len(rows)} document(s) contain '{words}'." if rows else f"No document contains '{words}'."}
    elif plan.intent == "meaning":
        words = plan.text or message
        hits = semantic_hits(words, 10)
        rows = [{"document_id": h["document_id"], "filename": h["document"]["filename"], "status": h["document"]["status"],
                 "snippet": h["snippet"]} for h in hits]
        result = {"method": "Meaning search", "rows": rows, "searched": {"text": words},
                  "answer": "These documents are the closest in meaning; they are suggestions, not exact matches." if rows
                            else "No reviewed document is about that."}
    elif plan.intent == "cross_verify":
        result = {"method": "Cross-verification", "rows": [],
                  "answer": "To compare two documents, open the Cross-verify page and choose both of them."}
    else:
        rag = rag_search_and_answer(message, limit=5)
        sources = {str(c["document_id"]): {"document_id": str(c["document_id"]), "filename": c["filename"], "snippet": c["snippet"]}
                   for c in rag["citations"]}
        result = {"method": "Answer from document text", "answer": rag["answer"], "rows": list(sources.values())}
        notes.append("Written by AI from a few matching passages. Open the sources to check it.")

    result.setdefault("searched", {})
    result["notes"] = notes
    result["plan"] = plan.model_dump(mode="json", exclude_none=True)  # sent back with the next message for follow-ups
    return result

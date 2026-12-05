"""Database queries behind chat search. The SQL text is fixed here; everything a user types is a bound parameter."""
from typing import Any, Dict, List, Tuple

from psycopg2.extras import RealDictCursor

from app.core.database import get_conn, release_conn

_COLUMNS = """d.id AS document_id, d.filename, d.status, er.invoice_number, er.invoice_date, er.supplier_name,
              er.customer_name, er.total, er.currency, (er.needs_review AND NOT er.reviewed) AS needs_review"""
_FROM = "FROM extraction_results er JOIN documents d ON d.id = er.document_id"
_BASE = "d.status NOT IN ('rejected', 'failed')"
_ISO_DATE = "er.invoice_date ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'"
_NORM = "regexp_replace(upper(er.invoice_number), '[^A-Z0-9]', '', 'g')"


def _like(value: str) -> str:
    """A 'contains' pattern in which % and _ typed by the user are ordinary characters."""
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def build_where(f: Dict[str, Any]) -> Tuple[str, List[Any]]:
    conds, params = [_BASE], []
    for key, column in (("supplier", "er.supplier_name"), ("customer", "er.customer_name")):
        if f.get(key):
            conds.append(f"{column} ILIKE %s")
            params.append(_like(f[key]))
    if f.get("currency"):
        conds.append("upper(er.currency) = %s")
        params.append(f["currency"].upper())
    for key, op in (("date_from", ">="), ("date_to", "<=")):
        if f.get(key):
            conds.append(f"({_ISO_DATE} AND er.invoice_date {op} %s)")
            params.append(f[key])
    for key, op in (("min_total", ">="), ("max_total", "<=")):
        if f.get(key) is not None:
            conds.append(f"er.total {op} %s")
            params.append(f[key])
    if f.get("needs_review"):
        conds.append("(er.needs_review AND NOT er.reviewed)")
    return " AND ".join(conds), params


def _fetch(sql: str, params: List[Any]) -> List[Dict[str, Any]]:
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, tuple(params))
            rows = [dict(r) for r in cur.fetchall()]
        conn.rollback()  # read only: do not leave a transaction open on a pooled connection
    except Exception:
        conn.rollback()
        raise
    finally:
        release_conn(conn)
    for row in rows:
        for key in ("total", "total_sum", "average", "smallest", "largest"):
            if row.get(key) is not None:
                row[key] = float(row[key])
    return rows


def filter_invoices(f: Dict[str, Any], limit: int = 50) -> Tuple[List[Dict[str, Any]], int]:
    """(first `limit` matching invoices, number of all matches)."""
    where, params = build_where(f)
    rows = _fetch(f"SELECT {_COLUMNS}, count(*) OVER () AS matches {_FROM} WHERE {where} "
                  "ORDER BY er.invoice_date DESC NULLS LAST, er.id DESC LIMIT %s;", params + [limit])
    total = int(rows[0]["matches"]) if rows else 0
    for row in rows:
        row.pop("matches", None)
    return rows, total


def aggregate_invoices(f: Dict[str, Any], group_by_supplier: bool = False) -> List[Dict[str, Any]]:
    """Sums per currency (amounts in different currencies are never added together)."""
    where, params = build_where(f)
    group = "upper(er.currency)" + (", er.supplier_name" if group_by_supplier else "")
    supplier = "er.supplier_name," if group_by_supplier else ""
    return _fetch(f"SELECT upper(er.currency) AS currency, {supplier} count(*) AS invoices, count(er.total) AS with_total, "
                  "sum(er.total) AS total_sum, avg(er.total) AS average, min(er.total) AS smallest, max(er.total) AS largest, "
                  "count(*) FILTER (WHERE er.needs_review AND NOT er.reviewed) AS unreviewed "
                  f"{_FROM} WHERE {where} GROUP BY {group} ORDER BY sum(er.total) DESC NULLS LAST LIMIT 50;", params)


def partial_invoice_numbers(identifier: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Invoices whose number contains the typed characters (punctuation and case ignored)."""
    norm = "".join(ch for ch in identifier.upper() if ch.isalnum())
    if len(norm) < 3:
        return []
    return _fetch(f"SELECT {_COLUMNS} {_FROM} WHERE {_BASE} AND {_NORM} LIKE %s ORDER BY er.id DESC LIMIT %s;",
                  [f"%{norm}%", limit])


def invoices_of_documents(document_ids: List[str], limit: int = 50) -> List[Dict[str, Any]]:
    return _fetch(f"SELECT {_COLUMNS} {_FROM} WHERE d.id = ANY(%s) ORDER BY er.id LIMIT %s;", [document_ids, limit])


def full_text(query: str, limit: int = 20) -> List[Dict[str, Any]]:
    """PostgreSQL full-text search, best match first. The first 500,000 characters of a document are searched."""
    return _fetch(
        "SELECT d.id AS document_id, d.filename, d.status, "
        "ts_headline('simple', left(d.extracted_text, 500000), q, 'StartSel=\"\", StopSel=\"\", MaxWords=30, MinWords=10') AS snippet "
        "FROM documents d, websearch_to_tsquery('simple', %s) q "
        "WHERE to_tsvector('simple', left(coalesce(d.extracted_text, ''), 500000)) @@ q "
        "ORDER BY ts_rank(to_tsvector('simple', left(d.extracted_text, 500000)), q) DESC LIMIT %s;", [query, limit])


def party_names(column: str) -> List[str]:
    if column not in ("supplier_name", "customer_name"):
        raise ValueError("unknown column")
    return [r["name"] for r in _fetch(
        f"SELECT DISTINCT er.{column} AS name {_FROM} WHERE {_BASE} AND er.{column} IS NOT NULL LIMIT 5000;", [])]

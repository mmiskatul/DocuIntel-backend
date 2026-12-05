"""Long invoices, many scanned pages, multi-page TIFFs and rate limits. No database or OpenAI calls."""
import io

import pymupdf
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.core import security
from app.core.rate_limit import SlidingWindowLimiter
from app.services import extractor


def test_chunks_hold_the_whole_text_without_overlap():
    text = "".join(f"row {i} | 1 | 2.00\n" for i in range(3000))
    chunks = extractor._split_chunks(text, 8000)
    assert len(chunks) > 1 and "".join(chunks) == text
    assert all(len(c) <= 8000 and c.endswith("\n") for c in chunks)


def test_long_invoice_keeps_items_from_the_middle(monkeypatch):
    def fake(text, filename):
        rows = [line for line in text.splitlines() if line.startswith("ITEM")]
        return {
            "is_supported_format": True,
            "invoice_number": "INV-1" if "INV-1" in text else None,
            "invoice_date": None, "supplier_name": None, "customer_name": None, "due_date": None,
            "subtotal": None, "tax": None, "total": 2000.0 if "TOTAL" in text else None,
            "line_items": [{"description": r, "amount": 1.0} for r in rows],
        }

    monkeypatch.setattr(extractor, "_invoke_extraction", fake)
    text = "Invoice INV-1\n" + "".join(f"ITEM {i:05d}\n" for i in range(2000)) + "TOTAL 2000\n"
    result = extractor._extract_whole_document(text, "long.pdf")
    assert [i["description"] for i in result["line_items"]] == [f"ITEM {i:05d}" for i in range(2000)]
    assert result["invoice_number"] == "INV-1" and result["total"] == 2000.0
    assert not result.get("extraction_truncated")


def _scanned_pdf(pages):
    picture = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(picture, format="PNG")
    doc = pymupdf.open()
    for _ in range(pages):
        page = doc.new_page(width=200, height=200)
        page.insert_image(page.rect, stream=picture.getvalue())
    return doc.tobytes()


def test_scanned_pdf_over_100_pages_is_read_completely(monkeypatch):
    monkeypatch.setattr(extractor, "ocr_image", lambda b: "scanned text")
    text, pages = extractor.extract_raw_text(_scanned_pdf(150), "scan.pdf")
    assert pages == 150 and text.count("scanned text") == 150 and "[illegible]" not in text


def test_pages_over_the_limit_are_reported(monkeypatch):
    monkeypatch.setattr(extractor, "ocr_image", lambda b: "scanned text")
    monkeypatch.setattr(extractor, "MAX_OCR_PAGES", 3)
    text, pages = extractor.extract_raw_text(_scanned_pdf(5), "scan.pdf")
    assert pages == 5 and text.count("scanned text") == 3 and "2 scanned page(s) were not read" in text


def test_every_tiff_page_is_read(monkeypatch):
    monkeypatch.setattr(extractor, "ocr_image", lambda b: "tiff page")
    frames = [Image.new("RGB", (20, 20), c) for c in ("white", "black", "white")]
    buf = io.BytesIO()
    frames[0].save(buf, format="TIFF", save_all=True, append_images=frames[1:])
    text, pages = extractor.extract_raw_text(buf.getvalue(), "fax.tif")
    assert pages == 3 and text.count("tiff page") == 3


def test_limiter_blocks_after_the_limit():
    limiter = SlidingWindowLimiter()
    assert [limiter.allow("a", 2) for _ in range(3)] == [True, True, False]
    assert limiter.allow("b", 2)


def test_wrong_keys_are_throttled_but_the_right_key_still_works(monkeypatch):
    monkeypatch.setattr(security, "API_KEY", "right")
    monkeypatch.setattr(security, "AUTH_FAILURES_PER_MINUTE", 2)
    security.failure_limiter.reset()
    app = FastAPI()
    app.get("/x", dependencies=[Depends(security.require_api_key)])(lambda: {})
    client = TestClient(app)
    codes = [client.get("/x", headers={"X-API-Key": "bad"}).status_code for _ in range(3)]
    assert codes == [401, 401, 429]
    assert client.get("/x", headers={"X-API-Key": "right"}).status_code == 200
    security.failure_limiter.reset()

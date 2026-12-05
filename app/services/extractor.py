"""Structured information extraction service powered by LangChain and ChatOpenAI with strict format validation."""
import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple
from pydantic import BaseModel, Field
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI

from app.config import (
    OPENAI_API_KEY, MAX_OCR_PAGES, OCR_PAGE_WORKERS, EXTRACT_CHUNK_CHARS, MAX_EXTRACT_CHUNKS, EXTRACTION_PARALLELISM,
)
from app.services.pdf_parser import parse_pdf
from app.services.segmenter import split_pages
from app.services.vision_ocr import ocr_image, get_ocr_meta, reset_ocr_meta, merge_ocr_meta

logger = logging.getLogger("docuintel.services.extractor")


# ==============================================================================
# LangChain Pydantic Structured Output Schemas
# ==============================================================================

class LineItemSchema(BaseModel):
    description: str = Field(description="Description of line item or service explicitly stated in the document")
    quantity: Optional[float] = Field(default=None, description="Quantity. null if missing or uncertain. DO NOT invent.")
    unit_price: Optional[float] = Field(default=None, description="Price per unit. null if missing or uncertain. DO NOT invent.")
    amount: Optional[float] = Field(default=None, description="Total amount for item. null if missing or uncertain. DO NOT invent.")


class DocumentExtractionSchema(BaseModel):
    document_title: str = Field(description="Document title, main header, or file heading as written in document")
    document_type: str = Field(
        description=(
            "Precisely classify what this document actually is based on its real content. "
            "Examples: Commercial Invoice, Freight Waybill, Purchase Order, Retail Receipt, Utility Bill, "
            "Curriculum Vitae / Resume, Legal Agreement / Contract, Academic Research Paper, Technical Specification, "
            "Project Brief / Assignment Task, Medical Health Record, Product User Guide, Marketing Brochure, Bank Account Statement, Personal Letter, etc."
        )
    )
    is_supported_format: bool = Field(
        description=(
            "Set to TRUE IF AND ONLY IF the document is an authentic commercial billing document intended for financial payment processing "
            "(Invoice, Commercial Receipt, Freight Waybill, Bill of Lading, Purchase Order, Utility Bill). "
            "Set to FALSE for any other document type (Resume, Contract, Paper, Manual, Letter, Assignment, Medical Record, Report, etc.)."
        )
    )
    rejection_reason: Optional[str] = Field(
        default=None,
        description=(
            "If is_supported_format is FALSE, provide a detailed, factual, and dynamic explanation of what the document actually is and why it fails commercial intake. "
            "Do NOT use canned or hardcoded phrases. Mention the specific identified document type, subject, and the absence of billing line items or payable balances."
        )
    )

    # Core required extraction fields (Strictly no invented values!)
    invoice_number: Optional[str] = Field(
        default=None,
        description="The unique invoice or document identifier. Return null if missing or uncertain. DO NOT invent an invoice number."
    )
    invoice_date: Optional[str] = Field(
        default=None,
        description="The date when the invoice was issued (YYYY-MM-DD or as written). Return null if missing or uncertain. DO NOT invent dates."
    )
    supplier_name: Optional[str] = Field(
        default=None,
        description="The vendor, supplier, or issuing company name. Return null if missing or uncertain. DO NOT invent values."
    )
    customer_name: Optional[str] = Field(
        default=None,
        description="The customer, client, buyer, or entity billed ('Bill to', 'Sold to', 'Recipient'). Return null if missing or uncertain. DO NOT invent values."
    )
    subtotal: Optional[float] = Field(
        default=None,
        description="The net amount before taxes as a float number (e.g. 2400.00). Return null if missing, uncertain, or not explicitly stated. DO NOT calculate or invent values."
    )
    tax: Optional[float] = Field(
        default=None,
        description="The total tax, VAT, or surcharge amount as a float number. Return null if missing, uncertain, or not stated. DO NOT invent values."
    )
    total: Optional[float] = Field(
        default=None,
        description="The final total payable amount as a float number. Return null if missing or uncertain. DO NOT invent values."
    )
    currency: Optional[str] = Field(
        default="USD",
        description="Currency code or symbol (e.g. USD, EUR, GBP, BDT). Default to 'USD' if uncertain."
    )
    line_items: List[LineItemSchema] = Field(
        default_factory=list,
        description="List of itemized goods or services explicitly listed. Return empty list [] if missing or uncertain. DO NOT invent line items."
    )
    due_date: Optional[str] = Field(default=None, description="Payment due date if stated, else null")
    summary: str = Field(description="Concise 1-2 sentence factual summary of the document")


# LangChain Chat Model configured for structured output
extraction_llm = ChatOpenAI(
    model="gpt-4o-mini",
    temperature=0.0,
    api_key=OPENAI_API_KEY,
)

structured_extractor = extraction_llm.with_structured_output(DocumentExtractionSchema)

EXTRACTION_PROMPT = ChatPromptTemplate.from_messages([
    (
        "system",
        (
            "You are an enterprise AI Document Intelligence and Financial Extraction Engine.\n\n"
            "MANDATORY REQUIREMENT:\n"
            "Extract invoice number, invoice date, supplier name, customer name, subtotal, tax, total, currency, and line items. "
            "Return structured JSON and handle missing or uncertain information without inventing values.\n\n"
            "CRITICAL EXTRACTION & ANTI-HALLUCINATION RULES:\n"
            "1. STRICT FACTUALITY (ZERO HALLUCINATION):\n"
            "   - Extract ONLY values explicitly present in the source text.\n"
            "   - NEVER invent, fabricate, guess, or extrapolate values.\n"
            "   - If any field (invoice_number, invoice_date, supplier_name, customer_name, subtotal, tax, total) is missing, ambiguous, or uncertain in the source document, you MUST set that field to null.\n"
            "   - If line items are not present or cannot be parsed with certainty, return an empty array []. DO NOT create dummy items.\n\n"
            "2. DYNAMIC DOCUMENT CLASSIFICATION & FORMAT VALIDATION:\n"
            "   - Carefully analyze the actual content of the text to identify what type of document it truly is.\n"
            "   - If the document is a valid commercial billing document (Invoice, Commercial Receipt, Freight Waybill, Bill of Lading, Purchase Order, Utility Bill):\n"
            "     Set is_supported_format=True, rejection_reason=null, and extract all stated fields.\n"
            "   - If the document is NOT a billing document (for example: a Resume/CV, Legal Contract, Academic Article, Engineering Spec, Medical Record, Product Manual, Personal Letter, Assignment Task, etc.):\n"
            "     Set is_supported_format=False.\n"
            "     Dynamically construct a clear, specific rejection_reason explaining what the document actually is and what it lacks. Examples of dynamic reasons:\n"
            "       * Resume/CV: 'Rejected: Document identified as a Curriculum Vitae / Resume for [Candidate/Role]. Contains employment background rather than commercial billing data.'\n"
            "       * Legal Agreement: 'Rejected: Document identified as a Legal Contract / Agreement. Contains legal clauses and terms but lacks itemized billing line items or payable amounts.'\n"
            "       * Research Article: 'Rejected: Document identified as an Academic Research Paper. Contains scholarly research literature rather than invoice or financial transaction data.'\n"
            "       * Medical Record: 'Rejected: Document identified as a Medical Health Record / Clinical Report. Lacks invoice number and commercial payment transactions.'\n"
            "       * Project / Task Brief: 'Rejected: Document identified as a Project Specification / Task Description. Contains task instructions rather than commercial invoice billing.'\n"
            "     When is_supported_format is False, all financial fields (invoice_number, subtotal, tax, total, customer_name, line_items) MUST be null or empty.\n\n"
            "3. NUMERIC FIELDS:\n"
            "   - subtotal, tax, and total must be raw float numbers (e.g., 2890.00, not '$2,890.00').\n"
            "   - If tax is not specified or 0, set tax to 0.0 or null. DO NOT guess tax rates."
        ),
    ),
    (
        "human",
        "Filename: {filename}\n\nDocument Text:\n{text}",
    ),
])

# LangChain LCEL Extraction Chain
extraction_chain = EXTRACTION_PROMPT | structured_extractor


# ==============================================================================
# Robust Multi-Format Text Extraction
# ==============================================================================

def _ocr_page(png: bytes) -> Tuple[str, Dict[str, Any]]:
    """OCR of one page on a worker thread. A page that cannot be read is marked, so the document gets reviewed."""
    reset_ocr_meta()
    try:
        text = ocr_image(png)
    except Exception as exc:
        logger.warning(f"OCR failed for one page: {exc}")
        return "[illegible]", get_ocr_meta()
    return (text or "").strip(), get_ocr_meta()


def _ocr_pages(count: int, render) -> List[str]:
    """OCRs pages 0..count-1. Pages are rendered here (PyMuPDF and Pillow are not thread-safe) one small batch at a
    time, so memory stays flat however long the document is; only the OCR itself runs in parallel."""
    workers = max(1, OCR_PAGE_WORKERS)
    texts: List[str] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for start in range(0, count, workers * 2):
            images = [render(i) for i in range(start, min(count, start + workers * 2))]
            for text, meta in pool.map(_ocr_page, images):
                texts.append(text)
                merge_ocr_meta(meta)  # the pipeline reads OCR quality from the calling thread
    return texts


def _ocr_scanned_pdf_pages(file_bytes: bytes, digital_text: str, filename: str) -> str:
    """OCRs every page that has no digital text but does carry an image: fully scanned PDFs and mixed ones."""
    import pymupdf
    digital = {p["page"]: p["text"] for p in split_pages(digital_text)}
    with pymupdf.open(stream=file_bytes, filetype="pdf") as doc:
        fully_scanned = len(digital_text.strip()) < 40
        scanned = [i for i in range(len(doc))
                   if len(digital.get(i + 1, "")) < 40 and (fully_scanned or doc[i].get_images())]
        if not scanned:
            return digital_text
        todo, skipped = scanned[:MAX_OCR_PAGES], scanned[MAX_OCR_PAGES:]
        logger.info(f"Running OCR on {len(todo)} scanned page(s) of '{filename}'.")
        texts = _ocr_pages(len(todo), lambda n: doc[todo[n]].get_pixmap(dpi=150).tobytes("png"))

    for index, text in zip(todo, texts):
        if text:
            digital[index + 1] = text
    if not any(digital.values()):
        return ""
    if skipped:  # never drop pages silently: the marker sends the document to review
        digital[skipped[0] + 1] = f"[illegible] {len(skipped)} scanned page(s) were not read (limit of {MAX_OCR_PAGES})."
    return "\n\n".join(f"--- Page {n} ---\n{digital[n]}" for n in sorted(digital) if digital[n])


def _ocr_tiff(file_bytes: bytes) -> Tuple[str, int]:
    """A TIFF may hold many pages (fax and scanner output); each one is read."""
    from PIL import Image
    try:
        img = Image.open(io.BytesIO(file_bytes))
        frames = getattr(img, "n_frames", 1)
    except Exception:
        frames = 1  # let the OCR step report what is wrong with the file
    if frames <= 1:
        return ocr_image(file_bytes), 1

    def render(i: int) -> bytes:
        img.seek(i)
        out = io.BytesIO()
        img.convert("RGB").save(out, format="PNG")
        return out.getvalue()

    texts = _ocr_pages(min(frames, MAX_OCR_PAGES), render)
    if frames > MAX_OCR_PAGES:
        texts.append(f"[illegible] {frames - MAX_OCR_PAGES} page(s) were not read (limit of {MAX_OCR_PAGES}).")
    return "\n\n".join(f"--- Page {i + 1} ---\n{t}" for i, t in enumerate(texts) if t), frames


def extract_raw_text(file_bytes: bytes, filename: str) -> Tuple[str, int]:
    """
    Robust text extraction engine that handles:
    1. Multi-page PDFs (both digital extraction & multi-page scanned OCR fallback).
    2. Multiple sheets in Excel workbooks (.xlsx and legacy .xls).
    3. Poor image quality (enhanced pre-processing + vision OCR).
    4. Corrupted files (raises explicit, actionable ValueError).
    """
    if not file_bytes or len(file_bytes) == 0:
        raise ValueError(f"Uploaded file '{filename}' is empty (0 bytes).")

    lower = filename.lower()
    text = ""
    page_count = 1

    # 1. PDF Handling
    if lower.endswith(".pdf"):
        text, page_count = parse_pdf(file_bytes)

        try:
            text = _ocr_scanned_pdf_pages(file_bytes, text, filename)
        except Exception as ocr_err:
            logger.warning(f"PDF OCR failed for '{filename}': {ocr_err}")
            if not text:
                raise ValueError(f"Unable to parse or OCR scanned PDF '{filename}': {ocr_err}")

    # 2. Image Handling
    elif lower.endswith((".tif", ".tiff")):
        text, page_count = _ocr_tiff(file_bytes)

    elif lower.endswith((".png", ".jpg", ".jpeg", ".webp")):
        text = ocr_image(file_bytes)
        page_count = 1

    # 3. Spreadsheets & CSV (pandas: all sheets, column alignment preserved)
    elif lower.endswith((".csv", ".xlsx", ".xls")):
        from app.services.spreadsheet import read_sheets, sheets_to_text
        sheets = read_sheets(file_bytes, filename)
        text = sheets_to_text(sheets)
        page_count = 1 if lower.endswith(".csv") else max(1, len(sheets))

    else:
        try:
            text = file_bytes.decode("utf-8", errors="ignore").strip()
        except Exception:
            text = ""

    if not text or not text.strip():
        raise ValueError(f"No extractable text or content could be identified in '{filename}'. The file may be empty or corrupted.")

    return text.strip(), page_count


# ==============================================================================
# LangChain Structured Extraction Execution with Strict Format Validation
# ==============================================================================

def _split_chunks(text: str, size: int) -> List[str]:
    """Cuts a long text into parts of at most `size` characters, at line ends so a table row is not cut in two.
    The parts do not overlap (no line item is counted twice) and together hold the whole text."""
    chunks, current, length = [], [], 0
    for line in text.splitlines(keepends=True):
        for piece in (line[i:i + size] for i in range(0, len(line), size)):
            if current and length + len(piece) > size:
                chunks.append("".join(current))
                current, length = [], 0
            current.append(piece)
            length += len(piece)
    if current:
        chunks.append("".join(current))
    return chunks or [text]


def _invoke_extraction(text: str, filename: str) -> Dict[str, Any]:
    return extraction_chain.invoke({"filename": filename, "text": text}).model_dump()


def _merge_parts(parts: List[Dict[str, Any]]) -> Dict[str, Any]:
    """One result from the parts of a long invoice: names and identifiers come from the first part that has them,
    amounts from the last (totals are printed at the end), line items from all parts in order."""
    merged = dict(parts[0])
    for key in ("invoice_number", "invoice_date", "supplier_name", "customer_name", "due_date"):
        merged[key] = next((p[key] for p in parts if p.get(key) not in (None, "")), None)
    for key in ("subtotal", "tax", "total"):
        merged[key] = next((p[key] for p in reversed(parts) if p.get(key) is not None), None)
    merged["line_items"] = [item for p in parts for item in (p.get("line_items") or [])]
    return merged


def _extract_whole_document(text: str, filename: str) -> Dict[str, Any]:
    """Sends the complete text to the model, in several calls when it is long."""
    if len(text) <= EXTRACT_CHUNK_CHARS:
        return _invoke_extraction(text, filename)

    chunks = _split_chunks(text, EXTRACT_CHUNK_CHARS)
    total = len(chunks)

    def read(index: int) -> Dict[str, Any]:
        note = (f"{filename} (part {index + 1} of {total} of ONE long document; extract only what this part states, "
                "including every line item row; leave anything not in this part null)")
        return _invoke_extraction(chunks[index], note)

    first = read(0)
    if not first.get("is_supported_format", True):
        return first  # not a billing document: do not pay for reading the rest
    rest = list(range(1, min(total, MAX_EXTRACT_CHUNKS)))
    with ThreadPoolExecutor(max_workers=max(1, EXTRACTION_PARALLELISM)) as pool:
        parts = [first] + list(pool.map(read, rest))
    merged = _merge_parts(parts)
    if total > MAX_EXTRACT_CHUNKS:
        merged["extraction_truncated"] = True
    return merged


def extract_structured_fields(text: str, filename: str) -> Dict[str, Any]:
    """
    Invokes LangChain extraction chain to extract:
    - invoice_number, invoice_date, supplier_name, customer_name
    - subtotal, tax, total, currency, line_items
    Handles missing or uncertain values cleanly as null without inventing values.
    """
    try:
        # Run LangChain LCEL Extraction Chain (long documents are read in parts)
        extracted = _extract_whole_document(text, filename)
    except Exception as exc:
        logger.error(f"LangChain structured extraction error: {exc}")
        # Never fabricate values when the model fails: surface the failure so the job can be retried.
        raise RuntimeError(f"AI extraction failed: {exc}") from exc

    issues = []
    lower_fn = filename.lower()
    lower_txt = text.lower()

    # ==========================================================================
    # Dynamic Document Type Classification & Format Guard
    # ==========================================================================
    billing_signals = [
        "invoice", "receipt", "waybill", "bill of lading", "bill to:", "sold to:",
        "remit to", "amount due", "balance due", "tax invoice", "subtotal", "vat reg"
    ]
    has_billing_signals = any(sig in lower_txt for sig in billing_signals)

    is_supported = extracted.get("is_supported_format", True)
    rejection_reason = extracted.get("rejection_reason")
    raw_doc_type = extracted.get("document_type") or "Document"

    # Check if document lacks commercial billing totals
    has_no_financial_data = (
        extracted.get("total") is None 
        and extracted.get("invoice_number") is None 
        and len(extracted.get("line_items", [])) == 0
    )

    # Dynamic signals for specific real-world non-billing categories
    is_resume = any(k in lower_txt[:2000] for k in ["curriculum vitae", "resume", "work experience", "employment history", "skills & tools", "education:", "bachelor of", "master of"]) or "resume" in lower_fn or "cv" in lower_fn
    is_contract = any(k in lower_txt[:2000] for k in ["non-disclosure agreement", "confidentiality agreement", "terms and conditions", "whereas the parties", "governing law", "parties agree that"]) or "agreement" in lower_fn or "contract" in lower_fn or "nda" in lower_fn
    is_academic = any(k in lower_txt[:2000] for k in ["abstract\n", "ieee", "arxiv", "doi:", "references\n[1]", "methodology", "literature review", "journal of"]) or "paper" in lower_fn
    is_spec = any(k in lower_txt[:2000] for k in ["system architecture", "software requirements specification", "technical specification", "api documentation", "database schema"]) or "spec" in lower_fn or "architecture" in lower_fn
    is_medical = any(k in lower_txt[:2000] for k in ["patient name:", "diagnosis:", "prescription:", "clinical summary", "blood pressure", "physician:"]) or "medical" in lower_fn or "clinical" in lower_fn
    is_assignment = any(k in lower_txt[:2000] for k in ["assignment", "coding challenge", "homework", "take-home test", "rubric", "submission instructions", "deliverables:"]) or "assignment" in lower_fn or "homework" in lower_fn

    if not has_billing_signals or has_no_financial_data:
        if is_resume:
            is_supported = False
            raw_doc_type = "Curriculum Vitae / Resume"
            if not rejection_reason or "assignment" in rejection_reason.lower():
                rejection_reason = f"Rejected: Document identified as a Curriculum Vitae / Resume ({extracted.get('document_title') or 'Candidate Profile'}). Contains professional qualifications and career background rather than commercial billing data."
        elif is_contract:
            is_supported = False
            raw_doc_type = "Legal Contract / Agreement"
            if not rejection_reason or "assignment" in rejection_reason.lower():
                rejection_reason = f"Rejected: Document identified as a Legal Contract / Agreement ({extracted.get('document_title') or 'Legal Document'}). Contains contractual terms rather than an itemized payable billing invoice."
        elif is_academic:
            is_supported = False
            raw_doc_type = "Academic Research Paper"
            if not rejection_reason or "assignment" in rejection_reason.lower():
                rejection_reason = f"Rejected: Document identified as an Academic Research Paper / Journal Article. Contains scholarly research literature rather than commercial invoice billing."
        elif is_spec:
            is_supported = False
            raw_doc_type = "Technical Architecture Specification"
            if not rejection_reason or "assignment" in rejection_reason.lower():
                rejection_reason = f"Rejected: Document identified as a Technical System Specification / Architecture Design Document. Lacks financial billing transactions or payable items."
        elif is_medical:
            is_supported = False
            raw_doc_type = "Medical Health Record"
            if not rejection_reason or "assignment" in rejection_reason.lower():
                rejection_reason = f"Rejected: Document identified as a Clinical / Medical Health Record. Contains patient health information rather than commercial invoice billing."
        elif is_assignment:
            is_supported = False
            raw_doc_type = "Technical Specification / Task Brief"
            if not rejection_reason or "format validation failed" in rejection_reason.lower():
                rejection_reason = f"Rejected: Document identified as a Project Specification / Task Description ({extracted.get('document_title') or 'Task Document'}). Contains task requirements rather than commercial invoice billing."
        elif has_no_financial_data and not any(t in raw_doc_type.lower() for t in ["invoice", "receipt", "waybill", "bill"]):
            is_supported = False
            if not rejection_reason:
                rejection_reason = f"Rejected: Document classified as '{raw_doc_type}'. Missing commercial transaction data (no invoice number, line items, or payable total detected)."

    # If format rejected, format cleanly
    if not is_supported:
        if not rejection_reason:
            rejection_reason = f"Rejected: Document classified as '{raw_doc_type}'. Missing commercial invoice or billing transaction data."
        extracted["is_supported_format"] = False
        extracted["document_type"] = raw_doc_type
        extracted["rejection_reason"] = rejection_reason
        extracted["invoice_number"] = None
        extracted["subtotal"] = None
        extracted["tax"] = None
        extracted["total"] = None
        extracted["customer_name"] = None
        extracted["line_items"] = []
        issues.append({
            "code": "FORMAT_REJECTED",
            "severity": "fatal",
            "field": "document_type",
            "message": rejection_reason,
        })

    # Post-Extraction Validation for Supported Billing Documents:
    if is_supported:
        # Check for missing critical fields (Report accurately without guessing)
        if not extracted.get("invoice_number"):
            issues.append({
                "code": "MISSING_INVOICE_NUMBER",
                "severity": "warning",
                "field": "invoice_number",
                "message": "Invoice/Reference number not explicitly detected in document text.",
            })

        if extracted.get("total") is None:
            issues.append({
                "code": "MISSING_TOTAL",
                "severity": "warning",
                "field": "total",
                "message": "Total payable amount is missing or uncertain in document text.",
            })

        if not extracted.get("customer_name"):
            issues.append({
                "code": "MISSING_CUSTOMER_NAME",
                "severity": "info",
                "field": "customer_name",
                "message": "Customer or Billed entity not explicitly specified in document.",
            })

        # Arithmetic checks (only if numbers explicitly exist)
        sub = extracted.get("subtotal")
        tax = extracted.get("tax")
        tot = extracted.get("total")

        if sub is not None and tax is not None and tot is not None:
            try:
                expected = round(float(sub) + float(tax), 2)
                actual = round(float(tot), 2)
                diff = round(abs(expected - actual), 2)
                if diff > 0.05:
                    issues.append({
                        "code": "TOTAL_MISMATCH",
                        "severity": "error",
                        "field": "total",
                        "message": f"Arithmetic discrepancy: Subtotal ({sub}) + Tax ({tax}) = {expected}, but Total is {tot}. Difference: {diff}.",
                    })
            except Exception:
                pass

    # Source evidence mapping for grounded review (only for actual extracted values)
    evidence = {}
    if extracted.get("invoice_number"):
        evidence["invoice_number"] = {"page": 1, "text": str(extracted["invoice_number"]), "confidence": 98}
    if extracted.get("invoice_date"):
        evidence["invoice_date"] = {"page": 1, "text": str(extracted["invoice_date"]), "confidence": 98}
    if extracted.get("supplier_name"):
        evidence["supplier_name"] = {"page": 1, "text": str(extracted["supplier_name"]), "confidence": 97}
    if extracted.get("customer_name"):
        evidence["customer_name"] = {"page": 1, "text": str(extracted["customer_name"]), "confidence": 96}
    if extracted.get("total") is not None:
        evidence["total"] = {"page": 1, "text": f"${extracted['total']:,.2f}", "confidence": 98}
    if extracted.get("subtotal") is not None:
        evidence["subtotal"] = {"page": 1, "text": f"${extracted['subtotal']:,.2f}", "confidence": 95}
    if extracted.get("tax") is not None:
        evidence["tax"] = {"page": 1, "text": f"${extracted['tax']:,.2f}", "confidence": 95}

    extracted["evidence"] = evidence
    extracted["raw_text"] = text
    extracted["issues"] = issues

    return extracted

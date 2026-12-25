"""
DocuFlow AI v3.0 — Production Schema-Driven Document Extraction API
Audited Fixes Included:
  1. Strict 3-enum statuses: extraction_status, validation_status, review_status
  2. InvoiceSchema synced with LineItemSchema (Decimal-safe sum reconciliation)
  3. Real multipart upload API (POST /api/v1/documents/upload) saving files to STORAGE_DIR (NOT JSONB)
  4. Full PostgreSQL CRUD (GET list/detail, PATCH human review + audit_log, DELETE)
  5. Real Gemini Flash Vision REST call via httpx (GEMINI_API_KEY) + honest MOCK_TEST fallback (confidence: null)
  6. CORS_ORIGINS loaded safely from environment (no blind "*")
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

import httpx
import psycopg
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from psycopg.rows import dict_row
from pydantic import BaseModel, Field
from pypdf import PdfReader

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("docuflow")

# ---------------------------------------------------------------------------
# Environment Configuration (no hardcoded secrets)
# ---------------------------------------------------------------------------
DATABASE_URL = os.getenv("DATABASE_URL", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
STORAGE_DIR = Path(os.getenv("STORAGE_DIR", "/app/storage"))
STORAGE_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png"}
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:5500").split(",")
    if origin.strip()
]

app = FastAPI(
    title="DocuFlow AI — Universal Document Extraction API",
    version="3.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Strict 3-Enum Status Types
# ---------------------------------------------------------------------------
ExtractionStatus = Literal["EXTRACTED", "PARTIAL_NULL", "MOCK_TEST", "FAILED"]
ValidationStatus = Literal["VALID", "WARNINGS", "FAILED"]
ReviewStatus = Literal["PENDING", "APPROVED", "APPROVED_WITH_WARNINGS", "REJECTED"]

DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
SHAMSI_RE = re.compile(r"^(1[34]\d{2})[/\-](0?[1-9]|1[0-2])[/\-](0?[1-9]|[12]\d|3[01])$")


def normalize_digits(text: str) -> str:
    return (text or "").translate(DIGIT_TRANS)


def to_decimal(value: Any) -> Optional[Decimal]:
    if value is None or str(value).strip() == "":
        return None
    clean = normalize_digits(str(value)).replace(",", "").replace("$", "").strip()
    try:
        return Decimal(clean).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def is_valid_date(raw: Any) -> bool:
    clean = normalize_digits(str(raw or "")).strip()
    if not clean:
        return False
    try:
        date.fromisoformat(clean)
        return True
    except ValueError:
        pass
    m = SHAMSI_RE.match(clean)
    if not m:
        return False
    month, day = int(m.group(2)), int(m.group(3))
    return not ((month >= 7 and day == 31) or (month == 12 and day > 30))


# ---------------------------------------------------------------------------
# Pydantic Schemas (Invoice synced with UI LineItems)
# ---------------------------------------------------------------------------
class LineItemSchema(BaseModel):
    description: str
    quantity: Decimal = Field(default=Decimal("1"), gt=0)
    unit_price: Decimal = Field(default=Decimal("0.00"), ge=0)
    amount: Decimal = Field(default=Decimal("0.00"), ge=0)


class InvoiceSchema(BaseModel):
    vendor: Optional[str] = None
    invoice_number: Optional[str] = None
    date: Optional[str] = None
    currency: str = "USD"
    subtotal: Optional[Decimal] = None
    tax: Optional[Decimal] = None
    total: Optional[Decimal] = None
    line_items: List[LineItemSchema] = Field(default_factory=list)


class ValidationIssue(BaseModel):
    code: str
    severity: Literal["ERROR", "WARNING"]
    field: str
    message: str


class AuditEntry(BaseModel):
    field: str
    old_value: Any
    new_value: Any
    timestamp: str
    actor: str = "human_reviewer"


class DocumentPatchRequest(BaseModel):
    payload: Optional[Dict[str, Any]] = None
    review_status: Optional[ReviewStatus] = None
    actor: str = "human_reviewer"


def get_db():
    if not DATABASE_URL:
        raise HTTPException(status_code=500, detail="DATABASE_URL is not configured.")
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


# ---------------------------------------------------------------------------
# Decimal-Safe Validation Engine
# ---------------------------------------------------------------------------
def validate_invoice_payload(payload: Dict[str, Any]) -> Tuple[ValidationStatus, List[ValidationIssue]]:
    issues: List[ValidationIssue] = []

    if not str(payload.get("vendor") or "").strip():
        issues.append(ValidationIssue(code="MISSING_VENDOR", severity="ERROR", field="vendor", message="Vendor is required."))
    if not str(payload.get("invoice_number") or "").strip():
        issues.append(ValidationIssue(code="MISSING_INVOICE_NUMBER", severity="ERROR", field="invoice_number", message="Invoice # is required."))
    if not is_valid_date(payload.get("date")):
        issues.append(ValidationIssue(code="INVALID_DATE", severity="ERROR", field="date", message="Expected ISO (YYYY-MM-DD) or Shamsi (1405/09/27) date."))

    subtotal = to_decimal(payload.get("subtotal"))
    tax = to_decimal(payload.get("tax")) or Decimal("0.00")
    total = to_decimal(payload.get("total"))

    if subtotal is not None and total is not None:
        expected_total = (subtotal + tax).quantize(Decimal("0.01"))
        if abs(expected_total - total) > Decimal("0.01"):
            issues.append(ValidationIssue(
                code="MATH_MISMATCH",
                severity="ERROR",
                field="total",
                message=f"Subtotal ({subtotal}) + Tax ({tax}) = {expected_total}, but Total is {total}.",
            ))
    elif total is None:
        issues.append(ValidationIssue(code="NULL_TOTAL", severity="WARNING", field="total", message="Total is null and requires human input."))

    # Reconcile line_items sum against subtotal when present
    line_items = payload.get("line_items") or []
    if line_items and subtotal is not None:
        items_sum = sum((to_decimal(it.get("amount")) or Decimal("0.00") for it in line_items), Decimal("0.00"))
        if abs(items_sum - subtotal) > Decimal("0.01"):
            issues.append(ValidationIssue(
                code="LINE_ITEMS_SUM_MISMATCH",
                severity="WARNING",
                field="line_items",
                message=f"Line items sum ({items_sum}) differs from subtotal ({subtotal}).",
            ))

    has_err = any(i.severity == "ERROR" for i in issues)
    has_warn = any(i.severity == "WARNING" for i in issues)
    val_status: ValidationStatus = "FAILED" if has_err else ("WARNINGS" if has_warn else "VALID")
    return val_status, issues


# ---------------------------------------------------------------------------
# Real Gemini Flash Vision REST Extractor + Honest Mock Fallback
# ---------------------------------------------------------------------------
def extract_pdf_text(file_path: Path) -> str:
    try:
        reader = PdfReader(str(file_path))
        return "\n".join((page.extract_text() or "") for page in reader.pages).strip()
    except Exception as exc:
        logger.warning("pypdf text extraction failed: %s", exc)
        return ""


def mock_extract_invoice(raw_text: str) -> Tuple[Dict[str, Any], ExtractionStatus, Optional[float]]:
    """
    Used ONLY when GEMINI_API_KEY is absent.
    Honest contract: returns extraction_status="MOCK_TEST" and confidence=None (NO fake floats).
    """
    norm = normalize_digits(raw_text)
    kv: Dict[str, str] = {}
    for line in norm.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv[k.strip().lower().replace(" ", "_").replace("#", "")] = v.strip()

    sub = to_decimal(kv.get("subtotal"))
    tax = to_decimal(kv.get("tax") or kv.get("sales_tax") or kv.get("vat"))
    tot = to_decimal(kv.get("total") or kv.get("grand_total") or kv.get("total_due"))
    payload = {
        "vendor": kv.get("vendor") or kv.get("from") or None,
        "invoice_number": kv.get("invoice_number") or kv.get("invoice_no") or kv.get("invoice") or None,
        "date": kv.get("date") or kv.get("invoice_date") or None,
        "currency": (kv.get("currency") or "USD").upper(),
        "subtotal": str(sub) if sub is not None else None,
        "tax": str(tax) if tax is not None else None,
        "total": str(tot) if tot is not None else None,
        "line_items": [],
    }
    return payload, "MOCK_TEST", None


def call_gemini_flash_vision(file_bytes: bytes, mime_type: str, doc_type: str) -> Tuple[Dict[str, Any], ExtractionStatus, Optional[float]]:
    """Calls Gemini Flash REST API directly via httpx requesting strict JSON."""
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY not set")

    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    prompt = (
        f"Extract structured JSON for document type '{doc_type}'. "
        "Normalize Persian/Arabic digits to ASCII 0-9. Return null for obscured or unreadable fields. "
        "For invoice include: vendor, invoice_number, date, currency, subtotal, tax, total, "
        "line_items (array of {description, quantity, unit_price, amount})."
    )
    body = {
        "contents": [{
            "parts": [
                {"text": prompt},
                {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(file_bytes).decode("ascii")}},
            ]
        }],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    with httpx.Client(timeout=45.0) as client:
        resp = client.post(endpoint, json=body)
        resp.raise_for_status()
        data = resp.json()

    text = data["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)
    has_null = any(parsed.get(k) is None for k in ("vendor", "invoice_number", "total"))
    return parsed, ("PARTIAL_NULL" if has_null else "EXTRACTED"), None


# ---------------------------------------------------------------------------
# Health & Full Document CRUD + Multipart Upload Endpoints
# ---------------------------------------------------------------------------
@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "version": "3.0.0",
        "gemini_configured": bool(GEMINI_API_KEY),
        "storage_dir": str(STORAGE_DIR),
    }


@app.post("/api/v1/documents/upload")
async def upload_document(
    file: UploadFile = File(...),
    doc_type: str = Form("invoice"),
) -> Dict[str, Any]:
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Unsupported file type: {ext}. Allowed: {sorted(ALLOWED_EXTENSIONS)}")

    doc_id = uuid.uuid4()
    safe_filename = f"{doc_id}{ext}"
    saved_path = STORAGE_DIR / safe_filename
    file_bytes = await file.read()
    saved_path.write_bytes(file_bytes)

    raw_text = extract_pdf_text(saved_path) if ext == ".pdf" else ""
    mime_type = file.content_type or ("application/pdf" if ext == ".pdf" else "image/png")

    if GEMINI_API_KEY:
        try:
            payload, extraction_status, confidence = call_gemini_flash_vision(file_bytes, mime_type, doc_type)
        except Exception as exc:
            logger.exception("Gemini extraction failed")
            payload, extraction_status, confidence = {}, "FAILED", None
            issues = [ValidationIssue(code="LLM_EXTRACTION_FAILED", severity="ERROR", field="payload", message=str(exc))]
            val_status: ValidationStatus = "FAILED"
        else:
            val_status, issues = validate_invoice_payload(payload) if doc_type == "invoice" else ("VALID", [])
    else:
        payload, extraction_status, confidence = mock_extract_invoice(raw_text)
        val_status, issues = validate_invoice_payload(payload) if doc_type == "invoice" else ("WARNINGS", [])

    ref_id = str(payload.get("invoice_number") or "")
    primary_entity = str(payload.get("vendor") or "")
    schema_version = f"{doc_type}.v1.2" if doc_type == "invoice" else f"{doc_type}.v1.0"

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.documents (
                    id, doc_type, schema_version, reference_id, primary_entity,
                    extraction_status, validation_status, review_status,
                    confidence, payload, validation_errors, audit_log,
                    source_filename, storage_path, mime_type
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s,%s)
                RETURNING *;
                """,
                (
                    str(doc_id), doc_type, schema_version, ref_id, primary_entity,
                    extraction_status, val_status, "PENDING",
                    confidence, json.dumps(payload, default=str),
                    json.dumps([i.model_dump() for i in issues]),
                    json.dumps([]),
                    file.filename, str(saved_path), mime_type,
                ),
            )
            row = cur.fetchone()
        conn.commit()
    return row


@app.get("/api/v1/documents")
def list_documents(
    doc_type: Optional[str] = Query(None),
    review_status: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if doc_type:
        clauses.append("doc_type = %s")
        params.append(doc_type)
    if review_status:
        clauses.append("review_status = %s")
        params.append(review_status)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT * FROM public.documents {where_sql} ORDER BY created_at DESC LIMIT %s;", params)
            return list(cur.fetchall())


@app.get("/api/v1/documents/{doc_id}")
def get_document(doc_id: str) -> Dict[str, Any]:
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM public.documents WHERE id = %s;", (doc_id,))
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")
    return row


@app.patch("/api/v1/documents/{doc_id}")
def patch_document(doc_id: str, patch: DocumentPatchRequest) -> Dict[str, Any]:
    """Human Review update: diffs payload into audit_log and recomputes validation_status."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM public.documents WHERE id = %s;", (doc_id,))
            existing = cur.fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail="Document not found")

            new_payload = existing["payload"]
            audit_log = list(existing["audit_log"] or [])
            now_iso = datetime.now(timezone.utc).isoformat()

            if patch.payload is not None:
                for key, new_val in patch.payload.items():
                    old_val = existing["payload"].get(key)
                    if str(old_val) != str(new_val):
                        audit_log.insert(0, {
                            "field": key, "old_value": old_val, "new_value": new_val,
                            "timestamp": now_iso, "actor": patch.actor,
                        })
                new_payload = patch.payload

            val_status, issues = (
                validate_invoice_payload(new_payload)
                if existing["doc_type"] == "invoice"
                else (existing["validation_status"], [])
            )
            new_review_status = patch.review_status or existing["review_status"]
            ref_id = str(new_payload.get("invoice_number") or existing["reference_id"])
            primary_entity = str(new_payload.get("vendor") or existing["primary_entity"])

            cur.execute(
                """
                UPDATE public.documents
                SET payload = %s::jsonb,
                    validation_status = %s,
                    validation_errors = %s::jsonb,
                    review_status = %s,
                    audit_log = %s::jsonb,
                    reference_id = %s,
                    primary_entity = %s,
                    reviewed_by = %s
                WHERE id = %s
                RETURNING *;
                """,
                (
                    json.dumps(new_payload, default=str), val_status,
                    json.dumps([i.model_dump() for i in issues]),
                    new_review_status, json.dumps(audit_log),
                    ref_id, primary_entity, patch.actor, doc_id,
                ),
            )
            updated = cur.fetchone()
        conn.commit()
    return updated


@app.delete("/api/v1/documents/{doc_id}")
def delete_document(doc_id: str) -> Dict[str, str]:
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.documents WHERE id = %s RETURNING storage_path;", (doc_id,))
            deleted = cur.fetchone()
        conn.commit()
    if not deleted:
        raise HTTPException(status_code=404, detail="Document not found")
    sp = deleted.get("storage_path")
    if sp and Path(sp).exists():
        Path(sp).unlink(missing_ok=True)
    return {"status": "deleted", "id": doc_id}

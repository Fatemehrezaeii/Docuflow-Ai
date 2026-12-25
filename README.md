# DocuFlow AI v3.0 — Production Backend & Schema-Driven Pipeline

> **Demo UI Notice:** The interactive browser preview runs in **Demo / Preview Mode** (simulated client-side state). Use the commands below to run the real **FastAPI + PostgreSQL 16** backend locally.

## 1. Environment Setup & Startup

```bash
cp .env.example .env
# Edit .env and set a strong POSTGRES_PASSWORD (optionally add GEMINI_API_KEY)

# Start PostgreSQL 16 + FastAPI (n8n is optional)
docker compose up --build

# Or also start pinned n8n (1.80.3):
docker compose --profile automation up --build
```

## 2. Week-1 End-to-End Test Checklist (`curl`)

1. **Health Check:**
```bash
curl http://localhost:8000/health
```

2. **Upload Document (multipart/form-data → saves binary to `STORAGE_DIR`, returns 3-enum status):**
```bash
curl -X POST http://localhost:8000/api/v1/documents/upload \
  -F "doc_type=invoice" \
  -F "file=@./sample_invoice.pdf"
```
Copy the returned `id` UUID into `DOC_ID`.

3. **List & Get Document:**
```bash
export DOC_ID="<paste-uuid-here>"
curl http://localhost:8000/api/v1/documents
curl http://localhost:8000/api/v1/documents/$DOC_ID
```

4. **Human Review Edit (`PATCH` appends to `audit_log` & recomputes `validation_status`):**
```bash
curl -X PATCH http://localhost:8000/api/v1/documents/$DOC_ID \
  -H "Content-Type: application/json" \
  -d '{"review_status": "APPROVED", "actor": "fatemeh", "payload": {"vendor": "CloudScale Inc.", "invoice_number": "INV-2026-0841", "date": "2026-12-10", "currency": "USD", "subtotal": "1900.00", "tax": "161.50", "total": "2061.50", "line_items": []}}'
```

5. **Delete Document (removes DB row + binary file from `./storage`):**
```bash
curl -X DELETE http://localhost:8000/api/v1/documents/$DOC_ID
```

## Status Architecture (3 Independent Enums)

- `extraction_status`: `EXTRACTED` | `PARTIAL_NULL` | `MOCK_TEST` | `FAILED`
- `validation_status`: `VALID` | `WARNINGS` | `FAILED`
- `review_status`: `PENDING` | `APPROVED` | `APPROVED_WITH_WARNINGS` | `REJECTED`

When `GEMINI_API_KEY` is missing, the API runs `mock_extract_invoice()` returning `extraction_status: "MOCK_TEST"` and `confidence: null` (never fake numeric confidence).

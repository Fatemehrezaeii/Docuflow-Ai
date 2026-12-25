-- DocuFlow AI v3.0 — Audited PostgreSQL 16 Schema
CREATE EXTENSION IF NOT EXISTS "pgcrypto";

CREATE TABLE IF NOT EXISTS public.documents (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    doc_type            VARCHAR(48) NOT NULL,
    schema_version      VARCHAR(32) NOT NULL DEFAULT 'invoice.v1.2',
    reference_id        VARCHAR(128) NOT NULL DEFAULT '',
    primary_entity      VARCHAR(255) NOT NULL DEFAULT '',

    -- 3 strictly separated independent status enums
    extraction_status   VARCHAR(24) NOT NULL DEFAULT 'EXTRACTED'
                        CHECK (extraction_status IN ('EXTRACTED', 'PARTIAL_NULL', 'MOCK_TEST', 'FAILED')),
    validation_status   VARCHAR(24) NOT NULL DEFAULT 'VALID'
                        CHECK (validation_status IN ('VALID', 'WARNINGS', 'FAILED')),
    review_status       VARCHAR(32) NOT NULL DEFAULT 'PENDING'
                        CHECK (review_status IN ('PENDING', 'APPROVED', 'APPROVED_WITH_WARNINGS', 'REJECTED')),

    -- Nullable: never populated with fake backend estimates
    confidence          NUMERIC(5, 4),

    -- Original binary file metadata (file lives in STORAGE_DIR volume, NOT inside JSONB)
    source_filename     VARCHAR(255),
    storage_path        TEXT,
    mime_type           VARCHAR(128),

    -- Structured data, validation findings, and human edit history
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,
    validation_errors   JSONB NOT NULL DEFAULT '[]'::jsonb,
    audit_log           JSONB NOT NULL DEFAULT '[]'::jsonb,

    reviewed_by         VARCHAR(128),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_documents_doc_type ON public.documents (doc_type);
CREATE INDEX IF NOT EXISTS idx_documents_review_status ON public.documents (review_status);
CREATE INDEX IF NOT EXISTS idx_documents_validation_status ON public.documents (validation_status);
CREATE INDEX IF NOT EXISTS idx_documents_created_at ON public.documents (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_documents_reference_id ON public.documents (reference_id);
CREATE INDEX IF NOT EXISTS idx_documents_payload_gin ON public.documents USING GIN (payload);
CREATE INDEX IF NOT EXISTS idx_documents_errors_gin ON public.documents USING GIN (validation_errors);

CREATE OR REPLACE FUNCTION public.set_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_documents_updated_at ON public.documents;
CREATE TRIGGER trg_documents_updated_at
    BEFORE UPDATE ON public.documents
    FOR EACH ROW
    EXECUTE FUNCTION public.set_updated_at();

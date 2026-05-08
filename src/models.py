from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class InvoiceStatus(str, Enum):
    PENDING = "pending"
    EXTRACTED = "extracted"
    UPLOADED = "uploaded"
    FAILED = "failed"
    SKIPPED = "skipped"
    NEEDS_REVIEW = "needs_review"


class Classification(str, Enum):
    BUSINESS = "business"
    PERSONAL = "personal"
    AMBIGUOUS = "ambiguous"


@dataclass
class EmailMeta:
    message_id: str
    sender_email: str
    subject: str
    received_at: datetime
    attachment_filename: str


@dataclass
class ExtractedData:
    # Classification
    classification: Classification
    classification_reason: str
    confidence: float

    # Invoice fields (populated when classification == BUSINESS)
    vendor_name: Optional[str] = None
    vendor_siret: Optional[str] = None
    vendor_vat_number: Optional[str] = None
    invoice_number: Optional[str] = None
    invoice_date: Optional[str] = None  # YYYY-MM-DD
    due_date: Optional[str] = None
    currency: str = "EUR"
    amount_ht: Optional[float] = None
    amount_vat: Optional[float] = None
    amount_ttc: Optional[float] = None
    vat_rate: Optional[float] = None
    category_guess: Optional[str] = None
    notes: Optional[str] = None

    @property
    def amounts_valid(self) -> bool:
        if None in (self.amount_ht, self.amount_vat, self.amount_ttc):
            return False
        return abs(self.amount_ht + self.amount_vat - self.amount_ttc) <= 0.02


@dataclass
class Invoice:
    gmail_message_id: str
    pdf_sha256: str
    sender_email: str
    received_at: datetime
    pdf_path: str
    status: InvoiceStatus
    extracted_json: Optional[str] = None
    vendor_name: Optional[str] = None
    invoice_number: Optional[str] = None
    invoice_date: Optional[str] = None
    amount_ht: Optional[float] = None
    amount_ttc: Optional[float] = None
    amount_vat: Optional[float] = None
    currency: str = "EUR"
    confidence_score: Optional[float] = None
    dougs_operation_id: Optional[str] = None
    error_message: Optional[str] = None
    id: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


@dataclass
class RunStats:
    run_id: Optional[int] = None
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    emails_scanned: int = 0
    pdfs_downloaded: int = 0
    classified_business: int = 0
    classified_personal: int = 0
    classified_ambiguous: int = 0
    uploaded_ok: int = 0
    uploaded_failed: int = 0
    skipped_duplicate: int = 0
    errors: list[str] = field(default_factory=list)
    # In-memory invoice lists for the Discord report (not persisted to DB)
    uploaded_invoices: list = field(default_factory=list)
    ambiguous_invoices: list = field(default_factory=list)
    failed_invoices: list = field(default_factory=list)

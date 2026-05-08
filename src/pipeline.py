"""
Main pipeline orchestration.
fetch emails → extract text → classify → upload to Dougs → label Gmail → update DB
"""

import json
from datetime import datetime
from pathlib import Path

import structlog

from . import db
from .config import settings
from .dougs_client import DougsClientError, get_dougs_client
from .extractor import extract_and_classify
from .gmail_fetcher import (
    apply_processed_label,
    fetch_invoice_emails,
    get_gmail_service,
    save_pdf,
)
from .models import Classification, Invoice, InvoiceStatus, RunStats
from .reporter import send_alert

log = structlog.get_logger(__name__)


def run_pipeline() -> RunStats:
    """
    Single pipeline execution. Idempotent — safe to run multiple times.
    Returns stats for this run.
    """
    stats = RunStats()
    stats.run_id = db.start_run()
    stats.started_at = datetime.now()

    log.info("pipeline_start", run_id=stats.run_id, dry_run=settings.dry_run)

    try:
        service = get_gmail_service()
    except RuntimeError as e:
        log.error("gmail_auth_error", error=str(e))
        stats.errors.append(f"Gmail auth: {e}")
        send_alert(
            f"**Gmail — token invalid or expired**\n`{e}`\n\n"
            "**Action:** Regenerate the OAuth token:\n"
            "```\ndocker exec -it factures-agent python -m src.auth_setup\n```",
            level="error",
        )
        db.finish_run(stats)
        return stats

    # Fetch emails with PDF attachments
    try:
        email_pdfs = fetch_invoice_emails(service)
        stats.emails_scanned = len(email_pdfs)
    except Exception as e:
        log.error("gmail_fetch_error", error=str(e))
        stats.errors.append(f"Gmail fetch: {e}")
        db.finish_run(stats)
        return stats

    dougs = get_dougs_client()
    processed_message_ids: set[str] = set()

    for email_meta, pdf_bytes in email_pdfs:
        log.info(
            "processing_email",
            message_id=email_meta.message_id,
            sender=email_meta.sender_email,
            subject=email_meta.subject,
        )

        # Anti-duplicate: message ID (DB check + in-run set for multi-attachment emails)
        if email_meta.message_id in processed_message_ids or db.message_id_exists(email_meta.message_id):
            log.info("skip_already_processed", message_id=email_meta.message_id)
            stats.skipped_duplicate += 1
            continue

        # Save PDF to disk
        try:
            pdf_path, sha256 = save_pdf(pdf_bytes, email_meta)
            stats.pdfs_downloaded += 1
        except Exception as e:
            log.error("pdf_save_error", error=str(e))
            stats.errors.append(f"PDF save: {e}")
            continue

        # Anti-duplicate: SHA256
        if db.sha256_exists(sha256):
            log.info("skip_duplicate_pdf", sha256=sha256[:12])
            stats.skipped_duplicate += 1
            _record_invoice(email_meta, pdf_path, sha256, InvoiceStatus.SKIPPED, None)
            continue

        # Create initial DB record
        invoice = Invoice(
            gmail_message_id=email_meta.message_id,
            pdf_sha256=sha256,
            sender_email=email_meta.sender_email,
            received_at=email_meta.received_at,
            pdf_path=str(pdf_path),
            status=InvoiceStatus.PENDING,
        )
        invoice.id = db.insert_invoice(invoice)

        # Classification + extraction
        try:
            extracted = extract_and_classify(pdf_path, email_meta)
        except Exception as e:
            log.error("extraction_error", message_id=email_meta.message_id, error=str(e))
            invoice.status = InvoiceStatus.FAILED
            invoice.error_message = f"Extraction: {str(e)[:200]}"
            db.update_invoice(invoice)
            stats.errors.append(f"Extraction {email_meta.message_id[:8]}: {e}")
            continue

        # Update invoice with extraction results
        invoice.extracted_json = json.dumps(
            {k: v for k, v in extracted.__dict__.items()}, default=str
        )
        invoice.vendor_name = extracted.vendor_name
        invoice.invoice_number = extracted.invoice_number
        invoice.invoice_date = extracted.invoice_date
        invoice.amount_ht = extracted.amount_ht
        invoice.amount_ttc = extracted.amount_ttc
        invoice.amount_vat = extracted.amount_vat
        invoice.currency = extracted.currency
        invoice.confidence_score = extracted.confidence

        # Classification routing
        if extracted.classification == Classification.PERSONAL:
            stats.classified_personal += 1
            invoice.status = InvoiceStatus.SKIPPED
            invoice.error_message = f"Personal: {extracted.classification_reason}"
            db.update_invoice(invoice)
            # Still label as processed so we don't re-scan
            _safe_apply_label(service, email_meta.message_id)
            log.info(
                "invoice_personal",
                vendor=extracted.vendor_name,
                reason=extracted.classification_reason,
            )
            continue

        if extracted.classification == Classification.AMBIGUOUS:
            stats.classified_ambiguous += 1
            stats.ambiguous_invoices.append(invoice)
            invoice.status = InvoiceStatus.NEEDS_REVIEW
            db.update_invoice(invoice)
            log.info(
                "invoice_ambiguous",
                vendor=extracted.vendor_name,
                reason=extracted.classification_reason,
                confidence=extracted.confidence,
            )
            # Will be included in Discord notification as "needs review"
            continue

        # Warn on incomplete amounts but still upload — Dougs stores the PDF regardless
        if not extracted.amounts_valid:
            log.warning(
                "invoice_amounts_incomplete",
                ht=extracted.amount_ht,
                vat=extracted.amount_vat,
                ttc=extracted.amount_ttc,
                vendor=extracted.vendor_name,
            )
        # Hard block only if TTC is completely absent
        if extracted.amount_ttc is None and extracted.amount_ht is None:
            log.warning("invoice_no_amount", vendor=extracted.vendor_name)
            invoice.status = InvoiceStatus.FAILED
            invoice.error_message = "No amount detected in document"
            db.update_invoice(invoice)
            stats.errors.append(f"No amount: {extracted.vendor_name}")
            continue

        stats.classified_business += 1
        invoice.status = InvoiceStatus.EXTRACTED

        # Upload to Dougs
        try:
            op_id = dougs.upload_invoice(pdf_path, extracted)
            invoice.dougs_operation_id = op_id
            invoice.status = InvoiceStatus.UPLOADED
            stats.uploaded_ok += 1
            stats.uploaded_invoices.append(invoice)
            processed_message_ids.add(email_meta.message_id)
            log.info(
                "invoice_uploaded",
                vendor=extracted.vendor_name,
                amount_ttc=extracted.amount_ttc,
                op_id=op_id,
            )
            # Label Gmail as processed
            _safe_apply_label(service, email_meta.message_id)
        except DougsClientError as e:
            invoice.status = InvoiceStatus.FAILED
            invoice.error_message = str(e)[:500]
            stats.uploaded_failed += 1
            stats.failed_invoices.append(invoice)
            stats.errors.append(f"Dougs upload: {extracted.vendor_name}: {e}")
            log.error(
                "dougs_upload_error",
                vendor=extracted.vendor_name,
                error=str(e),
            )
        finally:
            db.update_invoice(invoice)

    db.finish_run(stats)
    log.info(
        "pipeline_complete",
        run_id=stats.run_id,
        scanned=stats.emails_scanned,
        business=stats.classified_business,
        uploaded=stats.uploaded_ok,
        failed=stats.uploaded_failed,
        skipped=stats.skipped_duplicate,
        ambiguous=stats.classified_ambiguous,
    )
    return stats


def _safe_apply_label(service, message_id: str) -> None:
    try:
        apply_processed_label(service, message_id)
    except Exception as e:
        log.warning("label_apply_failed", message_id=message_id, error=str(e))


def _record_invoice(
    email_meta, pdf_path: Path, sha256: str, status: InvoiceStatus, error: None
) -> None:
    inv = Invoice(
        gmail_message_id=email_meta.message_id,
        pdf_sha256=sha256,
        sender_email=email_meta.sender_email,
        received_at=email_meta.received_at,
        pdf_path=str(pdf_path),
        status=status,
        error_message=error,
    )
    try:
        db.insert_invoice(inv)
    except Exception:
        pass  # Duplicate key, already recorded

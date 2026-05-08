import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from .models import Invoice, InvoiceStatus, RunStats

DB_PATH = Path("/app/data/invoices.db")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS invoices (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                gmail_message_id    TEXT UNIQUE NOT NULL,
                pdf_sha256          TEXT UNIQUE NOT NULL,
                sender_email        TEXT NOT NULL,
                received_at         TEXT NOT NULL,
                pdf_path            TEXT NOT NULL,
                status              TEXT NOT NULL DEFAULT 'pending',
                extracted_json      TEXT,
                vendor_name         TEXT,
                invoice_number      TEXT,
                invoice_date        TEXT,
                amount_ht           REAL,
                amount_ttc          REAL,
                amount_vat          REAL,
                currency            TEXT DEFAULT 'EUR',
                confidence_score    REAL,
                dougs_operation_id  TEXT,
                error_message       TEXT,
                created_at          TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at          TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS runs (
                id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at              TEXT NOT NULL,
                finished_at             TEXT,
                emails_scanned          INTEGER DEFAULT 0,
                pdfs_downloaded         INTEGER DEFAULT 0,
                classified_business     INTEGER DEFAULT 0,
                classified_personal     INTEGER DEFAULT 0,
                classified_ambiguous    INTEGER DEFAULT 0,
                uploaded_ok             INTEGER DEFAULT 0,
                uploaded_failed         INTEGER DEFAULT 0,
                skipped_duplicate       INTEGER DEFAULT 0,
                errors_json             TEXT DEFAULT '[]'
            );

            CREATE INDEX IF NOT EXISTS idx_invoices_status ON invoices(status);
            CREATE INDEX IF NOT EXISTS idx_invoices_received ON invoices(received_at);
        """)


def message_id_exists(message_id: str) -> bool:
    """Only skip invoices that are definitively done — retry failed/ambiguous."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM invoices WHERE gmail_message_id = ? AND status IN ('uploaded', 'skipped')",
            (message_id,),
        ).fetchone()
    return row is not None


def sha256_exists(sha256: str) -> bool:
    """Only skip PDFs that are definitively done — retry failed/ambiguous."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id FROM invoices WHERE pdf_sha256 = ? AND status IN ('uploaded', 'skipped')",
            (sha256,),
        ).fetchone()
    return row is not None


def insert_invoice(inv: Invoice) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO invoices
               (gmail_message_id, pdf_sha256, sender_email, received_at, pdf_path, status)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(gmail_message_id) DO UPDATE SET
                 status=excluded.status,
                 pdf_sha256=excluded.pdf_sha256,
                 updated_at=datetime('now')""",
            (
                inv.gmail_message_id,
                inv.pdf_sha256,
                inv.sender_email,
                inv.received_at.isoformat(),
                inv.pdf_path,
                inv.status.value,
            ),
        )
    return cur.lastrowid


def update_invoice(inv: Invoice) -> None:
    with get_conn() as conn:
        conn.execute(
            """UPDATE invoices SET
               status=?, extracted_json=?, vendor_name=?, invoice_number=?,
               invoice_date=?, amount_ht=?, amount_ttc=?, amount_vat=?,
               currency=?, confidence_score=?, dougs_operation_id=?,
               error_message=?, updated_at=datetime('now')
               WHERE gmail_message_id=?""",
            (
                inv.status.value,
                inv.extracted_json,
                inv.vendor_name,
                inv.invoice_number,
                inv.invoice_date,
                inv.amount_ht,
                inv.amount_ttc,
                inv.amount_vat,
                inv.currency,
                inv.confidence_score,
                inv.dougs_operation_id,
                inv.error_message,
                inv.gmail_message_id,
            ),
        )


def start_run() -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO runs (started_at) VALUES (?)",
            (datetime.now().isoformat(),),
        )
    return cur.lastrowid


def finish_run(stats: RunStats) -> None:
    with get_conn() as conn:
        conn.execute(
            """UPDATE runs SET
               finished_at=?, emails_scanned=?, pdfs_downloaded=?,
               classified_business=?, classified_personal=?, classified_ambiguous=?,
               uploaded_ok=?, uploaded_failed=?, skipped_duplicate=?, errors_json=?
               WHERE id=?""",
            (
                datetime.now().isoformat(),
                stats.emails_scanned,
                stats.pdfs_downloaded,
                stats.classified_business,
                stats.classified_personal,
                stats.classified_ambiguous,
                stats.uploaded_ok,
                stats.uploaded_failed,
                stats.skipped_duplicate,
                json.dumps(stats.errors),
                stats.run_id,
            ),
        )


def get_invoices_by_run(run_id: int) -> list[Invoice]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM invoices WHERE created_at >= "
            "(SELECT started_at FROM runs WHERE id = ?) "
            "AND created_at <= COALESCE("
            "(SELECT finished_at FROM runs WHERE id = ?), datetime('now')) "
            "ORDER BY created_at",
            (run_id, run_id),
        ).fetchall()
    return [_row_to_invoice(r) for r in rows]


def get_invoices_since(since: datetime) -> list[Invoice]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM invoices WHERE received_at >= ? ORDER BY received_at DESC",
            (since.isoformat(),),
        ).fetchall()
    return [_row_to_invoice(r) for r in rows]


def get_runs_since(since: datetime) -> list[RunStats]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM runs WHERE started_at >= ? ORDER BY started_at DESC",
            (since.isoformat(),),
        ).fetchall()
    return [_row_to_run(r) for r in rows]


def _row_to_invoice(row: sqlite3.Row) -> Invoice:
    return Invoice(
        id=row["id"],
        gmail_message_id=row["gmail_message_id"],
        pdf_sha256=row["pdf_sha256"],
        sender_email=row["sender_email"],
        received_at=datetime.fromisoformat(row["received_at"]),
        pdf_path=row["pdf_path"],
        status=InvoiceStatus(row["status"]),
        extracted_json=row["extracted_json"],
        vendor_name=row["vendor_name"],
        invoice_number=row["invoice_number"],
        invoice_date=row["invoice_date"],
        amount_ht=row["amount_ht"],
        amount_ttc=row["amount_ttc"],
        amount_vat=row["amount_vat"],
        currency=row["currency"] or "EUR",
        confidence_score=row["confidence_score"],
        dougs_operation_id=row["dougs_operation_id"],
        error_message=row["error_message"],
        created_at=datetime.fromisoformat(row["created_at"]) if row["created_at"] else None,
        updated_at=datetime.fromisoformat(row["updated_at"]) if row["updated_at"] else None,
    )


def _row_to_run(row: sqlite3.Row) -> RunStats:
    return RunStats(
        run_id=row["id"],
        started_at=datetime.fromisoformat(row["started_at"]) if row["started_at"] else None,
        finished_at=datetime.fromisoformat(row["finished_at"]) if row["finished_at"] else None,
        emails_scanned=row["emails_scanned"],
        pdfs_downloaded=row["pdfs_downloaded"],
        classified_business=row["classified_business"],
        classified_personal=row["classified_personal"],
        classified_ambiguous=row["classified_ambiguous"],
        uploaded_ok=row["uploaded_ok"],
        uploaded_failed=row["uploaded_failed"],
        skipped_duplicate=row["skipped_duplicate"],
        errors=json.loads(row["errors_json"] or "[]"),
    )

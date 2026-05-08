"""
Discord reporter — pipeline summary + real-time alerts.
Falls back to markdown file if Discord webhook is not configured.
"""

from datetime import datetime, timedelta
from pathlib import Path

import httpx
import structlog

from . import db
from .config import settings
from .models import InvoiceStatus, RunStats

log = structlog.get_logger(__name__)


def send_pipeline_report(stats: RunStats) -> None:
    """Send a Discord recap right after a pipeline run completes."""
    if not settings.is_discord_configured:
        return

    uploaded = stats.uploaded_invoices
    ambiguous = stats.ambiguous_invoices
    failed = stats.failed_invoices

    # Completely silent if nothing was found at all
    if stats.emails_scanned == 0 and not uploaded and not ambiguous and not failed:
        log.info("pipeline_report_skipped_nothing_to_report")
        return

    # Also silent if everything was already processed (no new work done)
    if not uploaded and not ambiguous and not failed and stats.skipped_duplicate > 0:
        log.info("pipeline_report_skipped_all_already_processed")
        return

    now = datetime.now()
    lines = []

    if uploaded:
        total_ttc = sum(i.amount_ttc or 0 for i in uploaded)
        lines.append(f"✅ **{len(uploaded)} new invoice(s) uploaded** — {total_ttc:.2f} EUR TTC")
        for inv in uploaded:
            vendor = inv.vendor_name or inv.sender_email.split("@")[0]
            amount = f"{inv.amount_ttc:.2f} EUR" if inv.amount_ttc else "amount ?"
            date = f" — {inv.invoice_date}" if inv.invoice_date else ""
            lines.append(f"  • **{vendor}** — {amount}{date}")
        lines.append("")

    if ambiguous:
        lines.append(f"⚠️ **{len(ambiguous)} invoice(s) to classify manually in Dougs**")
        for inv in ambiguous:
            vendor = inv.vendor_name or inv.sender_email.split("@")[0]
            amount = f"{inv.amount_ttc:.2f} EUR" if inv.amount_ttc else "amount ?"
            lines.append(f"  • {vendor} — {amount}")
        lines.append("")

    if failed:
        lines.append(f"❌ **{len(failed)} upload failure(s)**")
        for inv in failed:
            vendor = inv.vendor_name or inv.sender_email.split("@")[0]
            err = (inv.error_message or "unknown error")[:80]
            lines.append(f"  • {vendor}: {err}")
        lines.append("")

    footer_parts = []
    if stats.emails_scanned:
        footer_parts.append(f"{stats.emails_scanned} email(s) scanned")
    if stats.classified_personal:
        footer_parts.append(f"{stats.classified_personal} personal ignored")
    if stats.skipped_duplicate:
        footer_parts.append(f"{stats.skipped_duplicate} already processed")
    if footer_parts:
        lines.append(f"*{' • '.join(footer_parts)}*")

    content = "\n".join(lines)
    _send_discord(content, title="🧾 Factures Agent")
    log.info("pipeline_report_sent", uploaded=len(uploaded), ambiguous=len(ambiguous))


def send_daily_report() -> None:
    now = datetime.now()
    yesterday = now - timedelta(days=1)
    week_ago = now - timedelta(days=7)
    month_ago = now - timedelta(days=30)

    invoices_yesterday = db.get_invoices_since(yesterday)
    invoices_week = db.get_invoices_since(week_ago)
    invoices_month = db.get_invoices_since(month_ago)
    runs_yesterday = db.get_runs_since(yesterday)

    report = _build_report(
        now, invoices_yesterday, invoices_week, invoices_month, runs_yesterday
    )

    if settings.is_discord_configured:
        _send_discord(report, title="📊 Daily Report — Factures Agent")
    else:
        _save_to_file(report, now)


def send_alert(message: str, level: str = "warning") -> None:
    """Send an immediate Discord alert."""
    emoji = {"info": "ℹ️", "warning": "⚠️", "error": "🚨"}.get(level, "⚠️")
    webhook = settings.discord_alert_webhook_url or settings.discord_webhook_url
    if webhook:
        _send_discord(message, title=f"{emoji} Factures Agent — Alert", webhook_url=webhook)
    else:
        log.warning("discord_not_configured_alert", message=message)


def send_needs_review_alert(vendor: str, amount: str, reason: str, pdf_name: str) -> None:
    """Alert for invoices that need manual classification."""
    msg = (
        f"**Ambiguous invoice — manual review required**\n"
        f"Vendor: `{vendor or 'unknown'}`\n"
        f"Amount: `{amount}`\n"
        f"Reason: {reason}\n"
        f"File: `{pdf_name}`\n"
        f"Action: log in to Dougs and add it manually if needed."
    )
    send_alert(msg, level="warning")


def _build_report(now, inv_yesterday, inv_week, inv_month, runs) -> str:
    date_str = now.strftime("%d/%m/%Y")

    # Yesterday stats
    uploaded_y = [i for i in inv_yesterday if i.status == InvoiceStatus.UPLOADED]
    failed_y = [i for i in inv_yesterday if i.status == InvoiceStatus.FAILED]
    ambiguous_y = [i for i in inv_yesterday if i.status == InvoiceStatus.NEEDS_REVIEW]
    skipped_y = [i for i in inv_yesterday if i.status == InvoiceStatus.SKIPPED]

    # Weekly/monthly totals
    uploaded_w = sum(1 for i in inv_week if i.status == InvoiceStatus.UPLOADED)
    uploaded_m = sum(1 for i in inv_month if i.status == InvoiceStatus.UPLOADED)
    amount_ttc_m = sum(i.amount_ttc or 0 for i in inv_month if i.status == InvoiceStatus.UPLOADED)

    lines = [
        f"## Invoice Report — {date_str}",
        "",
        f"**Yesterday:** {len(uploaded_y)} uploaded • {len(failed_y)} errors • "
        f"{len(ambiguous_y)} to review • {len(skipped_y)} ignored",
        f"**This week:** {uploaded_w} uploaded",
        f"**This month:** {uploaded_m} uploaded • {amount_ttc_m:.2f}€ TTC total",
        "",
    ]

    if uploaded_y:
        lines.append("### ✅ Uploaded yesterday")
        for inv in uploaded_y:
            amount = f"{inv.amount_ttc:.2f}€" if inv.amount_ttc else "?"
            date = inv.invoice_date or "?"
            vendor = inv.vendor_name or inv.sender_email
            op = f" [Dougs: {inv.dougs_operation_id}]" if inv.dougs_operation_id else ""
            lines.append(f"- {vendor} — {amount} TTC — {date}{op}")
        lines.append("")

    if ambiguous_y:
        lines.append("### ⚠️ To review manually")
        for inv in ambiguous_y:
            vendor = inv.vendor_name or inv.sender_email
            amount = f"{inv.amount_ttc:.2f}€" if inv.amount_ttc else "?"
            lines.append(f"- {vendor} — {amount} — `{inv.pdf_path.split('/')[-1]}`")
        lines.append("")

    if failed_y:
        lines.append("### ❌ Failures")
        for inv in failed_y:
            vendor = inv.vendor_name or inv.sender_email
            err = (inv.error_message or "")[:100]
            lines.append(f"- {vendor}: {err}")
        lines.append("")

    if runs:
        total_scanned = sum(r.emails_scanned for r in runs)
        lines.append(f"*{len(runs)} run(s) yesterday — {total_scanned} emails scanned*")

    return "\n".join(lines)


def _send_discord(content: str, title: str = "", webhook_url: str = "") -> None:
    # Discord embeds have a 4096 char limit; split if needed
    chunks = _split_message(content, max_len=3900)
    url = webhook_url or settings.discord_webhook_url

    for i, chunk in enumerate(chunks):
        embed = {
            "title": title if i == 0 else f"{title} (continued {i+1})",
            "description": chunk,
            "color": 0x5865F2,  # Discord blurple
            "footer": {"text": f"factures-agent • {settings.company_name}"},
        }
        payload = {"embeds": [embed]}

        try:
            resp = httpx.post(url, json=payload, timeout=10)
            resp.raise_for_status()
            log.info("discord_sent", chars=len(chunk))
        except httpx.HTTPError as e:
            log.error("discord_send_failed", error=str(e))


def _save_to_file(content: str, now: datetime) -> None:
    report_dir = Path("/app/data/reports")
    report_dir.mkdir(parents=True, exist_ok=True)
    path = report_dir / f"{now.strftime('%Y-%m-%d')}.md"
    path.write_text(content)
    log.info("report_saved", path=str(path))


def _split_message(text: str, max_len: int) -> list[str]:
    if len(text) <= max_len:
        return [text]
    chunks = []
    while text:
        chunks.append(text[:max_len])
        text = text[max_len:]
    return chunks

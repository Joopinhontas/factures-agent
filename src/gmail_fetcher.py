import base64
import hashlib
import re
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional

import httpx
import structlog
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from tenacity import retry, stop_after_attempt, wait_exponential

from .config import settings
from .models import EmailMeta

log = structlog.get_logger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]

# Gmail quota: 250 units/user/sec. list=5, get=5, modify=5
# We sleep between calls to stay safe.
_GMAIL_CALL_DELAY = 0.1  # seconds between API calls


def get_gmail_service():
    creds = _load_credentials()
    service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    return service


def _load_credentials() -> Credentials:
    token_path = settings.gmail_token_path
    creds = None

    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        _save_token(creds)
        log.info("gmail_token_refreshed")
        return creds

    if creds and creds.valid:
        return creds

    raise RuntimeError(
        "Gmail token missing or invalid. "
        "Run: docker exec -it factures-agent python -m src.auth_setup"
    )


def _save_token(creds: Credentials) -> None:
    settings.gmail_token_path.parent.mkdir(parents=True, exist_ok=True)
    settings.gmail_token_path.write_text(creds.to_json())


def run_auth_setup() -> None:
    """One-time interactive OAuth flow. Run via: python -m src.auth_setup"""
    if not settings.gmail_credentials_path.exists():
        raise FileNotFoundError(
            f"credentials.json not found: {settings.gmail_credentials_path}\n"
            "Download it from Google Cloud Console → APIs & Services → Credentials"
        )

    flow = InstalledAppFlow.from_client_secrets_file(
        str(settings.gmail_credentials_path), SCOPES
    )
    # run_console() removed in google-auth-oauthlib >= 1.0 — manual OOB flow
    flow.redirect_uri = "urn:ietf:wg:oauth:2.0:oob"
    auth_url, _ = flow.authorization_url(access_type="offline", prompt="consent")
    print(f"\n1. Open this URL in your browser:\n\n  {auth_url}\n")
    print("2. Authorize access, copy the code displayed by Google")
    code = input("3. Paste the code here: ").strip()
    flow.fetch_token(code=code)
    creds = flow.credentials
    _save_token(creds)
    log.info("gmail_auth_complete", token_path=str(settings.gmail_token_path))
    print(f"\nAuthentication successful. Token saved to {settings.gmail_token_path}")


_UBER_QUERY_SUFFIX = " -label:factures-traitees newer_than:14d"
# {A B} = OR in Gmail search — only fetch receipt/order emails, not security alerts
_UBER_QUERIES = [
    "from:uber.com {subject:receipt subject:order subject:facture subject:recu}" + _UBER_QUERY_SUFFIX,
    "from:ubereats.com" + _UBER_QUERY_SUFFIX,
]


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
def fetch_invoice_emails(service) -> list[tuple[EmailMeta, bytes]]:
    """
    Returns list of (EmailMeta, pdf_bytes) for all unprocessed invoice emails.
    Rate-limited + retried.
    """
    results = []
    seen_ids: set[str] = set()

    # Main query (PDF attachments)
    try:
        messages = _list_messages(service, settings.gmail_query)
        log.info("gmail_messages_found", count=len(messages), query=settings.gmail_query)
    except HttpError as e:
        log.error("gmail_list_error", error=str(e))
        raise

    for m in messages:
        seen_ids.add(m["id"])

    # Supplementary queries for vendors without PDF attachments (e.g. Uber)
    for q in _UBER_QUERIES:
        try:
            extra = _list_messages(service, q)
            new = [m for m in extra if m["id"] not in seen_ids]
            if new:
                log.info("gmail_extra_messages_found", count=len(new), query=q)
            for m in new:
                seen_ids.add(m["id"])
            messages = messages + new
        except HttpError as e:
            log.warning("gmail_extra_query_error", query=q, error=str(e))

    for msg_stub in messages:
        time.sleep(_GMAIL_CALL_DELAY)
        try:
            meta, pdf_attachments = _get_message_with_pdfs(service, msg_stub["id"])
            if meta is None:
                continue
            # No PDF attachment — try to find a download link in the HTML body
            if not pdf_attachments:
                pdf_attachments = _fetch_linked_pdfs(
                    service, msg_stub["id"],
                    sender=meta.get("from", ""),
                    subject=meta.get("subject", ""),
                )
            if not pdf_attachments:
                log.debug("no_pdf_found", message_id=msg_stub["id"])
                continue
            for pdf_bytes, filename in pdf_attachments:
                email_meta = EmailMeta(
                    message_id=msg_stub["id"],
                    sender_email=meta["from"],
                    subject=meta["subject"],
                    received_at=meta["date"],
                    attachment_filename=filename,
                )
                results.append((email_meta, pdf_bytes))
        except HttpError as e:
            log.warning("gmail_message_error", message_id=msg_stub["id"], error=str(e))
            continue

    return results


def _list_messages(service, query: str) -> list[dict]:
    messages = []
    page_token = None

    while True:
        kwargs = {"userId": "me", "q": query, "maxResults": 100}
        if page_token:
            kwargs["pageToken"] = page_token

        response = service.users().messages().list(**kwargs).execute()
        time.sleep(_GMAIL_CALL_DELAY)

        messages.extend(response.get("messages", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break

    return messages


def _get_message_with_pdfs(
    service, message_id: str
) -> tuple[Optional[dict], list[tuple[bytes, str]]]:
    msg = service.users().messages().get(
        userId="me", id=message_id, format="full"
    ).execute()

    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    sender = headers.get("from", "")
    subject = headers.get("subject", "")
    date_str = headers.get("date", "")

    try:
        received_at = parsedate_to_datetime(date_str)
    except Exception:
        received_at = datetime.now()

    meta = {"from": sender, "subject": subject, "date": received_at}
    pdf_attachments = _extract_pdf_attachments(service, message_id, msg["payload"])

    return meta, pdf_attachments


def _extract_pdf_attachments(
    service, message_id: str, payload: dict
) -> list[tuple[bytes, str]]:
    results = []
    parts = payload.get("parts", [])

    # Handle single-part messages
    if not parts and payload.get("mimeType", "").lower() == "application/pdf":
        body = payload.get("body", {})
        if body.get("attachmentId"):
            data = _fetch_attachment(service, message_id, body["attachmentId"])
            if data:
                results.append((data, payload.get("filename", "document.pdf")))
        return results

    for part in parts:
        # Recurse into multipart
        if part.get("mimeType", "").startswith("multipart/"):
            results.extend(_extract_pdf_attachments(service, message_id, part))
            continue

        mime = part.get("mimeType", "").lower()
        filename = part.get("filename", "")

        if mime == "application/pdf" or (filename.lower().endswith(".pdf")):
            body = part.get("body", {})
            attachment_id = body.get("attachmentId")
            if attachment_id:
                time.sleep(_GMAIL_CALL_DELAY)
                data = _fetch_attachment(service, message_id, attachment_id)
                if data:
                    results.append((data, filename or "attachment.pdf"))

    return results


def _fetch_linked_pdfs(service, message_id: str, sender: str = "", subject: str = "") -> list[tuple[bytes, str]]:
    """For emails like Uber that link to a PDF instead of attaching it."""
    try:
        msg = service.users().messages().get(
            userId="me", id=message_id, format="full"
        ).execute()
    except Exception:
        return []

    html_body = _extract_html_body(msg["payload"])
    if not html_body:
        return []

    # Find PDF download URLs in the HTML
    # Uber uses patterns like href="https://...pdf" or href="https://...receipt..."
    pdf_urls = re.findall(
        r'href=["\']([^"\']*(?:\.pdf|/pdf|download|receipt|uber\.com|ubereats\.com)[^"\']*)["\']',
        html_body,
        re.IGNORECASE,
    )
    log.info(
        "pdf_link_candidates",
        message_id=message_id,
        count=len(pdf_urls),
        urls=[u[:100] for u in pdf_urls[:5]],
    )
    # Also catch Google-redirected URLs wrapping the real link
    import urllib.parse
    for url in list(pdf_urls):
        if "google.com/url" in url:
            match = re.search(r'[?&]q=([^&]+)', url)
            if match:
                pdf_urls.append(urllib.parse.unquote(match.group(1)))

    for url in pdf_urls[:3]:  # Limit to first 3 candidates
        try:
            resp = httpx.get(url, follow_redirects=True, timeout=20,
                             headers={"User-Agent": "Mozilla/5.0"})
            log.info("pdf_link_response", url=url[:80], status=resp.status_code,
                     content_start=resp.content[:20])
            if resp.status_code == 200 and b"%PDF" in resp.content[:10]:
                filename = url.split("/")[-1].split("?")[0] or "receipt.pdf"
                if not filename.lower().endswith(".pdf"):
                    filename += ".pdf"
                log.info("pdf_downloaded_from_link", message_id=message_id, url=url[:80])
                return [(resp.content, filename)]
        except Exception as e:
            log.info("pdf_link_fetch_failed", url=url[:80], error=str(e))

    # Fallback: all links require auth — build a PDF from the HTML body text
    text = _strip_html(html_body)
    if len(text.strip()) < 50:
        return []
    # Focus on the window around the first monetary amount to keep text short
    focused = _focus_on_amounts(text)
    log.info("pdf_from_html_fallback", message_id=message_id,
             raw_chars=len(text), focused_chars=len(focused))
    pdf_bytes = _html_text_to_pdf(focused)
    if pdf_bytes is None:
        from .reporter import send_alert
        send_alert(
            f"**Email without usable PDF — unknown format**\n"
            f"From: `{sender or 'unknown'}`\n"
            f"Subject: `{subject or 'unknown'}`\n\n"
            "The HTML→PDF fallback failed. Uber may have changed their email templates.\n\n"
            "**Debug:**\n"
            "```\ndocker logs factures-agent | grep html_to_pdf\n```",
            level="warning",
        )
        return []
    return [(pdf_bytes, "receipt.pdf")]


def _extract_html_body(payload: dict) -> str:
    """Recursively extract HTML body from email payload."""
    mime = payload.get("mimeType", "")
    if mime == "text/html":
        data = payload.get("body", {}).get("data", "")
        if data:
            return base64.urlsafe_b64decode(data).decode("utf-8", errors="ignore")
    for part in payload.get("parts", []):
        result = _extract_html_body(part)
        if result:
            return result
    return ""


def _focus_on_amounts(text: str, window: int = 4000) -> str:
    """Extract text spanning ALL monetary amounts — captures VAT + subtotal + total."""
    matches = list(re.finditer(r'[€$£]\s*\d+[,.]?\d*|\d+[,.]\d{2}\s*[€$£]', text))
    if not matches:
        return text[:window]
    start = max(0, matches[0].start() - 600)
    end = min(len(text), matches[-1].end() + 600)
    result = text[start:end]
    if len(result) > window:
        result = result[:window]
    return result


def _strip_html(html: str) -> str:
    # Remove style/script blocks WITH their content first
    text = re.sub(r'<style[^>]*>.*?</style>', '', html, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'<script[^>]*>.*?</script>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Block elements → newline for readable structure
    text = re.sub(r'<(?:br|p|div|tr|li|h[1-6])\b[^>]*>', '\n', text, flags=re.IGNORECASE)
    # Remove remaining tags
    text = re.sub(r'<[^>]+>', ' ', text)
    for entity, char in [('&nbsp;', ' '), ('&amp;', '&'), ('&lt;', '<'),
                          ('&gt;', '>'), ('&quot;', '"'), ('&#39;', "'")]:
        text = text.replace(entity, char)
    text = re.sub(r'&#\d+;', '', text)
    text = re.sub(r'&[a-z]+;', ' ', text)
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def _html_text_to_pdf(text: str) -> Optional[bytes]:
    try:
        from fpdf import FPDF
        pdf = FPDF()
        pdf.add_page()
        pdf.set_font("Helvetica", size=9)
        pdf.set_margins(15, 15, 15)
        # Helvetica is Latin-1 only — replace common non-Latin1 chars before encoding
        safe_text = (
            text[:8000]
            .replace("€", "EUR")
            .replace("’", "'").replace("‘", "'")
            .replace("“", '"').replace("”", '"')
            .replace("–", "-").replace("—", "-")
            .encode("latin-1", errors="replace").decode("latin-1")
        )
        pdf.multi_cell(0, 5, safe_text)
        return bytes(pdf.output())
    except Exception as e:
        log.warning("html_to_pdf_failed", error=str(e))
        return None


def _fetch_attachment(service, message_id: str, attachment_id: str) -> Optional[bytes]:
    att = service.users().messages().attachments().get(
        userId="me", messageId=message_id, id=attachment_id
    ).execute()
    data = att.get("data")
    if not data:
        return None
    return base64.urlsafe_b64decode(data)


def save_pdf(pdf_bytes: bytes, email_meta: EmailMeta) -> tuple[Path, str]:
    """Save PDF to disk, return (path, sha256)."""
    sha256 = hashlib.sha256(pdf_bytes).hexdigest()
    pdf_dir = Path("/app/data/pdfs")
    pdf_dir.mkdir(parents=True, exist_ok=True)

    safe_filename = "".join(
        c if c.isalnum() or c in "._-" else "_"
        for c in email_meta.attachment_filename
    )
    filename = f"{sha256[:12]}_{safe_filename}"
    pdf_path = pdf_dir / filename

    if not pdf_path.exists():
        pdf_path.write_bytes(pdf_bytes)

    return pdf_path, sha256


def apply_processed_label(service, message_id: str) -> None:
    if settings.dry_run:
        log.info("dry_run_skip_label", message_id=message_id)
        return

    label_id = _get_or_create_label(service, settings.gmail_processed_label)
    time.sleep(_GMAIL_CALL_DELAY)
    service.users().messages().modify(
        userId="me",
        id=message_id,
        body={"addLabelIds": [label_id]},
    ).execute()
    log.info("gmail_label_applied", message_id=message_id, label=settings.gmail_processed_label)


def _get_or_create_label(service, label_name: str) -> str:
    labels = service.users().labels().list(userId="me").execute()
    time.sleep(_GMAIL_CALL_DELAY)
    for label in labels.get("labels", []):
        if label["name"].lower() == label_name.lower():
            return label["id"]

    # Create label
    new_label = service.users().labels().create(
        userId="me",
        body={
            "name": label_name,
            "labelListVisibility": "labelShow",
            "messageListVisibility": "show",
        },
    ).execute()
    time.sleep(_GMAIL_CALL_DELAY)
    log.info("gmail_label_created", label=label_name, id=new_label["id"])
    return new_label["id"]

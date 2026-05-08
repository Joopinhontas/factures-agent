import json
import re
from pathlib import Path
from typing import Optional

import httpx
import pdfplumber
import structlog
from tenacity import retry, stop_after_attempt, wait_exponential

from .config import settings
from .models import Classification, EmailMeta, ExtractedData

log = structlog.get_logger(__name__)

# Vendors always classified as professional (case-insensitive)
_PRO_VENDORS = {
    "uber eats", "ubereats", "uber-eats", "uber.com", "uber receipts",
    "deliveroo",
    "amazon",
    "amazon.fr", "amazon web services", "aws",
    "anthropic",  # Claude API — pro tooling
    "openai",     # Pro API
    "github",     # Dev tooling
    "gitlab",
    "vercel", "netlify", "cloudflare",
    "scaleway", "ovh", "infomaniak",
}

# Senders always classified as personal (entertainment, personal)
_PERSONAL_SENDERS = {
    "netflix", "spotify", "disney", "apple.com",
    "playstation", "xbox", "steam", "epicgames",
    "geoguessr", "paddle.com",  # games / entertainment
    "deezer", "canal+", "canalplus",
}


def extract_and_classify(pdf_path: Path, email_meta: EmailMeta) -> ExtractedData:
    """
    Step 1: extract text from PDF (pdfplumber → OCR fallback)
    Step 2: apply hard-coded rules for obvious cases
    Step 3: send to Ollama for classification + structured extraction
    Step 4: apply VAT fallback for Uber/Deliveroo if VAT missing
    """
    text = _extract_text(pdf_path)
    log.debug("pdf_text_extracted", path=str(pdf_path), chars=len(text))

    # Fast-path: hard rules before hitting Ollama
    fast = _fast_classify(text, email_meta)
    if fast is not None:
        log.info(
            "fast_classification",
            result=fast.classification.value,
            reason=fast.classification_reason,
        )
        if fast.classification == Classification.BUSINESS:
            # Still need Ollama to extract the structured data
            extracted = _call_ollama(text, email_meta)
            if extracted:
                extracted.classification = Classification.BUSINESS
                extracted.classification_reason = fast.classification_reason
                extracted.confidence = max(fast.confidence, extracted.confidence)
                result = extracted
            else:
                result = fast
        else:
            result = fast
    else:
        # Full Ollama classification + extraction
        result = _call_ollama(text, email_meta)
        if result is None:
            return ExtractedData(
                classification=Classification.AMBIGUOUS,
                classification_reason="Ollama unavailable or invalid response",
                confidence=0.0,
            )

    _apply_uber_vat_fallback(result, email_meta)
    return result


_UBER_DELIVEROO_SENDERS = {"uber", "ubereats", "uber eats", "deliveroo"}


def _apply_uber_vat_fallback(data: ExtractedData, email_meta: EmailMeta) -> None:
    """
    Uber Eats / Deliveroo receipts don't include VAT breakdown.
    Legal rate in France for delivered food: 10%.
    Recalculate HT and VAT from TTC when they are absent.
    """
    if data.amount_vat is not None:
        return  # VAT already extracted, nothing to do

    sender_lower = email_meta.sender_email.lower()
    is_uber_deliveroo = any(s in sender_lower for s in _UBER_DELIVEROO_SENDERS)
    if not is_uber_deliveroo:
        return

    if data.amount_ttc is None:
        return

    vat_rate = 10.0
    amount_ht = round(data.amount_ttc / 1.10, 2)
    amount_vat = round(data.amount_ttc - amount_ht, 2)

    data.amount_ht = amount_ht
    data.amount_vat = amount_vat
    data.vat_rate = vat_rate
    note = f"VAT 10% calculated automatically (delivered food FR) — Uber/Deliveroo receipt without VAT detail."
    data.notes = f"{data.notes} | {note}" if data.notes else note

    log.info(
        "uber_vat_fallback_applied",
        ttc=data.amount_ttc,
        ht=amount_ht,
        vat=amount_vat,
        sender=email_meta.sender_email,
    )


def _extract_text(pdf_path: Path) -> str:
    text = ""
    try:
        with pdfplumber.open(pdf_path) as pdf:
            for page in pdf.pages:
                t = page.extract_text() or ""
                text += t + "\n"
    except Exception as e:
        log.warning("pdfplumber_failed", path=str(pdf_path), error=str(e))

    if len(text.strip()) >= 50:
        return text.strip()

    # OCR fallback for scanned/image PDFs
    log.info("ocr_fallback", path=str(pdf_path), pdfplumber_chars=len(text.strip()))
    return _ocr_pdf(pdf_path)


def _ocr_pdf(pdf_path: Path) -> str:
    try:
        from pdf2image import convert_from_path
        import pytesseract

        pages = convert_from_path(str(pdf_path), dpi=200)
        texts = []
        for page_img in pages:
            t = pytesseract.image_to_string(page_img, lang="fra+eng")
            texts.append(t)
        return "\n".join(texts).strip()
    except Exception as e:
        log.error("ocr_failed", path=str(pdf_path), error=str(e))
        return ""


def _fast_classify(text: str, email_meta: EmailMeta) -> Optional[ExtractedData]:
    """Hard rules that don't need Ollama."""
    text_lower = text.lower()
    sender_lower = email_meta.sender_email.lower()
    subject_lower = email_meta.subject.lower()
    full_lower = text_lower + " " + sender_lower + " " + subject_lower

    # Company name match (strict — must match configured variants exactly)
    company_variants = [v.lower() for v in settings.company_variants_list]
    for variant in company_variants:
        if variant in text_lower:
            return ExtractedData(
                classification=Classification.BUSINESS,
                classification_reason=f"Document mentions '{variant}'",
                confidence=0.95,
            )

    # SIREN match
    if settings.company_siren and settings.company_siren in text:
        return ExtractedData(
            classification=Classification.BUSINESS,
            classification_reason=f"Document mentions SIREN {settings.company_siren}",
            confidence=0.95,
        )

    # Pro vendors
    for vendor in _PRO_VENDORS:
        if vendor in sender_lower or vendor in full_lower:
            weekday_check = _is_weekday_sender(email_meta, vendor)
            if weekday_check is None or weekday_check:
                return ExtractedData(
                    classification=Classification.BUSINESS,
                    classification_reason=f"Known pro vendor: {vendor}",
                    confidence=0.90,
                )

    # Personal vendors
    for personal in _PERSONAL_SENDERS:
        if personal in sender_lower:
            return ExtractedData(
                classification=Classification.PERSONAL,
                classification_reason=f"Known personal vendor: {personal}",
                confidence=0.95,
            )

    return None  # Let Ollama decide


def _is_weekday_sender(email_meta: EmailMeta, vendor: str) -> Optional[bool]:
    """For Uber Eats / Deliveroo, only classify as pro on weekdays."""
    if "uber" in vendor or "deliveroo" in vendor or "uber.com" in vendor:
        return email_meta.received_at.weekday() < 5  # 0=Monday, 4=Friday
    return None  # No weekday restriction for this vendor


@retry(stop=stop_after_attempt(2), wait=wait_exponential(multiplier=1, min=3, max=10))
def _call_ollama(text: str, email_meta: EmailMeta) -> Optional[ExtractedData]:
    # Truncate text to avoid hitting Ollama context limits (~8k tokens for mistral:7b)
    truncated_text = text[:6000] if len(text) > 6000 else text

    prompt = _build_prompt(truncated_text, email_meta)

    try:
        response = httpx.post(
            f"{settings.ollama_base_url}/api/generate",
            json={
                "model": settings.ollama_model,
                "prompt": prompt,
                "format": "json",
                "stream": False,
                "options": {
                    "temperature": 0.1,
                    "num_predict": 800,
                },
            },
            timeout=settings.ollama_timeout,
        )
        response.raise_for_status()
    except httpx.HTTPError as e:
        log.error("ollama_http_error", error=str(e))
        raise

    raw = response.json().get("response", "")
    return _parse_ollama_response(raw)


def _build_prompt(text: str, email_meta: EmailMeta) -> str:
    sender = email_meta.sender_email
    subject = email_meta.subject
    date_str = email_meta.received_at.strftime("%Y-%m-%d %A")

    return f"""You are an expert accounting assistant specialised in French invoicing. Analyse this document and respond ONLY with valid JSON.

COMPANY CONTEXT:
- Legal name: "{settings.company_name}"
- SIREN: {settings.company_siren}

CLASSIFICATION RULES:
1. PROFESSIONAL (is_business: true) if:
   - The text contains the company name or the SIREN above
   - The sender is Uber Eats / Deliveroo AND it is a weekday
   - The sender is Amazon (all orders are professional)
   - It is a web hosting, SaaS, cloud, domain name, or pro software invoice
   - The payment card is billed to the company name

2. PERSONAL (is_business: false) if:
   - Entertainment: Netflix, Spotify, Disney+, video games
   - Personal grocery shopping (supermarkets, etc.)
   - Nothing clearly links to professional activity

3. AMBIGUOUS (is_business: null) if: impossible to determine with certainty

EMAIL METADATA:
- Sender: {sender}
- Subject: {subject}
- Received: {date_str}

DOCUMENT TEXT:
---
{text}
---

Respond with this exact JSON (no text before or after):
{{
  "is_business": true,
  "classification_reason": "short explanation",
  "confidence": 0.9,
  "vendor_name": "Vendor Name",
  "vendor_siret": null,
  "vendor_vat_number": null,
  "invoice_number": "INV-2024-001",
  "invoice_date": "2024-01-15",
  "due_date": null,
  "currency": "EUR",
  "amount_ht": 100.00,
  "amount_vat": 20.00,
  "amount_ttc": 120.00,
  "vat_rate": 20.0,
  "category_guess": "web hosting",
  "notes": null
}}

If is_business is false or null, invoice fields can be null."""


def _parse_ollama_response(raw: str) -> Optional[ExtractedData]:
    try:
        # Try direct parse
        data = json.loads(raw)
    except json.JSONDecodeError:
        # Try extracting JSON block
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            log.warning("ollama_no_json", raw=raw[:200])
            return None
        try:
            data = json.loads(match.group())
        except json.JSONDecodeError:
            log.warning("ollama_invalid_json", raw=raw[:200])
            return None

    is_business = data.get("is_business")
    if is_business is True:
        classification = Classification.BUSINESS
    elif is_business is False:
        classification = Classification.PERSONAL
    else:
        classification = Classification.AMBIGUOUS

    return ExtractedData(
        classification=classification,
        classification_reason=data.get("classification_reason", ""),
        confidence=float(data.get("confidence", 0.5)),
        vendor_name=data.get("vendor_name"),
        vendor_siret=data.get("vendor_siret"),
        vendor_vat_number=data.get("vendor_vat_number"),
        invoice_number=data.get("invoice_number"),
        invoice_date=data.get("invoice_date"),
        due_date=data.get("due_date"),
        currency=data.get("currency", "EUR"),
        amount_ht=_to_float(data.get("amount_ht")),
        amount_vat=_to_float(data.get("amount_vat")),
        amount_ttc=_to_float(data.get("amount_ttc")),
        vat_rate=_to_float(data.get("vat_rate")),
        category_guess=data.get("category_guess"),
        notes=data.get("notes"),
    )


def _to_float(value) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        return None

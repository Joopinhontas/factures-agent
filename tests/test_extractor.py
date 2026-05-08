"""
Unit tests for extractor — classification rules + amount validation.
Tests the fast-path rules WITHOUT hitting Ollama.
"""

import os
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

# Set env vars before any src imports so settings picks them up
os.environ.setdefault("COMPANY_NAME", "Acme Corp")
os.environ.setdefault("COMPANY_SIREN", "123456789")
os.environ.setdefault("COMPANY_NAME_VARIANTS", "Acme Corp|ACME CORP")

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.extractor import _fast_classify, _parse_ollama_response
from src.models import Classification, EmailMeta


def _make_email(sender="billing@ovh.com", subject="Invoice OVH", day_of_week=0):
    # day_of_week: 0=Monday, 5=Saturday
    year = 2024
    # Find a date with the right weekday
    from datetime import timedelta
    base = datetime(2024, 1, 1)
    offset = (day_of_week - base.weekday()) % 7
    date = base + timedelta(days=offset)
    return EmailMeta(
        message_id="msg-001",
        sender_email=sender,
        subject=subject,
        received_at=date,
        attachment_filename="invoice.pdf",
    )


class TestFastClassify:
    def test_company_name_exact_match(self):
        email = _make_email()
        result = _fast_classify("Billed to: Acme Corp\nAmount: 10 EUR", email)
        assert result is not None
        assert result.classification == Classification.BUSINESS
        assert result.confidence >= 0.9

    def test_company_name_variant(self):
        email = _make_email()
        result = _fast_classify("ACME CORP — SIREN 123456789", email)
        assert result is not None
        assert result.classification == Classification.BUSINESS

    def test_siren_match(self):
        email = _make_email()
        result = _fast_classify("Client: John Doe\nSIREN: 123456789", email)
        assert result is not None
        assert result.classification == Classification.BUSINESS

    def test_unknown_company_not_matched(self):
        """A partial name that isn't in variants must NOT trigger classification."""
        email = _make_email(sender="someone@example.com", subject="Invoice Acme")
        result = _fast_classify("Thank you for your order, dear customer.", email)
        # Should NOT match — no configured variant in text
        assert result is None

    def test_uber_eats_weekday(self):
        email = _make_email(sender="uber.receipts@uber.com", day_of_week=1)  # Tuesday
        result = _fast_classify("Your Uber Eats receipt", email)
        assert result is not None
        assert result.classification == Classification.BUSINESS

    def test_uber_eats_weekend_excluded(self):
        email = _make_email(sender="uber.receipts@uber.com", day_of_week=5)  # Saturday
        result = _fast_classify("Your Uber Eats receipt", email)
        assert result is None  # Should fall through to Ollama

    def test_amazon_always_business(self):
        email = _make_email(sender="auto-confirm@amazon.fr")
        result = _fast_classify("Your Amazon order", email)
        assert result is not None
        assert result.classification == Classification.BUSINESS

    def test_netflix_personal(self):
        email = _make_email(sender="info@mailer.netflix.com", subject="Your Netflix invoice")
        result = _fast_classify("Netflix Standard subscription", email)
        assert result is not None
        assert result.classification == Classification.PERSONAL

    def test_unknown_returns_none(self):
        email = _make_email(sender="shop@unknown-store.com", subject="Order #1234")
        result = _fast_classify("Thank you for your purchase", email)
        assert result is None


class TestParseOllamaResponse:
    def test_valid_business_response(self):
        raw = """{
            "is_business": true,
            "classification_reason": "OVH hosting invoice",
            "confidence": 0.95,
            "vendor_name": "OVHcloud",
            "vendor_siret": "42476141900045",
            "invoice_number": "FR2024-001",
            "invoice_date": "2024-01-15",
            "due_date": null,
            "currency": "EUR",
            "amount_ht": 3.99,
            "amount_vat": 0.80,
            "amount_ttc": 4.79,
            "vat_rate": 20.0,
            "category_guess": "web hosting",
            "notes": null
        }"""
        result = _parse_ollama_response(raw)
        assert result is not None
        assert result.classification == Classification.BUSINESS
        assert result.vendor_name == "OVHcloud"
        assert result.amount_ttc == 4.79

    def test_amounts_valid_check(self):
        from src.models import ExtractedData, Classification
        data = ExtractedData(
            classification=Classification.BUSINESS,
            classification_reason="test",
            confidence=0.9,
            amount_ht=10.0,
            amount_vat=2.0,
            amount_ttc=12.0,
        )
        assert data.amounts_valid is True

    def test_amounts_invalid_check(self):
        from src.models import ExtractedData, Classification
        data = ExtractedData(
            classification=Classification.BUSINESS,
            classification_reason="test",
            confidence=0.9,
            amount_ht=10.0,
            amount_vat=2.0,
            amount_ttc=15.0,  # Wrong!
        )
        assert data.amounts_valid is False

    def test_amounts_tolerance(self):
        from src.models import ExtractedData, Classification
        data = ExtractedData(
            classification=Classification.BUSINESS,
            classification_reason="test",
            confidence=0.9,
            amount_ht=10.0,
            amount_vat=2.0,
            amount_ttc=12.01,  # Within 0.02 tolerance
        )
        assert data.amounts_valid is True

    def test_personal_response(self):
        raw = '{"is_business": false, "classification_reason": "Netflix personal", "confidence": 0.9}'
        result = _parse_ollama_response(raw)
        assert result.classification == Classification.PERSONAL

    def test_ambiguous_response(self):
        raw = '{"is_business": null, "classification_reason": "impossible to determine", "confidence": 0.4}'
        result = _parse_ollama_response(raw)
        assert result.classification == Classification.AMBIGUOUS

    def test_malformed_json_returns_none(self):
        result = _parse_ollama_response("this is not json")
        assert result is None

    def test_json_with_extra_text(self):
        raw = 'Here is my response: {"is_business": true, "classification_reason": "test", "confidence": 0.8}'
        result = _parse_ollama_response(raw)
        assert result is not None
        assert result.classification == Classification.BUSINESS

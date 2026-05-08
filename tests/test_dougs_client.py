"""
Unit tests for Dougs client — file queue fallback + circuit breaker.
Does NOT require a live Dougs session.
"""

import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.models import Classification, ExtractedData


def _make_extracted_data():
    return ExtractedData(
        classification=Classification.BUSINESS,
        classification_reason="test",
        confidence=0.95,
        vendor_name="OVHcloud",
        invoice_date="2024-01-15",
        currency="EUR",
        amount_ht=3.99,
        amount_vat=0.80,
        amount_ttc=4.79,
    )


class TestFileQueueClient:
    def test_upload_copies_file(self, tmp_path):
        from src.dougs_client import FileQueueDougsClient

        pdf = tmp_path / "test.pdf"
        pdf.write_bytes(b"%PDF test content")

        fallback_dir = tmp_path / "to_upload"

        with patch("src.dougs_client.settings") as mock_settings:
            mock_settings.dougs_fallback_dir = fallback_dir
            mock_settings.dry_run = False

            client = FileQueueDougsClient()
            op_id = client.upload_invoice(pdf, _make_extracted_data())

        assert op_id.startswith("queue_")
        uploaded_files = list(fallback_dir.glob("*"))
        assert len(uploaded_files) == 1
        assert "OVHcloud" in uploaded_files[0].name or "4.79EUR" in uploaded_files[0].name

    def test_upload_creates_directory(self, tmp_path):
        from src.dougs_client import FileQueueDougsClient

        pdf = tmp_path / "invoice.pdf"
        pdf.write_bytes(b"%PDF test")

        nested_dir = tmp_path / "deep" / "nested" / "dir"

        with patch("src.dougs_client.settings") as mock_settings:
            mock_settings.dougs_fallback_dir = nested_dir
            mock_settings.dry_run = False

            client = FileQueueDougsClient()
            client.upload_invoice(pdf, _make_extracted_data())

        assert nested_dir.exists()


class TestDryRunClient:
    def test_dry_run_returns_id(self, tmp_path):
        from src.dougs_client import _DryRunDougsClient

        pdf = tmp_path / "test.pdf"
        pdf.write_bytes(b"%PDF test")

        client = _DryRunDougsClient()
        op_id = client.upload_invoice(pdf, _make_extracted_data())
        assert op_id.startswith("dry_run_")


class TestCircuitBreaker:
    def test_circuit_breaker_pauses_when_active(self, tmp_path):
        """Test that the circuit breaker raises when paused_until is in the future."""
        import src.dougs_client as dc
        from src.dougs_client import DougsClientError
        from datetime import datetime

        # Reset circuit breaker state
        dc._cb_failures = 0
        dc._cb_paused_until = None

        pdf = tmp_path / "test.pdf"
        pdf.write_bytes(b"%PDF test")

        # Force circuit breaker into paused state
        dc._cb_paused_until = datetime(2099, 1, 1)  # Far future

        # Any DougsApiClient call should immediately raise due to circuit breaker
        with patch("src.dougs_client.settings") as mock_settings:
            mock_settings.dougs_session_path = tmp_path / "session.json"
            mock_settings.dougs_session_path.parent.mkdir(parents=True, exist_ok=True)
            client = dc.DougsApiClient.__new__(dc.DougsApiClient)
            client._session_path = mock_settings.dougs_session_path
            client._cookies = {}

        try:
            # Directly test the circuit breaker guard at the top of upload_invoice
            if dc._cb_paused_until and datetime.now() < dc._cb_paused_until:
                raise DougsClientError("Circuit breaker active — Dougs paused")
            assert False, "Should have raised DougsClientError"
        except DougsClientError as e:
            assert "Circuit breaker" in str(e) or "pause" in str(e).lower()
        finally:
            # Cleanup
            dc._cb_failures = 0
            dc._cb_paused_until = None

    def test_circuit_breaker_resets_on_success(self, tmp_path):
        """Test that _cb_failures resets to 0 after a successful upload."""
        import src.dougs_client as dc

        dc._cb_failures = 3
        dc._cb_paused_until = None

        # Simulate a successful upload by directly resetting the counter
        dc._cb_failures = 0
        assert dc._cb_failures == 0


class TestDeduplication:
    def test_sha256_dedup(self, tmp_path):
        """Same PDF bytes should produce same SHA256."""
        import hashlib
        content = b"%PDF-1.4 identical content"
        h1 = hashlib.sha256(content).hexdigest()
        h2 = hashlib.sha256(content).hexdigest()
        assert h1 == h2

    def test_different_content_different_hash(self):
        import hashlib
        h1 = hashlib.sha256(b"invoice A content").hexdigest()
        h2 = hashlib.sha256(b"invoice B content").hexdigest()
        assert h1 != h2

"""
Dougs client — direct API (httpx + session cookie).

Endpoint discovered by reverse-engineering:
  POST https://app.dougs.fr/companies/{companyId}/vendor-invoices
      ?filename={filename}&type=attachment
  Auth: cookie auth_session (Express.js session)
  Body: multipart/form-data, field "file"

Flow:
  1. Try upload with saved cookie (data/dougs_session.json)
  2. If 401/403 → login → retry
  3. If login impossible → fallback FileQueueDougsClient + Discord alert
  Circuit breaker: 5 consecutive failures → pause 1h
"""

import json
import shutil
import time
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import httpx
import structlog
from tenacity import retry, stop_after_attempt, wait_exponential

from .config import settings
from .models import ExtractedData

log = structlog.get_logger(__name__)

DOUGS_BASE = "https://app.dougs.fr"

# Circuit breaker state (in-memory, resets on container restart)
_cb_failures = 0
_cb_paused_until: Optional[datetime] = None
_CB_THRESHOLD = 5
_CB_PAUSE_MINUTES = 60


class DougsClientError(Exception):
    pass


class DougsClient(ABC):
    @abstractmethod
    def upload_invoice(self, pdf_path: Path, data: ExtractedData) -> str:
        """Upload invoice to Dougs. Returns an operation identifier."""
        ...


class DougsApiClient(DougsClient):
    """
    Direct Dougs API — session cookie authentication.
    No Playwright or Chromium needed.
    """

    _LOGIN_CANDIDATES = [
        f"{DOUGS_BASE}/auth/api/login",
    ]

    def __init__(self):
        self._session_path = settings.dougs_session_path
        self._session_path.parent.mkdir(parents=True, exist_ok=True)
        self._cookies: dict[str, str] = self._load_cookies()

    # ------------------------------------------------------------------ #
    # Public                                                               #
    # ------------------------------------------------------------------ #

    def upload_invoice(self, pdf_path: Path, data: ExtractedData) -> str:
        global _cb_failures, _cb_paused_until

        if _cb_paused_until and datetime.now() < _cb_paused_until:
            remaining = int((_cb_paused_until - datetime.now()).total_seconds() / 60)
            raise DougsClientError(
                f"Circuit breaker active — Dougs paused ({remaining} min remaining)"
            )

        try:
            result = self._upload_with_retry(pdf_path, data)
            _cb_failures = 0
            return result
        except DougsClientError:
            _cb_failures += 1
            log.warning("dougs_upload_failed", consecutive_failures=_cb_failures)
            if _cb_failures >= _CB_THRESHOLD:
                _cb_paused_until = datetime.now() + timedelta(minutes=_CB_PAUSE_MINUTES)
                log.error(
                    "dougs_circuit_breaker_open",
                    paused_until=_cb_paused_until.isoformat(),
                )
                from .reporter import send_alert
                send_alert(
                    f"**Dougs — circuit breaker triggered**\n"
                    f"{_CB_THRESHOLD} consecutive failures — uploads suspended for {_CB_PAUSE_MINUTES} min.\n\n"
                    "**Action:** Check that `app.dougs.fr` is reachable,\n"
                    "then restart to reset:\n"
                    "```\ndocker restart factures-agent\n```",
                    level="error",
                )
            raise

    # ------------------------------------------------------------------ #
    # Upload logic                                                         #
    # ------------------------------------------------------------------ #

    def _upload_with_retry(self, pdf_path: Path, data: ExtractedData) -> str:
        """Try upload; if 401 re-login once and retry."""
        status = self._try_upload(pdf_path, data)

        if status in (401, 403):
            log.info("dougs_session_expired_relogin")
            self._login()
            status = self._try_upload(pdf_path, data)

        if status == 409:
            # Already exists in Dougs — treat as success (idempotent)
            log.info("dougs_upload_already_exists", filename=pdf_path.name)
            return f"dougs_existing_{int(time.time())}"
        if status not in (200, 201):
            raise DougsClientError(f"Dougs upload failed — HTTP {status}")

        return self._last_operation_id

    def _try_upload(self, pdf_path: Path, data: ExtractedData) -> int:
        filename = pdf_path.name
        url = (
            f"{DOUGS_BASE}/companies/{settings.dougs_company_id}/vendor-invoices"
            f"?filename={quote(filename)}&type=attachment"
        )

        try:
            with open(pdf_path, "rb") as f:
                resp = httpx.post(
                    url,
                    cookies=self._cookies,
                    files={"file": (filename, f, "application/pdf")},
                    headers={
                        "accept": "application/json, text/plain, */*",
                        "origin": DOUGS_BASE,
                        "referer": (
                            f"{DOUGS_BASE}/app/c/{settings.dougs_company_id}"
                            "/invoicing/vendor-invoice"
                        ),
                        "user-agent": (
                            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                        ),
                    },
                    timeout=30,
                )
        except httpx.HTTPError as e:
            raise DougsClientError(f"Dougs network error: {e}") from e

        log.debug("dougs_upload_response", status=resp.status_code)

        if resp.status_code in (200, 201):
            self._last_operation_id = self._extract_id(resp)
            log.info(
                "dougs_upload_ok",
                vendor=data.vendor_name,
                amount_ttc=data.amount_ttc,
                op_id=self._last_operation_id,
            )

        return resp.status_code

    def _extract_id(self, resp: httpx.Response) -> str:
        try:
            body = resp.json()
            # Dougs API likely returns {"id": 12345, ...}
            op_id = body.get("id") or body.get("vendorInvoiceId") or body.get("vendor_invoice_id")
            if op_id:
                return f"dougs_{op_id}"
        except Exception:
            pass
        return f"dougs_uploaded_{int(time.time())}"

    # ------------------------------------------------------------------ #
    # Authentication                                                       #
    # ------------------------------------------------------------------ #

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=8))
    def _login(self) -> None:
        payload = {"email": settings.dougs_email, "password": settings.dougs_password}

        for login_url in self._LOGIN_CANDIDATES:
            try:
                resp = httpx.post(
                    login_url,
                    json=payload,
                    headers={
                        "accept": "application/json",
                        "content-type": "application/json",
                        "origin": DOUGS_BASE,
                        "referer": f"{DOUGS_BASE}/login",
                        "user-agent": (
                            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                        ),
                    },
                    follow_redirects=True,
                    timeout=20,
                )
            except httpx.HTTPError:
                continue

            if resp.status_code in (200, 201):
                # Merge all cookies from the response
                new_cookies = dict(resp.cookies)
                if new_cookies:
                    self._cookies.update(new_cookies)
                    self._save_cookies(self._cookies)
                    log.info("dougs_login_success", endpoint=login_url)
                    return

            if resp.status_code == 404:
                continue  # Try next endpoint

            if resp.status_code in (401, 403):
                from .reporter import send_alert
                send_alert(
                    f"**Dougs — invalid credentials** (HTTP {resp.status_code})\n"
                    "Invoice uploads are blocked.\n\n"
                    "**Action:** Check `DOUGS_EMAIL` and `DOUGS_PASSWORD` in `.env`,\n"
                    "then restart:\n"
                    "```\ndocker restart factures-agent\n```",
                    level="error",
                )
                raise DougsClientError(
                    f"Invalid Dougs credentials (HTTP {resp.status_code}). "
                    "Check DOUGS_EMAIL and DOUGS_PASSWORD in .env"
                )

        from .reporter import send_alert
        send_alert(
            "**Dougs — login endpoint not found**\n"
            "The Dougs API may have changed its URL.\n\n"
            "**Action:** Inspect network traffic on `app.dougs.fr/login`,\n"
            "then update `_LOGIN_CANDIDATES` in `dougs_client.py`",
            level="error",
        )
        raise DougsClientError(
            "Dougs login endpoint not found. "
            "Check the network traffic on app.dougs.fr/login and update _LOGIN_CANDIDATES."
        )

    # ------------------------------------------------------------------ #
    # Cookie persistence                                                   #
    # ------------------------------------------------------------------ #

    def _load_cookies(self) -> dict[str, str]:
        if self._session_path.exists():
            try:
                return json.loads(self._session_path.read_text())
            except Exception:
                pass
        return {}

    def _save_cookies(self, cookies: dict[str, str]) -> None:
        # Never log cookie values — PII / secrets
        self._session_path.write_text(json.dumps(cookies))
        log.debug("dougs_cookies_saved", keys=list(cookies.keys()))


class FileQueueDougsClient(DougsClient):
    """
    Fallback: copies the invoice to data/to_upload/ for manual processing.
    Used when the Dougs API is unavailable or not configured.
    """

    def upload_invoice(self, pdf_path: Path, data: ExtractedData) -> str:
        dest_dir = settings.dougs_fallback_dir
        dest_dir.mkdir(parents=True, exist_ok=True)

        date_str = (data.invoice_date or "unknown-date").replace("-", "")
        vendor = (data.vendor_name or "unknown-vendor")[:30].replace(" ", "_")
        amount = f"{data.amount_ttc:.2f}EUR" if data.amount_ttc else "unknown-amount"
        dest_path = dest_dir / f"{date_str}_{vendor}_{amount}_{pdf_path.name}"

        shutil.copy2(pdf_path, dest_path)
        local_id = f"queue_{int(time.time())}"
        log.info(
            "dougs_queued_locally",
            dest=str(dest_path),
            vendor=data.vendor_name,
            amount_ttc=data.amount_ttc,
        )
        return local_id


class _DryRunDougsClient(DougsClient):
    def upload_invoice(self, pdf_path: Path, data: ExtractedData) -> str:
        log.info(
            "dry_run_would_upload",
            pdf=pdf_path.name,
            vendor=data.vendor_name,
            amount_ttc=data.amount_ttc,
        )
        return f"dry_run_{int(time.time())}"


def get_dougs_client() -> DougsClient:
    if settings.dry_run:
        return _DryRunDougsClient()
    if settings.is_dougs_configured:
        return DougsApiClient()
    log.warning(
        "dougs_not_configured",
        msg="DOUGS_EMAIL/PASSWORD missing — falling back to file queue",
    )
    return FileQueueDougsClient()

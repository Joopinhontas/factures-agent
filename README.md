# factures-agent

Scans your Gmail for invoices, extracts accounting data with a local LLM, and uploads them to Dougs automatically. Runs in Docker, costs nothing per month.

---

## How it works

1. **Fetch** — scans Gmail for emails with PDF attachments (or Uber/Deliveroo receipts without PDFs)
2. **Classify** — fast rules for known vendors, then Ollama for everything else
3. **Extract** — pulls vendor name, invoice number, amounts (HT/TVA/TTC), date
4. **Upload** — sends the PDF to Dougs via their internal API
5. **Report** — posts a Discord summary after each run, alerts on errors

No cloud services, no API costs. Everything runs locally via Ollama.

---

## Classification rules

| Condition | Decision |
|-----------|----------|
| Document contains your company name or SIREN | ✅ Pro → Dougs |
| Sender is Uber Eats / Deliveroo on a weekday | ✅ Pro → Dougs |
| Sender is Amazon, AWS, GitHub, Scaleway, OVH... | ✅ Pro → Dougs |
| Sender is Netflix, Spotify, gaming platforms | ❌ Personal → ignored |
| Uncertain | ⚠️ Review queue → Discord alert |

The pro/personal vendor lists and your company info are fully configurable in `.env`.

---

## Stack

- **Python 3.12** + Docker
- **Ollama** (`mistral:7b` by default) — local LLM for extraction, zero data leaves your server
- **SQLite** — deduplication by SHA256 + full audit trail
- **APScheduler** — runs once daily at 3am (configurable)
- **Discord webhooks** — reports + alerts on separate channels

---

## Prerequisites

- Docker + Docker Compose
- Ollama running (with `mistral:7b` or similar)
- A Google Cloud project with Gmail API enabled (free)
- A Dougs account
- (Optional) Discord webhooks for notifications

---

## Setup

See [SETUP.md](SETUP.md) for the full step-by-step guide. Quick version:

```bash
# 1. Clone and configure
git clone https://github.com/yourusername/factures-agent.git
cd factures-agent
cp .env.example .env
# Edit .env with your company info, Dougs credentials, Discord webhooks

# 2. Build
docker compose build

# 3. One-time Gmail OAuth
docker compose run --rm factures-agent python -m src.auth_setup

# 4. Start
docker compose up -d

# 5. Check
curl http://localhost:8091/health
```

---

## Endpoints

- `GET /health` — status, last run stats, next scheduled run
- `GET /status` — last 5 runs from the database

---

## Discord notifications

Two separate webhooks (or use the same one):

- **Reports** — after each pipeline run: vendors, amounts, totals
- **Alerts** — immediately on error: Gmail token expired, Dougs auth failed, circuit breaker triggered, etc.

Each alert includes the exact Docker command to debug the issue.

---

## Project structure

```
factures-agent/
├── src/
│   ├── main.py           # FastAPI /health + APScheduler
│   ├── config.py         # all settings via env vars
│   ├── models.py         # Invoice, RunStats, ExtractedData dataclasses
│   ├── db.py             # SQLite: invoices + runs tables
│   ├── gmail_fetcher.py  # Gmail OAuth, PDF download, HTML fallback
│   ├── extractor.py      # pdfplumber + OCR + Ollama classification/extraction
│   ├── dougs_client.py   # Dougs API client + circuit breaker + file fallback
│   ├── pipeline.py       # main orchestration
│   ├── reporter.py       # Discord reports + alerts
│   └── auth_setup.py     # one-time Gmail OAuth flow
├── tests/
├── credentials/          # put credentials.json here (gitignored)
├── data/                 # auto-created: PDFs, DB, tokens (gitignored)
├── .env.example
├── Dockerfile
├── docker-compose.yml
└── SETUP.md
```

---

## Uber Eats / vendors without PDF attachments

Uber and Deliveroo send receipts as HTML emails without PDF attachments. The agent handles this automatically:

1. Tries to download a linked PDF from the email body
2. Falls back to extracting the HTML body text and generating a PDF from it
3. Applies a 10% VAT rate automatically (legal rate for delivered food in France)

If Uber changes their email format and the fallback fails, you get a Discord alert with the sender and subject so you can investigate.

---

## Deduplication

Every invoice is tracked by both Gmail message ID and PDF SHA256. The pipeline is fully idempotent — running it multiple times on the same emails is safe. Processed emails get a Gmail label (`factures-traitees` by default) so they're excluded from future scans.

---

## Cost

**€0/month** if you already run a homelab with Ollama.

- Ollama: free (runs on your hardware)
- Gmail API: free tier is more than enough (250 units/second quota)
- Dougs: uses your existing account, no extra cost

---

## Notes

- The `data/` folder is gitignored. It contains your Gmail token, Dougs session cookie, invoice PDFs, and the SQLite database. Back it up if you care about the audit trail.
- `DRY_RUN=true` scans and extracts but never uploads to Dougs or applies Gmail labels — useful for testing.
- The circuit breaker pauses Dougs uploads for 60 minutes after 5 consecutive failures, then alerts you on Discord.
- Token refresh is automatic. If Google revokes your token (after ~6 months of inactivity), you'll get a Discord alert with the `auth_setup` command to run.

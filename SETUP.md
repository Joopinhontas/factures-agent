# SETUP — Getting started

Estimated time: 20-30 minutes.

---

## Step 1 — Google Cloud Console (Gmail API)

### 1.1 Create a Google Cloud project

1. Go to https://console.cloud.google.com
2. Create a **new project**: `factures-agent` (or any name you like)
3. Select that project

### 1.2 Enable the Gmail API

1. Menu → **APIs & Services** → **Library**
2. Search for "Gmail API" → **Enable**

### 1.3 Create OAuth credentials

1. Menu → **APIs & Services** → **Credentials**
2. **+ Create Credentials** → **OAuth client ID**
3. If prompted, configure the **OAuth consent screen**:
   - User type: **External** (or Internal if you use Google Workspace)
   - App name: `factures-agent`
   - Support email: your email
   - Add your email under **Test users**
   - Scopes: add `gmail.readonly` and `gmail.modify`
4. Application type: **Desktop app**
5. Name: `factures-agent`
6. **Create** → download the JSON → rename it **`credentials.json`**

### 1.4 Place credentials.json

```bash
cp ~/Downloads/credentials.json ./credentials/credentials.json
chmod 600 ./credentials/credentials.json
```

---

## Step 2 — Configure .env

```bash
cp .env.example .env
nano .env   # or vim, gedit, etc.
```

Fill in at minimum:
- `COMPANY_NAME=` your company's legal name
- `COMPANY_SIREN=` your 9-digit SIREN
- `COMPANY_NAME_VARIANTS=` pipe-separated alternate spellings
- `DOUGS_EMAIL=` your Dougs account email
- `DOUGS_PASSWORD=` your Dougs account password
- `DOUGS_COMPANY_ID=` found in the Dougs URL: `app.dougs.fr/companies/{ID}/...`
- `DISCORD_WEBHOOK_URL=` (see below)

### Create a Discord webhook

1. In Discord: ⚙️ **Server Settings** → **Integrations** → **Webhooks**
2. **New Webhook** → choose a channel (e.g. `#accounting`)
3. **Copy Webhook URL**
4. Paste into `.env` → `DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...`

Optionally, add a second webhook for alerts only (`DISCORD_ALERT_WEBHOOK_URL`).

---

## Step 3 — First build

```bash
docker compose build
```

> The build installs Python dependencies and system packages (poppler, tesseract) — allow 3-5 minutes the first time.

---

## Step 4 — Gmail authentication (one-time)

The agent needs an OAuth token to access Gmail. This step is done **once**.

```bash
# Run the container interactively for auth
docker compose run --rm factures-agent python -m src.auth_setup
```

The program displays a Google URL. Open it in your browser, authorize access, then paste the code shown into the terminal.

The token is saved to `data/gmail_token.json` (persistent volume).

---

## Step 5 — Test with DRY_RUN

```bash
# In .env, set DRY_RUN=true
docker compose up -d
docker compose logs -f factures-agent
```

In dry-run mode:
- Emails scanned and PDFs downloaded ✅
- Ollama extraction performed ✅
- **Dougs upload: simulated, nothing is actually sent** ✅
- **Gmail label: not applied** ✅

Check that invoices appear in the logs. If you see Gmail auth errors, go back to step 4.

---

## Step 6 — Verify the database

```bash
docker compose exec factures-agent python3 -c "
import sqlite3
conn = sqlite3.connect('/app/data/invoices.db')
print('Invoices:', conn.execute('SELECT status, count(*) FROM invoices GROUP BY status').fetchall())
print('Runs:', conn.execute('SELECT id, started_at, uploaded_ok FROM runs ORDER BY id DESC LIMIT 5').fetchall())
"
```

---

## Step 7 — Health check

```bash
curl http://localhost:8091/health
```

You should see a JSON response with `"status": "ok"`.

---

## Step 8 — Go live

Once dry-run is validated:

```bash
# Edit .env
nano .env
# Change DRY_RUN=true → DRY_RUN=false

# Restart
docker compose up -d
docker compose logs -f factures-agent
```

---

## Useful commands

```bash
# Stream logs
docker compose logs -f factures-agent

# Trigger the pipeline manually
docker compose exec factures-agent python3 -c "from src.pipeline import run_pipeline; run_pipeline()"

# View invoices in the DB
docker compose exec factures-agent python3 -c "
import sqlite3; conn = sqlite3.connect('/app/data/invoices.db')
for r in conn.execute('SELECT vendor_name, invoice_date, amount_ttc, status FROM invoices ORDER BY received_at DESC LIMIT 20'): print(r)
"

# Force a Discord report now
docker compose exec factures-agent python3 -c "from src.reporter import send_daily_report; send_daily_report()"

# Re-auth Gmail if token expires
docker compose exec -it factures-agent python -m src.auth_setup

# Rebuild after code changes
docker compose build && docker compose up -d
```

---

## Dougs — How the upload works

The agent uses Dougs' internal API (reverse-engineered from browser traffic) to upload invoices. It authenticates with your email/password and stores the session cookie in `data/dougs_session.json`.

**If the Dougs API changes or authentication fails:**
1. Invoices are copied to `data/to_upload/` with a descriptive filename
2. You receive a Discord alert
3. Upload them manually in Dougs (a few minutes per week at most)

The circuit breaker pauses uploads automatically after 5 consecutive failures and sends you an alert with instructions.

---

## Gmail token renewal

The OAuth token refreshes automatically. In case of forced expiration (token revoked):

```bash
rm ./data/gmail_token.json
docker compose exec -it factures-agent python -m src.auth_setup
```

---

## Ollama network

By default, `docker-compose.yml` connects to a Docker network named `ollama_default`. Change the `name:` value under `ollama_network` to match your actual Ollama network:

```bash
docker network ls | grep ollama
```

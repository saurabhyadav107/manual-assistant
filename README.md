# Manual Assistant

An agentic RAG support assistant for product manuals. It searches the uploaded PDFs, opens the drawings it needs, answers with sources, and shows the matching circuit or wiring diagram.

## How an answer is made

1. Gemini plans the work and calls tools: manual search, full page, drawing, checked specifications, load calculator.
2. It submits an answer in which every claim points to a passage, specification or calculation it was shown.
3. The code rejects source ids that were never returned. A second Gemini call then compares the answer, and its drawings, with the evidence.
4. If the answer fails twice, it is withheld and sent to the **Review** page for an engineer. Electrical-risk answers also go there.

| Part | Choice |
|---|---|
| Data, users, chats, job queue | SQL Server |
| Answers | Gemini (`GEMINI_MODEL`) |
| Vectors | SQL Server, searched in memory. Set the Azure values to use Azure AI Search instead |
| Embeddings | Gemini. With no key: a local model if installed, otherwise keyword search only |

With `GEMINI_API_KEY` blank the app still runs, as plain search with diagrams.

## Run on Windows with local SQL Server

Needs Python 3.12 or newer, [Tesseract](https://github.com/UB-Mannheim/tesseract/wiki), and the Microsoft ODBC Driver for SQL Server.

```powershell
pip install -r requirements.txt
python -m app.cli init-db
python -m app.cli create-admin
```

Then keep two programs running:

```powershell
uvicorn app.main:app --port 8000
```

```powershell
python -m app.ingest
```

Open http://localhost:8000. Upload manuals on the **Manuals** page, or queue a whole folder:

```powershell
python -m app.cli import C:\path\to\manuals
```

## Settings

Everything is in `.env`; `.env.example` explains each value. After you add or change the Gemini or Azure values, restart both programs. The worker then refreshes the vectors of existing manuals by itself; until it finishes, those manuals are found by keywords only.

## Deploy on a server (Docker)

1. Point your domain at the server and open ports 80 and 443.
2. Copy `.env.example` to `.env`. Set `SECRET_KEY`, `DOMAIN`, `MSSQL_SA_PASSWORD` (12 or more characters, mixed, without `$`) and `GEMINI_API_KEY`.
3. Start it, then create the first administrator:

```powershell
docker compose up -d --build
```

```powershell
docker compose run --rm api python -m app.cli create-admin
```

Compose runs its own SQL Server Express, signed in as `sa`. For an existing SQL Server, remove the `db` service, set the `DB_*` values, and use a login that owns only this database.

With `APP_ENV=production` the session cookie is sent over HTTPS only, so sign-in works through HTTPS (or on localhost), not over plain HTTP on a network.

**Backups:** back up the SQL database and the `storage` folder (Docker: the `sql` and `storage` volumes) together. **Health:** `/healthz` is the process, `/readyz` includes the database.

## Before you go live

- **PyMuPDF licence.** It is AGPL or commercial. Buy a licence from Artifex, or replace it, before offering a closed-source service.
- **Gemini key.** Use the paid tier. Google may use free-tier content to improve its products.
- **Specifications.** Import engineer-checked values as CSV (`product,name,value,source`). OCR can misread model numbers and values.
- **Manuals that contain default passwords** (such as DCW-8504, DCS-9000, AIP-8000) are visible to every signed-in user.
- Try 50 or more real customer questions with the live model and have an engineer mark the answers.

## Tests

```powershell
pip install -r requirements-dev.txt
python -m pytest
```

Tests use the SQL Server from `.env` with a temporary database, and a stand-in for Gemini, so they cost nothing. `python -m tests.evaluate` measures search quality on the nine sample manuals.

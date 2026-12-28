# SEC-SemanticSearch

A **semantic search system** for SEC filings (8-K, 10-K, 10-Q, and their amended variants). Fetches filings from EDGAR, parses them into meaningful segments, embeds them with a local GPU-accelerated model, and retrieves the most relevant passages for any natural language query.

This is a **vector similarity search** system — not RAG. No language model generates answers; the system returns the actual filing text that best matches your query.

---

## How it works

<table>
  <tr>
    <td align="center" width="50%"><img src="assets/FlowChart1.png" alt="Ingest pipeline flow chart" width="100%"/></td>
    <td align="center" width="50%"><img src="assets/FlowChart2.png" alt="Search flow chart" width="100%"/></td>
  </tr>
</table>

Filing content is fetched from SEC EDGAR, parsed into structured sections, split into 500-token chunks at sentence boundaries, and encoded as 768-dimensional vectors by a local sentence-transformer model. Vectors are stored in ChromaDB alongside a PostgreSQL metadata registry that handles duplicate detection and filing management. At search time, the query is embedded with the same model and the most semantically similar chunks are retrieved. What is embedded is not what is displayed: each chunk is resolved back to the parent segment it came from, so a result shows the surrounding passage with the matched chunk highlighted inside it. Results are always direct excerpts from the original filings, never generated text.

---

## Features

- **Full pipeline** — Fetch, parse, chunk, embed, and store SEC filings in one command
- **GPU-accelerated embeddings** — Uses `google/embeddinggemma-300m` (768-dim) via sentence-transformers with CUDA support; BF16 quantization applied automatically on CUDA devices
- **Dual-store architecture** — ChromaDB for vector search, PostgreSQL for relational metadata
- **Parent-context resolution** — The short embedded chunk is matched, but the full parent segment is displayed with the chunk highlighted, in both the CLI and the web UI
- **Web application** — FastAPI backend + React/Next.js frontend with real-time WebSocket progress
- **Rich CLI** — Progress bars, colour-coded similarity output, formatted tables, contextual error hints
- **No query storage** — Search queries are embedded in memory, used for retrieval, then discarded; no table or file records them. The name and email address the SEC requires are stored encrypted on each user's profile; administrators see only whether they are set
- **Encryption at rest** — Through disk encryption on the server (see the [install guide](userdocs/install-guide.md))
- **Personal accounts** — Admin and user roles, one-time enrolment links, Argon2id password hashes and server-side sessions; no route but the health check and sign-in works without a session
- **Demo mode** — FIFO eviction when the filing limit is reached; temporary-data notice in the UI
- **Flexible filtering** — Search and manage by ticker, form type, or date range
- **Duplicate detection** — Checks for existing filings before any GPU work begins
- **Configuration-driven deployment** — Three deployment scenarios (local, team, public) controlled entirely via environment variables

---

## Embedding model & quantization

The system uses `google/embeddinggemma-300m`, a 768-dimensional sentence-transformer model, for all vector encoding. On CUDA devices, BF16 quantization is applied automatically at model load time — no configuration required.

BF16 was selected after measuring the trade-off between VRAM use and embedding quality. The theoretical FP32 → BF16 reduction of 50% applies to the model weights alone; measured across a full ingest run of this project, GPU memory use fell by **27.12%**, since the weights are only part of the total allocation. Embedding quality was compared over a 30-document benchmark of filing excerpts: mean cosine similarity between the FP32 and BF16 embeddings was **0.9999** (minimum 0.9997), and the top-5 rankings were identical.

---

## Requirements

- Python 3.13 (the image and CI use 3.13.18)
- NVIDIA GPU with CUDA support (recommended; CPU fallback available)
- [uv](https://docs.astral.sh/uv/) package manager
- Node.js 22 or later (web frontend only)
- PostgreSQL 18 or 19 (the CLI and the web API; Docker Compose brings its own)

---

## Installation

```bash
# Clone the repository
git clone https://github.com/ErenYanic/SEC-SemanticSearch.git
cd SEC-SemanticSearch

# Install from the lock: every dependency, direct or indirect, is pinned
# with hashes in uv.lock, the same versions CI tests and the image ships
uv sync --locked
source .venv/bin/activate
```

**For developers** (includes pytest, ruff, mypy):

```bash
uv sync --locked --extra dev
```

The project is installed in editable mode, so source changes are reflected immediately without reinstalling. The lock holds the CPU-only PyTorch wheel; `uv sync` replaces any other torch build in the environment.

### Configuration

Copy the environment template and fill in your SEC EDGAR credentials:

```bash
cp .env.example .env
```

The SEC requires a name and email in the User-Agent header of every EDGAR request.

**Required for CLI usage:**

| Variable               | Description                          |
| ---------------------- | ------------------------------------ |
| `EDGAR_IDENTITY_NAME`  | Your name (SEC EDGAR identification) |
| `EDGAR_IDENTITY_EMAIL` | Your email address                   |

> The web application does not use these: each user sets their own name and email address under their account.

**Commonly used optional variables:**

| Variable                 | Default                      | Description                                       |
| ------------------------ | ---------------------------- | ------------------------------------------------- |
| `HUGGING_FACE_TOKEN`     | —                            | HF token; the default model is gated              |
| `EMBEDDING_MODEL_NAME`   | `google/embeddinggemma-300m` | Sentence-transformer model                        |
| `EMBEDDING_DEVICE`       | `auto`                       | `cuda`, `cpu`, or `auto`                          |
| `EMBEDDING_BATCH_SIZE`   | `32`                         | Reduce for low-VRAM GPUs (e.g. `8`)               |
| `DB_CHROMA_PATH`         | `./data/chroma_db`           | ChromaDB storage path                             |
| `DB_HOST`                | `localhost`                  | PostgreSQL server (CLI and web API)               |
| `DB_PASSWORD_FILE`       | unset                        | File holding the app role's PostgreSQL password   |
| `DB_MAX_FILINGS`         | `2500`                       | Maximum filings to store                          |
| `SEARCH_TOP_K`           | `5`                          | Default number of search results                  |
| `API_KEY`                | unset                        | Shared key required on top of a session           |
| `API_ADMIN_KEY`          | unset                        | Admin key for destructive operations              |
| `LOG_REDACT_QUERIES`     | `false`                      | Hash search queries and tickers in logs           |
| `API_DEMO_MODE`          | `false`                      | FIFO eviction + temporary-data notice             |

See [`.env.example`](.env.example) for the full variable list with descriptions.

**Sizing `DB_MAX_FILINGS`:** each filing (about 270 chunks) takes about
3.2 MB on disk — 2.9 MB in ChromaDB (0.9 MB HNSW index, the rest chunk
text, metadata and ChromaDB's built-in full-text index) and 0.3 MB in the
registry (measured on the former SQLite registry) — and the loaded index
about 1 MB of RAM. The default
2,500 filings therefore need about 8 GB of disk and 2.5 GB of RAM on top of
the embedding model. To measure your own store (with the API stopped):
`python scripts/measure_store.py`.

---

## CLI

The `sec-search` command (or `python -m sec_semantic_search`) covers ingestion, search, and database management. It keeps the filing registry in PostgreSQL, so it needs the same database and `DB_*` settings as the web API (see [Running in development](#running-in-development), step 1); in Docker Compose, run it in the `api` container (`docker compose exec api sec-search ...`).

### Ingesting filings

```bash
# Latest 10-K and 10-Q for Apple
sec-search ingest add AAPL

# Only 10-Q filings
sec-search ingest add AAPL --form 10-Q

# 3 newest filings across all form types
sec-search ingest add AAPL --total 3

# 2 most recent 10-K filings
sec-search ingest add AAPL --number 2 --form 10-K

# Filings from a specific year
sec-search ingest add AAPL --year 2023

# Filings within a date range
sec-search ingest add AAPL --start-date 2022-01-01 --end-date 2023-12-31

# Multiple companies
sec-search ingest batch AAPL MSFT GOOGL

# Multiple companies, 3 newest each across forms
sec-search ingest batch AAPL MSFT --total 3
```

### Searching

```bash
# Basic semantic search
sec-search search "risk factors related to supply chain"

# Limit results and filter by ticker
sec-search search "revenue recognition" --top 10 --ticker AAPL

# Filter by form type
sec-search search "liquidity" --form 10-Q

# Multi-value filters — repeat the flag for each value
sec-search search "supply chain" --ticker AAPL --ticker MSFT
sec-search search "revenue" --form 10-K --form 10-K/A

# Restrict to a single filing by accession number
sec-search search "debt covenants" --accession 0000320193-23-000106

# Date-range filtering
sec-search search "interest rate risk" --start-date 2022-01-01 --end-date 2023-12-31
```

Results appear in a Rich table with colour-coded similarity scores: green for ≥ 40%, yellow for ≥ 25%, and dim below that.

### Managing the database

```bash
# Database overview (filing count, chunk count, tickers)
sec-search manage status

# List all ingested filings
sec-search manage list

# Filter by ticker and/or form type
sec-search manage list --ticker AAPL --form 10-K

# Remove a single filing by accession number
sec-search manage remove 0000320193-24-000123

# Bulk remove all filings for a ticker
sec-search manage remove --ticker AAPL

# Bulk remove by ticker and form type
sec-search manage remove --ticker AAPL --form 10-K

# Skip the confirmation prompt
sec-search manage remove --ticker AAPL --yes

# Delete everything
sec-search manage clear
```

### Other options

```bash
sec-search --version
sec-search --verbose ingest add AAPL
```

---

## Python API

The package is also available programmatically.

### End-to-end: ingest and search

```python
from sec_semantic_search.pipeline import FilingFetcher, PipelineOrchestrator
from sec_semantic_search.database import ChromaDBClient, MetadataRegistry
from sec_semantic_search.ingest import store_processed_filing
from sec_semantic_search.search import SearchEngine

# 1. Fetch a filing, then process it (parse → chunk → embed)
filing_id, html = FilingFetcher().fetch_latest("AAPL", "10-K")
result = PipelineOrchestrator().process_filing(filing_id, html)

print(f"Segments: {result.ingest_result.segment_count}")
print(f"Chunks:   {result.ingest_result.chunk_count}")
print(f"Time:     {result.ingest_result.duration_seconds:.1f}s")

# 2. Store in both databases: PostgreSQL first (with the parent segments
#    shown alongside each search result), then ChromaDB; the PostgreSQL row
#    is removed again if ChromaDB fails. Returns False if the filing is
#    already stored. Without a pool, the registry opens its own (as the app
#    role, from the DB_* settings); close() closes it.
registry = MetadataRegistry()
chroma = ChromaDBClient()
stored = store_processed_filing(result, registry=registry, chroma=chroma)

# 3. Search across all stored filings
engine = SearchEngine()
results = engine.search("risk factors related to supply chain")

for r in results:
    print(f"{r.similarity:.1%} — {r.ticker} {r.form_type} — {r.section_path}")
    print(r.content[:200])
    print()
```

### Search with filters

```python
from sec_semantic_search.search import SearchEngine

engine = SearchEngine()

results = engine.search(
    "revenue recognition policies",
    top_k=10,
    ticker="MSFT",
    form_type="10-K",
    min_similarity=0.25,
)
```

### Individual pipeline stages

```python
from sec_semantic_search.pipeline.fetch import FilingFetcher
from sec_semantic_search.pipeline import FilingParser, TextChunker

# Fetch without processing
fetcher = FilingFetcher()
filing_id, html = fetcher.fetch_latest("GOOGL", "10-Q")

# Parse HTML into segments
parser = FilingParser()
segments = parser.parse(filing_id, html)
print(f"Extracted {len(segments)} segments")

# Chunk segments for embedding
chunker = TextChunker()
chunks = chunker.chunk_segments(segments)
print(f"Produced {len(chunks)} chunks")
```

### Database management

```python
from sec_semantic_search.database import MetadataRegistry, ChromaDBClient

registry = MetadataRegistry()
chroma = ChromaDBClient()

# List stored filings
for record in registry.list_filings(ticker="AAPL"):
    print(f"{record.ticker} {record.form_type} — {record.filing_date}")

# Check counts
print(f"Filings: {registry.count()}")
print(f"Chunks:  {chroma.collection_count()}")

# Remove a filing from both stores
accession = "0000320193-24-000123"
deleted = chroma.delete_filing(accession)
registry.remove_filing(accession)
print(f"Removed {deleted} chunks")
```

---

## Web application

A full web interface built with FastAPI (backend) and React/Next.js 16 (frontend).

### Running in development

**1. Prepare PostgreSQL.** The API and the CLI connect to PostgreSQL at start, as a role that cannot change the schema. The filing registry (filings, their parent segments, finished ingest tasks) is in PostgreSQL; the vectors are still in ChromaDB until a later version.

```bash
# Once: create the password files and the column key in ./secrets
python3 scripts/create_secrets.py

# Start a server whose superuser has the password in
# secrets/postgres_superuser_password, with an empty database `sec_semantic`.
# Then set the DB_*_FILE variables from .env.example, create the roles (as the
# superuser) and bring the schema to this version (as the owner role); run both
# again after every update:
sec-search-db-roles
sec-search-migrate
```

The API also needs its column key: set `COLUMN_KEY_FILE=./secrets/column_master_key` (in `.env.example` too). It does not start without it.

**2. Start the API server:**

```bash
# From the project root (with virtual environment active)
sec-search-api
# or: uvicorn sec_semantic_search.api.app:app --reload --port 8000
```

**3. Start the frontend dev server:**

```bash
cd frontend
npm install
npm run dev
```

The frontend runs on `http://localhost:3000` and proxies API requests to `http://localhost:8000`.

**4. Create the first admin.** The app shows only a setup notice until then:

```bash
sec-search account create-first-admin <username> --url http://localhost:3000
```

An admin who can no longer sign in gets a new link the same way, with `sec-search account reset-password <username>`.

### Pages

- **Dashboard** — Filing count, chunk count, form-type chart, ticker table with navigation to filtered views
- **Search** — Semantic search with filters (ticker, form type, similarity threshold, top-k), expandable results with clipboard copy, collapsible filing inventory
- **Ingest** — Tag-style ticker input, form type selection, real-time WebSocket progress per filing, cancel support, active-task recovery on page load
- **Account** — Change your own password, sign out everywhere
- **Filings** — Sortable and filterable table, pagination, multi-select, individual and bulk delete, URL-based filter persistence

The interface also provides a dark/light theme, CSS-only loading skeletons, skip-to-content and keyboard navigation, ARIA attributes, and custom 404 and error boundary pages.

### API endpoints

| Method | Path                          | Auth      | Description                                          |
| ------ | ----------------------------- | --------- | ---------------------------------------------------- |
| GET    | `/api/health`                 | None      | Liveness check                                       |
| POST   | `/api/auth/sign-in`           | None      | Sign in and open a session                           |
| POST   | `/api/auth/sign-out`          | None      | End the session                                      |
| POST   | `/api/auth/sign-out-everywhere` | Session | End all of your own sessions                         |
| POST   | `/api/auth/change-password`   | Session   | Change your own password                             |
| POST   | `/api/auth/set-password`      | Link      | Set a password with a one-time link                  |
| GET    | `/api/auth/session`           | Session   | Who is signed in                                     |
| GET    | `/api/profile/edgar-identity` | Session   | Your own EDGAR name and email address                |
| POST   | `/api/profile/edgar-identity` | Session   | Set them                                             |
| DELETE | `/api/profile/edgar-identity` | Session   | Delete them                                          |
| GET    | `/api/users/`                 | Admin     | List the accounts                                    |
| POST   | `/api/users/`                 | Admin     | Invite a user                                        |
| POST   | `/api/users/{id}/link`        | Admin     | New link to set the password                         |
| POST   | `/api/users/{id}/role`        | Admin     | Promote or demote                                    |
| POST   | `/api/users/{id}/disable`     | Admin     | Disable and sign out                                 |
| POST   | `/api/users/{id}/enable`      | Admin     | Enable again                                         |
| DELETE | `/api/users/{id}`             | Admin     | Delete the account                                   |
| GET    | `/api/status/`                | API key   | Database overview                                    |
| GET    | `/api/filings/`               | API key   | List filings (with filters)                          |
| GET    | `/api/filings/{accession}`    | API key   | Get single filing                                    |
| DELETE | `/api/filings/{accession}`    | Admin     | Delete single filing                                 |
| POST   | `/api/filings/delete-by-ids`  | Admin     | Delete up to 50 selected filings by accession number |
| POST   | `/api/filings/bulk-delete`    | Admin key | Bulk delete by ticker/form filter                    |
| DELETE | `/api/filings/`               | Admin key | Clear all filings                                    |
| POST   | `/api/search/`                | API key   | Semantic search                                      |
| POST   | `/api/ingest/add`             | API key   | Start single-ticker ingestion                        |
| POST   | `/api/ingest/batch`           | API key   | Start multi-ticker ingestion                         |
| GET    | `/api/ingest/tasks`           | API key   | List all ingestion tasks                             |
| GET    | `/api/ingest/tasks/{task_id}` | API key   | Get task status and progress                         |
| DELETE | `/api/ingest/tasks/{task_id}` | API key   | Cancel running task                                  |
| GET    | `/api/resources/gpu`          | API key   | GPU/model status                                     |
| DELETE | `/api/resources/gpu`          | Admin key | Unload GPU model                                     |
| WS     | `/ws/ingest/{task_id}`        | API key   | Real-time ingestion progress                         |

Every route except the health check, sign-in, sign-out and set-password also needs a session cookie. "Admin" and "Admin key" need an administrator's session. The keys apply on top of the session, when `API_KEY` or `API_ADMIN_KEY` is set. Every error has the same JSON body: `error`, `message`, `details` and `hint`. The API serves no documentation page; its OpenAPI schema is [`frontend/openapi.json`](frontend/openapi.json).

### Production deployment

> **HTTPS is required for team and public deployments.** Without TLS, passwords, API keys, EDGAR identities, and search queries cross the network in plaintext.

**Option 1 — Reverse proxy (recommended):**

```
Client ──HTTPS──▶ nginx (TLS) ──HTTP──▶ sec-search-api (127.0.0.1:8000)
```

**Option 2 — Direct TLS via uvicorn:**

```bash
sec-search-api --ssl-certfile cert.pem --ssl-keyfile key.pem
```

**Recommended settings for public deployments:**

- Set `API_KEY` to a strong random value
- Set `API_ADMIN_KEY` separately for destructive operations. When running the web stack, set the frontend's `ADMIN_API_KEY` to the same value — Next.js route handlers read it server-side and forward it to the API as `X-Admin-Key`, so it never reaches browser code
- Put the data on an encrypted disk: encryption at rest is disk encryption ([install guide](userdocs/install-guide.md))
- Set `LOG_REDACT_QUERIES=true` to hash search queries and tickers in logs
- Set rate limits via `API_RATE_LIMIT_*` environment variables

---

## Docker

A Docker Compose stack of four services: nginx reverse proxy, FastAPI API, Next.js frontend and PostgreSQL. Two one-shot jobs run before the API starts: `db-roles` creates the database roles as the superuser, then `migrate` applies the schema migrations as the owner role, holding only that role's password; the API refuses to start on any other schema version. PostgreSQL has no published port and sits on an internal network that only the API and the two jobs join.

### Quick start

```bash
# Once, and after an update: create the missing secret files in ./secrets
python3 scripts/create_secrets.py

# Build and start all services
docker compose up --build

# Detached mode
docker compose up -d --build

# Once: create the first admin; prints a link to set the password
docker compose exec api sec-search account create-first-admin <username>

# Custom port
NGINX_PORT=8080 docker compose up --build

# Full reset (removes volumes)
docker compose down -v
```

### GPU support

The Compose stack targets GPU inference: the `api` service reserves an NVIDIA device and `EMBEDDING_DEVICE` defaults to `cuda`. GPU inference needs two things:

1. Install the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html) on the host
2. A CUDA-enabled API image. The image installs its Python dependencies only from the project's hash-pinned lock (`uv.lock`), which holds the CPU-only PyTorch wheel, so today's image cannot use the GPU. A CUDA image is planned.

To run on CPU instead, add the CPU override file. It sets `EMBEDDING_DEVICE=cpu` and removes the GPU reservation, and needs Docker Compose 2.24 or later:

```bash
docker compose -f docker-compose.yml -f docker-compose.cpu.yml up --build
```

Until a CUDA image is available, use this override: with the default `EMBEDDING_DEVICE=cuda`, every search fails. Embedding on CPU is considerably slower.

### Model weights

By default the API downloads the embedding model on first use, which requires `HUGGING_FACE_TOKEN` because `google/embeddinggemma-300m` is gated. The weights are stored in the `hf_cache` volume, so rebuilding the image or recreating the container does not download them again.

To bake the weights into the image instead, pass the token as a BuildKit secret:

```bash
DOCKER_BUILDKIT=1 docker build -f Dockerfile.api \
  --build-arg REQUIRE_BAKED_MODEL=1 \
  --secret id=hf_token,env=HUGGING_FACE_TOKEN .
```

The secret is mounted for a single build step and is not stored in the image. `REQUIRE_BAKED_MODEL=1` fails the build if the token is missing.

### TLS

1. Place certificate files in `certs/` (e.g. `fullchain.pem`, `privkey.pem`)
2. Uncomment the TLS server block in `nginx.conf`
3. Uncomment the certificate volume mount and port 443 in `docker-compose.yml`
4. Update `server_name` in `nginx.conf` to match your domain

---

## Testing

```bash
# Run all backend tests
python -m pytest

# Run with verbose output
python -m pytest -v

# Run individual suites
python -m pytest tests/unit/
python -m pytest tests/integration/
python -m pytest tests/api/
```

**Backend:** 1,397 tests.

**Frontend:** 262 tests (Vitest + React Testing Library):

```bash
cd frontend
npm test
```

---

## Project structure

```
SEC-SemanticSearch/
├── pyproject.toml                    # Package config, dependencies, CLI entry points
├── .env.example                      # Environment variable template
├── Dockerfile.api                    # API image (Python 3.13 slim)
├── Dockerfile.frontend               # Frontend image (Node.js Alpine, standalone)
├── docker-compose.yml                # The stack (nginx, frontend, api, db-roles, migrate, postgres)
├── docker-compose.cpu.yml            # override: run without a GPU
├── nginx.conf                        # Reverse proxy config (API/WS routing, admin routes, TLS template)
├── src/sec_semantic_search/
│   ├── config/                       # Pydantic settings and constants
│   ├── core/                         # Types, exceptions, logging
│   ├── pipeline/                     # Fetch, parse, chunk, embed, orchestrate
│   ├── ingest/                       # Shared ingest runner (CLI and API)
│   ├── database/                     # ChromaDB client, PostgreSQL metadata registry, pool, roles and migrations
│   ├── search/                       # SearchEngine facade
│   ├── cli/                          # Typer CLI (ingest, search, manage)
│   └── api/                          # FastAPI backend (routes, schemas, tasks, WebSocket)
├── frontend/
│   ├── src/app/                      # Next.js pages (Dashboard, Search, Ingest, Filings)
│   ├── src/components/               # Shared and page-scoped UI components
│   ├── src/hooks/                    # React Query hooks
│   └── src/lib/                      # API client, types, WebSocket client, CSP, theme
├── scripts/                          # Password files, deploy identity and tag protection, demo reset, store measurement
├── tests/
│   ├── unit/
│   ├── integration/
│   └── api/
├── notebooks/
│   └── sec_semantic_search.ipynb     # Original development notebook
└── data/                             # Runtime data (gitignored)
    └── chroma_db/                    # Vector database (the registry is in PostgreSQL)
```

---

## Technology stack

| Component         | Library                                                                           | Purpose                                     |
| ----------------- | --------------------------------------------------------------------------------- | ------------------------------------------- |
| Filing retrieval  | [edgartools](https://github.com/dgunning/edgartools)                              | SEC EDGAR API wrapper                       |
| HTML parsing      | [doc2dict](https://github.com/john-friedman/doc2dict)                             | Structured document extraction              |
| Embeddings        | [sentence-transformers](https://sbert.net/)                                       | `google/embeddinggemma-300m` (768-dim)      |
| Vector database   | [ChromaDB](https://www.trychroma.com/)                                            | Persistent local storage, cosine similarity |
| PostgreSQL driver | [psycopg 3](https://www.psycopg.org/psycopg3/)                                    | The registry's connection pool              |
| REST API          | [FastAPI](https://fastapi.tiangolo.com/)                                          | Backend API with WebSocket support          |
| Frontend          | [Next.js](https://nextjs.org/) 16 + [React](https://react.dev/) 19                | App Router, Tailwind CSS v4, React Query    |
| CLI               | [Typer](https://typer.tiangolo.com/) + [Rich](https://rich.readthedocs.io/)       | CLI with formatted output                   |
| Configuration     | [pydantic-settings](https://docs.pydantic.dev/latest/concepts/pydantic_settings/) | Environment-based config management         |

---

## Licensing & usage

**SEC-SemanticSearch** is licensed under the **Business Source License 1.1 (BSL 1.1)**. The goal is to keep the code open for developers, students, and researchers to study the semantic search architecture, chunking, and security design, while protecting it against unauthorized commercial exploitation and competing hosted offerings.

**Free & open** — personal and academic projects, non-commercial research, and temporary internal evaluation (including running the full stack locally to assess fit).

**Requires a commercial licence** — production deployment in a company's operations or data pipelines, and offering the software to third parties as a hosted service, API, or search platform.

**Future open-source conversion:** every release automatically transitions to the **Apache License 2.0** four years after its release date.

For commercial licensing enquiries, contact me directly.

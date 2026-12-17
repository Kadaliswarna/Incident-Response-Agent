# SentinelSRE — Persistent Memory Incident Response Console

An automated Site Reliability Engineering (SRE) triage console built on **Hindsight Cloud** and **Groq**. Incoming production alerts are matched against historical organizational memory before invoking LLM reasoning, cutting repetitive triage latency and preserving verified fixes across microservices.

---

## Overview

During production incidents, on-call engineers repeatedly investigate the same classes of failures—connection pool saturation, container OOM kills, missing environment variables, cascading upstream timeouts, and disk exhaustion—across different services.

SentinelSRE closes that loop:

```mermaid
flowchart TD
    A["Incoming Alert (Service, Signature, Symptoms)"] --> B["Hindsight Recall (max_tokens=1536)"]
    B --> C{"Match Score & Service"}
    C -->|"Same Service >= 0.60"| D["Fast Path: Instant Memory Resolution"]
    C -->|"Cross-Service / Partial >= 0.30"| E["Pattern Adaptation: Tailored via Groq + Retained"]
    C -->|"No Match < 0.30"| F["Slow Path: First-Principles Groq Diagnosis + Async Retain"]
```

---

## Core Features

- **Three-Tier Resolution Routing (`sre_agent/responder.py`)**
  - **Fast Path**: Extracts or synthesizes proven root causes and fixes directly from recalled Hindsight records.
  - **Cross-Service Pattern Adaptation**: Recognizes structural failure families across distinct services and adapts remediation steps to the target service architecture.
  - **Novel Diagnosis & Auto-Retention**: Diagnoses unseen failures via Groq (`openai/gpt-oss-120b` with `openai/gpt-oss-20b` fallback) and stores the outcome in Hindsight Cloud.
- **Low-Latency Pipeline**
  - Uses `reasoning_effort="low"` and `max_tokens=2048` on Groq `gpt-oss` models to prevent reasoning-token JSON truncation and retry stalls.
  - Web requests run `retain_incident()` asynchronously (`retain_async=True`) while synchronizing any in-flight writes (`wait_for_pending_retains()`) before the next recall query.
  - Multi-threaded `ThreadingHTTPServer` (`web/server.py`) with `Cache-Control: no-store` headers.
- **Memory Bank Explorer & One-Click Seeding**
  - Dedicated console tab querying `GET /api/memories` to inspect live Hindsight records, semantic/reranker scores, and tags, plus **Seed 5 Core Families** (`POST /api/seed_bank`) to populate a fresh bank concurrently.
- **Raw Log / Stack-Trace Auto-Parser**
  - Built-in **Paste Raw Log** helper in the incident submission form that extracts timestamp, service name, error signature, and symptoms from pasted logs or Kubernetes events.
- **Session Analytics & On-Call Handoff**
  - **Session Analytics** tab (`GET /api/analytics`) displaying fast-path hit rate, severity breakdown, and impacted services, plus **Copy On-Call Update** and **Export Postmortem (`.md`)** buttons.
- **Operator Fix Verification**
  - Inline feedback form (`POST /api/retain_fix`) allowing engineers to edit or confirm the applied remediation and persist it with a `verified_fix` tag.
- **Severity, MTTR Telemetry & Postmortem Export**
  - Classifies alerts (`SEV-1`, `SEV-2`, `SEV-3`), tracks average resolution latency and estimated MTTR saved, and exports downloadable Markdown postmortems (`postmortem-<ID>.md`).
- **Enterprise Web Console (`web/dashboard.html`)**
  - Light and Dark themes (persisted in browser preferences), live telemetry search and family filters, session run history tabs, and one-click copy actions.

---

## Directory Layout

```text
.
├── sre_agent/
│   ├── __init__.py
│   ├── memory_store.py       # Hindsight Cloud SDK wrapper (retain, recall, match extraction)
│   ├── reasoning_engine.py   # Groq API client with low-effort JSON mode & model fallback
│   ├── responder.py          # Core routing logic, severity classification, MTTR & memory search
│   ├── telemetry_loader.py   # Seed incident loader & curated 5-step sequence helper
│   └── cli_walkthrough.py    # Terminal walkthrough script
├── web/
│   ├── server.py             # ThreadingHTTPServer & REST API handlers
│   └── dashboard.html        # Interactive SRE web console
├── datasets/
│   └── seed_incidents.json   # 12 seed alerts covering 5 microservice failure families
├── tests/
│   ├── test_http_api.py      # End-to-end HTTP endpoint test suite
│   ├── test_learning_loop.py # Novel -> Repeat -> Cross-service learning verification
│   └── check_step1..5.py     # Incremental module verification scripts
├── ARCHITECTURE.md           # Design notes and original system specification
├── .env.example              # Required environment variable template
└── README.md
```

---

## Getting Started

### Prerequisites
- Python 3.10+
- Hindsight Cloud API key: https://ui.hindsight.vectorize.io
- Groq API key: https://console.groq.com/keys

### Installation & Configuration

1. Install Python packages:
   ```bash
   pip install hindsight-client groq python-dotenv
   ```

2. Create `.env` from `.env.example` and add your credentials:
   ```ini
   HINDSIGHT_API_KEY=hsk_your_key
   GROQ_API_KEY=gsk_your_key
   HINDSIGHT_BASE_URL=https://api.hindsight.vectorize.io
   HINDSIGHT_BANK_ID=incident-response-bank
   ```

### Running

- **Web Console** (recommended):
  ```bash
  python web/server.py
  ```
  Open http://localhost:8080 in your browser.

- **CLI Walkthrough**:
  ```bash
  python sre_agent/cli_walkthrough.py
  ```

- **Tests**:
  ```bash
  python tests/test_http_api.py
  python tests/test_learning_loop.py
  ```

---

## HTTP API Reference

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `GET` | `/` | Serves `web/dashboard.html` |
| `GET` | `/api/health` | Returns service status, active bank ID, Hindsight URL, and Groq models |
| `GET` | `/api/incidents` | Returns all seed alerts from `datasets/seed_incidents.json` |
| `GET` | `/api/demo_sequence` | Returns the 5-incident guided demonstration sequence |
| `GET` | `/api/stats` | Returns resolution counts, verified fixes, average latency, and MTTR saved |
| `GET` | `/api/analytics` | Returns resolution path mix, severity breakdown, and top impacted services |
| `GET` | `/api/memories?q=...&limit=10` | Searches the live Hindsight Cloud bank and returns scored records |
| `POST` | `/api/handle_incident` | Triages an incident via recall, adaptation, or fresh LLM reasoning |
| `POST` | `/api/seed_bank` | Concurrently seeds the 5 core failure families (`INC-0001`–`INC-0005`) into Hindsight |
| `POST` | `/api/retain_fix` | Saves an operator-verified fix directly into Hindsight memory |
| `POST` | `/api/reset` | Resets session counters and MTTR metrics |

---

## Seed Telemetry Coverage

`datasets/seed_incidents.json` ships with 12 incidents spanning five failure categories:
- **DB Connection Pool Exhaustion** (`payments-api`, `orders-api`)
- **Memory Leak / OOMKilled** (`auth-service`, `analytics-worker`)
- **Missing / Misconfigured Env Vars** (`notifications-worker`, `billing-service`)
- **Downstream Cascading Timeouts** (`api-gateway`, `order-fulfillment-api`)
- **Disk Space Exhaustion** (`audit-logger`, `legacy-sync-worker`)

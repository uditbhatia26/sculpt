# Sculpt API

**The backend behind [Sculpt](https://resumesculpt.app), an AI resume tailor that rewrites your resume for every job without inventing anything you haven't done.**

[![Tests](https://github.com/uditbhatia26/sculpt/actions/workflows/tests.yml/badge.svg)](https://github.com/uditbhatia26/sculpt/actions/workflows/tests.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-1C3C3C?logo=langchain&logoColor=white)
![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue)

[Live site](https://resumesculpt.app) · [Chrome extension](https://chromewebstore.google.com/detail/fhfaolgdobpangclgiimahkpacijljnb) · [Website repo](https://github.com/uditbhatia26/sculpt-lp) · [Extension repo](https://github.com/uditbhatia26/resume-optim-extension)

---

## What is Sculpt?

Tailoring a resume for every application takes hours, so most people send the same one everywhere. AI tools make it faster but fill the gaps with made-up claims like "improved performance by 40%", which fall apart in an interview.

Sculpt rewrites your **real** experience to match each job. You set up a profile once: your resume, projects and achievements. Then, on any job post, the Chrome extension:

1. picks up the job description,
2. scores how well your resume fits,
3. generates a version written for that role, as a typeset PDF,
4. lists every change it made.

Every fact and number in the result has to come from you.

This repository is the API that powers the website and the extension: authentication, resume parsing, scoring, the AI workflow, PDF generation, the profile pool, GitHub-based project writing ("Chisel") and billing.

---

## The AI workflow

Resume generation runs as a **LangGraph** state machine in the *evaluator–optimizer* pattern. One LLM node drafts, a chain of checkers judges the draft, and any failed check writes feedback that sends the draft back for another attempt.

```mermaid
flowchart TD
    START([START]) --> INGEST[node_ingest<br/>page budget, retry limit, baseline score]
    INGEST --> DRAFT[node_draft · LLM<br/>rewrite the resume for the job]
    DRAFT --> GUARD[node_factual_guardrails · code<br/>restore facts, catch invented numbers]
    GUARD --> PAGE[node_page_budget · Tectonic<br/>compile the PDF, count pages]
    PAGE --> ATS[node_ats_evaluator · LLM<br/>weighted score against the job]
    ATS --> ROUTER{all checks pass?}
    ROUTER -- yes --> FINAL[node_finalize<br/>keep the best truthful attempt]
    ROUTER -- "no, retries left" --> DRAFT
    ROUTER -- "no, retries used up" --> FINAL
    FINAL --> END([END])
```

| Node | Kind | What it does |
|---|---|---|
| `node_ingest` | code | Sets the page budget from the template (1 or 2 pages), the retry limit and the baseline score to beat. |
| `node_draft` | LLM | Rewrites the resume for the job, using template guidance and the user's profile pool. Retries start from the best draft so far, with the previous attempt's critique. |
| `node_factual_guardrails` | code, 0 tokens | Restores education and contact details verbatim. Extracts every figure from the draft and fails it if any number isn't in the original resume or profile. |
| `node_page_budget` | Tectonic | Renders the Jinja2 LaTeX template, compiles the PDF in memory and checks the page count. |
| `node_ats_evaluator` | LLM, structured output | Scores the draft: keywords 40%, skills 30%, experience 20%, formatting 10%. Flags a drop below the baseline. |
| `node_finalize` | code | Keeps the best attempt, ranked by: no invented figures, then fits the page budget, then highest score. Reports keywords added and anything to double-check. |

Each attempt makes two LLM calls (one draft, one score). By default a run makes at most three attempts (`OPTIMIZE_MAX_RETRIES`). The source is in [`models/workflow.py`](models/workflow.py).

---

## Features

- **Resume parsing:** PDF and DOCX uploads, converted by an LLM into structured YAML.
- **Job description parsing:** structured output (title, skills, description), cached in Postgres by SHA-256 hash so the same job is never parsed twice.
- **Detailed ATS scoring:** matched and missing keywords and skills, experience alignment, formatting, strengths and improvements.
- **Tailored resumes with a change log:** skills added, bullets rewritten per company, projects brought in, summary changes, and an on-demand "explain changes".
- **LaTeX PDFs:** three templates (`jakes_resume`, `classic_ivy`, `compact_onepage`) compiled with Tectonic, with the `.tex` source available too.
- **Profile pool:** approved projects and achievements the optimizer may draw on when they fit a job.
- **Chisel:** reads a GitHub repository the user contributed to (README, file tree, key source files) and writes resume bullets from it.
- **Any LLM provider:** OpenAI, Anthropic, Google Gemini, Groq and OpenRouter, with bring-your-own-key for entitled users.
- **Accounts:** email and password, Google sign-in, GitHub OAuth, email verification and password reset.
- **Plans and billing:** weekly quotas (Free 5, Pro 30) reserved atomically and refunded on failure, plus Razorpay subscriptions with signed webhooks.
- **Production hardening:**
  - rate limits and one-at-a-time locks shared across workers through Postgres
  - a cap on concurrent LaTeX compiles
  - strict CORS
  - encrypted GitHub tokens

---

## Tech stack

| Area | Technology |
|---|---|
| API | FastAPI, Pydantic |
| AI | LangChain, LangGraph, structured output across 5 LLM providers |
| Database | PostgreSQL (Neon), SQLAlchemy, Alembic migrations |
| Documents | Jinja2 + Tectonic (LaTeX), PyPDF2, python-docx |
| Auth | JWT (python-jose), bcrypt, Google and GitHub OAuth |
| Payments | Razorpay subscriptions and webhooks |
| Email | Resend (HTTPS), SMTP fallback |
| Deployment | Docker on Render |

---

## Project structure

```
├── main.py                 # FastAPI app: auth, resumes, scoring, optimization, PDFs, admin
├── profile_routes.py       # Profile pool, onboarding, GitHub connection, Chisel
├── billing_routes.py       # Razorpay subscriptions and webhooks
├── models/
│   ├── workflow.py         # The LangGraph optimization workflow
│   ├── chains.py           # LLM chains: parsing, scoring, drafting, explaining
│   ├── profile_chains.py   # Chisel and achievement chains
│   ├── llm_factory.py      # One interface over 5 LLM providers
│   └── database_models.py  # SQLAlchemy models
├── config/
│   ├── prompts.py          # Prompt templates
│   ├── figure_check.py     # Deterministic invented-number detection
│   ├── latex_generator.py  # Jinja2 rendering and Tectonic compilation
│   ├── coordination.py     # Shared rate limits and locks in Postgres
│   └── ...                 # Auth, email, GitHub client, rate limiting
├── templates/latex/        # Resume templates
├── migrations/             # Alembic migrations
├── tests/                  # Unit and API tests (no database needed)
└── Dockerfile
```

---

## API overview

| Area | Endpoints |
|---|---|
| Auth | `POST /auth/signup` · `POST /auth/login` · `POST /auth/google` · `GET /auth/me` · `POST /auth/refresh` · `GET /auth/verify-email` · `POST /auth/forgot-password` · `DELETE /auth/me` |
| Resume and jobs | `POST /upload-resume` · `GET /my-resume` · `POST /parse-jd` · `POST /calculate-ats-detailed` |
| Optimization | `POST /optimize-resume` · `POST /explain-changes` · `GET /my-optimizations` · `GET /my-optimizations/{id}/pdf` · `POST /generate-pdf` |
| Profile and Chisel | `GET /profile` · `POST /profile/projects` · `POST /profile/achievements` · `POST /profile/refine` · `GET /github/repos` · `POST /chisel/projects` · `POST /chisel/projects/{id}/revise` |
| Billing | `GET /billing/plan` · `POST /billing/subscribe` · `POST /billing/verify` · `POST /billing/cancel` · `POST /billing/webhook` |
| Admin | `GET /admin/users` · `PATCH /admin/users/{id}/plan` · `PATCH /admin/users/{id}/byok` |

Interactive docs are served at `/docs` when the API is running.

---

## Getting started

**Requirements:** Python 3.12, a PostgreSQL database, and an API key for at least one LLM provider. For PDFs, put the [Tectonic](https://tectonic-typesetting.github.io/) binary in `bin/`. Without it, PDFs fall back to ReportLab.

```bash
git clone https://github.com/uditbhatia26/sculpt.git
cd sculpt
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env        # then fill in the values below
python init_db.py           # apply database migrations
uvicorn main:app --reload   # http://localhost:8000/docs
```

### Configuration

The essentials, all documented in [`.env.example`](.env.example):

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string |
| `JWT_SECRET_KEY` | Signs session tokens (also derives the key that encrypts GitHub tokens) |
| `OPENAI_API_KEY` or `GROQ_API_KEY` | The server's default LLM |
| `APP_BASE_URL`, `DASHBOARD_URL` | The API's and the website's public addresses |
| `RESEND_API_KEY`, `MAIL_FROM` | Verification and password-reset emails |
| `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET` | GitHub OAuth, needed for Chisel |
| `RAZORPAY_*` | Payments (leave empty to keep billing switched off) |

### Docker

```bash
docker build -t sculpt-api .
docker run --env-file .env -p 8000:8000 sculpt-api
```

The image installs a pinned, checksum-verified Tectonic, pre-compiles the templates, runs as a non-root user, and applies pending migrations on start.

---

## Tests

The test suite runs without a database or an LLM: both are mocked, and rate limits and locks stay in memory.

```bash
DATABASE_URL=postgresql://user:pass@localhost/test JWT_SECRET_KEY=test COORDINATION_STORE=memory \
  python -m pytest tests -q
```

The tests cover the API endpoints, the workflow's guardrails and routing, the invented-number check, Chisel and quota counters, billing webhooks, rate limiting and email. They run on every push through GitHub Actions.

---

## License

[Apache 2.0](LICENSE)

from contextlib import asynccontextmanager
import asyncio
from starlette.concurrency import run_in_threadpool
from fastapi import FastAPI, HTTPException, File, UploadFile, Depends, Form, Request, Header
from fastapi.responses import StreamingResponse, Response, HTMLResponse
from typing import Optional, List, Dict, Any
from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from schema.schema import (
    UserLogin, UserSignup, CalculateATS, AuthResponse,
    DetailedATS, OptimizeResumeRequest, GeneratePDFRequest,
    ValidateKeyRequest, AIProviderConfig,
    ExplainChangesRequest, ChangeExplanationResponse,
    AdminUserItem, AdminUserListResponse,
    UpdateUserBYOKRequest, UpdateUserPlanRequest,
    ForgotPasswordRequest, ResetPasswordRequest, GoogleAuthRequest,
)
from dotenv import load_dotenv
from config.database import get_db, test_connection
from config.auth import (
    get_password_hash,
    create_access_token,
    authenticate_user,
    get_current_user
)
from models.database_models import User, OptimizedResume, GenerationUsage, ParsedJDCache, ATSBaseline
from config.latex_generator import (
    render_latex_template,
    generate_pdf_from_resume,
    CompilerBusy,
)
from config.latex_sanitizer import project_key, split_project_heading
from config.email import send_verification_email, send_password_reset_email
from config import branding
from config.rate_limit import rate_limit, user_rate_limit, check as rate_limit_check, client_ip
from config.coordination import acquire_lease, release_lease
from config.ai_allowance import ai_allowance
from io import BytesIO
from config.resume_functions import ats_detailed, optimize_resume_agentic, parse_jd, explain_resume_changes
from models.chains import build_res2yaml_chain
from models.llm_factory import build_llm, build_server_llm, PROVIDER_DEFAULTS, SERVER_PROVIDER_ORDER
from profile_routes import router as profile_router, onboarding_state, build_profile_addons
from billing_routes import router as billing_router, expire_if_lapsed
import yaml
from datetime import datetime, timedelta, date, timezone
import os
import hashlib
import re
import secrets
from PyPDF2 import PdfReader
import logging
import logging.handlers
import uuid

def _mask_email(email: str) -> str:
    """Mask an email address for safe logging: user@example.com → u***@example.com"""
    try:
        local, domain = email.split("@", 1)
        return f"{local[0]}***@{domain}"
    except Exception:
        return "***"

_log_formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
_rotating_handler = logging.handlers.RotatingFileHandler(
    "app.log", maxBytes=10 * 1_048_576, backupCount=5, encoding="utf-8"
)
_rotating_handler.setFormatter(_log_formatter)
_stream_handler = logging.StreamHandler()
_stream_handler.setFormatter(_log_formatter)

logging.basicConfig(level=logging.INFO, handlers=[_rotating_handler, _stream_handler])
logger = logging.getLogger("Sculpt")
load_dotenv()

@asynccontextmanager
async def lifespan(_app: FastAPI):
    if test_connection():
        logger.info("[OK] Application started with database connection")
        # Schema changes are Alembic migrations, applied with `python init_db.py`
        from init_db import check_schema
        check_schema()
    else:
        logger.error("[WARN] Application started but database connection failed")
    yield


app = FastAPI(title="ResumeSculpt API", version="2.0.0", lifespan=lifespan)
app.include_router(profile_router)  # profile pool, onboarding, GitHub connection, Chisel
app.include_router(billing_router)  # Pro subscription through Razorpay

MAX_RESUME_CHARS = 12_000
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]


def _cors_origin(request) -> str:
    """Echo the request origin if allowed. Extensions and localhost are always allowed;
    set CORS_ORIGINS (comma-separated) to add deployed dashboard origins."""
    origin = request.headers.get("origin", "")
    if not origin:
        return ""
    if origin.startswith("chrome-extension://") or origin in ALLOWED_ORIGINS:
        return origin
    if origin.startswith(("http://localhost", "http://127.0.0.1")):
        return origin
    return ""

@app.middleware("http")
async def cors_and_security_middleware(request, call_next):
    allow_origin = _cors_origin(request)
    if request.method == "OPTIONS":
        headers = {
            "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS, PATCH",
            "Access-Control-Allow-Headers": "Authorization, Content-Type, Accept",
            "Access-Control-Max-Age":        "86400",
            "Vary": "Origin",
        }
        if allow_origin:
            headers["Access-Control-Allow-Origin"] = allow_origin
        return Response(status_code=200, headers=headers)
    response = await call_next(request)
    if allow_origin:
        response.headers["Access-Control-Allow-Origin"] = allow_origin
        response.headers["Access-Control-Expose-Headers"] = "Content-Disposition"
        response.headers["Vary"] = "Origin"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"]        = "DENY"
    response.headers["X-XSS-Protection"]       = "1; mode=block"
    response.headers["Referrer-Policy"]        = "strict-origin-when-cross-origin"
    response.headers.setdefault("Content-Security-Policy", "default-src 'none'")
    return response

# ==================== PLAN LIMITS ====================
PLAN_LIMITS = {
    "free": 5,
    "pro":  30,
}

# ATS analyses ("Analyze compatibility") per week, counted separately from generations.
PLAN_ANALYSIS_LIMITS = {
    "free": 15,
    "pro":  100,
}


# ==================== HELPERS ====================

def utcnow() -> datetime:
    """Naive UTC 'now' (replacement for the deprecated utcnow())."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def extract_docx_text(data: bytes) -> str:
    """Extract paragraph and table text from a .docx file."""
    from docx import Document
    doc = Document(BytesIO(data))
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def resume_download_filename(resume_yaml: Optional[str], user: Optional["User"] = None, ext: str = "pdf") -> str:
    """'Jane_Doe_resume.pdf': the name on the resume, falling back to the account's name.
    Letters and marks (any script), digits, hyphens and apostrophes are kept; spaces become underscores."""
    name = ""
    try:
        data = yaml.safe_load(resume_yaml) if resume_yaml else None
        if isinstance(data, dict):
            name = str(data.get("name") or "").strip()
    except yaml.YAMLError:
        pass
    if not name and user is not None:
        name = (getattr(user, "full_name", None) or "").strip()
    import unicodedata
    # Keep letters, digits and combining marks (vowel signs in Devanagari and other scripts)
    keep = lambda ch: ch.isalnum() or ch in "-'" or unicodedata.category(ch).startswith("M")
    words = ["".join(ch for ch in w if keep(ch)) for w in name.split()]
    stem = "_".join(w for w in words if w)[:60]
    return f"{stem}_resume.{ext}" if stem else f"resume.{ext}"


def attachment_header(filename: str) -> str:
    """Content-Disposition that keeps non-ASCII names intact (RFC 6266 filename*),
    with an ASCII fallback for clients that only read filename=."""
    import unicodedata
    from urllib.parse import quote
    ext = filename.rsplit(".", 1)[-1]
    # "María" -> "Maria"; scripts with no Latin form drop out, leaving "resume.pdf"
    ascii_name = unicodedata.normalize("NFKD", filename).encode("ascii", "ignore").decode().lstrip("_-'") or f"resume.{ext}"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


def extract_resume_text(file_bytes: bytes, is_docx: bool) -> str:
    """Text of an uploaded resume. Raises HTTPException(400) for a file that isn't what it claims."""
    if is_docx:
        # DOCX is a zip archive: magic bytes "PK"
        if not file_bytes.startswith(b"PK"):
            raise HTTPException(status_code=400, detail="Invalid file: not a DOCX document.")
        return extract_docx_text(file_bytes)
    # PDFs always start with "%PDF"
    if not file_bytes.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="Invalid file: not a PDF.")
    reader = PdfReader(BytesIO(file_bytes))
    # Guard against malformed / adversarial PDFs with absurd page counts
    if len(reader.pages) > 50:
        raise HTTPException(status_code=400, detail="PDF has too many pages (max 50).")
    return "".join(page.extract_text() or "" for page in reader.pages)


def get_week_start(today: date = None) -> date:
    """Return the Monday of the current ISO week (UTC)."""
    d = today or datetime.now(timezone.utc).date()
    return d - timedelta(days=d.weekday())


def get_weekly_usage(user_id, db: Session) -> int:
    """Return the number of generations used this week by the user."""
    week_start = get_week_start()
    record = db.query(GenerationUsage).filter(
        GenerationUsage.user_id == user_id,
        GenerationUsage.week_start == week_start
    ).first()
    return record.count if record else 0


def get_weekly_counts(user_id, db: Session) -> tuple[int, int]:
    """(generations, analyses) used this week, in one query."""
    row = db.query(GenerationUsage.count, GenerationUsage.analysis_count).filter(
        GenerationUsage.user_id == user_id,
        GenerationUsage.week_start == get_week_start(),
    ).first()
    return (row[0] or 0, row[1] or 0) if row else (0, 0)


def get_weekly_usage_map(user_ids, db: Session) -> dict:
    """Weekly generation counts for many users in one query: {user_id: count}."""
    ids = list(user_ids)
    if not ids:
        return {}
    rows = db.query(GenerationUsage.user_id, GenerationUsage.count).filter(
        GenerationUsage.user_id.in_(ids),
        GenerationUsage.week_start == get_week_start(),
    ).all()
    return {uid: cnt for uid, cnt in rows}


def reserve_generation_slot(user: User, db: Session) -> tuple[date, int]:
    """Atomically take one generation from this week's quota and return (week_start, new_count).

    One INSERT ... ON CONFLICT DO UPDATE ... WHERE count < limit statement, so two requests
    can never both pass the check and overshoot the limit, and the first request of a week
    can't collide on the unique (user_id, week_start) row. Raises 429 when the week is full.
    The slot is committed immediately; call release_generation_slot() if the generation fails.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    week_start = get_week_start()
    limit = PLAN_LIMITS.get(user.plan, PLAN_LIMITS["free"])
    stmt = pg_insert(GenerationUsage).values(
        id=uuid.uuid4(), user_id=user.id, week_start=week_start, count=1,
    )
    stmt = stmt.on_conflict_do_update(
        constraint="uq_generation_usage_user_week",
        set_={"count": GenerationUsage.count + 1, "updated_at": func.now()},
        where=GenerationUsage.count < limit,
    ).returning(GenerationUsage.count)
    try:
        new_count = db.execute(stmt).scalar()
        db.commit()
    except Exception:
        db.rollback()
        raise
    if new_count is None:
        # The row exists and is already at the limit: nothing was updated.
        raise HTTPException(
            status_code=429,
            detail=f"Weekly generation limit reached ({limit}/{limit}). "
                   f"{'Upgrade to Pro for 30 generations/week.' if user.plan == 'free' else 'Limit resets every Monday.'}"
        )
    return week_start, new_count


def release_generation_slot(user_id, week_start: date, db: Session) -> None:
    """Give back a slot taken by reserve_generation_slot() when the generation failed.
    Best-effort: a failure here is logged, never raised over the original error."""
    try:
        db.rollback()  # discard anything the failed request left pending
        db.query(GenerationUsage).filter(
            GenerationUsage.user_id == user_id,
            GenerationUsage.week_start == week_start,
            GenerationUsage.count > 0,
        ).update({GenerationUsage.count: GenerationUsage.count - 1}, synchronize_session=False)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[QUOTA] Could not release a generation slot for {user_id}: {e}")


def reserve_analysis_slot(user: User, db: Session) -> tuple[date, int]:
    """Atomically take one ATS analysis from this week's analysis allowance; returns
    (week_start, new_count). Same single-statement pattern as reserve_generation_slot().
    Raises 429 when the week's analyses are used up."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    week_start = get_week_start()
    limit = PLAN_ANALYSIS_LIMITS.get(user.plan, PLAN_ANALYSIS_LIMITS["free"])
    stmt = pg_insert(GenerationUsage).values(
        id=uuid.uuid4(), user_id=user.id, week_start=week_start, count=0, analysis_count=1,
    )
    stmt = stmt.on_conflict_do_update(
        constraint="uq_generation_usage_user_week",
        set_={"analysis_count": GenerationUsage.analysis_count + 1, "updated_at": func.now()},
        where=GenerationUsage.analysis_count < limit,
    ).returning(GenerationUsage.analysis_count)
    try:
        new_count = db.execute(stmt).scalar()
        db.commit()
    except Exception:
        db.rollback()
        raise
    if new_count is None:
        pro_limit = PLAN_ANALYSIS_LIMITS["pro"]
        raise HTTPException(
            status_code=429,
            detail=f"Weekly analysis limit reached ({limit}/{limit}). "
                   f"{f'Upgrade to Pro for {pro_limit} analyses/week.' if user.plan == 'free' else 'Limit resets every Monday.'}"
        )
    return week_start, new_count


def release_analysis_slot(user_id, week_start: date, db: Session) -> None:
    """Give back an analysis taken by reserve_analysis_slot() when the analysis failed. Best-effort."""
    try:
        db.rollback()
        db.query(GenerationUsage).filter(
            GenerationUsage.user_id == user_id,
            GenerationUsage.week_start == week_start,
            GenerationUsage.analysis_count > 0,
        ).update({GenerationUsage.analysis_count: GenerationUsage.analysis_count - 1}, synchronize_session=False)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"[QUOTA] Could not release an analysis slot for {user_id}: {e}")


# One generation per account at a time, across every worker (a lease in the database, see
# config/coordination.py). A second click while one runs gets a 409 instead of starting (and
# paying for) a duplicate. The lease outlives the slowest generation (three drafts, three
# scorings, three compiles) and expires on its own if a worker dies holding it.
# Quota correctness doesn't depend on this: reserve_generation_slot() is atomic by itself.
GENERATION_LEASE_SECONDS = 900


@asynccontextmanager
async def single_generation(user_id):
    key = str(user_id)
    token = await run_in_threadpool(acquire_lease, "generation", key, GENERATION_LEASE_SECONDS)
    if token is None:
        raise HTTPException(
            status_code=409,
            detail="A resume is already being generated for this account. Wait for it to finish.",
        )
    try:
        yield
    finally:
        await asyncio.shield(run_in_threadpool(release_lease, "generation", key, token))


def check_generation_limit(user: User, db: Session):
    """Raise 429 if the user has hit their weekly generation limit."""
    used  = get_weekly_usage(user.id, db)
    limit = PLAN_LIMITS.get(user.plan, PLAN_LIMITS["free"])
    if used >= limit:
        raise HTTPException(
            status_code=429,
            detail=f"Weekly generation limit reached ({used}/{limit}). "
                   f"{'Upgrade to Pro for 30 generations/week.' if user.plan == 'free' else 'Limit resets every Monday.'}"
        )


def _is_usable_generation(resume_yaml, score) -> bool:
    """True if the optimizer returned a non-empty YAML mapping and a numeric score."""
    if not isinstance(resume_yaml, str) or not resume_yaml.strip():
        return False
    try:
        data = yaml.safe_load(resume_yaml)
    except yaml.YAMLError:
        return False
    if not isinstance(data, dict) or not data:
        return False
    return isinstance(score, (int, float)) and not isinstance(score, bool)


def utc_day_start(day: Optional[date] = None) -> datetime:
    """Midnight UTC at the start of `day` (today if omitted), timezone-aware, so the database
    compares it with created_at in UTC whatever the server's or session's own time zone."""
    d = day or datetime.now(timezone.utc).date()
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def get_daily_usage(user_id, db: Session) -> int:
    """Count resume generations made today (UTC calendar day)."""
    today_start = utc_day_start()
    today_end   = today_start + timedelta(days=1)
    return db.query(OptimizedResume).filter(
        OptimizedResume.user_id == user_id,
        OptimizedResume.created_at >= today_start,
        OptimizedResume.created_at <  today_end,
    ).count()


def get_monthly_usage(user_id, db: Session) -> int:
    """Count resume generations made this calendar month (UTC)."""
    month_start = utc_day_start(datetime.now(timezone.utc).date().replace(day=1))
    return db.query(OptimizedResume).filter(
        OptimizedResume.user_id == user_id,
        OptimizedResume.created_at >= month_start,
    ).count()


def compute_resume_diff(original_yaml: str, optimized_yaml: str) -> list:
    """Semantic diff between original and optimized resume YAMLs.

    Returns a list of change dicts:
        { "severity": "positive"|"info"|"critical", "label": str, "items": list[str]|None }
    """
    changes = []
    try:
        orig = yaml.safe_load(original_yaml) or {}
        opti = yaml.safe_load(optimized_yaml) or {}
        if not isinstance(orig, dict) or not isinstance(opti, dict):
            return changes

        # 1. Education guard
        orig_edu = orig.get("education")
        opti_edu = opti.get("education")
        if orig_edu == opti_edu:
            changes.append({"severity": "info", "label": "Education preserved exactly (no changes)", "items": None})
        else:
            changes.append({"severity": "critical", "label": "Education section was altered by the model", "items": None})

        # 2. Skills diff
        def flatten_skills(data: dict) -> set:
            skills = set()
            for v in data.values():
                if isinstance(v, list):
                    for item in v:
                        if isinstance(item, str):
                            skills.add(item.lower())
                elif isinstance(v, str):
                    skills.add(v.lower())
            return skills

        orig_skills_section = orig.get("technical_skills") or {}
        opti_skills_section = opti.get("technical_skills") or {}
        if isinstance(orig_skills_section, dict) and isinstance(opti_skills_section, dict):
            orig_skills = flatten_skills(orig_skills_section)
            opti_skills = flatten_skills(opti_skills_section)
            added   = sorted(opti_skills - orig_skills)
            removed = sorted(orig_skills - opti_skills)
            if added:
                changes.append({"severity": "positive", "label": f"{len(added)} skill(s) added", "items": added})
            if removed:
                changes.append({"severity": "critical", "label": f"{len(removed)} skill(s) removed", "items": removed})

        def bullets_of(entry: dict) -> list:
            raw = entry.get("achievements") or entry.get("highlights") or entry.get("bullets") or []
            return [str(b).strip() for b in raw if str(b).strip()] if isinstance(raw, list) else []

        def keyed(entries, name_field, key_fn) -> dict:
            """{comparison key: (display name, entry)}, so cosmetic edits to a name
            (case, spacing, a stack appended after " | ") still match the same entry."""
            out = {}
            for e in entries or []:
                if isinstance(e, dict):
                    shown = split_project_heading(e.get(name_field))[0] if name_field == "name" else str(e.get(name_field) or "").strip()
                    out.setdefault(key_fn(e.get(name_field)), (shown, e))
            return out

        company_key = lambda c: re.sub(r"[^a-z0-9]+", "", str(c or "").lower())

        # 3. Experience bullets
        orig_exp = keyed(orig.get("experience"), "company", company_key)
        opti_exp = keyed(opti.get("experience"), "company", company_key)
        for key, (company, orig_entry) in orig_exp.items():
            if key not in opti_exp:
                changes.append({"severity": "critical", "label": f"Experience entry removed: {company}", "items": None})
                continue
            orig_bullets = set(bullets_of(orig_entry))
            opti_bullets = set(bullets_of(opti_exp[key][1]))
            # A rewritten bullet shows up on both sides of the symmetric difference (old and
            # new text); count the larger side so additions and removals count once each.
            changed = max(len(orig_bullets - opti_bullets), len(opti_bullets - orig_bullets))
            if changed:
                changes.append({"severity": "positive", "label": f"{changed} bullet(s) enhanced at {company}", "items": None})
        for key, (company, _) in opti_exp.items():
            if key not in orig_exp:
                changes.append({"severity": "info", "label": f"New experience entry added: {company}", "items": None})

        # 4. Projects, matched by their own name: the optimizer may restyle a heading
        # ("LetsCelebrate" -> "LetsCelebrate | React, Node.js") without adding or removing anything
        orig_proj = keyed(orig.get("projects"), "name", project_key)
        opti_proj = keyed(opti.get("projects"), "name", project_key)
        added_projs   = sorted(opti_proj[k][0] for k in opti_proj.keys() - orig_proj.keys())
        removed_projs = sorted(orig_proj[k][0] for k in orig_proj.keys() - opti_proj.keys())
        rewritten     = sorted(orig_proj[k][0] for k in orig_proj.keys() & opti_proj.keys()
                               if bullets_of(orig_proj[k][1]) != bullets_of(opti_proj[k][1]))
        if added_projs:
            changes.append({"severity": "positive", "label": f"{len(added_projs)} project(s) added", "items": added_projs})
        if removed_projs:
            changes.append({"severity": "critical", "label": f"{len(removed_projs)} project(s) removed", "items": removed_projs})
        if rewritten:
            changes.append({"severity": "positive", "label": f"Bullets rewritten in {len(rewritten)} project(s)", "items": rewritten})

        # 5. Summary
        if orig.get("summary") != opti.get("summary"):
            if opti.get("summary") and not orig.get("summary"):
                changes.append({"severity": "positive", "label": "Professional summary added", "items": None})
            elif orig.get("summary") and not opti.get("summary"):
                changes.append({"severity": "critical", "label": "Professional summary removed", "items": None})
            else:
                changes.append({"severity": "info", "label": "Professional summary rewritten", "items": None})

        # 6. Top-level sections added / removed
        SKIP = {"education", "technical_skills", "experience", "projects", "summary", "name", "contact"}
        orig_sections = set(orig.keys()) - SKIP
        opti_sections = set(opti.keys()) - SKIP
        for s in sorted(opti_sections - orig_sections):
            changes.append({"severity": "info", "label": f"New section added: {s.replace('_', ' ').title()}", "items": None})
        for s in sorted(orig_sections - opti_sections):
            changes.append({"severity": "critical", "label": f"Section removed: {s.replace('_', ' ').title()}", "items": None})

    except Exception as e:
        logger.warning(f"compute_resume_diff error (non-fatal): {e}")

    return changes


def jd_hash(raw_jd: str) -> str:
    """Return a SHA-256 hex digest of the raw job description (stripped + lowercased)."""
    return hashlib.sha256(raw_jd.strip().lower().encode("utf-8")).hexdigest()


def resume_hash(resume_yaml: Optional[str]) -> str:
    """SHA-256 of the resume YAML: which version of the resume a score belongs to."""
    return hashlib.sha256((resume_yaml or "").encode("utf-8")).hexdigest()


# An analysis older than this isn't reused as a generation's "before" score: the scoring
# model or prompt may have changed since, and the "after" score is computed fresh.
BASELINE_MAX_AGE = timedelta(days=7)


def load_baseline(db: Session, user_id, jd_digest: str, resume_digest: str) -> Optional[float]:
    """The server's own score for this resume against this job, saved by Analyze, or None.
    Blocking: call via run_in_threadpool."""
    row = db.query(ATSBaseline.score, ATSBaseline.created_at).filter(
        ATSBaseline.user_id == user_id,
        ATSBaseline.jd_hash == jd_digest,
        ATSBaseline.resume_hash == resume_digest,
    ).first()
    if row is None:
        return None
    score, created_at = row
    if created_at is not None:
        created = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
        if created < datetime.now(timezone.utc) - BASELINE_MAX_AGE:
            return None
    return float(score)


def save_baseline(db: Session, user_id, jd_digest: str, resume_digest: str, score: float) -> None:
    """Remember a score the server computed (the latest analysis wins). Best-effort: a
    failure is logged, and the next generation just scores the resume again."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    stmt = pg_insert(ATSBaseline).values(
        user_id=user_id, jd_hash=jd_digest, resume_hash=resume_digest, score=float(score),
    ).on_conflict_do_update(
        index_elements=[ATSBaseline.user_id, ATSBaseline.jd_hash, ATSBaseline.resume_hash],
        set_={"score": float(score), "created_at": func.now()},
    )
    try:
        db.execute(stmt)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"[BASELINE] Could not save the ATS baseline for {user_id}: {e}")


def _parsed_from_cache_row(row: ParsedJDCache):
    from schema.schema import parsedJobDescription
    return parsedJobDescription(
        job_title=row.job_title or "",
        skills=row.skills or [],
        job_description=row.job_description,
    )


def load_cached_jd(db: Session, cache_id) -> Optional["parsedJobDescription"]:
    """The parsed JD stored under a jd_cache_id, or None. Blocking: call via run_in_threadpool."""
    row = db.query(ParsedJDCache).filter(ParsedJDCache.id == cache_id).first()
    return _parsed_from_cache_row(row) if row else None


def _jd_cache_lookup(db: Session, digest: str):
    row = db.query(ParsedJDCache).filter(ParsedJDCache.jd_hash == digest).first()
    return (_parsed_from_cache_row(row), str(row.id)) if row else None


def _jd_cache_store(db: Session, digest: str, parsed):
    """Save a parse and return (parsed, cache_id). If another request stored the same JD
    first (the unique jd_hash makes the INSERT fail), return that row instead."""
    record = ParsedJDCache(
        id=uuid.uuid4(),
        jd_hash=digest,
        job_title=parsed.job_title,
        skills=parsed.skills,
        job_description=parsed.job_description,
    )
    db.add(record)
    try:
        db.commit()
        return parsed, str(record.id)
    except IntegrityError:
        db.rollback()
        existing = _jd_cache_lookup(db, digest)
        if existing is None:
            raise HTTPException(status_code=500, detail="JD cache write conflict; please retry.")
        logger.info(f"[CACHE RACE] Resolved concurrent insert for hash {digest[:12]}...")
        return existing


# JD parses running right now, by hash. The extension pre-parses a JD when it is added and
# then scores it straight away, so two requests often ask for the same parse at once; the
# second waits for the first instead of paying for (and waiting on) a duplicate LLM call.
# Per worker on purpose: it only saves a duplicate call, and when two workers parse the same
# job at once, the unique jd_hash makes the second store return the first one's row.
_jd_parses_in_flight: dict = {}


async def get_or_parse_jd(raw_jd: str, db: Session, llm=None):
    """Return (parsedJobDescription, cache_id) for this JD, calling the LLM only on a cache miss.

    `llm` is the per-request model (BYOK or server); the server's own model is used if None.
    Database work runs on a worker thread so the event loop stays free for other requests.
    """
    digest = jd_hash(raw_jd)

    cached = await run_in_threadpool(_jd_cache_lookup, db, digest)
    if cached:
        logger.info(f"[CACHE HIT] JD parse cache hit for hash {digest[:12]}...")
        return cached

    pending = _jd_parses_in_flight.get(digest)
    if pending is not None:
        result = await asyncio.shield(pending)
        if result is not None:
            logger.info(f"[CACHE WAIT] Reused an in-flight parse for hash {digest[:12]}...")
            return result
        # the other parse failed: fall through and try ourselves

    if llm is None:
        llm = build_server_llm()
        if llm is None:
            raise HTTPException(
                status_code=500,
                detail="No AI provider configured on server for first-time job description parsing."
            )

    future = asyncio.get_running_loop().create_future()
    _jd_parses_in_flight.setdefault(digest, future)
    try:
        logger.info(f"[CACHE MISS] Parsing JD via LLM for hash {digest[:12]}...")
        parsed = await parse_jd(job_description=raw_jd, llm=llm)
        result = await run_in_threadpool(_jd_cache_store, db, digest, parsed)
        if not future.done():
            future.set_result(result)
        return result
    finally:
        if not future.done():
            future.set_result(None)  # waiters parse for themselves
        if _jd_parses_in_flight.get(digest) is future:
            del _jd_parses_in_flight[digest]


def build_auth_response(user: User, access_token: str, db: Session) -> AuthResponse:
    """Build a consistent AuthResponse including paywall fields."""
    weekly_usage, weekly_analyses = get_weekly_counts(user.id, db)
    weekly_limit  = PLAN_LIMITS.get(user.plan, PLAN_LIMITS["free"])
    daily_usage   = get_daily_usage(user.id, db)
    monthly_usage = get_monthly_usage(user.id, db)
    return AuthResponse(
        access_token=access_token,
        token_type="bearer",
        user_id=str(user.id),
        email=user.email,
        full_name=user.full_name,
        plan=user.plan,
        has_resume=bool(user.resume_yaml),
        resume_filename=user.resume_filename,
        email_verified=bool(user.email_verified),
        is_byok_allowed=bool(user.is_byok_allowed),
        is_admin=bool(user.is_admin),
        weekly_usage=weekly_usage,
        weekly_limit=weekly_limit,
        weekly_analysis_usage=weekly_analyses,
        weekly_analysis_limit=PLAN_ANALYSIS_LIMITS.get(user.plan, PLAN_ANALYSIS_LIMITS["free"]),
        daily_usage=daily_usage,
        monthly_usage=monthly_usage,
        **onboarding_state(user),
    )


# ==================== STARTUP ====================

# ==================== BASIC ENDPOINTS ====================

@app.get('/')
def home():
    return {"response": "ResumeSculpt: AI Resume Optimization Platform"}


@app.get("/health")
def health():
    has_server_key = bool(os.getenv("OPENAI_API_KEY") or os.getenv("GROQ_API_KEY"))
    return {"status": "OK", "model_loaded": has_server_key}


@app.get("/client-ip", dependencies=[Depends(rate_limit("client_ip", 30, 60))])
def client_ip_check(request: Request):
    """Which address the rate limiter sees for the caller, and the headers it came from.
    Shows callers only their own request; used to set CLIENT_IP_HEADER / TRUSTED_PROXY_HOPS."""
    from config.rate_limit import client_ip
    h = request.headers
    return {
        "rate_limited_as": client_ip(request),
        "connection_from": request.client.host if request.client else None,
        "x_forwarded_for": h.get("x-forwarded-for"),
        "x_real_ip": h.get("x-real-ip"),
        "true_client_ip": h.get("true-client-ip"),
        "cf_connecting_ip": h.get("cf-connecting-ip"),
        "forwarded": h.get("forwarded"),
        "settings": {"CLIENT_IP_HEADER": os.getenv("CLIENT_IP_HEADER") or None,
                     "TRUSTED_PROXY_HOPS": os.getenv("TRUSTED_PROXY_HOPS") or None},
    }



# ==================== UNIFIED LLM RESOLVER (PILLAR 1) ====================


def _build_llm_from_config(ai_config):
    """Helper: build per-request LLM from an AIProviderConfig, catching auth errors."""
    try:
        return build_llm(
            provider=ai_config.provider,
            api_key=ai_config.api_key,
            model=ai_config.model,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"[LLM RESOLVER] provider init failed: {e}")
        raise HTTPException(status_code=400, detail="Failed to initialise AI provider. Check the provider name, model and API key.")


def resolve_request_llm(
    user: User,
    client_config: Optional[AIProviderConfig],
    db: Session,
    enforce_quota: bool = False,
):
    """
    Resolves the LLM instance to use:
    1. If user is BYOK-entitled AND client_config is provided:
       Builds LLM with user's key. Bypasses quota check.
    2. Else (Standard user or no BYOK key provided):
       If enforce_quota is True:
           Validates generation quota with check_generation_limit(user, db).
           Raises HTTP 429 if weekly quota is exceeded.
       Builds LLM from server environment (OPENAI_API_KEY / GROQ_API_KEY).
       Raises HTTP 500 if server has no fallback key configured.
    """
    # 1. BYOK-entitled user providing custom key
    if user.is_byok_allowed and client_config and getattr(client_config, "api_key", None):
        logger.info(f"[LLM RESOLVER] Using BYOK client config ({client_config.provider}) for user {user.email}")
        return _build_llm_from_config(client_config)

    # 2. Non-entitled user attempting to provide custom key -> reject
    if not user.is_byok_allowed and client_config and getattr(client_config, "api_key", None):
        logger.warning(f"[LLM RESOLVER] Non-entitled user {user.email} attempted to provide custom API key")
        raise HTTPException(
            status_code=403,
            detail="BYOK is only available for entitled accounts."
        )

    # 3. Standard user (or entitled user using server AI) -> enforce quota if requested
    if enforce_quota:
        check_generation_limit(user, db)

    # 4. Resolve from server environment
    for provider, env in SERVER_PROVIDER_ORDER:
        key = os.getenv(env)
        if key:
            return _build_llm_from_config(AIProviderConfig(provider=provider, api_key=key, model=PROVIDER_DEFAULTS[provider]))

    logger.error(f"[LLM RESOLVER] No server fallback key configured for {user.email}")
    raise HTTPException(
        status_code=500,
        detail="Server AI is temporarily unavailable (no provider key configured). Please contact support."
    )


def llm_error_to_http(e: Exception, fallback: str) -> HTTPException:
    """Map a provider exception to a safe, actionable HTTP error (never echoes raw provider text).

    Never 401: both clients treat 401 as "your Sculpt session expired" and sign the person out
    (the extension also wipes its storage, saved key included). A key the AI provider rejects
    is a problem with what the user entered, so it is a 400."""
    msg = str(e).lower()
    if "model_not_found" in msg or "does not exist" in msg or "decommissioned" in msg:
        return HTTPException(status_code=400, detail="The selected AI model isn't available for this provider or key. Check the model name in your AI Provider settings.")
    if any(k in msg for k in ("invalid_api_key", "incorrect api key", "401", "unauthorized", "authentication")):
        return HTTPException(status_code=400, detail="The AI provider rejected the API key. Check the key in your AI provider settings.")
    if any(k in msg for k in ("rate limit", "429", "quota", "insufficient_quota", "billing")):
        return HTTPException(status_code=429, detail="The AI provider is rate-limiting or out of quota. Try again shortly.")
    return HTTPException(status_code=500, detail=fallback)


def uses_byok(user: User, client_config) -> bool:
    """True when this request runs on the user's own key (so server allowances don't apply)."""
    return bool(user.is_byok_allowed and client_config and getattr(client_config, "api_key", None))


def require_verified_email(user: User) -> None:
    if not user.email_verified:
        raise HTTPException(
            status_code=403,
            detail="Please verify your email address first. Check your inbox for the verification link."
        )


def get_current_admin(current_user: User = Depends(get_current_user)) -> User:
    """Dependency: Require is_admin == True on current user."""
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return current_user


# ==================== JD PARSING ENDPOINT ====================

@app.post('/parse-jd')
async def parse_job_description(
    request: CalculateATS,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Parse and cache a job description. Returns a jd_cache_id the client should
    pass to /calculate-ats-detailed and /optimize-resume to skip repeated LLM parsing."""
    require_verified_email(current_user)
    if not request.job_desc.strip():
        raise HTTPException(status_code=400, detail="Job description cannot be empty.")

    request_llm = resolve_request_llm(current_user, request.ai_config, db, enforce_quota=False)

    # A job someone already parsed is free; a new one counts toward today's allowance
    cached = await run_in_threadpool(_jd_cache_lookup, db, jd_hash(request.job_desc))
    if cached:
        parsed, cache_id = cached
    else:
        async with ai_allowance(current_user, "jd_parse", db, skip=uses_byok(current_user, request.ai_config)):
            parsed, cache_id = await get_or_parse_jd(request.job_desc, db, llm=request_llm)
    logger.info(f"JD parsed/cached for user {current_user.id}: cache_id={cache_id}")
    return {
        "jd_cache_id": cache_id,
        "job_title":   parsed.job_title,
        "skills":      parsed.skills,
    }


# ==================== KEY VALIDATION ENDPOINT ====================

@app.post('/validate-key')
async def validate_api_key(
    request: ValidateKeyRequest,
    current_user: User = Depends(get_current_user),
):
    """Test whether a user-supplied API key is valid by making a minimal single-token
    completion call to the chosen provider. Gated to BYOK-entitled accounts."""
    if not current_user.is_byok_allowed:
        raise HTTPException(
            status_code=403,
            detail="BYOK is only available for entitled accounts."
        )

    try:
        test_llm = build_llm(
            provider=request.provider,
            api_key=request.api_key,
            model=request.model,
        )
        # Minimal test call — ask for a single word so token usage is near-zero
        await test_llm.ainvoke("Reply with the single word OK")
        from models.llm_factory import PROVIDER_LABELS
        resolved_model = request.model or PROVIDER_DEFAULTS.get(request.provider.lower(), "")
        return {
            "valid":    True,
            "provider": PROVIDER_LABELS.get(request.provider.lower(), request.provider),
            "model":    resolved_model,
        }
    except HTTPException:
        raise
    except Exception as e:
        err_str = str(e).lower()
        if any(k in err_str for k in ("auth", "api key", "apikey", "401", "403", "invalid", "unauthorized")):
            # 400, not 401: a 401 would sign the user out of Sculpt (see llm_error_to_http)
            raise HTTPException(status_code=400, detail="Invalid API key. Please check your key and try again.")
        if any(k in err_str for k in ("quota", "rate", "429", "limit")):
            raise HTTPException(status_code=429, detail="API key is valid but your quota is exhausted.")
        logger.warning(f"[VALIDATE KEY] provider error: {e}")
        raise HTTPException(status_code=502, detail="The AI provider returned an error. Please try again.")

# ==================== AUTHENTICATION ENDPOINTS ====================

@app.post('/auth/signup', response_model=AuthResponse, dependencies=[Depends(rate_limit('signup', 5, 3600))])
def create_user(credentials: UserSignup, db: Session = Depends(get_db)):
    """Create a new user account and send a verification email."""
    logger.info(f"Signup attempt for email: {_mask_email(credentials.email)}")

    existing_user = db.query(User).filter(User.email == credentials.email).first()
    if existing_user:
        raise HTTPException(status_code=409, detail="User with this email already exists")

    # Generate a secure one-time verification token
    verification_token = secrets.token_urlsafe(32)

    new_user = User(
        id=uuid.uuid4(),
        email=credentials.email,
        password_hash=get_password_hash(credentials.password),
        full_name=credentials.full_name,
        plan="free",
        email_verified=False,
        email_verification_token=verification_token,
        email_verification_sent_at=utcnow(),
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    # Send verification email (non-blocking — failure doesn't break signup)
    try:
        send_verification_email(new_user.email, new_user.full_name, verification_token)
    except Exception as e:
        logger.warning(f"[EMAIL] Verification email failed for {_mask_email(new_user.email)}: {e}")

    access_token = create_access_token(
        data={"sub": str(new_user.id)},
        expires_delta=timedelta(hours=24)
    )
    logger.info(f"[OK] User created: {_mask_email(new_user.email)}")
    return build_auth_response(new_user, access_token, db)


@app.post('/auth/login', response_model=AuthResponse, dependencies=[Depends(rate_limit('login', 10, 60))])
def login_user(credentials: UserLogin, db: Session = Depends(get_db)):
    """Authenticate user and return JWT token."""
    logger.info(f"Login attempt for: {_mask_email(credentials.email)}")

    user = authenticate_user(db, credentials.email, credentials.password)
    if not user:
        raise HTTPException(status_code=401, detail="Incorrect email or password")

    access_token = create_access_token(
        data={"sub": str(user.id)},
        expires_delta=timedelta(hours=24)
    )
    logger.info(f"[OK] User logged in: {_mask_email(user.email)}")
    return build_auth_response(user, access_token, db)


@app.get('/auth/me')
def get_current_user_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get current authenticated user's profile including paywall status."""
    expire_if_lapsed(current_user, db)
    weekly_usage, weekly_analyses = get_weekly_counts(current_user.id, db)
    weekly_limit  = PLAN_LIMITS.get(current_user.plan, PLAN_LIMITS["free"])
    daily_usage   = get_daily_usage(current_user.id, db)
    monthly_usage = get_monthly_usage(current_user.id, db)
    return {
        "user_id":            str(current_user.id),
        "email":              current_user.email,
        "full_name":          current_user.full_name,
        "plan":               current_user.plan,
        "has_resume":         bool(current_user.resume_yaml),
        "resume_filename":    current_user.resume_filename,
        "resume_uploaded_at": current_user.resume_uploaded_at.isoformat() if current_user.resume_uploaded_at else None,
        "email_verified":     bool(current_user.email_verified),
        "is_byok_allowed":    bool(current_user.is_byok_allowed),
        "is_admin":           bool(current_user.is_admin),
        "weekly_usage":       weekly_usage,
        "weekly_limit":       weekly_limit,
        "weekly_analysis_usage": weekly_analyses,
        "weekly_analysis_limit": PLAN_ANALYSIS_LIMITS.get(current_user.plan, PLAN_ANALYSIS_LIMITS["free"]),
        "daily_usage":        daily_usage,
        "monthly_usage":      monthly_usage,
        "created_at":         current_user.created_at.isoformat() if current_user.created_at else None,
        "subscription_status": current_user.subscription_status,
        "pro_until":          current_user.pro_until.isoformat() if current_user.pro_until else None,
        **onboarding_state(current_user),
    }


@app.delete('/auth/me')
def delete_account(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Permanently delete the authenticated user's account and all associated data.

    Deletes:
    - The user record itself
    - All OptimizedResume rows (via CASCADE)
    - All GenerationUsage rows (via CASCADE)

    This action is irreversible (GDPR right to erasure).
    """
    masked = _mask_email(current_user.email)
    logger.info(f"[DELETE ACCOUNT] Request for {masked}")

    db.delete(current_user)
    db.commit()

    logger.info(f"[DELETE ACCOUNT] Account permanently deleted: {masked}")
    return {"message": "Your account and all associated data have been permanently deleted."}


@app.post('/auth/refresh', response_model=AuthResponse)
def refresh_token(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Issue a fresh JWT for an authenticated user.
    The existing token must still be valid (not expired).
    Call proactively when < 24h remain to keep sessions alive.
    """
    new_token = create_access_token(data={"sub": str(current_user.id)})
    logger.info(f"[REFRESH] Token refreshed for {_mask_email(current_user.email)}")
    return build_auth_response(current_user, new_token, db)


# OAuth client IDs whose Google tokens may sign in to Sculpt: the Chrome extension's client
# (manifest.json oauth2.client_id) plus the dashboard's web client. Override with
# GOOGLE_CLIENT_IDS (comma-separated). Client IDs are public, not secrets.
DEFAULT_GOOGLE_CLIENT_IDS = "551941315184-9mf9khph2hkv1v7k89m0ngidh83nh2v7.apps.googleusercontent.com"


def allowed_google_client_ids() -> set:
    raw = os.getenv("GOOGLE_CLIENT_IDS") or DEFAULT_GOOGLE_CLIENT_IDS
    return {c.strip() for c in raw.split(",") if c.strip()}


@app.post('/auth/google', response_model=AuthResponse, dependencies=[Depends(rate_limit('google', 20, 60))])
async def google_auth(payload: GoogleAuthRequest, db: Session = Depends(get_db)):
    """
    Exchange a Google OAuth access token for a Sculpt session JWT.
    Used by the extension (chrome.identity.getAuthToken) and the dashboard (Google Identity
    Services token client). The token must have been issued to one of OUR client IDs:
    without that check, any app the user once signed in to with Google could replay its
    token here and log in as them.
    """
    import httpx

    google_access_token = payload.access_token

    # ── Step 1: Verify the token was issued to Sculpt, then read the profile ──
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            info_res = await client.get(
                "https://oauth2.googleapis.com/tokeninfo",
                params={"access_token": google_access_token},
            )
            if info_res.status_code != 200:
                logger.warning(f"[GOOGLE] tokeninfo rejected the token: {info_res.status_code}")
                raise HTTPException(status_code=401, detail="Invalid or expired Google access token.")
            info = info_res.json()
            audience = info.get("aud") or info.get("azp")
            if audience not in allowed_google_client_ids():
                logger.warning(f"[GOOGLE] Token issued to an unknown client: {audience}")
                raise HTTPException(status_code=401, detail="This Google token was not issued for Sculpt.")

            profile_res = await client.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {google_access_token}"},
            )
    except httpx.HTTPError as e:
        logger.error(f"[GOOGLE] Could not reach Google: {e}")
        raise HTTPException(status_code=503, detail="Could not reach Google. Please try again.")

    if profile_res.status_code != 200:
        logger.error(f"[GOOGLE] userinfo failed: {profile_res.status_code}")
        raise HTTPException(status_code=401, detail="Invalid or expired Google access token.")

    profile         = profile_res.json()
    google_email    = (profile.get("email") or "").strip().lower()
    google_name     = profile.get("name")
    google_verified = bool(profile.get("verified_email", False))

    if not google_email:
        raise HTTPException(status_code=400, detail="Could not retrieve email from Google.")
    if google_email != (info.get("email") or "").strip().lower():
        raise HTTPException(status_code=401, detail="Google token and profile do not match.")
    if not google_verified:
        # Never link (or create) an account from an email Google itself hasn't verified
        raise HTTPException(status_code=403, detail="Your Google email address isn't verified with Google.")

    # ── Steps 2 and 3 are blocking database work: run them on a worker thread ──
    return await run_in_threadpool(_google_sign_in, db, google_email, google_name, google_verified)


def _google_sign_in(db: Session, google_email: str, google_name: Optional[str], google_verified: bool) -> AuthResponse:
    # ── Step 2: Find or create user ─────────────────────────────────────────
    user = db.query(User).filter(func.lower(User.email) == google_email).first()

    if not user:
        # New user — set a random unusable password (OAuth users sign in via Google)
        user = User(
            id=uuid.uuid4(),
            email=google_email,
            password_hash=get_password_hash(secrets.token_hex(32)),
            full_name=google_name,
            plan="free",
            email_verified=google_verified,  # Google already verified their email
            email_verification_token=None,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        logger.info(f"[GOOGLE] New user created via OAuth: {google_email}")
    else:
        # Existing user — sync verified status from Google if not already set
        if google_verified and not user.email_verified:
            user.email_verified = True
            db.commit()
        logger.info(f"[GOOGLE] Existing user signed in via OAuth: {google_email}")

    # ── Step 3: Issue our own JWT ────────────────────────────────────────────
    jwt_token = create_access_token(
        data={"sub": str(user.id)},
        expires_delta=timedelta(hours=24)
    )
    return build_auth_response(user, jwt_token, db)


@app.get('/auth/verify-email')
def verify_email(token: str = "", db: Session = Depends(get_db)):
    """
    Verify a user's email address using the one-time token sent on signup (valid 24 hours).
    Opened from the email in a browser, so every outcome is a page, never JSON.
    """
    def page(status: int, **kw):
        return HTMLResponse(branding.message_page(**kw), status_code=status,
                            headers={"Content-Security-Policy": branding.page_csp()})

    def invalid():
        return page(400, icon=branding.ICON_ALERT, warn=True, kicker="Link not valid",
                    heading="This link doesn't work",
                    text="It may have been used already, or only part of it was copied. Sign in to Sculpt "
                         "and ask for a new verification email from the banner at the top.")

    user = db.query(User).filter(User.email_verification_token == token).first() if token else None
    if not user:
        return invalid()

    if user.email_verification_sent_at:
        age = utcnow() - user.email_verification_sent_at.replace(tzinfo=None)
        if age.total_seconds() > 86_400:  # 24 hours
            return page(400, icon=branding.ICON_ALERT, warn=True, kicker="Link expired",
                        heading="This link has expired",
                        text="Verification links last 24 hours. Sign in to Sculpt and ask for a new one "
                             "from the banner at the top.")

    if not user.email_verified:
        user.email_verified = True
        user.email_verification_token = None  # one use only
        db.commit()
        logger.info(f"[OK] Email verified for user {user.id}")

    return page(200, icon=branding.ICON_CHECK, kicker="Email verified",
                heading="You're all set",
                text="Your email is confirmed and your Sculpt account is fully active. Head back to Sculpt "
                     "to upload your resume and start tailoring it.",
                note="Sculpt for Chrome is where you tailor your resume on the job post itself. It picks up "
                     "your account as soon as you're signed in on the website.",
                secondary=("Add Sculpt to Chrome", branding.extension_url()))


@app.post('/auth/resend-verification')
def resend_verification(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Resend the verification email. Rate-limited to once every 60 seconds."""
    if current_user.email_verified:
        raise HTTPException(status_code=400, detail="Your email is already verified.")

    # Throttle: don't resend if last email was sent less than 60 seconds ago
    if current_user.email_verification_sent_at:
        age = utcnow() - current_user.email_verification_sent_at.replace(tzinfo=None)
        if age.total_seconds() < 60:
            wait = int(60 - age.total_seconds())
            raise HTTPException(
                status_code=429,
                detail=f"Please wait {wait} seconds before requesting another email."
            )

    token = secrets.token_urlsafe(32)
    current_user.email_verification_token   = token
    current_user.email_verification_sent_at = utcnow()
    db.commit()

    # send_verification_email reports failure by returning False (it never raises)
    try:
        sent = send_verification_email(current_user.email, current_user.full_name, token)
    except Exception as e:
        logger.error(f"[EMAIL] Resend failed for user {current_user.id}: {e}")
        sent = False
    if not sent:
        raise HTTPException(status_code=502, detail="We couldn't send the verification email just now. Please try again in a few minutes.")

    return {"message": "Verification email sent. Please check your inbox."}


# ==================== PASSWORD RESET ====================

PASSWORD_RESET_TTL_MINUTES = 30

RESET_FORM = f"""
<div class="badge">{branding.ICON_KEY}</div>
<p class="kicker">Password reset</p>
<h1>Choose a new password</h1>
<p>Use at least 6 characters. You'll sign in with it on the website and the extension.</p>
<form id="reset" data-token="__TOKEN__" novalidate>
  <label for="p1">New password</label>
  <input id="p1" type="password" autocomplete="new-password" minlength="6" maxlength="128" required>
  <label for="p2">Confirm new password</label>
  <input id="p2" type="password" autocomplete="new-password" minlength="6" maxlength="128" required>
  <button class="btn" id="go" type="submit">Set new password &rarr;</button>
  <p class="msg" id="msg" role="status" aria-live="polite"></p>
</form>
<div id="done" hidden>
  <p class="msg">Your password has been changed.</p>
  <a class="btn" href="{branding.esc(branding.site_url())}">Sign in to Sculpt &rarr;</a>
</div>
"""

# Reads the token from the form's data attribute (never pasted into script text)
RESET_SCRIPT = """
var f=document.getElementById('reset'),m=document.getElementById('msg'),go=document.getElementById('go');
function say(t,err){m.textContent=t;m.className=err?'msg msg--err':'msg';}
f.addEventListener('submit',async function(e){
  e.preventDefault();
  var a=document.getElementById('p1').value,b=document.getElementById('p2').value;
  if(a.length<6){say('Use at least 6 characters.',true);return;}
  if(a!==b){say("The two passwords don't match.",true);return;}
  go.disabled=true;say('Saving…');
  try{
    var r=await fetch('/auth/reset-password',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({token:f.dataset.token,new_password:a})});
    var d=await r.json().catch(function(){return{};});
    if(r.ok){f.hidden=true;document.getElementById('done').hidden=false;document.querySelector('h1').textContent='Password updated';}
    else{say(typeof d.detail==='string'?d.detail:'This reset link is invalid or has expired. Ask for a new one from the sign-in page.',true);go.disabled=false;}
  }catch(err){say('Network error. Check your connection and try again.',true);go.disabled=false;}
});
"""


def _hash_reset_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@app.post('/auth/forgot-password', dependencies=[Depends(rate_limit('forgot', 5, 3600))])
def forgot_password(body: ForgotPasswordRequest, db: Session = Depends(get_db)):
    """Email a password-reset link. Always returns the same message so account existence isn't leaked."""
    generic = {"message": "If an account exists for that email, a reset link has been sent."}
    user = db.query(User).filter(User.email == body.email).first()
    if not user:
        return generic

    token = secrets.token_urlsafe(32)
    user.password_reset_token_hash = _hash_reset_token(token)
    user.password_reset_expires_at = utcnow() + timedelta(minutes=PASSWORD_RESET_TTL_MINUTES)
    db.commit()

    try:
        send_password_reset_email(user.email, user.full_name, token)
    except Exception as e:
        logger.warning(f"[EMAIL] Password reset email failed for {_mask_email(user.email)}: {e}")
    return generic


@app.get('/auth/reset-password')
def reset_password_page(token: str = ""):
    """The form opened from the reset email, in Sculpt's style."""
    safe_token = re.sub(r"[^A-Za-z0-9_\-]", "", token)[:200]
    nonce = secrets.token_urlsafe(16)
    return HTMLResponse(
        branding.page_html(title="Reset your password", body=RESET_FORM.replace("__TOKEN__", safe_token),
                           script=RESET_SCRIPT, nonce=nonce),
        headers={"Content-Security-Policy": branding.page_csp(nonce)},
    )


@app.post('/auth/reset-password', dependencies=[Depends(rate_limit('reset', 10, 3600))])
def reset_password(body: ResetPasswordRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(
        User.password_reset_token_hash == _hash_reset_token(body.token)
    ).first()
    if (
        not user
        or not user.password_reset_expires_at
        or user.password_reset_expires_at.replace(tzinfo=None) < utcnow()
    ):
        raise HTTPException(status_code=400, detail="This reset link is invalid or has expired.")

    user.password_hash = get_password_hash(body.new_password)
    user.password_reset_token_hash = None
    user.password_reset_expires_at = None
    db.commit()
    logger.info(f"[OK] Password reset for {_mask_email(user.email)}")
    return {"message": "Password updated. You can now log in."}


# ==================== RESUME MANAGEMENT ENDPOINTS ====================

@app.post('/upload-resume')
async def upload_resume(
    file:        UploadFile    = File(..., description="Resume PDF or DOCX file"),
    ai_provider: Optional[str] = Form(None, description="BYOK provider name (openai | anthropic | google | groq | openrouter)"),
    ai_api_key:  Optional[str] = Form(None, description="User's API key for the chosen provider"),
    ai_model:    Optional[str] = Form(None, description="Optional model override"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Upload and parse user's resume.

    Multipart form: file (PDF or DOCX) + optional ai_provider, ai_api_key, ai_model (text fields).
    Replaces any previously uploaded resume.
    """
    logger.info(f"Resume upload for user: {current_user.email}")

    # Block unverified users from using LLM-backed features
    if not current_user.email_verified:
        raise HTTPException(
            status_code=403,
            detail="Please verify your email address before uploading a resume. Check your inbox for the verification link."
        )

    DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    filename_lc = (file.filename or "").lower()
    is_docx = file.content_type == DOCX_MIME or filename_lc.endswith(".docx")
    is_pdf  = file.content_type == "application/pdf"
    if not (is_pdf or is_docx):
        raise HTTPException(
            status_code=400,
            detail="Only PDF or DOCX files are allowed."
        )

    # Validate file size (2 MB limit) — checked from header first (fast path)
    FILE_MAX_BYTES = 2 * 1_048_576  # 2 MB
    if file.size and int(file.size) > FILE_MAX_BYTES:
        raise HTTPException(status_code=400, detail="File too large. Maximum 2 MB allowed.")

    # Extract text
    try:
        file_bytes = await file.read()

        # Re-check size after read (content-type / size header can be spoofed)
        if len(file_bytes) > FILE_MAX_BYTES:
            raise HTTPException(status_code=400, detail="File too large. Maximum 2 MB allowed.")

        # Text extraction is CPU work (seconds for a long PDF): keep it off the event loop
        resume_content = await run_in_threadpool(extract_resume_text, file_bytes, is_docx)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Resume read error for {current_user.id}: {e}")
        raise HTTPException(status_code=400, detail="Failed to read the file. It may be corrupted or password-protected.")

    if len(resume_content) > MAX_RESUME_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"Resume text is too long ({len(resume_content):,} characters; max {MAX_RESUME_CHARS:,}). Please upload a shorter resume."
        )

    if not resume_content.strip():
        raise HTTPException(status_code=400, detail="No text found in the file. Please ensure the resume is not a scanned image.")

    # Resolve per-request LLM (BYOK if allowed & supplied, else server fallback)
    client_cfg = None
    if ai_provider and ai_api_key:
        client_cfg = type("_Cfg", (), {"provider": ai_provider, "api_key": ai_api_key, "model": ai_model or None})()

    upload_llm = resolve_request_llm(current_user, client_cfg, db, enforce_quota=False)

    # Parse resume to YAML via AI — wrap so LLM errors surface as 4xx, not 500.
    # Server AI: counts toward today's upload allowance (given back if the parse fails).
    try:
        async with ai_allowance(current_user, "upload", db, skip=uses_byok(current_user, client_cfg)):
            res2yaml = build_res2yaml_chain(upload_llm)
            response = await res2yaml.ainvoke(input={"resume_content": resume_content})
        resume_yaml = response.content
    except HTTPException:
        raise
    except Exception as e:
        err_str = str(e).lower()
        if any(k in err_str for k in ("auth", "api key", "apikey", "401", "403", "invalid", "unauthorized", "incorrect")):
            raise HTTPException(  # 400, not 401: see llm_error_to_http
                status_code=400,
                detail="AI provider rejected the API key. Please check your key in the AI Provider section and try again."
            )
        if any(k in err_str for k in ("quota", "rate", "429", "limit", "billing")):
            raise HTTPException(
                status_code=429,
                detail="Your AI provider quota is exhausted or you've hit a rate limit. Please check your billing/quota and try again."
            )
        logger.error(f"LLM resume parse error for {current_user.id}: {e}")
        raise HTTPException(
            status_code=502,
            detail=f"Failed to parse resume with AI provider. Please try again or switch providers. ({type(e).__name__})"
        )

    # Strip markdown code fences if present
    if "```" in resume_yaml:
        resume_yaml = resume_yaml.split("```yaml")[-1] if "```yaml" in resume_yaml else resume_yaml.split("```")[-1]
        resume_yaml = resume_yaml.split("```")[0].strip()

    # Save debug copy locally (only when DEBUG_DUMP=true in .env)
    if os.getenv("DEBUG_DUMP", "false").lower() == "true":
        debug_folder = "debug_resumes"
        os.makedirs(debug_folder, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        debug_path = os.path.join(debug_folder, f"resume_{current_user.id}_{timestamp}.yaml")
        try:
            yaml_data = yaml.safe_load(resume_yaml)
            with open(debug_path, 'w', encoding='utf-8') as f:
                yaml.dump(yaml_data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
        except yaml.YAMLError:
            with open(debug_path, 'w', encoding='utf-8') as f:
                f.write(resume_yaml)

    # Store resume directly on the user record (replaces any previous resume)
    def save():
        current_user.resume_yaml        = resume_yaml
        current_user.resume_filename    = file.filename
        current_user.resume_uploaded_at = utcnow()
        if current_user.onboarding_step == "resume":
            current_user.onboarding_step = "projects"  # onboarding: the resume step is done
        db.commit()

    try:
        await run_in_threadpool(save)
    except Exception as e:
        db.rollback()
        logger.error(f"DB write error after resume parse for {current_user.id}: {e}")
        raise HTTPException(status_code=500, detail="Resume was parsed but could not be saved. Please try again.")

    logger.info(f"[OK] Resume processed for {current_user.email}")
    return {
        "message":  "Resume uploaded and parsed successfully",
        "filename": file.filename,
    }



@app.get('/my-resume')
def get_my_resume(
    current_user: User = Depends(get_current_user)
):
    """Get the current user's active resume."""
    if not current_user.resume_yaml:
        raise HTTPException(status_code=404, detail="No resume found. Please upload a resume first.")

    return {
        "filename":           current_user.resume_filename,
        "resume_yaml":        current_user.resume_yaml,
        "resume_uploaded_at": current_user.resume_uploaded_at.isoformat() if current_user.resume_uploaded_at else None,
    }


# ==================== ATS & OPTIMIZATION ENDPOINTS ====================

@app.post('/calculate-ats-detailed', response_model=DetailedATS)
async def calculate_ats_detailed(
    request: CalculateATS,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Calculate a detailed ATS score for the user's resume against a job description.
    
    If `jd_cache_id` is provided in the request body, the pre-parsed JD is reused
    from DB and no LLM parse call is made.
    """
    logger.info(f"ATS calculation for user: {current_user.email}")

    # Block unverified users
    if not current_user.email_verified:
        raise HTTPException(
            status_code=403,
            detail="Please verify your email address before using ATS analysis. Check your inbox for the verification link."
        )

    if not request.job_desc.strip():
        raise HTTPException(status_code=400, detail="Job description cannot be empty.")

    if not current_user.resume_yaml:
        raise HTTPException(status_code=404, detail="No resume found. Please upload a resume first.")

    # Resolve per-request LLM (BYOK if allowed & supplied, else server fallback)
    is_byok_in_use = bool(current_user.is_byok_allowed and request.ai_config and getattr(request.ai_config, "api_key", None))
    request_llm = resolve_request_llm(current_user, request.ai_config, db, enforce_quota=False)

    # Server AI: take one analysis from this week's allowance up front; it is given back if
    # the analysis fails, so a failed analysis never counts. BYOK analyses are not counted.
    slot = None if is_byok_in_use else await run_in_threadpool(reserve_analysis_slot, current_user, db)
    try:
        # Use cached parse if the client provided a jd_cache_id
        parsed_jd = None
        if request.jd_cache_id:
            parsed_jd = await run_in_threadpool(load_cached_jd, db, request.jd_cache_id)
            if parsed_jd:
                logger.info(f"[CACHE HIT] Reused parsed JD for ATS (cache_id={request.jd_cache_id})")
            else:
                logger.warning(f"jd_cache_id {request.jd_cache_id} not found — falling back to live parse")
                parsed_jd, _ = await get_or_parse_jd(request.job_desc, db, llm=request_llm)
        else:
            parsed_jd, _ = await get_or_parse_jd(request.job_desc, db, llm=request_llm)

        resume_yaml = current_user.resume_yaml
        try:
            result = await ats_detailed(resume_yaml, parsed_jd, request_llm)
        except Exception as e:
            logger.error(f"ATS error for {current_user.id}: {e}")
            raise llm_error_to_http(e, "Unable to calculate ATS score. Please try again.")
        logger.info(f"ATS score for {current_user.email}: {result.overall_score}")
        # The "before" score of a generation for this job comes from here, never from the client
        await run_in_threadpool(save_baseline, db, current_user.id, jd_hash(request.job_desc),
                                resume_hash(resume_yaml), result.overall_score)
        return result
    except BaseException:
        if slot:
            await asyncio.shield(run_in_threadpool(release_analysis_slot, current_user.id, slot[0], db))
        raise


@app.post('/optimize-resume')
async def optimize_resume_endpoint(
    request: OptimizeResumeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Optimize resume for a job description.

    Accepts optional `jd_cache_id` (skip LLM JD parse) and `original_ats_score`
    (skip re-running the original ATS calculation — already done by /calculate-ats-detailed).
    `ai_config` is optional: BYOK-entitled users may pass their own provider key; everyone else uses the server's AI.
    """
    logger.info(f"Resume optimization for user: {current_user.email}")

    # Block unverified users
    if not current_user.email_verified:
        raise HTTPException(
            status_code=403,
            detail="Please verify your email address before generating optimized resumes. Check your inbox for the verification link."
        )

    if not request.job_desc.strip():
        raise HTTPException(status_code=400, detail="Job description cannot be empty.")

    if not current_user.resume_yaml:
        raise HTTPException(status_code=404, detail="No resume found. Please upload a resume first.")

    # One generation at a time per account (a double-click gets a 409, not a second run)
    async with single_generation(current_user.id):
        # Resolve per-request LLM (BYOK if allowed & supplied, else the server's AI)
        is_byok_in_use = bool(current_user.is_byok_allowed and request.ai_config and getattr(request.ai_config, "api_key", None))
        request_llm = resolve_request_llm(current_user, request.ai_config, db, enforce_quota=False)

        # Server AI: take a slot from the weekly quota atomically, up front. It is given back
        # if the generation fails, so a failed generation never counts.
        slot = None if is_byok_in_use else await run_in_threadpool(reserve_generation_slot, current_user, db)
        state = {"saved": False}
        try:
            return await _run_optimization(request, current_user, db, request_llm, slot, state)
        except BaseException:
            if slot and not state["saved"]:
                await asyncio.shield(run_in_threadpool(release_generation_slot, current_user.id, slot[0], db))
            raise


async def _run_optimization(request, current_user: User, db: Session, request_llm, slot, state: dict):
    """The optimization itself. `slot` is the reserved (week_start, count) for server AI, or None
    for BYOK. Sets state["saved"] once the result is committed."""
    # ---- Resolve parsed JD (cache-first) ----
    parsed_jd = None
    if request.jd_cache_id:
        parsed_jd = await run_in_threadpool(load_cached_jd, db, request.jd_cache_id)
        if parsed_jd:
            logger.info(f"[CACHE HIT] Reused parsed JD for optimize (cache_id={request.jd_cache_id})")
        else:
            logger.warning(f"jd_cache_id {request.jd_cache_id} not found — falling back to live parse")
            parsed_jd, _ = await get_or_parse_jd(request.job_desc, db, llm=request_llm)
    else:
        parsed_jd, _ = await get_or_parse_jd(request.job_desc, db, llm=request_llm)

    try:
        # ---- Original ATS score: the server's own, saved by Analyze for this resume and job.
        # A score the client sends (original_ats_score) is ignored: it would let anyone set the
        # "before" figure their history shows, and steer how many retries the workflow runs.
        original_yaml = current_user.resume_yaml
        jd_digest, resume_digest = jd_hash(request.job_desc), resume_hash(original_yaml)
        original_score_value = await run_in_threadpool(load_baseline, db, current_user.id, jd_digest, resume_digest)
        if original_score_value is not None:
            logger.info(f"Using the saved ATS baseline {original_score_value} for {current_user.email}")
        else:
            original_ats = await ats_detailed(original_yaml, parsed_jd, request_llm)
            original_score_value = float(original_ats.overall_score)
            logger.info(f"Original ATS for {current_user.email}: {original_score_value}")
            await run_in_threadpool(save_baseline, db, current_user.id, jd_digest, resume_digest, original_score_value)

        target_template = getattr(request, "template", None) or getattr(current_user, "selected_template", None) or "jakes_resume"

        # The user's approved projects and achievements: context the optimizer may draw on
        # when an item fits this job (it is free to use none of it)
        try:
            profile_pool = await run_in_threadpool(build_profile_addons, current_user.id, db)
        except Exception as pool_err:
            logger.warning(f"Profile pool unavailable for {current_user.id}; optimizing without it: {pool_err}")
            profile_pool = ""

        # ---- Run Agentic Optimization & Validation Workflow ----
        workflow_result = await optimize_resume_agentic(
            resume_content=original_yaml,
            job_description=parsed_jd,
            llm=request_llm,
            original_ats_score=original_score_value,
            template=target_template,
            addons=profile_pool,
        )

        optimized_yaml = workflow_result.get("final_yaml", "")
        rendered_latex = workflow_result.get("final_latex")
        optimized_score = workflow_result.get("current_ats_score", original_score_value)

        # A generation only counts if it produced a usable resume. Anything else fails
        # here, before the record is saved or the weekly counter is touched.
        if not _is_usable_generation(optimized_yaml, optimized_score):
            logger.error(f"Optimization produced an unusable result for {current_user.id}; not counted.")
            raise HTTPException(
                status_code=502,
                detail="The AI did not return a usable resume. This attempt was not counted against your limit. Please try again.",
            )
        keywords_added = workflow_result.get("keywords_added", [])
        improvements_made = workflow_result.get("improvements_made", [])
        actual_page_count = workflow_result.get("actual_page_count", 1)
        iterations_used = len(workflow_result.get("score_history", [])) or (workflow_result.get("iteration_count", 0) + 1)

        current_ats_details = workflow_result.get("current_ats_details") or {}
        match_level = current_ats_details.get("match_level")
        if not match_level:
            if optimized_score >= 85:
                match_level = "Excellent"
            elif optimized_score >= 70:
                match_level = "Good"
            elif optimized_score >= 55:
                match_level = "Fair"
            else:
                match_level = "Poor"

        critical_improvements_remaining = current_ats_details.get("critical_improvements", [])

        # Save debug copy (only when DEBUG_DUMP=true in .env)
        if os.getenv("DEBUG_DUMP", "false").lower() == "true":
            folder = "optimized_resumes"
            os.makedirs(folder, exist_ok=True)
            ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = os.path.join(folder, f"optimized_{current_user.id}_{ts}.yaml")
            with open(path, 'w', encoding='utf-8') as f:
                f.write(optimized_yaml)

        # Persist to database
        record = OptimizedResume(
            id=uuid.uuid4(),
            user_id=current_user.id,
            job_description=request.job_desc,
            job_title=parsed_jd.job_title,
            original_ats_score=original_score_value,
            optimized_ats_score=optimized_score,
            score_improvement=optimized_score - original_score_value,
            match_level=match_level,
            optimized_yaml=optimized_yaml,
            original_yaml=original_yaml,   # what "Explain changes" compares against later
            resume_latex=rendered_latex,
            selected_template=target_template,
            keywords_added=keywords_added,
            improvements_made=improvements_made,
            ai_provider=request.ai_config.provider if request.ai_config else None,
            ai_model=request.ai_config.model       if request.ai_config else None,
        )
        # ---- Save the result. The quota slot was already taken atomically by the caller;
        # if this commit fails, the caller gives the slot back. ----
        def save():
            try:
                db.add(record)
                current_user.selected_template = target_template
                db.commit()
            except Exception:
                db.rollback()
                raise

        await run_in_threadpool(save)
        state["saved"] = True
        new_count = slot[1] if slot else await run_in_threadpool(get_weekly_usage, current_user.id, db)


        weekly_limit = PLAN_LIMITS.get(current_user.plan, PLAN_LIMITS["free"])
        logger.info(f"[OK] Optimization complete for {current_user.email}. Iterations: {iterations_used}, Page count: {actual_page_count}, Weekly usage: {new_count}/{weekly_limit}")

        # ---- Compute changelog diff ----
        resume_changes = compute_resume_diff(original_yaml, optimized_yaml)
        # Figures the workflow couldn't trace to the resume or profile pool (it retries to
        # remove them, and returns the cleanest draft; any left are flagged here, first)
        unverified = [str(f) for f in (workflow_result.get("unverified_figures") or [])]
        if unverified:
            resume_changes.insert(0, {
                "severity": "critical",
                "label": "Check these figures: they aren't in your resume or profile",
                "items": unverified,
            })

        # ---- Usage stats for the meter (best-effort: the generation is already saved and counted) ----
        try:
            daily_usage   = await run_in_threadpool(get_daily_usage, current_user.id, db)
            monthly_usage = await run_in_threadpool(get_monthly_usage, current_user.id, db)
        except Exception as meter_err:
            logger.warning(f"Usage meter lookup failed after a successful generation: {meter_err}")
            daily_usage = monthly_usage = 0

        return {
            "message":                    "Resume optimized successfully",
            "optimization_id":            str(record.id),
            "original_score":             round(original_score_value, 2),
            "optimized_score":            round(optimized_score, 2),
            "score_improvement":          round(optimized_score - original_score_value, 2),
            "match_level":                match_level,
            "improvements_made":          improvements_made,
            "keywords_added":             keywords_added,
            "critical_improvements_remaining": critical_improvements_remaining,
            "optimized_resume_yaml":      optimized_yaml,
            "selected_template":          target_template,
            "actual_page_count":          actual_page_count,
            "iterations_used":            iterations_used,
            "ai_provider":                request.ai_config.provider if request.ai_config else None,
            "ai_model":                   request.ai_config.model    if request.ai_config else None,
            "weekly_usage":               new_count,
            "weekly_limit":               weekly_limit,
            "resume_changes":             resume_changes,
            "unverified_figures":         unverified,
            "daily_usage":                daily_usage,
            "monthly_usage":              monthly_usage,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Optimization error for {current_user.id}: {e}")
        raise llm_error_to_http(e, "Unable to optimize resume. Please try again.")


# ==================== EXPLAIN CHANGES ENDPOINT ====================

EXPLAIN_RATE = (30, 3600)   # new explanations per IP per hour


def find_explained_record(user_id, optimization_id, optimized_yaml, db: Session):
    """The user's saved optimization this explanation belongs to, or None.
    By id when the client sends one, otherwise the newest record with the same optimized YAML."""
    q = db.query(OptimizedResume).filter(OptimizedResume.user_id == user_id)
    if optimization_id:
        return q.filter(OptimizedResume.id == uuid.UUID(optimization_id)).first()
    return (q.filter(OptimizedResume.optimized_yaml == optimized_yaml)
             .order_by(OptimizedResume.created_at.desc()).first())


def save_explanation(record, explanation: ChangeExplanationResponse, db: Session) -> None:
    """Store the explanation on its record. Best-effort: the user still gets the explanation."""
    try:
        record.change_explanation = ChangeExplanationResponse.model_validate(
            explanation.model_dump() if hasattr(explanation, "model_dump") else explanation
        ).model_dump()
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"Could not save the change explanation for record {record.id}: {e}")


@app.post("/explain-changes", response_model=ChangeExplanationResponse)
async def explain_changes_endpoint(
    request: ExplainChangesRequest,
    http_request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Explain the strategic changes between the original resume and the optimized version.
    Called on-demand only when the user clicks 'Why were these changes made?' in the UI.
    The first explanation for a saved optimization is stored on it and returned from there
    afterwards, so the same resume is never explained (and paid for) twice.
    """
    require_verified_email(current_user)
    if not request.optimized_yaml and not request.optimization_id:
        raise HTTPException(status_code=400, detail="Optimized resume YAML is required to explain changes.")

    record = await run_in_threadpool(
        find_explained_record, current_user.id, request.optimization_id, request.optimized_yaml, db
    )
    if record is not None and record.change_explanation:
        try:
            return ChangeExplanationResponse.model_validate(record.change_explanation)
        except Exception as e:  # an older or damaged saved shape: generate a fresh one below
            logger.warning(f"Saved explanation for record {record.id} is unreadable, regenerating: {e}")

    # Only new explanations count toward the hourly limit; saved ones are free to reopen.
    # (A database round trip: off the event loop.)
    await run_in_threadpool(rate_limit_check, "explain", client_ip(http_request), *EXPLAIN_RATE)

    # Compare against the resume this version was made from, not whatever the user has
    # uploaded since. Records saved before that was stored fall back to the client's copy,
    # then to the current resume.
    original_yaml = ((record.original_yaml if record is not None else None)
                     or request.original_yaml or current_user.resume_yaml)
    if not original_yaml:
        raise HTTPException(
            status_code=400,
            detail="Original resume is required. Please upload a resume first."
        )

    # A saved record is the authority on what was generated
    optimized_yaml = (record.optimized_yaml if record is not None else None) or request.optimized_yaml
    if not optimized_yaml:
        raise HTTPException(
            status_code=400,
            detail="Optimized resume YAML is required to explain changes."
        )
    # The saved record's job description is the one this resume was tailored to.
    job_description = (record.job_description if record is not None else None) or request.job_description or ""

    # Resolve LLM via unified resolver
    request_llm = resolve_request_llm(current_user, request.ai_config, db, enforce_quota=False)

    try:
        async with ai_allowance(current_user, "explain", db, skip=uses_byok(current_user, request.ai_config)):
            explanation = await explain_resume_changes(
                original_yaml=original_yaml,
                optimized_yaml=optimized_yaml,
                job_description=job_description,
                llm=request_llm,
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error explaining changes for {current_user.id}: {e}")
        raise llm_error_to_http(e, "Unable to generate change explanation. Please try again.")

    if record is not None:
        await run_in_threadpool(save_explanation, record, explanation, db)
    return explanation


# ==================== HISTORY ENDPOINT ====================

@app.get('/my-optimizations')
def get_my_optimizations(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Return the user's past resume optimizations (newest first)."""
    records = (
        db.query(OptimizedResume)
        .filter(OptimizedResume.user_id == current_user.id)
        .order_by(OptimizedResume.created_at.desc())
        .all()
    )
    return [
        {
            "id":                   str(r.id),
            "job_title":            r.job_title,
            "original_ats_score":   r.original_ats_score,
            "optimized_ats_score":  r.optimized_ats_score,
            "score_improvement":    r.score_improvement,
            "match_level":          r.match_level,
            "keywords_added":       r.keywords_added,
            "improvements_made":    r.improvements_made,
            "ai_provider":          r.ai_provider,
            "ai_model":             r.ai_model,
            "created_at":           r.created_at.isoformat() if r.created_at else None,
            "selected_template":    getattr(r, "selected_template", None) or "jakes_resume",
            "optimized_yaml":       r.optimized_yaml,
            "has_explanation":      bool(r.change_explanation),
        }
        for r in records
    ]

# PDF and .tex downloads per account: each PDF runs Tectonic for a few seconds of CPU.
# Generous for real use (switching templates, re-downloading), tight enough that one account
# can't keep the compiler busy. Shared by both download endpoints.
_pdf_rate_limit = user_rate_limit("pdf", 30, 600)


def compiler_busy() -> HTTPException:
    return HTTPException(status_code=503, detail="Lots of PDFs are being made right now. Please try again in a moment.",
                         headers={"Retry-After": "10"})


@app.get('/my-optimizations/{record_id}/pdf', dependencies=[Depends(_pdf_rate_limit)])
def download_optimization_pdf(
    record_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Re-download a past optimized resume as a PDF by its record ID."""
    require_verified_email(current_user)
    try:
        rid = uuid.UUID(record_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid optimization ID.")

    record = (
        db.query(OptimizedResume)
        .filter(OptimizedResume.id == rid, OptimizedResume.user_id == current_user.id)
        .first()
    )
    if not record:
        raise HTTPException(status_code=404, detail="Optimization not found.")

    try:
        template = getattr(record, "selected_template", None) or "jakes_resume"
        pdf_bytes = generate_pdf_from_resume(record.optimized_yaml, template=template)
    except CompilerBusy:
        raise compiler_busy()
    except Exception as e:
        logger.error(f"PDF re-download error for record {record_id}: {e}")
        raise HTTPException(status_code=500, detail="PDF generation failed.")

    filename = resume_download_filename(record.optimized_yaml, current_user, "pdf")

    return StreamingResponse(
        iter([pdf_bytes]),
        media_type="application/pdf",
        headers={
            "Content-Disposition": attachment_header(filename),
            "Content-Length": str(len(pdf_bytes)),
        },
    )


# ==================== PDF GENERATION ENDPOINT ====================

@app.post('/generate-pdf', dependencies=[Depends(_pdf_rate_limit)])
def generate_pdf_endpoint(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    body: GeneratePDFRequest = None,
):
    """
    Generate a PDF or raw .tex from a resume YAML string and stream it back.

    Body (optional JSON):
        {
            "resume_yaml": "<yaml string>",
            "template": "jakes_resume" | "classic_ivy" | "compact_onepage",
            "return_tex": false
        }

    If resume_yaml is omitted, the user's stored base resume is used.
    If return_tex is true, returns the raw LaTeX source code.
    """
    require_verified_email(current_user)
    # Resolve which YAML to render
    resume_yaml = None
    if body and body.resume_yaml:
        resume_yaml = body.resume_yaml

    if not resume_yaml:
        resume_yaml = current_user.resume_yaml

    if not resume_yaml:
        raise HTTPException(
            status_code=404,
            detail="No resume found. Please upload a resume first."
        )

    user_template = getattr(current_user, "selected_template", None) or "jakes_resume"
    template_name = (body.template if body and body.template else None) or user_template

    # Raw LaTeX source code requested (e.g. for Overleaf export)
    if body and body.return_tex:
        try:
            tex_source = render_latex_template(resume_yaml, template_name=template_name)
        except Exception as e:
            logger.error(f"LaTeX rendering error for {current_user.id}: {e}")
            raise HTTPException(status_code=500, detail="Resume template rendering failed. Please try again or pick another template.")

        return Response(
            content=tex_source,
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": attachment_header(resume_download_filename(resume_yaml, current_user, "tex")),
            },
        )

    # PDF compilation via Tectonic (with fallback to ReportLab)
    try:
        pdf_bytes = generate_pdf_from_resume(resume_yaml, template=template_name)
    except CompilerBusy:
        raise compiler_busy()
    except Exception as e:
        logger.error(f"PDF generation error for {current_user.id}: {e}")
        raise HTTPException(status_code=500, detail="PDF generation failed. Please try again.")

    logger.info(f"[OK] PDF generated for {current_user.email} using template '{template_name}' ({len(pdf_bytes):,} bytes)")

    return StreamingResponse(
        iter([pdf_bytes]),
        media_type="application/pdf",
        headers={
            "Content-Disposition": attachment_header(resume_download_filename(resume_yaml, current_user, "pdf")),
            "Content-Length": str(len(pdf_bytes)),
        },
    )


# ==================== ADMIN ENDPOINTS ====================

@app.delete("/admin/cleanup")
def admin_cleanup(
    older_than_days: int = 7,
    x_cleanup_token: Optional[str] = Header(None),
):
    """
    Delete debug dump files older than `older_than_days` days from
    `debug_resumes/` and `optimized_resumes/`.

    Protected by a static secret token set via ADMIN_CLEANUP_TOKEN env var.
    Only relevant when DEBUG_DUMP=true has been used to generate dump files.

    Args:
        X-Cleanup-Token header: Must match the ADMIN_CLEANUP_TOKEN environment variable
            (sent as a header, not a query parameter, so it doesn't end up in access logs).
        older_than_days: Files older than this many days are deleted (default: 7).
    """
    expected = os.getenv("ADMIN_CLEANUP_TOKEN")
    if not expected or not x_cleanup_token or not secrets.compare_digest(x_cleanup_token, expected):
        raise HTTPException(status_code=403, detail="Invalid or missing cleanup token.")

    if older_than_days < 1:
        raise HTTPException(status_code=400, detail="older_than_days must be at least 1.")

    cutoff = datetime.now().timestamp() - (older_than_days * 86_400)
    deleted = []
    errors  = []

    for folder in ("debug_resumes", "optimized_resumes"):
        if not os.path.isdir(folder):
            continue
        for fname in os.listdir(folder):
            fpath = os.path.join(folder, fname)
            try:
                if os.path.isfile(fpath) and os.path.getmtime(fpath) < cutoff:
                    os.remove(fpath)
                    deleted.append(f"{folder}/{fname}")
            except Exception as e:
                errors.append(f"{folder}/{fname}: {e}")

    logger.info(f"[CLEANUP] Deleted {len(deleted)} debug file(s) older than {older_than_days}d. Errors: {len(errors)}")
    return {
        "deleted_count": len(deleted),
        "deleted_files": deleted,
        "errors":        errors,
    }


# ==================== ADMIN PORTAL ENDPOINTS (PILLAR 1) ====================

@app.get('/admin/users', response_model=AdminUserListResponse)
def list_admin_users(
    search: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """List all registered users with their BYOK entitlement, plan, and generation usage."""
    query = db.query(User)
    if search and search.strip():
        term = f"%{search.strip().lower()}%"
        query = query.filter(
            or_(
                func.lower(User.email).like(term),
                func.lower(func.coalesce(User.full_name, "")).like(term),
            )
        )

    total_count = query.count()
    users = (
        query.order_by(User.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    usage_map = get_weekly_usage_map([u.id for u in users], db)
    user_items = []
    for u in users:
        w_used = usage_map.get(u.id, 0)
        user_plan = u.plan or "free"
        w_lim = PLAN_LIMITS.get(user_plan, PLAN_LIMITS["free"])
        user_items.append(
            AdminUserItem(
                user_id=str(u.id),
                email=u.email,
                full_name=u.full_name,
                plan=user_plan,
                is_byok_allowed=bool(u.is_byok_allowed),
                is_admin=bool(u.is_admin),
                email_verified=bool(u.email_verified),
                weekly_usage=w_used,
                weekly_limit=w_lim,
                created_at=u.created_at.isoformat() if u.created_at else None,
            )
        )

    return AdminUserListResponse(
        users=user_items,
        total_count=total_count,
        page=page,
        page_size=page_size,
    )


@app.patch('/admin/users/{user_id}/byok')
def update_user_byok(
    user_id: str,
    request: UpdateUserBYOKRequest,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Grant or revoke BYOK entitlement for a user."""
    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")

    target_user.is_byok_allowed = request.is_byok_allowed
    db.commit()
    logger.info(f"[ADMIN] {admin.email} set is_byok_allowed={request.is_byok_allowed} for {target_user.email}")
    return {
        "message": "User BYOK status updated",
        "user_id": str(target_user.id),
        "is_byok_allowed": target_user.is_byok_allowed,
    }


@app.patch('/admin/users/{user_id}/plan')
def update_user_plan(
    user_id: str,
    request: UpdateUserPlanRequest,
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Change a user's subscription tier (free | pro)."""
    if request.plan not in PLAN_LIMITS:
        raise HTTPException(status_code=400, detail=f"Invalid plan. Supported: {list(PLAN_LIMITS.keys())}")

    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")

    target_user.plan = request.plan
    db.commit()
    logger.info(f"[ADMIN] {admin.email} set plan={request.plan} for {target_user.email}")
    return {
        "message": "User plan updated",
        "user_id": str(target_user.id),
        "plan": target_user.plan,
    }




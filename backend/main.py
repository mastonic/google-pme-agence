from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi import BackgroundTasks
from fastapi.responses import StreamingResponse, HTMLResponse, Response, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import Boolean, JSON
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified
from backend.agents.manager import LocalPulseManager
from backend.services.google_maps import GoogleMapsService
from backend.services.apify_maps import ApifyMapsService
from backend.services.artisan_scan import discover_artisans, discovery_enabled
from backend.services.enrichment import enrich_business, WebsiteContactFinder, PerplexityService
from backend.services.scoring import calculate_scores
from backend.services.website_audit import audit_website
from backend.services.monitoring import run_monitoring
from backend.services.scheduler import DailyScheduler
from backend.services.autopilot import run_autopilot
from backend.services.plans import PLAN_CATALOG, annual_price, public_plan_catalog, apply_plan_features
from backend.services.agent_teams import BUILTIN_MANIFESTS, validate_manifest, fetch_git_manifest, run_safe_tool
from backend.services.agent_prompts_v2 import build_system_prompt, validate_agent_output, repair_prompt
from backend.services.client_onboarding import empty_profile, merge_profile, onboarding_progress, ensure_token, agent_business_context, agent_team_readiness
from backend.services.auth import require_admin, warn_if_admin_token_missing
from backend.models.database import engine, Base, get_db, Business, Plan, DesignPreset, CrmActivity, AgentTeam, BusinessAgentTeam, AgentTeamRun, AutomationZone, AutomationRun, BusinessVideo, SessionLocal
from dotenv import load_dotenv
import os
from html import escape as _html_escape
import asyncio
import json
import re
import datetime
import urllib.parse
import urllib.request
import redis

load_dotenv()

active_logs = {}   # business_id -> asyncio.Queue (SSE, legacy)
log_buffers = {}   # business_id -> {"entries": [...], "finished": bool} (polling)
supervision_scheduler = None   # planificateur de supervision quotidienne
autopilot_scheduler = None      # pipeline nocturne de prospection / génération

try:
    redis_client = redis.Redis(host='localhost', port=6379, db=0, decode_responses=True)
    redis_client.ping()
    print("Backend : Connecté à Redis")
except Exception:
    class DummyRedis:
        def __init__(self): self.store = {}
        def set(self, k, v, ex=None): self.store[k] = v
        def get(self, k): return self.store.get(k)
    redis_client = DummyRedis()

# Toutes les routes exigent ADMIN_API_TOKEN, sauf celles listées dans
# backend/services/auth.py:PUBLIC_ROUTES (prospects, clients, Stripe, santé).
# Documentation interactive désactivée en production (ENABLE_API_DOCS=1 pour l'activer en local).
_DOCS = os.getenv("ENABLE_API_DOCS") == "1"
app = FastAPI(title="Pulse Locale PME API", version="2.0.0", dependencies=[Depends(require_admin)],
              docs_url="/docs" if _DOCS else None, redoc_url="/redoc" if _DOCS else None,
              openapi_url="/openapi.json" if _DOCS else None)

# CORS : uniquement nos domaines (l'authentification passe par des en-têtes, jamais par cookie).
CORS_ORIGINS = [
    "https://pulse-locale-pme.fr", "https://www.pulse-locale-pme.fr",
    "https://pulse-locale-pme.info", "https://pulse-locale-pme.store",
    "https://pme-local-pulse.web.app", "https://pme-local-pulse.firebaseapp.com",
    "http://localhost:5173", "http://localhost:3000",
] + [o.strip() for o in os.getenv("EXTRA_CORS_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """En-têtes de sécurité sur toutes les réponses ; aperçus de sites isolés (origine opaque)."""
    from backend.services.web_security import FRAMEABLE_PREFIXES, SANDBOX_CSP, SECURITY_HEADERS
    response = await call_next(request)
    path = request.url.path
    for k, v in SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    if path.startswith(FRAMEABLE_PREFIXES):
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
    if path.startswith("/preview/"):
        # Le HTML généré (avec scripts) ne peut pas lire le stockage du cockpit ni de l'espace client.
        response.headers["Content-Security-Policy"] = SANDBOX_CSP
    return response

from backend.client_space_api import router as client_space_router  # noqa: E402

# Routes déclarées une à une sur l'application (et non via include_router) : elles reçoivent
# ainsi la dépendance globale require_admin, qui laisse passer celles de PUBLIC_ROUTES.
for _route in client_space_router.routes:
    app.add_api_route(_route.path, _route.endpoint, methods=list(_route.methods), name=_route.name)

from fastapi.routing import APIWebSocketRoute  # noqa: E402
from backend.receptionist_api import router as receptionist_router  # noqa: E402

# Réceptionniste IA : même principe (webhooks Twilio et routes client listés dans PUBLIC_ROUTES).
for _route in receptionist_router.routes:
    if isinstance(_route, APIWebSocketRoute):  # ConversationRelay (moteur « relay »)
        app.add_api_websocket_route(_route.path, _route.endpoint, name=_route.name)
    else:
        app.add_api_route(_route.path, _route.endpoint, methods=list(_route.methods), name=_route.name)

from backend.lead_api import router as lead_router  # noqa: E402

for _route in lead_router.routes:
    app.add_api_route(_route.path, _route.endpoint, methods=list(_route.methods), name=_route.name)

# ──────────────────────────────────────────────────────────────────────────────
# STARTUP
# ──────────────────────────────────────────────────────────────────────────────

def run_migrations() -> None:
    """Crée les tables manquantes et ajoute les colonnes récentes (idempotent). Utilisé au
    démarrage de l'API et par la suite de tests."""
    Base.metadata.create_all(bind=engine)

    # SQLite migrations — add new columns to existing tables
    from sqlalchemy import text, inspect
    NEW_COLS = {
        "businesses": {
            "generated_html": "TEXT",
            "site_config": "TEXT",
            "plan_tier": "TEXT DEFAULT 'free'",
            "subscription_status": "TEXT DEFAULT 'inactive'",
            "do_not_contact": "INTEGER DEFAULT 0",
            "mrr_value": "REAL DEFAULT 0",
            "client_signed_at": "TEXT",
            "custom_domain": "TEXT",
            "domain_ssl_active": "INTEGER DEFAULT 0",
            "features_booking_active": "INTEGER DEFAULT 0",
            "features_menu_active": "INTEGER DEFAULT 0",
            "features_click_collect_active": "INTEGER DEFAULT 0",
            "features_chatbot_active": "INTEGER DEFAULT 0",
            "features_seo_blog_active": "INTEGER DEFAULT 0",
            "features_gmb_reviews_sync": "INTEGER DEFAULT 0",
            "features_multilang_active": "INTEGER DEFAULT 0",
            "seo_score": "REAL DEFAULT 0",
            "keywords_tracked": "TEXT",
            "crm_stage": "TEXT DEFAULT 'prospect'",
            "crm_notes": "TEXT",
            "next_contact_at": "TEXT",
            "priority": "TEXT DEFAULT 'medium'",
            "owner_email": "TEXT",
            "owner_phone": "TEXT",
            "owner_first_name": "TEXT",
            "owner_last_name": "TEXT",
            "owner_role": "TEXT",
            "siren": "TEXT",
            "enrichment_status": "TEXT DEFAULT 'not_enriched'",
            "monitoring": "TEXT",
            "tags": "TEXT",
            "deal_value": "REAL DEFAULT 0",
            "last_contacted_at": "TEXT",
            # Run 1 — prospection intelligente
            "digital_health_score": "REAL DEFAULT 0",
            "opportunity_score": "REAL DEFAULT 0",
            "opportunity_breakdown": "TEXT",
            "website_audit": "TEXT",
            "website_audit_status": "TEXT DEFAULT 'not_audited'",
            "business_phone": "TEXT",
            "legal_form": "TEXT",
            "company_creation_date": "TEXT",
            "employee_range": "TEXT",
            "enrichment_details": "TEXT",
            "contact_confidence": "REAL DEFAULT 0",
            # Autopilot lifecycle
            "discovered_at": "TEXT",
            "generated_at": "TEXT",
            "deployed_at": "TEXT",
            "email_ready_at": "TEXT",
            "automation_source": "TEXT",
            "onboarding_token": "TEXT",
            "onboarding_status": "TEXT DEFAULT 'not_started'",
            "onboarding_completeness": "REAL DEFAULT 0",
            "onboarding_updated_at": "TEXT",
            "client_profile": "TEXT",
            "automation_last_scanned_at": "TEXT",
            "automation_selected_at": "TEXT",
            "automation_error_at": "TEXT",
            "automation_warning_at": "TEXT",
            "automation_warning_message": "TEXT",
            "stripe_customer_id": "TEXT",
        },
        "site_daily_stats": {
            "forms": "INTEGER DEFAULT 0",
            "sources": "TEXT",
        },
        "inbound_leads": {
            "contact_name": "TEXT",
            "product": "TEXT",
            "message": "TEXT",
            "callback_slot": "TEXT",
            "notes": "TEXT",
            "next_call_at": "TIMESTAMP",
            "updated_at": "TIMESTAMP",
            "kind": "TEXT",
            "site": "TEXT",
            "request_id": "TEXT",
            "dedupe_key": "TEXT",
        },
        "automation_runs": {
            "current_business_id": "TEXT",
            "current_business_name": "TEXT",
            "current_stage": "TEXT",
            "current_index": "INTEGER DEFAULT 0",
            "total_selected": "INTEGER DEFAULT 0",
            "heartbeat_at": "TEXT",
            "warnings_count": "INTEGER DEFAULT 0",
        },
        "receptionist_addons": {
            "notify_channels": "JSON",
            "settings": "JSON",
            "onboarded_at": "TIMESTAMP",
            "connect_paid": "INTEGER DEFAULT 0",
            "integrations": "JSON",
        },
    }
    try:
        inspector = inspect(engine)
        is_postgres = engine.dialect.name == "postgresql"
        for table, cols in NEW_COLS.items():
            try:
                existing = {c["name"] for c in inspector.get_columns(table)}
                model_table = Base.metadata.tables.get(table)
                with engine.connect() as conn:
                    for col, typedef in cols.items():
                        if col not in existing:
                            # Boolean flags are declared as INTEGER here for SQLite; Postgres needs a real BOOLEAN.
                            model_col = model_table.c.get(col) if model_table is not None else None
                            if is_postgres and model_col is not None and isinstance(model_col.type, Boolean):
                                typedef = "BOOLEAN DEFAULT FALSE"
                            elif is_postgres and model_col is not None and isinstance(model_col.type, JSON) and typedef == "TEXT":
                                typedef = "JSON"
                            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {typedef}"))
                            print(f"Migration: {table}.{col} added")
                    conn.commit()
            except Exception as e:
                print(f"Migration {table}: {e}")
    except Exception as e:
        print(f"Migration skipped: {e}")


@app.on_event("startup")
async def startup_event():
    warn_if_admin_token_missing()
    run_migrations()

    # Seed default plans and design presets
    from backend.admin_seed import seed_if_empty
    seed_if_empty()  # creates its own session and closes it properly

    # Sync built-in declarative agent teams. Git-installed teams are preserved.
    from backend.models.database import SessionLocal as _SeedSession
    _team_db = _SeedSession()
    try:
        for manifest in BUILTIN_MANIFESTS:
            manifest = validate_manifest(dict(manifest))
            row = _team_db.query(AgentTeam).filter(AgentTeam.slug == manifest["slug"]).first()
            if row is None:
                row = AgentTeam(
                    slug=manifest["slug"],
                    name=manifest["name"],
                    description=manifest.get("description"),
                    category=manifest.get("category", "general"),
                    source_type="builtin",
                    source_url=None,
                    manifest=manifest,
                    enabled=True,
                    version=manifest.get("version", "1"),
                )
                _team_db.add(row)
            elif row.source_type == "builtin":
                row.name = manifest["name"]
                row.description = manifest.get("description")
                row.category = manifest.get("category", "general")
                row.manifest = manifest
                row.version = manifest.get("version", "1")
        _team_db.commit()
    finally:
        _team_db.close()

    # Planificateur de supervision quotidienne (matin, fenêtre 8h–8h45 par défaut)
    global supervision_scheduler
    if os.getenv("MONITOR_SCHEDULE_ENABLED", "true").lower() == "true":
        try:
            supervision_scheduler = DailyScheduler(
                scheduled_supervision,
                hour=int(os.getenv("MONITOR_HOUR", "8")),
                window_minutes=int(os.getenv("MONITOR_WINDOW_MINUTES", "45")),
                tz=os.getenv("MONITOR_TZ", "Europe/Paris"),
                name="supervision-quotidienne",
            )
            supervision_scheduler.start()
            print(f"🛰️  Supervision planifiée : {supervision_scheduler.status()}")
        except Exception as e:
            print(f"Scheduler init warning: {e}")

    # Autopilot nocturne : scan -> scoring -> sites -> Vercel -> emails prêts.
    global autopilot_scheduler
    if os.getenv("AUTOPILOT_ENABLED", "true").lower() == "true":
        try:
            autopilot_scheduler = DailyScheduler(
                scheduled_autopilot,
                hour=int(os.getenv("AUTOPILOT_HOUR", "2")),
                window_minutes=int(os.getenv("AUTOPILOT_WINDOW_MINUTES", "20")),
                tz=os.getenv("AUTOPILOT_TZ", "Europe/Paris"),
                name="autopilot-prospection",
            )
            autopilot_scheduler.start()
            print(f"🤖 Autopilot planifié : {autopilot_scheduler.status()}")
        except Exception as e:
            print(f"Autopilot scheduler warning: {e}")

    # Rapport mensuel des clients : vérifié chaque matin, envoyé le 1er du mois uniquement.
    global monthly_report_scheduler
    if os.getenv("MONTHLY_REPORT_ENABLED", "true").lower() == "true":
        try:
            monthly_report_scheduler = DailyScheduler(
                scheduled_monthly_reports,
                hour=int(os.getenv("MONTHLY_REPORT_HOUR", "9")),
                window_minutes=int(os.getenv("MONTHLY_REPORT_WINDOW_MINUTES", "30")),
                tz=os.getenv("MONITOR_TZ", "Europe/Paris"),
                name="rapport-mensuel",
            )
            monthly_report_scheduler.start()
            print(f"📈 Rapport mensuel planifié : {monthly_report_scheduler.status()}")
        except Exception as e:
            print(f"Monthly report scheduler warning: {e}")

    # File d'emails : relance des envois en attente / en échec toutes les 5 min, purge RGPD quotidienne.
    if os.getenv("EMAIL_OUTBOX_LOOP", "true").lower() == "true":
        asyncio.get_event_loop().create_task(_email_outbox_loop())

    print("✅ Local-Pulse Backend v2 Ready")


async def _email_outbox_loop(interval: int = 300):
    from backend.services import email_service as es
    last_purge = None
    while True:
        try:
            stats = await asyncio.to_thread(es.dispatch_in_new_session)
            if stats and any(stats.values()):
                print(f"[EMAIL] relance de la file : {stats}")
            today = datetime.date.today()
            if last_purge != today:
                db = SessionLocal()
                try:
                    es.purge_outbox(db, days=int(os.getenv("EMAIL_OUTBOX_RETENTION_DAYS", "90")))
                    from backend.lead_api import purge_old_leads
                    purge_old_leads(db)
                finally:
                    db.close()
                last_purge = today
        except Exception as exc:
            print(f"[EMAIL] boucle de relance : {type(exc).__name__}")
        await asyncio.sleep(interval)



def _agent_team_to_dict(row: AgentTeam) -> dict:
    manifest = row.manifest or {}
    return {
        "slug": row.slug,
        "name": row.name,
        "description": row.description,
        "category": row.category,
        "source_type": row.source_type,
        "source_url": row.source_url,
        "enabled": bool(row.enabled),
        "version": row.version,
        "agents": manifest.get("agents") or [],
        "triggers": manifest.get("triggers") or ["manual"],
        "allowed_plans": manifest.get("allowed_plans") or [],
    }


def _sync_business_agent_teams(db: Session, business: Business, plan_slug: str):
    desired = set((PLAN_CATALOG.get(plan_slug) or {}).get("agent_teams", []))
    existing = db.query(BusinessAgentTeam).filter(BusinessAgentTeam.business_id == business.id).all()
    by_slug = {row.team_slug: row for row in existing}

    for slug in desired:
        row = by_slug.get(slug)
        if row is None:
            db.add(BusinessAgentTeam(
                business_id=business.id,
                team_slug=slug,
                enabled=True,
                source="plan",
            ))
        elif row.source == "plan":
            row.enabled = True

    for slug, row in by_slug.items():
        if row.source == "plan" and slug not in desired:
            row.enabled = False


def _business_team_slugs(db: Session, business_id: str) -> list[str]:
    return [
        row.team_slug for row in
        db.query(BusinessAgentTeam)
          .filter(BusinessAgentTeam.business_id == business_id, BusinessAgentTeam.enabled == True)
          .all()
    ]


# ──────────────────────────────────────────────────────────────────────────────
# HEALTH
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/")
async def root():
    return {"message": "Pulse Locale PME API v2", "docs": "/docs"}

@app.get("/status")
async def get_status():
    return {"status": "Ready"}

@app.get("/admin/status")
async def get_admin_status():
    """Détail de configuration (clés API présentes) réservé au cockpit."""
    return {
        "status": "Ready",
        "build_sha": os.getenv("APP_BUILD_SHA", "dev"),
        "scoring_engine": os.getenv("SCORING_ENGINE", "opportunity_v1"),
        "api_keys": {
            "gemini": bool(os.getenv("GEMINI_API_KEY")),
            "mistral": bool(os.getenv("MISTRAL_API_KEY")),
            "google_maps": bool(os.getenv("GOOGLE_MAPS_API_KEY")),
            "vercel": bool(os.getenv("VERCEL_API_TOKEN")),
            "pappers": bool(os.getenv("PAPPERS_API_KEY")),
            "perplexity": bool(os.getenv("PERPLEXITY_API_KEY")),
            "stripe": bool(os.getenv("STRIPE_SECRET_KEY")),
        }
    }

_PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"}
_PHOTO_MAX_BYTES = 10 * 1024 * 1024
_photo_limiter = None


@app.get("/photo")
async def photo_proxy(url: str, request: Request):
    """Relais de photos (Places, Unsplash, Fal). Hôtes validés exactement ; clé Google ajoutée côté serveur.

    Sécurité : seules des images matricielles sont renvoyées (jamais HTML ni SVG), avec nosniff et une
    CSP qui interdit tout script ; redirections suivies uniquement vers des hôtes d'images connus ;
    taille plafonnée ; débit limité par IP (coût de l'API Places et disponibilité de l'instance).
    """
    global _photo_limiter
    import requests as req_lib
    from backend.services.photo_proxy import strip_api_key, upstream_headers, validate_photo_url, validate_redirect_url
    from backend.services.web_security import RateLimiter, client_ip
    if _photo_limiter is None:
        _photo_limiter = RateLimiter(max_hits=120, window_s=60)
    if _photo_limiter.hit(client_ip(request)):
        raise HTTPException(status_code=429, detail="Trop de requêtes.")
    url = strip_api_key(url)
    allowed, reason = validate_photo_url(url)
    if not allowed:
        raise HTTPException(status_code=403, detail=f"URL non autorisée ({reason})")

    def fetch():
        current = url
        for _ in range(4):
            r = req_lib.get(current, headers=upstream_headers(current) if current == url else {},
                            timeout=10, allow_redirects=False, stream=True)
            if r.status_code in (301, 302, 303, 307, 308):
                nxt = r.headers.get("location", "")
                r.close()
                if not validate_redirect_url(nxt):
                    raise HTTPException(status_code=502, detail="Redirection amont non autorisée")
                current = nxt
                continue
            ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
            if r.status_code != 200 or ct not in _PHOTO_TYPES:
                r.close()
                raise HTTPException(status_code=502, detail="Réponse amont non autorisée")
            body = r.raw.read(_PHOTO_MAX_BYTES + 1, decode_content=True)
            r.close()
            if len(body) > _PHOTO_MAX_BYTES:
                raise HTTPException(status_code=502, detail="Image trop lourde")
            return body, ct
        raise HTTPException(status_code=502, detail="Trop de redirections")

    try:
        content, ct = await asyncio.to_thread(fetch)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="Image indisponible")
    return Response(content=content, media_type=ct,
                    headers={"Cache-Control": "public, max-age=86400",
                             "Access-Control-Allow-Origin": "*",
                             "X-Content-Type-Options": "nosniff",
                             "Content-Security-Policy": "default-src 'none'; sandbox"})

@app.get("/geocode")
async def geocode_address(address: str):
    """Convert a city name or postal code to lat/lng."""
    maps_service = GoogleMapsService()
    result = maps_service.geocode(address)
    if isinstance(result, dict) and "error" in result:
        # Fallback to Nominatim (no API key needed)
        try:
            import urllib.request
            url = f"https://nominatim.openstreetmap.org/search?q={urllib.parse.quote(address)}&format=json&limit=1"
            req = urllib.request.Request(url, headers={"User-Agent": "LocalPulse/2.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read())
            if data:
                return {"lat": float(data[0]["lat"]), "lng": float(data[0]["lon"]), "display": data[0].get("display_name", address)}
        except Exception:
            pass
        raise HTTPException(status_code=400, detail=f"Impossible de localiser : {address}")
    return result


# ──────────────────────────────────────────────────────────────────────────────
# SITE PREVIEW & CONFIG
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/preview/{business_id}")
async def preview_business(business_id: str, db: Session = Depends(get_db)):
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")
    if not b.generated_html:
        return HTMLResponse(
            "<html><body style='font-family:sans-serif;display:flex;align-items:center;"
            "justify-content:center;height:100vh;background:#0f172a;color:#94a3b8;'>"
            "<p>⏳ Génération en cours...</p></body></html>"
        )
    return HTMLResponse(content=b.generated_html)

@app.get("/sites/{business_id}/config")
async def get_site_config(business_id: str, db: Session = Depends(get_db)):
    """Return the structured JSON site config for the dynamic renderer."""
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")
    if not b.site_config:
        raise HTTPException(status_code=404, detail="No site config generated yet")
    config = b.site_config if isinstance(b.site_config, dict) else json.loads(b.site_config)
    # Overlay active feature flags from DB
    config["features"] = {
        "booking": b.features_booking_active,
        "menu": b.features_menu_active,
        "seo_blog": b.features_seo_blog_active,
        "gmb_reviews": b.features_gmb_reviews_sync,
    }
    config["plan_tier"] = b.plan_tier
    return config


# ──────────────────────────────────────────────────────────────────────────────
# SSE STREAM
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/stream/{business_id}")
async def stream_logs(business_id: str, request: Request):
    if business_id not in active_logs:
        active_logs[business_id] = asyncio.Queue()

    async def event_generator():
        q = active_logs[business_id]
        try:
            while True:
                if await request.is_disconnected():
                    break
                msg = await q.get()
                yield f"data: {json.dumps(msg)}\n\n"
                if msg.get("type") == "end":
                    break
        except asyncio.CancelledError:
            pass

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/businesses/{business_id}/logs")
async def get_agent_logs(business_id: str, since: int = 0):
    """Polling fallback for agent logs when SSE (Firebase CDN) is unavailable."""
    buf = log_buffers.get(business_id, {"entries": [], "finished": True})
    entries = buf["entries"]
    return {
        "logs": entries[since:],
        "total": len(entries),
        "finished": buf["finished"],
    }


# ──────────────────────────────────────────────────────────────────────────────
# BUSINESSES (Prospection CRM)
# ──────────────────────────────────────────────────────────────────────────────

def _score_input(data: dict) -> dict:
    """Normalise les données utilisées par les deux moteurs de score."""
    return {
        "website": data.get("website"),
        "rating": data.get("rating") or 0,
        "user_ratings_total": data.get("user_ratings_total") or 0,
        "photos": data.get("photos") or [],
        "category": data.get("category") or data.get("types") or [],
        "address": data.get("address") or data.get("formatted_address") or data.get("vicinity") or "",
        "business_phone": data.get("business_phone") or data.get("phone") or data.get("formatted_phone_number"),
        "owner_phone": data.get("owner_phone"),
        "owner_email": data.get("owner_email") or data.get("contact_email"),
    }


def calculate_potential_score(place_data: dict) -> float:
    """Compatibilité historique: Digital Health ramené sur 10."""
    scores = calculate_scores(_score_input(place_data), place_data.get("website_audit"))
    return round(scores["digital_health"]["score"] / 10.0, 1)


def score_breakdown_for(place_data: dict) -> dict:
    """Compatibilité UI: expose le détail du Digital Health."""
    return calculate_scores(_score_input(place_data), place_data.get("website_audit"))["digital_health"]


def _business_score_input(b: Business) -> dict:
    return _score_input({
        "website": b.website,
        "rating": b.rating,
        "user_ratings_total": b.user_ratings_total,
        "photos": b.photos or [],
        "category": b.category or [],
        "address": b.address,
        "business_phone": b.business_phone,
        "owner_phone": b.owner_phone,
        "owner_email": b.owner_email,
    })


def _refresh_scores(b: Business) -> dict:
    scores = calculate_scores(_business_score_input(b), b.website_audit)
    b.digital_health_score = scores["digital_health"]["score"]
    b.opportunity_score = scores["opportunity"]["score"]
    b.opportunity_breakdown = scores["opportunity"]
    # Legacy 0-10 conservé pour les anciennes vues / prompts.
    b.potential_score = round(b.digital_health_score / 10.0, 1)
    return scores


def _biz_to_dict(b: Business) -> dict:
    scores = calculate_scores(_business_score_input(b), b.website_audit)
    # Toujours recalculé : le barème peut évoluer (fiche Google, SEO, AEO, GEO)
    # et l'en-tête doit rester cohérent avec le détail affiché.
    digital = float(scores["digital_health"]["score"])
    opportunity = float(scores["opportunity"]["score"])
    opportunity_breakdown = scores["opportunity"]

    return {
        "id": b.id, "name": b.name, "address": b.address,
        "latitude": b.latitude, "longitude": b.longitude,
        "rating": b.rating, "user_ratings_total": b.user_ratings_total,
        "status": b.status,
        # Legacy + Run 1
        "potential_score": round(digital / 10.0, 1),
        "digital_health_score": round(digital, 1),
        "opportunity_score": round(opportunity, 1),
        "opportunity_label": opportunity_breakdown.get("label") if isinstance(opportunity_breakdown, dict) else None,
        "opportunity_breakdown": opportunity_breakdown,
        "digital_health_breakdown": scores["digital_health"],
        "score_breakdown": scores["digital_health"],
        "website": b.website,
        "business_phone": b.business_phone,
        "website_audit": b.website_audit,
        "website_audit_status": b.website_audit_status,
        "template": b.template,
        "email_status": b.email_status, "generated_copy": b.generated_copy,
        "deployment_url": b.deployment_url,
        "generated_html": bool(b.generated_html),
        "category": b.category or [],
        # Offre / client
        "plan_tier": b.plan_tier, "subscription_status": b.subscription_status,
        "mrr_value": b.mrr_value or 0,
        "custom_domain": b.custom_domain, "domain_ssl_active": b.domain_ssl_active,
        "features_booking_active": b.features_booking_active,
        "features_menu_active": b.features_menu_active,
        "features_click_collect_active": b.features_click_collect_active,
        "features_chatbot_active": b.features_chatbot_active,
        "features_seo_blog_active": b.features_seo_blog_active,
        "features_gmb_reviews_sync": b.features_gmb_reviews_sync,
        "features_multilang_active": b.features_multilang_active,
        "seo_score": b.seo_score or 0, "keywords_tracked": b.keywords_tracked,
        # Enrichissement prospect
        "owner_first_name": b.owner_first_name, "owner_last_name": b.owner_last_name,
        "owner_role": b.owner_role, "siren": b.siren,
        "owner_email": b.owner_email, "owner_phone": b.owner_phone,
        "legal_form": b.legal_form,
        "company_creation_date": b.company_creation_date,
        "employee_range": b.employee_range,
        "enrichment_status": b.enrichment_status,
        "enrichment_details": b.enrichment_details,
        "contact_confidence": b.contact_confidence or 0,
        # CRM
        "crm_stage": b.crm_stage, "crm_notes": b.crm_notes,
        "next_contact_at": b.next_contact_at.isoformat() if b.next_contact_at else None,
        "priority": b.priority, "deal_value": b.deal_value or 0,
        "last_contacted_at": b.last_contacted_at.isoformat() if b.last_contacted_at else None,
        # Supervision
        "monitoring": b.monitoring,
        "updated_at": b.updated_at.isoformat() if b.updated_at else None,
        "client_signed_at": b.client_signed_at.isoformat() if b.client_signed_at else None,
        "onboarding_status": b.onboarding_status,
        "onboarding_completeness": b.onboarding_completeness or 0,
    }


@app.post("/scan")
async def scan_local_businesses(lat: float, lng: float, background_tasks: BackgroundTasks, radius: int = 500,
                                metier: str | None = None, db: Session = Depends(get_db)):
    maps_service = GoogleMapsService()
    results = None
    discovered = False
    metier = (metier or "").strip()[:80] or None
    if metier:
        # Recherche ciblée sur le métier choisi : pas de repli « tous commerces »,
        # qui renverrait des résultats hors sujet.
        try:
            results = await asyncio.to_thread(discover_artisans, lat, lng, radius, None, None, metier)
            discovered = True
        except Exception as exc:
            print(f"Recherche métier « {metier} » en échec : {exc}")
            raise HTTPException(status_code=400, detail=f"Recherche « {metier} » impossible : {exc}")
    elif discovery_enabled():
        try:
            results = discover_artisans(lat, lng, radius)
            discovered = True
        except Exception as exc:
            print(f"Découverte artisans en échec, repli searchNearby : {exc}")
    if results is None:
        results = maps_service.search_nearby_businesses(lat, lng, radius)

    # Fallback to Apify when Google Maps API is unavailable or returns an error
    using_apify = False
    if isinstance(results, dict) and "error" in results:
        apify_service = ApifyMapsService()
        if apify_service._available():
            print(f"⚡ Fallback Apify Maps (raison: {results['error']})")
            results = apify_service.search_nearby_businesses(lat, lng, radius)
            using_apify = True
        if isinstance(results, dict) and "error" in results:
            raise HTTPException(status_code=400, detail=results["error"])

    # Place Details used to be fetched sequentially (up to 20 HTTP calls),
    # which could make the scan look broken on mobile. Fetch them concurrently
    # and keep a fast fallback when a detail request fails.
    details_by_id = {}
    if isinstance(results, list) and results:
        async def _fetch_place_details(place):
            place_id = (place or {}).get("place_id")
            if not place_id or str(place_id).startswith("apify_"):
                return None, {}
            try:
                details = await asyncio.wait_for(
                    asyncio.to_thread(maps_service.get_business_details, place_id),
                    timeout=10,
                )
                if not isinstance(details, dict) or "error" in details:
                    details = {}
                return place_id, details
            except Exception as exc:
                print(f"Place Details {place_id} skipped: {exc}")
                return place_id, {}

        detail_rows = await asyncio.gather(
            # Découverte par métier : contacts pour tous les lieux (plafond 200) ; sinon 20.
            *[_fetch_place_details(place) for place in results[: (200 if discovered else 20)]],
            return_exceptions=False,
        )
        details_by_id = {pid: data for pid, data in detail_rows if pid}

    businesses = []
    skipped_invalid = 0
    for place in results:
        if not isinstance(place, dict):
            skipped_invalid += 1
            continue

        place_id = place.get("place_id")
        if not place_id:
            skipped_invalid += 1
            continue

        # Apify may provide a real Google Place ID. Enrich it through Google
        # Details; synthetic Apify IDs retain only the source's known fields.
        details = details_by_id.get(place_id, {})
        if not details:
            details = {
                "website": place.get("website", ""),
                "types": place.get("types", []),
                "formatted_phone_number": place.get("phone", ""),
                "photos": place.get("photos", []),
            }

        photos_list = details.get("photos") or []
        score_data = {
            "website": details.get("website") or place.get("website"),
            "rating": place.get("rating", 0),
            "user_ratings_total": place.get("user_ratings_total", 0),
            "photos": photos_list,
            "category": details.get("types") or place.get("types") or place.get("category") or [],
            "address": place.get("vicinity") or details.get("formatted_address") or "",
            "business_phone": details.get("formatted_phone_number") or place.get("phone") or place.get("phoneUnformatted"),
        }
        scores = calculate_scores(score_data)
        potential = round(scores["digital_health"]["score"] / 10.0, 1)
        breakdown = scores["digital_health"]
        opportunity = scores["opportunity"]

        location = (place.get("geometry") or {}).get("location") or {}
        lat_val = location.get("lat")
        lng_val = location.get("lng")
        if lat_val is None or lng_val is None:
            skipped_invalid += 1
            continue

        b = db.query(Business).filter(Business.id == place_id).first()
        if not b:
            b = Business(
                id=place_id, name=place.get("name") or "Commerce",
                address=place.get("vicinity"),
                latitude=lat_val, longitude=lng_val,
                rating=place.get("rating"), user_ratings_total=place.get("user_ratings_total"),
                website=details.get("website") or place.get("website"),
                business_phone=score_data.get("business_phone"),
                photos=photos_list,
                category=score_data.get("category") or [],
                potential_score=potential,
                digital_health_score=scores["digital_health"]["score"],
                opportunity_score=opportunity["score"],
                opportunity_breakdown=opportunity,
            )
            db.add(b)
        else:
            b.potential_score = potential
            b.digital_health_score = scores["digital_health"]["score"]
            b.opportunity_score = opportunity["score"]
            b.opportunity_breakdown = opportunity
            b.website = details.get("website") or place.get("website") or b.website
            b.rating = place.get("rating") if place.get("rating") is not None else b.rating
            b.user_ratings_total = place.get("user_ratings_total") if place.get("user_ratings_total") is not None else b.user_ratings_total
            b.address = place.get("vicinity") or b.address
            b.business_phone = score_data.get("business_phone") or b.business_phone
            b.photos = photos_list or b.photos
            b.category = score_data.get("category") or b.category
            b.latitude = lat_val
            b.longitude = lng_val

        # Recalcule depuis l'objet complet: conserve les coordonnées déjà enrichies.
        final_scores = _refresh_scores(b)
        breakdown = final_scores["digital_health"]
        opportunity = final_scores["opportunity"]

        businesses.append({"id": b.id, "name": b.name, "address": b.address,
                            "latitude": b.latitude, "longitude": b.longitude,
                            "rating": b.rating, "user_ratings_total": b.user_ratings_total,
                            "potential_score": b.potential_score,
                            "digital_health_score": b.digital_health_score,
                            "opportunity_score": b.opportunity_score,
                            "opportunity_label": opportunity.get("label"),
                            "opportunity_breakdown": opportunity,
                            "status": b.status, "website": b.website,
                            "business_phone": b.business_phone,
                            "score_breakdown": breakdown})
    db.commit()

    # Les prospects sont maintenant ordonnés par probabilité d'intérêt commercial.
    businesses.sort(key=lambda item: item.get("opportunity_score") or 0, reverse=True)

    # Audit automatique et non bloquant des meilleurs prospects ayant déjà un site.
    if os.getenv("AUTO_AUDIT_ENABLED", "true").lower() == "true":
        top_n = max(0, min(20, int(os.getenv("AUTO_AUDIT_TOP_N", "5"))))
        audit_ids = [x["id"] for x in businesses if x.get("website")][:top_n]
        if audit_ids:
            background_tasks.add_task(_background_audit_businesses, audit_ids)

    return {
        "count": len(businesses),
        "businesses": businesses,
        "source": "apify" if using_apify else "google",
        "skipped_invalid": skipped_invalid,
    }

@app.get("/businesses")
async def list_businesses(db: Session = Depends(get_db)):
    # Priorité commerciale décroissante. Les anciens enregistrements à score nul
    # restent compatibles grâce au recalcul dynamique de _biz_to_dict.
    rows = db.query(Business).order_by(Business.opportunity_score.desc(), Business.potential_score.asc()).all()
    payload = [_biz_to_dict(b) for b in rows]
    payload.sort(key=lambda item: item.get("opportunity_score") or 0, reverse=True)
    return payload

@app.get("/businesses/{business_id}")
async def get_business_detail(business_id: str, db: Session = Depends(get_db)):
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        # Business may have been scanned by another Cloud Run instance (per-instance SQLite).
        # Reconstruct from Google Maps API for standard Places IDs.
        if not business_id.startswith("apify_") and len(business_id) > 10:
            try:
                maps_service = GoogleMapsService()
                details = maps_service.get_business_details(business_id)
                if isinstance(details, dict) and "error" not in details and details.get("name"):
                    loc = details.get("geometry", {}).get("location", {})
                    b = Business(
                        id=business_id,
                        name=details.get("name", "Commerce"),
                        address=details.get("formatted_address", ""),
                        latitude=loc.get("lat"),
                        longitude=loc.get("lng"),
                        rating=details.get("rating", 0.0),
                        user_ratings_total=details.get("user_ratings_total", 0),
                        website=details.get("website"),
                        business_phone=details.get("formatted_phone_number"),
                        category=details.get("types") or [],
                        status="scanned"
                    )
                    _refresh_scores(b)
                    db.add(b)
                    db.commit()
                    db.refresh(b)
                else:
                    raise HTTPException(status_code=404, detail="Not found")
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(status_code=404, detail="Not found")
        else:
            raise HTTPException(status_code=404, detail="Not found")
    return _biz_to_dict(b)

@app.patch("/businesses/{business_id}")
async def update_business(business_id: str, data: dict, db: Session = Depends(get_db)):
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b: raise HTTPException(status_code=404, detail="Not found")
    for key, value in data.items():
        if hasattr(b, key):
            setattr(b, key, value)
    db.commit()
    return _biz_to_dict(b)



@app.get("/businesses/{business_id}/onboarding")
async def get_business_onboarding(business_id: str, db: Session = Depends(get_db)):
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b: raise HTTPException(status_code=404, detail="Not found")
    profile = b.client_profile if isinstance(b.client_profile, dict) else empty_profile(b)
    progress = onboarding_progress(profile, b.plan_tier or "starter")
    return {"business_id": b.id, "plan_tier": b.plan_tier, "profile": profile, "progress": progress, "status": b.onboarding_status}

@app.put("/businesses/{business_id}/onboarding")
async def update_business_onboarding(business_id: str, data: dict, db: Session = Depends(get_db)):
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b: raise HTTPException(status_code=404, detail="Not found")
    profile = merge_profile(b, data.get("profile") or data, source=data.get("source") or "client_onboarding")
    b.client_profile = profile
    flag_modified(b, "client_profile")  # merge_profile modifie le dict en place
    progress = onboarding_progress(profile, b.plan_tier or "starter")
    b.onboarding_completeness = progress["percent"]
    b.onboarding_status = "complete" if progress["complete"] else "in_progress"
    b.onboarding_updated_at = datetime.datetime.utcnow()
    db.commit()
    return {"profile": profile, "progress": progress, "status": b.onboarding_status}

@app.get("/client/onboarding/{token}")
async def public_onboarding(token: str, db: Session = Depends(get_db)):
    b = db.query(Business).filter(Business.onboarding_token == token).first()
    if not b: raise HTTPException(status_code=404, detail="Lien d'onboarding invalide")
    profile = b.client_profile if isinstance(b.client_profile, dict) else empty_profile(b)
    return {"business_id": b.id, "business_name": b.name, "plan_tier": b.plan_tier, "profile": profile, "progress": onboarding_progress(profile, b.plan_tier or "starter")}

@app.put("/client/onboarding/{token}")
async def public_update_onboarding(token: str, data: dict, db: Session = Depends(get_db)):
    b = db.query(Business).filter(Business.onboarding_token == token).first()
    if not b: raise HTTPException(status_code=404, detail="Lien d'onboarding invalide")
    from backend.services.client_onboarding import sanitize_profile_input
    try:
        incoming = sanitize_profile_input(data.get("profile") or data)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    profile = merge_profile(b, incoming, source="client_onboarding")
    b.client_profile = profile
    flag_modified(b, "client_profile")  # merge_profile modifie le dict en place
    progress = onboarding_progress(profile, b.plan_tier or "starter")
    b.onboarding_completeness = progress["percent"]
    b.onboarding_status = "complete" if progress["complete"] else "in_progress"
    b.onboarding_updated_at = datetime.datetime.utcnow()
    db.commit()
    return {"profile": profile, "progress": progress, "status": b.onboarding_status}

def _audit_business_record(b: Business) -> dict:
    """Audit un prospect et recalcule immédiatement les deux scores."""
    if not b.website:
        report = audit_website("")
        b.website_audit = report
        b.website_audit_status = report.get("status", "no_website")
        _refresh_scores(b)
        return report

    report = audit_website(b.website)
    b.website_audit = report
    b.website_audit_status = report.get("status", "error")
    _refresh_scores(b)
    return report


def _background_audit_businesses(business_ids: list[str]):
    """Tâche post-scan: audite les meilleurs sites sans ralentir la carte."""
    from backend.models.database import SessionLocal
    local_db = SessionLocal()
    try:
        for bid in business_ids:
            b = local_db.query(Business).filter(Business.id == bid).first()
            if not b or not b.website:
                continue
            try:
                _audit_business_record(b)
                local_db.commit()
            except Exception as exc:
                print(f"Auto audit {bid} failed: {exc}")
                b.website_audit_status = "error"
                local_db.commit()
    finally:
        local_db.close()


@app.post("/businesses/{business_id}/audit-site")
async def audit_business_site(business_id: str, db: Session = Depends(get_db)):
    """Audit technique/SEO/conversion du site existant + recalcul Opportunity Score."""
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")
    report = await asyncio.to_thread(audit_website, b.website or "")
    b.website_audit = report
    b.website_audit_status = report.get("status", "error")
    _refresh_scores(b)
    db.commit()
    db.refresh(b)
    return {
        "id": b.id,
        "website_audit": report,
        "digital_health_score": b.digital_health_score,
        "opportunity_score": b.opportunity_score,
        "opportunity_breakdown": b.opportunity_breakdown,
    }


# ──────────────────────────────────────────────────────────────────────────────
# ORCHESTRATION & DEPLOY
# ──────────────────────────────────────────────────────────────────────────────


@app.get("/businesses/{business_id}/social-media")
async def get_business_social_media(business_id: str, db: Session = Depends(get_db)):
    """Accounts linked by the official website and unapproved Apify photo candidates."""
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")
    from backend.services.social_media_photos import discover_social_media
    result = await asyncio.to_thread(discover_social_media, b.website or "")
    return {"business_id": b.id, "business_name": b.name, **result}

@app.post("/orchestrate/{business_id}")
async def start_orchestration(business_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    b = db.query(Business).filter(Business.id == business_id).first()
    if b and b.status == "processing":
        return {"status": "Already processing"}
    if b:
        b.status = "processing"
        db.commit()
    active_logs[business_id] = asyncio.Queue()

    async def run_orchestration_task(bid: str):
        from .models.database import SessionLocal
        new_db = SessionLocal()
        # Init polling buffer
        log_buffers[bid] = {"entries": [], "finished": False}
        try:
            biz = new_db.query(Business).filter(Business.id == bid).first()
            maps_service = GoogleMapsService()
            if bid.startswith("apify_"):
                raise ValueError(
                    "Cette fiche Apify n'a pas d'identifiant Google Places vérifiable. "
                    "Impossible de générer un site fiable : sélectionner une fiche Google "
                    "ou enrichir l'établissement avant de continuer."
                )
            details = maps_service.get_business_details(bid)
            if not isinstance(details, dict) or details.get("error"):
                raise ValueError(
                    "Impossible de vérifier la fiche Google de ce commerce : "
                    + str(details.get("error", "réponse invalide") if isinstance(details, dict) else "réponse invalide")
                )
            # Never generate a site for an unidentified business. In particular,
            # an Apify synthetic ID cannot be passed to the Google Places API.
            verified_name = (details.get("name") or "").strip()
            if not verified_name:
                raise ValueError("Fiche établissement non identifiée : génération annulée.")
            if biz and biz.name and biz.name.strip().casefold() != verified_name.casefold():
                raise ValueError(
                    "La fiche Google ne correspond pas au commerce sélectionné : "
                    "génération annulée pour éviter un site hors sujet."
                )
            if not biz:
                biz = Business(id=bid, name=verified_name,
                               address=details.get("formatted_address", ""),
                               rating=details.get("rating", 0.0),
                               potential_score=calculate_potential_score(details), status="processing")
                new_db.add(biz)

            if isinstance(details, dict) and "error" in details:
                details = {}
            # Refresh only verified fields; missing API fields must never erase
            # the identity, category, photos or website saved during the scan.
            biz.name = verified_name
            biz.address = details.get("formatted_address") or biz.address
            biz.rating = details.get("rating") if details.get("rating") is not None else biz.rating
            biz.user_ratings_total = details.get("user_ratings_total") if details.get("user_ratings_total") is not None else biz.user_ratings_total
            biz.photos = details.get("photos") or biz.photos or []
            biz.website = details.get("website") or biz.website
            biz.business_phone = details.get("formatted_phone_number") or biz.business_phone
            biz.category = details.get("types") or biz.category or []
            _refresh_scores(biz)
            new_db.commit()

            # Phase -1 — Collecte des contenus publics (Facebook / Instagram) avant toute génération.
            def _collect_log(msg):
                log_buffers[bid]["entries"].append({"agent": "Collecteur", "message": msg, "type": "chat"})
            await _collect_web_assets(new_db, biz, log=_collect_log)

            business_data = {
                "name": biz.name, "address": biz.address, "rating": biz.rating,
                "phone": biz.business_phone or "",
                "user_ratings_total": biz.user_ratings_total or 0,
                "business_id": bid, "types": biz.category or [],
                "photos": biz.photos or [],
                "reviews": details.get("reviews", []),
                "website": biz.website or "",
                # Infos et médias déposés par le client dans son espace : prioritaires à la génération.
                "client_profile": biz.client_profile if isinstance(biz.client_profile, dict) else {},
                "owner_first_name": biz.owner_first_name or "",
            }
            manager = LocalPulseManager(business_data, log_queue=active_logs.get(bid))
            manager.log_buffer = log_buffers[bid]["entries"]  # attach polling buffer

            # Comptes et photos trouvés par la collecte (Phase -1) : les photos restent
            # « à valider » par le client et ne sont JAMAIS utilisées avant son accord.
            from backend.client_space_api import social_media_report
            social_media = social_media_report(new_db, biz)

            # Phase 0 — Design brief FIRST (before investigation)
            design_brief = await asyncio.to_thread(manager.run_design_crew)
            biz.site_config = design_brief
            new_db.commit()

            # Phase 1 — Investigation + Copywriting + Photos
            prep_result = await asyncio.to_thread(manager.run_prep_crew)
            biz.generated_copy = {
                **{k: prep_result.get(k, "") for k in ["report", "copywriting", "ai_photos", "design"]},
                "social_media": social_media,
            }
            new_db.commit()

            build_result = await asyncio.to_thread(manager.run_build_crew, prep_result)

            biz.generated_html = build_result.get("html", "")
            # Store JSON config if produced
            if build_result.get("site_config"):
                biz.site_config = build_result["site_config"]
            biz.generated_copy = {**biz.generated_copy, "email": build_result.get("email", "")}
            biz.status = "pending_validation"
            new_db.commit()

            if bid in active_logs:
                await active_logs[bid].put({"type": "chat", "agent": "Système",
                    "message": "✅ Site généré ! Onglet **Aperçu** pour valider avant déploiement."})
                await active_logs[bid].put({"type": "end"})
                del active_logs[bid]
            if bid in log_buffers:
                log_buffers[bid]["entries"].append({"type": "end", "agent": "Système",
                    "message": "✅ Site généré ! Onglet Aperçu pour valider."})
                log_buffers[bid]["finished"] = True
            if manager.redis_client:
                manager.redis_client.set(f"status:{bid}", "👀 En attente de validation...")

        except Exception as e:
            import traceback; traceback.print_exc()
            try:
                err_db = SessionLocal(); tbiz = err_db.query(Business).filter(Business.id == bid).first()
                if tbiz: tbiz.status = "error"; err_db.commit(); err_db.close()
            except Exception: pass
            if bid in active_logs:
                await active_logs[bid].put({"type": "error", "message": str(e)})
                await active_logs[bid].put({"type": "end"})
                del active_logs[bid]
            if bid in log_buffers:
                log_buffers[bid]["entries"].append({"type": "error", "message": str(e)})
                log_buffers[bid]["finished"] = True
        finally:
            new_db.close()

    background_tasks.add_task(run_orchestration_task, business_id)
    return {"status": "Processing Started"}

# ──────────────────────────────────────────────────────────────────────────────
# PARTIAL REGENERATION
# ──────────────────────────────────────────────────────────────────────────────

WEB_ASSETS_MAX_AGE_DAYS = 30


def _web_assets_fresh(biz) -> bool:
    profile = biz.client_profile if isinstance(biz.client_profile, dict) else {}
    at = (profile.get("web_collected") or {}).get("collected_at") or ""
    try:
        when = datetime.datetime.fromisoformat(at.rstrip("Z"))
    except ValueError:
        return False
    return (datetime.datetime.utcnow() - when).days < WEB_ASSETS_MAX_AGE_DAYS


async def _collect_web_assets(db, biz, log=print, force: bool = False) -> dict:
    """Récupère logo, photos et carte sur Facebook / Instagram et les range dans les médias client.
    Ne bloque jamais la génération : en cas d'échec, on continue avec les autres sources."""
    if not force and _web_assets_fresh(biz):
        return (biz.client_profile or {}).get("web_collected", {}).get("pending", {})
    if not os.getenv("APIFY_TOKEN"):
        log("ℹ️ APIFY_TOKEN absent : collecte Facebook / Instagram ignorée.")
        return {}
    try:
        from backend.services.asset_collector import collect_assets
        from backend.client_space_api import store_collected_assets
        profile = biz.client_profile if isinstance(biz.client_profile, dict) else empty_profile(biz)
        if not isinstance(biz.client_profile, dict):
            biz.client_profile = profile
        result = await asyncio.to_thread(collect_assets, biz.name, biz.address or "", biz.website or "",
                                         profile.get("social") or {}, log)
        stored = store_collected_assets(db, biz, result)
        db.commit()
        return stored
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log(f"⚠️ Collecte web impossible ({e}) — on continue avec Google.")
        return {}


def _business_data_from_db(biz, details: dict) -> dict:
    public_base = (os.getenv("PUBLIC_BASE_URL") or os.getenv("FRONTEND_URL") or "https://pme-local-pulse.web.app").rstrip("/")
    bid = urllib.parse.quote(str(biz.id), safe="")
    return {
        "name": biz.name, "address": biz.address, "rating": biz.rating,
        "phone": details.get("formatted_phone_number", "") or biz.business_phone or "",
        "user_ratings_total": details.get("user_ratings_total", 0) or biz.user_ratings_total or 0,
        "business_id": biz.id, "types": biz.category or [],
        "latitude": biz.latitude, "longitude": biz.longitude,
        "photos": biz.photos or [],
        "reviews": details.get("reviews", []),
        "website": details.get("website", "") or biz.website or "",
        "potential_score": biz.potential_score or 0,
        "digital_health_score": biz.digital_health_score or 0,
        "opportunity_score": biz.opportunity_score or 0,
        "website_audit": biz.website_audit or {},
        "owner_first_name": biz.owner_first_name or "",
        "deployment_url": biz.deployment_url or "",
        "payment_links": {
            "starter": f"{public_base}/buy/{bid}/starter",
            "pro": f"{public_base}/buy/{bid}/pro",
            "elite": f"{public_base}/buy/{bid}/elite",
        },
        "plan_catalog": public_plan_catalog(),
        "client_profile": biz.client_profile if isinstance(biz.client_profile, dict) else empty_profile(biz),
        "onboarding_status": biz.onboarding_status,
        "onboarding_completeness": biz.onboarding_completeness or 0,
    }


@app.post("/businesses/{business_id}/regenerate/email")
async def regenerate_email(business_id: str, db: Session = Depends(get_db)):
    """Synchronous: regenerates only the email and returns it immediately."""
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")

    copy_data = b.generated_copy or {}
    if isinstance(copy_data, str):
        try: copy_data = json.loads(copy_data)
        except: copy_data = {}

    maps_service = GoogleMapsService()
    details = maps_service.get_business_details(business_id)
    if isinstance(details, dict) and "error" in details:
        details = {}

    business_data = _business_data_from_db(b, details)
    manager = LocalPulseManager(business_data)

    prep_data = {
        "report": copy_data.get("report", ""),
        "copywriting": copy_data.get("copywriting", ""),
    }
    if getattr(b, "do_not_contact", False):
        raise HTTPException(status_code=409, detail="Ce commerce a demandé à ne plus être contacté (opposition à la prospection).")
    email_text = await asyncio.to_thread(manager.run_email_only, prep_data)

    copy_data["email"] = email_text
    b.generated_copy = copy_data
    db.commit()
    return {"email": email_text}


def _apply_client_content(biz: Business) -> dict:
    """Place les photos et le logo du client dans le site déjà généré, sans IA.

    Utilisé par le bouton du cockpit, avant chaque déploiement, et en secours quand la
    régénération par l'IA échoue. Ne modifie rien si le client n'a déposé ni photo ni logo.
    """
    from backend.agents.manager import client_assets, enforce_client_logo, enforce_client_photos

    html = biz.generated_html or ""
    profile = biz.client_profile if isinstance(biz.client_profile, dict) else {}
    assets = client_assets({"client_profile": profile})
    if not html or not (assets["photos"] or assets["logo"]):
        return {"photos_placed": 0, "logo_added": False, "changed": False}
    new_html, placed = enforce_client_photos(html, assets["photos"], assets["logo"])
    name = (assets["info"].get("name") or biz.name or "")
    with_logo = enforce_client_logo(new_html, assets["logo"], name)
    logo_added = with_logo != new_html
    if with_logo != html:
        biz.generated_html = with_logo
    return {"photos_placed": placed, "logo_added": logo_added, "changed": with_logo != html,
            "client_photos": len(assets["photos"])}


@app.post("/businesses/{business_id}/apply-client-content")
async def apply_client_content(business_id: str, db: Session = Depends(get_db)):
    """Bouton du cockpit : photos et logo du client appliqués tout de suite au site."""
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")
    if not b.generated_html:
        raise HTTPException(status_code=409, detail="Aucun site généré pour ce prospect.")
    result = _apply_client_content(b)
    db.commit()
    return result


@app.post("/businesses/{business_id}/regenerate/site")
async def regenerate_site(business_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Background: rebuilds HTML from existing prep_data (keeps analysis/copy)."""
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")
    if b.status == "processing":
        return {"status": "Already processing"}

    prev_status = b.status
    b.status = "processing"
    db.commit()
    active_logs[business_id] = asyncio.Queue()

    async def _regen_site(bid: str, old_status: str):
        from .models.database import SessionLocal
        new_db = SessionLocal()
        log_buffers[bid] = {"entries": [], "finished": False}
        try:
            biz = new_db.query(Business).filter(Business.id == bid).first()
            copy_data = biz.generated_copy or {}
            if isinstance(copy_data, str):
                try: copy_data = json.loads(copy_data)
                except: copy_data = {}

            maps_service = GoogleMapsService()
            details = maps_service.get_business_details(bid)
            if isinstance(details, dict) and "error" in details:
                details = {}

            biz.photos   = details.get("photos", []) or biz.photos
            biz.website  = details.get("website") or biz.website
            biz.category = details.get("types", []) or biz.category
            new_db.commit()

            business_data = _business_data_from_db(biz, details)
            manager = LocalPulseManager(business_data, log_queue=active_logs.get(bid))
            manager.log_buffer = log_buffers[bid]["entries"]

            if biz.site_config:
                design = biz.site_config if isinstance(biz.site_config, dict) else json.loads(biz.site_config)
                manager.design_brief = design

            prep_data = {
                "report": copy_data.get("report", ""),
                "copywriting": copy_data.get("copywriting", ""),
                "ai_photos": copy_data.get("ai_photos", ""),
                "design": copy_data.get("design", ""),
            }

            build_result = await asyncio.to_thread(manager.run_build_crew, prep_data)
            biz.generated_html = build_result.get("html", "")
            biz.generated_copy = {**copy_data, "email": build_result.get("email", copy_data.get("email", ""))}
            biz.status = "pending_validation"
            new_db.commit()

            msg = "✅ Site régénéré ! Onglet **Aperçu** pour valider."
            if bid in active_logs:
                await active_logs[bid].put({"type": "chat", "agent": "Système", "message": msg})
                await active_logs[bid].put({"type": "end"})
                del active_logs[bid]
            if bid in log_buffers:
                log_buffers[bid]["entries"].append({"type": "end", "agent": "Système", "message": msg})
                log_buffers[bid]["finished"] = True
        except Exception as e:
            import traceback; traceback.print_exc()
            fallback = ""
            try:
                err_db = SessionLocal()
                tbiz = err_db.query(Business).filter(Business.id == bid).first()
                if tbiz:
                    tbiz.status = old_status
                    # L'IA a échoué : on applique au moins les photos et le logo du client au site existant.
                    applied = _apply_client_content(tbiz)
                    if applied.get("changed"):
                        fallback = (f" — photos du client appliquées au site existant "
                                    f"({applied['photos_placed']} photo(s){', logo ajouté' if applied['logo_added'] else ''}).")
                    err_db.commit()
                err_db.close()
            except Exception: pass
            e = RuntimeError(f"Régénération par l'IA impossible : {e}{fallback}")
            if bid in active_logs:
                await active_logs[bid].put({"type": "error", "message": str(e)})
                await active_logs[bid].put({"type": "end"})
                del active_logs[bid]
            if bid in log_buffers:
                log_buffers[bid]["entries"].append({"type": "error", "message": str(e)})
                log_buffers[bid]["finished"] = True
        finally:
            new_db.close()

    background_tasks.add_task(_regen_site, business_id, prev_status)
    return {"status": "started"}


@app.post("/businesses/{business_id}/regenerate/copy")
async def regenerate_copy(business_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Background: re-runs the analysis + copywriting phase only."""
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")
    if b.status == "processing":
        return {"status": "Already processing"}

    prev_status = b.status
    b.status = "processing"
    db.commit()
    active_logs[business_id] = asyncio.Queue()

    async def _regen_copy(bid: str, old_status: str):
        from .models.database import SessionLocal
        new_db = SessionLocal()
        log_buffers[bid] = {"entries": [], "finished": False}
        try:
            biz = new_db.query(Business).filter(Business.id == bid).first()
            maps_service = GoogleMapsService()
            details = maps_service.get_business_details(bid)
            if isinstance(details, dict) and "error" in details:
                details = {}

            biz.photos   = details.get("photos", []) or biz.photos
            biz.website  = details.get("website") or biz.website
            biz.category = details.get("types", []) or biz.category
            new_db.commit()

            business_data = _business_data_from_db(biz, details)
            manager = LocalPulseManager(business_data, log_queue=active_logs.get(bid))
            manager.log_buffer = log_buffers[bid]["entries"]

            prep_result = await asyncio.to_thread(manager.run_prep_crew)

            old_copy = biz.generated_copy or {}
            if isinstance(old_copy, str):
                try: old_copy = json.loads(old_copy)
                except: old_copy = {}

            biz.generated_copy = {
                **old_copy,
                "report": prep_result.get("report", ""),
                "copywriting": prep_result.get("copywriting", ""),
                "design": prep_result.get("design", old_copy.get("design", "")),
            }
            biz.status = old_status
            new_db.commit()

            msg = "✅ Analyse & copy régénérés !"
            if bid in active_logs:
                await active_logs[bid].put({"type": "chat", "agent": "Système", "message": msg})
                await active_logs[bid].put({"type": "end"})
                del active_logs[bid]
            if bid in log_buffers:
                log_buffers[bid]["entries"].append({"type": "end", "agent": "Système", "message": msg})
                log_buffers[bid]["finished"] = True
        except Exception as e:
            import traceback; traceback.print_exc()
            try:
                err_db = SessionLocal()
                tbiz = err_db.query(Business).filter(Business.id == bid).first()
                if tbiz: tbiz.status = old_status; err_db.commit(); err_db.close()
            except Exception: pass
            if bid in active_logs:
                await active_logs[bid].put({"type": "error", "message": str(e)})
                await active_logs[bid].put({"type": "end"})
                del active_logs[bid]
            if bid in log_buffers:
                log_buffers[bid]["entries"].append({"type": "error", "message": str(e)})
                log_buffers[bid]["finished"] = True
        finally:
            new_db.close()

    background_tasks.add_task(_regen_copy, business_id, prev_status)
    return {"status": "started"}


# ──────────────────────────────────────────────────────────────────────────────
# VIDÉO DE PRÉSENTATION (onglet « Vidéo » du cockpit)
# ──────────────────────────────────────────────────────────────────────────────

VIDEO_STALE_AFTER = datetime.timedelta(minutes=15)


def _video_status(video) -> dict:
    if not video:
        return {"status": "none"}
    status = video.status
    # Génération interrompue (redémarrage du conteneur) : on permet de relancer.
    if status == "running" and video.updated_at and \
            datetime.datetime.utcnow() - video.updated_at > VIDEO_STALE_AFTER:
        status = "error"
    return {
        "status": status,
        "seconds": round(video.seconds or 0, 1),
        "size_kb": len(video.data) // 1024 if video.data else 0,
        "error": video.error if status == "error" else None,
        "updated_at": video.updated_at.isoformat() + "Z" if video.updated_at else None,
    }


def _save_video(db: Session, business_id: str, data: bytes, seconds: float) -> None:
    video = db.query(BusinessVideo).filter(BusinessVideo.business_id == business_id).first()
    if not video:
        video = BusinessVideo(business_id=business_id)
        db.add(video)
    video.status, video.data, video.seconds, video.error = "ready", data, seconds, None
    video.updated_at = datetime.datetime.utcnow()
    db.commit()


@app.get("/businesses/{business_id}/video/status")
async def video_status(business_id: str, db: Session = Depends(get_db)):
    video = db.query(BusinessVideo).filter(BusinessVideo.business_id == business_id).first()
    return _video_status(video)


_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")


def _mp4_response(data: bytes, range_header: str = "") -> Response:
    """MP4 avec prise en charge des requêtes Range (indispensable à Safari / iPhone)."""
    total = len(data)
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "public, max-age=3600"}
    m = _RANGE_RE.match((range_header or "").strip())
    if not m or (not m.group(1) and not m.group(2)):
        return Response(content=data, media_type="video/mp4", headers=headers)
    if m.group(1):
        start = int(m.group(1))
        end = min(int(m.group(2)), total - 1) if m.group(2) else total - 1
    else:  # « bytes=-500 » : les 500 derniers octets
        start, end = max(0, total - int(m.group(2))), total - 1
    if start >= total or start > end:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})
    headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    return Response(content=data[start:end + 1], status_code=206, media_type="video/mp4", headers=headers)


def _ready_video(db: Session, business_id: str):
    video = db.query(BusinessVideo).filter(BusinessVideo.business_id == business_id).first()
    return video if video and video.status == "ready" and video.data else None


@app.get("/presentation/{business_id}/video.mp4")
async def public_presentation_video(business_id: str, request: Request, db: Session = Depends(get_db)):
    """Vidéo de présentation publique, liée depuis l'email de prospection."""
    video = _ready_video(db, business_id)
    if not video:
        raise HTTPException(status_code=404, detail="Vidéo indisponible.")
    return _mp4_response(video.data, request.headers.get("range", ""))


@app.get("/presentation/{business_id}")
async def public_presentation_page(business_id: str, db: Session = Depends(get_db)):
    """Page publique qui lit la présentation vidéo (lien inséré dans l'email)."""
    import html as _html
    b = db.query(Business).filter(Business.id == business_id).first()
    video = _ready_video(db, business_id) if b else None
    if not b or not video:
        raise HTTPException(status_code=404, detail="Présentation introuvable.")
    from backend.agents.manager import display_business_name
    name = _html.escape(display_business_name(b.name or "") or "votre établissement")
    bid = urllib.parse.quote(str(b.id), safe="")
    demo = _html.escape(b.deployment_url or f"/demo/{bid}")
    seconds = round(video.seconds or 0)
    page = f"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Présentation vidéo — {name}</title>
<meta property="og:title" content="Présentation vidéo — {name}">
<style>
*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;background:#0b1424;color:#e2e8f0;
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;display:flex;flex-direction:column;
align-items:center;justify-content:center;padding:24px 16px;gap:20px;text-align:center}}
h1{{margin:0;font-size:clamp(20px,4vw,30px)}}p{{margin:0;color:#94a3b8}}
video{{width:100%;max-width:960px;border-radius:16px;background:#000;box-shadow:0 20px 60px rgba(0,0,0,.45)}}
a.cta{{display:inline-block;background:#00A896;color:#fff;text-decoration:none;font-weight:700;padding:14px 28px;border-radius:999px}}
small{{color:#64748b}}
</style></head><body>
<h1>Présentation vidéo pour {name}</h1>
<p>{seconds} secondes pour découvrir le site que nous avons préparé.</p>
<video controls playsinline preload="metadata" src="/presentation/{bid}/video.mp4"></video>
<a class="cta" href="{demo}">Voir le site de démonstration</a>
<small>Pulse Locale PME</small>
</body></html>"""
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@app.get("/businesses/{business_id}/video")
async def get_video(business_id: str, db: Session = Depends(get_db)):
    video = db.query(BusinessVideo).filter(BusinessVideo.business_id == business_id).first()
    if not video or video.status != "ready" or not video.data:
        raise HTTPException(status_code=404, detail="Aucune vidéo générée pour ce prospect.")
    return Response(content=video.data, media_type="video/mp4",
                    headers={"Cache-Control": "no-store"})


@app.post("/businesses/{business_id}/video")
async def generate_video(business_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")
    video = db.query(BusinessVideo).filter(BusinessVideo.business_id == business_id).first()
    if video and _video_status(video)["status"] == "running":
        return {"status": "running"}
    if not video:
        video = BusinessVideo(business_id=business_id)
        db.add(video)
    video.status, video.error = "running", None
    video.updated_at = datetime.datetime.utcnow()
    db.commit()

    async def do_render(bid: str):
        from .models.database import SessionLocal
        new_db = SessionLocal()
        try:
            biz = new_db.query(Business).filter(Business.id == bid).first()
            manager = LocalPulseManager(_business_data_from_db(biz, {}))
            data, seconds = await asyncio.to_thread(manager.render_motion_video, biz.generated_html or None)
            _save_video(new_db, bid, data, seconds)
        except Exception as exc:
            new_db.rollback()
            row = new_db.query(BusinessVideo).filter(BusinessVideo.business_id == bid).first()
            if row:
                row.status, row.error = "error", str(exc)[:500]
                row.updated_at = datetime.datetime.utcnow()
                new_db.commit()
        finally:
            new_db.close()

    background_tasks.add_task(do_render, business_id)
    return {"status": "running"}


@app.post("/deploy/{business_id}")
async def deploy_business(business_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    if not (os.getenv("VERCEL_API_TOKEN") or "").strip():
        raise HTTPException(
            status_code=503,
            detail="Déploiement Vercel indisponible : VERCEL_API_TOKEN absent du backend."
        )
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b: raise HTTPException(status_code=404, detail="Not found")
    if not b.generated_html: raise HTTPException(status_code=400, detail="No HTML yet")
    if b.status == "completed": return {"status": "Already deployed", "url": b.deployment_url}
    b.status = "processing"; db.commit()

    async def do_deploy(bid: str):
        from .models.database import SessionLocal
        new_db = SessionLocal()
        try:
            biz = new_db.query(Business).filter(Business.id == bid).first()
            if bid not in active_logs: active_logs[bid] = asyncio.Queue()
            manager = LocalPulseManager({"name": biz.name, "address": biz.address or "",
                                         "rating": biz.rating or 0, "business_id": bid},
                                        log_queue=active_logs.get(bid))
            manager._push_log("L'Ingénieur", f"🚀 Déploiement de **{biz.name}** sur Vercel...", "chat")
            # Le site publié contient toujours les photos et le logo déposés par le client.
            applied = _apply_client_content(biz)
            if applied.get("changed"):
                new_db.commit()
                manager._push_log("L'Ingénieur", f"🖼️ {applied['photos_placed']} photo(s) du client appliquée(s) au site.", "chat")
            result = await asyncio.to_thread(manager.run_deploy_crew, biz.generated_html)
            m = re.search(r'https://[a-zA-Z0-9._\-]+\.vercel\.app', result)
            if not m:
                raise RuntimeError(f"Vercel n'a retourné aucune URL exploitable : {str(result)[:300]}")
            biz.deployment_url = m.group(0)
            biz.status = "completed"
            new_db.commit()

            # Final sales email is generated only after the Vercel URL exists,
            # so the prospect receives a real preview link + direct checkout CTAs.
            try:
                copy_data = biz.generated_copy or {}
                if isinstance(copy_data, str):
                    try:
                        copy_data = json.loads(copy_data)
                    except Exception:
                        copy_data = {}
                maps_service = GoogleMapsService()
                details = maps_service.get_business_details(bid)
                if isinstance(details, dict) and "error" in details:
                    details = {}
                business_data = _business_data_from_db(biz, details)
                email_manager = LocalPulseManager(business_data)
                final_email = await asyncio.to_thread(
                    email_manager.run_email_only,
                    {
                        "report": copy_data.get("report", ""),
                        "copywriting": copy_data.get("copywriting", ""),
                    },
                )
                copy_data["email"] = final_email
                biz.generated_copy = copy_data
                new_db.commit()
                manager._push_log(
                    "Le Closer",
                    "✅ Email final mis à jour avec preview Vercel + liens Stripe.",
                    "chat",
                )
            except Exception as email_exc:
                manager._push_log(
                    "Le Closer",
                    f"⚠️ Site déployé, mais email final non régénéré : {email_exc}",
                    "system",
                )

            if bid in active_logs:
                await active_logs[bid].put({"type": "chat", "agent": "L'Ingénieur",
                                             "message": f"✅ Déployé ! {biz.deployment_url}"})
                await active_logs[bid].put({"type": "end"})
                del active_logs[bid]
        except Exception as e:
            try:
                err_db = SessionLocal(); tbiz = err_db.query(Business).filter(Business.id == bid).first()
                if tbiz: tbiz.status = "error"; err_db.commit(); err_db.close()
            except Exception: pass
            if bid in active_logs:
                await active_logs[bid].put({"type": "error", "message": str(e)})
                await active_logs[bid].put({"type": "end"})
                del active_logs[bid]
        finally: new_db.close()

    background_tasks.add_task(do_deploy, business_id)
    return {"status": "Deployment started"}



# ──────────────────────────────────────────────────────────────────────────────
# AGENT TEAMS V1 — declarative, installable from Git manifests
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/agent-teams")
async def list_agent_teams(business_id: str = None, db: Session = Depends(get_db)):
    rows = db.query(AgentTeam).order_by(AgentTeam.category, AgentTeam.name).all()
    assigned = set(_business_team_slugs(db, business_id)) if business_id else set()
    payload = []
    for row in rows:
        item = _agent_team_to_dict(row)
        item["assigned"] = row.slug in assigned if business_id else None
        payload.append(item)
    return payload


@app.post("/agent-teams/install")
async def install_agent_team(data: dict, db: Session = Depends(get_db)):
    repo_url = str(data.get("repo_url") or "").strip()
    manifest_path = str(data.get("manifest_path") or "team.yaml").strip()
    ref = str(data.get("ref") or "main").strip()
    if not repo_url:
        raise HTTPException(status_code=400, detail="repo_url requis.")
    try:
        manifest = await asyncio.to_thread(fetch_git_manifest, repo_url, manifest_path, ref)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Installation refusée : {exc}")

    row = db.query(AgentTeam).filter(AgentTeam.slug == manifest["slug"]).first()
    if row and row.source_type == "builtin":
        raise HTTPException(status_code=409, detail="Ce slug est réservé à une équipe intégrée.")
    if row is None:
        row = AgentTeam(
            slug=manifest["slug"],
            name=manifest["name"],
            description=manifest.get("description"),
            category=manifest.get("category", "general"),
            source_type="git",
            source_url=repo_url,
            manifest=manifest,
            enabled=True,
            version=manifest.get("version", "1"),
        )
        db.add(row)
    else:
        row.name = manifest["name"]
        row.description = manifest.get("description")
        row.category = manifest.get("category", "general")
        row.source_url = repo_url
        row.manifest = manifest
        row.enabled = True
        row.version = manifest.get("version", "1")
    db.commit()
    db.refresh(row)
    return _agent_team_to_dict(row)


@app.patch("/agent-teams/{team_slug}")
async def update_agent_team(team_slug: str, data: dict, db: Session = Depends(get_db)):
    row = db.query(AgentTeam).filter(AgentTeam.slug == team_slug).first()
    if not row:
        raise HTTPException(status_code=404, detail="Équipe introuvable.")
    if "enabled" in data:
        row.enabled = bool(data["enabled"])
    db.commit()
    return _agent_team_to_dict(row)


@app.delete("/agent-teams/{team_slug}")
async def delete_agent_team(team_slug: str, db: Session = Depends(get_db)):
    row = db.query(AgentTeam).filter(AgentTeam.slug == team_slug).first()
    if not row:
        raise HTTPException(status_code=404, detail="Équipe introuvable.")
    if row.source_type == "builtin":
        raise HTTPException(status_code=400, detail="Une équipe intégrée peut être désactivée mais pas supprimée.")
    db.query(BusinessAgentTeam).filter(BusinessAgentTeam.team_slug == team_slug).delete()
    db.delete(row)
    db.commit()
    return {"status": "deleted"}


@app.post("/agent-teams/{team_slug}/assign/{business_id}")
async def assign_agent_team(team_slug: str, business_id: str, data: dict = None, db: Session = Depends(get_db)):
    team = db.query(AgentTeam).filter(AgentTeam.slug == team_slug).first()
    business = db.query(Business).filter(Business.id == business_id).first()
    if not team or not business:
        raise HTTPException(status_code=404, detail="Équipe ou commerce introuvable.")
    enabled = True if data is None else bool(data.get("enabled", True))
    row = db.query(BusinessAgentTeam).filter(
        BusinessAgentTeam.business_id == business_id,
        BusinessAgentTeam.team_slug == team_slug,
    ).first()
    if row is None:
        row = BusinessAgentTeam(
            business_id=business_id,
            team_slug=team_slug,
            enabled=enabled,
            source="manual",
        )
        db.add(row)
    else:
        row.enabled = enabled
        row.source = "manual"
    db.commit()
    return {"business_id": business_id, "team_slug": team_slug, "enabled": enabled}


@app.get("/agent-teams/runs")
async def list_agent_team_runs(limit: int = 50, db: Session = Depends(get_db)):
    limit = max(1, min(200, limit))
    rows = db.query(AgentTeamRun).order_by(AgentTeamRun.id.desc()).limit(limit).all()
    return [{
        "id": r.id,
        "team_slug": r.team_slug,
        "business_id": r.business_id,
        "status": r.status,
        "trigger": r.trigger,
        "outputs": r.outputs,
        "logs": r.logs,
        "error": r.error,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
    } for r in rows]


@app.post("/agent-teams/{team_slug}/run")
async def run_agent_team(team_slug: str, business_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    team = db.query(AgentTeam).filter(AgentTeam.slug == team_slug).first()
    business = db.query(Business).filter(Business.id == business_id).first()
    if not team or not team.enabled:
        raise HTTPException(status_code=404, detail="Équipe introuvable ou désactivée.")
    if not business:
        raise HTTPException(status_code=404, detail="Commerce introuvable.")

    readiness = agent_team_readiness(business, team_slug)
    if business.subscription_status == "active" and not readiness["ready"]:
        missing = ", ".join(item["label"] for item in readiness["missing"])
        raise HTTPException(
            status_code=409,
            detail=f"Onboarding incomplet pour {team.name} : {missing}",
        )

    run = AgentTeamRun(
        team_slug=team_slug,
        business_id=business_id,
        status="queued",
        trigger="manual",
        outputs={},
        logs=[],
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    run_id = run.id

    async def _execute_team(rid: int):
        from backend.models.database import SessionLocal
        local_db = SessionLocal()
        try:
            run_row = local_db.query(AgentTeamRun).filter(AgentTeamRun.id == rid).first()
            team_row = local_db.query(AgentTeam).filter(AgentTeam.slug == team_slug).first()
            biz = local_db.query(Business).filter(Business.id == business_id).first()
            if not run_row or not team_row or not biz:
                return

            run_row.status = "running"
            run_row.started_at = datetime.datetime.utcnow()
            local_db.commit()

            manifest = validate_manifest(dict(team_row.manifest or {}))
            context = agent_business_context(biz)
            manager = LocalPulseManager(context)
            outputs = {}
            logs = []
            agents = manifest["agents"]
            total_agents = len(agents)

            for index, agent in enumerate(agents, start=1):
                agent_id = agent["id"]
                output_key = agent.get("output_key") or agent_id
                next_agent = agents[index].get("name", agents[index]["id"]) if index < total_agents else "aucun"

                tool_results = {}
                for tool_name in agent.get("tools", []):
                    tool_results[tool_name] = await asyncio.to_thread(run_safe_tool, tool_name, biz)

                system_prompt = build_system_prompt(
                    team=manifest["name"],
                    agent_name=agent.get("name", agent_id),
                    role=agent.get("role", ""),
                    business_name=biz.name or "Commerce",
                    index=index,
                    total=total_agents,
                    next_agent=next_agent,
                    business_data=context,
                    tool_results=tool_results,
                    previous_results=outputs,
                    mission=agent["prompt"],
                )
                temperature = float(agent.get("temperature", 0.1))
                prompt_version = agent.get("prompt_version", f"{agent_id}@v1")

                log_entry = {
                    "agent": agent_id,
                    "name": agent.get("name", agent_id),
                    "status": "running",
                    "step": index,
                    "prompt_version": prompt_version,
                    "temperature": temperature,
                    "validation_retry": False,
                }
                logs.append(log_entry)
                run_row.logs = logs
                local_db.commit()

                raw = await asyncio.to_thread(
                    manager._call,
                    "Exécute ta mission et retourne uniquement le JSON demandé.",
                    3200,
                    system_prompt,
                    temperature,
                )

                try:
                    envelope = validate_agent_output(agent_id, raw)
                except Exception as validation_exc:
                    log_entry["validation_retry"] = True
                    repair = repair_prompt(agent_id, str(validation_exc), raw)
                    raw = await asyncio.to_thread(
                        manager._call,
                        repair,
                        3200,
                        system_prompt,
                        0.1,
                    )
                    envelope = validate_agent_output(agent_id, raw)

                # V2: only the structured resultat is forwarded to following agents.
                outputs[output_key] = envelope.resultat
                log_entry["status"] = "completed"
                log_entry["envelope_status"] = envelope.statut
                log_entry["confidence"] = envelope.confiance
                log_entry["missing_data"] = envelope.donnees_manquantes
                log_entry["alerts"] = envelope.alertes
                log_entry["preview"] = json.dumps(envelope.resultat, ensure_ascii=False, default=str)[:500]

                run_row.outputs = outputs
                run_row.logs = logs
                local_db.commit()

                # Stop early instead of letting downstream agents work on blocking gaps.
                if envelope.statut == "incomplet":
                    run_row.status = "incomplete"
                    run_row.error = "Données bloquantes manquantes : " + "; ".join(envelope.donnees_manquantes[:20])
                    run_row.finished_at = datetime.datetime.utcnow()
                    local_db.commit()
                    return

            run_row.status = "completed"
            run_row.outputs = outputs
            run_row.logs = logs
            run_row.finished_at = datetime.datetime.utcnow()
            local_db.commit()
        except Exception as exc:
            try:
                run_row = local_db.query(AgentTeamRun).filter(AgentTeamRun.id == rid).first()
                if run_row:
                    run_row.status = "error"
                    run_row.error = str(exc)[:2000]
                    run_row.finished_at = datetime.datetime.utcnow()
                    local_db.commit()
            except Exception:
                pass
        finally:
            local_db.close()

    background_tasks.add_task(_execute_team, run_id)
    return {"status": "queued", "run_id": run_id, "team_slug": team_slug, "business_id": business_id}


# ──────────────────────────────────────────────────────────────────────────────
# ADMIN — KPIs
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/admin/kpis")
async def get_kpis(db: Session = Depends(get_db)):
    all_biz = db.query(Business).all()
    plans   = db.query(Plan).filter(Plan.is_active == True).all()
    plan_prices = {p.slug: p.price for p in plans}

    active_clients  = [b for b in all_biz if b.subscription_status == "active"]
    deployed        = [b for b in all_biz if b.status == "completed"]
    pipeline        = [b for b in all_biz if b.status in ("processing", "pending_validation")]
    total_scanned   = len(all_biz)

    mrr = sum(b.mrr_value or 0 for b in active_clients)
    arr = mrr * 12

    tier_breakdown = {}
    for slug in ["free", "starter", "pro", "elite"]:
        tier_breakdown[slug] = len([b for b in active_clients if b.plan_tier == slug])

    avg_plan = sum(plan_prices.values()) / len(plan_prices) if plan_prices else 99
    ltv  = round(avg_plan * 18, 2)
    cac  = 45.0
    churn_rate = 3.2  # simulated

    return {
        "mrr": round(mrr, 2),
        "arr": round(arr, 2),
        "mrr_growth_pct": 12.5,
        "total_active_clients": len(active_clients),
        "total_scanned": total_scanned,
        "sites_deployed": len(deployed),
        "sites_pipeline": len(pipeline),
        "churn_rate": churn_rate,
        "ltv": ltv,
        "cac": cac,
        "ltv_cac_ratio": round(ltv / cac, 1) if cac else 0,
        "tier_breakdown": tier_breakdown,
        "status_breakdown": {
            "scanned": len([b for b in all_biz if b.status == "scanned"]),
            "processing": len([b for b in all_biz if b.status == "processing"]),
            "pending_validation": len([b for b in all_biz if b.status == "pending_validation"]),
            "completed": len([b for b in all_biz if b.status == "completed"]),
            "error": len([b for b in all_biz if b.status == "error"]),
        },
    }


# ──────────────────────────────────────────────────────────────────────────────
# ADMIN — PLANS
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/admin/plans")
async def list_plans(db: Session = Depends(get_db)):
    return db.query(Plan).order_by(Plan.sort_order).all()

@app.post("/admin/plans")
async def create_plan(data: dict, db: Session = Depends(get_db)):
    plan = Plan(**data)
    db.add(plan); db.commit(); db.refresh(plan)
    return plan

@app.put("/admin/plans/{plan_id}")
async def update_plan(plan_id: int, data: dict, db: Session = Depends(get_db)):
    plan = db.query(Plan).filter(Plan.id == plan_id).first()
    if not plan: raise HTTPException(status_code=404, detail="Plan not found")
    for k, v in data.items():
        if hasattr(plan, k): setattr(plan, k, v)
    db.commit(); return plan

@app.delete("/admin/plans/{plan_id}")
async def delete_plan(plan_id: int, db: Session = Depends(get_db)):
    plan = db.query(Plan).filter(Plan.id == plan_id).first()
    if not plan: raise HTTPException(status_code=404, detail="Plan not found")
    db.delete(plan); db.commit()
    return {"status": "deleted"}


# ──────────────────────────────────────────────────────────────────────────────
# ADMIN — DESIGN PRESETS
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/admin/design-presets")
async def list_design_presets(db: Session = Depends(get_db)):
    return db.query(DesignPreset).order_by(DesignPreset.id).all()

@app.post("/admin/design-presets")
async def create_design_preset(data: dict, db: Session = Depends(get_db)):
    preset = DesignPreset(**data)
    db.add(preset); db.commit(); db.refresh(preset)
    return preset

@app.put("/admin/design-presets/{preset_id}")
async def update_design_preset(preset_id: int, data: dict, db: Session = Depends(get_db)):
    preset = db.query(DesignPreset).filter(DesignPreset.id == preset_id).first()
    if not preset: raise HTTPException(status_code=404, detail="Preset not found")
    for k, v in data.items():
        if hasattr(preset, k): setattr(preset, k, v)
    db.commit(); return preset

@app.delete("/admin/design-presets/{preset_id}")
async def delete_design_preset(preset_id: int, db: Session = Depends(get_db)):
    preset = db.query(DesignPreset).filter(DesignPreset.id == preset_id).first()
    if not preset: raise HTTPException(status_code=404, detail="Not found")
    db.delete(preset); db.commit()
    return {"status": "deleted"}


# ──────────────────────────────────────────────────────────────────────────────
# STRIPE — SUBSCRIPTIONS
# ──────────────────────────────────────────────────────────────────────────────

PLAN_PRICES = {slug: int(plan["price"] * 100) for slug, plan in PLAN_CATALOG.items()}
PLAN_MRR = {slug: float(plan["price"]) for slug, plan in PLAN_CATALOG.items()}


BILLINGS = ("monthly", "annual")


def _create_stripe_checkout(business: Business, plan: str, billing: str = "monthly"):
    import stripe as _stripe

    secret = (os.environ.get("STRIPE_SECRET_KEY") or "").strip()
    if not secret:
        raise HTTPException(
            status_code=503,
            detail="Paiement temporairement indisponible : STRIPE_SECRET_KEY absent du backend."
        )
    if plan not in PLAN_PRICES:
        raise HTTPException(status_code=400, detail=f"Plan invalide : {plan}")
    billing = billing if billing in BILLINGS else "monthly"

    _stripe.api_key = secret
    frontend_url = (os.environ.get("FRONTEND_URL") or "https://pme-local-pulse.web.app").rstrip("/")
    preview_url = business.deployment_url or f"{frontend_url}/demo/{urllib.parse.quote(str(business.id), safe='')}"
    ensure_token(business)

    plan_info = PLAN_CATALOG[plan]
    included_preview = " · ".join(plan_info["features"][:4])
    session = _stripe.checkout.Session.create(
        mode="subscription",
        client_reference_id=str(business.id),
        line_items=[{
            "price_data": {
                "currency": plan_info["currency"],
                # Annuel : 10 mois facturés pour 12 (2 mois offerts). Prix HT.
                "unit_amount": annual_price(plan) * 100 if billing == "annual" else PLAN_PRICES[plan],
                "recurring": {"interval": "year" if billing == "annual" else "month"},
                "product_data": {
                    "name": f"Pulse Locale PME {plan_info['name']}"
                            f"{' (annuel, 2 mois offerts)' if billing == 'annual' else ''} — {plan_info['positioning']}",
                    "description": included_preview[:450],
                },
            },
            "quantity": 1,
        }],
        metadata={"business_id": str(business.id), "plan": plan, "billing": billing},
        subscription_data={"metadata": {"business_id": str(business.id), "plan": plan, "billing": billing}},
        # Aucun jeton permanent dans l'URL : l'espace échange l'identifiant de session Stripe
        # (usage unique, paiement vérifié côté serveur) contre une session client.
        success_url=f"{frontend_url}/espace/?payment=success&cs={{CHECKOUT_SESSION_ID}}",
        cancel_url=preview_url,
    )
    return session


@app.post("/create-checkout-session")
async def create_checkout_session(business_id: str, plan: str, billing: str = "monthly", db: Session = Depends(get_db)):
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Business not found")
    ensure_token(b)
    db.commit()
    session = await asyncio.to_thread(_create_stripe_checkout, b, plan, billing)
    return {"checkout_url": session.url}


@app.get("/buy/{business_id}/{plan}")
async def buy_plan(business_id: str, plan: str, billing: str = "monthly", db: Session = Depends(get_db)):
    """Public email CTA: create a secure Stripe Checkout and redirect the prospect (?billing=annual)."""
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Business not found")
    ensure_token(b)
    db.commit()
    session = await asyncio.to_thread(_create_stripe_checkout, b, plan, billing)
    if not session.url:
        raise HTTPException(status_code=502, detail="Stripe n'a retourné aucune URL de paiement.")
    return RedirectResponse(url=session.url, status_code=303)


def _queue_order_emails(db: Session, session: dict, background: BackgroundTasks) -> list:
    """Confirmation client + notification commandes@ pour une session Checkout PAYÉE (idempotent)."""
    from backend.services import email_service as es
    if session.get("payment_status") != "paid" or not session.get("id"):
        return []
    meta = session.get("metadata") or {}
    details = session.get("customer_details") or {}
    plan = PLAN_CATALOG.get(meta.get("plan") or "")
    product = f"Pulse Locale PME {plan['name']}" if plan else (meta.get("product") or "Commande Pulse Locale PME")
    if meta.get("billing") == "annual":
        product += " (annuel)"
    rows = es.send_order_confirmation(db, {
        "event_ref": session["id"], "order_ref": f"CMD-{session['id'][-10:].upper()}",
        "email": details.get("email") or session.get("customer_email"), "name": details.get("name") or "",
        "product": product, "amount_cents": int(session.get("amount_total") or 0),
        "currency": session.get("currency") or "eur", "business_id": meta.get("business_id"),
    })
    db.commit()
    ids = [r.id for r in rows if r is not None and r.status == "pending"]
    if ids:
        background.add_task(es.dispatch_in_new_session, ids)
    return rows


@app.post("/webhook/stripe")
async def stripe_webhook(request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    import stripe as _stripe
    _stripe.api_key = os.environ.get("STRIPE_SECRET_KEY", "")
    webhook_secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    payload = await request.body()
    sig_header = request.headers.get("stripe-signature", "")
    try:
        event = _stripe.Webhook.construct_event(payload, sig_header, webhook_secret)
    except _stripe.error.SignatureVerificationError:
        raise HTTPException(status_code=400, detail="Invalid signature")
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

    if event["type"] == "checkout.session.completed":
        session = event["data"]["object"]
        meta = session.get("metadata", {})
        business_id = meta.get("business_id")
        plan = meta.get("plan")
        if business_id and plan:
            b = db.query(Business).filter(Business.id == business_id).first()
            if b and plan in PLAN_CATALOG:
                apply_plan_features(b, plan, meta.get("billing") or "monthly")
                b.subscription_status = "active"
                if session.get("customer"):
                    b.stripe_customer_id = session.get("customer")  # portail de gestion de l'espace client
                b.client_signed_at = datetime.datetime.utcnow()
                ensure_token(b)
                if not isinstance(b.client_profile, dict):
                    b.client_profile = empty_profile(b)
                progress = onboarding_progress(b.client_profile, plan)
                b.onboarding_completeness = progress["percent"]
                b.onboarding_status = "complete" if progress["complete"] else "in_progress"
                b.onboarding_updated_at = datetime.datetime.utcnow()
                _sync_business_agent_teams(db, b, plan)
                db.commit()

    # Emails de commande : uniquement pour un événement Stripe authentifié (signature vérifiée
    # ci-dessus) ET un paiement confirmé. Jamais sur la simple visite de la page de retour.
    if event["type"] in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        _queue_order_emails(db, event["data"]["object"], background)

    elif event["type"] == "customer.subscription.deleted":
        sub = event["data"]["object"]
        customer_id = sub.get("customer")
        # Try to match by stripe_customer_id if column exists, otherwise use metadata
        meta = sub.get("metadata", {})
        business_id = meta.get("business_id")
        b = None
        if business_id:
            b = db.query(Business).filter(Business.id == business_id).first()
        if b:
            b.subscription_status = "cancelled"
            db.commit()

    return {"status": "ok"}


@app.get("/prospects/stop/{business_id}")
async def prospect_opt_out(business_id: str, s: str = "", db: Session = Depends(get_db)):
    """Lien de désinscription des emails de prospection (signé) : le commerce ne sera plus contacté."""
    from backend.services.prospect_optout import verify_opt_out
    page = ("<!DOCTYPE html><html lang='fr'><head><meta charset='utf-8'><meta name='robots' content='noindex'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'><title>Pulse Locale PME</title></head>"
            "<body style='font-family:system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 20px;color:#1e293b'>"
            "<h1 style='font-size:24px'>{title}</h1><p>{text}</p></body></html>")
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b or not verify_opt_out(business_id, s):
        return HTMLResponse(page.format(title="Lien invalide", text="Ce lien de désinscription n'est pas valide. "
                                         "Répondez « STOP » à notre email, ou écrivez à contact-plp@holdmasto.fr."), status_code=400)
    b.do_not_contact = True
    db.commit()
    return HTMLResponse(page.format(title="C'est noté.",
                                    text=f"{_html_escape(b.name or 'Votre établissement')} ne recevra plus de message de prospection "
                                         "de la part de Pulse Locale PME (HoldMasto). Pour toute question : contact-plp@holdmasto.fr."))


@app.get("/demo/{business_id}")
async def demo_page(business_id: str, db: Session = Depends(get_db)):
    """Public demo page that wraps the generated site in a branded iframe."""
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")

    plan_prices = {slug: plan["price"] for slug, plan in PLAN_CATALOG.items()}
    cta_plan = b.plan_tier if b.plan_tier in PLAN_CATALOG else "starter"
    cta_price = plan_prices.get(cta_plan, PLAN_CATALOG["starter"]["price"])

    if not b.generated_html:
        content = """<!DOCTYPE html>
<html lang="fr">
<head><meta charset="UTF-8"><title>Démo Pulse Locale PME</title>
<style>
  * { margin:0; padding:0; box-sizing:border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
         background:#0f172a; color:#e2e8f0; display:flex; align-items:center;
         justify-content:center; height:100vh; flex-direction:column; gap:16px; }
  p { font-size:1.1rem; color:#94a3b8; }
</style>
</head>
<body>
  <div style="font-size:3rem">⏳</div>
  <p>Le site de <strong style="color:#e2e8f0">{name}</strong> est en cours de génération.</p>
  <p style="font-size:.875rem">Revenez dans quelques instants.</p>
</body>
</html>""".format(name=_html_escape(b.name or ""))
        return HTMLResponse(content=content)

    html = """<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Démo – {name} · Pulse Locale PME</title>
  <style>
    * {{ margin:0; padding:0; box-sizing:border-box; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; overflow:hidden; background:#0f172a; }}

    /* Top banner */
    .banner {{
      position:fixed; top:0; left:0; right:0; z-index:9999;
      background:linear-gradient(135deg,#4f46e5,#7c3aed);
      color:#fff; padding:10px 20px;
      display:flex; align-items:center; justify-content:center; gap:8px;
      font-size:.85rem; font-weight:600; letter-spacing:.01em;
      box-shadow:0 2px 16px rgba(79,70,229,.4);
    }}
    .banner span {{ opacity:.85; }}

    /* Iframe */
    iframe {{
      position:fixed; top:42px; left:0; right:0; bottom:0;
      width:100%; height:calc(100vh - 42px); border:none;
    }}

    /* CTA button */
    .cta {{
      position:fixed; bottom:24px; right:24px; z-index:9999;
      background:linear-gradient(135deg,#4f46e5,#7c3aed);
      color:#fff; padding:14px 22px; border-radius:14px;
      font-size:.9rem; font-weight:700; text-decoration:none;
      box-shadow:0 8px 24px rgba(79,70,229,.5);
      display:flex; align-items:center; gap:8px;
      transition:transform .15s, box-shadow .15s;
    }}
    .cta:hover {{ transform:translateY(-2px); box-shadow:0 12px 32px rgba(79,70,229,.6); }}
    .cta .arrow {{ font-size:1.1rem; }}
  </style>
</head>
<body>
  <div class="banner">
    ✨ <span>Site démo créé par <strong>Pulse Locale PME</strong> pour {name}</span>
  </div>

  <iframe src="/preview/{business_id}" title="Aperçu du site de {name}"></iframe>

  <a href="/buy/{business_id}/{plan}" class="cta">
    Obtenir ce site <span class="arrow">→</span> {price} € HT/mois
  </a>
</body>
</html>""".format(name=_html_escape(b.name or ""), business_id=urllib.parse.quote(str(business_id), safe=""),
                  plan=cta_plan, price=cta_price)

    return HTMLResponse(content=html)


@app.get("/pricing-page")
async def pricing_page(business_id: str = None, db: Session = Depends(get_db)):
    """Public commercial catalog. Single source of truth for plan content."""
    business = None
    if business_id:
        b = db.query(Business).filter(Business.id == business_id).first()
        if b:
            business = {
                "id": b.id,
                "name": b.name,
                "plan_tier": b.plan_tier,
                "subscription_status": b.subscription_status,
            }
    return {"plans": public_plan_catalog(), "business": business}


# ──────────────────────────────────────────────────────────────────────────────
# ADMIN — PER-CLIENT MANAGEMENT
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/admin/clients")
async def list_clients(db: Session = Depends(get_db)):
    """Return all businesses with SaaS subscription data for admin CRM."""
    return [_biz_to_dict(b) for b in db.query(Business).order_by(Business.updated_at.desc()).all()]

@app.patch("/admin/clients/{business_id}")
async def update_client_subscription(business_id: str, data: dict, db: Session = Depends(get_db)):
    """Update plan tier, feature flags, domain for a specific client."""
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b: raise HTTPException(status_code=404, detail="Not found")

    ALLOWED = {
        "plan_tier", "subscription_status", "mrr_value", "client_signed_at",
        "custom_domain", "domain_ssl_active",
        "features_booking_active", "features_menu_active",
        "features_click_collect_active", "features_chatbot_active",
        "features_seo_blog_active", "features_gmb_reviews_sync",
        "features_multilang_active",
        "seo_score", "keywords_tracked"
    }
    for k, v in data.items():
        if k in ALLOWED: setattr(b, k, v)

    # Auto-set mrr_value from Plan table price (not hardcoded)
    if "plan_tier" in data and "mrr_value" not in data:
        plan = db.query(Plan).filter(Plan.slug == data["plan_tier"]).first()
        b.mrr_value = plan.price if plan else 0

    db.commit()
    return _biz_to_dict(b)


# ──────────────────────────────────────────────────────────────────────────────
# CRM
# ──────────────────────────────────────────────────────────────────────────────

def _crm_dict(b: Business) -> dict:
    scores = calculate_scores(_business_score_input(b), b.website_audit)
    opportunity_breakdown = b.opportunity_breakdown or scores["opportunity"]
    return {
        "id": b.id,
        "name": b.name,
        "address": b.address,
        "website": b.website,
        "business_phone": b.business_phone,
        "potential_score": round(float(b.digital_health_score or scores["digital_health"]["score"]) / 10.0, 1),
        "digital_health_score": float(b.digital_health_score or scores["digital_health"]["score"]),
        "opportunity_score": float(b.opportunity_score or scores["opportunity"]["score"]),
        "opportunity_label": opportunity_breakdown.get("label") if isinstance(opportunity_breakdown, dict) else None,
        "opportunity_breakdown": opportunity_breakdown,
        "website_audit": b.website_audit,
        "website_audit_status": b.website_audit_status,
        "rating": b.rating,
        "user_ratings_total": b.user_ratings_total,
        "category": b.category,
        "status": b.status,
        "email_status": b.email_status,
        "subscription_status": b.subscription_status,
        "plan_tier": b.plan_tier,
        "mrr_value": b.mrr_value,
        "crm_stage": b.crm_stage or "prospect",
        "crm_notes": b.crm_notes,
        "next_contact_at": b.next_contact_at.isoformat() if b.next_contact_at else None,
        "last_contacted_at": b.last_contacted_at.isoformat() if b.last_contacted_at else None,
        "priority": b.priority or "medium",
        "owner_first_name": b.owner_first_name,
        "owner_last_name": b.owner_last_name,
        "owner_role": b.owner_role,
        "owner_email": b.owner_email,
        "owner_phone": b.owner_phone,
        "siren": b.siren,
        "legal_form": b.legal_form,
        "company_creation_date": b.company_creation_date,
        "employee_range": b.employee_range,
        "enrichment_status": b.enrichment_status,
        "enrichment_details": b.enrichment_details,
        "contact_confidence": b.contact_confidence or 0,
        "tags": b.tags or [],
        "deal_value": b.deal_value or 0,
    }


@app.get("/crm/pipeline")
async def get_crm_pipeline(db: Session = Depends(get_db)):
    businesses = db.query(Business).all()
    stages = ["prospect", "contacted", "demo_sent", "negotiating", "won", "lost"]
    pipeline = {s: [] for s in stages}
    for b in businesses:
        stage = b.crm_stage or "prospect"
        pipeline.setdefault(stage, []).append(_crm_dict(b))
    won_count = sum(1 for b in businesses if (b.crm_stage or "prospect") == "won")
    contacted_count = sum(1 for b in businesses if (b.crm_stage or "prospect") not in ["prospect", "lost"])
    total_pipeline_value = sum(b.deal_value or 0 for b in businesses if (b.crm_stage or "prospect") == "negotiating")
    return {
        "pipeline": pipeline,
        "stats": {
            "total_prospects": len(businesses),
            "pipeline_value": total_pipeline_value,
            "won_clients": won_count,
            "conversion_rate": round(won_count / max(contacted_count, 1) * 100, 1),
        }
    }

@app.patch("/businesses/{business_id}/crm")
async def update_crm(business_id: str, data: dict, db: Session = Depends(get_db)):
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")
    for field in {"crm_stage", "crm_notes", "priority", "owner_email", "owner_phone", "deal_value", "tags"}:
        if field in data:
            setattr(b, field, data[field])
    if "owner_email" in data or "owner_phone" in data:
        _refresh_scores(b)
    if "next_contact_at" in data:
        val = data["next_contact_at"]
        b.next_contact_at = datetime.datetime.fromisoformat(val) if val else None
    if data.get("crm_stage") in ["contacted", "demo_sent", "negotiating", "won"]:
        b.last_contacted_at = datetime.datetime.utcnow()
    db.commit()
    return {"ok": True}

@app.get("/businesses/{business_id}/activities")
async def get_activities(business_id: str, db: Session = Depends(get_db)):
    acts = (db.query(CrmActivity)
            .filter(CrmActivity.business_id == business_id)
            .order_by(CrmActivity.created_at.desc())
            .all())
    return [{"id": a.id, "type": a.type, "content": a.content,
             "created_at": a.created_at.isoformat()} for a in acts]

@app.post("/businesses/{business_id}/activities")
async def add_activity(business_id: str, data: dict, db: Session = Depends(get_db)):
    act = CrmActivity(
        business_id=business_id,
        type=data.get("type", "note"),
        content=data.get("content", ""),
    )
    db.add(act)
    b = db.query(Business).filter(Business.id == business_id).first()
    if b:
        b.last_contacted_at = datetime.datetime.utcnow()
    db.commit()
    return {"id": act.id, "type": act.type, "content": act.content,
            "created_at": act.created_at.isoformat()}


# ──────────────────────────────────────────────────────────────────────────────
# FIND EMAIL
# ──────────────────────────────────────────────────────────────────────────────

@app.get("/businesses/{business_id}/find-email")
async def find_business_email(business_id: str, db: Session = Depends(get_db)):
    """Recherche un email professionnel publié, avec sources et diagnostic.

    Ordre : site officiel -> données déjà vérifiées -> enrichissement légal/web.
    Les suggestions de type contact@domaine restent non vérifiées et ne sont
    jamais enregistrées automatiquement.
    """
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")

    found = []
    sources = {}
    pages_checked = []
    diagnostics = []
    keys_configured = {
        "pappers": bool(os.getenv("PAPPERS_API_KEY")),
        "perplexity": bool(os.getenv("PERPLEXITY_API_KEY")),
    }

    # 1) Source propriétaire : pages publiques du site du commerce.
    if b.website:
        try:
            website_data = await asyncio.to_thread(WebsiteContactFinder().find, b.website)
            pages_checked = website_data.get("pages_checked", [])
            for email_value in website_data.get("emails", []):
                email_value = (email_value or "").strip().lower()
                if email_value and email_value not in found:
                    found.append(email_value)
                    sources[email_value] = website_data.get("email_sources", {}).get(
                        email_value, {"source": "website", "confidence": 90}
                    )
            diagnostics.append({
                "source": "website",
                "status": "found" if website_data.get("emails") else "no_result",
                "pages_checked": len(pages_checked),
            })
        except Exception as exc:
            diagnostics.append({"source": "website", "status": "error", "detail": str(exc)[:160]})
    else:
        diagnostics.append({"source": "website", "status": "unavailable", "detail": "Aucun site connu"})

    # 2) Email CRM déjà vérifié/enrichi.
    if b.owner_email and "@" in b.owner_email:
        email_value = b.owner_email.strip().lower()
        if email_value not in found:
            found.append(email_value)
            sources[email_value] = {
                "source": "crm",
                "confidence": int(b.contact_confidence or 80),
            }

    # 3) Pipeline complet : Pappers + site + recherche web.
    # Cela corrige l'ancien /find-email qui ignorait Pappers.
    enrichment = {}
    if not found:
        try:
            enrichment = await asyncio.to_thread(
                enrich_business, b.name, b.address or "", b.website or ""
            )
            candidate = (enrichment.get("contact_email") or "").strip().lower()
            details = enrichment.get("enrichment_details") or {}
            field_sources = details.get("field_sources") or {}
            candidate_source = field_sources.get("contact_email")
            if candidate and "@" in candidate:
                found.append(candidate)
                confidence = int(enrichment.get("contact_confidence") or 0)
                sources[candidate] = {
                    "source": candidate_source or "enrichment",
                    "confidence": confidence,
                    "citations": details.get("citations") or [],
                }

            for provider in ("pappers", "inpi", "perplexity"):
                configured = True if provider == "inpi" else keys_configured[provider]  # INPI : API publique toujours dispo
                used = provider in (enrichment.get("enrichment_source") or {})
                diagnostics.append({
                    "source": provider,
                    "status": "found" if used else ("no_result" if configured else "not_configured"),
                })

            # Conserve aussi le dirigeant/SIREN trouvé pendant la recherche email.
            enrichment_map = {
                "owner_first_name": "owner_first_name",
                "owner_last_name": "owner_last_name",
                "owner_role": "owner_role",
                "siren": "siren",
                "legal_form": "legal_form",
                "company_creation_date": "company_creation_date",
                "employee_range": "employee_range",
                "phone": "owner_phone",
                "enrichment_details": "enrichment_details",
            }
            for src, dst in enrichment_map.items():
                if enrichment.get(src) and not getattr(b, dst, None):
                    setattr(b, dst, enrichment[src])
        except Exception as exc:
            diagnostics.append({"source": "enrichment", "status": "error", "detail": str(exc)[:160]})

    if found:
        best = found[0]
        src = sources.get(best, {})
        if not b.owner_email or src.get("confidence", 0) >= int(b.contact_confidence or 0):
            b.owner_email = best
            b.contact_confidence = float(src.get("confidence", b.contact_confidence or 0))
            b.enrichment_status = "enriched"
            _refresh_scores(b)
            db.commit()

    suggestions = []
    if b.website:
        parsed = urllib.parse.urlparse(b.website if "://" in b.website else "https://" + b.website)
        domain = (parsed.netloc or "").lower().lstrip("www.")
        if domain and "." in domain:
            suggestions = [f"contact@{domain}", f"info@{domain}", f"bonjour@{domain}"]
            suggestions = [x for x in suggestions if x not in found][:3]

    if found:
        message = f"{len(found)} email(s) publié(s)/vérifié(s) trouvé(s)"
    else:
        available = [k for k, v in keys_configured.items() if v]
        message = "Aucun email professionnel publié trouvé"
        if not available:
            message += " · Pappers et recherche web non configurés"

    return {
        "found": found[:5],
        "verified_sources": sources,
        "unverified_suggestions": suggestions,
        "guesses": suggestions,
        "website": b.website,
        "pages_checked": pages_checked,
        "keys_configured": keys_configured,
        "diagnostics": diagnostics,
        "message": message,
    }

# ──────────────────────────────────────────────────────────────────────────────
# ENRICHISSEMENT CONTACT (Pappers + Perplexity)
# ──────────────────────────────────────────────────────────────────────────────
@app.post("/businesses/{business_id}/collect-assets")
async def collect_business_assets(business_id: str, db: Session = Depends(get_db)):
    """Relance la collecte Facebook / Instagram (logo, photos, carte) pour un commerce."""
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")
    logs = []
    stored = await _collect_web_assets(db, b, log=logs.append, force=True)
    profile = b.client_profile if isinstance(b.client_profile, dict) else {}
    web = profile.get("web_collected") or {}
    return {"pending_for_client_approval": stored, "social": web.get("social", {}),
            "social_verified": web.get("social_verified", {}), "menu_items": len(web.get("menu", [])), "logs": logs}


@app.post("/businesses/{business_id}/enrich")
async def enrich_business_contact(business_id: str, db: Session = Depends(get_db)):
    """
    Enrichit un commerce : dirigeant (nom/prénom + SIREN via Pappers) et
    coordonnées (email/téléphone via Perplexity). Complète /find-email.
    """
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")

    b.enrichment_status = "enriching"
    db.commit()
    try:
        data = await asyncio.to_thread(enrich_business, b.name, b.address or "", b.website or "")
    except Exception as e:
        b.enrichment_status = "error"
        db.commit()
        raise HTTPException(status_code=500, detail=f"Enrichment failed: {e}")

    # Mapping vers le modèle existant
    field_map = {
        "owner_first_name": "owner_first_name",
        "owner_last_name": "owner_last_name",
        "owner_role": "owner_role",
        "siren": "siren",
        "legal_form": "legal_form",
        "company_creation_date": "company_creation_date",
        "employee_range": "employee_range",
        "contact_email": "owner_email",
        "phone": "owner_phone",
        "contact_confidence": "contact_confidence",
        "enrichment_details": "enrichment_details",
    }
    for src, dst in field_map.items():
        if data.get(src):
            setattr(b, dst, data[src])
    b.enrichment_status = data.get("enrichment_status", "enriched")
    _refresh_scores(b)
    db.commit()

    return {
        "id": b.id,
        "owner_first_name": b.owner_first_name,
        "owner_last_name": b.owner_last_name,
        "owner_role": b.owner_role,
        "siren": b.siren,
        "legal_form": b.legal_form,
        "company_creation_date": b.company_creation_date,
        "employee_range": b.employee_range,
        "owner_email": b.owner_email,
        "owner_phone": b.owner_phone,
        "business_phone": b.business_phone,
        "contact_confidence": b.contact_confidence or 0,
        "enrichment_details": b.enrichment_details,
        "digital_health_score": b.digital_health_score,
        "opportunity_score": b.opportunity_score,
        "opportunity_breakdown": b.opportunity_breakdown,
        "enrichment_status": b.enrichment_status,
        "enrichment_source": data.get("enrichment_source", {}),
        "keys_configured": data.get("keys_configured", {}),
    }


# ──────────────────────────────────────────────────────────────────────────────
# SUPERVISION (SSL / avis Google / SEO) + planificateur quotidien
# ──────────────────────────────────────────────────────────────────────────────
def _supervise_business(business, db, maps) -> dict:
    """Supervise un site déployé et persiste l'état (SSL, avis, SEO)."""
    report = run_monitoring(business, maps)
    # Reflète l'état dans les champs du modèle existant
    ssl_status = report.get("ssl", {}).get("status")
    business.domain_ssl_active = bool(ssl_status == "ok")
    seo_score = report.get("seo", {}).get("score")
    if seo_score is not None:
        business.seo_score = seo_score
    rv = report.get("reviews", {})
    if rv.get("status") == "ok":
        if rv.get("rating"):
            business.rating = rv["rating"]
        if rv.get("total"):
            business.user_ratings_total = rv["total"]
        # Signale qu'une re-publication rafraîchirait le SEO (note/avis)
        report["needs_seo_refresh"] = bool(rv.get("new_reviews", 0) > 0 or rv.get("rating_delta", 0) not in (0, None))
    business.monitoring = report
    db.commit()
    return report


@app.post("/monitor/{business_id}")
async def monitor_site(business_id: str, db: Session = Depends(get_db)):
    """Vérifie SSL + avis Google + santé SEO d'un site déployé."""
    b = db.query(Business).filter(Business.id == business_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Not found")
    report = await asyncio.to_thread(_supervise_business, b, db, GoogleMapsService())
    return {"id": b.id, "monitoring": report}


def _supervise_all_sites(limit: int = 200) -> dict:
    """Supervise tous les sites déployés (endpoint /monitor-all + planificateur)."""
    from backend.models.database import SessionLocal
    db = SessionLocal()
    maps = GoogleMapsService()
    summary = {"checked": 0, "ok": 0, "warning": 0, "error": 0, "partial": 0, "problems": []}
    try:
        targets = db.query(Business).filter(Business.deployment_url.isnot(None)).limit(limit).all()
        for b in targets:
            try:
                report = _supervise_business(b, db, maps)
            except Exception as e:
                print(f"Supervision failed for {getattr(b,'id','?')}: {e}")
                summary["error"] += 1
                summary["checked"] += 1
                continue
            overall = report.get("overall", "error")
            summary["checked"] += 1
            summary[overall] = summary.get(overall, 0) + 1
            if overall in ("warning", "error"):
                summary["problems"].append({
                    "name": b.name, "url": b.deployment_url, "overall": overall,
                    "ssl": report.get("ssl", {}).get("status"),
                    "ssl_days_left": report.get("ssl", {}).get("days_left"),
                    "seo_score": report.get("seo", {}).get("score"),
                })
        return summary
    finally:
        db.close()


@app.post("/monitor-all")
async def monitor_all(limit: int = 200, db: Session = Depends(get_db)):
    summary = await asyncio.to_thread(_supervise_all_sites, limit)
    return summary


monthly_report_scheduler = None


async def scheduled_monthly_reports() -> dict:
    """Tâche quotidienne : n'envoie les rapports que le 1er du mois (heure de Paris)."""
    try:
        from zoneinfo import ZoneInfo
        today = datetime.datetime.now(ZoneInfo(os.getenv("MONITOR_TZ", "Europe/Paris"))).date()
    except Exception:
        today = datetime.date.today()
    if today.day != 1:
        return {"skipped": "pas le 1er du mois"}

    def _run():
        from backend.models.database import SessionLocal
        from backend.services.monthly_report import last_closed_period, send_monthly_reports
        db = SessionLocal()
        try:
            return send_monthly_reports(db, last_closed_period(today))
        finally:
            db.close()

    return await asyncio.to_thread(_run)


async def scheduled_supervision() -> dict:
    """Tâche quotidienne : supervise tous les sites + alerte si problèmes."""
    summary = await asyncio.to_thread(_supervise_all_sites, 200)
    if summary.get("problems"):
        from backend.services.alerts import send_alert
        await asyncio.to_thread(
            send_alert,
            f"[Pulse Locale PME] Supervision : {len(summary['problems'])} site(s) à surveiller",
            summary,
        )
    return summary


@app.get("/scheduler/status")
async def scheduler_status():
    if not supervision_scheduler:
        return {"enabled": False, "detail": "Planificateur désactivé (MONITOR_SCHEDULE_ENABLED=false)"}
    return supervision_scheduler.status()


async def scheduled_autopilot() -> dict:
    """Tâche nocturne autonome : prospection, génération, déploiement et emails prêts."""
    return await run_autopilot("scheduled")


def _autopilot_window_start(kind: str = "today") -> datetime.datetime:
    """Return a UTC-naive datetime for dashboard aggregation in Europe/Paris."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(os.getenv("AUTOPILOT_TZ", "Europe/Paris"))
    except Exception:
        tz = datetime.timezone.utc
    now = datetime.datetime.now(tz)
    if kind == "night":
        # "Cette nuit" = depuis 18h la veille jusqu'à maintenant.
        day = now.date() if now.hour >= 18 else (now - datetime.timedelta(days=1)).date()
        start_local = datetime.datetime.combine(day, datetime.time(18, 0), tzinfo=tz)
    else:
        start_local = datetime.datetime.combine(now.date(), datetime.time(0, 0), tzinfo=tz)
    return start_local.astimezone(datetime.timezone.utc).replace(tzinfo=None)


@app.get("/automation/dashboard")
async def automation_dashboard(db: Session = Depends(get_db)):
    """Morning cockpit: what Local Pulse already did today / overnight."""
    today_start = _autopilot_window_start("today")
    night_start = _autopilot_window_start("night")

    def aggregate(start):
        runs = (
            db.query(AutomationRun)
            .filter(AutomationRun.started_at >= start)
            .order_by(AutomationRun.started_at.desc())
            .all()
        )
        return {
            "runs": len(runs),
            "businesses_scanned": sum(r.businesses_scanned or 0 for r in runs),
            "opportunities_selected": sum(r.opportunities_selected or 0 for r in runs),
            "sites_generated": sum(r.sites_generated or 0 for r in runs),
            "sites_deployed": sum(r.sites_deployed or 0 for r in runs),
            "emails_ready": sum(r.emails_ready or 0 for r in runs),
            "errors": sum(r.errors_count or 0 for r in runs),
            "warnings": sum(r.warnings_count or 0 for r in runs),
        }

    email_ready_total = 0
    email_without_recipient = 0
    ready_rows = db.query(Business).filter(Business.email_status == "ready").all()
    for b in ready_rows:
        copy_data = b.generated_copy or {}
        if isinstance(copy_data, str):
            try:
                copy_data = json.loads(copy_data)
            except Exception:
                copy_data = {}
        if (copy_data.get("email") or "").strip():
            email_ready_total += 1
            if not (b.owner_email or "").strip():
                email_without_recipient += 1

    last_run = db.query(AutomationRun).order_by(AutomationRun.id.desc()).first()
    zones = db.query(AutomationZone).order_by(AutomationZone.id).all()
    return {
        "today": aggregate(today_start),
        "overnight": aggregate(night_start),
        "queue": {
            "emails_ready_total": email_ready_total,
            "emails_missing_recipient": email_without_recipient,
            "sites_waiting_validation": db.query(Business).filter(Business.status == "pending_validation").count(),
            "errors": db.query(Business).filter(Business.status == "error").count(),
        },
        "autopilot": {
            "enabled": bool(autopilot_scheduler),
            "scheduler": autopilot_scheduler.status() if autopilot_scheduler else None,
            "zones_enabled": len([z for z in zones if z.enabled]),
            "zones_total": len(zones),
            "auto_deploy": os.getenv("AUTOPILOT_AUTO_DEPLOY", "true").lower() == "true",
            "email_send_mode": "approval_required",
        },
        "last_run": {
            "id": last_run.id,
            "status": last_run.status,
            "trigger": last_run.trigger,
            "started_at": last_run.started_at.isoformat() if last_run and last_run.started_at else None,
            "finished_at": last_run.finished_at.isoformat() if last_run and last_run.finished_at else None,
            "summary": last_run.summary,
            "error": last_run.error,
            "current_business_id": last_run.current_business_id,
            "current_business_name": last_run.current_business_name,
            "current_stage": last_run.current_stage,
            "current_index": last_run.current_index or 0,
            "total_selected": last_run.total_selected or 0,
            "heartbeat_at": last_run.heartbeat_at.isoformat() if last_run.heartbeat_at else None,
            "stalled": bool(
                last_run.status == "running"
                and last_run.heartbeat_at
                and last_run.heartbeat_at < datetime.datetime.utcnow() - datetime.timedelta(minutes=45)
            ),
        } if last_run else None,
    }


@app.get("/automation/projects")
async def automation_projects(kind: str = "scanned", scope: str = "overnight", limit: int = 200, db: Session = Depends(get_db)):
    """List the exact projects behind a dashboard metric card."""
    start = _autopilot_window_start("night" if scope == "overnight" else "today")
    q = db.query(Business)
    if kind == "scanned":
        q = q.filter(Business.automation_last_scanned_at >= start)
    elif kind == "opportunities":
        q = q.filter(Business.automation_selected_at >= start)
    elif kind == "generated":
        q = q.filter(Business.generated_at >= start)
    elif kind == "deployed":
        q = q.filter(Business.deployed_at >= start)
    elif kind == "emails":
        q = q.filter(Business.email_ready_at >= start)
    elif kind == "warnings":
        q = q.filter(Business.automation_warning_at >= start)
    elif kind == "errors":
        q = q.filter(Business.automation_error_at >= start)
    else:
        raise HTTPException(status_code=400, detail="Type de liste inconnu.")

    rows = q.order_by(Business.opportunity_score.desc(), Business.updated_at.desc()).limit(max(1, min(500, limit))).all()
    return [{
        "id": b.id,
        "name": b.name,
        "address": b.address,
        "opportunity_score": b.opportunity_score or 0,
        "digital_health_score": b.digital_health_score or 0,
        "status": b.status,
        "website": b.website,
        "deployment_url": b.deployment_url,
        "email_status": b.email_status,
        "automation_source": b.automation_source,
        "automation_warning_message": b.automation_warning_message,
    } for b in rows]


@app.get("/automation/zones")
async def list_automation_zones(db: Session = Depends(get_db)):
    rows = db.query(AutomationZone).order_by(AutomationZone.id).all()
    return [{
        "id": z.id,
        "name": z.name,
        "query": z.query,
        "latitude": z.latitude,
        "longitude": z.longitude,
        "radius": z.radius,
        "enabled": z.enabled,
        "min_opportunity_score": z.min_opportunity_score,
        "max_sites_per_run": z.max_sites_per_run,
    } for z in rows]


@app.post("/automation/zones")
async def create_automation_zone(data: dict, db: Session = Depends(get_db)):
    name = str(data.get("name") or data.get("query") or "").strip()
    query = str(data.get("query") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Nom ou ville requis.")

    lat = data.get("latitude")
    lng = data.get("longitude")
    if lat is None or lng is None:
        if not query:
            raise HTTPException(status_code=400, detail="query requis si latitude/longitude absentes.")
        geo = await asyncio.to_thread(GoogleMapsService().geocode, query)
        if not isinstance(geo, dict) or "error" in geo:
            raise HTTPException(status_code=400, detail=f"Impossible de localiser {query}.")
        lat, lng = geo["lat"], geo["lng"]

    zone = AutomationZone(
        name=name,
        query=query or name,
        latitude=float(lat),
        longitude=float(lng),
        radius=max(100, min(5000, int(data.get("radius") or 1000))),
        enabled=bool(data.get("enabled", True)),
        min_opportunity_score=max(0, min(100, float(data.get("min_opportunity_score") or 62))),
        max_sites_per_run=max(0, min(20, int(data.get("max_sites_per_run") or 3))),
    )
    db.add(zone)
    db.commit()
    db.refresh(zone)
    return {"id": zone.id, "name": zone.name, "status": "created"}


@app.patch("/automation/zones/{zone_id}")
async def update_automation_zone(zone_id: int, data: dict, db: Session = Depends(get_db)):
    zone = db.query(AutomationZone).filter(AutomationZone.id == zone_id).first()
    if not zone:
        raise HTTPException(status_code=404, detail="Zone introuvable.")
    allowed = {"name", "query", "radius", "enabled", "min_opportunity_score", "max_sites_per_run"}
    for key, value in data.items():
        if key in allowed:
            setattr(zone, key, value)
    zone.radius = max(100, min(5000, int(zone.radius or 1000)))
    zone.min_opportunity_score = max(0, min(100, float(zone.min_opportunity_score or 62)))
    zone.max_sites_per_run = max(0, min(20, int(zone.max_sites_per_run or 3)))
    db.commit()
    return {"status": "updated"}


@app.delete("/automation/zones/{zone_id}")
async def delete_automation_zone(zone_id: int, db: Session = Depends(get_db)):
    zone = db.query(AutomationZone).filter(AutomationZone.id == zone_id).first()
    if not zone:
        raise HTTPException(status_code=404, detail="Zone introuvable.")
    db.delete(zone)
    db.commit()
    return {"status": "deleted"}


@app.post("/automation/run")
async def run_automation_now(background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Manual test button; refuses to stack a second healthy run."""
    stale_before = datetime.datetime.utcnow() - datetime.timedelta(minutes=45)
    active = db.query(AutomationRun).filter(
        AutomationRun.status == "running",
        AutomationRun.heartbeat_at.isnot(None),
        AutomationRun.heartbeat_at >= stale_before,
    ).order_by(AutomationRun.id.desc()).first()
    if active:
        raise HTTPException(
            status_code=409,
            detail=f"Un run est déjà en cours (#{active.id} · {active.current_business_name or 'scan'} · {active.current_stage or 'en cours'}).",
        )

    async def _run():
        try:
            await run_autopilot("manual")
        except Exception as exc:
            print(f"Autopilot manual run failed: {exc}")
    background_tasks.add_task(_run)
    return {"status": "started"}


@app.get("/automation/runs")
async def automation_runs(limit: int = 30, db: Session = Depends(get_db)):
    rows = db.query(AutomationRun).order_by(AutomationRun.id.desc()).limit(max(1, min(100, limit))).all()
    return [{
        "id": r.id,
        "trigger": r.trigger,
        "status": r.status,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
        "zones_processed": r.zones_processed,
        "businesses_scanned": r.businesses_scanned,
        "opportunities_selected": r.opportunities_selected,
        "sites_generated": r.sites_generated,
        "sites_deployed": r.sites_deployed,
        "emails_ready": r.emails_ready,
        "errors_count": r.errors_count,
        "warnings_count": r.warnings_count or 0,
        "summary": r.summary,
        "error": r.error,
    } for r in rows]


@app.get("/automation/scheduler/status")
async def automation_scheduler_status():
    if not autopilot_scheduler:
        return {"enabled": False, "detail": "Autopilot désactivé"}
    return autopilot_scheduler.status()


@app.post("/recalculate-scores")
async def recalculate_scores(db: Session = Depends(get_db)):
    """Recalcule Digital Health + Opportunity Score sur tous les prospects."""
    rows = db.query(Business).all()
    updated = 0
    for b in rows:
        before = (b.digital_health_score or 0, b.opportunity_score or 0)
        _refresh_scores(b)
        after = (b.digital_health_score or 0, b.opportunity_score or 0)
        if before != after:
            updated += 1
    db.commit()
    return {"recalculated": len(rows), "updated": updated}

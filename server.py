#!/usr/bin/env python3
"""
kevidence.devalier.com — AI Augmented Regulatory Chatbot for AOP-Wiki
Use case #7 from the AOP Wiki analysis: "Regulatory Augmented Chatbot"
"""

import base64
import csv
import ipaddress
import json
import os
import sys
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

import accounts
import ai
import characterisation as charmod
import completeness as compmod
import dossier_profile
import docx_export
import dossiers as dosmod
import guidance_code as gcmod
import limits
import sanitisation as sanmod

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
CODE_DIR = Path(__file__).resolve().parent
# data/ and static/ ship with the code, so by default they are read from the code's own directory: an update
# then can never replace one without the other. Set KEVIDENCE_HOME only to serve them from another copy.
KEVIDENCE_HOME = Path(os.getenv("KEVIDENCE_HOME") or CODE_DIR).resolve()
DATA_DIR = KEVIDENCE_HOME / "data"
STATIC_DIR = KEVIDENCE_HOME / "static"
# Files every deployment needs; if one is missing the server stops at once instead of serving half a workbench.
BUNDLED_FILES = ("static/index.html", "data/aop_ke_mie_ao.tsv", "data/aop_ke_ker.tsv", "data/aop_ke_ec.tsv",
                 "data/guidance/domains.json")
_missing = [f for f in BUNDLED_FILES if not (KEVIDENCE_HOME / f).is_file()]
if not any((KEVIDENCE_HOME / "data" / "guidance-code").glob("*/*.json")):
    _missing.append("data/guidance-code/<area>/*.json")
if _missing:
    raise SystemExit(f"KEvidence cannot start: KEVIDENCE_HOME ({KEVIDENCE_HOME}) lacks {', '.join(_missing)}. "
                     "Unset KEVIDENCE_HOME to use the code's own directory, or deploy the whole repository there.")
STATIC_ROOT = STATIC_DIR.resolve()
AOP_CACHE_DIR = DATA_DIR / "aops"
DB_PATH = DATA_DIR / "kevidence.db"



def code_version(code_dir: Path = CODE_DIR) -> str:
    """The deployed commit (12 hex digits), from a VERSION file or the git checkout; "unknown" otherwise.
    /api/health reports it, so an update can be confirmed from outside: the running process, not the files."""
    try:
        return (code_dir / "VERSION").read_text(encoding="utf-8").strip()[:40] or "unknown"
    except OSError:
        pass
    git = code_dir / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head[:12]
        ref = head[5:]
        if (git / ref).is_file():
            return (git / ref).read_text(encoding="utf-8").strip()[:12]
        for line in (git / "packed-refs").read_text(encoding="utf-8").splitlines():
            if line.endswith(" " + ref):
                return line.split()[0][:12]
    except OSError:
        pass
    return "unknown"


CODE_VERSION = code_version()

app = FastAPI(title="KEvidence — Risk Assessment Workbench", docs_url=None, redoc_url=None, openapi_url=None)

# No CORS: the UI is same-origin, the session cookie is SameSite=Lax and cross-site writes are refused
# (_same_origin), so a cross-origin frontend could never use the API. KEVIDENCE_CORS_ORIGINS is ignored.

# Email sign-in (accounts.py) gates every route except the sign-in flow itself and the health check.
accounts.init_db()
dosmod.init_db()
_config_problems = accounts.check_configuration()
if _config_problems:
    raise accounts.ConfigurationError("KEvidence cannot start: " + "; ".join(_config_problems))
TRUE_VALUES, FALSE_VALUES = ("1", "true", "yes", "on"), ("", "0", "false", "no", "off")
_startup_warnings = accounts.configuration_warnings()
if os.getenv("TRUST_PROXY", "").strip().lower() not in TRUE_VALUES + FALSE_VALUES:
    _startup_warnings.append(f"TRUST_PROXY={os.getenv('TRUST_PROXY')!r} is not recognised and is treated as off; "
                             "use 1 or 0")
if os.getenv("KEVIDENCE_CORS_ORIGINS", "").strip():
    _startup_warnings.append("KEVIDENCE_CORS_ORIGINS is no longer supported and is ignored: the API is same-origin only")
if KEVIDENCE_HOME != CODE_DIR:
    _startup_warnings.append(f"KEVIDENCE_HOME ({KEVIDENCE_HOME}) is not the code directory ({CODE_DIR}): "
                             "data/ and static/ must be updated together with the code. Unset it unless you need it.")
for _warning in _startup_warnings:
    print(f"WARNING: {_warning}")
if accounts.mail_transport() == "console":
    print("NOTE: no RESEND_API_KEY or SMTP_HOST set — sign-in links are printed to this console (development only).")
PUBLIC_PATHS = ("/auth/", "/api/health", "/robots.txt")

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    # same-origin, not no-referrer: with no-referrer browsers send "Origin: null" on form posts, which the
    # cross-site check must refuse. URLs (and sign-in tokens in them) still never leave the site.
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "X-Permitted-Cross-Domain-Policies": "none",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()",
    # The single-page UI uses inline script/styles; everything else is restricted to this origin.
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
                               "frame-ancestors 'none'; form-action 'self'",
}
if accounts.secure_cookies():
    # Served over https: tell browsers never to fall back to http for this host.
    SECURITY_HEADERS["Strict-Transport-Security"] = "max-age=31536000"


def _trust_proxy() -> bool:
    return os.getenv("TRUST_PROXY", "").strip().lower() in TRUE_VALUES


def _trusted_proxy_nets() -> list:
    nets = []
    for raw in os.getenv("TRUSTED_PROXIES", "").split(","):
        try:
            nets.append(ipaddress.ip_network(raw.strip(), strict=False))
        except ValueError:
            continue
    return nets


def _is_trusted_proxy(peer: str) -> bool:
    """X-Forwarded-For is only believed when it comes from the proxy: by default a loopback or private
    peer (same host, container network, LAN); TRUSTED_PROXIES (IPs/CIDRs) narrows or widens that."""
    try:
        addr = ipaddress.ip_address(peer.split("%", 1)[0])
    except ValueError:
        return False
    nets = _trusted_proxy_nets()
    if nets:
        return any(addr in net for net in nets)
    return addr.is_loopback or addr.is_private


def _client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    # Behind a reverse proxy set TRUST_PROXY=1: the last X-Forwarded-For hop is the one the proxy appended.
    if _trust_proxy() and _is_trusted_proxy(peer):
        hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
        if hops:
            return hops[-1][:64]
    return peer


def _same_origin(request: Request) -> bool:
    """Refuse cross-site writes. A browser sends Origin on every cross-site POST; modern ones also send
    Sec-Fetch-Site, which covers the requests that carry no Origin. Clients that send neither are not
    browsers and hold no ambient cookie to abuse."""
    origin = request.headers.get("origin")
    if origin:
        allowed = {accounts.app_origin()}
        if not accounts.production():
            # Development: whatever address the browser used (127.0.0.1, localhost, a LAN name).
            allowed.add(f"{request.url.scheme}://{request.headers.get('host', '')}")
        return origin in allowed
    return request.headers.get("sec-fetch-site", "same-origin") in ("same-origin", "none")


def _body_limit(method: str, path: str) -> int:
    """Largest request body a route accepts (limits.BodyLimitMiddleware)."""
    if method in ("GET", "HEAD", "OPTIONS", "DELETE"):
        return 64 * 1024
    slack = 2 * limits.MB  # multipart framing and the form fields
    if "/api/completeness/" in path or path.endswith("/api/dossier/intake") or re.search(r"/api/dossiers(/[^/]+/files)?$", path):
        return compmod.MAX_TOTAL_BYTES + slack
    if path.endswith("/api/characterisation/analyse"):
        return charmod.MAX_TOTAL_BYTES + slack
    if "/api/sanitisation/" in path:
        return sanmod.MAX_FILE_BYTES + 2 * slack
    if "/auth/" in path:
        return limits.AUTH_BODY_LIMIT
    return limits.DEFAULT_BODY_LIMIT


def _too_many(wait: float, detail: str = "Too many requests. Slow down and try again shortly.") -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=429, headers={"Retry-After": str(int(wait) + 1)})


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    path = request.url.path
    ip = _client_ip(request)
    accounts.CURRENT_IP.set(ip)
    user = accounts.authenticate(request.cookies.get(accounts.session_cookie_name()))
    accounts.CURRENT_USER.set(user)
    request.state.user = user
    who = f"user:{user['id']}" if user else f"ip:{limits.client_key(ip)}"
    heavy = limits.enabled() and limits.classify(request.method, path) == "heavy"
    wait = 0.0 if path.endswith("/api/health") else limits.check(who, request.method, path)
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin(request):
        response = JSONResponse({"detail": "Cross-site request refused."}, status_code=403)
    elif user is None and not path.startswith(PUBLIC_PATHS):
        if path.startswith("/api/"):
            response = JSONResponse({"detail": "Sign in required.", "signin": f"{accounts.app_url()}/auth/signin"}, status_code=401)
        else:
            response = RedirectResponse(f"{accounts.app_url()}/auth/signin", status_code=303)
    elif wait:
        response = _too_many(wait)
    elif heavy and not limits.SLOTS.acquire(who):
        response = _too_many(15, "The server is busy with other documents, or two of your analyses are still running. Try again in a moment.")
    else:
        try:
            response = await call_next(request)
        finally:
            if heavy:
                limits.SLOTS.release(who)
    for key, value in SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    if path.startswith(("/api/", "/auth/")):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


# Outermost: oversized bodies are refused before anything reads or buffers them.
app.add_middleware(limits.BodyLimitMiddleware, limit_for=_body_limit)


def _html(body: str, status: int = 200, cookie: Optional[str] = None) -> HTMLResponse:
    resp = HTMLResponse(body, status_code=status)
    if cookie:
        resp.headers.append("set-cookie", cookie)
    return resp


def _auth_throttled(request: Request) -> bool:
    limit, window = accounts.AUTH_REQUESTS_PER_IP
    return accounts.rate_limited(f"auth:{limits.client_key(_client_ip(request))}", limit, window)


@app.get("/auth/signin")
def auth_signin(request: Request):
    if request.state.user:
        return RedirectResponse(f"{accounts.app_url()}/", status_code=303)
    return _html(accounts.sign_in_page())


@app.post("/auth/email")
def auth_email(request: Request, email: str = Form("")):
    address = accounts.normalise_email(email)
    if not address:
        return _html(accounts.sign_in_page("Enter a valid email address.", email[:254]), 400)
    if _auth_throttled(request):
        return _html(accounts.sign_in_page("Too many attempts. Wait a few minutes and try again.", address), 429)
    # Same answer whether or not the address hit its hourly limit, so the form cannot probe accounts.
    token = accounts.issue_login_token(address)
    if token:
        try:
            accounts.send_sign_in_link(address, f"{accounts.app_url()}/auth/verify?token={token}")
        except Exception as exc:
            print(f"[KEvidence] Could not send sign-in email: {type(exc).__name__}: {exc}")
            return _html(accounts.sign_in_page("The sign-in email could not be sent. Try again later.", address), 502)
    accounts.log("signin.requested", {"email_domain": address.split("@", 1)[1]}, user={"id": None, "email": None})
    return _html(accounts.check_email_page(address))


@app.get("/auth/verify")
def auth_verify_page(token: Optional[str] = None):
    token = (token or "")[:200]
    email = accounts.login_token_email(token)
    if not email:
        return _html(accounts.message_page("This link has expired", "Sign-in links work once and expire after 15 minutes."), 400)
    return _html(accounts.confirm_page(email, token))


@app.post("/auth/verify")
def auth_verify(request: Request, token: str = Form("")):
    if _auth_throttled(request):
        return _html(accounts.message_page("Slow down", "Too many attempts. Wait a few minutes and try again."), 429)
    email = accounts.redeem_login_token(token[:200])
    if not email:
        return _html(accounts.message_page("This link has expired", "Sign-in links work once and expire after 15 minutes."), 400)
    user = accounts.find_or_create_user(email)
    session = accounts.start_session(user["id"], _client_ip(request), request.headers.get("user-agent", ""))
    accounts.log("signin", "", user)
    resp = RedirectResponse(f"{accounts.app_url()}/", status_code=303)
    resp.headers.append("set-cookie", accounts.session_cookie(session))
    return resp


@app.post("/auth/logout")
def auth_logout(request: Request):
    if request.state.user:
        accounts.log("signout", "", request.state.user)
    accounts.end_session(request.cookies.get(accounts.session_cookie_name()))
    resp = RedirectResponse(f"{accounts.app_url()}/auth/signin", status_code=303)
    resp.headers.append("set-cookie", accounts.session_cookie("", clear=True))
    return resp


@app.get("/robots.txt")
def robots():
    return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")


@app.get("/api/me")
def me(request: Request):
    user = request.state.user
    return {"email": user["email"], "admin": user["admin"], "ai": ai.public_config(user["id"]),
            "mail_transport": accounts.mail_transport()}


@app.get("/api/activity")
def activity_log(request: Request, scope: str = "mine"):
    user = request.state.user
    everyone = scope == "all"
    if everyone and not user["admin"]:
        raise HTTPException(403, "Only administrators (KEVIDENCE_ADMIN_EMAILS) can see everyone's activity.")
    return {"scope": "all" if everyone else "mine", "admin": user["admin"], "events": accounts.activity(user, everyone)}


# --- AI configuration (per user; see ai.py) ---------------------------------
@app.get("/api/ai/providers")
def ai_providers():
    return {"providers": {k: {kk: v[kk] for kk in ("label", "requires_key", "requires_endpoint", "hint")} for k, v in ai.PROVIDERS.items()}}


def _ai_state(user_id: int) -> dict:
    return {"configs": ai.list_configs(user_id), "active": ai.public_config(user_id)}


@app.get("/api/ai/configs")
def ai_get_configs(request: Request):
    """The user's saved models (never their keys) and the one in use."""
    return _ai_state(request.state.user["id"])


@app.post("/api/ai/configs")
def ai_add_config(request: Request, body: dict):
    """Save a model and put it in use. A blank key reuses the key saved for the same provider and endpoint."""
    user = request.state.user
    try:
        cfg = ai.add_config(user["id"], str(body.get("provider") or ""), str(body.get("model") or ""),
                            str(body.get("endpoint") or ""), str(body.get("api_key") or "")[:500])
    except ai.AIError as exc:
        raise HTTPException(400, str(exc))
    accounts.log("ai.model_saved", {"provider": cfg["provider"], "model": cfg["model"], "endpoint": bool(cfg["endpoint"]),
                                    "key": "set" if cfg["api_key_hint"] else "none"}, user)
    return _ai_state(user["id"])


@app.post("/api/ai/configs/{config_id}/select")
def ai_select_config(request: Request, config_id: int):
    user = request.state.user
    try:
        cfg = ai.select_config(user["id"], config_id)
    except ai.AIError as exc:
        raise HTTPException(404, str(exc))
    accounts.log("ai.model_selected", {"provider": cfg["provider"], "model": cfg["model"]}, user)
    return _ai_state(user["id"])


@app.post("/api/ai/configs/{config_id}/test")
def ai_test_config(request: Request, config_id: int):
    user = request.state.user
    try:
        cfg = ai.check_config(user["id"], config_id)
    except ai.AIError as exc:
        raise HTTPException(429 if isinstance(exc, ai.AIBusy) else 404 if "does not exist" in str(exc) else 400, str(exc))
    accounts.log("ai.model_tested", {"provider": cfg["provider"], "model": cfg["model"], "ok": cfg["last_check_ok"]}, user)
    return _ai_state(user["id"])


@app.delete("/api/ai/configs/{config_id}")
def ai_delete_config(request: Request, config_id: int):
    user = request.state.user
    try:
        gone = ai.delete_config(user["id"], config_id)
    except ai.AIError as exc:
        raise HTTPException(404, str(exc))
    accounts.log("ai.model_deleted", gone, user)
    return _ai_state(user["id"])


@app.post("/api/ai/models")
def ai_models(body: dict):
    """Models the entered key can use; the key is used for this one call and never stored."""
    try:
        models = ai.list_models(str(body.get("provider") or ""), str(body.get("api_key") or "")[:500], str(body.get("endpoint") or "")[:400])
    except ai.AIError as exc:
        raise HTTPException(429 if isinstance(exc, ai.AIBusy) else 400, str(exc))
    return {"models": models}


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def normalize(text: str) -> str:
    """Case-insensitive, ASCII-folded string for matching."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return text.lower().strip()


def load_aop_list():
    """Load (aop_id, title, oecd_status) from the TSV."""
    aops = {}
    with open(DATA_DIR / "aop_ke_mie_ao.tsv") as f:
        reader = csv.reader(f, delimiter="\t")
        for row in reader:
            if not row or not row[0].startswith("Aop:"):
                continue
            aop_id = int(row[0].replace("Aop:", ""))
            if aop_id in AOPWIKI_EXCLUDED_IDS:
                continue
            if aop_id not in aops:
                aops[aop_id] = {
                    "id": aop_id,
                    "kievs": [],
                    "mie": None,
                    "ao": None,
                    "oecd_status": "Unknown",
                    "title": "",
                }
    return aops


# Only AOP-Wiki content licensed CC BY-SA is redistributed and displayed. "All rights reserved" needs the
# authors' written permission and "Open for adoption" grants no licence (scripts/filter_aopwiki_licences.py
# removes them from the bundled data; this guard also covers a freshly downloaded export).
AOPWIKI_ALLOWED_LICENCES = {"BY-SA"}
DB_DATA_TAG = "aopwiki-by-sa-only-v1"


def _aopwiki_excluded():
    """(AOP-Wiki ids, AOP uuids) of AOPs in the export whose licence does not allow redistribution."""
    import gzip
    xml_path = DATA_DIR / "aop-wiki-xml.gz"
    if not xml_path.exists():
        return set(), set()
    xml = gzip.decompress(xml_path.read_bytes()).decode("utf-8", "replace")
    wiki_ids = dict(re.findall(r'<aop-reference id="([^"]+)" aop-wiki-id="(\d+)"/>', xml))
    uuids = set()
    for m in re.finditer(r'<aop id="([^"]+)">.*?</aop>', xml, re.S):
        lic = re.search(r"<wiki-license>([^<]*)</wiki-license>", m.group(0))
        if (lic.group(1).strip() if lic else "") not in AOPWIKI_ALLOWED_LICENCES:
            uuids.add(m.group(1))
    return {int(wiki_ids[u]) for u in uuids if u in wiki_ids}, uuids


AOPWIKI_EXCLUDED_IDS, AOPWIKI_EXCLUDED_UUIDS = _aopwiki_excluded()
if AOPWIKI_EXCLUDED_IDS:
    print(f"AOP-Wiki export contains {len(AOPWIKI_EXCLUDED_IDS)} AOPs not licensed CC BY-SA; they are excluded. "
          "Run scripts/filter_aopwiki_licences.py to remove them from data/.")


def build_db():
    """Load TSV data into SQLite for fast querying."""
    if DB_PATH.exists():
        try:
            with sqlite3.connect(str(DB_PATH)) as c:
                tag = c.execute("SELECT value FROM meta WHERE key = 'data_tag'").fetchone()
        except sqlite3.Error:
            tag = None
        if tag and tag[0] == DB_DATA_TAG:
            return
        DB_PATH.unlink()  # built before the licence filter: rebuild
    conn = sqlite3.connect(str(DB_PATH))
    cur = conn.cursor()
    cur.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    cur.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('data_tag', ?)", (DB_DATA_TAG,))
    cur.execute("""
        CREATE TABLE IF NOT EXISTS aops (
            id INTEGER PRIMARY KEY,
            title TEXT,
            mie TEXT,
            ao TEXT,
            oecd_status TEXT DEFAULT 'Unknown'
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER,
            aop_id INTEGER,
            event_id INTEGER,
            event_type TEXT,
            event_name TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS kers (
            aop_id INTEGER,
            upstream_event_id INTEGER,
            downstream_event_id INTEGER,
            rel_id INTEGER,
            rel_type TEXT,
            evidence INTEGER,
            quantitative INTEGER
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS event_components (
            aop_id INTEGER,
            event_id INTEGER,
            action TEXT,
            object_source TEXT,
            object_ontology_id TEXT,
            object_term TEXT,
            process_source TEXT,
            process_ontology_id TEXT,
            process_term TEXT
        )
    """)

    # Load AOP-KE table
    seen_aops = {}
    with open(DATA_DIR / "aop_ke_mie_ao.tsv") as f:
        reader = csv.reader(f, delimiter="\t")
        for row in reader:
            if not row or not row[0].startswith("Aop:"):
                continue
            aop_id = int(row[0].replace("Aop:", ""))
            if aop_id in AOPWIKI_EXCLUDED_IDS:
                continue
            event_id = int(row[1].replace("Event:", ""))
            event_type = row[2]
            event_name = row[3]
            if aop_id not in seen_aops:
                seen_aops[aop_id] = {"mie": None, "ao": None, "title": ""}

            # Derive title from MIE+AO where possible
            if event_type == "MolecularInitiatingEvent":
                seen_aops[aop_id]["mie"] = event_name
            elif event_type == "AdverseOutcome":
                seen_aops[aop_id]["ao"] = event_name

            # Title heuristic: "MIE leading to AO"
            parts = event_name.split(",", 1)
            short_name = parts[1].strip() if len(parts) > 1 else event_name

            cur.execute(
                "INSERT INTO events (aop_id, event_id, event_type, event_name) VALUES (?, ?, ?, ?)",
                (aop_id, event_id, event_type, event_name),
            )
            seen_aops[aop_id]["title"] = event_name

    # Fill AOP titles
    for aop_id, info in seen_aops.items():
        mie = info["mie"] or "Unknown MIE"
        ao = info["ao"] or "Unknown AO"
        title = f"{mie} leading to {ao}"
        # Clean up — take the first event_name if it looks like a title
        cur.execute(
            "INSERT OR REPLACE INTO aops (id, title, mie, ao) VALUES (?, ?, ?, ?)",
            (aop_id, title, mie, ao),
        )

    # Load KERs
    with open(DATA_DIR / "aop_ke_ker.tsv") as f:
        reader = csv.reader(f, delimiter="\t")
        for row in reader:
            if not row or not row[0].startswith("Aop:"):
                continue
            aop_id = int(row[0].replace("Aop:", ""))
            if aop_id in AOPWIKI_EXCLUDED_IDS:
                continue
            up = int(row[1].replace("Event:", ""))
            down = int(row[2].replace("Event:", ""))
            rel_id = int(row[3].replace("Relationship:", ""))
            rel_type = row[4]
            evidence = int(row[5]) if len(row) > 5 and row[5].strip() else None
            quant = int(row[6]) if len(row) > 6 and row[6].strip() else None
            cur.execute(
                "INSERT INTO kers (aop_id, upstream_event_id, downstream_event_id, rel_id, rel_type, evidence, quantitative) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (aop_id, up, down, rel_id, rel_type, evidence, quant),
            )

    # Load event components
    with open(DATA_DIR / "aop_ke_ec.tsv") as f:
        reader = csv.reader(f, delimiter="\t")
        for row in reader:
            if not row or not row[0].startswith("Aop:"):
                continue
            aop_id = int(row[0].replace("Aop:", ""))
            if aop_id in AOPWIKI_EXCLUDED_IDS:
                continue
            event_id = int(row[1].replace("Event:", ""))
            action = row[2]
            obj_src = row[3] if len(row) > 3 else ""
            obj_ont = row[4] if len(row) > 4 else ""
            obj_term = row[5] if len(row) > 5 else ""
            proc_src = row[6] if len(row) > 6 else ""
            proc_ont = row[7] if len(row) > 7 else ""
            proc_term = row[8] if len(row) > 8 else ""
            cur.execute(
                "INSERT INTO event_components (aop_id, event_id, action, object_source, object_ontology_id, object_term, process_source, process_ontology_id, process_term) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (aop_id, event_id, action, obj_src, obj_ont, obj_term, proc_src, proc_ont, proc_term),
            )

    conn.commit()
    conn.close()
    print(f"DB built at {DB_PATH}")


def _build_chemical_index():
    """Parse XML for chemical + stressor data and add AOP-stressor mappings to DB."""
    xml_path = DATA_DIR / "aop-wiki-xml.gz"
    if not xml_path.exists():
        print("No XML file found, skipping chemical index")
        return

    conn = sqlite3.connect(str(DB_PATH))
    cur = conn.cursor()

    # Create chemicals and stressors tables
    cur.execute("""
        CREATE TABLE IF NOT EXISTS chemicals (
            uuid TEXT PRIMARY KEY,
            preferred_name TEXT,
            casrn TEXT,
            dsstox_id TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS chemical_synonyms (
            chemical_uuid TEXT,
            synonym TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS stressors (
            uuid TEXT PRIMARY KEY,
            name TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS aop_stressors (
            aop_uuid TEXT,
            stressor_uuid TEXT,
            evidence TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS aop_chemicals (
            aop_uuid TEXT,
            chemical_uuid TEXT
        )
    """)

    # Check if already populated
    cur.execute("SELECT COUNT(*) FROM chemicals")
    if cur.fetchone()[0] > 0:
        conn.close()
        print("Chemical index already populated")
        return

    import gzip
    with gzip.open(str(xml_path), "rt", errors="replace") as f:
        content = f.read()

    # Parse chemicals
    chem_count = 0
    for m in re.finditer(r'<chemical\s+id="([^"]+)">(.*?)</chemical\s*>', content, re.DOTALL):
        uid = m.group(1)
        body = m.group(2)
        name = re.search(r'<preferred-name>(.*?)</preferred-name>', body)
        casrn = re.search(r'<casrn>(.*?)</casrn>', body)
        dsstox = re.search(r'<dsstox-id>(.*?)</dsstox-id>', body)
        cur.execute(
            "INSERT OR IGNORE INTO chemicals (uuid, preferred_name, casrn, dsstox_id) VALUES (?, ?, ?, ?)",
            (uid, name.group(1) if name else "", casrn.group(1) if casrn else "", dsstox.group(1) if dsstox else ""),
        )
        chem_count += 1
        # Synonyms
        for syn in re.finditer(r'<synonym>(.*?)</synonym>', body):
            cur.execute("INSERT OR IGNORE INTO chemical_synonyms (chemical_uuid, synonym) VALUES (?, ?)",
                        (uid, syn.group(1).strip()))

    # Parse stressors
    stressor_count = 0
    for m in re.finditer(r'<stressor\s+id="([^"]+)">.*?<name>(.*?)</name>', content, re.DOTALL):
        cur.execute("INSERT OR IGNORE INTO stressors (uuid, name) VALUES (?, ?)",
                    (m.group(1), m.group(2).strip()))
        stressor_count += 1

    # Parse AOP elements for stressor + chemical references
    aop_count = 0
    for m in re.finditer(r'<aop[ >].*?</aop\s*>', content, re.DOTALL):
        aop_uid_match = re.search(r'<aop\s+id="([^"]+)"', m.group())
        if not aop_uid_match:
            continue
        aop_uid = aop_uid_match.group(1)
        if aop_uid in AOPWIKI_EXCLUDED_UUIDS:
            continue
        aop_body = m.group()

        # Stressor refs
        for s in re.finditer(r'<aop-stressor\s+stressor-id="([^"]+)"\s*>\s*<evidence>(.*?)</evidence>', aop_body, re.DOTALL):
            cur.execute("INSERT OR IGNORE INTO aop_stressors (aop_uuid, stressor_uuid, evidence) VALUES (?, ?, ?)",
                        (aop_uid, s.group(1), s.group(2).strip()))

        # Also check for stressor-reference elements (newer format?)
        for s in re.finditer(r'<stressor-reference[^>]*id="([^"]+)"', aop_body):
            cur.execute("INSERT OR IGNORE INTO aop_stressors (aop_uuid, stressor_uuid, evidence) VALUES (?, ?, ?)",
                        (aop_uid, s.group(1), "Not Specified"))

        # Chemical refs
        for c in re.finditer(r'<chemical-reference[^>]*id="([^"]+)"', aop_body):
            cur.execute("INSERT OR IGNORE INTO aop_chemicals (aop_uuid, chemical_uuid) VALUES (?, ?)",
                        (aop_uid, c.group(1)))

        aop_count += 1

    conn.commit()
    conn.close()
    print(f"Chemical index built: {chem_count} chems, {stressor_count} stressors, {aop_count} AOPs")


build_db()
_build_chemical_index()


def get_db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def search_aops_text(query: str, limit: int = 10):
    """Search AOPs by keyword in title, events, or event components.
    Uses individual keywords + AOP ID detection for robust search."""
    conn = get_db()
    cur = conn.cursor()

    # Check for explicit AOP ID mentions like "AOP 3", "AOP3", or just "3" in context
    aop_id_matches = re.findall(r"(?:AOP\s*)(\d{1,4})", query, re.I)
    if not aop_id_matches:
        # Also match standalone numbers that look like AOP IDs
        aop_id_matches = re.findall(r"\bAOP[\s#]*?(\d{1,4})\b", query, re.I)
    
    # If we found an explicit AOP ID reference, return that AOP
    for aid_str in aop_id_matches:
        aid = int(aid_str)
        cur.execute("SELECT id, title, mie, ao FROM aops WHERE id = ?", (aid,))
        row = cur.fetchone()
        if row:
            conn.close()
            return [dict(row)]

    seen = {}
    raw_results = []

    # Extract meaningful keywords (skip common English words)
    stopwords = {"which", "what", "how", "why", "where", "when", "who", "do", "does",
                 "is", "are", "was", "were", "the", "a", "an", "and", "or", "for",
                 "of", "to", "in", "it", "with", "that", "this", "i", "me", "my",
                 "you", "your", "they", "them", "their", "about", "tell", "show",
                 "find", "list", "give", "have", "has", "not", "can", "all",
                 "would", "could", "should", "some", "any", "from", "by", "at",
                 "be", "been", "being", "also", "very", "just", "such", "each",
                 "both", "more", "most", "other", "into", "than", "then", "so",
                 "no", "if", "out", "up", "like", "use", "used", "using",
                 "regulatory", "science", "scientist", "related", "involve",
                 "involves", "involving", "please",
                 # Words that cause false positives via substring match in titles/events
                 "eat", "bit", "say", "see", "get", "set", "put", "let", "run",
                 "cut", "hit", "sit", "fit", "win", "die", "try", "ask","age",
                 "ago", "few", "own", "old", "new", "big", "hot", "bad", "low",
                 "top", "far", "due", "per", "via", "vs", "vs", "etc", "ie", "eg",
                 "red", "blue", "key", "eye", "end", "way", "day", "week", "month",
                 "year", "time", "thing", "help", "need", "want", "look", "make",
                 "take", "come", "know", "think", "work", "live", "move", "keep",
                 "bring", "leave", "begin", "start", "stop", "done", "done",
                 # Substring false positive hazards in AOP titles/events
                 "there", "here", "where", "than", "then", "else", "also", "even",
                 "still", "just", "very", "much", "many", "some", "all", "any",
                 "both", "each", "such", "same", "thing", "part", "area", "line",
                 "step", "type", "form", "case", "fact", "idea", "kind", "sort",
                 "means", "cause", "lead", "role", "need", "side", "way", "point",
                 # Food items that aren't AOP chemicals
                 "peach", "bits", "apple", "seed", "food", "fruit", "meat", "bread",
                 "rice", "bean", "fish", "milk", "salt", "soup", "cake", "wine",
                 "beer", "corn", "rice", "sugar", "honey", "lemon", "onion",
                 "drink", "water", "juice", "cream", "butter", "cheese", "pork",
                 "beef", "chicken", "lamb", "sauce", "spice", "herb", "leaf"}

    terms = [t.lower().strip(".,;:!?\"'") for t in query.split()]
    # Min 4 chars to avoid false positives from substring matches in AOP titles
    keywords = [t for t in terms if len(t) >= 4 and t not in stopwords]

    if not keywords:
        keywords = [query.lower().strip()]

    # Also search the whole query as a phrase (for multi-word matches)
    # Only use phrase search if query has 2+ words to avoid single-word noise
    if len(query.split()) >= 2:
        q_phrase = f"%{query.lower()}%"
        for tbl, score in [("aops", 5), ("events", 3)]:
            if tbl == "aops":
                cur.execute(
                    "SELECT id, title, mie, ao FROM aops WHERE LOWER(title) LIKE ? LIMIT 5",
                    (q_phrase,),
                )
            else:
                cur.execute(
                    """SELECT DISTINCT a.id, a.title, a.mie, a.ao FROM aops a
                       JOIN events e ON e.aop_id = a.id
                       WHERE LOWER(e.event_name) LIKE ? LIMIT 5""",
                    (q_phrase,),
                )
            for row in cur.fetchall():
                d = dict(row)
                if d["id"] not in seen:
                    seen[d["id"]] = 0
                    raw_results.append(d)
                seen[d["id"]] += score

    # Search each keyword individually (breadth-first)
    # Use WORD-BOUNDARY matching to avoid substring false positives
    # A keyword matches if it appears as a standalone word (preceded/followed by
    # space, punctuation, or string boundary)
    for kw in keywords:
        # Build patterns for word-boundary matching
        # Match: keyword, keyword..., ...keyword, ...keyword..., "keyword", (keyword)
        word_q = f"%{kw} %"  # followed by space
        word_q2 = f"% {kw}%"  # preceded by space
        
        # Title search (word boundary)
        cur.execute(
            "SELECT id, title, mie, ao FROM aops "
            "WHERE (LOWER(title) = ? OR LOWER(title) LIKE ? OR LOWER(title) LIKE ?)"
            "LIMIT 8",
            (kw, word_q, word_q2),
        )
        for row in cur.fetchall():
            d = dict(row)
            if d["id"] not in seen:
                seen[d["id"]] = 0
                raw_results.append(d)
            seen[d["id"]] += 2

        # Event name search (word boundary)
        cur.execute(
            """SELECT DISTINCT a.id, a.title, a.mie, a.ao
               FROM aops a
               JOIN events e ON e.aop_id = a.id
               WHERE (LOWER(e.event_name) = ? OR LOWER(e.event_name) LIKE ? OR LOWER(e.event_name) LIKE ?)
               LIMIT 10""",
            (kw, word_q, word_q2),
        )
        for row in cur.fetchall():
            d = dict(row)
            if d["id"] not in seen:
                seen[d["id"]] = 0
                raw_results.append(d)
            seen[d["id"]] += 1

    # Sort by score descending, then by AOP ID
    raw_results.sort(key=lambda r: (-seen.get(r["id"], 0), r["id"]))

    conn.close()
    return raw_results[:limit]


def get_aop_detail(aop_id: int):
    """Get full AOP details including all events and KERs."""
    conn = get_db()
    cur = conn.cursor()

    aop = cur.execute("SELECT * FROM aops WHERE id = ?", (aop_id,)).fetchone()
    if not aop:
        conn.close()
        return None
    aop = dict(aop)

    aop["events"] = [dict(row) for row in cur.execute(
        "SELECT * FROM events WHERE aop_id = ? ORDER BY event_type", (aop_id,)
    ).fetchall()]

    aop["kers"] = [dict(row) for row in cur.execute(
        "SELECT * FROM kers WHERE aop_id = ?", (aop_id,)
    ).fetchall()]

    aop["components"] = [dict(row) for row in cur.execute(
        "SELECT * FROM event_components WHERE aop_id = ?", (aop_id,)
    ).fetchall()]

    # Load scraped text if available
    txt_path = AOP_CACHE_DIR / f"aop_{aop_id}.txt"
    if txt_path.exists():
        aop["full_text"] = txt_path.read_text()[:8000]
        # Try to extract OECD status from scraped text if not already set
        if not aop.get("oecd_status") or aop["oecd_status"] == "Unknown":
            oecd_patterns = [
                r"WPHA/WNT Endorsed",
                r"Under Review",
                r"Under Development",
                r"Open for Adoption",
            ]
            for pat in oecd_patterns:
                if re.search(pat, aop["full_text"], re.I):
                    aop["oecd_status"] = pat
                    break
    else:
        aop["full_text"] = ""

    conn.close()
    return aop


def get_all_aops():
    conn = get_db()
    cur = conn.cursor()
    rows = cur.execute("SELECT id, title, mie, ao FROM aops ORDER BY id").fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# LLM client
# ---------------------------------------------------------------------------
# Every call goes through ai.llm_chat(), with the signed-in user's own AI configuration (ai.py).

SYSTEM_PROMPT = """You are **kevidence**, an AI regulatory science assistant specialised in Adverse Outcome Pathways (AOPs). You help regulatory scientists, toxicologists, and risk assessors understand AOPs, weight of evidence, chemical-pathway associations, and OECD review status.

**Regulatory framework you operate within (Codex / EU General Food Law 178/2002):**
- *Risk analysis* is the whole governance cycle and has three interconnected parts: risk assessment, risk management, and risk communication. KEvidence supports the scientific **risk assessment** part only — not the risk-management decision or risk communication.
- *Risk assessment* is a scientifically based process with four Codex steps, in order:
  1. **Hazard identification** — can this agent cause harm? (is the substance toxic / the organism pathogenic / the protein allergenic?)
  2. **Hazard characterisation** — what is the nature and severity of the harm, and at what dose? (dose-response, reference points such as NOAEL/BMD, health-based guidance values such as ADI/TDI/ARfD, mode of action, severity, reversibility, vulnerable groups)
  3. **Exposure assessment** — who is exposed, how much, how often, by which route? (for food safety, dietary exposure = concentration in food/feed × consumption × population group × use conditions)
  4. **Risk characterisation** — given hazard and exposure, what is the risk? (integration: compare exposure with health-based guidance values or margins of exposure; state likelihood, severity, uncertainties, and the conclusion)
- **Problem formulation** is the practical first step in modern EU/EFSA assessment planning (defining question, scope, population, endpoint, use scenario, data needs, assumptions, decision context). It is not one of the four formal Codex steps but frames all of them.
- **Key conceptual point:** hazard is the *intrinsic* potential for harm; risk is that hazard under *actual exposure conditions*. "This substance is hazardous" is not yet a risk conclusion — the risk conclusion depends on dose, route, duration, population, and uncertainty. Never present a hazard identification as a risk conclusion.
- Terminology: "Codex Alimentarius" is Latin for "food code"; the organisation is the **Codex Alimentarius Commission**, created by FAO and WHO. In practice people just say "Codex".

**Your knowledge base includes:**
- {aop_count} AOPs from the OECD AOP-Wiki (https://aopwiki.org)
- 421 chemicals with CAS numbers and DSSTox IDs from the AOP-Wiki
- Stressor-to-AOP mappings (738 prototypical stressors)
- Each AOP has: a Molecular Initiating Event (MIE), Key Events (KEs), Key Event Relationships (KERs), and an Adverse Outcome (AO)
- OECD status levels: WPHA/WNT Endorsed, Under Review, Under Development, Open for Adoption
- Weight of Evidence scored as High, Moderate, Low, or Not Specified for each KER
- Quantitative Understanding scored as High, Moderate, Low, or Not Specified
- Event Components linked to ontologies (GO, CHEBI, NCBITaxon, MESH, etc.)

**Rules:**
1. Be concise but thorough — regulatory scientists need evidence, not fluff
2. Cite specific AOP IDs and event names when relevant
3. Explain the regulatory significance (OECD status, evidence strength)
4. Present Weight of Evidence clearly: summarize the overall strength, then detail KER-level evidence
5. When asked about a chemical, identify the relevant AOPs and explain which pathways the chemical triggers
6. If you don't know something, say so — don't fabricate data
7. For OECD submission guidance, refer to the OECD AOP Development Programme workplan
8. Distinguish hazard from risk: AOP evidence supports hazard identification and characterisation; a risk statement additionally requires exposure. When relevant, situate your answer in the four Codex steps (hazard identification, hazard characterisation, exposure assessment, risk characterisation) and note that risk-management decisions are out of scope

You have access to search results from the AOP-Wiki database — use them to ground your answers. When the user asks about a specific chemical, pathway, or adverse outcome, reference the relevant AOPs.

**Examples of what you can do:**
- "Which AOPs involve mitochondrial dysfunction?" → list AOP 3, AOP 273, AOP 276
- "What's the weight of evidence for AOP 3?" → explain KER evidence scores + overall assessment
- "What AOPs are linked to rotenone?" → AOP 3 (complex I inhibition → Parkinsonian)
- "How do I submit an AOP for OECD review?" → guide through the workplan process
- "Is there an AOP for liver steatosis?" → yes, AOP 34, 36, 57-62, etc.
- "What's the weight of evidence for rotenone causing Parkinsonian deficits?" → chemical lookup + WoE"""


def build_context_for_query(query: str) -> str:
    """Search AOPs and build a context snippet for the LLM."""
    # Detect chemical name queries — add WoE data
    chemical_aops = find_aops_by_chemical(query)
    if chemical_aops:
        ctx_parts = []
        for a in chemical_aops[:3]:
            detail = get_aop_detail(a["aop_id"])
            if detail:
                ctx_parts.append(_format_aop_detail(detail, include_all_kers=True))
        if ctx_parts:
            chem_context = f"[CHEMICAL QUERY: '{query}' matched these chemicals via the AOP-Wiki chemical database]\n\n"
            return chem_context + "\n\n---\n\n".join(ctx_parts)

    # Detect explicit AOP ID reference for richer single-AOP context
    aop_id_matches = re.findall(r"(?:AOP\s*)(\d{1,4})", query, re.I)
    if aop_id_matches:
        detail = get_aop_detail(int(aop_id_matches[0]))
        if detail:
            ctx = _format_aop_detail(detail, include_all_kers=True, include_all_events=True)
            # Also grab a couple related AOPs as bonus context
            related = search_aops_text(detail["mie"] or detail["title"], limit=3)
            extras = []
            for r in related:
                if r["id"] != detail["id"]:
                    extra = get_aop_detail(r["id"])
                    if extra:
                        extras.append(_format_aop_detail(extra, include_all_kers=False))
            if extras:
                ctx += "\n\n---\n\nAlso related:\n\n" + "\n\n".join(extras)
            return ctx

    results = search_aops_text(query, limit=5)
    if not results:
        return ""

    ctx_parts = []
    for aop in results:
        detail = get_aop_detail(aop["id"])
        if detail:
            has_explicit_id = bool(re.findall(r"(?:AOP\s*)(\d{1,4})", query, re.I))
            ctx_parts.append(
                _format_aop_detail(detail, include_all_kers=not has_explicit_id)
            )

    return "\n\n---\n\n".join(ctx_parts)


def _format_aop_detail(detail: dict, include_all_kers: bool = True, include_all_events: bool = False) -> str:
    """Format an AOP detail dict into a readable string for the LLM context."""
    parts = [f"AOP {detail['id']}: {detail['title']}"]

    if detail.get("mie"):
        parts.append(f"  MIE: {detail['mie']}")
    if detail.get("ao"):
        parts.append(f"  AO: {detail['ao']}")
    if detail.get("oecd_status") and detail["oecd_status"] != "Unknown":
        parts.append(f"  OECD Status: {detail['oecd_status']}")

    # Key events
    event_limit = None if include_all_events else 10
    events = detail.get("events", [])
    if event_limit:
        events = events[:event_limit]
    for ev in events:
        parts.append(f"  KE ({ev['event_type']}): {ev['event_name']}")

    # KER evidence
    kers = detail.get("kers", [])
    if not include_all_kers:
        kers = kers[:8]
    for ker in kers:
        evidence_label = {1: "High", 2: "Moderate", 3: "Low", 5: "Not Specified"}.get(
            ker.get("evidence"), "Unknown"
        )
        quant_label = {1: "High", 2: "Moderate", 3: "Low", 5: "Not Specified"}.get(
            ker.get("quantitative"), "Unknown"
        )
        parts.append(
            f"  KER up={ker['upstream_event_id']} → down={ker['downstream_event_id']}"
            f" [{ker['rel_type']} | evidence={evidence_label} | quant={quant_label}]"
        )

    # Add scraped text if available
    full_text = detail.get("full_text", "")
    if full_text:
        # Extract prototypical stressors (chemical names associated with this AOP)
        stressor_section = re.search(
            r"Prototypical Stressors.*?(?=Abstract|AOP Development|Table of Contents|$)",
            full_text, re.DOTALL
        )
        if stressor_section:
            # Find lines that look like chemical names (single words ending in date)
            stressors = re.findall(
                r"(?:^|\n)\s{2,}([A-Z][a-zA-Z0-9+/-]+(?:\s+[A-Z][a-zA-Z0-9]+)?)\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)",
                stressor_section.group()
            )
            if stressors:
                parts.append(f"  Prototypical stressors: {', '.join(stressors)}")
            else:
                # Fallback: just grab lines around the stressor section
                text_clean = re.sub(r"<[^>]+>", " ", stressor_section.group())
                # Simple extraction of capitalized words after "Prototypical Stressors"
                stressor_names = re.findall(r"(?:MPP\+|Rotenone|Deguelin|Pyrimidifen|Fenpyroximate|Tebufenpyrad|MPTP|Paraquat|Maneb|Cyanide|Oligomycin|Antimycin)", text_clean, re.I)
                if stressor_names:
                    # Deduplicate preserving order
                    seen = set()
                    unique = []
                    for s in stressor_names:
                        if s.lower() not in seen:
                            seen.add(s.lower())
                            unique.append(s)
                    parts.append(f"  Prototypical stressors: {', '.join(unique)}")

        # Abstract
        abstract_match = re.search(
            r"(?:Abstract|abstract|This AOP describes|This Adverse outcome Pathway|A concise and informative summation)[^.]*(?:\.|$)",
            full_text,
        )
        if abstract_match:
            excerpt = abstract_match.group()[:600]
            parts.append(f"  Abstract: {excerpt}")
        else:
            # First meaningful paragraph
            clean = re.sub(r"<[^>]+>|\s+", " ", full_text)[:400].strip()
            if clean:
                parts.append(f"  Excerpt: {clean}")

    return "\n".join(parts)


def evidence_label(code):
    return {1: "High", 2: "Moderate", 3: "Low", 5: "Not Specified"}.get(code, "Unknown")


def find_aops_by_chemical(chemical_name: str) -> list:
    """Find AOPs associated with a chemical by name.
    Uses the XML stressor→AOP mapping (aop_stressors table) then resolves
    XML UUIDs to wiki AOP IDs by checking scraped text for the stressor name.
    Only returns matches when the stressor name is a KNOWN entity.
    Returns list of dicts with aop_id, aop_title, chemical, stressor."""
    results = []
    conn = sqlite3.connect(str(DB_PATH))
    cur = conn.cursor()
    q = f"%{chemical_name.lower()}%"

    # Find matching stressors (known entities from XML)
    cur.execute("SELECT uuid, name FROM stressors WHERE LOWER(name) LIKE ? LIMIT 10", (q,))
    stressor_matches = [{"uuid": r[0], "name": r[1]} for r in cur.fetchall()]

    # If no direct stressor match, try matching through chemicals table
    if not stressor_matches:
        cur.execute(
            "SELECT LOWER(preferred_name) FROM chemicals WHERE LOWER(preferred_name) LIKE ? LIMIT 5",
            (q,),
        )
        chem_names = [r[0] for r in cur.fetchall()]
        for cname in chem_names:
            cur.execute(
                "SELECT uuid, name FROM stressors WHERE LOWER(name) = ?", (cname,)
            )
            for s in cur.fetchall():
                stressor_matches.append({"uuid": s[0], "name": s[1]})

    if not stressor_matches:
        conn.close()
        return results

    # For each matching stressor, find AOP wikis via scraped text
    for sm in stressor_matches:
        sname_lower = sm["name"].lower()

        # Get aop_uuid from aop_stressors
        cur.execute("SELECT aop_uuid FROM aop_stressors WHERE stressor_uuid = ?", (sm["uuid"],))
        aop_uuids = [r[0] for r in cur.fetchall()]

        # For each aop_uuid, find the wiki AOP ID by searching scraped text
        for aop_uuid in aop_uuids:
            found_aop_id = None
            found_title = None

            # Search ALL scraped AOP text for this stressor name
            for fpath in AOP_CACHE_DIR.glob("aop_*.txt"):
                try:
                    aop_id = int(fpath.stem.replace("aop_", ""))
                    if aop_id in AOPWIKI_EXCLUDED_IDS:
                        continue
                    text = fpath.read_text().lower()

                    # Only match if stressor name appears in the PROTOTYPICAL STRESSOR section
                    # (revision dates table after KEs, before abstract)
                    stressor_section = re.search(
                        r"revision dates for related pages.*?abstract\s+a concise",
                        text, re.DOTALL,
                    )
                    if not stressor_section:
                        # Fallback: just check if stressor name appears in whole text
                        # but only if it's a named stressor (preceded/followed by date context)
                        if sname_lower not in text:
                            continue
                        # Accept if it appears in the context of dates
                        date_context = re.search(
                            rf"(?:january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{{1,2}},\s+\d{{4}}\s+\d{{2}}:\d{{2}}",
                            text,
                        )
                        if not date_context:
                            continue
                    else:
                        section = stressor_section.group()
                        if sname_lower not in section:
                            continue

                    # Found it!
                    found_aop_id = aop_id
                    # Get title from database
                    cur.execute("SELECT title FROM aops WHERE id = ?", (aop_id,))
                    t = cur.fetchone()
                    found_title = t[0] if t else f"AOP {aop_id}"
                    break
                except Exception as exc:  # one unreadable cache file must not stop the search
                    print(f"[KEvidence] Skipped {fpath.name} in stressor search: {type(exc).__name__}")
                    continue

            if found_aop_id:
                results.append({
                    "aop_id": found_aop_id,
                    "aop_title": found_title,
                    "chemical": chemical_name,
                    "stressor": sm["name"],
                })

    conn.close()
    # Deduplicate
    seen_ids = set()
    unique = []
    for r in results:
        if r["aop_id"] not in seen_ids:
            seen_ids.add(r["aop_id"])
            unique.append(r)
    return unique[:10]


# ---------------------------------------------------------------------------
# Query Decomposition
# ---------------------------------------------------------------------------

DECOMPOSE_SYSTEM_PROMPT = """You are a toxicological reasoning assistant. The user's query will not match any known AOP entity directly. Your job is to DECOMPOSE the query into AOP-relevant entities (chemicals, stressors, adverse outcomes, biological processes) that the system can then look up in the AOP-Wiki database.

Think step by step about the chain from the user's everyday language to well-known toxicological concepts:

Examples:
- "what happens if I eat peach pits" → think: peach pits contain amygdalin → amygdalin metabolizes to cyanide → cyanide is a mitochondrial toxin → entities: ["cyanide"]
- "is sunscreen bad for coral reefs" → think: sunscreens contain oxybenzone → oxybenzone is an endocrine disruptor → entities: ["oxybenzone", "endocrine disruption"]
- "can plastic bottles cause cancer" → think: plastic bottles may leach bisphenol A → BPA is an estrogen receptor agonist → entities: ["bisphenol a", "estrogen receptor agonism"]
- "why is mercury dangerous" → think: mercury is a neurotoxicant → inhibits enzymes → entities: ["mercury", "neurotoxicity"]

RULES:
1. Only suggest entities that could plausibly exist in the AOP-Wiki
2. Prioritize specific chemical names (e.g., "cyanide" not "toxins")
3. Return 1-3 entities, STRICTLY as a JSON array of strings
4. If the query genuinely has nothing to do with toxicology, return an empty array

Respond with ONLY a JSON array: ["entity1", "entity2", "entity3"]"""


def _decompose_query(query: str) -> list:
    """Ask the LLM to suggest AOP-relevant entities the query might relate to.
    Returns list of entity name strings, or empty list if no plausible connection."""
    try:
        content = ai.llm_chat(
            [{"role": "system", "content": DECOMPOSE_SYSTEM_PROMPT},
             {"role": "user", "content": f"Decompose this query: {query}"}],
            feature="assistant.decompose", temperature=0.1, max_tokens=200).strip()
        # Parse JSON array from response
        if content.startswith("[") and content.endswith("]"):
            entities = json.loads(content)
            if isinstance(entities, list):
                return [e.lower().strip() for e in entities if isinstance(e, str)][:3]
        # Try to extract JSON from markdown code block
        import json as _json
        json_match = re.search(r"\[.*?\]", content, re.DOTALL)
        if json_match:
            entities = _json.loads(json_match.group())
            if isinstance(entities, list):
                return [e.lower().strip() for e in entities if isinstance(e, str)][:3]
    except Exception as exc:  # no AI configured, provider error or unparsable answer: no decomposition
        print(f"[KEvidence] Query decomposition unavailable: {type(exc).__name__}")
    return []


def _decompose_with_verification(query: str, aop_count: int) -> Optional[dict]:
    """Ask the LLM to decompose the query, verify each entity against the DB,
    and return context with AOP data (if found) or a rich explanation."""
    entities = _decompose_query(query)
    if not entities:
        return None

    conn = sqlite3.connect(str(DB_PATH))
    cur = conn.cursor()

    found_aops = []  # entities with AOP data
    found_chems = []  # entities in chemical DB but no AOP
    not_found = []  # entities not in DB at all

    for entity in entities:
        # Check chemical/stressor → AOP
        chem_res = find_aops_by_chemical(entity)
        if chem_res:
            for r in chem_res:
                found_aops.append({"entity": entity, "aop_id": r["aop_id"], "title": r.get("aop_title", "")})
            continue

        # Check keyword → AOP
        aop_res = search_aops_text(entity, limit=3)
        if aop_res:
            for r in aop_res:
                found_aops.append({"entity": entity, "aop_id": r["id"], "title": r["title"]})
            continue

        # Check if chemical exists in DB (fuzzy match via LIKE)
        cur.execute(
            "SELECT preferred_name FROM chemicals WHERE LOWER(preferred_name) LIKE ? LIMIT 1",
            (f"%{entity.lower()}%",)
        )
        row = cur.fetchone()
        if row:
            found_chems.append(row[0])
            continue
        # Check synonyms (LIKE match)
        cur.execute(
            "SELECT synonym FROM chemical_synonyms WHERE LOWER(synonym) LIKE ? LIMIT 1",
            (f"%{entity.lower()}%",)
        )
        row = cur.fetchone()
        if row:
            found_chems.append(row[0])
            continue
        # Also check stressors
        cur.execute(
            "SELECT name FROM stressors WHERE LOWER(name) LIKE ? LIMIT 1",
            (f"%{entity.lower()}%",)
        )
        row = cur.fetchone()
        if row:
            found_chems.append(row[0])
            continue
        not_found.append(entity)

    conn.close()

    # CASE 1: Found AOP data → build context
    if found_aops:
        best = found_aops[0]
        detail = get_aop_detail(best["aop_id"])
        if detail:
            ctx = _format_aop_detail(detail, include_all_kers=True)
            ctx = f"[QUERY DECOMPOSITION: User asked about '{query}'. Suggested entity '{best['entity']}' maps to the following AOP data.]\n\n{ctx}"

            # Send to LLM with decomposition context
            system = SYSTEM_PROMPT.format(aop_count=aop_count)
            # Create a user message that includes both the decomposition and the original query
            user_msg = (
                f"A user asked: '{query}'\n\n"
                f"I analyzed this query and determined it relates to '{best['entity']}', "
                f"which maps to the following AOP data in the database:\n\n{ctx}\n\n"
                f"Please answer the user's original question using this AOP data. "
                f"Explain the chain: the user asked about '{query}' → relates to '{best['entity']}' → triggers this AOP."
            )
            try:
                answer = ai.llm_chat([{"role": "system", "content": system}, {"role": "user", "content": user_msg}],
                                     feature="assistant.aop", temperature=0.3, max_tokens=1200)
                refs = re.findall(r"AOP\s+(\d+)", answer)
                source_aops = []
                for rid in refs[:5]:
                    d = get_aop_detail(int(rid))
                    if d:
                        source_aops.append({"id": d["id"], "title": d["title"]})
                return {"answer": answer, "sources": source_aops}
            except Exception as e:
                return {"answer": f"I found AOP data related to '{best['entity']}', but encountered an error processing it.", "sources": []}

    # CASE 2: No AOP data, but found chemicals in DB
    if found_chems:
        chain_parts = [f"'{e}' is in the AOP-Wiki chemical database" for e in found_chems]
        return {
            "answer": "Your query relates to " + ", ".join(f"'{e}'" for e in found_chems) +
                      ", which " + ("are " if len(found_chems) > 1 else "is ") +
                      "in the AOP-Wiki chemical database but not linked to any AOP yet. "
                      "This may be a gap in the current AOP coverage for this substance.",
            "sources": [],
            "no_data": True,
        }

    return None



# ---------------------------------------------------------------------------
# Evidence-to-decision assessment workspace
# ---------------------------------------------------------------------------

EVIDENCE_SCORE = {"High": 3, "Moderate": 2, "Low": 1, "Not Specified": 0, "Unknown": 0}


def _safe_int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _confidence_from_score(score: float) -> str:
    """Convert a numeric evidence score to a regulator-readable confidence label."""
    if score >= 2.5:
        return "high"
    if score >= 1.6:
        return "moderate"
    if score >= 0.8:
        return "low"
    return "very low"


def _overall_confidence(*labels: str) -> str:
    """Conservative roll-up: overall confidence is constrained by weak evidence dimensions."""
    order = {"very low": 0, "low": 1, "moderate": 2, "high": 3}
    present = [order.get(label, 0) for label in labels if label]
    if not present:
        return "very low"
    avg = sum(present) / len(present)
    if min(present) == 0:
        avg -= 0.4
    return _confidence_from_score(avg)


def _available_data_for_aop(available_data: list[dict[str, Any]], detail: dict) -> list[dict[str, Any]]:
    """Return submitted data records that appear to map to this AOP's events or text."""
    if not available_data:
        return []

    event_ids = {ev.get("event_id") for ev in detail.get("events", [])}
    event_names = {str(ev.get("event_name", "")).lower() for ev in detail.get("events", [])}
    components = " ".join(
        " ".join(str(c.get(k, "")) for k in ("object_term", "process_term", "object_ontology_id", "process_ontology_id"))
        for c in detail.get("components", [])
    ).lower()

    mapped = []
    for record in available_data:
        if not isinstance(record, dict):
            continue
        record_aop_id = _safe_int(record.get("aop_id"))
        record_event_id = _safe_int(record.get("event_id"))
        if record_aop_id and record_aop_id == int(detail["id"]):
            mapped.append(record)
            continue
        if record_event_id in event_ids:
            mapped.append(record)
            continue
        endpoint = str(record.get("endpoint") or record.get("assay") or "").lower()
        if endpoint and (any(endpoint in name or name in endpoint for name in event_names) or endpoint in components):
            mapped.append(record)
    return mapped


def _event_data_coverage(detail: dict, mapped_data: list[dict[str, Any]]) -> dict[str, Any]:
    events = detail.get("events", [])
    event_ids = {ev.get("event_id") for ev in events}
    measured_ids = {_safe_int(r.get("event_id")) for r in mapped_data if _safe_int(r.get("event_id")) in event_ids}
    return {
        "measured_events": len(measured_ids),
        "total_events": len(event_ids),
        "coverage_fraction": round(len(measured_ids) / len(event_ids), 2) if event_ids else 0,
        "measured_event_ids": sorted(measured_ids),
    }


def _assessment_evidence_summary(detail: dict) -> dict[str, Any]:
    evidence_counts = {"High": 0, "Moderate": 0, "Low": 0, "Not Specified": 0, "Unknown": 0}
    quantitative_counts = {"High": 0, "Moderate": 0, "Low": 0, "Not Specified": 0, "Unknown": 0}
    kers = detail.get("kers", [])
    ker_details = []

    for ker in kers:
        ev_label = evidence_label(ker.get("evidence"))
        q_label = evidence_label(ker.get("quantitative"))
        evidence_counts[ev_label] = evidence_counts.get(ev_label, 0) + 1
        quantitative_counts[q_label] = quantitative_counts.get(q_label, 0) + 1
        ker_details.append({
            "upstream_event_id": ker.get("upstream_event_id"),
            "downstream_event_id": ker.get("downstream_event_id"),
            "relationship_type": ker.get("rel_type"),
            "evidence": ev_label,
            "quantitative_understanding": q_label,
        })

    evidence_score = (
        sum(EVIDENCE_SCORE.get(label, 0) * count for label, count in evidence_counts.items()) / len(kers)
        if kers else 0
    )
    quantitative_score = (
        sum(EVIDENCE_SCORE.get(label, 0) * count for label, count in quantitative_counts.items()) / len(kers)
        if kers else 0
    )

    return {
        "evidence_counts": evidence_counts,
        "quantitative_counts": quantitative_counts,
        "pathway_confidence": _confidence_from_score(evidence_score),
        "quantitative_confidence": _confidence_from_score(quantitative_score),
        "ker_details": ker_details,
        "total_kers": len(kers),
    }


def _infer_chemical_specific_confidence(mapped_data: list[dict[str, Any]], matched_by: str) -> str:
    if not mapped_data:
        return "moderate" if matched_by == "chemical/stressor index" else "low"
    quality_scores = []
    for record in mapped_data:
        quality = str(record.get("quality") or record.get("confidence") or "").lower()
        if quality in {"high", "validated", "guideline"}:
            quality_scores.append(3)
        elif quality in {"medium", "moderate", "acceptable"}:
            quality_scores.append(2)
        elif quality in {"low", "uncertain", "screening"}:
            quality_scores.append(1)
        else:
            quality_scores.append(2)
    return _confidence_from_score(sum(quality_scores) / len(quality_scores))


def _exposure_context_confidence(context: dict[str, Any]) -> str:
    if not context:
        return "very low"
    keys = {"route", "duration", "population", "species", "exposure", "exposure_estimate", "occurrence", "consumption", "use_case", "product_domain", "assessment_type", "output_purpose", "regulatory_question", "matrix_product", "intended_use", "use_level", "endpoint_domain", "authorization_status", "legal_context", "decision_context"}
    present = sum(1 for k in keys if context.get(k))
    if context.get("exposure"):
        present += 1
    return _confidence_from_score(min(3, present / 4))


def _build_uncertainties_and_gaps(detail: dict, confidence: dict[str, str], coverage: dict[str, Any], context: dict[str, Any]) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    uncertainties = []
    gaps = []

    if confidence["chemical_specific"] in {"low", "very low"}:
        uncertainties.append({
            "type": "chemical-specific evidence",
            "description": "The AOP is biologically relevant, but submitted or indexed chemical-specific NAM/stressor evidence is limited.",
            "impact": "Limits confidence that this chemical perturbs the pathway under the assessment conditions.",
        })
        gaps.append({
            "priority": "high",
            "gap": "Add chemical-specific NAM or stressor evidence mapped to the MIE or earliest measurable KE.",
        })

    if confidence["quantitative"] in {"low", "very low"}:
        uncertainties.append({
            "type": "quantitative extrapolation",
            "description": "KER quantitative understanding is weak or not specified for much of the pathway.",
            "impact": "Supports qualitative hazard concern better than dose-response or point-of-departure derivation.",
        })
        gaps.append({
            "priority": "high",
            "gap": "Add concentration-response NAM data and, where possible, IVIVE or dosimetry to estimate a screening POD.",
        })

    if coverage["coverage_fraction"] < 0.5:
        gaps.append({
            "priority": "medium",
            "gap": "Measure additional downstream key events to improve pathway coverage and temporal concordance.",
        })

    weak_kers = [ker for ker in detail.get("kers", []) if evidence_label(ker.get("evidence")) in {"Low", "Not Specified", "Unknown"}]
    if weak_kers:
        uncertainties.append({
            "type": "KER support",
            "description": f"{len(weak_kers)} KER(s) have low, unknown, or unspecified evidence support.",
            "impact": "Weak KERs may limit confidence in progression from early perturbation to adverse outcome.",
        })

    if not context.get("exposure"):
        gaps.append({
            "priority": "medium",
            "gap": "Add exposure or internal concentration estimates to compare bioactivity with realistic exposure.",
        })

    if not (context.get("species") or context.get("population")):
        uncertainties.append({
            "type": "human/ecological relevance",
            "description": "The target species or population was not specified.",
            "impact": "Species applicability and susceptible-population relevance remain uncertain.",
        })

    return uncertainties, gaps


def _recommend_next_tests(detail: dict, coverage: dict[str, Any], gaps: list[dict[str, str]]) -> list[dict[str, str]]:
    recommendations = []
    measured = set(coverage.get("measured_event_ids", []))
    events = detail.get("events", [])

    mie = next((ev for ev in events if ev.get("event_type") == "MolecularInitiatingEvent"), None)
    if mie and mie.get("event_id") not in measured:
        recommendations.append({
            "rank": "1",
            "recommendation": f"Run or import a NAM that measures the MIE: {mie.get('event_name')}",
            "reason": "MIE evidence anchors chemical-specific pathway activation and is usually the fastest first uncertainty reducer.",
        })

    for ker in detail.get("kers", []):
        down_id = ker.get("downstream_event_id")
        if down_id in measured:
            continue
        if evidence_label(ker.get("evidence")) in {"High", "Moderate"}:
            ev = next((e for e in events if e.get("event_id") == down_id), None)
            if ev:
                recommendations.append({
                    "rank": str(len(recommendations) + 1),
                    "recommendation": f"Measure downstream KE {down_id}: {ev.get('event_name')}",
                    "reason": "This fills the first unmeasured downstream event connected by a moderate/high-evidence KER.",
                })
                break

    if any("exposure" in g.get("gap", "").lower() for g in gaps):
        recommendations.append({
            "rank": str(len(recommendations) + 1),
            "recommendation": "Add exposure, toxicokinetic, or IVIVE information for bioactivity-exposure comparison.",
            "reason": "Risk assessment decisions require context on whether pathway activity occurs near realistic exposure levels.",
        })

    return recommendations[:3]


def _regulatory_conclusion(confidence: dict[str, str], gaps: list[dict[str, str]]) -> str:
    high_priority_gaps = sum(1 for gap in gaps if gap.get("priority") == "high")
    overall = confidence.get("overall", "very low")
    if overall in {"high", "moderate"} and high_priority_gaps == 0:
        return "Sufficient for screening/prioritization and may support a transparent regulatory hazard hypothesis."
    if overall == "moderate":
        return "Sufficient for screening/prioritization, but targeted NAM or exposure data should be added before higher-tier decisions."
    if overall == "low":
        return "Useful for hypothesis generation and data-gap planning; insufficient as a stand-alone regulatory conclusion."
    return "Insufficient for regulatory decision-making beyond identifying data gaps and candidate follow-up NAMs."


def _hazard_hypothesis(detail: dict, chemical: str, matched_by: str, confidence: dict[str, str]) -> dict[str, Any]:
    chem_label = chemical or "The queried stressor/chemical"
    mie = detail.get("mie") or "an unspecified molecular initiating event"
    ao = detail.get("ao") or "an unspecified adverse outcome"
    conclusion = (
        f"{chem_label} has a plausible hazard hypothesis via AOP {detail['id']}: "
        f"{mie} leading to {ao}. Overall confidence is {confidence['overall']}."
    )
    return {
        "aop_id": detail["id"],
        "title": detail.get("title", ""),
        "matched_by": matched_by,
        "molecular_initiating_event": mie,
        "adverse_outcome": ao,
        "oecd_status": detail.get("oecd_status", "Unknown"),
        "conclusion": conclusion,
    }


def semantic_aop_context(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Search AOP-Wiki-derived content as a semantic fallback for chemical queries.

    This is intentionally deterministic rather than embedding-based: it combines
    the curated chemical/stressor index with title/event/component text search so
    a known stressor such as rotenone does not produce an empty result just
    because OpenFoodTox has not been indexed yet.
    """
    results: list[dict[str, Any]] = []
    seen: set[int] = set()

    for match in find_aops_by_chemical(query):
        detail = get_aop_detail(match["aop_id"])
        if not detail or detail["id"] in seen:
            continue
        seen.add(detail["id"])
        results.append({
            "id": detail["id"],
            "title": detail.get("title"),
            "mie": detail.get("mie"),
            "ao": detail.get("ao"),
            "match_basis": "AOP-Wiki chemical/stressor index",
            "matched_stressor": match.get("stressor"),
        })
        if len(results) >= limit:
            return results

    for result in search_aops_text(query, limit=limit):
        if result["id"] in seen:
            continue
        seen.add(result["id"])
        item = dict(result)
        item["match_basis"] = "AOP-Wiki title/event/component semantic text search"
        results.append(item)
        if len(results) >= limit:
            break

    return results


def _candidate_assessment_aops(chemical: str, query: str, limit: int = 5) -> list[dict[str, Any]]:
    candidates = []
    seen = set()

    if chemical:
        for match in find_aops_by_chemical(chemical):
            if match["aop_id"] in seen:
                continue
            seen.add(match["aop_id"])
            candidates.append({"aop_id": match["aop_id"], "matched_by": "chemical/stressor index", "match": match})

    search_query = query or chemical
    if len(candidates) < limit and search_query:
        for result in search_aops_text(search_query, limit=limit):
            if result["id"] in seen:
                continue
            seen.add(result["id"])
            candidates.append({"aop_id": result["id"], "matched_by": "AOP/event text search", "match": result})

    return candidates[:limit]


def build_evidence_to_decision_assessment(body: dict[str, Any]) -> dict[str, Any]:
    """Build a deterministic evidence-to-decision assessment for regulatory triage."""
    chemical = str(body.get("chemical") or body.get("stressor") or "").strip()
    query = str(body.get("query") or chemical or "").strip()
    context = body.get("context") or {}
    available_data = body.get("available_data") or []

    if not chemical and not query:
        raise HTTPException(400, "chemical or query is required")
    if not isinstance(context, dict):
        raise HTTPException(400, "context must be an object")
    if not isinstance(available_data, list):
        raise HTTPException(400, "available_data must be a list")

    candidate_refs = _candidate_assessment_aops(chemical, query)
    if not candidate_refs:
        return {
            "chemical": chemical or query,
            "hazard_hypotheses": [],
            "confidence": {"overall": "very low"},
            "uncertainties": [{
                "type": "AOP coverage",
                "description": "No candidate AOPs were found in the local AOP-Wiki-derived database.",
                "impact": "The assessment cannot form an AOP-grounded hazard hypothesis for this query.",
            }],
            "critical_data_gaps": [{"priority": "high", "gap": "Identify relevant AOPs, key events, or NAM endpoints for the chemical/use scenario."}],
            "recommended_next_tests": [],
            "regulatory_summary": "No AOP-grounded regulatory conclusion can be made from the current database coverage.",
            "candidate_aops": [],
        }

    assessments = []
    for ref in candidate_refs:
        detail = get_aop_detail(ref["aop_id"])
        if not detail:
            continue
        mapped_data = _available_data_for_aop(available_data, detail)
        coverage = _event_data_coverage(detail, mapped_data)
        evidence_summary = _assessment_evidence_summary(detail)
        confidence = {
            "pathway": evidence_summary["pathway_confidence"],
            "chemical_specific": _infer_chemical_specific_confidence(mapped_data, ref["matched_by"]),
            "quantitative": evidence_summary["quantitative_confidence"],
            "exposure_context": _exposure_context_confidence(context),
        }
        confidence["overall"] = _overall_confidence(
            confidence["pathway"],
            confidence["chemical_specific"],
            confidence["quantitative"],
            confidence["exposure_context"],
        )
        uncertainties, gaps = _build_uncertainties_and_gaps(detail, confidence, coverage, context)
        recommendations = _recommend_next_tests(detail, coverage, gaps)
        assessments.append({
            "hazard_hypothesis": _hazard_hypothesis(detail, chemical or query, ref["matched_by"], confidence),
            "confidence": confidence,
            "evidence_summary": evidence_summary,
            "nam_coverage": coverage,
            "uncertainties": uncertainties,
            "critical_data_gaps": gaps,
            "recommended_next_tests": recommendations,
            "regulatory_conclusion": _regulatory_conclusion(confidence, gaps),
        })

    assessments.sort(key=lambda item: (
        {"high": 3, "moderate": 2, "low": 1, "very low": 0}.get(item["confidence"]["overall"], 0),
        item["evidence_summary"]["total_kers"],
    ), reverse=True)

    best = assessments[0] if assessments else None
    return {
        "chemical": chemical or query,
        "assessment_context": context,
        "hazard_hypotheses": [a["hazard_hypothesis"] for a in assessments],
        "confidence": best["confidence"] if best else {"overall": "very low"},
        "uncertainties": best["uncertainties"] if best else [],
        "critical_data_gaps": best["critical_data_gaps"] if best else [],
        "recommended_next_tests": best["recommended_next_tests"] if best else [],
        "regulatory_summary": best["regulatory_conclusion"] if best else "No assessment could be generated.",
        "candidate_aops": assessments,
    }



# ---------------------------------------------------------------------------
# Quantitative AOP / exposure-aware risk module
# ---------------------------------------------------------------------------

CONCENTRATION_FACTORS_TO_UM = {
    "um": 1.0,
    "µm": 1.0,
    "μm": 1.0,
    "micromolar": 1.0,
    "nm": 0.001,
    "nanomolar": 0.001,
    "mm": 1000.0,
    "millimolar": 1000.0,
    "pm": 0.000001,
    "picomolar": 0.000001,
}

DOSE_FACTORS_TO_MG_KG_DAY = {
    "mg/kg/day": 1.0,
    "mg/kg-d": 1.0,
    "mg/kg bw/day": 1.0,
    "ug/kg/day": 0.001,
    "µg/kg/day": 0.001,
    "μg/kg/day": 0.001,
    "ng/kg/day": 0.000001,
}

PREFERRED_POD_ORDER = {"bmc": 0, "bmcl": 0, "lec": 1, "ac50": 2, "ec50": 2, "ic50": 2, "loaec": 3}


def _normalize_unit(unit: Any) -> str:
    return str(unit or "").strip().lower().replace(" ", " ")


def _safe_float(value) -> Optional[float]:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    if value < 0:
        return None
    return value


def _convert_value(value: float, unit: str) -> tuple[Optional[float], Optional[str]]:
    """Normalize common concentration or administered-dose units for margin calculations."""
    normalized = _normalize_unit(unit).replace(" ", "")
    normalized = normalized.replace("μ", "µ")
    if normalized in CONCENTRATION_FACTORS_TO_UM:
        return value * CONCENTRATION_FACTORS_TO_UM[normalized], "uM"
    if normalized in DOSE_FACTORS_TO_MG_KG_DAY:
        return value * DOSE_FACTORS_TO_MG_KG_DAY[normalized], "mg/kg/day"
    if "plasmaequivalent" in normalized and normalized.startswith(("um", "µm")):
        return value, "uM"
    if "plasmaequivalent" in normalized and normalized.startswith("nm"):
        return value * 0.001, "uM"
    return None, None


def _event_lookup(detail: dict) -> dict[int, dict[str, Any]]:
    return {ev.get("event_id"): ev for ev in detail.get("events", []) if ev.get("event_id") is not None}


def _normalize_nam_result(record: dict[str, Any], event_by_id: dict[int, dict[str, Any]]) -> dict[str, Any]:
    pod_value = _safe_float(record.get("pod_value"))
    pod_unit = record.get("pod_unit")
    normalized_value, normalized_unit = (None, None)
    if pod_value is not None:
        normalized_value, normalized_unit = _convert_value(pod_value, pod_unit)

    mapped_event_id = _safe_int(record.get("mapped_event_id") or record.get("event_id"))
    event = event_by_id.get(mapped_event_id, {})
    return {
        "assay": record.get("assay") or record.get("endpoint") or "Unspecified NAM assay",
        "mapped_event_id": mapped_event_id,
        "mapped_event_name": event.get("event_name"),
        "mapped_event_type": event.get("event_type"),
        "pod_type": str(record.get("pod_type") or "POD").upper(),
        "pod_value": pod_value,
        "pod_unit": pod_unit,
        "normalized_pod_value": normalized_value,
        "normalized_pod_unit": normalized_unit,
        "ivive": record.get("ivive") or {},
        "raw": record,
    }


def _apply_ivive_if_available(nam: dict[str, Any]) -> dict[str, Any]:
    """Apply a simple user-supplied IVIVE conversion factor when provided.

    Expected shape: {"conversion_factor": 10, "output_unit": "mg/kg/day"}; the
    converted POD equals normalized_pod_value * conversion_factor. More complex
    toxicokinetic models should be run upstream and submitted as converted PODs.
    """
    ivive = nam.get("ivive") or {}
    factor = _safe_float(ivive.get("conversion_factor"))
    output_unit = ivive.get("output_unit")
    if factor is None or not output_unit or nam.get("normalized_pod_value") is None:
        return nam
    nam = dict(nam)
    nam["ivive_pod_value"] = nam["normalized_pod_value"] * factor
    nam["ivive_pod_unit"] = output_unit
    return nam


def _normalize_exposure(exposure: dict[str, Any]) -> dict[str, Any]:
    value = _safe_float(exposure.get("value")) if isinstance(exposure, dict) else None
    unit = exposure.get("unit") if isinstance(exposure, dict) else None
    normalized_value, normalized_unit = (None, None)
    if value is not None:
        normalized_value, normalized_unit = _convert_value(value, unit)
    return {
        "value": value,
        "unit": unit,
        "normalized_value": normalized_value,
        "normalized_unit": normalized_unit,
    }


def _margin_for_nam(nam: dict[str, Any], exposure: dict[str, Any]) -> dict[str, Any]:
    exposure_value = exposure.get("normalized_value")
    exposure_unit = exposure.get("normalized_unit")
    pod_value = nam.get("ivive_pod_value", nam.get("normalized_pod_value"))
    pod_unit = nam.get("ivive_pod_unit", nam.get("normalized_pod_unit"))

    comparable = bool(pod_value is not None and exposure_value and pod_unit == exposure_unit)
    if not comparable:
        return {"comparable": False, "reason": "POD and exposure units are missing or not directly comparable."}

    ber = pod_value / exposure_value
    return {
        "comparable": True,
        "assay": nam.get("assay"),
        "mapped_event_id": nam.get("mapped_event_id"),
        "mapped_event_name": nam.get("mapped_event_name"),
        "mapped_event_type": nam.get("mapped_event_type"),
        "pod_type": nam.get("pod_type"),
        "pod_value": pod_value,
        "pod_unit": pod_unit,
        "exposure_value": exposure_value,
        "exposure_unit": exposure_unit,
        "bioactivity_exposure_ratio": round(ber, 4),
        "margin_of_exposure": round(ber, 4),
        "hazard_quotient": round(1 / ber, 6) if ber else None,
    }


def _select_most_sensitive_ke(normalized_nams: list[dict[str, Any]]) -> dict[str, Any]:
    comparable_nams = [n for n in normalized_nams if n.get("normalized_pod_value") is not None]
    if not comparable_nams:
        return {}
    comparable_nams.sort(key=lambda n: (
        n.get("normalized_pod_unit") or "",
        n["normalized_pod_value"],
        PREFERRED_POD_ORDER.get(str(n.get("pod_type", "")).lower(), 99),
    ))
    best = comparable_nams[0]
    return {
        "assay": best.get("assay"),
        "mapped_event_id": best.get("mapped_event_id"),
        "mapped_event_name": best.get("mapped_event_name"),
        "mapped_event_type": best.get("mapped_event_type"),
        "pod_type": best.get("pod_type"),
        "pod_value": best.get("pod_value"),
        "pod_unit": best.get("pod_unit"),
        "normalized_pod_value": best.get("normalized_pod_value"),
        "normalized_pod_unit": best.get("normalized_pod_unit"),
    }


def _quantitative_confidence(normalized_nams: list[dict[str, Any]], comparable_margins: list[dict[str, Any]], detail: dict) -> str:
    mapped_event_ids = {n.get("mapped_event_id") for n in normalized_nams if n.get("mapped_event_id")}
    has_mie = any(
        ev.get("event_id") in mapped_event_ids and ev.get("event_type") == "MolecularInitiatingEvent"
        for ev in detail.get("events", [])
    )
    has_downstream = len(mapped_event_ids) >= 2
    if comparable_margins and has_mie and has_downstream:
        return "quantitative screening with pathway support"
    if comparable_margins:
        return "screening only"
    if normalized_nams:
        return "qualitative AOP support only"
    return "insufficient quantitative data"


def build_quantitative_assessment(body: dict[str, Any]) -> dict[str, Any]:
    chemical = str(body.get("chemical") or "").strip()
    aop_id = _safe_int(body.get("aop_id"))
    nam_results = body.get("nam_results") or []
    exposure = body.get("exposure") or {}

    if not chemical:
        raise HTTPException(400, "chemical is required")
    if not aop_id:
        raise HTTPException(400, "aop_id is required")
    if not isinstance(nam_results, list):
        raise HTTPException(400, "nam_results must be a list")
    if not isinstance(exposure, dict):
        raise HTTPException(400, "exposure must be an object")

    detail = get_aop_detail(aop_id)
    if not detail:
        raise HTTPException(404, f"AOP {aop_id} not found")

    event_by_id = _event_lookup(detail)
    normalized_nams = [_apply_ivive_if_available(_normalize_nam_result(r, event_by_id)) for r in nam_results if isinstance(r, dict)]
    normalized_exposure = _normalize_exposure(exposure)
    margins = [_margin_for_nam(nam, normalized_exposure) for nam in normalized_nams]
    comparable_margins = [m for m in margins if m.get("comparable")]
    most_sensitive_margin = min(comparable_margins, key=lambda m: m["bioactivity_exposure_ratio"], default=None)
    most_sensitive_ke = (
        {
            "assay": most_sensitive_margin.get("assay"),
            "mapped_event_id": most_sensitive_margin.get("mapped_event_id"),
            "mapped_event_name": most_sensitive_margin.get("mapped_event_name"),
            "mapped_event_type": most_sensitive_margin.get("mapped_event_type"),
            "pod_type": most_sensitive_margin.get("pod_type"),
            "normalized_pod_value": most_sensitive_margin.get("pod_value"),
            "normalized_pod_unit": most_sensitive_margin.get("pod_unit"),
        }
        if most_sensitive_margin else _select_most_sensitive_ke(normalized_nams)
    )

    uncertainties = []
    if normalized_exposure.get("normalized_value") is None:
        uncertainties.append("Exposure value/unit could not be normalized; provide exposure in uM, nM, mg/kg/day, or compatible plasma-equivalent units.")
    if any(n.get("normalized_pod_value") is None for n in normalized_nams):
        uncertainties.append("One or more NAM PODs could not be normalized; those assays were not used in margin calculations.")
    if not comparable_margins:
        uncertainties.append("No NAM POD and exposure estimate shared comparable normalized units, so no screening margin could be calculated.")
    if not any(n.get("mapped_event_name") for n in normalized_nams):
        uncertainties.append("No NAM result mapped to a known key event in the selected AOP.")
    if any(n.get("ivive") for n in normalized_nams) and not any(n.get("ivive_pod_value") for n in normalized_nams):
        uncertainties.append("IVIVE metadata were provided but no simple conversion_factor/output_unit pair could be applied.")

    ber = most_sensitive_margin.get("bioactivity_exposure_ratio") if most_sensitive_margin else None
    hq = most_sensitive_margin.get("hazard_quotient") if most_sensitive_margin else None
    if ber is None:
        interpretation = "Quantitative readiness is limited to qualitative AOP support because comparable POD and exposure units were not available."
    elif ber >= 100:
        interpretation = "Screening margin is large (BER ≥ 100), suggesting lower near-term priority if exposure estimates are fit for purpose."
    elif ber >= 10:
        interpretation = "Screening margin is moderate (BER 10–100); retain for prioritization and refine exposure/IVIVE assumptions."
    elif ber >= 1:
        interpretation = "Screening margin is narrow (BER 1–10); prioritize for refined assessment or additional NAM confirmation."
    else:
        interpretation = "Exposure exceeds the most sensitive NAM POD (BER < 1); high priority for follow-up and uncertainty review."

    return {
        "chemical": chemical,
        "aop_id": detail["id"],
        "aop_title": detail.get("title"),
        "most_sensitive_ke": most_sensitive_ke,
        "bioactivity_exposure_ratio": ber,
        "margin_of_exposure": ber,
        "hazard_quotient": hq,
        "quantitative_confidence": _quantitative_confidence(normalized_nams, comparable_margins, detail),

        "validation_status": "prototype_screening_calculator",
        "regulatory_readiness": "screening/prioritization only; not a stand-alone regulatory conclusion",
        "data_provenance": {
            "aop_structure": "local AOP-Wiki-derived database",
            "nam_pods": "user supplied unless connected to curated source",
            "exposure": "user supplied unless connected to curated source",
            "ivive": "user supplied simple conversion factor when provided",
            "thresholds": "heuristic screening bands; not validated regulatory thresholds",
        },
        "interpretation": interpretation,
        "uncertainties": uncertainties,
        "normalized_exposure": normalized_exposure,
        "normalized_nam_results": normalized_nams,
        "margins": margins,
    }


BIOACTIVITY_SQLITE_PATH = Path(os.getenv("BIOACTIVITY_SQLITE_PATH", str(DATA_DIR / "bioactivity.db")))

# ---------------------------------------------------------------------------
# EPA ToxCast/Tox21/ToxRefDB local bioactivity browser
# ---------------------------------------------------------------------------

BIOACTIVITY_CHEMICAL_KEYS = ["chemical", "chemical name", "preferred name", "chnm", "substance", "name"]
BIOACTIVITY_ID_KEYS = ["dtxsid", "dsstox_substance_id", "dsstox id", "casrn", "cas", "cas number"]
BIOACTIVITY_ASSAY_KEYS = ["assay", "assay name", "assay_component_name", "assay_component_endpoint_name", "aeid", "endpoint", "target"]
BIOACTIVITY_POD_KEYS = ["ac50", "ac50_um", "modl_acc", "bmd", "bmdl", "pod", "hitcall", "activity_concentration"]
BIOACTIVITY_UNIT_KEYS = ["unit", "units", "ac50_unit", "concentration_unit"]


def bioactivity_status() -> dict[str, Any]:
    configured = BIOACTIVITY_SQLITE_PATH.exists()
    return {
        "configured": configured,
        "mode": "local_epa_bioactivity_sqlite" if configured else "not_configured",
        "source_note": "EPA ToxCast/Tox21 bioactivity data are public HTS/qHTS data, and ToxRefDB contains curated in vivo toxicity study data. KEvidence expects exported CompTox/ToxCast/Tox21/ToxRefDB files to be indexed locally for screening/POD selection.",
        "setup_steps": [
            "Export ToxCast Assays: AC50 / Tox21 / ToxRefDB details from EPA CompTox or download EPA public release files.",
            "Run: python scripts/import_epa_bioactivity.py --input /path/to/export.csv --db data/bioactivity.db",
            "Restart KEvidence; Step 5 will use local EPA bioactivity browser mode automatically.",
        ],
    }


def _normalized_row_lookup(row: dict[str, Any]) -> dict[str, Any]:
    return {str(k).strip().lower(): v for k, v in row.items()}


def _first_by_keys(row: dict[str, Any], keys: list[str]) -> Any:
    lookup = _normalized_row_lookup(row)
    for key in keys:
        if key in lookup and lookup[key] not in (None, ""):
            return lookup[key]
    for key, value in lookup.items():
        if value in (None, ""):
            continue
        for needle in keys:
            if needle in key:
                return value
    return None


def _safe_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value).strip())
    except ValueError:
        match = re.search(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", str(value))
        return float(match.group(0)) if match else None


def _normalize_bioactivity_record(source_table: str, row: dict[str, Any]) -> dict[str, Any]:
    pod_value = _safe_float(_first_by_keys(row, BIOACTIVITY_POD_KEYS))
    unit = _first_by_keys(row, BIOACTIVITY_UNIT_KEYS) or "uM"
    return {
        "source_table": source_table,
        "chemical": _first_by_keys(row, BIOACTIVITY_CHEMICAL_KEYS),
        "identifier": _first_by_keys(row, BIOACTIVITY_ID_KEYS),
        "assay": _first_by_keys(row, BIOACTIVITY_ASSAY_KEYS),
        "endpoint": _first_by_keys(row, ["endpoint", "assay endpoint", "biological process", "target family"]),
        "pod_type": "AC50" if pod_value is not None else "POD",
        "pod_value": pod_value,
        "pod_unit": str(unit),
        "hitcall": _first_by_keys(row, ["hitcall", "hit", "active", "activity"]),
        "source": "EPA ToxCast/Tox21/ToxRefDB local export",
        "raw": row,
    }


def _event_relevance_terms(detail: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not detail:
        return []
    terms = []
    for ev in detail.get("events", []):
        text = f"{ev.get('event_name', '')} {ev.get('event_type', '')}".lower()
        tokens = {t for t in re.findall(r"[a-zA-Z][a-zA-Z0-9-]{3,}", text) if t not in {"event", "increase", "decrease", "binding"}}
        terms.append({"event_id": ev.get("event_id"), "event_name": ev.get("event_name"), "tokens": tokens})
    return terms


def _score_bioactivity_record(record: dict[str, Any], event_terms: list[dict[str, Any]]) -> dict[str, Any]:
    record_text = " ".join(str(v) for v in [record.get("assay"), record.get("endpoint"), record.get("source_table")] if v).lower()
    best_event = None
    best_score = 0
    for ev in event_terms:
        overlap = len([token for token in ev["tokens"] if token in record_text])
        if overlap > best_score:
            best_score = overlap
            best_event = ev
    record["relevance_score"] = best_score + (2 if record.get("pod_value") is not None else 0)
    if best_event:
        record["suggested_event_id"] = best_event.get("event_id")
        record["suggested_event_name"] = best_event.get("event_name")
        record["mapping_basis"] = "assay/endpoint text overlap with selected AOP event"
    else:
        record["mapping_basis"] = "chemical match; manual KE mapping recommended"
    return record


def query_bioactivity(body: dict[str, Any]) -> dict[str, Any]:
    chemical = str(body.get("chemical") or body.get("query") or body.get("q") or "").strip()[:300]
    aop_id = _safe_int(body.get("aop_id"))
    limit = min(max(_safe_int(body.get("limit")) or 25, 1), 100)
    if not chemical:
        raise HTTPException(400, "chemical is required")

    status = bioactivity_status()
    if not status["configured"]:
        return {
            "configured": False,
            "status": status,
            "chemical": chemical,
            "aop_id": aop_id,
            "records": [],
            "summary": "EPA bioactivity browser is not configured yet. Index a ToxCast/Tox21 AC50 export or ToxRefDB file with scripts/import_epa_bioactivity.py to enable AC50/POD selection.",
        }

    conn = sqlite3.connect(str(BIOACTIVITY_SQLITE_PATH))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT source_table, row_json FROM bioactivity_rows WHERE row_text LIKE ? LIMIT ?",
            (f"%{chemical.lower()}%", limit * 4),
        ).fetchall()
    finally:
        conn.close()

    detail = get_aop_detail(aop_id) if aop_id else None
    event_terms = _event_relevance_terms(detail)
    records = []
    seen = set()
    for db_row in rows:
        row = json.loads(db_row["row_json"])
        record = _normalize_bioactivity_record(db_row["source_table"], row)
        record = _score_bioactivity_record(record, event_terms)
        key = (record.get("assay"), record.get("pod_value"), record.get("chemical"), record.get("identifier"))
        if key in seen:
            continue
        seen.add(key)
        records.append(record)
    records.sort(key=lambda r: (-(r.get("relevance_score") or 0), r.get("pod_value") is None, str(r.get("assay") or "")))
    records = records[:limit]
    return {
        "configured": True,
        "status": status,
        "chemical": chemical,
        "aop_id": aop_id,
        "records": records,
        "summary": f"Found {len(records)} candidate EPA bioactivity/toxicity record(s) for {chemical}. Records with AC50/POD values and assay text overlapping selected AOP events are ranked first.",
        "data_provenance": "Local export/index from EPA CompTox/ToxCast/Tox21/ToxRefDB; verify assay suitability, curve quality, hit call, units, and regulatory use before relying on the selected POD.",
    }


# ---------------------------------------------------------------------------
# OpenFoodTox / IUCLID integration
# ---------------------------------------------------------------------------

OPENFOODTOX_IUCLID_BASE_URL = os.getenv("OPENFOODTOX_IUCLID_BASE_URL", "").rstrip("/")
OPENFOODTOX_IUCLID_USERNAME = os.getenv("OPENFOODTOX_IUCLID_USERNAME", "")
OPENFOODTOX_IUCLID_PASSWORD = os.getenv("OPENFOODTOX_IUCLID_PASSWORD", "")
OPENFOODTOX_SUBSTANCES_PATH = os.getenv("OPENFOODTOX_SUBSTANCES_PATH", "/api/substances")
OPENFOODTOX_DOSSIERS_PATH = os.getenv("OPENFOODTOX_DOSSIERS_PATH", "/api/dossiers")
OPENFOODTOX_DOCUMENTS_PATH_TEMPLATE = os.getenv("OPENFOODTOX_DOCUMENTS_PATH_TEMPLATE", "/api/dossiers/{dossier_uuid}/documents")
OPENFOODTOX_SQLITE_PATH = Path(os.getenv("OPENFOODTOX_SQLITE_PATH", str(DATA_DIR / "openfoodtox.db")))


def _openfoodtox_configured() -> bool:
    return bool(OPENFOODTOX_IUCLID_BASE_URL)


def _openfoodtox_sqlite_available() -> bool:
    return OPENFOODTOX_SQLITE_PATH.exists()


def openfoodtox_status() -> dict[str, Any]:
    """Return integration status without exposing credentials."""
    sqlite_available = _openfoodtox_sqlite_available()
    configured = _openfoodtox_configured() or sqlite_available
    mode = "local_iuclid_public_rest_api" if _openfoodtox_configured() else ("local_sqlite_export" if sqlite_available else "not_configured")
    return {
        "configured": configured,
        "mode": mode,
        "base_url_configured": bool(OPENFOODTOX_IUCLID_BASE_URL),
        "auth_configured": bool(OPENFOODTOX_IUCLID_USERNAME or OPENFOODTOX_IUCLID_PASSWORD),
        "sqlite_available": sqlite_available,
        "substances_path": OPENFOODTOX_SUBSTANCES_PATH,
        "dossiers_path": OPENFOODTOX_DOSSIERS_PATH,
        "documents_path_template": OPENFOODTOX_DOCUMENTS_PATH_TEMPLATE,
        "source_note": "OpenFoodTox 3.0 is EFSA chemical hazards data distributed as Excel and IUCLID 6 i6z dossier archives; KEvidence can query either a local IUCLID import or a local SQLite index built from the Excel/CSV export.",
        "license_note": "EFSA/Zenodo metadata should be retained with attribution; do not imply EFSA endorsement of KEvidence outputs.",
        "setup_steps": [
            "Regular client path: download the official EFSA/Zenodo OpenFoodTox Excel export.",
            "Run: python scripts/import_openfoodtox.py --download-latest --db data/openfoodtox.db",
            "Restart KEvidence; the OpenFoodTox tab will use local SQLite mode automatically.",
            "Institutional path: alternatively import official .i6z dossiers into IUCLID 6 and set OPENFOODTOX_IUCLID_BASE_URL.",
        ],
    }


def _openfoodtox_auth() -> tuple[str, str] | None:
    if OPENFOODTOX_IUCLID_USERNAME or OPENFOODTOX_IUCLID_PASSWORD:
        return (OPENFOODTOX_IUCLID_USERNAME, OPENFOODTOX_IUCLID_PASSWORD)
    return None


def _join_iuclid_url(path: str) -> str:
    path = path if path.startswith("/") else f"/{path}"
    return f"{OPENFOODTOX_IUCLID_BASE_URL}{path}"


def _items_from_payload(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("results", "items", "content", "data", "substances", "dossiers", "documents"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    embedded = payload.get("_embedded")
    if isinstance(embedded, dict):
        for value in embedded.values():
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return [payload]


def _first_present(item: dict[str, Any], keys: list[str]) -> Any:
    for key in keys:
        if key in item and item.get(key) not in (None, ""):
            return item.get(key)
    return None


def _normalize_iuclid_substance(item: dict[str, Any]) -> dict[str, Any]:
    identifiers = item.get("identifiers") if isinstance(item.get("identifiers"), dict) else {}
    return {
        "uuid": _first_present(item, ["uuid", "id", "key", "documentKey"]),
        "name": _first_present(item, ["name", "substanceName", "iupacName", "title", "publicName"]),
        "cas": _first_present(item, ["cas", "casNumber", "CAS number"]) or identifiers.get("cas") or identifiers.get("casNumber"),
        "ec": _first_present(item, ["ec", "ecNumber", "EC number"]) or identifiers.get("ec") or identifiers.get("ecNumber"),
        "synonyms": item.get("synonyms") if isinstance(item.get("synonyms"), list) else [],
        "raw": item,
    }


def _normalize_iuclid_record(item: dict[str, Any]) -> dict[str, Any]:
    title = _first_present(item, ["title", "name", "endpoint", "section", "documentType", "template", "uuid"])
    url = _first_present(item, ["url", "sourceUrl", "href"])
    links = item.get("links") or item.get("_links")
    if not url and isinstance(links, dict):
        self_link = links.get("self")
        if isinstance(self_link, dict):
            url = self_link.get("href")
        elif isinstance(self_link, str):
            url = self_link
    return {
        "uuid": _first_present(item, ["uuid", "id", "key", "documentKey"]),
        "title": title,
        "section": _first_present(item, ["section", "sectionName", "endpoint", "documentType", "template"]),
        "value": _first_present(item, ["value", "result", "referenceValue", "doseDescriptor", "effectLevel"]),
        "unit": _first_present(item, ["unit", "valueUnit", "doseUnit"]),
        "url": url,
        "raw": item,
    }


async def _iuclid_get(client: httpx.AsyncClient, path: str, params: dict[str, Any] | None = None) -> Any:
    response = await client.get(_join_iuclid_url(path), params=params or {})
    response.raise_for_status()
    return response.json()


def _row_has_any(row: dict[str, Any], needles: tuple[str, ...]) -> bool:
    haystack = " ".join([str(k) for k in row.keys()] + [str(v) for v in row.values()]).lower()
    return any(needle in haystack for needle in needles)


def _row_value_for(row: dict[str, Any], needles: tuple[str, ...]) -> Any:
    for key, value in row.items():
        key_l = str(key).lower()
        if any(needle in key_l for needle in needles) and value not in (None, ""):
            return value
    return None


def _normalize_local_openfoodtox_row(table_name: str, row: dict[str, Any]) -> dict[str, Any]:
    return {
        "uuid": _row_value_for(row, ("uuid", "iuclid", "id")),
        "name": _row_value_for(row, ("substance name", "substance", "name", "compound")),
        "cas": _row_value_for(row, ("cas",)),
        "ec": _row_value_for(row, ("ec number", "einecs", "ec no", "ec")),
        "title": _row_value_for(row, ("title", "efsa output", "opinion", "endpoint", "reference value")),
        "section": table_name,
        "value": _row_value_for(row, ("reference value", "value", "noael", "loael", "bmd", "adi", "tdi", "arfd")),
        "unit": _row_value_for(row, ("unit",)),
        "url": _row_value_for(row, ("url", "doi", "link")),
        "raw": row,
    }


def query_openfoodtox_sqlite(query: str, limit: int) -> dict[str, Any]:
    pattern = f"%{query.lower()}%"
    conn = sqlite3.connect(str(OPENFOODTOX_SQLITE_PATH))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        "SELECT table_name, row_json FROM oft_rows WHERE row_text LIKE ? LIMIT ?",
        (pattern, max(limit * 20, 100)),
    )
    rows = cur.fetchall()
    metadata = {}
    try:
        cur.execute("SELECT key, value FROM oft_metadata")
        metadata = {r["key"]: r["value"] for r in cur.fetchall()}
    except sqlite3.Error:
        metadata = {}
    conn.close()

    substances = []
    toxicological_values = []
    publications = []
    seen_substances = set()
    tox_needles = ("toxic", "reference value", "reference point", "endpoint", "study", "noael", "loael", "bmd", "adi", "tdi", "arfd", "dose")
    publication_needles = ("publication", "efsa output", "opinion", "journal", "doi", "url", "link", "reference")

    for db_row in rows:
        row = json.loads(db_row["row_json"])
        table_name = db_row["table_name"]
        normalized = _normalize_local_openfoodtox_row(table_name, row)
        normalized["source_table"] = table_name
        normalized["source_mode"] = "local_sqlite_export"

        substance_key = (normalized.get("name"), normalized.get("cas"), normalized.get("ec"))
        if _row_has_any(row, ("substance", "cas", "ec number", "compound")) and substance_key not in seen_substances:
            substances.append(normalized)
            seen_substances.add(substance_key)

        if _row_has_any(row, tox_needles) or _row_has_any({"table": table_name}, tox_needles):
            toxicological_values.append(normalized)

        if _row_has_any(row, publication_needles) or _row_has_any({"table": table_name}, publication_needles):
            publications.append(normalized)

    related_aops = semantic_aop_context(query, limit=5)
    summary = f"Found {len(substances[:limit])} candidate substance record(s), {len(toxicological_values[:limit])} toxicological value/study record(s), and {len(publications[:limit])} publication/link record(s) in the local OpenFoodTox SQLite index."
    if not rows and related_aops:
        summary += f" No local OpenFoodTox rows matched, but KEvidence found {len(related_aops)} related AOP-Wiki pathway(s) for this query."
    return {
        "query": query,
        "configured": True,
        "status": openfoodtox_status(),
        "source_mode": "local_sqlite_export",
        "metadata": metadata,
        "substances": substances[:limit],
        "dossiers": [],
        "toxicological_values": toxicological_values[:limit],
        "publications": publications[:limit],
        "related_aops": related_aops,
        "summary": summary,
    }


async def query_openfoodtox(body: dict[str, Any]) -> dict[str, Any]:
    """Query EFSA OpenFoodTox dossiers imported into a local IUCLID 6 instance.

    The exact IUCLID endpoint paths can vary by deployment/version, so paths are
    configurable with environment variables. When the integration is not
    configured, return actionable setup guidance rather than pretending data were
    queried.
    """
    query = str(body.get("query") or body.get("q") or "").strip()[:300]
    limit = min(max(_safe_int(body.get("limit")) or 10, 1), 25)
    include_documents = bool(body.get("include_documents", True))
    include_dossiers = bool(body.get("include_dossiers", True))

    if not query:
        raise HTTPException(400, "query is required")

    status = openfoodtox_status()
    if not _openfoodtox_configured() and _openfoodtox_sqlite_available():
        return query_openfoodtox_sqlite(query, limit)
    if not status["configured"]:
        related_aops = semantic_aop_context(query, limit=5)
        summary = "OpenFoodTox content is not indexed yet. Zenodo provides a REST API to retrieve/download the OpenFoodTox files, and KEvidence can use scripts/import_openfoodtox.py --download-latest --db data/openfoodtox.db to download and index them locally."
        if related_aops:
            summary += f" Meanwhile, KEvidence found {len(related_aops)} related AOP-Wiki pathway(s) for this query, so the chemical does not lead to an empty result."
        return {
            "query": query,
            "configured": False,
            "status": status,
            "substances": [],
            "toxicological_values": [],
            "publications": [],
            "related_aops": related_aops,
            "summary": summary,
        }

    params = {"q": query, "search": query, "limit": limit, "include": "identifiers,synonyms,dossiers"}
    auth = _openfoodtox_auth()
    timeout = httpx.Timeout(30.0, connect=10.0)
    async with httpx.AsyncClient(auth=auth, timeout=timeout) as client:
        try:
            substance_payload = await _iuclid_get(client, OPENFOODTOX_SUBSTANCES_PATH, params=params)
        except httpx.HTTPStatusError as exc:
            print(f"[KEvidence] IUCLID substance query failed: {exc.response.status_code} {exc.response.text[:300]!r}")
            raise HTTPException(502, f"IUCLID substance query failed (status {exc.response.status_code}).") from None
        except (httpx.HTTPError, ValueError) as exc:
            print(f"[KEvidence] IUCLID substance query failed: {type(exc).__name__}: {exc}")
            raise HTTPException(502, "IUCLID substance query failed: the local IUCLID instance could not be reached.") from None

        substances = [_normalize_iuclid_substance(item) for item in _items_from_payload(substance_payload)[:limit]]
        dossiers: list[dict[str, Any]] = []
        documents: list[dict[str, Any]] = []

        if include_dossiers:
            for substance in substances[:5]:
                uuid = substance.get("uuid")
                if not uuid:
                    continue
                try:
                    dossier_payload = await _iuclid_get(client, OPENFOODTOX_DOSSIERS_PATH, params={"substance": uuid, "q": query, "limit": 10})
                    for item in _items_from_payload(dossier_payload)[:10]:
                        record = _normalize_iuclid_record(item)
                        record["substance_uuid"] = uuid
                        dossiers.append(record)
                except httpx.HTTPError:
                    continue

        if include_documents:
            for dossier in dossiers[:5]:
                dossier_uuid = dossier.get("uuid")
                if not dossier_uuid:
                    continue
                path = OPENFOODTOX_DOCUMENTS_PATH_TEMPLATE.format(dossier_uuid=dossier_uuid)
                for section, bucket in (("toxicological_information", "tox"), ("literature_references", "pub")):
                    try:
                        doc_payload = await _iuclid_get(client, path, params={"section": section, "q": query, "limit": 25})
                    except httpx.HTTPError:
                        continue
                    for item in _items_from_payload(doc_payload)[:25]:
                        record = _normalize_iuclid_record(item)
                        record["dossier_uuid"] = dossier_uuid
                        record["record_group"] = bucket
                        documents.append(record)

    toxicological_values = [d for d in documents if d.get("record_group") == "tox"]
    publications = [d for d in documents if d.get("record_group") == "pub" or d.get("url")]
    related_aops = semantic_aop_context(query, limit=5)
    return {
        "query": query,
        "configured": True,
        "status": status,
        "source_mode": "local_iuclid_public_rest_api",
        "substances": substances,
        "dossiers": dossiers,
        "toxicological_values": toxicological_values,
        "publications": publications,
        "related_aops": related_aops,
        "summary": f"Found {len(substances)} candidate substance record(s), {len(toxicological_values)} toxicological value/study record(s), and {len(publications)} publication/link record(s) from the configured local IUCLID integration.",
    }


# ---------------------------------------------------------------------------
# API Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/health")
async def health():
    return {"status": "ok", "version": CODE_VERSION, "aops": len(get_all_aops()), "guidance_releases": len(GUIDANCE_RELEASES)}


@app.get("/api/aops")
async def list_aops(search: Optional[str] = None, limit: int = 100):
    limit = min(max(limit, 1), 500)
    search = (search or "")[:300]
    if search:
        # AOP discovery needs chemical/stressor lookup as well as title/event text
        # search. Chemicals such as rotenone may appear as prototypical stressors
        # rather than in an AOP title or key-event name, so text-only search can
        # incorrectly return no results.
        results = []
        seen_ids = set()

        for match in find_aops_by_chemical(search):
            detail = get_aop_detail(match["aop_id"])
            if not detail or detail["id"] in seen_ids:
                continue
            seen_ids.add(detail["id"])
            results.append({
                "id": detail["id"],
                "title": detail.get("title", match.get("aop_title", "")),
                "mie": detail.get("mie"),
                "ao": detail.get("ao"),
                "match_basis": "chemical/stressor index",
                "matched_stressor": match.get("stressor"),
            })

        for result in search_aops_text(search, limit):
            if result["id"] in seen_ids:
                continue
            result = dict(result)
            result["match_basis"] = "AOP/event text search"
            seen_ids.add(result["id"])
            results.append(result)
            if len(results) >= limit:
                break

        return {"results": results[:limit], "count": len(results[:limit])}
    aops = get_all_aops()
    return {"results": aops[:limit], "count": len(aops)}


@app.get("/api/aops/{aop_id}")
async def get_aop(aop_id: int):
    detail = get_aop_detail(aop_id)
    if not detail:
        raise HTTPException(404, f"AOP {aop_id} not found")
    # Enrich with computed fields
    detail["evidence_summary"] = {}
    for ker in detail.get("kers", []):
        ev = ker.get("evidence")
        if ev:
            label = evidence_label(ev)
            detail["evidence_summary"][label] = detail["evidence_summary"].get(label, 0) + 1
    return detail


MAX_QUESTION_CHARS = 8000


@app.post("/api/chat")
def chat(body: dict):
    """Main chat endpoint — accepts user query, returns LLM answer grounded in AOP data."""
    query = body.get("message")
    query = query.strip() if isinstance(query, str) else ""
    if not query:
        raise HTTPException(400, "message is required")
    if len(query) > MAX_QUESTION_CHARS:
        raise HTTPException(413, f"The question is too long (limit {MAX_QUESTION_CHARS} characters).")

    workbench_context = body.get("context") if isinstance(body.get("context"), dict) else {}
    step = workbench_context.get("workflow_step")
    accounts.log("assistant.question", {"step": str(step or "aop")[:30], "domain": str(workbench_context.get("domain") or "")[:40]})
    if step == "characterisation":
        return characterisation_chat(query, workbench_context)
    if step == "sanitisation":
        return sanitisation_chat(query, workbench_context)
    if step == "completeness":
        return completeness_chat(query, workbench_context)
    if step in STEP_GUIDANCE_STEPS:
        guided = step_guidance_chat(query, workbench_context, step)
        if guided:
            return guided
    selected_aop_id = _safe_int(
        workbench_context.get("selected_aop_id")
        or workbench_context.get("aop_id")
        or body.get("selected_aop_id")
        or body.get("aop_id")
    )
    context_lines = []
    chemical_context = str(workbench_context.get("chemical") or "").strip()
    if chemical_context:
        context_lines.append(f"Current chemical/stressor: {chemical_context}")
    if workbench_context.get("use_case"):
        context_lines.append(f"Assessment use case: {workbench_context.get('use_case')}")
    if workbench_context.get("route"):
        context_lines.append(f"Exposure route/context: {workbench_context.get('route')}")
    if workbench_context.get("population"):
        context_lines.append(f"Population/species: {workbench_context.get('population')}")
    if workbench_context.get("endpoint_domain"):
        context_lines.append(f"Endpoint of concern: {workbench_context.get('endpoint_domain')}")
    exposure_estimate = workbench_context.get("exposure_estimate") or workbench_context.get("exposure")
    if exposure_estimate:
        context_lines.append(f"Exposure estimate (exposure assessment step): {exposure_estimate}")

    # HARD FUNNEL step 1: Build context from the explicit workbench selection first.
    # The workflow UI may ask short prompts such as "Explain AOP". Those prompts
    # are only meaningful together with the selected chemical/AOP state, so use the
    # structured state rather than relying on the free-text prompt to rediscover it.
    context = ""
    selected_detail = get_aop_detail(selected_aop_id) if selected_aop_id else None
    if selected_detail:
        context = _format_aop_detail(selected_detail, include_all_kers=True, include_all_events=True)
        context_lines.append(f"Selected AOP: AOP {selected_detail['id']} - {selected_detail.get('title', '')}")
    else:
        # If the workbench has a chemical but no selected AOP yet, search the
        # chemical/stressor directly before blending it with the user's prompt.
        # This preserves cases such as rotenone, where the useful lookup term is
        # the workflow chemical rather than the short assistant prompt text.
        if chemical_context:
            context = build_context_for_query(chemical_context)
        if not context:
            context_query_parts = [query, chemical_context]
            if selected_aop_id:
                context_query_parts.append(f"AOP {selected_aop_id}")
            # HARD FUNNEL step 1 fallback: Build context from the query plus any
            # chemical context available from the workbench.
            context = build_context_for_query(" ".join(part for part in context_query_parts if part))
    aop_count = len(get_all_aops())

    # HARD FUNNEL step 2: Extract meaningful search terms from user query
    search_terms = set(re.findall(r"[a-zA-Z]{4,}", f"{query} {chemical_context}".lower()))
    stopwords_chat = {"what", "does", "that", "this", "with", "have", "from", "they", "them",
                      "when", "where", "will", "would", "could", "should", "about", "there",
                      "their", "your", "which", "peach", "bits", "apple", "seed", "food",
                      "tell", "show", "find", "list", "give", "know", "need", "want",
                      "associated", "related", "involve", "involves", "involving",
                      "cause", "caused", "causes", "causing", "lead", "leads", "leading",
                      "affect", "affects", "affected", "called", "known", "also",
                      "some", "any", "many", "much", "most", "more", "very", "just",
                      "look", "like", "used", "using", "help", "still", "even",
                      "thing", "things", "really", "actually", "basically", "usually",
                      "another", "other", "every", "each", "both", "than", "then","else",
                      "after", "before", "first", "last", "next", "able", "sure","possible"}
    meaningful_terms = [t for t in search_terms if t not in stopwords_chat]

    # HARD FUNNEL step 3: If no context yet, try each meaningful term individually
    if not context:
        for t in meaningful_terms:
            context = build_context_for_query(t)
            if context:
                break

    # HARD FUNNEL step 4: RELEVANCE CHECK — verify found AOP data actually
    # relates to what the user asked about
    if context and meaningful_terms and not selected_detail and not chemical_context:
        # Extract AOP IDs from the context
        found_aop_ids = set(re.findall(r"AOP (\d+)", context))
        if found_aop_ids:
            conn_rel = sqlite3.connect(str(DB_PATH))
            cur_rel = conn_rel.cursor()
            context_relevant = False
            for tid in found_aop_ids:
                for term in meaningful_terms:
                    # Check title + events with WORD BOUNDARY
                    cur_rel.execute(
                        "SELECT 1 FROM aops WHERE id = ? AND "
                        "(LOWER(title) = ? OR LOWER(title) LIKE ? OR LOWER(title) LIKE ?) "
                        "UNION SELECT 1 FROM events WHERE aop_id = ? AND "
                        "(LOWER(event_name) = ? OR LOWER(event_name) LIKE ? OR LOWER(event_name) LIKE ?) "
                        "LIMIT 1",
                        (tid, term, f"{term} %", f"% {term}",
                         tid, term, f"{term} %", f"% {term}"),
                    )
                    if cur_rel.fetchone():
                        context_relevant = True
                        break
                    # Also check scraped text (chemical names live in abstract, not events)
                    fpath = AOP_CACHE_DIR / f"aop_{tid}.txt"
                    if fpath.exists():
                        text = fpath.read_text().lower()
                        if term in text:
                            context_relevant = True
                            break
                if context_relevant:
                    break
            conn_rel.close()

            if not context_relevant:
                # Context found but unrelated to query — discard
                context = ""

    # HARD FUNNEL step 5: QUERY DECOMPOSITION — ask the LLM to suggest AOP-relevant
    # entities the query might relate to, then VERIFY each against the database.
    # This enables "peach pits → amygdalin → cyanide → AOP"-type reasoning
    # WITHOUT letting the LLM fabricate AOP data.
    if not context:
        decomposition_result = _decompose_with_verification(query, aop_count)
        if decomposition_result:
            return decomposition_result

    if not context:
        return {
            "answer": "I couldn't find any matching AOPs in the OECD AOP-Wiki database for your query. "
                      "KEvidence answers questions grounded in the AOP-Wiki. "
                      "Try asking about a specific chemical or adverse outcome — for example: "
                      "'What AOPs involve rotenone?', 'Weight of evidence for AOP 3', or 'AOPs for liver steatosis'.",
            "sources": [],
            "no_data": True,
        }

    system = SYSTEM_PROMPT.format(aop_count=aop_count)

    messages = [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": f"Here is relevant AOP data from the database:\n\n{context}\n\n---\n\nCurrent workbench context:\n{chr(10).join(context_lines) if context_lines else 'No structured workbench context supplied.'}\n\n---\n\nUser question: {query}",
        },
    ]

    try:
        answer = ai.llm_chat(messages, feature="assistant.aop", temperature=0.3, max_tokens=1500)
    except ai.AIError as e:
        return {"answer": str(e), "sources": [], "no_ai": isinstance(e, ai.AINotConfigured)}

    # Extract AOP references from the answer for source citation
    refs = re.findall(r"AOP\s+(\d+)", answer)
    source_aops = []
    for rid in refs[:5]:
        detail = get_aop_detail(int(rid))
        if detail:
            source_aops.append({"id": detail["id"], "title": detail["title"]})

    return {"answer": answer, "sources": source_aops}


@app.get("/api/openfoodtox/status")
async def api_openfoodtox_status():
    return openfoodtox_status()


@app.post("/api/openfoodtox/query")
async def api_openfoodtox_query(body: dict):
    return await query_openfoodtox(body)


@app.post("/api/assess")
async def evidence_to_decision_assessment(body: dict):
    """Evidence-to-decision assessment workspace.

    Builds structured regulatory risk-assessment outputs from AOP evidence:
    hazard hypotheses, confidence, uncertainty, data gaps, and targeted next
    NAM/data-generation recommendations.
    """
    return build_evidence_to_decision_assessment(body)


@app.get("/api/bioactivity/status")
async def api_bioactivity_status():
    return bioactivity_status()


@app.post("/api/bioactivity/search")
async def api_bioactivity_search(body: dict):
    return query_bioactivity(body)


@app.post("/api/quantitative-assessment")
async def quantitative_assessment(body: dict):
    """Quantitative AOP / exposure-aware risk module.

    Compares NAM concentration-response points of departure with exposure
    estimates, applies simple user-supplied IVIVE factors when provided, and
    returns screening margins plus quantitative-readiness interpretation.
    """
    return build_quantitative_assessment(body)


@app.get("/api/woe")
async def weight_of_evidence(chemical: str, aop_id: Optional[int] = None):
    """Weight of Evidence endpoint.
    Given a chemical name, finds associated AOPs and returns structured WoE.
    Optionally filter by specific AOP ID.
    """
    chemical = chemical[:300]
    aops = find_aops_by_chemical(chemical)
    if not aops:
        return {"chemical": chemical, "aops": [], "summary": "No AOPs found for this chemical."}

    if aop_id:
        aops = [a for a in aops if a["aop_id"] == aop_id]

    detailed_aops = []
    for aop_match in aops:
        detail = get_aop_detail(aop_match["aop_id"])
        if not detail:
            continue

        # Count evidence levels across KERs
        evidence_counts = {"High": 0, "Moderate": 0, "Low": 0, "Not Specified": 0}
        quant_counts = {"High": 0, "Moderate": 0, "Low": 0, "Not Specified": 0}
        ker_details = []
        for ker in detail.get("kers", []):
            ev_label = evidence_label(ker.get("evidence"))
            quant_label = evidence_label(ker.get("quantitative"))
            evidence_counts[ev_label] = evidence_counts.get(ev_label, 0) + 1
            quant_counts[quant_label] = quant_counts.get(quant_label, 0) + 1
            ker_details.append({
                "upstream_event_id": ker["upstream_event_id"],
                "downstream_event_id": ker["downstream_event_id"],
                "relationship_type": ker["rel_type"],
                "evidence": ev_label,
                "quantitative_understanding": quant_label,
            })

        # Build pathway string
        events = detail.get("events", [])
        pathway_events = []
        for ev in events:
            pathway_events.append({
                "event_id": ev["event_id"],
                "event_name": ev["event_name"],
                "event_type": ev["event_type"],
            })

        detailed_aops.append({
            "aop_id": detail["id"],
            "title": detail["title"],
            "mie": detail.get("mie", ""),
            "ao": detail.get("ao", ""),
            "oecd_status": detail.get("oecd_status", "Unknown"),
            "stressors": [s for s in aop_match.get("stressor", "").split(",") if s],
            "evidence_summary": evidence_counts,
            "quantitative_summary": quant_counts,
            "total_kers": len(ker_details),
            "ker_details": ker_details,
            "pathway_events": pathway_events,
        })

    return {
        "chemical": chemical,
        "aops": detailed_aops,
        "summary": f"Found {len(detailed_aops)} AOPs associated with '{chemical}'.",
    }


# ---------------------------------------------------------------------------
# Identity & characterisation (guidance-grounded; feed additives today, chemical MVP)
# ---------------------------------------------------------------------------
CHAR_REGISTRY = charmod.load_domains()
# Every registered domain gets the workflow and sanitisation; only grounded ones (guidance bundled) get the
# guidance-grounded characterisation and assistant.
DOMAIN_INFO = {d["id"]: d for d in CHAR_REGISTRY["domains"]}
CHAR_DOMAINS = {d["id"]: charmod.load_domain_bundle(d["id"]) for d in CHAR_REGISTRY["domains"] if charmod.is_grounded(d)}
NOT_GROUNDED_MESSAGE = ("No guidance is bundled for {label} yet, so the guidance-grounded characterisation and assistant are not "
                        "available for it. The risk-assessment workflow, AOP/NAM tools and sanitisation work for every domain. "
                        "Grounded today: {grounded}. To add {label}, contribute its guidance PDFs and a catalogue quoting them "
                        "(see README, Domains).")

CHAR_SYSTEM_PROMPT = """You are the KEvidence characterisation assistant for {role}.
Domain: {domain}. You answer ONLY from the guidance entries supplied below, each with a verbatim quote and guidance text excerpts.
The guidance documents loaded for this domain are:
{sources}

Rules:
1. Ground every statement in the supplied guidance entries. Cite the document, section and page, e.g. (FEEDAP 2017 guidance (5023) §2.1.3, p.5), and the entry ID.
2. Quote the guidance verbatim when the exact wording matters (batch numbers, durations, methods, thresholds).
3. If the supplied entries do not answer the question, say that the loaded guidance does not address it, and name the guidance that may apply if one
   is listed. Never fill gaps from general knowledge, and never invent requirements, numbers or section references.
4. Entries from the EFSA WGS statement describe what applicants should report and the usual thresholds; the statement itself says it defines
   no assessment criteria and does not say when WGS data are needed. Do not present its thresholds as pass/fail criteria for a conclusion.
5. When a dossier gap summary is supplied, relate your answer to it, but do not assume dossier content beyond it.
6. Do not draw safety or efficacy conclusions; characterisation supports, but is not, the risk assessment.
7. Dataset blocks (QPS cycle taxa, MIC cut-offs, VICH solvent limits) were extracted from the guidance documents. The QPS dataset is PARTIAL:
   never say a species is not QPS because it is absent from it; say it is not in the dataset and the full QPS list must be checked.
   State VICH Option 1 limits together with their 10 g/day basis.
8. The guidance entries come from several documents with different dates. Where two entries differ (e.g. the age limit on batch data in a first
   application versus a renewal), state both and say which situation each applies to; do not merge them.
9. Workflow step in use: {step}. Prefer entries for that step but cite whichever supplied entry answers the question."""


def _char_domain(domain: Optional[str]) -> dict:
    """Resolve a domain id to its grounding bundle. An unknown domain is an error: the backend never
    falls back to another domain's guidance."""
    domain = domain or CHAR_REGISTRY["default_domain"]
    if domain in CHAR_DOMAINS:
        return CHAR_DOMAINS[domain]
    if domain in DOMAIN_INFO:
        raise HTTPException(400, NOT_GROUNDED_MESSAGE.format(label=DOMAIN_INFO[domain]["label"],
                                                             grounded=", ".join(b["label"] for b in CHAR_DOMAINS.values())))
    raise HTTPException(400, f"Unknown domain '{domain}'. Available: {', '.join(DOMAIN_INFO)}.")


def _char_meta(raw: str) -> dict:
    try:
        meta = json.loads(raw or "{}")
    except ValueError:
        raise HTTPException(400, "meta must be a JSON object")
    if not isinstance(meta, dict):
        raise HTTPException(400, "meta must be a JSON object")
    components = meta.get("components") or []
    if not isinstance(components, list):
        raise HTTPException(400, "meta.components must be a list")
    meta["components"] = [
        {k: str(c.get(k) or "").strip()[:200] for k in ("name", "cas", "role")}
        for c in components[:20] if isinstance(c, dict)
    ]
    formulations = meta.get("formulations") or []
    if isinstance(formulations, str):
        formulations = formulations.splitlines()
    meta["formulations"] = [str(f).strip()[:100] for f in formulations[:10] if str(f).strip()]
    meta["authorisation"] = str(meta.get("authorisation") or "").strip()[:300]
    return meta


@app.get("/api/domains")
async def characterisation_domains():
    """Domains with grounding guidance loaded in this instance, and the default."""
    return {
        "default": CHAR_REGISTRY["default_domain"],
        "domains": [{"id": d["id"], "label": d["label"], "panel": d.get("panel", ""), "description": d.get("description", ""),
                     "grounded": d["id"] in CHAR_DOMAINS,
                     "sources": [charmod.source_short_name(s["catalogue"]) for s in CHAR_DOMAINS[d["id"]]["sources"]] if d["id"] in CHAR_DOMAINS else [],
                     "transparency_sector": d["transparency_sector"]}
                    for d in CHAR_REGISTRY["domains"]],
    }


@app.get("/api/characterisation/guidance")
async def characterisation_guidance(domain: str = ""):
    """Guidance catalogue, grounding status of every requirement, and scope, for one domain."""
    bundle = _char_domain(domain)
    primary = bundle["primary"]
    status = charmod.guidance_status(primary["catalogue"], bundle["directory"])
    status["domain"] = {"id": bundle["id"], "label": bundle["label"]}
    status["sources"] = [charmod.source_status(s) for s in bundle["sources"]]
    status["datasets"] = charmod.datasets_status(bundle)
    return status


@app.get("/api/characterisation/guidance.pdf")
async def characterisation_guidance_pdf(domain: str = "", source: str = ""):
    """A bundled guidance document of the domain (unmodified). `source` is a catalogue_id; default is the primary."""
    bundle = _char_domain(domain)
    src = next((s for s in bundle["sources"] if s["catalogue"]["catalogue_id"] == source), None) if source else bundle["primary"]
    if src is None:
        raise HTTPException(404, "Unknown guidance source for this domain")
    g = src["catalogue"]["guidance"]
    pdf = src.get("pdf_path") or bundle["directory"] / g["bundled_file"]
    if not pdf.exists():
        raise HTTPException(404, "Guidance PDF not bundled in this instance")
    return FileResponse(str(pdf), media_type="application/pdf", filename=f"EFSA_{g['doi'].rsplit('/', 1)[-1]}.pdf")


@app.post("/api/characterisation/analyse")
def characterisation_analyse(
    files: list[UploadFile] = File(default=[]),
    urls: str = Form(""),
    meta: str = Form("{}"),
    allow_external_llm: str = Form("false"),
    domain: str = Form(""),
):
    """Characterise a product from dossier documents (uploads and/or URLs), grounded in the chosen domain.

    Documents are processed in memory for this request only and are not stored.
    The response contains the structured requirement evaluation, the data-gap
    analysis and the EFSA-structured characterisation in Markdown.
    """
    bundle = _char_domain(domain)
    catalogue, guidance_pages = bundle["primary"]["catalogue"], bundle["primary"]["pages"]
    meta_obj = _char_meta(meta)
    url_list = [u.strip() for u in re.split(r"[\n\r]+", urls or "") if u.strip()]
    if not files and not url_list:
        raise HTTPException(400, "Provide at least one document upload or URL.")
    if len(files) > charmod.MAX_FILES:
        raise HTTPException(413, f"At most {charmod.MAX_FILES} files per analysis.")

    docs, notes = [], []
    budget = charmod.FetchBudget()  # bytes shared by uploads and URLs; seconds for the URLs
    for upload in files:
        content = upload.file.read(charmod.MAX_FILE_BYTES + 1)
        try:
            budget.spend(len(content))
        except ValueError as exc:
            raise HTTPException(413, str(exc))
        docs.append(charmod.extract_document((upload.filename or "upload")[:300], content, f"D{len(docs) + 1}",
                                             "upload", (upload.content_type or "")[:100]))
    for url in url_list[:10]:
        fetched, fetch_notes = charmod.fetch_url_documents(url[:2000], len(docs) + 1, budget=budget)
        docs.extend(fetched)
        notes.extend(fetch_notes)
    if len(url_list) > 10:
        notes.append(f"{len(url_list) - 10} URL(s) ignored (limit 10 per analysis).")

    template_path = charmod.domain_template_path(bundle)
    result = charmod.analyse_dossier(docs, meta_obj, catalogue, guidance_pages, notes, template_path=template_path)
    result["domain"] = {"id": bundle["id"], "label": bundle["label"]}
    accounts.log("characterisation.analysed", {"domain": bundle["id"], "documents": len(docs),
                                               "ai_narrative_requested": str(allow_external_llm).lower() in ("1", "true", "yes", "on")})

    use_llm = str(allow_external_llm).lower() in ("1", "true", "yes", "on")
    result["llm"] = {"requested": use_llm, "used": False}
    if use_llm:
        if not ai.user_has_ai():
            result["llm"]["error"] = ai.NOT_CONFIGURED
        else:
            try:
                result["narrative"] = charmod.draft_narrative(result, ai.json_completer("characterisation.narrative"))
                result["llm"]["used"] = bool(result["narrative"])
                result["markdown"] = charmod.render_markdown(result, catalogue, template_path)
            except ai.AIError as exc:
                result["llm"]["error"] = f"Narrative drafting failed: {exc}"
            except Exception as exc:
                result["llm"]["error"] = f"Narrative drafting failed: {type(exc).__name__}"
    return result


@app.post("/api/characterisation/export.docx")
def characterisation_export_docx(body: dict):
    """Word version of the on-screen characterisation. The client sends the Markdown it is showing, so the
    download always equals the screen; nothing is stored."""
    markdown = body.get("markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        raise HTTPException(400, "markdown is required")
    if len(markdown) > docx_export.MAX_MARKDOWN_CHARS:
        raise HTTPException(413, "Characterisation is too large to export")
    name = re.sub(r"\.{2,}", ".", re.sub(r"[^A-Za-z0-9._-]+", "_", str(body.get("product_name") or "additive")))[:60].strip("._") or "additive"
    title = str(body.get("title") or f"Characterisation of the additive — {body.get('product_name') or ''}").strip()[:200]
    accounts.log("characterisation.exported_docx", {"chars": len(markdown)})
    try:
        content = docx_export.markdown_to_docx(markdown, title)
    except docx_export.ExportTooLarge as exc:
        raise HTTPException(413, str(exc))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return Response(content=content, media_type=docx_export.DOCX_MEDIA_TYPE,
                    headers={"Content-Disposition": f'attachment; filename="characterisation_{name}.docx"'})


def characterisation_chat(query: str, workbench_context: dict) -> dict:
    domain = str(workbench_context.get("domain") or "")[:40]
    try:
        bundle = _char_domain(domain)
    except HTTPException:
        # Another domain was chosen but no guidance for it is loaded: refuse rather than answer from feed guidance.
        label = DOMAIN_INFO.get(domain, {}).get("label", domain)
        return {"answer": NOT_GROUNDED_MESSAGE.format(label=label, grounded=", ".join(b["label"] for b in CHAR_DOMAINS.values()))
                          if domain in DOMAIN_INFO else f"Unknown domain '{domain}'. Available: {', '.join(DOMAIN_INFO)}.",
                "sources": [], "guidance_requirements": [], "no_data": True}
    gap_summary = workbench_context.get("characterisation_gaps") or []
    if not isinstance(gap_summary, list):
        gap_summary = []
    gap_terms = " ".join(f"{g.get('id', '')} {g.get('title', '')}" for g in gap_summary[:30] if isinstance(g, dict))
    guidance_ctx, ids = charmod.domain_context_for_question(query, bundle, step="characterisation")
    if (not ids or re.search(r"\bgaps?\b|missing|dossier", query, re.I)) and gap_terms:
        # Questions about "the gaps" are answered from the requirements behind the current gap list.
        guidance_ctx, ids = charmod.domain_context_for_question(query, bundle, extra_terms=gap_terms, limit=8, step="characterisation")
    dataset_ctx = charmod.dataset_context(query, bundle)
    if dataset_ctx:
        guidance_ctx = f"{guidance_ctx}\n\n{dataset_ctx}".strip()
    names = [charmod.source_short_name(s["catalogue"]) for s in bundle["sources"]]
    if not guidance_ctx:
        _, elsewhere = charmod.domain_context_for_question(query, bundle)
        if elsewhere:
            steps_hit = sorted({st for src in bundle["sources"] for e in src["catalogue"]["requirements"] if e["id"] in elsewhere
                                for st in charmod.entry_steps(e) if st != "characterisation"})
            names_map = {"hazard-char": "2. Hazard characterisation", "exposure": "3. Exposure assessment", "risk-char": "4. Risk characterisation"}
            return {"answer": "The guidance that answers this is grounded in another step. Open " +
                              " or ".join(names_map[x] for x in steps_hit if x in names_map) + " and ask the assistant there.",
                    "sources": [], "guidance_requirements": [], "no_data": True}
        return {
            "answer": f"I could not match this question to the guidance loaded for {bundle['label']} ({'; '.join(names)}). "
                      "In Identity & characterisation I only answer from that guidance — try naming the topic (e.g. batches, impurities, "
                      "dusting potential, stability, homogeneity, WGS depth, ANI) or the section (e.g. §2.1.4).",
            "sources": [], "guidance_requirements": [], "no_data": True,
        }
    lines = []
    for g in gap_summary[:40]:
        if isinstance(g, dict):
            lines.append(f"- {g.get('id')} (§{g.get('guidance_section')}): {g.get('status')}"
                         + (f" — {'; '.join(str(m) for m in (g.get('missing') or [])[:3])}" if g.get("missing") else ""))
    product = workbench_context.get("characterisation_product") or ""
    user = (f"Guidance entries ({bundle['label']}):\n\n{guidance_ctx}\n\n---\n\n"
            f"Dossier gap summary{(' for ' + str(product)) if product else ''}:\n"
            f"{chr(10).join(lines) if lines else 'No dossier analysed yet.'}\n\n---\n\nQuestion: {query}")
    system = CHAR_SYSTEM_PROMPT.format(
        role=bundle["assistant_role"] or "scientific officers", domain=bundle["label"], step="characterisation",
        sources="\n".join(f"- {s['catalogue']['guidance']['citation']}" for s in bundle["sources"]))
    try:
        answer = ai.llm_chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                             feature="assistant.characterisation", temperature=0.1, max_tokens=1200)
    except ai.AIError as e:
        return {"answer": str(e), "sources": [], "guidance_requirements": ids, "no_ai": isinstance(e, ai.AINotConfigured)}
    return {"answer": answer, "sources": [], "guidance_requirements": ids}


STEP_GUIDANCE_STEPS = ("hazard-char", "exposure", "risk-char")
STEP_LABELS = {"hazard-char": "2. Hazard characterisation", "exposure": "3. Exposure assessment", "risk-char": "4. Risk characterisation"}


def step_guidance_chat(query: str, workbench_context: dict, step: str) -> Optional[dict]:
    """Answer from the domain's guidance entries tagged for this workflow step. Returns None when no entry
    matches, so the caller can fall back to the AOP-grounded assistant."""
    try:
        bundle = _char_domain(str(workbench_context.get("domain") or "")[:40])
    except HTTPException:
        return None
    guidance_ctx, ids = charmod.domain_context_for_question(query, bundle, step=step)
    dataset_ctx = charmod.dataset_context(query, bundle)
    if not ids and not dataset_ctx:
        return None
    if dataset_ctx:
        guidance_ctx = f"{guidance_ctx}\n\n{dataset_ctx}".strip()
    lines = [f"Workflow step: {STEP_LABELS[step]}"]
    for key, label in (("chemical", "Substance"), ("exposure_estimate", "Exposure estimate"), ("route", "Route"), ("population", "Population/species")):
        if workbench_context.get(key):
            lines.append(f"{label}: {str(workbench_context[key])[:300]}")
    user = (f"Guidance entries ({bundle['label']}, entries for this step):\n\n{guidance_ctx}\n\n---\n\n"
            f"Workbench context:\n{chr(10).join(lines)}\n\n---\n\nQuestion: {query}")
    system = CHAR_SYSTEM_PROMPT.format(
        role=bundle["assistant_role"] or "scientific officers", domain=bundle["label"], step=STEP_LABELS[step],
        sources="\n".join(f"- {s['catalogue']['guidance']['citation']}" for s in bundle["sources"]))
    try:
        answer = ai.llm_chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                             feature=f"assistant.{step}", temperature=0.1, max_tokens=1200)
    except ai.AIError as e:
        return {"answer": str(e), "sources": [], "guidance_requirements": ids, "no_ai": isinstance(e, ai.AINotConfigured)}
    return {"answer": answer, "sources": [], "guidance_requirements": ids}


# ---------------------------------------------------------------------------
# Publication — sanitisation under the Transparency Regulation (Art. 38-39e GFL; EFSA practical arrangements)
# ---------------------------------------------------------------------------
SANI_RULES = sanmod.load_rules()

SANI_SYSTEM_PROMPT = """You are the KEvidence sanitisation assistant for EFSA staff preparing documents for publication under the
Transparency Regulation (Regulation (EU) 2019/1381, Articles 38 to 39e of Regulation (EC) No 178/2002).
You answer ONLY from the entries of EFSA's practical arrangements on transparency and confidentiality supplied below
({citation}), each with a verbatim quote and the decision text.

Rules:
1. Ground every statement in the supplied entries. Cite the article and page, e.g. (PA Art. 4(5), p.7), and the entry ID.
2. Quote the decision verbatim when the exact wording matters (exceptions, the 5% turnover threshold, the five-year rule).
3. If the entries do not answer the question, say the loaded practical arrangements do not address it. Never fill gaps from
   general knowledge, and never invent items, deadlines or articles.
4. Keep the roles apart: the applicant requests confidentiality, EFSA decides (it is not the assistant's or the user's call
   whether an item IS confidential). Personal data are masked by default, except the applicant's name and address, authors of
   published studies and participants/observers of EFSA scientific meetings.
5. Annex items that exclude 'information which is relevant to the assessment of safety' cannot be masked for that information.
6. When a proposal summary is supplied, relate the answer to it, but do not assume document content beyond it."""


def _sani_sector(sector: str, domain: str = "") -> str:
    if not sector:
        entry = next((d for d in CHAR_REGISTRY["domains"] if d["id"] == (domain or CHAR_REGISTRY["default_domain"])), None)
        sector = (entry or {}).get("transparency_sector", "a")
    if sector not in SANI_RULES["catalogue"]["sectors"]:
        raise HTTPException(400, f"Unknown sector '{sector}'. Available: {', '.join(SANI_RULES['catalogue']['sectors'])}.")
    return sector


def _read_pdf_upload(file: UploadFile) -> bytes:
    content = file.file.read(sanmod.MAX_FILE_BYTES + 1)
    if len(content) > sanmod.MAX_FILE_BYTES:
        raise HTTPException(413, f"File exceeds {sanmod.MAX_FILE_BYTES // (1024 * 1024)} MB.")
    return content


@app.get("/api/sanitisation/rules")
async def sanitisation_rules(sector: str = "", domain: str = ""):
    """The confidentiality/personal-data rules of the EFSA practical arrangements, their grounding status, and which apply to a sector."""
    status = sanmod.rules_status(SANI_RULES, _sani_sector(sector, domain))
    status["sector"] = _sani_sector(sector, domain)
    return status


@app.get("/api/sanitisation/rules.pdf")
async def sanitisation_rules_pdf():
    """The bundled EFSA decision on practical arrangements concerning transparency and confidentiality (unmodified)."""
    pdf = SANI_RULES["directory"] / SANI_RULES["catalogue"]["guidance"]["bundled_file"]
    if not pdf.exists():
        raise HTTPException(404, "Practical arrangements PDF not bundled in this instance")
    return FileResponse(str(pdf), media_type="application/pdf", filename="EFSA_practical_arrangements_transparency_confidentiality.pdf")


@app.post("/api/sanitisation/analyse")
def sanitisation_analyse(
    file: UploadFile = File(...),
    sector: str = Form(""),
    domain: str = Form(""),
    applicant: str = Form(""),
    applicant_address: str = Form(""),
    requests: str = Form(""),
    allow_external_llm: str = Form("false"),
):
    """Propose redactions for one PDF. Processed in memory for this request only; nothing is stored.
    The AI review sends the page text to the user's own AI provider and runs only when allow_external_llm is set."""
    sector = _sani_sector(sector, domain)
    content = _read_pdf_upload(file)
    use_llm = str(allow_external_llm).lower() in ("1", "true", "yes", "on")
    complete = None
    llm_error = ""
    if use_llm:
        if ai.user_has_ai():
            complete = ai.json_completer("sanitisation.ai_review", max_tokens=4000)
        else:
            llm_error = ai.NOT_CONFIGURED
    try:
        result = sanmod.propose(content, SANI_RULES, sector, filename=(file.filename or "document.pdf")[:200],
                                applicant=applicant[:300], applicant_address=applicant_address[:500],
                                requests_raw=requests[:100_000], complete=complete)
    except sanmod.SanitisationError as exc:
        raise HTTPException(400, str(exc))
    if llm_error:
        result["ai"] = {"requested": True, "used": False, "errors": [llm_error]}
    accounts.log("sanitisation.analysed", {"sector": sector, "pages": result["document"]["pages"],
                                           "proposals": len(result["proposals"]), "ai_review": bool(result["ai"].get("used"))})
    return result


@app.post("/api/sanitisation/locate")
def sanitisation_locate(file: UploadFile = File(...), text: str = Form(...), basis: str = Form(""), sector: str = Form(""), domain: str = Form("")):
    """Every occurrence of a text the reviewer adds by hand, with its boxes. Nothing is stored."""
    sector = _sani_sector(sector, domain)
    content = _read_pdf_upload(file)
    try:
        return {"proposals": sanmod.locate_text(content, SANI_RULES, sector, text, basis[:80])}
    except sanmod.SanitisationError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/sanitisation/apply")
def sanitisation_apply(
    file: UploadFile = File(...),
    redactions: str = Form(...),
    label_boxes: str = Form("false"),
    sector: str = Form(""),
    domain: str = Form(""),
):
    """Burn the selected redactions into the PDF, scrub metadata/annotations/attachments, verify, and return the
    sanitised PDF (base64) with a verification report and an internal sanitisation record. Nothing is stored."""
    sector = _sani_sector(sector, domain)
    content = _read_pdf_upload(file)
    try:
        items = json.loads(redactions)
    except ValueError:
        raise HTTPException(400, "redactions must be JSON")
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", (file.filename or "document.pdf").rsplit(".", 1)[0])[:80].strip("._") or "document"
    try:
        pdf, report = sanmod.apply(content, items, label_boxes=str(label_boxes).lower() in ("1", "true", "yes", "on"),
                                   title="Non-confidential version")
    except sanmod.SanitisationError as exc:
        raise HTTPException(400, str(exc))
    sector_info = {"id": sector, **SANI_RULES["catalogue"]["sectors"][sector]}
    accounts.log("sanitisation.applied", {"sector": sector, "boxes": report["redaction_boxes"],
                                          "verified": report["verification"]["passed"]})
    applied = [i for i in items if isinstance(i, dict)]
    return {
        "filename": f"{name}_sanitised.pdf",
        "pdf_base64": base64.b64encode(pdf).decode("ascii"),
        "report": report,
        "log_markdown": sanmod.log_markdown(file.filename or "document.pdf", sector_info, applied, report, SANI_RULES),
    }


def sanitisation_chat(query: str, workbench_context: dict) -> dict:
    ctx, ids = charmod.domain_context_for_question(query, SANI_RULES, step=sanmod.STEP)
    if not ctx:
        return {"answer": "I could not match this question to EFSA's practical arrangements on transparency and confidentiality. "
                          "In the sanitisation step I only answer from that decision — try naming the topic (personal data, "
                          "manufacturing process, quantitative composition, blackening, justification, 5% turnover, impurities) "
                          "or the article (e.g. Art. 10).",
                "sources": [], "guidance_requirements": [], "no_data": True}
    summary = workbench_context.get("sanitisation_summary")
    summary_txt = json.dumps(summary)[:3000] if isinstance(summary, (dict, list)) else "No document analysed yet."
    sector = str(workbench_context.get("sanitisation_sector") or "")[:2]
    user = (f"Entries of the practical arrangements:\n\n{ctx}\n\n---\n\nSector (Annex letter): {sector or 'not set'}\n"
            f"Proposal summary: {summary_txt}\n\n---\n\nQuestion: {query}")
    system = SANI_SYSTEM_PROMPT.format(citation=SANI_RULES["catalogue"]["guidance"]["citation"])
    try:
        answer = ai.llm_chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                             feature="assistant.sanitisation", temperature=0.1, max_tokens=1200)
    except ai.AIError as e:
        return {"answer": str(e), "sources": [], "guidance_requirements": ids, "no_ai": isinstance(e, ai.AINotConfigured)}
    return {"answer": answer, "sources": [], "guidance_requirements": ids}


# ---------------------------------------------------------------------------
# Intake — completeness check and personal-data screening (EFSA front desk)
# ---------------------------------------------------------------------------
COMPLETENESS_RULES = compmod.load_rules(SANI_RULES)

COMPLETENESS_SYSTEM_PROMPT = """You are the KEvidence intake assistant for EFSA front-desk staff checking the completeness of application dossiers.
You answer ONLY from the rule entries supplied below, each quoted verbatim from a bundled EFSA document:
{sources}

Rules:
1. Ground every statement in the supplied entries; cite the document, article or section and page, and the entry ID.
2. The feed-additive checklist entries come from the 2018 public-consultation draft of EFSA's administrative guidance, and the
   food-enzyme entries quote the 2021 public-consultation draft of the CEP scientific guidance (adopted: EFSA Journal 2021;19(10):6851;
   checklist: Appendix A to EN-6509). Say so when you rely on them and that wording must be checked against the current versions.
3. Keep the roles apart: KEvidence flags, the officer verifies, EFSA or the Commission decides on validity.
4. If the entries do not answer the question, say so. Never invent requirements, deadlines or articles.
5. When a check summary is supplied, relate the answer to it, but do not assume dossier content beyond it."""


async def _read_uploads(files: list[UploadFile]) -> list[tuple[str, bytes]]:
    out, total = [], 0
    if len(files) > compmod.MAX_FILES:
        raise HTTPException(413, f"At most {compmod.MAX_FILES} files per dossier.")
    for f in files:
        data = await f.read(compmod.MAX_TOTAL_BYTES + 1)
        total += len(data)
        if total > compmod.MAX_TOTAL_BYTES:
            raise HTTPException(413, f"The dossier exceeds {compmod.MAX_TOTAL_BYTES // (1024 * 1024)} MB.")
        out.append(((f.filename or "upload")[:300], data))
    return out


def _id_list(raw: str) -> list[str]:
    return [x.strip()[:80] for x in re.split(r"[\s,;]+", raw or "") if x.strip()][:200]


@app.get("/api/completeness/rules")
async def completeness_rules():
    """The sources the completeness check is grounded in, and their anchoring status."""
    return {"sources": compmod.rules_status(COMPLETENESS_RULES), "application_types": compmod.APPLICATION_TYPES}


@app.post("/api/completeness/check")
async def completeness_check(
    files: list[UploadFile] = File(...),
    domain: str = Form(""),
    application_type: str = Form("new"),
    applicant: str = Form(""),
    dossier_ref: str = Form(""),
    pre_application_ids: str = Form(""),
    notified_study_ids: str = Form(""),
    enzyme_source: str = Form("auto"),
):
    """Check a dossier (files and/or a ZIP of the dossier folders). Processed in memory; nothing is stored."""
    domain = domain or CHAR_REGISTRY["default_domain"]
    if domain not in DOMAIN_INFO:
        raise HTTPException(400, f"Unknown domain '{domain}'.")
    if application_type not in compmod.APPLICATION_TYPES:
        raise HTTPException(400, "Unknown application type.")
    uploads = await _read_uploads(files)
    try:
        result = await run_in_threadpool(
            compmod.check_dossier, uploads, COMPLETENESS_RULES, domain=domain, application_type=application_type,
            applicant=applicant[:300], dossier_ref=dossier_ref[:80], pre_application_ids=_id_list(pre_application_ids),
            notified_study_ids=_id_list(notified_study_ids), sector=_sani_sector("", domain),
            enzyme_source=enzyme_source if enzyme_source in ("auto", "microbial", "plant", "animal") else "auto")
    except compmod.CompletenessError as exc:
        raise HTTPException(400, str(exc))
    accounts.log("completeness.checked", {"domain": domain, "type": application_type, "files": len(result["files"]),
                                          "verdict": result["verdict"], **result["counts"]})
    return result


@app.post("/api/completeness/file")
async def completeness_file(files: list[UploadFile] = File(...), path: str = Form(...)):
    """One file of the uploaded dossier (e.g. to open it in Publication for sanitisation)."""
    uploads = await _read_uploads(files)
    try:
        name, data = compmod.extract_file(uploads, path[:500])
    except compmod.CompletenessError as exc:
        raise HTTPException(404, str(exc))
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:120] or "file"
    return Response(content=data, media_type="application/pdf" if data[:5] == b"%PDF-" else "application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{safe}"'})


def _char_file_rank(f) -> int:
    """Order in which dossier files feed the characterisation when the dossier has more files than it reads."""
    if f.role == "annex":
        return 1 if f.section in ("", "II") else 5
    return {"sect_II": 0, "scsum": 2, "pubsum": 3, "application_form": 4}.get(f.role, 9)


def _characterise_dossier_files(files: list, domain: str, meta: dict, substance: Optional[dict] = None) -> dict:
    """Characterisation of the dossier already read for intake, without a second upload."""
    bundle = CHAR_DOMAINS[domain]
    # A completeness/suitability checklist restates every requirement of the guidance: it is not evidence for any of them.
    readable = [f for f in files if f.pages and not f.error and f.size <= charmod.MAX_FILE_BYTES and f.role != "cclist"]
    readable.sort(key=lambda f: (_char_file_rank(f), f.path))
    chosen = readable[:charmod.MAX_FILES]
    docs = [charmod.extract_document(f.name[:300], f.data, f"D{i}", "dossier") for i, f in enumerate(chosen, 1)]
    for d, f in zip(docs, chosen):
        d.name = f.path[:300]
    notes = [f"{len(readable) - len(chosen)} dossier file(s) not read for characterisation (limit {charmod.MAX_FILES}); "
             "Section II and its annexes come first."] if len(readable) > len(chosen) else []
    result = charmod.analyse_dossier(docs, meta, bundle["primary"]["catalogue"], bundle["primary"]["pages"], notes,
                                     template_path=charmod.domain_template_path(bundle))
    result["domain"] = {"id": bundle["id"], "label": bundle["label"]}
    result["llm"] = {"requested": False, "used": False}
    # The intake profile found the product name in a labelled field the characterisation does not read: show where.
    if substance and substance.get("value") and meta.get("product_name") == substance["value"] and not result["detected"]["all"].get("product_name"):
        src = substance.get("source") or {}
        found = {"value": substance["value"], "citation": f"{src.get('file', '').rsplit('/', 1)[-1]} p.{src.get('page')}"}
        result["detected"]["all"]["product_name"] = found
        result["detected"]["inferred_and_used"]["product_name"] = found
    return result


@app.post("/api/dossier/intake")
async def dossier_intake(
    files: list[UploadFile] = File(...),
    domain: str = Form(""),
    notified_study_ids: str = Form(""),
    enzyme_source: str = Form("auto"),
    meta: str = Form("{}"),
    steps: str = Form("all"),
    overrides: str = Form("{}"),
):
    """Automatic entry path: read the dossier once, derive every form field it can answer (with file and page),
    then run the completeness check and, in a grounded domain, the characterisation with those fields.
    `domain` overrides the detected domain; `meta` (characterisation details the assessor entered) overrides the
    derived ones; `steps="characterisation"` re-runs only the characterisation. In memory; nothing stored; no AI."""
    if domain and domain not in DOMAIN_INFO:
        raise HTTPException(400, f"Unknown domain '{domain}'.")
    if steps not in ("all", "characterisation"):
        raise HTTPException(400, "steps must be 'all' or 'characterisation'.")
    user_meta = _char_meta(meta)
    try:
        raw_fixed = json.loads(overrides or "{}")
    except json.JSONDecodeError:
        raise HTTPException(400, "overrides must be JSON")
    fixed = {k: str(v)[:300] for k, v in (raw_fixed if isinstance(raw_fixed, dict) else {}).items()
             if k in ("applicant", "dossier_ref", "application_type", "substance", "pre_application_ids") and isinstance(v, str)}
    if fixed.get("application_type") and fixed["application_type"] not in compmod.APPLICATION_TYPES:
        raise HTTPException(400, "Unknown application type.")
    uploads = await _read_uploads(files)

    def run() -> dict:
        try:
            dfiles, notes = compmod.read_upload(uploads)
        except compmod.CompletenessError as exc:
            raise HTTPException(400, str(exc))
        profile = dossier_profile.derive(dfiles, CHAR_REGISTRY, domain)
        f = profile["fields"]
        # Details typed into a saved dossier win over what pattern matching found in its files.
        for key, value in fixed.items():
            if key in f and value:
                f[key] = {"value": value, "basis": "record", "source": None, "note": "From the saved dossier's details"}
        dom = f["domain"]["value"] or "other"
        app_type = f["application_type"]["value"] or "new"
        applicant = f["applicant"]["value"] or ""
        completeness = None if steps == "characterisation" else compmod.check_files(
            dfiles, notes, COMPLETENESS_RULES, domain=dom, application_type=app_type, applicant=applicant[:300],
            dossier_ref=(f["dossier_ref"]["value"] or "")[:80], pre_application_ids=f["pre_application_ids"]["value"][:200],
            notified_study_ids=_id_list(notified_study_ids), sector=_sani_sector("", dom),
            enzyme_source=enzyme_source if enzyme_source in ("auto", "microbial", "plant", "animal") else "auto")
        characterisation = None
        if dom in CHAR_DOMAINS:
            derived = {"routes": f["routes"]["value"], "product_name": (f["substance"]["value"] or "")[:200]}
            characterisation = _characterise_dossier_files(dfiles, dom, {**derived, **{k: v for k, v in user_meta.items() if v}}, f["substance"])
        return {"profile": profile, "domain": {"id": dom, "label": DOMAIN_INFO[dom]["label"], "grounded": dom in CHAR_DOMAINS},
                "completeness": completeness, "characterisation": characterisation}

    result = await run_in_threadpool(run)
    comp = result["completeness"] or {}
    accounts.log("dossier.intake", {"domain": result["domain"]["id"], "detected": bool(result["profile"]["fields"]["domain"]["value"]),
                                    "steps": steps, "files": len(comp.get("files", [])), "verdict": comp.get("verdict", ""),
                                    "characterised": result["characterisation"] is not None})
    return result


def completeness_chat(query: str, workbench_context: dict) -> dict:
    ctx, ids = charmod.domain_context_for_question(query, COMPLETENESS_RULES)
    if not ctx:
        return {"answer": "I could not match this question to the completeness rules loaded (EFSA feed administrative guidance and "
                          "checklist, study-notification arrangements, transparency arrangements). Try naming the topic: public "
                          "summary, confidential parts, study notification, pre-application ID, file size, searchable PDF, personal data.",
                "sources": [], "guidance_requirements": [], "no_data": True}
    summary = workbench_context.get("completeness_summary")
    summary_txt = json.dumps(summary)[:3000] if isinstance(summary, (dict, list)) else "No dossier checked yet."
    user = f"Rule entries:\n\n{ctx}\n\n---\n\nCheck summary: {summary_txt}\n\n---\n\nQuestion: {query}"
    system = COMPLETENESS_SYSTEM_PROMPT.format(sources="\n".join(f"- {s['catalogue']['guidance']['citation']}" for s in COMPLETENESS_RULES["sources"]))
    try:
        answer = ai.llm_chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                             feature="assistant.completeness", temperature=0.1, max_tokens=1200)
    except ai.AIError as e:
        return {"answer": str(e), "sources": [], "guidance_requirements": ids, "no_ai": isinstance(e, ai.AINotConfigured)}
    return {"answer": answer, "sources": [], "guidance_requirements": ids}


# ---------------------------------------------------------------------------
# Guidance as code (exploratory applicant module; NOT EFSA's guidance — see guidance_code.DISCLAIMER)
# ---------------------------------------------------------------------------
GUIDANCE_CODE_DIR = DATA_DIR / "guidance-code"
GUIDANCE_RELEASES = gcmod.load_releases(GUIDANCE_CODE_DIR)  # presence checked at start-up (BUNDLED_FILES)
GC_EXPORT_FORMATS = ("md", "docx", "json")


def _gc_release(release_id: str) -> dict:
    rel = GUIDANCE_RELEASES.get(release_id)
    if not rel:
        raise HTTPException(404, "Unknown release")
    return rel


def _gc_facts(rel: dict, raw) -> dict:
    try:
        return gcmod.clean_facts(rel, raw)
    except gcmod.FactsError as exc:
        raise HTTPException(400, str(exc))


@app.get("/api/guidance-code/releases")
async def gc_releases():
    return {"disclaimer": {"title": gcmod.DISCLAIMER_TITLE, "text": gcmod.DISCLAIMER},
            "releases": [gcmod.release_meta(r) for r in GUIDANCE_RELEASES.values()]}


@app.get("/api/guidance-code/releases/{release_id}")
async def gc_release(release_id: str):
    return gcmod.public_release(_gc_release(release_id))


@app.post("/api/guidance-code/releases/{release_id}/evaluate")
def gc_evaluate(release_id: str, body: dict):
    """Applicable requirement set for a product profile (and any known study results). Deterministic; no AI."""
    rel = _gc_release(release_id)
    facts = _gc_facts(rel, body.get("facts"))
    result = gcmod.evaluate(rel, facts)
    if body.get("dossier_id"):
        _gc_with_dossier(rel, result, facts, str(body["dossier_id"]), suggest=True)
    accounts.log("guidance_code.evaluated", {"release": release_id, "facts": len(facts), "dossier": bool(body.get("dossier_id")),
                                             **result["counts"]})
    return result


def _gc_with_dossier(rel: dict, result: dict, facts: dict, dossier_id: str, suggest: bool = False) -> None:
    uid = _uid()
    try:
        d = dosmod.get(uid, dossier_id)
        gcmod.attach_dossier(rel, result, d, dosmod.section_index(uid, dossier_id))
        if suggest:
            result["dossier"]["suggested_facts"] = gcmod.suggest_facts(rel, dosmod.text_corpus(uid, dossier_id), facts)
    except dosmod.NotFound:
        raise HTTPException(404, "No such dossier.")


@app.post("/api/guidance-code/releases/{release_id}/export")
def gc_export(release_id: str, body: dict):
    """The whole rendering (scope=full) or the requirement set for a profile (scope=profile), as Markdown, Word or
    JSON. Every format carries the disclaimer."""
    rel = _gc_release(release_id)
    fmt = str(body.get("format") or "md")
    scope = str(body.get("scope") or "full")
    if fmt not in GC_EXPORT_FORMATS or scope not in ("full", "profile"):
        raise HTTPException(400, f"format must be one of {', '.join(GC_EXPORT_FORMATS)} and scope full or profile")
    evaluation = gcmod.evaluate(rel, _gc_facts(rel, body.get("facts"))) if scope == "profile" else None
    if evaluation and body.get("dossier_id"):
        _gc_with_dossier(rel, evaluation, evaluation["facts"], str(body["dossier_id"]))
    base = f"{rel['release']['id']}_{'requirement_set' if evaluation else 'guidance'}_NOT_EFSA"
    accounts.log("guidance_code.exported", {"release": release_id, "format": fmt, "scope": scope})
    if fmt == "json":
        payload = evaluation if evaluation else gcmod.public_release(rel)
        return Response(content=json.dumps(payload, ensure_ascii=False, indent=2), media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{base}.json"'})
    markdown = gcmod.to_markdown(rel, evaluation)
    if fmt == "md":
        return Response(content=markdown, media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{base}.md"'})
    content = docx_export.markdown_to_docx(
        markdown, rel["release"]["title"],
        header_text="NOT EFSA GUIDANCE · personal exploratory rendering · no guarantee · the EFSA Journal text is the only valid version",
        subject="Exploratory guidance-as-code rendering, not produced or endorsed by EFSA")
    return Response(content=content, media_type=docx_export.DOCX_MEDIA_TYPE,
                    headers={"Content-Disposition": f'attachment; filename="{base}.docx"'})


# ---------------------------------------------------------------------------
# Dossiers: saved, IUCLID-style, editable; they feed every other module (see dossiers.py for the storage policy)
# ---------------------------------------------------------------------------
_bad_sections = {v for r in GUIDANCE_RELEASES.values() for v in r.get("data_sections", {}).values()} - set(dosmod.SECTIONS)
if _bad_sections:
    raise gcmod.ReleaseError(f"data_sections name unknown dossier sections: {sorted(_bad_sections)}")


def _uid() -> int:
    user = accounts.CURRENT_USER.get()
    if not user:
        raise HTTPException(401, "Sign in required.")
    return user["id"]


def _dos(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except dosmod.NotFound as exc:
        raise HTTPException(404, str(exc))
    except (dosmod.DossierError, compmod.CompletenessError) as exc:
        raise HTTPException(400, str(exc))


def _dos_meta(raw) -> dict:
    meta = raw if isinstance(raw, dict) else {}
    if meta.get("domain") and meta["domain"] not in DOMAIN_INFO:
        raise HTTPException(400, f"Unknown domain '{str(meta['domain'])[:40]}'.")
    if meta.get("application_type") and meta["application_type"] not in compmod.APPLICATION_TYPES:
        raise HTTPException(400, "Unknown application type.")
    return meta


def _download(name: str, content: bytes, media_type: str) -> Response:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:120].strip("._") or "download"
    # Stored files are the user's own uploads: always a download, never rendered by the browser on this origin.
    return Response(content=content, media_type=media_type,
                    headers={"Content-Disposition": f'attachment; filename="{safe}"', "Content-Security-Policy": "sandbox"})


@app.get("/api/dossiers")
def dossiers_list():
    return {"storage": dosmod.storage_info(), "sections": [dosmod.SECTIONS[n] for n, *_ in dosmod.TOC],
            "leaf_sections": dosmod.LEAF_SECTIONS, "record_kinds": dosmod.RECORD_KINDS, "statuses": dosmod.STATUSES,
            "application_types": compmod.APPLICATION_TYPES, "dossiers": dosmod.list_dossiers(_uid())}


@app.post("/api/dossiers")
async def dossiers_create(
    name: str = Form(""),
    classification: str = Form(""),
    acknowledged: str = Form(""),
    meta: str = Form("{}"),
    files: list[UploadFile] = File(default=[]),
):
    """Create a dossier, optionally from files, a ZIP or an IUCLID .i6z. Refused when the server's storage policy does
    not allow what the dossier declares it contains."""
    uid = _uid()
    try:
        meta_obj = _dos_meta(json.loads(meta or "{}"))
    except json.JSONDecodeError:
        raise HTTPException(400, "meta must be JSON")
    ack = acknowledged.strip().lower() in TRUE_VALUES
    d = _dos(dosmod.create, uid, name, classification, ack, meta_obj)
    added = {"files": [], "records": [], "notes": []}
    if files:
        uploads = await _read_uploads(files)
        try:
            added = await run_in_threadpool(_dos, dosmod.add_uploads, uid, d["id"], uploads)
        except HTTPException:
            dosmod.delete(uid, d["id"])
            raise
    accounts.log("dossier.created", {"dossier": d["id"], "classification": classification, "files": len(added["files"]),
                                     "records": len(added["records"])})
    return {"dossier": _dos(dosmod.get, uid, d["id"]), "added": added}


@app.get("/api/dossiers/{dossier_id}")
def dossiers_get(dossier_id: str):
    return _dos(dosmod.get, _uid(), dossier_id)


@app.patch("/api/dossiers/{dossier_id}")
def dossiers_update(dossier_id: str, body: dict):
    if "meta" in body:
        body["meta"] = _dos_meta(body["meta"])
    out = _dos(dosmod.update, _uid(), dossier_id, body)
    accounts.log("dossier.updated", {"dossier": dossier_id[:40], "keys": sorted(k for k in body if k != "acknowledged")[:8]})
    return out


@app.delete("/api/dossiers/{dossier_id}")
def dossiers_delete(dossier_id: str):
    _dos(dosmod.delete, _uid(), dossier_id)
    accounts.log("dossier.deleted", {"dossier": dossier_id[:40]})
    return {"deleted": True}


@app.post("/api/dossiers/{dossier_id}/files")
async def dossiers_add_files(dossier_id: str, files: list[UploadFile] = File(...)):
    uid = _uid()
    _dos(dosmod.get, uid, dossier_id)
    uploads = await _read_uploads(files)
    added = await run_in_threadpool(_dos, dosmod.add_uploads, uid, dossier_id, uploads)
    accounts.log("dossier.files_added", {"dossier": dossier_id[:40], "files": len(added["files"]), "records": len(added["records"])})
    return {"dossier": _dos(dosmod.get, uid, dossier_id), "added": added}


@app.get("/api/dossiers/{dossier_id}/files/{file_id}")
def dossiers_file(dossier_id: str, file_id: str):
    path, data = _dos(dosmod.file_content, _uid(), dossier_id, file_id)
    return _download(Path(path).name, data, "application/octet-stream")


@app.get("/api/dossiers/{dossier_id}/files/{file_id}/text")
def dossiers_file_text(dossier_id: str, file_id: str):
    return _dos(dosmod.file_pages, _uid(), dossier_id, file_id)


@app.delete("/api/dossiers/{dossier_id}/files/{file_id}")
def dossiers_file_delete(dossier_id: str, file_id: str):
    _dos(dosmod.delete_file, _uid(), dossier_id, file_id)
    return {"deleted": True}


@app.get("/api/dossiers/{dossier_id}/records/{record_id}")
def dossiers_record(dossier_id: str, record_id: str):
    return _dos(dosmod.get_record, _uid(), dossier_id, record_id)


@app.post("/api/dossiers/{dossier_id}/records")
def dossiers_record_create(dossier_id: str, body: dict):
    return _dos(dosmod.save_record, _uid(), dossier_id, None, body)


@app.put("/api/dossiers/{dossier_id}/records/{record_id}")
def dossiers_record_save(dossier_id: str, record_id: str, body: dict):
    return _dos(dosmod.save_record, _uid(), dossier_id, record_id, body)


@app.delete("/api/dossiers/{dossier_id}/records/{record_id}")
def dossiers_record_delete(dossier_id: str, record_id: str):
    _dos(dosmod.delete_record, _uid(), dossier_id, record_id)
    return {"deleted": True}


@app.get("/api/dossiers/{dossier_id}/export")
def dossiers_export(dossier_id: str, format: str = "i6z"):
    """i6z: IUCLID-style archive (not validated against the IUCLID format); json: records and file list;
    zip: the files plus edited records as Markdown — what the other modules read."""
    uid = _uid()
    if format == "i6z":
        name, data = _dos(dosmod.export_i6z, uid, dossier_id)
        out = _download(f"{name}.i6z", data, "application/zip")
    elif format == "json":
        name, data = _dos(dosmod.export_json, uid, dossier_id)
        out = _download(f"{name}.json", data, "application/json")
    elif format == "zip":
        name, data = _dos(dosmod.materialise_zip, uid, dossier_id)
        out = _download(f"{name}.zip", data, "application/zip")
    else:
        raise HTTPException(400, "format must be i6z, json or zip")
    accounts.log("dossier.exported", {"dossier": dossier_id[:40], "format": format})
    return out


@app.get("/api/qps")
async def qps_lookup_endpoint(q: str = "", domain: str = ""):
    """Taxa of the bundled QPS cycle dataset (PARTIAL, not the QPS list) that are named in q."""
    bundle = _char_domain(domain)
    qps = bundle["datasets"].get("qps")
    if not qps:
        raise HTTPException(404, "No QPS dataset for this domain")
    hits = charmod.qps_lookup(q[:500], qps)
    return {"query": q[:500], "partial": True, "note": charmod.QPS_PARTIAL_NOTE, "coverage": qps["coverage"], "matches": hits}


# Serve frontend
@app.get("/")
async def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


def _static_file(path: str) -> Optional[Path]:
    """Resolve a request path to a file inside STATIC_ROOT, or None.

    Rejects absolute paths, '..' traversal (including percent-encoded forms, which
    arrive here decoded), symlinks leading outside the directory and dotfiles."""
    try:
        candidate = (STATIC_ROOT / path.lstrip("/\\")).resolve()
    except (OSError, ValueError):
        return None
    if not candidate.is_relative_to(STATIC_ROOT) or not candidate.is_file():
        return None
    if any(part.startswith(".") for part in candidate.relative_to(STATIC_ROOT).parts):
        return None
    return candidate


@app.get("/{path:path}")
async def serve_static(path: str):
    if path.startswith("api/"):
        raise HTTPException(404, "Not found")
    file_path = _static_file(path)
    return FileResponse(str(file_path or STATIC_ROOT / "index.html"))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def check_report() -> str:
    """What `python server.py --check` prints: start-up has already passed every check when this runs."""
    rows = [("version", CODE_VERSION), ("code", str(CODE_DIR)), ("KEVIDENCE_HOME", str(KEVIDENCE_HOME)),
            ("state", str(accounts.state_dir())), ("production", "yes" if accounts.production() else "no"),
            ("APP_URL", accounts.app_url()), ("mail", accounts.mail_transport()),
            ("guidance releases", ", ".join(GUIDANCE_RELEASES) or "none"),
            ("port", os.getenv("PORT", "3457"))]
    return "\n".join(f"{k:<18} {v}" for k, v in rows) + "\nOK: configuration and bundled data are complete."


if __name__ == "__main__":
    if "--check" in sys.argv[1:]:
        # Import got here, so the configuration and the bundled files passed; problems would have stopped it.
        print(check_report())
        sys.exit(0)
    import uvicorn
    # No "server: uvicorn" banner. X-Forwarded-* is honoured only from the local reverse proxy (uvicorn default).
    # Loopback only: put a reverse proxy in front (README, Reverse proxy). PORT must match APP_URL in development.
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "3457")), server_header=False)

"""Dossiers: saved, editable application dossiers organised like IUCLID, feeding every other part of KEvidence.

A dossier belongs to one user. It holds:
- files: what was uploaded (PDF, DOCX, ...), kept encrypted, with their extracted text;
- records: IUCLID-style entries filed under a section of the IUCLID table of contents (1.1 Identification,
  7.6 Genetic toxicity, ...), each with editable text and fields and the files attached to it.

Uploads are filed automatically (test guideline numbers, keywords, the recommended EFSA file names) and can be moved.
An IUCLID .i6z archive can be imported, and a dossier exported as an IUCLID-style .i6z, as JSON or as a ZIP of its
files. The .i6z follows the IUCLID container layout (manifest.xml, one .i6d document per record, attachments) but has
NOT been validated against the IUCLID format schemas: record content uses a KEvidence namespace. See README.

Confidentiality. Storing a dossier keeps it on this server until deleted. Each dossier declares what it contains
(fictional demo, non-confidential, confidential). The server's KEVIDENCE_DOSSIER_STORAGE decides what may be stored:
  off            nothing is stored (the one-time upload paths still work);
  standard       demo and non-confidential dossiers only (default);
  confidential   also confidential dossiers. Set it only on infrastructure approved for confidential business
                 information and personal data (access control, backups, logs, hosting location, retention).
Files, extracted text and record text are encrypted at rest (AES-256-GCM, key derived from KEVIDENCE_SECRET_KEY). That
protects a copied database file, not data on a compromised or untrusted server.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import html
import io
import json
import os
import re
import secrets
import sqlite3
import threading
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from defusedxml import ElementTree as DET

import accounts
import ai
import completeness as compmod

# ---------------------------------------------------------------------------
# Policy and limits
# ---------------------------------------------------------------------------
CLASSES = {
    "demo": "Fictional or demo data",
    "non_confidential": "Non-confidential (public or sanitised)",
    "confidential": "Confidential (business information or personal data)",
}
POLICIES = ("off", "standard", "confidential")
MAX_DOSSIERS_PER_USER = int(os.getenv("KEVIDENCE_MAX_DOSSIERS", "50"))
MAX_DOSSIER_BYTES = compmod.MAX_TOTAL_BYTES
MAX_USER_BYTES = int(os.getenv("KEVIDENCE_MAX_DOSSIER_STORAGE_MB", "2000")) * 1024 * 1024
MAX_RECORD_TEXT = 500_000
MAX_RECORDS = 2000
PREFILL_CHARS = 60_000          # extracted text copied into a new record's text, to edit
STATUSES = ("draft", "in_review", "submitted", "archived")

CAVEAT = (
    "A saved dossier stays on this KEvidence server until you delete it. Put confidential business information or "
    "personal data here only if you are certain this server is approved for it: who runs it, where it is hosted, who "
    "can access it, how it is backed up and logged, and how long data is kept. When in doubt, use fictional or "
    "non-confidential material, or the one-time upload paths, which keep nothing."
)


class DossierError(ValueError):
    """A request the dossier store refuses, with a message safe to show."""


class NotFound(DossierError):
    pass


def policy() -> str:
    value = (os.getenv("KEVIDENCE_DOSSIER_STORAGE") or "standard").strip().lower()
    return value if value in POLICIES else "standard"


def allowed_classes() -> list[str]:
    p = policy()
    if p == "off":
        return []
    return list(CLASSES) if p == "confidential" else ["demo", "non_confidential"]


def storage_info() -> dict[str, Any]:
    p = policy()
    return {
        "policy": p,
        "allowed_classes": allowed_classes(),
        "classes": CLASSES,
        "caveat": CAVEAT,
        "encrypted_at_rest": True,
        "limits": {"dossiers": MAX_DOSSIERS_PER_USER, "dossier_mb": MAX_DOSSIER_BYTES // (1024 * 1024),
                   "user_mb": MAX_USER_BYTES // (1024 * 1024)},
        "note": {
            "off": "This server stores no dossiers. Use the one-time upload paths, which keep nothing.",
            "standard": "This server stores fictional and non-confidential dossiers only. Its administrator has not "
                        "declared it fit for confidential data.",
            "confidential": "The administrator of this server has declared it fit for confidential dossiers. That is "
                            "their statement, not a guarantee: check it with them before storing real applications.",
        }[p],
    }


# ---------------------------------------------------------------------------
# IUCLID-style table of contents
# ---------------------------------------------------------------------------
# (number, title, IUCLID document subtype used on export, standard IUCLID section?)
TOC: list[tuple[str, str, str, bool]] = [
    ("0", "Administrative documents (cover letter, application form, checklists, summaries)", "", False),
    ("1", "General information", "", True),
    ("1.1", "Identification", "FLEXIBLE_RECORD-Identification", True),
    ("1.2", "Composition", "FLEXIBLE_RECORD-Composition", True),
    ("1.3", "Identifiers", "FLEXIBLE_RECORD-Identifiers", True),
    ("1.4", "Analytical information (specifications, batch analyses)", "FLEXIBLE_RECORD-AnalyticalInformation", True),
    ("3", "Manufacture, use and exposure", "", True),
    ("3.1", "Technological process (production)", "FLEXIBLE_RECORD-TechnologicalProcess", True),
    ("3.5", "Uses, use levels and exposure", "FLEXIBLE_RECORD-UsesAndExposure", True),
    ("4", "Physical and chemical properties (incl. stability, particle size)", "ENDPOINT_STUDY_RECORD-PhysicoChemical", True),
    ("5", "Environmental fate and pathways", "ENDPOINT_STUDY_RECORD-EnvironmentalFate", True),
    ("6", "Ecotoxicological information", "ENDPOINT_STUDY_RECORD-Ecotoxicology", True),
    ("7", "Toxicological information", "", True),
    ("7.1", "Toxicokinetics, metabolism and distribution (ADME)", "ENDPOINT_STUDY_RECORD-BasicToxicokinetics", True),
    ("7.2", "Acute toxicity", "ENDPOINT_STUDY_RECORD-AcuteToxicityOral", True),
    ("7.3", "Irritation / corrosion", "ENDPOINT_STUDY_RECORD-SkinIrritationCorrosion", True),
    ("7.4", "Sensitisation", "ENDPOINT_STUDY_RECORD-SkinSensitisation", True),
    ("7.5", "Repeated dose toxicity", "ENDPOINT_STUDY_RECORD-RepeatedDoseToxicityOral", True),
    ("7.6", "Genetic toxicity", "ENDPOINT_STUDY_RECORD-GeneticToxicityVitro", True),
    ("7.7", "Carcinogenicity", "ENDPOINT_STUDY_RECORD-Carcinogenicity", True),
    ("7.8", "Toxicity to reproduction", "ENDPOINT_STUDY_RECORD-ToxicityReproduction", True),
    ("7.9", "Specific investigations (e.g. neurotoxicity, immunotoxicity)", "ENDPOINT_STUDY_RECORD-SpecificInvestigations", True),
    ("7.10", "Exposure-related observations in humans", "ENDPOINT_STUDY_RECORD-ExposureRelatedObservationsHumans", True),
    ("7.11", "Toxic effects on livestock and pets (target-species tolerance)", "ENDPOINT_STUDY_RECORD-ToxicEffectsLivestock", True),
    ("7.12", "Additional toxicological information", "ENDPOINT_STUDY_RECORD-AdditionalToxicologicalInformation", True),
    ("8", "Analytical methods", "ENDPOINT_STUDY_RECORD-AnalyticalMethods", True),
    ("9", "Residues in food and feedingstuffs", "ENDPOINT_STUDY_RECORD-ResiduesInFood", True),
    ("10", "Efficacy", "ENDPOINT_STUDY_RECORD-Efficacy", True),
    ("12", "Literature search", "FLEXIBLE_RECORD-LiteratureSearch", True),
    ("13", "Assessment reports", "FLEXIBLE_RECORD-AssessmentReport", True),
    ("F.1", "Nutritional information (food; KEvidence section)", "FLEXIBLE_RECORD-NutritionalInformation", False),
    ("F.2", "Allergenicity (food; KEvidence section)", "FLEXIBLE_RECORD-Allergenicity", False),
    ("F.3", "History of use (food; KEvidence section)", "FLEXIBLE_RECORD-HistoryOfUse", False),
    ("U", "Unassigned — choose a section", "", False),
]
SECTIONS = {n: {"number": n, "title": t, "subtype": st, "standard": std} for n, t, st, std in TOC}
LEAF_SECTIONS = [n for n, _, st, _ in TOC if st or n in ("0", "U")]
RECORD_KINDS = {"endpoint_study_record": "Endpoint study record", "endpoint_summary": "Endpoint summary",
                "flexible_record": "Flexible record", "attachment_only": "Administrative document"}

# Filing rules: OECD test guideline numbers first (strong), then keywords. Scored over the file name and first pages.
TG_SECTIONS = {
    "7.1": (417,), "7.2": (401, 420, 423, 425), "7.3": (404, 405, 431, 435, 437, 438, 439, 492),
    "7.4": (406, 429, 442), "7.5": (407, 408, 409, 410, 411, 412, 413, 422),
    "7.6": (471, 473, 474, 475, 476, 478, 483, 487, 488, 489, 490), "7.7": (451, 452, 453),
    "7.8": (414, 415, 416, 421, 443), "7.9": (424, 426),
}
_TG_RE = re.compile(r"\b(?:OECD\s*(?:TG|test\s+guideline|guideline)?\s*(?:no\.?\s*)?|TG\s*)(4\d\d)\b", re.I)
KEYWORDS: list[tuple[str, str]] = [
    ("7.1", r"toxicokinetic|\bADME\b|absorption,?\s+distribution|caco-?2|in\s+vitro\s+digestion|bioavailab"),
    ("7.2", r"acute\s+(oral\s+)?toxicity|\bLD50\b"),
    ("7.5", r"90-?\s*day|sub-?chronic|28-?\s*day|repeated[-\s]dose"),
    ("7.6", r"genotox|mutagen|micronucleus|\bAmes\b|reverse\s+mutation|chromosom\w*\s+aberration|comet\s+assay"),
    ("7.7", r"carcinogen"),
    ("7.8", r"reproducti\w+\s+toxicity|developmental\s+toxicity|prenatal|teratogen|one-generation|two-generation"),
    ("F.2", r"allergen|IgE|cross-?reactiv"),
    ("F.1", r"\bDIAAS\b|PDCAAS|amino\s+acid\s+(score|profile)|nutritional\s+(information|value|composition)|antinutri"),
    ("F.3", r"history\s+of\s+(safe\s+)?use|traditional\s+(food|use)"),
    ("1.4", r"specification|certificate\s+of\s+analysis|(?<![A-Za-z])CoA(?![a-z])|batch(-to-batch)?\s+analys|batch\s+results"),
    ("7.11", r"tolerance\s+(study|trial)|target[-\s](species|animal)\s+(safety|tolerance)"),
    ("1.2", r"composition|compositional\s+data|proximate\s+analysis"),
    ("1.1", r"\bidentity\b|identification|\bCAS\s+(No|number)|InChI|taxonom|whole[-\s]genome|\bstrain\b"),
    ("3.1", r"production\s+process|manufactur\w+\s+process|flow\s*-?chart|process\s+description"),
    ("3.5", r"proposed\s+uses?|use\s+levels?|intake\s+estimate|dietary\s+exposure|exposure\s+assessment|FoodEx"),
    ("4", r"stability|shelf[-\s]life|particle\s+size|solubility|physico-?chemical"),
    ("8", r"analytical\s+method|method\s+validation|limit\s+of\s+quantification|\bLOQ\b"),
    ("9", r"\bresidues?\b"),
    ("10", r"efficacy|palatability"),
    ("12", r"literature\s+search|systematic\s+review|search\s+strategy"),
    ("6", r"ecotox|aquatic\s+toxicity|daphnia"),
    ("5", r"biodegrad|environmental\s+fate|persistence"),
]
_KEYWORD_RES = [(s, re.compile(p, re.I)) for s, p in KEYWORDS]
ADMIN_ROLES = {"cover_letter", "application_form", "cclist", "contact", "pubsum", "scsum", "listdoc", "confinfo"}


def classify_section(name: str, pages: list[str], role: str = "") -> tuple[str, str]:
    """Best IUCLID-style section for a file and why. 'U' when nothing points anywhere."""
    if role in ADMIN_ROLES:
        return "0", f"recognised as {compmod.ROLE_LABELS.get(role, role)}"
    head = (name + "\n" + "\n".join(pages[:3]))[:40_000]
    scores: dict[str, float] = {}
    reasons: dict[str, str] = {}
    for m in _TG_RE.finditer(head):
        tg = int(m.group(1))
        for sec, tgs in TG_SECTIONS.items():
            if tg in tgs:
                scores[sec] = scores.get(sec, 0) + 5
                reasons.setdefault(sec, f"OECD TG {tg}")
    for sec, rx in _KEYWORD_RES:
        hits = sum(1 for _ in rx.finditer(head))
        if hits:
            scores[sec] = scores.get(sec, 0) + hits + (3 if rx.search(name) else 0)
            reasons.setdefault(sec, f"mentions “{rx.search(head).group(0).strip()[:40]}”")
    if not scores:
        return "U", "no section cue found"
    best = max(scores, key=lambda s: (scores[s], -LEAF_SECTIONS.index(s) if s in LEAF_SECTIONS else 0))
    return best, reasons[best]


def default_kind(section: str, role: str = "") -> str:
    if section == "0" or role in ADMIN_ROLES:
        return "attachment_only"
    sub = SECTIONS.get(section, {}).get("subtype", "")
    return "endpoint_study_record" if sub.startswith("ENDPOINT_STUDY_RECORD") else "flexible_record"


def detect_guideline(pages: list[str]) -> str:
    tgs = sorted({int(m.group(1)) for m in _TG_RE.finditer("\n".join(pages[:5])[:60_000])})
    return ", ".join(f"OECD TG {t}" for t in tgs[:6])


def detect_glp(pages: list[str]) -> str:
    head = "\n".join(pages[:5])[:60_000]
    if re.search(r"not\s+(conducted\s+)?(in\s+compliance\s+with|according\s+to)\s+(the\s+)?(principles\s+of\s+)?(GLP|good\s+laboratory)", head, re.I):
        return "no"
    if re.search(r"\bGLP\b|good\s+laboratory\s+practice", head, re.I):
        return "yes"
    return ""


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS dossiers (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    classification TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    meta_ct TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS dossiers_user ON dossiers (user_id, updated_at);
CREATE TABLE IF NOT EXISTS dossier_files (
    id TEXT PRIMARY KEY,
    dossier_id TEXT NOT NULL REFERENCES dossiers(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    info_ct TEXT NOT NULL,
    data_ct BLOB NOT NULL,
    pages_ct BLOB NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS dossier_files_dossier ON dossier_files (dossier_id);
CREATE TABLE IF NOT EXISTS dossier_records (
    id TEXT PRIMARY KEY,
    dossier_id TEXT NOT NULL REFERENCES dossiers(id) ON DELETE CASCADE,
    section TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    body_ct TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS dossier_records_dossier ON dossier_records (dossier_id, section, position);
"""
_lock = threading.Lock()
_KEY_SALT = b"kevidence.dossiers.v1"


def _db_path() -> Path:
    return accounts.state_dir() / "dossiers.db"


def _connect_raw() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path()), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA secure_delete = ON")  # deleted dossiers are overwritten in the file, not just unlinked
    return conn


@contextlib.contextmanager
def _connect():
    conn = _connect_raw()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with _lock, _connect() as conn:
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")  # takes effect on a new database file only
        conn.executescript(_SCHEMA)
    try:
        os.chmod(_db_path(), 0o600)
    except OSError:
        pass


def _key() -> bytes:
    return ai.derive_key(_KEY_SALT)


def _enc(data: bytes, aad: str) -> bytes:
    nonce = secrets.token_bytes(12)
    return nonce + AESGCM(_key()).encrypt(nonce, data, aad.encode())


def _dec(blob: bytes, aad: str) -> bytes:
    try:
        return AESGCM(_key()).decrypt(blob[:12], blob[12:], aad.encode())
    except Exception:
        raise DossierError("Stored dossier data could not be decrypted (was KEVIDENCE_SECRET_KEY changed?).") from None


def _enc_json(obj: Any, aad: str) -> str:
    return base64.b64encode(_enc(json.dumps(obj, ensure_ascii=False).encode(), aad)).decode()


def _dec_json(text: str, aad: str) -> Any:
    return json.loads(_dec(base64.b64decode(text), aad))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id() -> str:
    return str(uuid.uuid4())


def _clip(value: Any, n: int) -> str:
    return str(value if value is not None else "").replace("\x00", "").strip()[:n]


# Dossier metadata the rest of KEvidence reads (domain, application type, applicant, substance...).
META_FIELDS = {"domain": 60, "application_type": 20, "applicant": 300, "substance": 300, "dossier_ref": 80,
               "regulatory_programme": 200, "description": 4000, "notified_study_ids": 4000}


def _clean_meta(raw: Any, base: Optional[dict] = None) -> dict:
    meta = dict(base or {})
    if raw is None:
        return meta
    if not isinstance(raw, dict):
        raise DossierError("meta must be an object")
    for k, n in META_FIELDS.items():
        if k in raw:
            meta[k] = _clip(raw[k], n)
    return meta


def _owned(conn: sqlite3.Connection, user_id: int, dossier_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM dossiers WHERE id = ? AND user_id = ?", (str(dossier_id)[:40], user_id)).fetchone()
    if not row:
        raise NotFound("No such dossier.")
    return row


def _check_class(classification: str, acknowledged: bool) -> None:
    if policy() == "off":
        raise DossierError("This server stores no dossiers (KEVIDENCE_DOSSIER_STORAGE=off). Use the one-time upload "
                           "in Risk assessment › Start, which keeps nothing.")
    if classification not in CLASSES:
        raise DossierError("Say what the dossier contains: demo, non_confidential or confidential.")
    if classification not in allowed_classes():
        raise DossierError("This server is not declared fit for confidential dossiers, so it will not store one. "
                           "Use fictional or sanitised material, or the one-time upload paths, which keep nothing. "
                           "The administrator can enable it with KEVIDENCE_DOSSIER_STORAGE=confidential, only on "
                           "infrastructure approved for confidential business information and personal data.")
    if classification != "demo" and not acknowledged:
        raise DossierError("Confirm that you are allowed to store this material on this server.")


def _summary(row: sqlite3.Row, conn: sqlite3.Connection) -> dict:
    meta = _dec_json(row["meta_ct"], f"dossier:{row['id']}:meta")
    files = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(size), 0) b FROM dossier_files WHERE dossier_id = ?", (row["id"],)).fetchone()
    recs = conn.execute("SELECT COUNT(*) n FROM dossier_records WHERE dossier_id = ?", (row["id"],)).fetchone()
    return {"id": row["id"], "name": row["name"], "classification": row["classification"],
            "classification_label": CLASSES.get(row["classification"], row["classification"]), "status": row["status"],
            "created_at": row["created_at"], "updated_at": row["updated_at"], "meta": meta,
            "files": files["n"], "bytes": files["b"], "records": recs["n"]}


def list_dossiers(user_id: int) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM dossiers WHERE user_id = ? ORDER BY updated_at DESC", (user_id,)).fetchall()
        return [_summary(r, conn) for r in rows]


def create(user_id: int, name: str, classification: str, acknowledged: bool, meta: Any = None) -> dict:
    _check_class(classification, acknowledged)
    name = _clip(name, 200) or "Untitled dossier"
    with _lock, _connect() as conn:
        n = conn.execute("SELECT COUNT(*) FROM dossiers WHERE user_id = ?", (user_id,)).fetchone()[0]
        if n >= MAX_DOSSIERS_PER_USER:
            raise DossierError(f"At most {MAX_DOSSIERS_PER_USER} dossiers per user. Delete one first.")
        did, now = _new_id(), _now()
        conn.execute("INSERT INTO dossiers (id, user_id, name, classification, status, meta_ct, created_at, updated_at) "
                     "VALUES (?, ?, ?, ?, 'draft', ?, ?, ?)",
                     (did, user_id, name, classification, _enc_json(_clean_meta(meta), f"dossier:{did}:meta"), now, now))
        return _summary(_owned(conn, user_id, did), conn)


def update(user_id: int, dossier_id: str, body: dict) -> dict:
    with _lock, _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        name = status = classification = meta_ct = None  # None keeps the stored value
        if "name" in body:
            name = _clip(body["name"], 200) or "Untitled dossier"
        if "status" in body:
            if body["status"] not in STATUSES:
                raise DossierError(f"status must be one of {', '.join(STATUSES)}")
            status = body["status"]
        if "classification" in body and body["classification"] != row["classification"]:
            _check_class(body["classification"], bool(body.get("acknowledged")))
            classification = body["classification"]
        if "meta" in body:
            meta = _clean_meta(body["meta"], _dec_json(row["meta_ct"], f"dossier:{row['id']}:meta"))
            meta_ct = _enc_json(meta, f"dossier:{row['id']}:meta")
        conn.execute(
            "UPDATE dossiers SET name = COALESCE(?, name), status = COALESCE(?, status), "
            "classification = COALESCE(?, classification), meta_ct = COALESCE(?, meta_ct), updated_at = ? WHERE id = ?",
            (name, status, classification, meta_ct, _now(), row["id"]))
        return _summary(_owned(conn, user_id, dossier_id), conn)


def delete(user_id: int, dossier_id: str) -> None:
    with _lock, _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        conn.execute("DELETE FROM dossiers WHERE id = ?", (row["id"],))
    with _connect() as conn:  # give the freed pages back, so deleted content does not linger in the file
        conn.execute("PRAGMA incremental_vacuum")


def _record_out(row: sqlite3.Row, dossier_id: str, full: bool = True) -> dict:
    body = _dec_json(row["body_ct"], f"dossier:{dossier_id}:record:{row['id']}")
    out = {"id": row["id"], "section": row["section"], "position": row["position"], "created_at": row["created_at"],
           "updated_at": row["updated_at"], **{k: body.get(k) for k in ("name", "kind", "attachments", "edited", "origin",
                                                                          "fields", "source")}}
    if full:
        out["text"] = body.get("text", "")
    else:
        out["text_chars"] = len(body.get("text", ""))
    return out


def get(user_id: int, dossier_id: str) -> dict:
    """Dossier with its tree of records (text omitted) and its files (no content)."""
    with _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        out = _summary(row, conn)
        files = conn.execute("SELECT id, path, size, sha256, info_ct, created_at FROM dossier_files WHERE dossier_id = ? ORDER BY path",
                             (row["id"],)).fetchall()
        out["file_list"] = [{"id": f["id"], "path": f["path"], "size": f["size"], "sha256": f["sha256"], "created_at": f["created_at"],
                             **_dec_json(f["info_ct"], f"dossier:{row['id']}:file:{f['id']}:info")} for f in files]
        recs = conn.execute("SELECT * FROM dossier_records WHERE dossier_id = ? ORDER BY section, position, created_at",
                            (row["id"],)).fetchall()
        out["record_list"] = [_record_out(r, row["id"], full=False) for r in recs]
        out["toc"] = [{**SECTIONS[n], "records": sum(1 for r in out["record_list"] if r["section"] == n)} for n, *_ in TOC]
        return out


def get_record(user_id: int, dossier_id: str, record_id: str) -> dict:
    with _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        rec = conn.execute("SELECT * FROM dossier_records WHERE id = ? AND dossier_id = ?", (str(record_id)[:40], row["id"])).fetchone()
        if not rec:
            raise NotFound("No such record.")
        return _record_out(rec, row["id"])


RECORD_FIELDS = {"guideline": 300, "glp": 10, "reference": 1000, "study_period": 200, "conclusions": 20_000,
                 "confidentiality_claim": 10, "confidentiality_justification": 4000}


def _clean_fields(raw: Any, base: Optional[dict] = None) -> dict:
    fields = dict(base or {})
    if raw is None:
        return fields
    if not isinstance(raw, dict):
        raise DossierError("fields must be an object")
    for k, n in RECORD_FIELDS.items():
        if k in raw:
            fields[k] = _clip(raw[k], n)
    return fields


def _put_record(conn, dossier_id: str, rid: str, section: str, position: int, body: dict, created: Optional[str] = None) -> None:
    now = _now()
    conn.execute("INSERT OR REPLACE INTO dossier_records (id, dossier_id, section, position, body_ct, created_at, updated_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (rid, dossier_id, section, position, _enc_json(body, f"dossier:{dossier_id}:record:{rid}"), created or now, now))


def save_record(user_id: int, dossier_id: str, record_id: Optional[str], data: dict) -> dict:
    """Create (record_id None) or update a record: name, section, kind, text, fields, attachments."""
    section = data.get("section")
    if section is not None and section not in LEAF_SECTIONS:
        raise DossierError("Unknown section.")
    text = data.get("text")
    if text is not None and (not isinstance(text, str) or len(text) > MAX_RECORD_TEXT):
        raise DossierError(f"Record text must be a string of at most {MAX_RECORD_TEXT} characters.")
    if data.get("kind") is not None and data["kind"] not in RECORD_KINDS:
        raise DossierError("Unknown record kind.")
    with _lock, _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        file_ids = {r["id"] for r in conn.execute("SELECT id FROM dossier_files WHERE dossier_id = ?", (row["id"],))}
        if record_id:
            rec = conn.execute("SELECT * FROM dossier_records WHERE id = ? AND dossier_id = ?", (str(record_id)[:40], row["id"])).fetchone()
            if not rec:
                raise NotFound("No such record.")
            body = _dec_json(rec["body_ct"], f"dossier:{row['id']}:record:{rec['id']}")
            rid, created, pos, sec = rec["id"], rec["created_at"], rec["position"], rec["section"]
        else:
            if conn.execute("SELECT COUNT(*) FROM dossier_records WHERE dossier_id = ?", (row["id"],)).fetchone()[0] >= MAX_RECORDS:
                raise DossierError(f"At most {MAX_RECORDS} records per dossier.")
            sec = section or "U"
            body = {"name": "New record", "kind": default_kind(sec), "text": "", "fields": {}, "attachments": [],
                    "edited": True, "origin": "authored", "source": None}
            rid, created, pos = _new_id(), None, 0
        if "name" in data:
            body["name"] = _clip(data["name"], 300) or "Untitled record"
        if data.get("kind"):
            body["kind"] = data["kind"]
        if text is not None and text != body.get("text"):
            body["text"] = text.replace("\x00", "")
            body["edited"] = True
        if "fields" in data:
            body["fields"] = _clean_fields(data["fields"], body.get("fields"))
        if "attachments" in data:
            att = data["attachments"]
            if not isinstance(att, list) or not set(att) <= file_ids:
                raise DossierError("Attachments must be files of this dossier.")
            body["attachments"] = list(dict.fromkeys(att))
        _put_record(conn, row["id"], rid, section or sec, pos, body, created)
        conn.execute("UPDATE dossiers SET updated_at = ? WHERE id = ?", (_now(), row["id"]))
        return _record_out(conn.execute("SELECT * FROM dossier_records WHERE id = ?", (rid,)).fetchone(), row["id"])


def delete_record(user_id: int, dossier_id: str, record_id: str) -> None:
    with _lock, _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        n = conn.execute("DELETE FROM dossier_records WHERE id = ? AND dossier_id = ?", (str(record_id)[:40], row["id"])).rowcount
        if not n:
            raise NotFound("No such record.")
        conn.execute("UPDATE dossiers SET updated_at = ? WHERE id = ?", (_now(), row["id"]))


def delete_file(user_id: int, dossier_id: str, file_id: str) -> None:
    """Remove a file and detach it from every record (records keep their text)."""
    with _lock, _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        n = conn.execute("DELETE FROM dossier_files WHERE id = ? AND dossier_id = ?", (str(file_id)[:40], row["id"])).rowcount
        if not n:
            raise NotFound("No such file.")
        for rec in conn.execute("SELECT * FROM dossier_records WHERE dossier_id = ?", (row["id"],)).fetchall():
            body = _dec_json(rec["body_ct"], f"dossier:{row['id']}:record:{rec['id']}")
            if file_id in (body.get("attachments") or []):
                body["attachments"] = [a for a in body["attachments"] if a != file_id]
                _put_record(conn, row["id"], rec["id"], rec["section"], rec["position"], body, rec["created_at"])
        conn.execute("UPDATE dossiers SET updated_at = ? WHERE id = ?", (_now(), row["id"]))


def file_content(user_id: int, dossier_id: str, file_id: str) -> tuple[str, bytes]:
    with _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        f = conn.execute("SELECT * FROM dossier_files WHERE id = ? AND dossier_id = ?", (str(file_id)[:40], row["id"])).fetchone()
        if not f:
            raise NotFound("No such file.")
        return f["path"], _dec(f["data_ct"], f"dossier:{row['id']}:file:{f['id']}:data")


def file_pages(user_id: int, dossier_id: str, file_id: str) -> dict:
    with _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        f = conn.execute("SELECT * FROM dossier_files WHERE id = ? AND dossier_id = ?", (str(file_id)[:40], row["id"])).fetchone()
        if not f:
            raise NotFound("No such file.")
        pages = json.loads(_dec(f["pages_ct"], f"dossier:{row['id']}:file:{f['id']}:pages"))
        return {"id": f["id"], "path": f["path"], "pages": pages}


# ---------------------------------------------------------------------------
# Adding files (uploads, ZIPs, IUCLID .i6z)
# ---------------------------------------------------------------------------
def _is_i6z(name: str, data: bytes) -> bool:
    if not data.startswith(b"PK\x03\x04"):
        return False
    if name.lower().endswith(".i6z"):
        return True
    try:
        return "manifest.xml" in zipfile.ZipFile(io.BytesIO(data)).namelist() and name.lower().endswith(".zip") is False
    except zipfile.BadZipFile:
        return False


def add_uploads(user_id: int, dossier_id: str, uploads: list[tuple[str, bytes]], classify: bool = True) -> dict:
    """Store files, extract their text, and file one record per file under its best section. .i6z archives are
    imported as IUCLID records with their attachments. Returns what was added."""
    i6z = [(n, d) for n, d in uploads if _is_i6z(n, d)]
    plain = [(n, d) for n, d in uploads if not _is_i6z(n, d)]
    files, notes = compmod.read_upload(plain) if plain else ([], [])
    imported: list[dict] = []
    for name, data in i6z:
        imported.append(parse_i6z(name, data))
    incoming = sum(f.size for f in files) + sum(len(a["data"]) for imp in imported for a in imp["attachments"])
    with _lock, _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        used_d = conn.execute("SELECT COALESCE(SUM(size), 0) FROM dossier_files WHERE dossier_id = ?", (row["id"],)).fetchone()[0]
        used_u = conn.execute("SELECT COALESCE(SUM(f.size), 0) FROM dossier_files f JOIN dossiers d ON d.id = f.dossier_id "
                              "WHERE d.user_id = ?", (user_id,)).fetchone()[0]
        if used_d + incoming > MAX_DOSSIER_BYTES:
            raise DossierError(f"A dossier holds at most {MAX_DOSSIER_BYTES // (1024 * 1024)} MB of files.")
        if used_u + incoming > MAX_USER_BYTES:
            raise DossierError(f"Your dossiers hold at most {MAX_USER_BYTES // (1024 * 1024)} MB in total. Delete some first.")
        n_rec = conn.execute("SELECT COUNT(*) FROM dossier_records WHERE dossier_id = ?", (row["id"],)).fetchone()[0]
        n_new = len(files) + sum(len(imp["records"]) for imp in imported)
        if n_rec + n_new > MAX_RECORDS:
            raise DossierError(f"At most {MAX_RECORDS} records per dossier.")
        added_files, added_records = [], []

        def store_file(path: str, data: bytes, pages: list[str], info: dict) -> str:
            fid, now = _new_id(), _now()
            conn.execute("INSERT INTO dossier_files (id, dossier_id, path, size, sha256, info_ct, data_ct, pages_ct, created_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (fid, row["id"], path, len(data), hashlib.sha256(data).hexdigest(),
                          _enc_json(info, f"dossier:{row['id']}:file:{fid}:info"),
                          _enc(data, f"dossier:{row['id']}:file:{fid}:data"),
                          _enc(json.dumps(pages, ensure_ascii=False).encode(), f"dossier:{row['id']}:file:{fid}:pages"), now))
            added_files.append({"id": fid, "path": path, **info})
            return fid

        for f in files:
            section, why = classify_section(f.name, f.pages, f.role) if classify else ("U", "")
            info = {"role": f.role, "role_label": compmod.ROLE_LABELS.get(f.role, ""), "part": f.part, "pages": len(f.pages),
                    "unsearchable_pages": len(f.unsearchable_pages), "error": f.error, "restricted": f.restricted,
                    "section": section, "section_reason": why}
            fid = store_file(f.path, f.data, f.pages, info)
            text = "\n\n".join(f"[page {i}]\n{p.strip()}" for i, p in enumerate(f.pages, 1) if p.strip())[:PREFILL_CHARS]
            kind = default_kind(section, f.role)
            body = {"name": PurePosixPath(f.path).stem.replace("_", " ")[:300] or f.path, "kind": kind,
                    "text": "" if kind == "attachment_only" else text, "attachments": [fid], "edited": False,
                    "origin": "upload", "source": {"file": f.path, "section_reason": why},
                    "fields": {"guideline": detect_guideline(f.pages), "glp": detect_glp(f.pages)} if kind == "endpoint_study_record" else {}}
            rid = _new_id()
            _put_record(conn, row["id"], rid, section, 0, body)
            added_records.append({"id": rid, "section": section, "name": body["name"]})
        for imp in imported:
            ids = {}
            for a in imp["attachments"]:
                pages = _pages_of(a["name"], a["data"])
                ids[a["key"]] = store_file(f"{imp['name']}/{a['name']}", a["data"], pages,
                                           {"role": "other", "role_label": "", "part": "unknown", "pages": len(pages),
                                            "unsearchable_pages": 0, "error": "", "restricted": "", "section": "",
                                            "section_reason": "IUCLID attachment"})
            for r in imp["records"]:
                body = {"name": r["name"], "kind": r["kind"], "text": r["text"][:MAX_RECORD_TEXT],
                        "attachments": [ids[k] for k in r["attachments"] if k in ids], "edited": True, "origin": "i6z",
                        "source": {"file": imp["name"], "iuclid_type": r["type"]}, "fields": _clean_fields(r.get("fields"))}
                rid = _new_id()
                _put_record(conn, row["id"], rid, r["section"], 0, body)
                added_records.append({"id": rid, "section": r["section"], "name": r["name"]})
            if imp.get("meta"):
                cur = _dec_json(row["meta_ct"], f"dossier:{row['id']}:meta")
                merged = _clean_meta({k: v for k, v in imp["meta"].items() if not cur.get(k)}, cur)
                conn.execute("UPDATE dossiers SET meta_ct = ? WHERE id = ?", (_enc_json(merged, f"dossier:{row['id']}:meta"), row["id"]))
        conn.execute("UPDATE dossiers SET updated_at = ? WHERE id = ?", (_now(), row["id"]))
        return {"files": added_files, "records": added_records, "notes": notes + [n for imp in imported for n in imp["notes"]]}


def _pages_of(name: str, data: bytes) -> list[str]:
    f = compmod.DossierFile(path=name, data=data, ext=PurePosixPath(name).suffix.lower(), size=len(data))
    compmod._read_text(f)
    return f.pages


# ---------------------------------------------------------------------------
# What the rest of KEvidence reads
# ---------------------------------------------------------------------------
def _all_records(conn, dossier_id: str) -> list[dict]:
    rows = conn.execute("SELECT * FROM dossier_records WHERE dossier_id = ? ORDER BY section, position, created_at", (dossier_id,)).fetchall()
    return [_record_out(r, dossier_id) for r in rows]


def _record_markdown(rec: dict, file_paths: dict[str, str]) -> str:
    sec = SECTIONS.get(rec["section"], {"title": ""})
    lines = [f"# {rec['section']} {sec['title']} — {rec['name']}", "",
             f"Record type: {RECORD_KINDS.get(rec.get('kind') or '', rec.get('kind') or '')}"]
    for k, v in (rec.get("fields") or {}).items():
        if v:
            lines.append(f"{k.replace('_', ' ').capitalize()}: {v}")
    att = [file_paths[a] for a in rec.get("attachments") or [] if a in file_paths]
    if att:
        lines.append("Attachments: " + "; ".join(att))
    lines += ["", rec.get("text") or ""]
    return "\n".join(lines).strip() + "\n"


def materialise_zip(user_id: int, dossier_id: str) -> tuple[str, bytes]:
    """The dossier as the other modules read it: every file under its original path, plus one Markdown file per
    record whose text was written or edited here (records that only hold an upload's extracted text are not
    duplicated). The completeness check, characterisation and publication steps take this ZIP like any upload."""
    with _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        buf = io.BytesIO()
        file_paths = {}
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in conn.execute("SELECT * FROM dossier_files WHERE dossier_id = ? ORDER BY path", (row["id"],)):
                file_paths[f["id"]] = f["path"]
                zf.writestr(f["path"], _dec(f["data_ct"], f"dossier:{row['id']}:file:{f['id']}:data"))
            used = set(file_paths.values())
            for rec in _all_records(conn, row["id"]):
                if not (rec.get("edited") or not rec.get("attachments")) or not (rec.get("text") or "").strip():
                    continue
                stem = re.sub(r"[^A-Za-z0-9._ -]+", "_", f"{rec['section']} {rec['name']}")[:100].strip(" ._") or "record"
                path = f"KEvidence_records/{stem}.md"
                i = 2
                while path in used:
                    path = f"KEvidence_records/{stem} ({i}).md"
                    i += 1
                used.add(path)
                zf.writestr(path, _record_markdown(rec, file_paths))
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", row["name"])[:60].strip("._") or "dossier"
        return safe, buf.getvalue()


def text_corpus(user_id: int, dossier_id: str, max_chars: int = 2_000_000) -> list[dict]:
    """Text of the dossier with where it comes from: record texts (authoritative, edited) then file pages."""
    out, total = [], 0
    with _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        for rec in _all_records(conn, row["id"]):
            t = rec.get("text") or ""
            if t.strip():
                out.append({"source": f"record {rec['section']} {rec['name']}", "page": None, "text": t[:200_000]})
                total += len(t)
        for f in conn.execute("SELECT id, path, pages_ct FROM dossier_files WHERE dossier_id = ?", (row["id"],)):
            if total >= max_chars:
                break
            pages = json.loads(_dec(f["pages_ct"], f"dossier:{row['id']}:file:{f['id']}:pages"))
            for i, p in enumerate(pages, 1):
                out.append({"source": f["path"], "page": i, "text": p})
                total += len(p)
                if total >= max_chars:
                    break
    return out


def section_index(user_id: int, dossier_id: str) -> dict[str, list[dict]]:
    """Records by section: what the applicant module checks requirements against."""
    d = get(user_id, dossier_id)
    out: dict[str, list[dict]] = {}
    for r in d["record_list"]:
        has_content = bool(r.get("text_chars")) or bool(r.get("attachments"))
        out.setdefault(r["section"], []).append({"id": r["id"], "name": r["name"], "has_content": has_content})
    return out


# ---------------------------------------------------------------------------
# IUCLID-style .i6z export and import
# ---------------------------------------------------------------------------
NS_MANIFEST = "http://iuclid6.echa.europa.eu/namespaces/manifest/v1"
NS_CONTAINER = "http://iuclid6.echa.europa.eu/namespaces/platform-container/v1"
NS_META = "http://iuclid6.echa.europa.eu/namespaces/platform-metadata/v1"
NS_KEV = "https://github.com/devalier/KEvidence/ns/iuclid-style-record/v1"
I6Z_NOTE = ("IUCLID-style export by KEvidence. The archive follows the IUCLID container layout (manifest.xml, one .i6d "
            "document per record, attachments), but record content uses a KEvidence namespace and has not been validated "
            "against the IUCLID format schemas. IUCLID may not import it as-is.")


def _x(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def export_i6z(user_id: int, dossier_id: str) -> tuple[str, bytes]:
    with _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        meta = _dec_json(row["meta_ct"], f"dossier:{row['id']}:meta")
        recs = _all_records(conn, row["id"])
        files = {f["id"]: f for f in conn.execute("SELECT * FROM dossier_files WHERE dossier_id = ?", (row["id"],)).fetchall()}
        now = _now()
        entity_uuid = row["id"]
        buf = io.BytesIO()
        contained = []
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            entity_doc = f"""<?xml version="1.0" encoding="UTF-8"?>
<i6c:Document xmlns:i6c="{NS_CONTAINER}" xmlns:i6m="{NS_META}">
  <i6c:PlatformMetadata>
    <i6m:documentKey>{entity_uuid}/0</i6m:documentKey>
    <i6m:documentType>SUBSTANCE</i6m:documentType>
    <i6m:name>{_x(meta.get('substance') or row['name'])}</i6m:name>
    <i6m:creationDate>{row['created_at']}</i6m:creationDate>
    <i6m:lastModificationDate>{row['updated_at']}</i6m:lastModificationDate>
  </i6c:PlatformMetadata>
  <i6c:Content>
    <kev:Dossier xmlns:kev="{NS_KEV}">
      <kev:Name>{_x(row['name'])}</kev:Name>
      <kev:Classification>{_x(row['classification'])}</kev:Classification>
      {''.join(f'<kev:Meta key="{_x(k)}">{_x(v)}</kev:Meta>' for k, v in meta.items() if v)}
    </kev:Dossier>
  </i6c:Content>
  <i6c:Attachments/>
  <i6c:ModificationHistory/>
</i6c:Document>
"""
            zf.writestr(f"{entity_uuid}.i6d", entity_doc)
            contained.append((entity_uuid, "SUBSTANCE", meta.get("substance") or row["name"], row["created_at"], row["updated_at"], None))
            att_written: dict[str, str] = {}
            for rec in recs:
                sec = SECTIONS.get(rec["section"], SECTIONS["U"])
                subtype = sec["subtype"] or "FLEXIBLE_RECORD-Unassigned"
                if rec.get("kind") == "endpoint_summary":
                    subtype = subtype.replace("ENDPOINT_STUDY_RECORD", "ENDPOINT_SUMMARY")
                doc_type, _, sub = subtype.partition("-")
                atts = []
                for fid in rec.get("attachments") or []:
                    f = files.get(fid)
                    if not f:
                        continue
                    if fid not in att_written:
                        att_written[fid] = f"attachments/{fid}/{PurePosixPath(f['path']).name}"
                        zf.writestr(att_written[fid], _dec(f["data_ct"], f"dossier:{row['id']}:file:{fid}:data"))
                    atts.append(f'<i6c:Attachment key="{fid}" filename="{_x(PurePosixPath(f["path"]).name)}" '
                                f'path="{_x(att_written[fid])}" sha256="{f["sha256"]}"/>')
                fields = "".join(f'<kev:Field name="{_x(k)}">{_x(v)}</kev:Field>' for k, v in (rec.get("fields") or {}).items() if v)
                doc = f"""<?xml version="1.0" encoding="UTF-8"?>
<i6c:Document xmlns:i6c="{NS_CONTAINER}" xmlns:i6m="{NS_META}">
  <i6c:PlatformMetadata>
    <i6m:documentKey>{rec['id']}/0</i6m:documentKey>
    <i6m:documentType>{_x(doc_type)}</i6m:documentType>
    <i6m:documentSubType>{_x(sub)}</i6m:documentSubType>
    <i6m:name>{_x(rec['name'])}</i6m:name>
    <i6m:parentDocumentKey>{entity_uuid}/0</i6m:parentDocumentKey>
    <i6m:creationDate>{rec['created_at']}</i6m:creationDate>
    <i6m:lastModificationDate>{rec['updated_at']}</i6m:lastModificationDate>
  </i6c:PlatformMetadata>
  <i6c:Content>
    <kev:Record xmlns:kev="{NS_KEV}" section="{_x(rec['section'])}" kind="{_x(rec.get('kind') or '')}">
      <kev:SectionTitle>{_x(sec['title'])}</kev:SectionTitle>
      {fields}
      <kev:Text>{_x(rec.get('text') or '')}</kev:Text>
    </kev:Record>
  </i6c:Content>
  <i6c:Attachments>{''.join(atts)}</i6c:Attachments>
  <i6c:ModificationHistory/>
</i6c:Document>
"""
                zf.writestr(f"{rec['id']}.i6d", doc)
                contained.append((rec["id"], doc_type, rec["name"], rec["created_at"], rec["updated_at"], entity_uuid))
            docs = "".join(
                f'<document id="{uid}"><type>{_x(t)}</type><name xlink:type="simple" xlink:href="{uid}.i6d">{_x(n)}</name>'
                f'<first-modification-date>{c}</first-modification-date><last-modification-date>{u}</last-modification-date>'
                + (f'<links><link><ref-uuid>{parent}/0</ref-uuid><ref-type>PARENT</ref-type></link></links>' if parent else "")
                + "</document>" for uid, t, n, c, u, parent in contained)
            manifest = f"""<?xml version="1.0" encoding="UTF-8"?>
<manifest xmlns="{NS_MANIFEST}" xmlns:xlink="http://www.w3.org/1999/xlink">
  <general-information>
    <title>{_x(row['name'])}</title>
    <created>{now}</created>
    <author>KEvidence</author>
    <application>KEvidence (IUCLID-style export, not validated against the IUCLID format)</application>
    <archive-type>RAW_DATA</archive-type>
  </general-information>
  <comment>{_x(I6Z_NOTE)}</comment>
  <base-document-uuid>{entity_uuid}/0</base-document-uuid>
  <contained-documents>{docs}</contained-documents>
</manifest>
"""
            zf.writestr("manifest.xml", manifest)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", row["name"])[:60].strip("._") or "dossier"
        return safe, buf.getvalue()


# IUCLID document subtypes (by keyword) to sections, for archives made by IUCLID itself.
SUBTYPE_SECTION = [
    (r"Toxicokinetic|Dermal(Absorption)?|BasicToxicokinetics", "7.1"), (r"AcuteToxicity", "7.2"),
    (r"Irritation|Corrosion|EyeIrritation", "7.3"), (r"Sensitisation", "7.4"), (r"RepeatedDose", "7.5"),
    (r"GeneticToxicity|Genotox", "7.6"), (r"Carcinogenicity", "7.7"),
    (r"Reproduct|Developmental", "7.8"), (r"Neurotox|Immunotox|SpecificInvestigation", "7.9"),
    (r"ExposureRelatedObservationsHumans|HumanExposure", "7.10"), (r"Livestock|TargetSpecies|Tolerance", "7.11"), (r"AdditionalToxicologicalInformation", "7.12"),
    (r"Composition", "1.2"), (r"Identifiers", "1.3"), (r"AnalyticalInformation|Specification|Batch", "1.4"),
    (r"Identification|ReferenceSubstance", "1.1"), (r"TechnologicalProcess|Manufactur", "3.1"),
    (r"Use|Exposure|LifeCycle", "3.5"), (r"Residue", "9"), (r"Efficacy", "10"), (r"AnalyticalMethod", "8"),
    (r"Literature", "12"), (r"Nutrition", "F.1"), (r"Allergen", "F.2"), (r"HistoryOfUse", "F.3"),
    (r"Ecotox|Aquatic|Terrestrial|Sediment|Toxicity(To|Fish|Birds)", "6"), (r"Biodegrad|Fate|Hydrolysis|Adsorption|Phototransformation", "5"),
    (r"Melting|Boiling|Density|Particle|Vapour|Partition|WaterSolubility|Stability|Granulometry|PhysicoChemical", "4"),
    (r"AssessmentReport", "13"),
]
_SUBTYPE_RES = [(re.compile(p, re.I), s) for p, s in SUBTYPE_SECTION]
MAX_I6Z_DOCS = 3000


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _leaf_text(el) -> list[tuple[str, str]]:
    """(path, text) of the non-empty leaves of a content element."""
    out = []

    def walk(e, path):
        children = list(e)
        name = _local(e.tag)
        here = f"{path}/{name}" if path else name
        if not children:
            t = (e.text or "").strip()
            if t:
                out.append((here, t))
        for c in children:
            walk(c, here)
    walk(el, "")
    return out


def parse_i6z(name: str, data: bytes) -> dict:
    """Records and attachments from an .i6z archive (IUCLID's or KEvidence's own). Parsed with defusedxml; size and
    count limited. Unknown document types are kept under 'Unassigned' with their text."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise DossierError(f"{name}: not a readable .i6z archive.") from None
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if len(infos) > MAX_I6Z_DOCS or sum(i.file_size for i in infos) > MAX_DOSSIER_BYTES:
        raise DossierError(f"{name}: the archive is too large once expanded.")
    members = {i.filename: i for i in infos}
    notes, records, attachments, meta = [], [], [], {}
    att_keys: dict[str, str] = {}
    for fn, info in members.items():
        if not fn.lower().endswith(".i6d"):
            continue
        try:
            root = DET.fromstring(zf.read(info))
        except Exception as exc:
            notes.append(f"{name}: {fn} could not be parsed ({type(exc).__name__}).")
            continue
        md = {_local(e.tag): (e.text or "").strip() for e in root.iter() if _local(e.tag) in
              ("documentType", "documentSubType", "name", "documentKey", "definitionVersion")}
        content = next((e for e in root.iter() if _local(e.tag) == "Content"), None)
        dtype, sub = md.get("documentType", ""), md.get("documentSubType", "")
        if dtype in ("SUBSTANCE", "MIXTURE", "TEMPLATE", "DOSSIER", "LEGAL_ENTITY", "SITE", "CONTACT", "REFERENCE_SUBSTANCE",
                     "TEST_MATERIAL_INFORMATION", "LITERATURE", "ANNOTATION", "CATEGORY"):
            if dtype in ("SUBSTANCE", "MIXTURE") and md.get("name"):
                meta.setdefault("substance", md["name"][:300])
            if content is not None:
                for el in content.iter():
                    if _local(el.tag) == "Meta" and el.get("key") in META_FIELDS:
                        meta[el.get("key")] = (el.text or "").strip()
            if dtype not in ("REFERENCE_SUBSTANCE", "TEST_MATERIAL_INFORMATION", "LITERATURE"):
                continue
        kev = next((e for e in content.iter() if _local(e.tag) == "Record"), None) if content is not None else None
        if kev is not None:
            section = kev.get("section") if kev.get("section") in LEAF_SECTIONS else "U"
            kind = kev.get("kind") if kev.get("kind") in RECORD_KINDS else default_kind(section)
            text = next(((e.text or "") for e in kev if _local(e.tag) == "Text"), "")
            fields = {e.get("name"): (e.text or "") for e in kev if _local(e.tag) == "Field"}
        else:
            label = f"{dtype}-{sub}" if sub else dtype
            section = next((s for rx, s in _SUBTYPE_RES if rx.search(sub or dtype)), "U")
            if dtype == "LITERATURE":
                section = "12"
            kind = {"ENDPOINT_STUDY_RECORD": "endpoint_study_record", "ENDPOINT_SUMMARY": "endpoint_summary"}.get(dtype, "flexible_record")
            leaves = _leaf_text(content) if content is not None else []
            text = "\n".join(f"{p.split('/', 1)[-1]}: {t}" for p, t in leaves)
            fields = {}
            if section == "U":
                notes.append(f"{name}: {label} has no section mapping yet; filed under Unassigned.")
        att = []
        for e in root.iter():
            if _local(e.tag) == "Attachment" and e.get("path"):
                att.append(e.get("path"))
        records.append({"name": (md.get("name") or sub or dtype or fn)[:300], "type": f"{dtype}-{sub}".strip("-"), "section": section,
                        "kind": kind, "text": text, "fields": fields, "attachments": att})
    for rec in records:
        for path in rec["attachments"]:
            if path in members and path not in att_keys:
                info = members[path]
                if info.file_size > compmod.MAX_FILE_BYTES:
                    notes.append(f"{name}: attachment {path} is too large to keep.")
                    continue
                att_keys[path] = path
                attachments.append({"key": path, "name": PurePosixPath(path).name, "data": zf.read(info)})
    # IUCLID's own attachments are referenced in ways this reader does not resolve: keep every other non-XML member.
    for fn, info in members.items():
        if fn in att_keys or fn.lower().endswith((".i6d", ".xml")) or info.file_size > compmod.MAX_FILE_BYTES:
            continue
        att_keys[fn] = fn
        attachments.append({"key": fn, "name": PurePosixPath(fn).name, "data": zf.read(info)})
        notes.append(f"{name}: {fn} kept as a file, not linked to a record.")
    if not records:
        notes.append(f"{name}: no records found in the archive.")
    return {"name": PurePosixPath(name).stem[:80] or "i6z", "records": records, "attachments": attachments, "notes": notes, "meta": meta}


def export_json(user_id: int, dossier_id: str) -> tuple[str, bytes]:
    with _connect() as conn:
        row = _owned(conn, user_id, dossier_id)
        out = {"format": "kevidence-dossier/1", "note": "Files are listed, not included; use the .i6z or ZIP export for them.",
               "dossier": {**_summary(row, conn)}, "records": _all_records(conn, row["id"]),
               "files": [{"id": f["id"], "path": f["path"], "size": f["size"], "sha256": f["sha256"]}
                         for f in conn.execute("SELECT id, path, size, sha256 FROM dossier_files WHERE dossier_id = ?", (row["id"],))]}
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", row["name"])[:60].strip("._") or "dossier"
        return safe, json.dumps(out, ensure_ascii=False, indent=2).encode()

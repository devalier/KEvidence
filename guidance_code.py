"""Guidance as code: an exploratory, machine-readable rendering of a scientific guidance document.

NOT EFSA'S GUIDANCE. A release here is one person's paraphrase of a published guidance, encoded to explore what a
digital, executable guidance could look like. The EFSA Journal text is the only valid version.

A release (data/guidance-code/<area>/*.json) holds:
- facts: the questions that decide applicability. `profile` facts describe the product before any study is run;
  `result` facts are study outcomes that trigger further tiers.
- requirements: each with a modality (must / should / may), a statement, an `applies_when` condition, the data,
  methods and models that satisfy it, the requirements it can activate, and the judgement nodes it feeds.
- judgement nodes: questions only experts answer. They are listed, never evaluated.

Conditions are a small JSON language, evaluated here without eval():
  "always" | {"all": [...]} | {"any": [...]} | {"not": c} | {"fact": id, "is": v} | {"fact": id, "in": [...]}
  | {"fact": id, "gte"|"gt"|"lte"|"lt": number}
Evaluation is three-valued (Kleene): a fact that is not answered is unknown, and a requirement whose condition is
unknown is reported as conditional, with the facts that would decide it, instead of being silently dropped.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

MODALITIES = ("must", "should", "may")
STATUSES = ("applies", "conditional", "not_applicable")
FACT_TYPES = ("bool", "enum", "number")
_OPS = ("is", "in", "gte", "gt", "lte", "lt")
MAX_FACTS = 100

DISCLAIMER_TITLE = "This is not EFSA's guidance"
DISCLAIMER = (
    "This digital version was not produced, reviewed or endorsed by EFSA, the European Commission or any other EU "
    "body. It is a personal exploration, by one citizen, of what digital public services in the Union could look "
    "like. The requirements are the author's own paraphrase and can be wrong, incomplete or out of date. Nothing "
    "here is guaranteed. Do not use it to plan studies, prepare a dossier or decide anything. The only valid text is "
    "the guidance published by EFSA in the EFSA Journal. This is shared only to explore the idea."
)


class ReleaseError(ValueError):
    """The release file is inconsistent; it is refused at load time."""


class FactsError(ValueError):
    """The submitted facts do not fit the release's questions."""


# ---------------------------------------------------------------------------
# Loading and validation
# ---------------------------------------------------------------------------
def _condition_facts(cond: Any, where: str) -> set[str]:
    if cond == "always":
        return set()
    if not isinstance(cond, dict) or not cond:
        raise ReleaseError(f"{where}: a condition must be 'always' or an object")
    if "all" in cond or "any" in cond:
        key = "all" if "all" in cond else "any"
        if len(cond) != 1 or not isinstance(cond[key], list) or not cond[key]:
            raise ReleaseError(f"{where}: '{key}' takes a non-empty list and nothing else")
        out: set[str] = set()
        for sub in cond[key]:
            out |= _condition_facts(sub, where)
        return out
    if "not" in cond:
        if len(cond) != 1:
            raise ReleaseError(f"{where}: 'not' takes one condition and nothing else")
        return _condition_facts(cond["not"], where)
    ops = [k for k in cond if k != "fact"]
    if "fact" not in cond or len(ops) != 1 or ops[0] not in _OPS:
        raise ReleaseError(f"{where}: an atom is {{'fact': id, <one of {', '.join(_OPS)}>: value}}")
    return {cond["fact"]}


def validate_release(release: dict) -> None:
    """Refuse a release whose references do not resolve: every ID unique, every fact, section, activated
    requirement, judgement node, method and model named somewhere must exist, and every condition must parse and
    use its facts with the right type."""
    for key in ("release", "sections", "facts", "requirements", "judgement_nodes", "methods", "models"):
        if key not in release:
            raise ReleaseError(f"release is missing '{key}'")
    sections = {s["id"] for s in release["sections"]}
    facts: dict[str, dict] = {}
    for f in release["facts"]:
        if f["id"] in facts:
            raise ReleaseError(f"duplicate fact {f['id']}")
        if f.get("type") not in FACT_TYPES or f.get("kind") not in ("profile", "result"):
            raise ReleaseError(f"fact {f['id']}: bad type or kind")
        if f["type"] == "enum" and not f.get("options"):
            raise ReleaseError(f"fact {f['id']}: enum without options")
        facts[f["id"]] = f
    for f in release["facts"]:
        if "ask_when" in f:
            for used in _condition_facts(f["ask_when"], f"fact {f['id']}.ask_when"):
                if used not in facts:
                    raise ReleaseError(f"fact {f['id']}: ask_when uses unknown fact {used}")
    jn = {j["id"] for j in release["judgement_nodes"]}
    if len(jn) != len(release["judgement_nodes"]):
        raise ReleaseError("duplicate judgement node ID")
    ids = [r["id"] for r in release["requirements"]]
    if len(ids) != len(set(ids)):
        raise ReleaseError("duplicate requirement ID")
    known = set(ids)
    for r in release["requirements"]:
        where = f"requirement {r['id']}"
        if r.get("section") not in sections:
            raise ReleaseError(f"{where}: unknown section {r.get('section')}")
        if r.get("modality") not in MODALITIES:
            raise ReleaseError(f"{where}: modality must be one of {MODALITIES}")
        if not str(r.get("statement") or "").strip() or not str(r.get("title") or "").strip():
            raise ReleaseError(f"{where}: title and statement are required")
        _check_atoms(r.get("applies_when"), facts, where)
        for target in r.get("activates", []):
            if target not in known:
                raise ReleaseError(f"{where}: activates unknown requirement {target}")
        for j in r.get("judgement", []):
            if j not in jn:
                raise ReleaseError(f"{where}: unknown judgement node {j}")
        if r.get("waiver") and r["waiver"].get("resolved_by") not in jn:
            raise ReleaseError(f"{where}: waiver must be resolved by a judgement node")
        for s in r.get("satisfied_by", []):
            if s.get("method") and s["method"] not in release["methods"]:
                raise ReleaseError(f"{where}: unknown method {s['method']}")
            if s.get("model") and s["model"] not in release["models"]:
                raise ReleaseError(f"{where}: unknown model {s['model']}")
    for j in release["judgement_nodes"]:
        if j.get("section") not in sections:
            raise ReleaseError(f"judgement node {j['id']}: unknown section")
    ds = release.get("data_sections", {})
    if not isinstance(ds, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in ds.items()):
        raise ReleaseError("data_sections maps data paths to dossier section numbers")
    for f in release["facts"]:
        for cue in f.get("dossier_cues", []):
            try:
                re.compile(cue["pattern"])
            except (KeyError, re.error) as exc:
                raise ReleaseError(f"fact {f['id']}: bad dossier cue ({exc})")
            if clean_facts({"facts": [f]}, {f["id"]: cue.get("value")}).get(f["id"]) is None:
                raise ReleaseError(f"fact {f['id']}: dossier cue value does not fit the fact")


def _check_atoms(cond: Any, facts: dict[str, dict], where: str) -> None:
    for used in _condition_facts(cond, where):
        if used not in facts:
            raise ReleaseError(f"{where}: unknown fact {used}")
    if cond == "always":
        return
    if "all" in cond or "any" in cond:
        for sub in cond.get("all") or cond.get("any"):
            _check_atoms(sub, facts, where)
        return
    if "not" in cond:
        _check_atoms(cond["not"], facts, where)
        return
    fact = facts[cond["fact"]]
    op = next(k for k in cond if k != "fact")
    value = cond[op]
    if fact["type"] == "bool" and not (op == "is" and isinstance(value, bool)):
        raise ReleaseError(f"{where}: bool fact {fact['id']} takes 'is': true|false")
    if fact["type"] == "enum":
        allowed = {o["value"] for o in fact["options"]}
        values = value if op == "in" else [value]
        if op not in ("is", "in") or not isinstance(values, list) or not set(values) <= allowed:
            raise ReleaseError(f"{where}: enum fact {fact['id']} compared with an unknown option")
    if fact["type"] == "number" and (op not in ("gte", "gt", "lte", "lt") or isinstance(value, bool)
                                     or not isinstance(value, (int, float))):
        raise ReleaseError(f"{where}: number fact {fact['id']} takes gte/gt/lte/lt with a number")


def load_release(path: Path) -> dict:
    release = json.loads(Path(path).read_text(encoding="utf-8"))
    validate_release(release)
    return release


def load_releases(directory: Path) -> dict[str, dict]:
    """Every release under directory, keyed by release ID. A broken release stops start-up (like the catalogues)."""
    out: dict[str, dict] = {}
    for path in sorted(Path(directory).glob("*/*.json")):
        rel = load_release(path)
        rid = rel["release"]["id"]
        if rid in out:
            raise ReleaseError(f"duplicate release ID {rid}")
        out[rid] = rel
    return out


# ---------------------------------------------------------------------------
# Facts
# ---------------------------------------------------------------------------
def clean_facts(release: dict, raw: Any) -> dict[str, Any]:
    """Keep the answered facts, typed. Unknown IDs and values of the wrong type are refused, not ignored, so a
    typo never silently turns into 'unknown'. None or '' means not answered."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise FactsError("facts must be an object")
    if len(raw) > MAX_FACTS:
        raise FactsError("too many facts")
    defs = {f["id"]: f for f in release["facts"]}
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if key not in defs:
            raise FactsError(f"unknown fact: {str(key)[:60]}")
        if value is None or value == "":
            continue
        f = defs[key]
        if f["type"] == "bool":
            if not isinstance(value, bool):
                raise FactsError(f"{key} must be true or false")
        elif f["type"] == "enum":
            if value not in {o["value"] for o in f["options"]}:
                raise FactsError(f"{key}: unknown option")
        else:
            if isinstance(value, bool):
                raise FactsError(f"{key} must be a number")
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise FactsError(f"{key} must be a number")
            if value != value or not (f.get("min", float("-inf")) <= value <= f.get("max", float("inf"))):
                raise FactsError(f"{key} is out of range")
        out[key] = value
    return out


# ---------------------------------------------------------------------------
# Three-valued evaluation
# ---------------------------------------------------------------------------
def evaluate_condition(cond: Any, facts: dict[str, Any]) -> Optional[bool]:
    """True, False, or None when the facts given do not decide it."""
    if cond == "always":
        return True
    if "all" in cond:
        vals = [evaluate_condition(c, facts) for c in cond["all"]]
        return False if False in vals else (None if None in vals else True)
    if "any" in cond:
        vals = [evaluate_condition(c, facts) for c in cond["any"]]
        return True if True in vals else (None if None in vals else False)
    if "not" in cond:
        v = evaluate_condition(cond["not"], facts)
        return None if v is None else not v
    if cond["fact"] not in facts:
        return None
    value = facts[cond["fact"]]
    if "is" in cond:
        return value == cond["is"]
    if "in" in cond:
        return value in cond["in"]
    target = cond.get("gte", cond.get("gt", cond.get("lte", cond.get("lt"))))
    if "gte" in cond:
        return value >= target
    if "gt" in cond:
        return value > target
    if "lte" in cond:
        return value <= target
    return value < target


def _option_label(fact: dict, value: Any, short: bool = False) -> str:
    for o in fact.get("options", []):
        if o["value"] == value:
            return o.get("short", o["label"]) if short else o["label"]
    return str(value)


def describe_condition(cond: Any, defs: dict[str, dict]) -> str:
    """Compact plain-language rendering of a condition, for the reason shown next to each requirement."""
    if cond == "always":
        return "always"
    if "all" in cond or "any" in cond:
        key = "all" if "all" in cond else "any"
        parts = [describe_condition(c, defs) for c in cond[key]]
        joined = (" and " if key == "all" else " or ").join(parts)
        return f"({joined})" if len(parts) > 1 else joined
    if "not" in cond:
        inner = cond["not"]
        if "fact" in inner and "in" in inner:
            f = defs[inner["fact"]]
            return f"{f.get('short', f['label'])} not " + "/".join(_option_label(f, v, True) for v in inner["in"])
        if "fact" in inner and "is" in inner and defs[inner["fact"]]["type"] == "enum":
            f = defs[inner["fact"]]
            return f"{f.get('short', f['label'])} ≠ {_option_label(f, inner['is'], True)}"
        return f"not {describe_condition(inner, defs)}"
    f = defs[cond["fact"]]
    name = f.get("short", f["label"])
    if "is" in cond:
        if f["type"] == "bool":
            return name if cond["is"] else f"not {name}"
        return f"{name} = {_option_label(f, cond['is'], True)}"
    if "in" in cond:
        return f"{name} " + "/".join(_option_label(f, v, True) for v in cond["in"])
    op = next(k for k in cond if k != "fact")
    sym = {"gte": "≥", "gt": ">", "lte": "≤", "lt": "<"}[op]
    return f"{name} {sym} {cond[op]:g}"


def undecided_facts(cond: Any, facts: dict[str, Any]) -> list[str]:
    """Facts that are still unanswered and could change the outcome of cond."""
    if cond == "always":
        return []
    return sorted(f for f in _condition_facts(cond, "") if f not in facts)


def fact_visible(fact: dict, facts: dict[str, Any]) -> bool:
    """Whether a question is relevant given the answers so far (its ask_when is not false)."""
    return evaluate_condition(fact.get("ask_when", "always"), facts) is not False


def evaluate(release: dict, facts: dict[str, Any]) -> dict:
    """The requirement set for a product profile (and any known study results)."""
    defs = {f["id"]: f for f in release["facts"]}
    sections = {s["id"]: s for s in release["sections"]}
    activated_by: dict[str, list[str]] = {}
    for r in release["requirements"]:
        for t in r.get("activates", []):
            activated_by.setdefault(t, []).append(r["id"])
    out = []
    for r in release["requirements"]:
        cond = r.get("applies_when", "always")
        v = evaluate_condition(cond, facts)
        status = "applies" if v is True else ("conditional" if v is None else "not_applicable")
        pending = undecided_facts(cond, facts) if v is None else []
        out.append({
            "id": r["id"], "section": r["section"], "section_title": sections[r["section"]]["title"],
            "ref": r.get("ref", ""), "title": r["title"], "modality": r["modality"], "statement": r["statement"],
            "status": status,
            "reason": r.get("reason") or ("Applies because: " if v else "Applies when: ") + describe_condition(cond, defs),
            "pending_facts": [{"id": p, "label": defs[p]["label"], "kind": defs[p]["kind"]} for p in pending],
            "triggered_by_results": any(defs[p]["kind"] == "result" for p in _condition_facts(cond, "")),
            "activated_by": activated_by.get(r["id"], []),
            "activates": r.get("activates", []),
            "satisfied_by": [_resolve_link(s, release) for s in r.get("satisfied_by", [])],
            "parameters": r.get("parameters", {}),
            "waiver": r.get("waiver"),
            "judgement": r.get("judgement", []),
            "depends_on": r.get("depends_on", []),
            "ambiguity": r.get("ambiguity", ""),
        })
    live = {x["id"] for x in out if x["status"] != "not_applicable"}
    jn_used = {j for x in out if x["id"] in live for j in x["judgement"]}
    counts = {s: sum(1 for x in out if x["status"] == s) for s in STATUSES}
    unanswered = [{"id": f["id"], "label": f["label"], "kind": f["kind"]}
                  for f in release["facts"] if f["id"] not in facts and fact_visible(f, facts)]
    return {
        "release": release_meta(release),
        "facts": facts,
        "counts": counts,
        "requirements": out,
        "judgement_nodes": [j for j in release["judgement_nodes"] if j["id"] in jn_used],
        "unanswered_facts": unanswered,
        "disclaimer": {"title": DISCLAIMER_TITLE, "text": DISCLAIMER},
    }


def _resolve_link(link: dict, release: dict) -> dict:
    out = {"data": link.get("data", "")}
    if link.get("method"):
        m = release["methods"][link["method"]]
        out["method"] = {"id": link["method"], "label": m["label"], "version": m.get("version", "")}
    if link.get("model"):
        m = release["models"][link["model"]]
        out["model"] = {"id": link["model"], "label": m["label"], "note": m.get("note", "")}
    return out


def release_meta(release: dict) -> dict:
    r = release["release"]
    return {"id": r["id"], "version": r["version"], "title": r["title"], "short_title": r.get("short_title", r["title"]),
            "source": r["source"], "text_status": r["text_status"], "text_status_note": r.get("text_status_note", ""),
            "requirements": len(release["requirements"]), "judgement_nodes": len(release["judgement_nodes"])}


def public_release(release: dict) -> dict:
    """The release as served by the API, with the disclaimer attached so it travels with every copy."""
    return {"disclaimer": {"title": DISCLAIMER_TITLE, "text": DISCLAIMER}, **release}


# ---------------------------------------------------------------------------
# Dossier: where each requirement's data would sit, and answers the dossier suggests
# ---------------------------------------------------------------------------
def data_section(release: dict, data_path: str) -> Optional[str]:
    """Dossier section (IUCLID-style number) for a data element: the longest matching prefix in data_sections."""
    best = None
    for prefix, section in release.get("data_sections", {}).items():
        if (data_path == prefix or data_path.startswith(prefix + ".")) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, section)
    return best[1] if best else None


def attach_dossier(release: dict, evaluation: dict, dossier: dict, index: dict[str, list[dict]]) -> dict:
    """Add, to each requirement, the dossier sections its data belong to and the records found there. Says only
    whether something is filed there, never whether it satisfies the requirement."""
    for r in evaluation["requirements"]:
        secs = []
        for link in r.get("satisfied_by", []):
            sec = data_section(release, link.get("data", ""))
            if sec and sec not in secs:
                secs.append(sec)
        recs = [{**x, "section": s} for s in secs for x in index.get(s, [])]
        r["dossier"] = {"sections": secs, "records": recs[:20],
                        "located": any(x["has_content"] for x in recs) if secs else None}
    located = [r for r in evaluation["requirements"] if r["status"] == "applies" and r["dossier"]["located"] is not None]
    evaluation["dossier"] = {"id": dossier["id"], "name": dossier["name"], "classification": dossier["classification"],
                             "applies_with_records": sum(1 for r in located if r["dossier"]["located"]),
                             "applies_without_records": sum(1 for r in located if not r["dossier"]["located"])}
    return evaluation


def suggest_facts(release: dict, corpus: list[dict], facts: dict[str, Any]) -> list[dict]:
    """Answers the dossier text points to, each with where it was found. Only positive cues: absence of a word is
    not evidence. Facts already answered are not suggested. The user confirms; nothing is applied automatically."""
    out = []
    for f in release["facts"]:
        if f["id"] in facts:
            continue
        for cue in f.get("dossier_cues", []):
            rx = re.compile(cue["pattern"], re.I)
            hit = next(((c, m) for c in corpus for m in [rx.search(c["text"])] if m), None)
            if hit:
                c, m = hit
                a, b = max(0, m.start() - 80), min(len(c["text"]), m.end() + 80)
                value = cue["value"]
                out.append({"id": f["id"], "label": f["label"], "value": value,
                            "value_label": _fact_value_label(f, value),
                            "evidence": {"source": c["source"], "page": c["page"],
                                         "snippet": " ".join(c["text"][a:b].split())}})
                break
    return out


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------
def _md_cell(text: Any) -> str:
    return str(text if text is not None else "").replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").strip()


def _md_text(text: Any) -> str:
    """Paragraph text with Markdown control characters neutralised (statements are data, not markup)."""
    s = str(text or "").replace("\r", " ").replace("\n", " ")
    for ch in ("\\", "*", "`", "[", "]", "|", "#", ">"):
        s = s.replace(ch, "\\" + ch)
    return s


def _fact_value_label(fact: dict, value: Any) -> str:
    if fact["type"] == "bool":
        return "yes" if value else "no"
    if fact["type"] == "enum":
        return _option_label(fact, value)
    return f"{value:g}" + (f" {fact['unit']}" if fact.get("unit") else "")


def to_markdown(release: dict, evaluation: Optional[dict] = None) -> str:
    """Markdown of the whole release, or of the requirement set for a profile when evaluation is given. Starts and
    ends with the disclaimer, which no export omits."""
    meta = release["release"]
    defs = {f["id"]: f for f in release["facts"]}
    lines: list[str] = []
    scope = "Requirement set for a product profile" if evaluation else "Full guidance rendering"
    lines += [f"# {_md_text(meta['title'])}", "",
              f"> **{DISCLAIMER_TITLE}.** {DISCLAIMER}", "",
              f"**{scope}** · release `{meta['id']}` version `{meta['version']}` · generated by KEvidence (exploratory).", "",
              f"Source guidance: {_md_text(meta['source']['citation'])} https://doi.org/{meta['source']['doi']}", "",
              f"Text status: **{meta['text_status']}**. {_md_text(meta.get('text_status_note', ''))}", ""]
    if evaluation:
        c = evaluation["counts"]
        lines += ["## Product profile", "", "| Question | Answer |", "| --- | --- |"]
        for f in release["facts"]:
            if f["id"] in evaluation["facts"]:
                lines.append(f"| {_md_cell(f['label'])} | {_md_cell(_fact_value_label(f, evaluation['facts'][f['id']]))} |")
        if not evaluation["facts"]:
            lines.append("| (no answers given) | |")
        lines += ["", f"Applies: **{c['applies']}** · Conditional: **{c['conditional']}** · Not applicable: **{c['not_applicable']}**", ""]
        if evaluation.get("dossier"):
            dz = evaluation["dossier"]
            lines += [f"Checked against dossier **{_md_text(dz['name'])}**: {dz['applies_with_records']} applicable requirement(s) "
                      f"with records in the matching section, {dz['applies_without_records']} without. A record being there says "
                      "nothing about whether it meets the requirement.", ""]
        reqs = [r for r in evaluation["requirements"] if r["status"] != "not_applicable"]
        status_label = {"applies": "Applies", "conditional": "Conditional"}
    else:
        reqs = release["requirements"]
        status_label = {}
    by_section: dict[str, list[dict]] = {}
    for r in reqs:
        by_section.setdefault(r["section"], []).append(r)
    for s in release["sections"]:
        items = by_section.get(s["id"])
        if not items:
            continue
        lines += [f"## {s['number']} {_md_text(s['title'])}" if s["number"] != "GP" else f"## {_md_text(s['title'])}", ""]
        for r in items:
            status = status_label.get(r.get("status", ""), "")
            lines += [f"### {_md_text(r['title'])}", "",
                      f"`{r['id']}` · section {_md_text(r.get('ref', ''))} · **{r['modality'].upper()}**" + (f" · {status}" if status else ""), "",
                      _md_text(r["statement"]), ""]
            if evaluation:
                lines += [f"*Why:* {_md_text(r['reason'])}", ""]
                if r["pending_facts"]:
                    lines += ["*Decided by:* " + "; ".join(_md_text(p["label"]) for p in r["pending_facts"]), ""]
            else:
                cond = r.get("applies_when", "always")
                why = r.get("reason") or "Applies when: " + describe_condition(cond, defs)
                lines += [f"*Why:* {_md_text(why)}", ""]
            for link in r.get("satisfied_by", []):
                bits = [f"data `{link['data']}`"] if link.get("data") else []
                m = link.get("method")
                if isinstance(m, dict):
                    bits.append(f"method {_md_text(m['label'])} ({_md_text(m['version'])})")
                elif m:
                    bits.append(f"method {_md_text(release['methods'][m]['label'])}")
                mo = link.get("model")
                if isinstance(mo, dict):
                    bits.append(f"model {_md_text(mo['label'])}")
                elif mo:
                    bits.append(f"model {_md_text(release['models'][mo]['label'])}")
                lines.append("- Satisfied by: " + ", ".join(bits))
            for k, v in (r.get("parameters") or {}).items():
                lines.append(f"- Parameter {_md_text(k)}: {_md_text(', '.join(map(str, v)) if isinstance(v, list) else v)}")
            for t in r.get("activates", []):
                lines.append(f"- Can activate: `{t}`")
            for d in r.get("depends_on", []):
                lines.append(f"- Depends on: {_md_text(d)}")
            dz = r.get("dossier")
            if dz and dz["sections"]:
                names = "; ".join(_md_text(x["name"]) for x in dz["records"]) or "nothing filed"
                lines.append(f"- In the dossier (section {', '.join(dz['sections'])}): {names}")
            if r.get("waiver"):
                lines.append(f"- Waiver possible, decided by expert judgement (`{r['waiver']['resolved_by']}`)")
            if r.get("ambiguity"):
                lines.append(f"- Ambiguity found while encoding: {_md_text(r['ambiguity'])}")
            if lines[-1] != "":
                lines.append("")
    jns = evaluation["judgement_nodes"] if evaluation else release["judgement_nodes"]
    if jns:
        lines += ["## Expert judgement (never automated)", ""]
        lines += [f"- `{j['id']}`: {_md_text(j['question'])} {_md_text(j.get('guidance', ''))}" for j in jns]
        lines.append("")
    lines += ["---", "", f"> **{DISCLAIMER_TITLE}.** {DISCLAIMER}", ""]
    return "\n".join(lines)

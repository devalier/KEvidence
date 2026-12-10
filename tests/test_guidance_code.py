"""Guidance as code (exploratory applicant module): release integrity, three-valued evaluation, exports and the
disclaimer that must travel with every rendering."""

import copy
import io
import json
from pathlib import Path

import pytest
from docx import Document

import guidance_code as gc

ROOT = Path(__file__).resolve().parents[1]
RELEASE_DIR = ROOT / "data" / "guidance-code"
BASE = "/api/guidance-code/releases/nf-2024"

# Worked example of the design note: fungal biomass, non-QPS strain, meat-analogue protein for the general population.
FUNGAL_BIOMASS = {"category": "microorganism", "is_biomass": True, "qps": False, "contains_protein": True,
                  "protein_share_ar": 20, "hbgv_available": False}


@pytest.fixture(scope="module")
def release():
    return gc.load_releases(RELEASE_DIR)["nf-2024"]


def _status(ev):
    return {r["id"].split("/req/")[1]: r["status"] for r in ev["requirements"]}


def test_bundled_release_is_consistent(release):
    gc.validate_release(release)
    assert release["release"]["text_status"] == "paraphrase"
    assert len(release["requirements"]) >= 30


def test_release_refuses_dangling_references(release):
    for mutate, msg in (
        (lambda r: r["requirements"][0].update(applies_when={"fact": "no_such_fact", "is": True}), "unknown fact"),
        (lambda r: r["requirements"][0].update(activates=["nf/2024/req/nope"]), "activates unknown"),
        (lambda r: r["requirements"][0].update(modality="ought"), "modality"),
        (lambda r: r["requirements"][0].update(applies_when={"fact": "qps", "gte": 1}), "bool fact"),
        (lambda r: r["requirements"][0].update(applies_when={"fact": "category", "is": "meteorite"}), "unknown option"),
        (lambda r: r["requirements"][1].update(id=r["requirements"][0]["id"]), "duplicate"),
        (lambda r: r["requirements"][0].update(judgement=["nf/2024/jn/nope"]), "judgement"),
    ):
        broken = copy.deepcopy(release)
        mutate(broken)
        with pytest.raises(gc.ReleaseError, match=msg):
            gc.validate_release(broken)


def test_three_valued_logic():
    cond = {"any": [{"fact": "a", "is": True}, {"fact": "b", "is": True}]}
    assert gc.evaluate_condition(cond, {}) is None
    assert gc.evaluate_condition(cond, {"a": False}) is None
    assert gc.evaluate_condition(cond, {"a": False, "b": True}) is True
    assert gc.evaluate_condition({"all": [{"fact": "a", "is": True}, {"fact": "b", "is": True}]}, {"a": False}) is False
    assert gc.evaluate_condition({"not": {"fact": "a", "is": True}}, {}) is None
    assert gc.evaluate_condition({"fact": "n", "gte": 15}, {"n": 15.0}) is True


def test_worked_example_fungal_biomass(release):
    ev = gc.evaluate(release, gc.clean_facts(release, FUNGAL_BIOMASS))
    st = _status(ev)
    for rid in ("1.2-taxonomy", "1.2-viable-cells", "8.3-genotox-tier1", "8.4.1-subchronic", "7.2-adme-tier1",
                "9.4-protein-quality", "10.4.2-complex-mixture", "11-integration"):
        assert st[rid] == "applies", rid
    # Tiers that only study results can trigger stay conditional, never dropped.
    for rid in ("7.2-adme-tier2", "8.3-genotox-in-vivo", "8.4.2-reproductive", "10-serum-ige"):
        assert st[rid] == "conditional", rid
    for rid in ("1.1-chemical-identity", "1.3-botanical-identity", "8.1-qps-presumption"):
        assert st[rid] == "not_applicable", rid
    sub = next(r for r in ev["requirements"] if r["id"].endswith("8.4.1-subchronic"))
    assert sub["parameters"]["default_uncertainty_factor"] == 200
    assert any(s.get("method", {}).get("id") == "oecd:TG408" for s in sub["satisfied_by"])
    assert {j["id"] for j in ev["judgement_nodes"]} >= {"nf/2024/jn/human-relevance", "nf/2024/jn/integration"}


def test_results_activate_tiers(release):
    facts = gc.clean_facts(release, {**FUNGAL_BIOMASS, "systemic_absorption": True, "genotox_in_vitro_positive": True})
    st = _status(gc.evaluate(release, facts))
    assert st["7.2-adme-tier2"] == "applies" and st["8.3-genotox-in-vivo"] == "applies"
    assert st["7.2-adme-tier3"] == "conditional"


def test_qps_presumption_and_threshold(release):
    qps = gc.clean_facts(release, {"category": "microorganism", "qps": True, "is_biomass": False, "concern_identified": False})
    st = _status(gc.evaluate(release, qps))
    assert st["8.1-qps-presumption"] == "applies"
    assert st["8.3-genotox-tier1"] == "not_applicable" and st["1.2-viable-cells"] == "not_applicable"
    low = gc.clean_facts(release, {"contains_protein": True, "protein_share_ar": 14.9})
    assert _status(gc.evaluate(release, low))["9.4-protein-quality"] == "not_applicable"


def test_unanswered_fact_is_reported_as_deciding(release):
    ev = gc.evaluate(release, {})
    nano = next(r for r in ev["requirements"] if r["id"].endswith("1.6-nano"))
    assert nano["status"] == "conditional"
    assert {p["id"] for p in nano["pending_facts"]} == {"category", "nano"}


def test_facts_are_validated(release):
    for bad in ({"qps": "yes"}, {"category": "meteorite"}, {"typo_fact": True}, {"protein_share_ar": "lots"},
                {"protein_share_ar": -1}, {"protein_share_ar": True}, [1, 2]):
        with pytest.raises(gc.FactsError):
            gc.clean_facts(release, bad)
    assert gc.clean_facts(release, {"qps": None, "category": ""}) == {}


def test_markdown_carries_disclaimer_twice(release):
    md = gc.to_markdown(release)
    assert md.count(gc.DISCLAIMER) == 2
    assert md.index(gc.DISCLAIMER) < md.index("## ")
    assert "Ambiguity found while encoding" in md


def test_api_requires_sign_in(anon_client):
    assert anon_client.get("/api/guidance-code/releases").status_code == 401


def test_api_evaluate_and_export(client):
    rel = client.get("/api/guidance-code/releases").json()
    assert rel["disclaimer"]["text"] == gc.DISCLAIMER and rel["releases"][0]["id"] == "nf-2024"
    full = client.get(BASE).json()
    assert full["disclaimer"]["title"] == gc.DISCLAIMER_TITLE

    ev = client.post(f"{BASE}/evaluate", json={"facts": FUNGAL_BIOMASS}).json()
    assert ev["counts"]["applies"] > 0 and ev["disclaimer"]["text"] == gc.DISCLAIMER
    assert client.post(f"{BASE}/evaluate", json={"facts": {"qps": "maybe"}}).status_code == 400
    assert client.post("/api/guidance-code/releases/nope/evaluate", json={}).status_code == 404

    md = client.post(f"{BASE}/export", json={"format": "md", "scope": "profile", "facts": FUNGAL_BIOMASS})
    assert md.status_code == 200 and "NOT_EFSA" in md.headers["content-disposition"]
    assert md.text.count(gc.DISCLAIMER) == 2 and "## Product profile" in md.text

    js = client.post(f"{BASE}/export", json={"format": "json", "scope": "full"})
    assert json.loads(js.content)["disclaimer"]["text"] == gc.DISCLAIMER

    dx = client.post(f"{BASE}/export", json={"format": "docx", "scope": "profile", "facts": FUNGAL_BIOMASS})
    assert dx.status_code == 200
    doc = Document(io.BytesIO(dx.content))
    assert "NOT EFSA GUIDANCE" in doc.sections[0].header.paragraphs[0].text
    body = "\n".join(p.text for p in doc.paragraphs)
    assert body.count(gc.DISCLAIMER_TITLE) >= 2 and "EFSA" in doc.core_properties.subject

    assert client.post(f"{BASE}/export", json={"format": "pdf"}).status_code == 400

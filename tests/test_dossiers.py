"""Saved dossiers: storage policy, ownership, encryption at rest, IUCLID-style filing, editing, .i6z round trip, and
the dossier feeding the other modules (materialised ZIP, guidance coverage and suggestions)."""

import io
import json
import sqlite3
import zipfile
from pathlib import Path

import pytest

import dossiers as dm
from conftest import sign_in

ROOT = Path(__file__).resolve().parents[1]
DEMO_ZIP = (ROOT / "static" / "samples" / "completeness_demo_dossier.zip").read_bytes()
SECRET_PHRASE = "Zebrafish-Quokka-7731 confidential process temperature"


def _create(client, name="Demo", classification="demo", files=None, **extra):
    data = {"name": name, "classification": classification, **extra}
    return client.post("/api/dossiers", data=data, files=files or [])


def _demo(client):
    r = _create(client, files=[("files", ("demo.zip", DEMO_ZIP, "application/zip"))], meta=json.dumps({"domain": "feed"}))
    assert r.status_code == 200, r.text
    return r.json()["dossier"]


def test_requires_sign_in(anon_client):
    assert anon_client.get("/api/dossiers").status_code == 401


def test_policy_gates_classification(client, monkeypatch):
    info = client.get("/api/dossiers").json()["storage"]
    assert info["policy"] == "standard" and "confidential" not in info["allowed_classes"]
    r = _create(client, classification="confidential", acknowledged="1")
    assert r.status_code == 400 and "not declared fit for confidential" in r.json()["detail"]
    assert _create(client, classification="non_confidential").status_code == 400  # needs the acknowledgement
    assert _create(client, classification="non_confidential", acknowledged="1").status_code == 200
    assert _create(client, classification="nonsense").status_code == 400
    monkeypatch.setenv("KEVIDENCE_DOSSIER_STORAGE", "confidential")
    assert _create(client, classification="confidential", acknowledged="1").status_code == 200
    monkeypatch.setenv("KEVIDENCE_DOSSIER_STORAGE", "off")
    assert _create(client).status_code == 400


def test_upload_is_filed_like_iuclid(client):
    d = _demo(client)
    assert d["files"] == 15 and d["records"] == 15
    by_name = {r["name"]: r["section"] for r in d["record_list"]}
    assert by_name["Annex III 2 genotoxicity 2019"] == "7.6"
    assert by_name["Annex II 1 CoA#batches"] == "1.4"
    assert by_name["Annex I"] == "0"
    files = {f["path"].rsplit("/", 1)[-1]: f for f in d["file_list"]}
    assert files["Annex_III_2_genotoxicity_2019.pdf"]["section_reason"]


def test_classify_section_rules():
    assert dm.classify_section("report.pdf", ["Study conducted according to OECD TG 408 in rats"])[0] == "7.5"
    assert dm.classify_section("x.pdf", ["Bacterial reverse mutation test (OECD 471)"])[0] == "7.6"
    assert dm.classify_section("x.pdf", ["DIAAS of the protein"])[0] == "F.1"
    assert dm.classify_section("x.pdf", ["nothing here"])[0] == "U"
    assert dm.classify_section("Annex_I.pdf", [""], role="application_form")[0] == "0"


def test_owner_only(client):
    d = _demo(client)
    from fastapi.testclient import TestClient
    import server
    other = TestClient(server.app)
    sign_in(other, "someone.else@example.org")
    assert other.get(f"/api/dossiers/{d['id']}").status_code == 404
    assert other.get(f"/api/dossiers/{d['id']}/export?format=zip").status_code == 404
    assert other.delete(f"/api/dossiers/{d['id']}").status_code == 404
    assert d["id"] not in {x["id"] for x in other.get("/api/dossiers").json()["dossiers"]}


def test_encrypted_at_rest_and_deleted(client):
    up = [("files", ("notes.txt", SECRET_PHRASE.encode(), "text/plain"))]
    d = _create(client, files=up).json()["dossier"]
    rec = d["record_list"][0]
    client.put(f"/api/dossiers/{d['id']}/records/{rec['id']}", json={"text": SECRET_PHRASE + " (edited)"})
    raw = (Path(dm._db_path())).read_bytes()
    assert SECRET_PHRASE.encode() not in raw and b"Zebrafish" not in raw
    assert client.get(f"/api/dossiers/{d['id']}/records/{rec['id']}").json()["text"].startswith(SECRET_PHRASE)
    assert client.delete(f"/api/dossiers/{d['id']}").json()["deleted"]
    with sqlite3.connect(dm._db_path()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM dossier_files WHERE dossier_id = ?", (d["id"],)).fetchone()[0] == 0


def test_edit_records_and_files(client):
    d = _demo(client)
    did = d["id"]
    new = client.post(f"/api/dossiers/{did}/records", json={"section": "F.1", "name": "Protein quality"}).json()
    assert new["section"] == "F.1" and new["edited"]
    saved = client.put(f"/api/dossiers/{did}/records/{new['id']}", json={
        "text": "DIAAS 0.9", "fields": {"guideline": "Appendix C", "unknown_field": "x"}, "section": "7.12"}).json()
    assert saved["text"] == "DIAAS 0.9" and saved["section"] == "7.12" and "unknown_field" not in saved["fields"]
    assert client.put(f"/api/dossiers/{did}/records/{new['id']}", json={"section": "99.9"}).status_code == 400
    assert client.put(f"/api/dossiers/{did}/records/{new['id']}", json={"attachments": ["not-a-file"]}).status_code == 400
    fid = d["file_list"][0]["id"]
    assert client.put(f"/api/dossiers/{did}/records/{new['id']}", json={"attachments": [fid]}).json()["attachments"] == [fid]
    dl = client.get(f"/api/dossiers/{did}/files/{fid}")
    assert dl.status_code == 200 and dl.headers["content-disposition"].startswith("attachment")
    assert dl.headers["content-security-policy"] == "sandbox" and dl.headers["content-type"] == "application/octet-stream"
    assert client.delete(f"/api/dossiers/{did}/files/{fid}").json()["deleted"]
    assert client.get(f"/api/dossiers/{did}/records/{new['id']}").json()["attachments"] == []
    meta = client.patch(f"/api/dossiers/{did}", json={"meta": {"domain": "novel-foods"}})
    assert meta.status_code == 200 and meta.json()["meta"]["domain"] == "novel-foods"
    assert client.patch(f"/api/dossiers/{did}", json={"meta": {"domain": "atlantis"}}).status_code == 400
    assert client.patch(f"/api/dossiers/{did}", json={"status": "in_review", "meta": {"applicant": "Demo S.A."}}).json()["meta"]["applicant"] == "Demo S.A."
    assert client.delete(f"/api/dossiers/{did}/records/{new['id']}").json()["deleted"]


def test_materialised_zip_feeds_intake(client):
    d = _demo(client)
    rec = next(r for r in d["record_list"] if r["section"] == "7.6")
    client.put(f"/api/dossiers/{d['id']}/records/{rec['id']}", json={"text": "Edited genotoxicity summary."})
    z = client.get(f"/api/dossiers/{d['id']}/export?format=zip")
    names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    edited = [n for n in names if n.startswith("KEvidence_records/")]
    assert len(edited) == 1 and "7.6" in edited[0]
    assert sum(1 for n in names if n.endswith(".pdf")) == 15
    r = client.post("/api/dossier/intake", files=[("files", ("dossier.zip", z.content, "application/zip"))],
                    data={"domain": "feed", "overrides": json.dumps({"applicant": "Typed In Dossier S.A."})})
    assert r.status_code == 200, r.text
    f = r.json()["profile"]["fields"]["applicant"]
    assert f["value"] == "Typed In Dossier S.A." and f["basis"] == "record"


def test_i6z_round_trip(client):
    d = _demo(client)
    rec = d["record_list"][-1]
    client.put(f"/api/dossiers/{d['id']}/records/{rec['id']}", json={"text": "Round <trip> & text", "fields": {"glp": "yes"}})
    i6z = client.get(f"/api/dossiers/{d['id']}/export?format=i6z").content
    zf = zipfile.ZipFile(io.BytesIO(i6z))
    assert "manifest.xml" in zf.namelist()
    manifest = zf.read("manifest.xml").decode()
    assert "iuclid6.echa.europa.eu/namespaces/manifest/v1" in manifest and "not been validated" in manifest
    assert sum(1 for n in zf.namelist() if n.endswith(".i6d")) == d["records"] + 1
    back = _create(client, name="Re-imported", files=[("files", ("x.i6z", i6z, "application/zip"))]).json()["dossier"]
    assert back["records"] == d["records"] and back["files"] == d["files"]
    assert sorted((r["section"], r["name"]) for r in back["record_list"]) == sorted((r["section"], r["name"]) for r in d["record_list"])
    again = next(r for r in back["record_list"] if r["name"] == rec["name"] and r["section"] == rec["section"])
    full = client.get(f"/api/dossiers/{back['id']}/records/{again['id']}").json()
    assert full["text"] == "Round <trip> & text" and full["fields"]["glp"] == "yes"


def test_i6z_from_other_tools_and_hostile_xml():
    doc = b"""<?xml version="1.0"?><i6c:Document xmlns:i6c="http://iuclid6.echa.europa.eu/namespaces/platform-container/v1"
      xmlns:i6m="http://iuclid6.echa.europa.eu/namespaces/platform-metadata/v1"><i6c:PlatformMetadata>
      <i6m:documentType>ENDPOINT_STUDY_RECORD</i6m:documentType><i6m:documentSubType>RepeatedDoseToxicityOral</i6m:documentSubType>
      <i6m:name>90-day rat study</i6m:name></i6c:PlatformMetadata><i6c:Content><X><Guideline>OECD 408</Guideline><Result>NOAEL 1000 mg/kg bw</Result></X></i6c:Content></i6c:Document>"""
    bomb = b"""<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]><r>&b;</r>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.xml", "<manifest/>")
        zf.writestr("a.i6d", doc)
        zf.writestr("b.i6d", bomb)
    out = dm.parse_i6z("ext.i6z", buf.getvalue())
    assert [(r["section"], r["name"]) for r in out["records"]] == [("7.5", "90-day rat study")]
    assert "NOAEL 1000" in out["records"][0]["text"]
    assert any("b.i6d" in n for n in out["notes"])


def test_guidance_uses_dossier(client):
    up = [("files", ("tox.txt", b"Bacterial reverse mutation test, OECD TG 471. The mycoprotein biomass has a crude protein content of 45%.",
                     "text/plain"))]
    d = _create(client, files=up).json()["dossier"]
    assert d["record_list"][0]["section"] == "7.6"
    ev = client.post("/api/guidance-code/releases/nf-2024/evaluate", json={
        "facts": {"category": "microorganism", "qps": False}, "dossier_id": d["id"]}).json()
    gen = next(r for r in ev["requirements"] if r["id"].endswith("8.3-genotox-tier1"))
    assert gen["dossier"]["sections"] == ["7.6"] and gen["dossier"]["located"] is True
    sub = next(r for r in ev["requirements"] if r["id"].endswith("8.4.1-subchronic"))
    assert sub["dossier"]["located"] is False
    sugg = {s["id"]: s for s in ev["dossier"]["suggested_facts"]}
    assert sugg["is_biomass"]["value"] is True and sugg["contains_protein"]["value"] is True
    assert "category" not in sugg  # already answered
    assert sugg["contains_protein"]["evidence"]["snippet"]
    md = client.post("/api/guidance-code/releases/nf-2024/export", json={"format": "md", "scope": "profile",
                                                                          "facts": {}, "dossier_id": d["id"]}).text
    assert "In the dossier (section 7.6)" in md
    assert client.post("/api/guidance-code/releases/nf-2024/evaluate", json={"dossier_id": "nope"}).status_code == 404


def test_release_sections_exist():
    import guidance_code as gc
    rel = gc.load_releases(ROOT / "data" / "guidance-code")["nf-2024"]
    assert set(rel["data_sections"].values()) <= set(dm.SECTIONS)

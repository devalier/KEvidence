"""Deployment guards: code and bundled data stay together, and the running version is visible."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_health_reports_version_and_guidance(anon_client):
    import server
    h = anon_client.get("/api/health").json()
    assert h["version"] == server.CODE_VERSION
    assert h["guidance_releases"] >= 1


def test_home_defaults_to_code_directory():
    import server
    assert server.CODE_DIR == ROOT


def test_code_version_from_version_file_and_git(tmp_path):
    import server
    assert server.code_version(tmp_path) == "unknown"
    git = tmp_path / ".git"
    (git / "refs/heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "packed-refs").write_text("# pack-refs\n" + "a" * 40 + " refs/heads/main\n")
    assert server.code_version(tmp_path) == "a" * 12
    (git / "refs/heads/main").write_text("b" * 40 + "\n")
    assert server.code_version(tmp_path) == "b" * 12
    (git / "HEAD").write_text("c" * 40 + "\n")  # detached, as deploy/install.sh leaves it
    assert server.code_version(tmp_path) == "c" * 12
    (tmp_path / "VERSION").write_text("v1.2.0\n")
    assert server.code_version(tmp_path) == "v1.2.0"


def _run_check(home: str, tmp_path: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KEVIDENCE_", "APP_URL", "SMTP_", "RESEND_"))}
    env.update(KEVIDENCE_HOME=home, KEVIDENCE_STATE_DIR=str(tmp_path / "state"))
    return subprocess.run([sys.executable, str(ROOT / "server.py"), "--check"], env=env, cwd=tmp_path,
                          capture_output=True, text=True, timeout=300)


def test_missing_bundled_data_stops_start_up(tmp_path):
    (tmp_path / "static").mkdir()
    (tmp_path / "static/index.html").write_text("<!doctype html>")
    r = _run_check(str(tmp_path), tmp_path)
    assert r.returncode != 0
    assert "KEvidence cannot start" in r.stderr and "data/guidance-code" in r.stderr


def test_check_passes_on_the_checkout(tmp_path):
    r = _run_check(str(ROOT), tmp_path)
    assert r.returncode == 0, r.stderr
    assert "OK: configuration and bundled data are complete." in r.stdout
    assert "nf-2024" in r.stdout

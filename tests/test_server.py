"""The HTTP surface, end to end, on a small throwaway repository. No model, no Slack."""

from __future__ import annotations

import os
import subprocess
import time
from datetime import timedelta
from pathlib import Path

import pytest

from incidentpilot.ingest import normalize, resolved_fingerprints
from incidentpilot.models import utcnow

ROOT = Path(__file__).resolve().parents[1]
TOKEN = {"Authorization": "Bearer test-token"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from incidentpilot.server import app

    repo = tmp_path / "repo"
    (repo / "services" / "ledger").mkdir(parents=True)
    (repo / "services" / "ledger" / "pool.py").write_text("POOL = 5\n", encoding="utf-8")
    when = (utcnow() - timedelta(hours=1)).isoformat()
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when}
    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "user.name=t", "-c", "user.email=t@e.x", "-c", "commit.gpgsign=false", "-c",
                  "core.hooksPath=", "commit", "-q", "-m", "shrink the ledger connection pool"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, env=env, capture_output=True)
    for name, value in {"REPO": repo, "OUT": tmp_path / "out", "INDEX": tmp_path / "rb.db",
                        "STATE": tmp_path / "state.json", "TELEMETRY": tmp_path / "telemetry.db", "WEBHOOK_TOKEN": "test-token",
                        "SLACK_POST": "0", "PROMETHEUS": ""}.items():
        monkeypatch.setenv(f"INCIDENTPILOT_{name}", str(value))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    with TestClient(app) as test_client:
        yield test_client


def firing(service="ledger", name="PoolExhausted", status="firing") -> dict:
    return {"status": status, "fingerprint": f"{service}-{name}",
            "labels": {"alertname": name, "service": service, "severity": "critical", "error_rate": "0.2"},
            "annotations": {"summary": f"{service} connection pool exhausted"},
            "startsAt": utcnow().isoformat()}


def when_diagnosed(client) -> list[dict]:
    """The incidents, once the first has a verdict. The watch thread may have got to it first."""
    for _ in range(100):
        listed = client.get("/incidents", headers=TOKEN).json()["incidents"]
        if listed and listed[0]["verdict"]:
            break
        time.sleep(0.1)
    return listed


def test_an_outage_from_first_alert_to_feedback(client):
    body = {"status": "firing", "alerts": [firing(), firing("payments-worker", "Errors")]}
    response = client.post("/alerts", json=body, headers=TOKEN)
    assert response.status_code == 202
    actions = [i["action"] for i in response.json()["incidents"]]
    ids = {i["incident_id"] for i in response.json()["incidents"]}
    assert actions == ["opened", "joined"] and len(ids) == 1

    incident_id = ids.pop()
    listed = when_diagnosed(client)
    assert [i["id"] for i in listed] == [incident_id]
    assert listed[0]["service"] == "ledger" and listed[0]["diagnoses"] == 1
    sha = listed[0]["verdict"]["offending_sha"]
    assert sha and listed[0]["verdict"]["source"] == "heuristic"
    assert sha[:10] in client.get(f"/incidents/{incident_id}", headers=TOKEN).text

    done = client.post(f"/incidents/{incident_id}/feedback", json={"verdict": "confirmed"}, headers=TOKEN)
    assert done.status_code == 200 and sha[:10] in " ".join(done.json()["effects"])
    again = client.post(f"/incidents/{incident_id}/feedback", json={"verdict": "wrong"}, headers=TOKEN)
    assert again.status_code == 400

    cleared = {"status": "resolved", "alerts": [firing(status="resolved"),
                                                firing("payments-worker", "Errors", "resolved")]}
    actions = [i["action"] for i in client.post("/alerts", json=cleared, headers=TOKEN).json()["incidents"]]
    assert actions == ["cleared", "resolved"]


def test_metrics_open_an_incident_without_any_alert(client):
    start = utcnow() - timedelta(minutes=200)
    samples = [{"service": "ledger", "metric": "error_rate", "at": (start + timedelta(minutes=i)).isoformat(),
                "value": (0.01 if i < 190 else 0.3) + (i % 3) * 0.0004} for i in range(198)]
    response = client.post("/telemetry", json={"samples": samples}, headers=TOKEN)
    assert response.status_code == 202
    assert [d["service"] for d in response.json()["declared"]] == ["ledger"]
    incident = when_diagnosed(client)[0]
    assert incident["service"] == "ledger" and incident["severity"] == "sev1" and incident["verdict"]


def test_everything_that_changes_or_lists_state_needs_the_token(client):
    for method, path in (("post", "/alerts"), ("post", "/telemetry"), ("get", "/incidents"),
                         ("post", "/incidents/INC-20260810-abcdef/feedback")):
        kwargs = {"json": {"verdict": "wrong"}} if method == "post" else {}
        assert getattr(client, method)(path, **kwargs).status_code == 401, path


@pytest.mark.parametrize("body", [
    {}, {"samples": "x"}, {"samples": [1]}, {"samples": [{"service": "a"}]},
    {"samples": [{"service": "a", "metric": "rps", "value": 1, "at": "2099-01-01T00:00:00Z"}]}])
def test_bad_telemetry_is_refused(client, body):
    assert client.post("/telemetry", json=body, headers=TOKEN).status_code == 400


def test_reports_cannot_be_used_to_read_other_files(client, tmp_path):
    (tmp_path / "secret.md").write_text("secret", encoding="utf-8")
    for name in ("..%2Fsecret", "../secret", "secret", "INC-20260810-abcdef%2F..%2F..%2Fsecret"):
        response = client.get(f"/incidents/{name}", headers=TOKEN)
        assert response.status_code == 404 and "secret" != response.text
    assert client.post("/incidents/INC-20260810-abcdef/feedback", json={"verdict": "wrong"},
                       headers=TOKEN).status_code == 404


def test_a_resolved_alert_inside_a_firing_payload_is_not_a_new_incident():
    payload = {"status": "firing", "alerts": [firing(), firing("cart-service", "Slow", "resolved")]}
    assert [a.service for a in normalize(payload)] == ["ledger"]
    assert resolved_fingerprints(payload) == ["cart-service-Slow"]
    generic = {"service": "a", "title": "x", "status": "resolved"}
    assert normalize(generic) == []
    assert resolved_fingerprints(generic) == [normalize({**generic, "status": "firing"})[0].fingerprint]

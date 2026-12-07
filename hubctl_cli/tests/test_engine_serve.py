# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du démon à file de jobs — ``update_serve`` côté moteur (tâche 13
du plan « refonte du système de mise à jour », spec §6 et §8).

Le démon devient mince : HTTP + dispatch uniquement. Chaque job tourne
dans un SOUS-PROCESSUS neuf (``server.engine_spawn`` → ``hubctl engine
run <id>``), l'état vit SUR DISQUE (``~/.config/hubctl/journal/<id>/``) :

- :func:`update_serve.create_job` : refuse un second job tant qu'un
  exécutant est vivant (409), annule les demandes d'attente dépassées du
  même sujet, refuse ce que cette livraison ne gère pas (400) ;
- :func:`update_serve.recover_jobs` : au démarrage et à chaque balayage,
  rattache les jobs coupés — bascule attestée dans le journal → retour
  arrière (jamais un parc à moitié basculé), sinon ``interrupted`` ;
  expiration des attentes à 24 h (spec §8) ;
- l'ouvrier unique lance le plus ancien job exécutable, l'attend SANS
  aucun timeout global (les budgets vivent DANS le job) et balaye ;
- routes ``/jobs*`` (même auth X-Atelier-Token que ``/update/*``) et
  ``GET /health`` qui annonce la version du moteur et l'activité.

Dans ces tests, ``server.engine_spawn`` est un FAUX qui pose lui-même
l'état terminal : le vrai sous-processus écrit son verdict dans le
journal, le démon ne pilote JAMAIS l'état d'un job.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from hubctl_cli import engine_journal as jrn
from hubctl_cli import update_serve as serve

TEST_TOKEN = "tok-test-123"


class _FakeProc:
    """Popen factice : pid inoffensif, sortie immédiate (aucun timeout)."""

    def __init__(self, pid: int) -> None:
        self.pid = pid

    def wait(self, timeout=None) -> int:
        return 0


@pytest.fixture
def server(tmp_path):
    """Serveur update_serve sur port libre, état moteur dans ``tmp_path``,
    ``engine_spawn`` remplacé par un faux qui pose l'état terminal."""
    token_file = tmp_path / "atelier_token"
    token_file.write_text(TEST_TOKEN + "\n", encoding="utf-8")
    srv = serve.build_server(0, token_file,
                             parc_root=tmp_path / "parc",
                             state_file=tmp_path / "update_state.json",
                             log_dir=tmp_path / "logs",
                             state_root=tmp_path)
    pids = iter(range(88_000, 89_000))
    spawned: list[str] = []

    def fake_spawn(job_id: str) -> _FakeProc:
        spawned.append(job_id)
        jrn.set_state(srv.journal_root, job_id, "succeeded",
                      verdict={"reason": "updated", "detail": "fake"})
        return _FakeProc(pid=next(pids))

    srv.engine_spawn = fake_spawn
    srv.spawned = spawned
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    stop = getattr(srv, "_engine_stop", None)
    if stop is not None:
        stop.set()
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def port(server):
    return server.server_address[1]


def _request(port: int, method: str, path: str, *,
             token: str | None = TEST_TOKEN,
             body: dict | None = None) -> tuple[int, dict]:
    headers = {}
    if token is not None:
        headers["X-Atelier-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def _last_job(journal_root) -> dict:
    return jrn.list_jobs(journal_root)[0]


def _backdate(journal_root, job_id: str, *, hours: float) -> None:
    """Repose ``created_at``/``updated_at`` du job dans le passé (tests
    d'expiration — le job.json reste la seule source de vérité)."""
    stamp = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    job = jrn.read_job(journal_root, job_id)
    jrn.write_json_atomic(jrn.job_dir(journal_root, job_id) / "job.json",
                          {**job, "created_at": stamp, "updated_at": stamp})


def _wait_state(port: int, job_id: str, state: str,
                timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    view: dict = {}
    while time.monotonic() < deadline:
        code, view = _request(port, "GET", f"/jobs/{job_id}")
        assert code == 200
        if view.get("state") == state:
            return view
        time.sleep(0.05)
    pytest.fail(f"état {state!r} non atteint en {timeout} s (dernier: {view})")


# ── File série : un seul exécutant vivant à la fois ─────────────────────────


def test_second_job_is_refused_while_a_runner_is_alive(tmp_path, server):
    code, _ = serve.create_job(server.journal_root, kind="hub", subject="hub")
    serve.record_runner(server.journal_root, _last_job(server.journal_root)["id"],
                        pid=os.getpid())
    code2, payload = serve.create_job(server.journal_root, kind="hub", subject="hub")
    assert (code, code2) == (202, 409)
    assert payload["detail"] == "un job est déjà en cours"
    assert payload["job"]["id"] == _last_job(server.journal_root)["id"]


def test_create_job_refuses_unmanaged_kind_or_subject(server):
    code, payload = serve.create_job(server.journal_root, kind="app", subject="monapp")
    assert code == 400
    assert payload == {"erreur": "non géré par cette livraison"}
    code, payload = serve.create_job(server.journal_root, kind="hub", subject="monapp")
    assert code == 400


def test_new_job_cancels_stale_waiting_jobs_of_same_subject(server):
    stale = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, stale["id"], "awaiting_approval")
    work = server.work_root / stale["id"]
    work.mkdir(parents=True)
    (work / "artefact").write_text("x", encoding="utf-8")

    code, payload = serve.create_job(server.journal_root, kind="hub", subject="hub")
    assert code == 202
    assert payload["job"]["id"] != stale["id"]
    # la demande d'attente dépassée du même sujet est annulée, son espace
    # de travail purgé (aucun travail fantôme dans la file)
    assert jrn.read_job(server.journal_root, stale["id"])["state"] == "cancelled"
    assert not work.exists()


# ── Reprise après coupure (spec §8) ─────────────────────────────────────────


def test_recovery_marks_running_job_without_runner(tmp_path, server):
    job = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, job["id"], "running", switch_started=True)
    jrn.append_event(server.journal_root, job["id"], "switch_started")
    assert serve.recover_jobs(server.journal_root) == [job["id"]]
    assert jrn.read_job(server.journal_root, job["id"])["state"] == "rolling_back"


def test_recovery_marks_interrupted_when_no_switch_happened(server):
    job = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, job["id"], "preparing")
    assert serve.recover_jobs(server.journal_root) == [job["id"]]
    final = jrn.read_job(server.journal_root, job["id"])
    assert final["state"] == "interrupted"
    # un exécutant VIVANT n'est jamais touché (le job se termine lui-même)
    serve.record_runner(server.journal_root, job["id"], pid=os.getpid())
    assert serve.recover_jobs(server.journal_root) == []
    assert jrn.read_job(server.journal_root, job["id"])["state"] == "interrupted"


def test_awaiting_job_expires_after_24h(server):
    job = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, job["id"], "awaiting_approval")
    _backdate(server.journal_root, job["id"], hours=25.0)
    work = server.work_root / job["id"]
    work.mkdir(parents=True)
    (work / "artefact").write_text("x", encoding="utf-8")

    assert serve.recover_jobs(server.journal_root) == [job["id"]]
    final = jrn.read_job(server.journal_root, job["id"])
    assert final["state"] == "cancelled"
    assert not work.exists()

    # une attente FRAISE n'expire pas
    fresh = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, fresh["id"], "awaiting_approval")
    assert serve.recover_jobs(server.journal_root) == []
    assert jrn.read_job(server.journal_root, fresh["id"])["state"] == "awaiting_approval"


def test_recovered_rolling_back_job_is_run_by_the_worker(server, port):
    """Après reprise (retour arrière posé par ``recover_jobs``), l'ouvrier
    lance le job ``rolling_back`` : le faux lanceur reçoit son identifiant."""
    job = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, job["id"], "running", switch_started=True)
    jrn.append_event(server.journal_root, job["id"], "switch_started")
    assert serve.recover_jobs(server.journal_root) == [job["id"]]

    stop = serve.start_workers(server)
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and job["id"] not in server.spawned:
            time.sleep(0.05)
        assert job["id"] in server.spawned
        _wait_state(port, job["id"], "succeeded")
    finally:
        stop.set()


# ── L'ouvrier unique : file série, aucun timeout global ─────────────────────


def test_worker_runs_a_queued_job_and_reports_terminal_state(server, port):
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "hub", "subject": "hub"})
    assert code == 202
    job_id = payload["job"]["id"]
    assert payload["job"]["state"] == "queued"

    stop = serve.start_workers(server)
    try:
        view = _wait_state(port, job_id, "succeeded")
        assert view["remedy"] is None
        assert server.spawned == [job_id]
    finally:
        stop.set()


# ── Routes /jobs (même auth que /update/*) ──────────────────────────────────


def test_routes_jobs_crud_and_transitions(server, port):
    # auth : 401 sans jeton (même convention que /update/status)
    code, payload = _request(port, "POST", "/jobs", token=None,
                             body={"kind": "hub", "subject": "hub"})
    assert code == 401 and payload

    # 400 pour un kind non géré par cette livraison
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "app", "subject": "monapp"})
    assert code == 400 and payload["erreur"] == "non géré par cette livraison"

    # création
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "hub", "subject": "hub",
                                   "dry_run": True})
    assert code == 202
    job = payload["job"]
    assert job["state"] == "queued"
    job_id = job["id"]

    # liste + lecture
    code, payload = _request(port, "GET", "/jobs")
    assert code == 200
    assert [item["id"] for item in payload["jobs"]] == [job_id]
    code, view = _request(port, "GET", f"/jobs/{job_id}")
    assert code == 200 and view["request"]["dry_run"] is True

    # 404 identifiant inconnu
    code, payload = _request(port, "GET", "/jobs/20990101-000000-hub-hub-dead")
    assert code == 404

    # événements : job_created (seq 1), puis ?after=… pour le suivi incrémental
    code, payload = _request(port, "GET", f"/jobs/{job_id}/events")
    assert code == 200
    assert [event["seq"] for event in payload["events"]] == [1]
    code, payload = _request(port, "GET", f"/jobs/{job_id}/events?after=1")
    assert code == 200 and payload["events"] == []

    # journal d'une étape : entier puis par offset
    log = server.journal_root / job_id / "logs" / "fetch.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("ligne-1\nligne-2\nligne-3\n", encoding="utf-8")
    code, payload = _request(port, "GET", f"/jobs/{job_id}/log?step=fetch")
    assert code == 200
    assert payload["lines"] == ["ligne-1", "ligne-2", "ligne-3"]
    code, payload = _request(port, "GET", f"/jobs/{job_id}/log?step=fetch&offset=1")
    assert code == 200 and payload["lines"] == ["ligne-2", "ligne-3"]
    code, payload = _request(port, "GET", f"/jobs/{job_id}/log?step=absent")
    assert code == 404

    # approbation : valeurs obligatoires portées par la demande du job
    code, payload = _request(port, "POST", f"/jobs/{job_id}/approve",
                             body={"values": {"BRAND_NEW": "valeur"}})
    assert code == 200
    view = _request(port, "GET", f"/jobs/{job_id}")[1]
    assert view["request"]["approved"] is True
    assert view["request"]["values"] == {"BRAND_NEW": "valeur"}

    # recheck / resume : les drapeaux de reprise
    code, _ = _request(port, "POST", f"/jobs/{job_id}/recheck", body={})
    assert code == 200
    assert _request(port, "GET", f"/jobs/{job_id}")[1]["request"]["recheck"] is True
    code, _ = _request(port, "POST", f"/jobs/{job_id}/resume", body={})
    assert code == 200
    assert _request(port, "GET", f"/jobs/{job_id}")[1]["request"]["resume"] is True

    # remède de l'étape hôte visible dans la vue du job
    jrn.set_state(server.journal_root, job_id, "blocked_host_step")
    view = _request(port, "GET", f"/jobs/{job_id}")[1]
    assert view["remedy"] == "sudo ./install.sh"

    # annulation (hors course) → cancelled
    code, payload = _request(port, "POST", f"/jobs/{job_id}/cancel", body={})
    assert code == 200
    assert _request(port, "GET", f"/jobs/{job_id}")[1]["state"] == "cancelled"

    # 405 : les transitions ne répondent pas en GET
    code, payload = _request(port, "GET", f"/jobs/{job_id}/cancel")
    assert code == 405


def test_cancel_of_running_job_is_409(server, port):
    job = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, job["id"], "running")
    code, payload = _request(port, "POST", f"/jobs/{job['id']}/cancel", body={})
    assert code == 409
    assert jrn.read_job(server.journal_root, job["id"])["state"] == "running"


# ── /health annonce le moteur, /repair cède devant un job vivant ────────────


def test_health_advertises_engine_version(server, port):
    body = _request(port, "GET", "/health")[1]
    assert body["ok"] is True and re.match(r"\d+\.\d+\.\d+", body["engine"])
    assert body["service"] == "update-agent"
    assert body["job_active"] is False  # aucun exécutant vivant


def test_start_repair_refused_while_a_runner_is_alive(server, port):
    job = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    serve.record_runner(server.journal_root, job["id"], pid=os.getpid())
    assert _request(port, "GET", "/health")[1]["job_active"] is True
    code, payload = _request(port, "POST", "/repair/run")
    assert code == 409
    assert payload["job"]["id"] == job["id"]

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
  ``GET /health`` qui annonce la version du moteur et l'activité ;
- jobs ``kind=app`` (Livraison 2, tâche 10) : la soumission porte une demande
  (``mode``, ``identity``, ``values``) fusionnée avec les drapeaux ; un job
  ``hub`` garde une demande strictement inchangée (seuls les drapeaux) ;
- réglage « Source » (livraison 3, tâche 2) : ``GET /source`` et
  ``PUT /source`` — le Hub ne peut pas écrire sur l'hôte, le démon écrit le
  PAT dans son fichier 0600 sans jamais le journaliser ni le rendre ;
- ``GET /jobs?compact=1`` (vues sans ``log_tail``) et ``?active=1`` (états
  non terminaux seuls), combinables : le miroir du Hub les interroge toutes
  les 2 s, le garde-fou atelier y lit les jobs actifs.

Dans ces tests, ``server.engine_spawn`` est un FAUX qui pose lui-même
l'état terminal : le vrai sous-processus écrit son verdict dans le
journal, le démon ne pilote JAMAIS l'état d'un job.
"""
import errno
import json
import logging
import os
import re
import threading
import types
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from hubctl_cli import engine_journal as jrn
from hubctl_cli import update_serve as serve

TEST_TOKEN = "tok-test-123"
# Faux jeton de test (préfixe réel + caractère répété : forme reconnue par la
# garde du journal, valeur invraisemblable) et hôte de domaine réservé.
_FAKE_TOKEN = "ghp_" + "A1" * 18
# Identité d'une app fictive, telle que la CLI la résout à la soumission.
_APP_IDENTITY = {"folder": "monapp", "compose_project": "monapp",
                 "remote_url": "https://example.invalid/org/monapp.git",
                 "app_slug": "monapp", "path": "/opt/parc/APPS/monapp"}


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
    code, raw = _raw_request(port, method, path, token=token, body=body)
    return code, json.loads(raw)


def _raw_request(port: int, method: str, path: str, *,
                 token: str | None = TEST_TOKEN,
                 body=None) -> tuple[int, str]:
    """La réponse BRUTE (le texte du corps) : de quoi chercher un secret
    jusque dans ce que le démon rend, pas seulement dans son JSON décodé.
    ``body`` : dict sérialisé en JSON, ou octets tels quels (corps mal
    formé)."""
    headers = {}
    if token is not None:
        headers["X-Atelier-Token"] = token
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")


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
    code, payload = serve.create_job(server.journal_root, kind="autre", subject="monapp")
    assert code == 400
    assert payload == {"erreur": "non géré par cette livraison"}
    code, payload = serve.create_job(server.journal_root, kind="hub", subject="monapp")
    assert code == 400


# ── Jobs kind=app : soumission, fusion de la demande, garde secrets ─────────


def test_app_job_is_accepted_and_queued(tmp_path, server):
    code, payload = serve.create_job(server.journal_root, kind="app", subject="monapp",
                                     request={"mode": "update", "identity": {"folder": "monapp"}})
    assert code == 202 and payload["job"]["kind"] == "app"
    # en file, pris par la sélection de l'ouvrier (RUNNABLE_STATES inchangé) ;
    # la demande voyage complète dans job.json, drapeaux compris
    job = payload["job"]
    assert job["state"] == "queued" and job["subject"] == "monapp"
    assert job["id"].count("-app-monapp-") == 1
    assert job["request"] == {"mode": "update", "identity": {"folder": "monapp"},
                              "dry_run": False, "auto_approve": False}
    assert jrn.read_job(server.journal_root, job["id"])["request"] == job["request"]
    assert serve._next_runnable_job(server.journal_root)["id"] == job["id"]


def test_app_job_without_subject_is_refused(tmp_path, server):
    assert serve.create_job(server.journal_root, kind="app", subject="")[0] == 400
    assert serve.create_job(server.journal_root, kind="app", subject="hub")[0] == 400
    assert jrn.list_jobs(server.journal_root) == []  # rien d'écrit
    # le refus dit pourquoi (un sujet d'app manque), ce n'est pas « non géré »
    payload = serve.create_job(server.journal_root, kind="app", subject="")[1]
    assert "subject" in payload["erreur"]


@pytest.mark.parametrize("subject", ["mon/app", "mon\\app", None, 5, ["monapp"]])
def test_app_job_with_invalid_subject_is_refused(server, subject):
    """Le sujet sert de nom de dossier au journal : un séparateur de chemin
    est refusé proprement (400, pas en 500 depuis ``job_dir``), de même
    qu'un sujet qui n'est pas une chaîne (la route en force déjà le type)."""
    code, payload = serve.create_job(server.journal_root, kind="app", subject=subject)
    assert code == 400 and "subject" in payload["erreur"]
    assert jrn.list_jobs(server.journal_root) == []


def test_app_job_flags_are_stored_after_the_request(server):
    """Les drapeaux explicites font foi sur toute clé homonyme de la demande
    (un ``auto_approve`` embarqué ne contourne pas l'argument, défaut False)
    — rangés au premier niveau de la demande, comme ``_is_runnable`` et
    ``execute`` les lisent."""
    code, payload = serve.create_job(
        server.journal_root, kind="app", subject="monapp",
        request={"mode": "update", "auto_approve": True, "dry_run": False},
        dry_run=True, auto_approve=False)
    assert code == 202
    assert payload["job"]["request"] == {"mode": "update", "dry_run": True,
                                         "auto_approve": False}


def test_app_job_does_not_show_in_legacy_view(server, port):
    """L'interface legacy (GET /update/job) ne lit que les jobs ``hub`` : un
    job d'app en file la laisse à l'état neutre."""
    code, _ = serve.create_job(server.journal_root, kind="app", subject="monapp",
                               request={"mode": "update", "identity": _APP_IDENTITY})
    assert code == 202
    assert _request(port, "GET", "/update/job")[1] == {"state": "idle"}


def test_route_app_job_carries_mode_identity_values(server, port):
    """Un body d'app par la route HTTP réelle : 202, job ``kind="app"`` dont
    la demande porte mode/identity/values tels qu'envoyés, plus les drapeaux."""
    body = {"kind": "app", "subject": "monapp", "mode": "install",
            "identity": _APP_IDENTITY,
            "values": {"APP_NAME": "Mon app", "API_PORT": "9101"},
            "dry_run": True}
    code, payload = _request(port, "POST", "/jobs", body=body)
    assert code == 202, payload
    job = payload["job"]
    assert job["kind"] == "app" and job["subject"] == "monapp"
    assert job["state"] == "queued"
    expected = {"mode": "install", "identity": _APP_IDENTITY,
                "values": {"APP_NAME": "Mon app", "API_PORT": "9101"},
                "dry_run": True, "auto_approve": False}
    assert job["request"] == expected
    # relu du disque (source de vérité) : identique, par la route et le journal
    assert _request(port, "GET", f"/jobs/{job['id']}")[1]["request"] == expected
    assert jrn.read_job(server.journal_root, job["id"])["request"] == expected


def test_route_app_job_mode_defaults_to_update(server, port):
    """``mode`` absent → ``update`` ; ``identity``/``values`` absents ne sont
    pas inventés."""
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "app", "subject": "monapp",
                                   "identity": {"folder": "monapp"}})
    assert code == 202, payload
    assert payload["job"]["request"] == {
        "mode": "update", "identity": {"folder": "monapp"},
        "dry_run": False, "auto_approve": False}


@pytest.mark.parametrize("mode", ["zap", "", None, 3, ["update"]])
def test_route_rejects_unknown_mode(server, port, mode):
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "app", "subject": "monapp", "mode": mode})
    assert code == 400
    assert "mode" in payload["erreur"]
    assert jrn.list_jobs(server.journal_root) == []  # rien d'écrit


@pytest.mark.parametrize("champ", [
    {"identity": "monapp"}, {"identity": ["monapp"]}, {"identity": None},
    {"values": "x"}, {"values": {"API_PORT": 9101}}, {"values": {"NOTE": None}},
    {"values": None},
])
def test_route_rejects_malformed_identity_or_values(server, port, champ):
    """``identity`` doit être un objet, ``values`` un objet de chaînes :
    sinon 400 (jamais un job qui échouerait plus loin dans le sous-processus)."""
    champ_nom = next(iter(champ))
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "app", "subject": "monapp", **champ})
    assert code == 400
    assert champ_nom in payload["erreur"]
    assert jrn.list_jobs(server.journal_root) == []


def test_route_refuses_secret_in_app_request_before_any_write(server, port):
    """La garde du journal s'applique à la soumission HTTP : 400 (pas 500),
    la valeur sensible n'est jamais recopiée, et RIEN n'est écrit ni annulé
    (une demande d'attente du même sujet survit au refus)."""
    stale = jrn.create_job(server.journal_root, kind="app", subject="monapp",
                           request={})
    jrn.set_state(server.journal_root, stale["id"], "awaiting_approval")
    for body in ({"values": {"POSTGRES_PASSWORD": "chut-ne-pas-echo"}},
                 {"identity": {"note": _FAKE_TOKEN}},
                 {"identity": {"remote_url": "https://us3r:chut-ne-pas-echo@example.invalid/x"}}):
        code, payload = _request(port, "POST", "/jobs",
                                 body={"kind": "app", "subject": "monapp", **body})
        assert code == 400, payload
        assert "chut-ne-pas-echo" not in payload["erreur"]
        assert _FAKE_TOKEN not in payload["erreur"] and "us3r" not in payload["erreur"]
        assert "~/.config/hubctl" in payload["erreur"]
    assert [job["id"] for job in jrn.list_jobs(server.journal_root)] == [stale["id"]]
    assert jrn.read_job(server.journal_root, stale["id"])["state"] == "awaiting_approval"


def test_route_hub_job_with_original_body_is_unchanged(server, port):
    """Régression : le body d'origine (interface de la livraison 1) donne
    EXACTEMENT le même job qu'avant — seuls les drapeaux dans la demande —
    et l'ouvrier, inchangé, le mène à son terme."""
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "hub", "subject": "hub"})
    assert code == 202
    job = payload["job"]
    assert job["kind"] == "hub" and job["state"] == "queued"
    assert job["id"].count("-hub-hub-") == 1
    assert job["request"] == {"dry_run": False, "auto_approve": False}
    assert jrn.read_job(server.journal_root, job["id"])["request"] == {"dry_run": False, "auto_approve": False}
    assert _request(port, "GET", "/update/job")[1]["state"] == "running"

    stop = serve.start_workers(server)
    try:
        view = _wait_state(port, job["id"], "succeeded")
    finally:
        stop.set()
    assert view["kind"] == "hub" and view["request"] == {"dry_run": False, "auto_approve": False}
    assert _request(port, "GET", "/update/job")[1]["state"] == "success"

    # même body avec les drapeaux : portés tels quels, rien d'autre
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "hub", "subject": "hub",
                                   "dry_run": True, "auto_approve": True})
    assert code == 202
    assert payload["job"]["request"] == {"dry_run": True, "auto_approve": True}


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
                             body={"kind": "autre", "subject": "monapp"})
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

    # recheck / resume : les drapeaux de reprise, acceptés dans LEUR état
    # d'attente (ailleurs : 409 — test_resume_refused_outside_interrupted
    # et test_recheck_refused_outside_blocked_host_step)
    jrn.set_state(server.journal_root, job_id, "blocked_host_step")
    code, _ = _request(port, "POST", f"/jobs/{job_id}/recheck", body={})
    assert code == 200
    assert _request(port, "GET", f"/jobs/{job_id}")[1]["request"]["recheck"] is True
    jrn.set_state(server.journal_root, job_id, "interrupted")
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


# ── Reprise et recontrôle : refusés hors de leur état d'attente ─────────────
# Les drapeaux resume et recheck sont consommés UNE fois, par le job, au
# moment de reprendre. Posés hors de leur état d'attente, ils resteraient
# sans consommateur jusqu'à la prochaine interruption du job — un double
# clic dans la fenêtre de consommation en posait un périmé.


@pytest.mark.parametrize("state", [
    "queued", "running", "awaiting_approval", "blocked_host_step", "succeeded"])
def test_resume_refused_outside_interrupted(server, port, state):
    """POST /jobs/<id>/resume hors de ``interrupted`` → 409 : le détail dit
    l'état courant et l'état attendu (forme du 409 de cancel) ; rien n'est
    écrit — ni l'état, ni le drapeau."""
    job = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, job["id"], state)
    code, payload = _request(port, "POST", f"/jobs/{job['id']}/resume", body={})
    assert code == 409
    assert payload["detail"] == (f"job en {state} : reprise impossible — "
                                 "le job doit être en interrupted")
    stored = jrn.read_job(server.journal_root, job["id"])
    assert (stored["state"], stored.get("request", {}).get("resume")) == (state, None)


@pytest.mark.parametrize("state", [
    "queued", "running", "awaiting_approval", "interrupted", "succeeded"])
def test_recheck_refused_outside_blocked_host_step(server, port, state):
    """POST /jobs/<id>/recheck hors de ``blocked_host_step`` → 409 : le
    détail dit l'état courant et l'état attendu ; rien n'est écrit."""
    job = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, job["id"], state)
    code, payload = _request(port, "POST", f"/jobs/{job['id']}/recheck", body={})
    assert code == 409
    assert payload["detail"] == (f"job en {state} : recontrôle impossible — "
                                 "le job doit être en blocked_host_step")
    stored = jrn.read_job(server.journal_root, job["id"])
    assert (stored["state"], stored.get("request", {}).get("recheck")) == (state, None)


def test_approve_refuses_token_shaped_value(server, port):
    """L'approbation utilise LA MÊME garde que la soumission (revue I4) : une
    valeur à forme de jeton — GitHub, ou URL avec identifiants — y est
    refusée elle aussi : 400, rien d'écrit, la valeur jamais recopiée."""
    job = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    for values in ({"NOTE": _FAKE_TOKEN},
                   {"LIEN": "https://us3r:chut-ne-pas-echo@example.invalid/x"}):
        code, payload = _request(port, "POST", f"/jobs/{job['id']}/approve",
                                 body={"values": values})
        assert code == 400
        assert _FAKE_TOKEN not in payload["erreur"]
        assert "chut-ne-pas-echo" not in payload["erreur"]
        stored = jrn.read_job(server.journal_root, job["id"]).get("request") or {}
        assert not stored.get("values") and not stored.get("approved")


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


# ── Job annulé ou expiré : les étiquettes de sa préparation sont défaites ─────
# Depuis que les étiquettes de retour arrière sont posées AVANT le build, un
# job en attente laisse :latest sur un build NON APPROUVÉ. L'annuler (clic,
# remplacement par une nouvelle demande, expiration) doit rendre le démon
# dans son état d'avant le job.


def _record_undone(monkeypatch):
    undone = []
    monkeypatch.setattr(serve.engine_tx, "undo_rollback_tags",
                        lambda root, job_id, **kw: undone.append(job_id) or [])
    return undone


def test_new_job_undoes_the_prepare_tags_of_the_waiting_job_it_replaces(server, monkeypatch):
    undone = _record_undone(monkeypatch)
    stale = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, stale["id"], "awaiting_approval")
    code, _payload = serve.create_job(server.journal_root, kind="hub", subject="hub")
    assert code == 202
    assert undone == [stale["id"]]
    assert jrn.read_job(server.journal_root, stale["id"])["state"] == "cancelled"


def test_expired_waiting_job_gets_its_prepare_tags_undone(server, monkeypatch):
    undone = _record_undone(monkeypatch)
    job = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, job["id"], "blocked_host_step")
    _backdate(server.journal_root, job["id"], hours=25.0)
    assert serve.recover_jobs(server.journal_root) == [job["id"]]
    assert undone == [job["id"]]
    assert jrn.read_job(server.journal_root, job["id"])["state"] == "cancelled"


def test_cancel_action_undoes_the_prepare_tags(server, port, monkeypatch):
    undone = _record_undone(monkeypatch)
    job = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, job["id"], "awaiting_approval")
    code, _payload = _request(port, "POST", f"/jobs/{job['id']}/cancel", body={})
    assert code == 200 and undone == [job["id"]]


def test_cancel_of_a_job_that_reached_its_restore_point_touches_no_tag(server, monkeypatch):
    """Un faux pas d'annulation ne doit jamais rendre :latest à l'ancienne
    image pendant que la nouvelle tourne."""
    job = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, job["id"], "running", switch_started=True)
    calls = []
    monkeypatch.setattr(serve.engine_tx, "engine_proc",
                        types.SimpleNamespace(run=lambda cmd, **kw: calls.append(list(cmd))))
    serve._undo_prepare_tags(server.journal_root, job["id"])
    assert calls == []


# ── Réglage « Source » : GET/PUT /source (livraison 3, tâche 2) ──────────────
# Le Hub ne peut pas écrire sur l'hôte : le PAT lui fait écrire le démon, dans
# son fichier 0600 — jamais journalisé, jamais rendu, jamais recopié dans un
# refus. La vue {"url", "pat_set"} dit l'état, pas le jeton.

_PAT = "ghp_" + "x" * 36
_URL = "https://github.com/org/repo.git"


def test_put_source_writes_pat_file_0600(server, tmp_path):
    code, body = serve.put_source(server.journal_root, {"url": _URL, "pat": _PAT})
    assert code == 200 and body == {"url": _URL, "pat_set": True}
    pat = tmp_path / "update_source.pat"
    assert pat.read_text() == _PAT and (pat.stat().st_mode & 0o777) == 0o600


def test_get_source_omits_pat(server, port):
    """La vue ne contient JAMAIS la valeur du PAT — ni dans son JSON, ni
    quelque part du corps brut de la réponse (GET comme PUT)."""
    assert _request(port, "GET", "/source")[1] == {"url": "", "pat_set": False}
    code, raw = _raw_request(port, "PUT", "/source", body={"url": _URL, "pat": _PAT})
    assert code == 200 and json.loads(raw) == {"url": _URL, "pat_set": True}
    assert _PAT not in raw and "ghp_" not in raw
    code, raw = _raw_request(port, "GET", "/source")
    assert code == 200 and json.loads(raw) == {"url": _URL, "pat_set": True}
    assert _PAT not in raw and "ghp_" not in raw


def test_put_source_rejects_url_with_credentials(server, port, tmp_path):
    """Une URL qui n'est pas HTTPS nu (identifiants incorporés, HTTP, vide)
    est refusée AVANT toute écriture — le PAT demandé avec elle n'est pas posé
    — et le refus ne recopie ni l'URL ni ce qu'elle porte."""
    for url in ("https://us3r:chut-ne-pas-echo@github.com/org/repo.git",
                "us3r:chut-ne-pas-echo@github.com:org/repo.git",
                "http://github.com/org/repo.git", ""):
        code, raw = _raw_request(port, "PUT", "/source", body={"url": url, "pat": _PAT})
        assert code == 400, raw
        assert "url" in json.loads(raw)["erreur"]
        assert "chut-ne-pas-echo" not in raw and "us3r" not in raw and _PAT not in raw
    assert not (tmp_path / "update_source.json").exists()
    assert not (tmp_path / "update_source.pat").exists()
    assert _request(port, "GET", "/source")[1] == {"url": "", "pat_set": False}


def test_put_source_rejects_pat_shaped_like_a_url_with_userinfo(server, port):
    """Un jeton qui a la forme d'une URL avec identifiants (l'URL collée à la
    place du PAT) : 400, rien n'est écrit, le secret n'est pas recopié."""
    code, raw = _raw_request(
        port, "PUT", "/source",
        body={"url": _URL, "pat": "https://us3r:chut-ne-pas-echo@github.com/org/repo.git"})
    assert code == 400 and "pat" in json.loads(raw)["erreur"].lower()
    assert "chut-ne-pas-echo" not in raw
    assert _request(port, "GET", "/source")[1] == {"url": "", "pat_set": False}


def test_put_source_empty_pat_removes_file(server, port, tmp_path):
    """``{"pat": ""}`` : plus de PAT (dépôt public) — le fichier disparaît,
    l'URL reste ; déjà absent, ce n'est pas une erreur."""
    _request(port, "PUT", "/source", body={"url": _URL, "pat": _PAT})
    code, body = _request(port, "PUT", "/source", body={"pat": ""})
    assert code == 200 and body == {"url": _URL, "pat_set": False}
    assert not (tmp_path / "update_source.pat").exists()
    assert json.loads((tmp_path / "update_source.json").read_text(encoding="utf-8")) == {"url": _URL}
    assert _request(port, "PUT", "/source", body={"pat": ""})[1] == {"url": _URL, "pat_set": False}


def test_put_source_changes_one_field_and_keeps_the_other(server, port):
    """Chaque champ est indépendant : absent (ou ``null``), il reste tel quel ;
    l'URL rendue est la URL normalisée qui servira au fetch."""
    assert _request(port, "PUT", "/source", body={"pat": _PAT})[1] == {"url": "", "pat_set": True}
    assert _request(port, "PUT", "/source",
                    body={"url": "git@github.com:org/repo.git", "pat": None})[1] == {
        "url": _URL, "pat_set": True}
    assert _request(port, "PUT", "/source", body={})[1] == {"url": _URL, "pat_set": True}
    assert serve.source_view(server.journal_root) == {"url": _URL, "pat_set": True}
    assert _request(port, "GET", "/source")[1] == {"url": _URL, "pat_set": True}


def test_routes_source_need_the_token_and_the_right_method(server, port):
    """Même auth que les autres routes (401 sans jeton, 403 mauvais jeton) ;
    une seule méthode par sens ; un corps mal formé → 400, jamais un 500 — et
    jamais un 500 qui recopierait ce que le corps porte."""
    for method in ("GET", "PUT"):
        assert _request(port, method, "/source", token=None,
                        body={} if method == "PUT" else None)[0] == 401
        assert _request(port, method, "/source", token="faux",
                        body={} if method == "PUT" else None)[0] == 403
    code, payload = _request(port, "POST", "/source", body={"pat": _PAT})
    assert code == 405 and "PUT" in payload["erreur"]
    assert _request(port, "GET", "/source")[1]["pat_set"] is False    # rien écrit
    assert _request(port, "PUT", "/jobs", body={})[0] == 405
    assert _request(port, "PUT", "/jobs/x", body={})[0] == 405
    assert _request(port, "PUT", "/update/status")[0] == 405
    assert _request(port, "PUT", "/update/run")[0] == 405
    assert _request(port, "PUT", "/route/inconnue", body={})[0] == 404
    assert _request(port, "PUT", "/health", token=None)[0] == 405
    for body in (b"{pas du json", b"[1, 2]", b'"une chaine"',   # octets : corps mal formé
                 {"url": 5}, {"pat": ["x"]}, {"url": None, "pat": 7}):
        code, raw = _raw_request(port, "PUT", "/source", body=body)
        assert code == 400, raw
        assert "body JSON invalide" in json.loads(raw)["erreur"]
    assert _request(port, "GET", "/source")[1] == {"url": "", "pat_set": False}


def test_put_source_write_failure_is_a_500_that_leaks_nothing(
        server, monkeypatch, caplog, tmp_path):
    """L'écriture échoue (droits, disque plein) : 500 dit la cause système —
    jamais le message de l'erreur, qui peut porter un chemin, ni le jeton :
    ni dans la réponse, ni au journal."""
    def denied(*_a, **_k):
        raise OSError(errno.EACCES, "Permission non accordée",
                      str(tmp_path / "update_source.pat"))

    monkeypatch.setattr(serve.engine_git, "save_source_config", denied)
    with caplog.at_level(logging.INFO, logger="hubctl_cli.update_serve"):
        code, body = serve.put_source(server.journal_root, {"url": _URL, "pat": _PAT})
    assert code == 500
    assert body == {"erreur": "écriture du réglage de la source impossible "
                              "(Permission non accordée)"}
    assert _PAT not in json.dumps(body) and _PAT not in caplog.text
    assert "update_source.pat" not in body["erreur"]


def test_put_source_unexpected_error_never_raises_nor_echoes(server, monkeypatch):
    """Filet : une erreur imprévue devient un 500 du nom de l'erreur seule —
    même si son message portait le jeton ; rien n'est rendu d'autre."""
    def boom(*_a, **_k):
        raise RuntimeError(f"panne interne avec {_PAT}")

    monkeypatch.setattr(serve.engine_git, "save_source_config", boom)
    assert serve.put_source(server.journal_root, {"pat": _PAT}) == (
        500, {"erreur": "réglage de la source impossible (RuntimeError)"})


def test_put_source_logs_the_change_without_the_pat(server, caplog):
    """Le changement est journalisé (ce qui change) — la valeur du PAT
    jamais : ni posée, ni retirée, ni dans un refus."""
    with caplog.at_level(logging.INFO, logger="hubctl_cli.update_serve"):
        serve.put_source(server.journal_root, {"url": _URL, "pat": _PAT})
        serve.put_source(server.journal_root, {"pat": ""})
        serve.put_source(server.journal_root, {"url": "http://example.invalid/x.git"})
    text = caplog.text
    assert _URL in text and "posé" in text and "retiré" in text   # le changement, dit
    assert _PAT not in text and "ghp_" not in text
    assert caplog.text.count("source des mises à jour") == 2      # le refus ne se journalise pas comme un réglage


# ── Listes de jobs : compactes et actives (livraison 3, tâche 2) ─────────────
# Le miroir du Hub interroge la liste toutes les 2 s : sans ``log_tail``, elle
# ne relit plus 50 journaux par appel ; ``active`` sert au garde-fou atelier.

_NON_TERMINAL = ("queued", "preparing", "awaiting_approval", "blocked_host_step",
                 "running", "rolling_back", "interrupted")
_TERMINAL = ("succeeded", "failed", "rolled_back", "rollback_failed", "cancelled")


def _job_in_state(server, subject: str, state: str) -> dict:
    job = jrn.create_job(server.journal_root, kind="app", subject=subject, request={})
    jrn.set_state(server.journal_root, job["id"], state)
    return job


def test_list_jobs_compact_has_no_log_tail(server, port):
    job = _job_in_state(server, "monapp", "queued")
    log = server.journal_root / job["id"] / "logs" / "runner.log"   # l'étape courante d'un job en file
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("ligne-1\nligne-2\n", encoding="utf-8")

    code, payload = _request(port, "GET", "/jobs")
    assert code == 200
    (full,) = payload["jobs"]
    assert full["log_tail"] == ["ligne-1", "ligne-2"]

    code, payload = _request(port, "GET", "/jobs?compact=1")
    assert code == 200
    (compact,) = payload["jobs"]
    assert "log_tail" not in compact
    assert compact == {key: value for key, value in full.items() if key != "log_tail"}
    assert compact["id"] == job["id"] and compact["state"] == "queued"

    # le détail d'UN job garde son extrait de journal ; un paramètre absent ou
    # autre que 1 ne change rien
    assert _request(port, "GET", f"/jobs/{job['id']}")[1]["log_tail"] == ["ligne-1", "ligne-2"]
    assert "log_tail" in _request(port, "GET", "/jobs?compact=0")[1]["jobs"][0]
    assert "log_tail" in _request(port, "GET", "/jobs?compact=")[1]["jobs"][0]


def test_list_jobs_active_only_returns_non_terminal(server, port):
    """Les douze états du moteur : les sept non terminaux sont listés, les
    cinq terminaux non — et les deux filtres se combinent."""
    ids = {state: _job_in_state(server, f"app-{state}", state)["id"]
           for state in _NON_TERMINAL + _TERMINAL}

    code, payload = _request(port, "GET", "/jobs?active=1")
    assert code == 200
    assert set(item["id"] for item in payload["jobs"]) == {ids[s] for s in _NON_TERMINAL}

    code, payload = _request(port, "GET", "/jobs?active=1&compact=1")
    assert code == 200
    assert set(item["id"] for item in payload["jobs"]) == {ids[s] for s in _NON_TERMINAL}
    assert all("log_tail" not in item for item in payload["jobs"])

    # sans le paramètre (ou à 0) : tous les jobs, du plus récent au plus ancien
    assert len(_request(port, "GET", "/jobs?active=0")[1]["jobs"]) == 12
    code, payload = _request(port, "GET", "/jobs")
    assert len(payload["jobs"]) == 12
    stamps = [item["updated_at"] for item in payload["jobs"]]
    assert stamps == sorted(stamps, reverse=True)

    # un état inconnu compte pour actif : le garde-fou refuse plutôt qu'il ne
    # laisse passer un job qu'il ne sait pas lire
    odd = _job_in_state(server, "app-etrange", "etat-inconnu")
    assert odd["id"] in {item["id"]
                         for item in _request(port, "GET", "/jobs?active=1")[1]["jobs"]}


def test_active_list_sees_an_old_waiting_job_beyond_the_last_fifty(server, port):
    """Un job en attente d'approbation peut dater de plus de 50 jobs. Le
    garde-fou atelier lit ``active=1`` pour savoir si un job vit sur une app :
    le filtre porte sur TOUT le journal, la limite de 50 s'applique après —
    sinon il ne verrait plus l'attente et laisserait démarrer un atelier
    dessus."""
    waiting = _job_in_state(server, "monapp", "awaiting_approval")
    _backdate(server.journal_root, waiting["id"], hours=2)
    for index in range(55):
        _job_in_state(server, f"autre-{index}", "succeeded")

    recent = _request(port, "GET", "/jobs")[1]["jobs"]
    assert len(recent) == 50
    assert waiting["id"] not in {item["id"] for item in recent}

    active = _request(port, "GET", "/jobs?active=1")[1]["jobs"]
    assert [item["id"] for item in active] == [waiting["id"]]


# ── Retour manuel (livraison 4) : la soumission est gardée ───────────────────
# Le Hub (miroir) soumet ``kind=rollback`` avec ``request.restore_of`` : le
# job d'origine de la mise à jour à défaire. Les gardes (job connu, point de
# restauration conservé, sujet sans job actif) répondent AVANT toute écriture.


def _origin_with_restore_point(server, *, kind="hub", subject="hub") -> dict:
    """Un job d'origine (mise à jour réussie) et son point de restauration
    conservé — ``restore/`` complet (manifeste, dump, ``env.bak``), tel que
    ``create_restore_point`` l'écrit pour un vrai job."""
    origin = jrn.create_job(server.journal_root, kind=kind, subject=subject,
                            request={})
    jrn.set_state(server.journal_root, origin["id"], "succeeded")
    restore = server.journal_root / origin["id"] / "restore"
    restore.mkdir(parents=True)
    (restore / "manifest.json").write_text(json.dumps({
        "project": "hub_base", "images": [], "db": {},
        "versions": {"from": "3.100.0", "to": "3.101.0"}}), encoding="utf-8")
    (restore / "env.bak").write_text("CLE=avant\n", encoding="utf-8")
    (restore / "hub_auth.sql").write_text("-- dump de test\n", encoding="utf-8")
    return origin


def test_create_job_refuses_unknown_restore_of(server, port):
    """Un retour manuel sans job d'origine utilisable est refusé AVANT toute
    écriture : ``restore_of`` absent → 400 ; job inconnu → 409 ; job connu
    mais sans point de restauration conservé → 409. Aucun job n'est créé."""
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "rollback", "subject": "hub"})
    assert code == 400 and "restore_of" in payload["erreur"]

    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "rollback", "subject": "hub",
                                   "restore_of": "20990101-000000-hub-hub-dead"})
    assert code == 409 and "inconnu" in payload["detail"]

    nu = jrn.create_job(server.journal_root, kind="hub", subject="hub", request={})
    jrn.set_state(server.journal_root, nu["id"], "succeeded")   # pas de restore/
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "rollback", "subject": "hub",
                                   "restore_of": nu["id"]})
    assert code == 409 and "restauration" in payload["detail"]

    # les refus précèdent toute écriture : le seul job créé est le job nu
    assert [job["id"] for job in jrn.list_jobs(server.journal_root)] == [nu["id"]]


def test_create_job_refuses_dry_run_and_auto_approve_on_rollback(server, port):
    """Un retour manuel n'a ni simulation ni approbation à obtenir (revue
    finale, Important 1) : ``dry_run`` ou ``auto_approve`` à true → 400 AVANT
    toute écriture — jamais une restauration destructive lancée sous un
    drapeau qui affirme le contraire."""
    origin = _origin_with_restore_point(server)
    for drapeau in ("dry_run", "auto_approve"):
        body = {"kind": "rollback", "subject": "hub",
                "restore_of": origin["id"], drapeau: True}
        code, payload = _request(port, "POST", "/jobs", body=body)
        assert code == 400, (drapeau, payload)
        assert "retour manuel" in payload["erreur"]
        assert drapeau in payload["erreur"]
    # rien d'écrit : le seul job du journal est le job d'origine
    assert [job["id"] for job in jrn.list_jobs(server.journal_root)] \
        == [origin["id"]]


def test_create_job_crosschecks_the_origin_subject(server, port):
    """Recoupement du sujet (revue finale, T1-2) : un POST artisanal dont le
    sujet ne correspond pas au job d'origine → 400 — la garde de file (pas
    de job actif du sujet) ne peut plus être contournée par un sujet
    incohérent. Cohérent, le même retour passe."""
    origin = _origin_with_restore_point(server)      # job d'origine du « hub »
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "rollback", "subject": "autre",
                                   "restore_of": origin["id"]})
    assert code == 400 and "ne correspond pas" in payload["erreur"]
    # rien d'écrit : le seul job du journal est le job d'origine
    assert [job["id"] for job in jrn.list_jobs(server.journal_root)] \
        == [origin["id"]]

    # le même retour, au bon sujet : accepté
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "rollback", "subject": "hub",
                                   "restore_of": origin["id"]})
    assert code == 202, payload


def test_create_job_refuses_rollback_of_a_rollback(server, port):
    """Une origine qui n'est pas une mise à jour → 409 (revue finale,
    Minor 2) : un retour ÉCHOUÉ garde sa copie — soumettre « le retour de ce
    retour » conclurait côté Hub un ``rollback_failed`` au remède mensonger ;
    le job d'origine d'un retour manuel est TOUJOURS une mise à jour."""
    echoue = jrn.create_job(server.journal_root, kind="rollback",
                            subject="hub", request={"restore_of": "x"})
    jrn.set_state(server.journal_root, echoue["id"], "rollback_failed")
    restore = server.journal_root / echoue["id"] / "restore"
    restore.mkdir(parents=True)
    (restore / "manifest.json").write_text("{}", encoding="utf-8")
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "rollback", "subject": "hub",
                                   "restore_of": echoue["id"]})
    assert code == 409 and "mise à jour" in payload["detail"]
    # rien de créé : le seul job du journal est le retour échoué
    assert [job["id"] for job in jrn.list_jobs(server.journal_root)] \
        == [echoue["id"]]


def test_create_job_accepts_rollback_with_kept_restore_point(server, port):
    """Un retour manuel dont l'origine existe et garde son point de
    restauration est accepté : job ``queued`` ``kind=rollback`` portant
    ``restore_of`` dans sa demande, pris par la sélection de l'ouvrier."""
    origin = _origin_with_restore_point(server)
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "rollback", "subject": "hub",
                                   "restore_of": origin["id"]})
    assert code == 202, payload
    job = payload["job"]
    assert job["kind"] == "rollback" and job["subject"] == "hub"
    assert job["state"] == "queued" and job["id"].count("-rollback-hub-") == 1
    assert job["request"] == {"restore_of": origin["id"],
                              "dry_run": False, "auto_approve": False}
    assert jrn.read_job(server.journal_root, job["id"])["request"] == job["request"]
    assert serve._next_runnable_job(server.journal_root)["id"] == job["id"]


def test_rollback_job_carries_the_origin_app_identity(server, port):
    """Le payload du job doit tout porter (spec §7-0) : accepté, le retour
    manuel d'une app reprend l'identité du job d'origine dans sa demande —
    la mécanique d'une app lit ``tx.app_dir``/``tx.project`` dessus, à chaque
    reprise aussi (le disque est la source de vérité, jamais la mémoire). Le
    retour d'un Hub n'en porte pas : rien n'est inventé."""
    identité = {"folder": "monapp", "compose_project": "monapp",
                "remote_url": "https://example.invalid/org/monapp.git",
                "app_slug": "monapp", "path": "/opt/parc/APPS/monapp"}
    origin = jrn.create_job(server.journal_root, kind="app", subject="monapp",
                            request={"mode": "update", "identity": identité})
    jrn.set_state(server.journal_root, origin["id"], "succeeded")
    restore = server.journal_root / origin["id"] / "restore"
    restore.mkdir(parents=True)
    (restore / "manifest.json").write_text("{}", encoding="utf-8")
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "rollback", "subject": "monapp",
                                   "restore_of": origin["id"]})
    assert code == 202, payload
    assert payload["job"]["request"]["identity"] == identité

    hub = _hub_origin(server)
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "rollback", "subject": "hub",
                                   "restore_of": hub})
    assert code == 202, payload
    assert "identity" not in payload["job"]["request"]


def _hub_origin(server) -> str:
    """Un job d'origine du Hub avec point de restauration conservé."""
    origin = jrn.create_job(server.journal_root, kind="hub", subject="hub",
                            request={})
    jrn.set_state(server.journal_root, origin["id"], "succeeded")
    restore = server.journal_root / origin["id"] / "restore"
    restore.mkdir(parents=True)
    (restore / "manifest.json").write_text("{}", encoding="utf-8")
    return origin["id"]


def test_create_job_refuses_rollback_while_subject_is_active(server, port):
    """Garde de file (validation L4) : un job ACTIF du sujet — même avec un
    exécutant déjà mort — ferme le retour manuel en 409 (la fenêtre « runner
    mort » est close avant le balayage ``recover_jobs``) ; rien n'est écrit."""
    origin = _origin_with_restore_point(server)
    actif = jrn.create_job(server.journal_root, kind="hub", subject="hub",
                           request={})
    jrn.set_state(server.journal_root, actif["id"], "running")  # aucun runner.pid
    code, payload = _request(port, "POST", "/jobs",
                             body={"kind": "rollback", "subject": "hub",
                                   "restore_of": origin["id"]})
    assert code == 409, payload
    assert payload["job"]["id"] == actif["id"]
    assert {job["id"] for job in jrn.list_jobs(server.journal_root)} \
        == {origin["id"], actif["id"]}          # rien de créé

# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du client CLI du moteur — `hubctl update hub` devient client
(tâche 15 du plan « refonte du système de mise à jour », spec §6, §10, §19).

Les tests HTTP tournent sur un petit serveur `http.server` local (aucun
réseau externe, aucun docker réel) ; les scénarios de l'action utilisent un
faux client programmé (`_FakeClient`) qui respecte le contrat des routes
/jobs (tâche 13). Le PAT ne va jamais dans un journal ni en argv : les tests
de `--set-source` vérifient le mode 0600 et l'absence de la valeur à
l'affichage.
"""
import io
import json
import stat
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import pytest

from hubctl_cli import engine_client as client
from hubctl_cli import engine_proc


# ── Helpers ──────────────────────────────────────────────────────────────────


class _Console:
    """Console de test : accumule le texte imprimé (aucun markup)."""

    def __init__(self):
        self.parts: list[str] = []

    @property
    def text(self) -> str:
        return "\n".join(self.parts)

    def print(self, *args, **kwargs) -> None:
        self.parts.append(" ".join(str(a) for a in args))


def _console() -> _Console:
    return _Console()


_PLAN = {
    "from_version": "3.100.0",
    "to_version": "3.101.0",
    "env": {"added": [], "removed": [], "missing_required": []},
    "host_steps": [],
}


class _FakeClient:
    """Client programmé : le contrat des routes /jobs (tâche 13).

    ``states`` est la suite d'états que :meth:`get_job` servira ; à vide,
    l'état final dérive du plan (étapes hôte → ``blocked_host_step``, sinon
    ``awaiting_approval`` → ``running`` → ``succeeded``). Chaque appel
    d'approbation/création est enregistré.
    """

    def __init__(self, *, plan=None, states=None, create_code: int = 202):
        self.plan = dict(plan or _PLAN)
        if states is None:
            states = (["blocked_host_step"] if self.plan.get("host_steps")
                      else ["awaiting_approval", "running", "succeeded"])
        self._states = list(states)
        self.create_code = create_code
        self.created: dict | None = None
        self.approved = False
        self.approved_values: dict | None = None
        self.cancelled = False

    def create_job(self, kind, subject, *, dry_run=False, auto_approve=False):
        self.created = {"kind": kind, "subject": subject,
                        "dry_run": dry_run, "auto_approve": auto_approve}
        if self.create_code == 409:
            return 409, {"detail": "un job est déjà en cours",
                         "job": {"id": "autre", "state": "running"}}
        return 202, {"job": {"id": "job-1", "state": "queued",
                             "plan": None, "request": {}}}

    def get_job(self, job_id):
        state = self._states.pop(0) if self._states else "succeeded"
        return {"id": job_id, "state": state, "plan": self.plan,
                "request": {},
                "verdict": {"detail": f"verdict : {state}"}}

    def events(self, job_id, *, after=0):
        return [{"seq": after + 1, "type": "state_changed",
                 "state": self._states[0] if self._states else "succeeded",
                 "step": None}]

    def approve(self, job_id, values):
        self.approved = True
        self.approved_values = dict(values)
        return 200, {"id": job_id}

    def recheck(self, job_id):
        return 200, {"id": job_id}

    def cancel(self, job_id):
        self.cancelled = True
        return 200, {"id": job_id}


@contextmanager
def _http_stub(routes: dict, *, status: int = 200):
    """Serveur HTTP local : route → payload JSON ; mémorise headers et body."""
    recorded: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 (API http.server)
            recorded["headers"] = dict(self.headers)
            recorded["path"] = self.path
            self._reply(routes.get(self.path.split("?")[0],
                                   {"erreur": "route inconnue"}))

        def do_POST(self):  # noqa: N802 (API http.server)
            recorded["headers"] = dict(self.headers)
            length = int(self.headers.get("Content-Length") or 0)
            recorded["body"] = (json.loads(self.rfile.read(length))
                                if length else {})
            self._reply(routes.get(self.path, {"erreur": "route inconnue"}))

        def log_message(self, *args):  # silencieux
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield (f"http://127.0.0.1:{server.server_address[1]}", recorded)
    finally:
        server.shutdown()
        server.server_close()


# ── resolve_base_url ─────────────────────────────────────────────────────────


def test_resolve_base_url_picks_first_healthy():
    """Env absente : 127.0.0.1 sondé d'abord, puis la passerelle docker0
    (lue par la commande `docker network inspect` passée par `run` injecté —
    jamais en direct). Le premier candidat dont /health répond gagne."""
    probes: list[str] = []

    def fake_probe(url, **kwargs):
        probes.append(url)
        return {"engine": "x"} if "172.17.0.1" in url else None

    def fake_run(cmd, **kwargs):
        assert cmd[:2] == ["docker", "network"]
        return engine_proc.CmdResult(returncode=0, stdout="172.17.0.1\n")

    assert client.resolve_base_url(environ={}, probe=fake_probe,
                                   run=fake_run) == "http://172.17.0.1:8778"
    assert probes == ["http://127.0.0.1:8778/health",
                      "http://172.17.0.1:8778/health"]


def test_resolve_base_url_none_when_no_daemon():
    """Aucun candidat ne répond → None (jamais d'exception)."""

    def fake_probe(url, **kwargs):
        return None

    def fake_run(cmd, **kwargs):
        return engine_proc.CmdResult(returncode=1, stdout="")

    assert client.resolve_base_url(environ={}, probe=fake_probe,
                                   run=fake_run) is None


def test_resolve_base_url_env_short_circuit():
    """HUBCTL_ENGINE_URL posé : la valeur est prise telle quelle, sans sonde."""

    def fail_probe(url, **kwargs):
        raise AssertionError("l'env explicite ne doit pas être sondée")

    assert client.resolve_base_url(
        environ={"HUBCTL_ENGINE_URL": "http://10.1.2.3:9000"},
        probe=fail_probe, run=fail_probe) == "http://10.1.2.3:9000"


# ── EngineClient ─────────────────────────────────────────────────────────────


def test_legacy_daemon_is_detected_and_explained():
    """Ancien démon (le /health répond sans clé `engine`) → LegacyDaemonError
    avec la consigne de transition (spec §6, §19) — jamais de boucle."""
    with _http_stub({"/health": {"service": "update-agent", "ok": True}}) as (base, _rec):
        with pytest.raises(client.LegacyDaemonError) as excinfo:
            client.EngineClient(base, "t").health()
    assert "systemctl restart hubctl-update" in str(excinfo.value)


def test_client_sends_token_header():
    """Toute route authentifiée porte X-Atelier-Token."""
    with _http_stub({"/jobs": {"job": {"id": "job-1"}}}) as (base, recorded):
        code, _payload = client.EngineClient(base, "secret-token").create_job(
            "hub", "hub")
    assert code in (200, 202)
    assert recorded["headers"].get("X-Atelier-Token") == "secret-token"
    assert recorded["body"] == {"kind": "hub", "subject": "hub",
                                "dry_run": False, "auto_approve": False}


def test_client_raises_engine_error_outside_expected_statuses():
    """404 (job inconnu) → EngineError(status, body), jamais un payload brut."""
    with _http_stub({}, status=404) as (base, _rec):
        with pytest.raises(client.EngineError) as excinfo:
            client.EngineClient(base, "t").get_job("job-inconnu")
    assert excinfo.value.status == 404


# ── action_update_hub_via_engine ─────────────────────────────────────────────


def test_update_hub_submits_and_follows_to_success():
    fake = _FakeClient()
    out = _console()
    assert client.action_update_hub_via_engine(out, client=fake, yes=True) == 0
    assert fake.created == {"kind": "hub", "subject": "hub",
                            "dry_run": False, "auto_approve": False}
    assert fake.approved is True
    assert "3.100.0 → 3.101.0" in out.text


def test_update_hub_dry_run_never_approves_and_waits_verdict():
    fake = _FakeClient(states=["preparing", "succeeded"])
    out = _console()
    assert client.action_update_hub_via_engine(out, client=fake,
                                               dry_run=True) == 0
    assert fake.created["auto_approve"] is True and fake.created["dry_run"] is True
    assert fake.approved is False


@pytest.mark.parametrize("final,expected", [
    ("succeeded", 0), ("rolled_back", 3), ("failed", 1),
])
def test_update_hub_streams_events_and_returns_codes(final, expected):
    """Suivi des événements jusqu'à l'état terminal ; codes 0/3/1."""
    fake = _FakeClient(states=["awaiting_approval", "running", final])
    rc = client.action_update_hub_via_engine(_console(), client=fake, yes=True)
    assert rc == expected
    assert fake.approved is True


def test_update_hub_without_tty_requires_yes():
    """Pas de terminal et pas de --yes → sortie 2 avec message, RIEN
    d'approuvé (l'approbation est un choix explicite)."""
    fake = _FakeClient(plan={"to_version": "3.101.0",
                             "env": {"added": [], "removed": [],
                                     "missing_required": []},
                             "host_steps": []})
    out = _console()
    rc = client.action_update_hub_via_engine(out, client=fake, isatty=lambda: False)
    assert rc == 2 and fake.approved is False
    assert "--yes" in out.text


def test_update_hub_blocked_by_host_step_prints_the_single_remedy():
    """Étapes hôte → la liste et l'UNIQUE consigne `sudo ./install.sh` ;
    aucun autre « sudo » dans la sortie (revue Review Focus 3)."""
    fake = _FakeClient(plan={"to_version": "3.101.0",
                             "env": {"added": [], "removed": [],
                                     "missing_required": []},
                             "host_steps": [{"id": "unit:hubctl-update.service",
                                             "detail": "gabarit modifié"}]})
    out = _console()
    assert client.action_update_hub_via_engine(out, client=fake, yes=True) == 1
    assert "sudo ./install.sh" in out.text
    assert "sudo " not in out.text.replace("sudo ./install.sh", "")
    assert fake.approved is False


def test_missing_values_asked_one_by_one_when_tty(monkeypatch):
    plan = {**_PLAN,
            "env": {"added": [], "removed": [],
                    "missing_required": ["POSTGRES_PASSWORD"]}}
    fake = _FakeClient(plan=plan,
                       states=["awaiting_approval", "running", "succeeded"])
    answers = iter(["s3cret-value"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    rc = client.action_update_hub_via_engine(_console(), client=fake,
                                             yes=True, isatty=lambda: True)
    assert rc == 0
    assert fake.approved_values == {"POSTGRES_PASSWORD": "s3cret-value"}


def test_missing_values_without_tty_fail_with_message():
    plan = {**_PLAN,
            "env": {"added": [], "removed": [],
                    "missing_required": ["POSTGRES_PASSWORD"]}}
    fake = _FakeClient(plan=plan, states=["awaiting_approval"])
    out = _console()
    rc = client.action_update_hub_via_engine(out, client=fake, yes=True,
                                             isatty=lambda: False)
    assert rc == 2 and fake.approved is False
    assert "POSTGRES_PASSWORD" in out.text


def test_update_hub_busy_job_reports_and_returns_1():
    fake = _FakeClient(create_code=409)
    out = _console()
    assert client.action_update_hub_via_engine(out, client=fake, yes=True) == 1
    assert fake.approved is False
    assert "déjà en cours" in out.text


def test_unreachable_daemon_returns_4_with_remedy(monkeypatch):
    """Démon injoignable → message avec la consigne de diagnostic, retour 4."""
    def unreachable():
        raise client.EngineUnreachable("aucun démon n'a répondu")

    monkeypatch.setattr(client, "connect", unreachable)
    out = _console()
    assert client.action_update_hub_via_engine(out, client=None) == 4
    assert "systemctl status hubctl-update" in out.text


def test_legacy_daemon_transition_returns_4_with_restart(monkeypatch):
    """Ancien démon pendant la transition (spec §19) → consigne de
    redémarrage, retour 4 — jamais d'exécution locale parallèle."""
    def legacy():
        raise client.LegacyDaemonError("ancien démon update-agent")

    monkeypatch.setattr(client, "connect", legacy)
    out = _console()
    assert client.action_update_hub_via_engine(out, client=None) == 4
    assert "systemctl restart hubctl-update" in out.text


# ── action_update_source ─────────────────────────────────────────────────────


def test_update_source_writes_pat_mode_600(tmp_path, monkeypatch):
    """`--set-source <url> --set-source-pat-stdin` : update_source.json +
    update_source.pat (0600) sous state_root() ; le PAT n'apparaît JAMAIS
    dans la sortie (pas de journal, pas d'argv)."""
    monkeypatch.setenv("HUBCTL_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("sys.stdin", io.StringIO("ghp_supersecret\n"))
    out = _console()
    assert client.action_update_source(
        out, url="https://github.com/org/meta.git", pat_stdin=True) == 0
    assert json.loads((tmp_path / "update_source.json").read_text()) == {
        "url": "https://github.com/org/meta.git"}
    pat = tmp_path / "update_source.pat"
    assert pat.read_text().strip() == "ghp_supersecret"
    assert stat.S_IMODE(pat.stat().st_mode) == 0o600
    assert "ghp_supersecret" not in out.text


def test_update_source_empty_pat_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HUBCTL_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
    out = _console()
    assert client.action_update_source(out, url="https://x.example/meta.git",
                                       pat_stdin=True) == 1
    assert not (tmp_path / "update_source.pat").exists()


def test_update_source_show_never_prints_the_pat(tmp_path, monkeypatch):
    """`--show-source` : l'URL oui, la valeur du PAT JAMAIS."""
    monkeypatch.setenv("HUBCTL_STATE_DIR", str(tmp_path))
    (tmp_path / "update_source.json").write_text(
        json.dumps({"url": "https://github.com/org/meta.git"}))
    (tmp_path / "update_source.pat").write_text("ghp_secret_value\n")
    out = _console()
    assert client.action_update_source(out, show=True) == 0
    assert "github.com/org/meta.git" in out.text
    assert "ghp_secret_value" not in out.text


# ── Passage de témoin : le démon meurt 5 s juste après un job réussi ─────────
# Constat recette VM 07/12 (scénario F) : une mise à jour qui change le code
# du moteur se termine par le job qui arrête son démon père (systemd le
# relance en ~5 s sur le code neuf) ; le client voyait « démon perdu » et
# rendait 4 pour une mise à jour RÉUSSIE. Le suivi tolère donc une coupure
# courte du démon avant de déclarer la perte.


class _FlakyClient(_FakeClient):
    """``get_job`` lève EngineUnreachable pendant ``outages`` appels
    consécutifs à partir du ``at``-ième (coupure du démon en plein suivi)."""

    def __init__(self, *, at, outages, **kw):
        super().__init__(**kw)
        self.calls = 0
        self.at = at
        self.outages = outages

    def get_job(self, job_id):
        self.calls += 1
        if self.at <= self.calls < self.at + self.outages:
            raise client.EngineUnreachable("démon injoignable (Connection refused)")
        return super().get_job(job_id)


def test_follow_survives_a_short_daemon_outage(monkeypatch):
    monkeypatch.setattr(client, "_POLL_INTERVAL", 0)
    fake = _FlakyClient(at=3, outages=4, states=["awaiting_approval", "running",
                                                 "succeeded"])
    out = _console()
    rc = client.action_update_hub_via_engine(out, client=fake, yes=True)
    assert rc == 0
    assert "démon perdu" not in out.text
    assert "rechargement" in out.text and "verdict : succeeded" in out.text


def test_follow_gives_up_after_the_grace_period(monkeypatch):
    monkeypatch.setattr(client, "_POLL_INTERVAL", 0)
    monkeypatch.setattr(client, "_LOST_GRACE", 0.0)
    fake = _FlakyClient(at=2, outages=10_000,
                        states=["awaiting_approval", "running", "succeeded"])
    out = _console()
    rc = client.action_update_hub_via_engine(out, client=fake, yes=True)
    assert rc == 4 and "démon perdu" in out.text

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
from pathlib import Path
from unittest import mock

import pytest

from hubctl_cli import engine_client as client
from hubctl_cli import engine_journal as jrn
from hubctl_cli import engine_proc


@pytest.fixture(autouse=True)
def _no_real_engine(monkeypatch):
    """Aucun test de ce fichier ne parle à un démon réel ni à Docker : la
    découverte du démon (``connect``, son exécuteur et sa sonde) et
    l'exécuteur du moteur lèvent, sauf si le test leur substitue un faux
    client ou un exécuteur injecté. Le parc de développement peut avoir un
    démon vivant, avec un jeton lisible sur disque — jamais touché."""
    def fail(*_a, **_k):
        raise AssertionError("rien de réel dans les tests — substituez un espion")

    monkeypatch.setattr(client, "connect", fail)
    monkeypatch.setattr(engine_proc, "run", fail)
    monkeypatch.setattr(engine_proc, "probe_json", fail)


# ── Garde : rien de réel dans ces tests ──────────────────────────────────────


def test_no_real_engine_guard_is_active(monkeypatch, tmp_path):
    """La garde autouse de ce fichier est en place : sans substitution, un
    appel réel à la découverte du démon ou à l'exécuteur du moteur lève —
    jamais le démon vivant du parc de développement (jeton lisible sur
    disque), jamais Docker.

    Le test reste inoffensif si la garde manquait : la découverte s'arrête
    avant toute sonde (``resolve_base_url`` ne renvoie aucun candidat) et la
    commande est ``true``."""
    def no_candidate(**_kw):
        return None
    monkeypatch.setattr(client, "resolve_base_url", no_candidate)

    with pytest.raises(AssertionError, match="rien de réel"):
        client.connect()
    with pytest.raises(AssertionError, match="rien de réel"):
        engine_proc.run(["true"], log_path=tmp_path / "run.log")


def test_resolve_base_url_reads_executor_and_probe_at_call_time(monkeypatch):
    """``resolve_base_url`` lit son exécuteur et sa sonde À L'APPEL : sans
    exécuteur injecté, la garde l'atteint — un appel nu ne touche ni Docker
    ni un démon. (Défauts capturés à la définition, il passerait outre.)

    Filets du test : une régression ne lancerait ni sous-processus ni
    requête — ``Popen`` et ``urlopen`` sont refusés."""
    def refuse(*_a, **_k):
        raise AssertionError("appel réel non substitué")

    monkeypatch.setattr("subprocess.Popen", refuse)
    monkeypatch.setattr("urllib.request.urlopen", refuse)
    with pytest.raises(AssertionError, match="rien de réel"):
        client.resolve_base_url(environ={})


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

# Identité d'une app fictive telle que la CLI la résout (dossier ≠ slug).
_IDENTITY = {"folder": "Mon_App", "compose_project": "monapp",
             "remote_url": "https://exemple.test/org/monapp.git",
             "app_slug": "monapp", "path": "/parc/APPS/Mon_App"}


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


# ── Jobs d'app (tâche 12, livraison 2) ───────────────────────────────────────


def _app_plan() -> dict:
    """Plan d'app factice complet : la forme que le moteur attache au job à
    l'approbation — versions, identité résolue par la CLI, socle (pin →
    résolu), fusion du ``.env``, étapes hôte, avertissements."""
    return {
        "kind": "app", "subject": "monapp",
        "from_version": "4.10.0", "to_version": "4.11.0",
        "target_sha": "c" * 40,
        "source_url": _IDENTITY["remote_url"],
        "identity": dict(_IDENTITY),
        "socle": {"pin": "2.46.0", "resolved": "2.46.0"},
        "env": {"added": ["NEW_KEY"], "removed": ["OLD_KEY"],
                "missing_required": []},
        "host_steps": [],
        "warnings": [],
    }


class _SpyClient(_FakeClient):
    """Client espion d'un job : ``created`` est la LISTE des demandes reçues
    par ``create_job`` (``request`` compris), ``approvals`` celle des valeurs
    d'approbation. Le contrat des routes est celui de :class:`_FakeClient` ;
    avec ``guard=True``, la soumission et l'approbation appliquent la VRAIE
    garde secrets du démon (un secret dans la demande → 400 ``{"erreur": …}``,
    comme POST /jobs et POST /jobs/<id>/approve)."""

    def __init__(self, *, guard: bool = False, **kw):
        super().__init__(**kw)
        self.created: list[dict] = []       # écrase le dict du parent
        self.approvals: list[dict] = []
        self.guard = guard

    def _refuse(self, payload: dict) -> None:
        if self.guard:
            try:
                jrn._refuse_secrets(payload)
            except ValueError as error:
                raise client.EngineError(400, {"erreur": str(error)}) from None

    def create_job(self, kind, subject, *, dry_run=False, auto_approve=False,
                   request=None):
        # pas de délégation : le parent réassignerait ``created`` (dict)
        self.created.append({"kind": kind, "subject": subject,
                             "dry_run": dry_run, "auto_approve": auto_approve,
                             "request": request})
        self._refuse(dict(request or {}))
        if self.create_code == 409:
            return 409, {"detail": "un job est déjà en cours",
                         "job": {"id": "autre", "state": "running"}}
        return 202, {"job": {"id": "job-1", "state": "queued",
                             "plan": None, "request": {}}}

    def approve(self, job_id, values):
        self.approvals.append(dict(values))
        self._refuse({"values": dict(values)})     # comme POST /jobs/<id>/approve
        return super().approve(job_id, values)


def _fake_client(plan: dict | None = None, **kw) -> _SpyClient:
    """Client espion servant ``plan`` (défaut : un plan d'app) ; à vide, les
    états mènent à ``awaiting_approval`` → ``running`` → ``succeeded``."""
    return _SpyClient(plan=plan if plan is not None else _app_plan(), **kw)


_APP_REQUEST = {"mode": "update", "identity": dict(_IDENTITY)}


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


def test_create_job_sends_app_request_at_top_level():
    """Job d'app (tâche 12, livraison 2) : les clés de ``request``
    (``mode``, ``identity``) partent AU PREMIER NIVEAU du corps de
    POST /jobs, comme la route les lit — jamais imbriquées sous ``request``."""
    with _http_stub({"/jobs": {"job": {"id": "job-1"}}}) as (base, recorded):
        code, _payload = client.EngineClient(base, "t").create_job(
            "app", "monapp", request={"mode": "update", "identity": _IDENTITY})
    assert code in (200, 202)
    assert recorded["body"] == {"kind": "app", "subject": "monapp",
                                "dry_run": False, "auto_approve": False,
                                "mode": "update", "identity": _IDENTITY}


def test_create_job_flags_win_over_homonymous_request_keys():
    """``dry_run``/``auto_approve`` explicites font foi sur toute clé homonyme
    de ``request`` — même règle que le démon (les drapeaux gagnent)."""
    with _http_stub({"/jobs": {"job": {"id": "job-1"}}}) as (base, recorded):
        client.EngineClient(base, "t").create_job(
            "app", "monapp", dry_run=True,
            request={"mode": "update", "dry_run": False, "kind": "hub"})
    assert recorded["body"]["dry_run"] is True
    assert recorded["body"]["kind"] == "app" and recorded["body"]["subject"] == "monapp"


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


def test_409_with_daemon_detail_without_job_shows_the_detail():
    """409 non-busy (``detail`` du démon SANS ``job`` — origine inconnue,
    point purgé, cycle de réparation…) : le message PRÉCIS du démon fait
    foi, pas le générique « un job est déjà en cours » — lequel reste
    réservé au 409 busy (payload avec ``job``), à l'octet près."""
    class _NonBusy(_FakeClient):
        def create_job(self, kind, subject, *, dry_run=False,
                       auto_approve=False):
            self.created = {"kind": kind, "subject": subject,
                            "dry_run": dry_run, "auto_approve": auto_approve}
            return 409, {"detail": "point de restauration purgé"}

    fake = _NonBusy()
    out = _console()
    assert client.submit_and_follow(out, fake, kind="hub", subject="hub",
                                    request=None, dry_run=False,
                                    yes=True) == 1
    assert fake.approved is False
    assert "point de restauration purgé" in out.text
    assert "déjà en cours" not in out.text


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
    assert not (tmp_path / "update_source.json").exists()  # stdin lu AVANT : rien à moitié posé


@pytest.mark.parametrize("bad", [
    "http://us3r:jeton@host/repo.git",       # identifiants + pas HTTPS
    "https://us3r:jeton@host/repo.git",      # identifiants incorporés
    "http://host/repo.git",                  # jamais du HTTP : un PAT n'y voyage pas
])
def test_update_source_refuses_bad_url_and_writes_nothing(
        tmp_path, monkeypatch, bad):
    """Revue F1 : la CLI délègue à save_source_config, les contrôles du
    démon s'appliquent — une URL refusée (identifiants incorporés, HTTP)
    donne une erreur claire qui ne recopie JAMAIS la valeur (elle peut
    porter un jeton), et AUCUN fichier n'est écrit, pas même un reste."""
    monkeypatch.setenv("HUBCTL_STATE_DIR", str(tmp_path))
    out = _console()
    assert client.action_update_source(out, url=bad) == 1
    assert out.text.strip().startswith("✗")
    assert bad not in out.text and "us3r" not in out.text
    assert list(tmp_path.iterdir()) == []


def test_update_source_writes_exactly_what_put_source_writes(
        tmp_path, monkeypatch):
    """Parité CLI/démon (revue F1) : ``--set-source`` + PAT par stdin écrit —
    octets et modes — EXACTEMENT ce que ``PUT /source`` écrirait : les deux
    passent par ``save_source_config`` (le démon l'appelle depuis
    ``put_source``), la CLI ne garde aucun code d'écriture propre."""
    from hubctl_cli import engine_git as git

    monkeypatch.setenv("HUBCTL_STATE_DIR", str(tmp_path))
    monkeypatch.setattr("sys.stdin", io.StringIO("ghp_supersecret\n"))
    out = _console()
    url = "https://github.com/org/repo.git"
    assert client.action_update_source(out, url=url, pat_stdin=True) == 0
    cli = {path.name: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
           for path in tmp_path.iterdir()}
    assert cli["update_source.pat"][1] == 0o600
    assert json.loads(cli["update_source.json"][0].decode()) == {"url": url}

    for path in tmp_path.iterdir():
        path.unlink()
    git.save_source_config(tmp_path, url=url, pat="ghp_supersecret")
    demon = {path.name: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
             for path in tmp_path.iterdir()}
    assert cli == demon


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


# ── submit_and_follow : suivi générique d'un job (tâche 12, livraison 2) ─────
# Le Hub et les apps suivent le même chemin : soumission, plan, confirmation,
# approbation, événements, codes 0/1/2/3/4. Seuls changent la demande et le
# formateur du plan.


def test_update_app_dispatches_to_engine():
    """Un job d'app se soumet avec sa demande (``mode``, ``identity``) au
    premier niveau et se suit jusqu'au verdict — même chemin que le Hub."""
    fake = _fake_client(plan=_app_plan())                 # espion create_job
    out = _console()
    rc = client.submit_and_follow(out, fake, kind="app", subject="monapp",
                                  request={"mode": "update", "identity": {}},
                                  dry_run=False, yes=True, isatty=lambda: False)
    assert rc == 0 and fake.created[0]["kind"] == "app"
    assert fake.created[0] == {"kind": "app", "subject": "monapp",
                               "dry_run": False, "auto_approve": False,
                               "request": {"mode": "update", "identity": {}}}
    assert fake.approved is True


def test_submit_and_follow_passes_request_to_create_job():
    """La demande reçoit ``dry_run``→``auto_approve`` comme le Hub : un
    dry-run n'attend jamais d'approbation."""
    fake = _fake_client(states=["preparing", "succeeded"])
    out = _console()
    rc = client.submit_and_follow(out, fake, kind="app", subject="monapp",
                                  request={"mode": "update"},
                                  dry_run=True, yes=False, isatty=lambda: False)
    assert rc == 0
    assert fake.created == [{"kind": "app", "subject": "monapp",
                             "dry_run": True, "auto_approve": True,
                             "request": {"mode": "update"}}]
    assert fake.approved is False and "(dry-run" in out.text


def test_submit_and_follow_without_request_keeps_hub_body():
    """``request=None`` : create_job est appelé SANS le mot-clé ``request``
    (les clients de la livraison 1 n'en veulent pas) — corps Hub inchangé."""
    seen: dict = {}

    class _HubOnlyClient(_FakeClient):
        """N'accepte PAS ``request`` : le client factice de la livraison 1."""

        def create_job(self, kind, subject, *, dry_run=False, auto_approve=False):
            seen.update(kind=kind, subject=subject, dry_run=dry_run,
                        auto_approve=auto_approve)
            return super().create_job(kind, subject, dry_run=dry_run,
                                      auto_approve=auto_approve)

    fake = _HubOnlyClient()
    rc = client.submit_and_follow(_console(), fake, kind="hub", subject="hub",
                                  request=None, dry_run=False, yes=True,
                                  isatty=lambda: False)
    assert rc == 0
    assert seen == {"kind": "hub", "subject": "hub", "dry_run": False,
                    "auto_approve": False}


def test_submit_and_follow_renders_plan_with_render_plan():
    """``render_plan`` formate le plan du job : son texte s'affiche à
    l'approbation, à la place du formateur du plan Hub."""
    fake = _fake_client()
    out = _console()
    rc = client.submit_and_follow(
        out, fake, kind="app", subject="monapp",
        request={"mode": "update", "identity": {}}, dry_run=False, yes=True,
        isatty=lambda: False,
        render_plan=lambda plan: f"PLAN-APP {plan['subject']} "
                                 f"{plan['from_version']}→{plan['to_version']}")
    assert rc == 0
    assert "PLAN-APP monapp 4.10.0→4.11.0" in out.text
    assert "plan : 4.10.0" not in out.text


def test_submit_and_follow_default_plan_is_the_hub_plan():
    """Sans ``render_plan`` : le plan Hub (livraison 1) — comportement par
    défaut inchangé pour les appelants qui n'en donnent pas."""
    fake = _fake_client()
    out = _console()
    rc = client.submit_and_follow(out, fake, kind="hub", subject="hub",
                                  request=None, dry_run=False, yes=True,
                                  isatty=lambda: False)
    assert rc == 0 and "plan : 4.10.0 → 4.11.0" in out.text


# ── Le verdict du job remonte à l'appelant (livraison 3, tâche 1) ────────────
# `hubctl app install` affiche l'état du certificat et du coffre que le JOB a
# produits (``verdict.finalize``) : ``submit_and_follow`` remet le verdict du
# job terminal à ``on_verdict`` — sans changer son contrat de retour (le code).


def test_submit_and_follow_hands_the_verdict_to_on_verdict():
    """Un job suivi jusqu'à son état terminal : ``on_verdict`` reçoit son
    verdict, une fois — ici celui, complet, d'une installation."""
    verdict = {"reason": "installed", "from_version": None, "to_version": "4.11.0",
               "detail": "App monapp installée : 4.11.0", "remedy": None,
               "finalize": {"cert": "ok", "coffre": "synced"}, "warnings": []}
    fake = _fake_client()
    fake.get_job = lambda job_id: {"id": job_id, "state": "succeeded",
                                   "plan": fake.plan, "request": {}, "verdict": verdict}
    seen = []
    rc = client.submit_and_follow(_console(), fake, kind="app", subject="monapp",
                                  request=_APP_REQUEST, dry_run=False, yes=True,
                                  isatty=lambda: False, on_verdict=seen.append)
    assert rc == 0
    assert seen == [verdict]


def test_submit_and_follow_on_verdict_gets_an_empty_dict_without_verdict():
    """Un job terminal sans verdict (annulé, coupé) : ``{}`` — jamais ``None`` :
    l'appelant lit des clés."""
    fake = _fake_client(states=["awaiting_approval", "cancelled"])
    fake.get_job = lambda job_id: {"id": job_id, "state": "cancelled",
                                   "plan": fake.plan, "request": {}, "verdict": None}
    seen = []
    rc = client.submit_and_follow(_console(), fake, kind="app", subject="monapp",
                                  request=_APP_REQUEST, dry_run=False, yes=True,
                                  isatty=lambda: False, on_verdict=seen.append)
    assert rc == 1
    assert seen == [{}]


def test_submit_and_follow_on_verdict_is_silent_without_a_terminal_state(monkeypatch):
    """Aucun verdict n'est atteint — démon injoignable, soumission refusée,
    plan refusé : ``on_verdict`` n'est pas appelé."""
    seen = []

    def unreachable():
        raise client.EngineUnreachable("aucun démon (test)")

    monkeypatch.setattr(client, "connect", unreachable)
    rc = client.submit_and_follow(_console(), None, kind="app", subject="monapp",
                                  request=_APP_REQUEST, dry_run=False, yes=True,
                                  isatty=lambda: False, on_verdict=seen.append)
    assert rc == 4 and seen == []

    class _Refusing(_SpyClient):
        def create_job(self, kind, subject, **kw):
            raise client.EngineError(400, {"erreur": "subject invalide"})

    rc = client.submit_and_follow(_console(), _Refusing(), kind="app",
                                  subject="invalide", request=_APP_REQUEST,
                                  dry_run=False, yes=True, isatty=lambda: False,
                                  on_verdict=seen.append)
    assert rc == 1 and seen == []

    typed = iter(["n"])

    monkeypatch.setattr("builtins.input", lambda prompt="": next(typed))
    fake = _fake_client(states=["awaiting_approval"])
    rc = client.submit_and_follow(_console(), fake, kind="app", subject="monapp",
                                  request=_APP_REQUEST, dry_run=False, yes=False,
                                  isatty=lambda: True, on_verdict=seen.append)
    assert rc == 1 and fake.cancelled and seen == []


# ── Règle 8 : un secret ne voyage jamais dans une demande de job ─────────────
# Le démon répond 400 à toute valeur (ou clé) secrète — à la soumission comme
# à l'approbation. Pour un job d'app, la CLI donne la consigne utile (écrire
# la valeur dans le .env de l'app puis relancer) au lieu d'un code brut.


def _plan_missing(*names: str) -> dict:
    plan = _app_plan()
    plan["env"]["missing_required"] = list(names)
    return plan


def test_update_app_secret_named_missing_value_gives_env_remedy(monkeypatch):
    """Variable obligatoire manquante à nom de secret (``SMTP_PASSWORD``) :
    la CLI ne la demande PAS au terminal (le démon répondrait 400) et donne
    la consigne — écrire la valeur dans le ``.env`` de l'app (dossier réel)
    puis relancer. Rien n'est soumis."""
    def no_input(prompt=""):
        raise AssertionError("un secret ne doit jamais être demandé au terminal")

    monkeypatch.setattr("builtins.input", no_input)
    fake = _fake_client(plan=_plan_missing("SMTP_PASSWORD"),
                        states=["awaiting_approval"], guard=True)
    out = _console()
    rc = client.submit_and_follow(out, fake, kind="app", subject="monapp",
                                  request=_APP_REQUEST, dry_run=False, yes=True,
                                  isatty=lambda: True)
    assert rc == 2
    assert fake.approvals == [] and fake.approved is False
    assert "SMTP_PASSWORD" in out.text
    assert "APPS/Mon_App/.env" in out.text and "relancez" in out.text
    assert "HTTP 400" not in out.text


def test_update_app_missing_values_without_secret_name_are_asked(monkeypatch):
    """Seuls les noms de secret sont écartés : les autres valeurs manquantes
    restent demandées une à une au terminal et approuvées comme avant."""
    answers = iter(["smtp.example.test"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    fake = _fake_client(plan=_plan_missing("SMTP_HOST"), guard=True)
    rc = client.submit_and_follow(_console(), fake, kind="app",
                                  subject="monapp", request=_APP_REQUEST,
                                  dry_run=False, yes=True, isatty=lambda: True)
    assert rc == 0
    assert fake.approvals == [{"SMTP_HOST": "smtp.example.test"}]


def test_update_app_secret_refused_by_daemon_gives_env_remedy(monkeypatch):
    """Le démon répond 400 (ici : valeur à forme de jeton sous un nom
    anodin, que la CLI n'avait pas anticipée) — la cause en clair et la
    consigne du ``.env`` ; jamais le corps brut, ni le remède générique du
    parc (jeton), ni la valeur refusée."""
    typed = "https://compte:passe@exemple.test/hook"
    monkeypatch.setattr("builtins.input", lambda prompt="": typed)
    fake = _fake_client(plan=_plan_missing("WEBHOOK_URL"),
                        states=["awaiting_approval"], guard=True)
    out = _console()
    rc = client.submit_and_follow(out, fake, kind="app", subject="monapp",
                                  request=_APP_REQUEST, dry_run=False,
                                  yes=True, isatty=lambda: True)
    assert rc == 1
    assert fake.approvals == [{"WEBHOOK_URL": typed}]     # soumise UNE fois
    assert "la demande de job contient" in out.text       # la cause, en clair
    assert "APPS/Mon_App/.env" in out.text and "relancez" in out.text
    assert "HTTP 400" not in out.text and "{'erreur'" not in out.text
    assert "~/.config/hubctl" not in out.text             # remède du parc retiré
    assert "passe@" not in out.text                       # valeur jamais recopiée


def test_update_app_submission_refused_by_daemon_gives_env_remedy():
    """Un secret dans la demande elle-même (ex. des ``values`` d'une
    installation) : le démon répond 400 à la soumission — refus en clair et
    consigne du ``.env``, retour 1, rien n'est suivi."""
    fake = _fake_client(guard=True)
    out = _console()
    rc = client.submit_and_follow(
        out, fake, kind="app", subject="monapp",
        request={"mode": "install", "identity": dict(_IDENTITY),
                 "values": {"SMTP_PASSWORD": "x"}},
        dry_run=False, yes=True, isatty=lambda: False)
    assert rc == 1
    assert "la demande de job contient un secret" in out.text
    assert "APPS/Mon_App/.env" in out.text and "relancez" in out.text
    assert "HTTP 400" not in out.text and "job soumis" not in out.text
    assert fake.approved is False


def test_update_app_non_secret_refusal_has_no_env_remedy():
    """Un 400 sans secret (ex. subject invalide) : la cause en clair, sans la
    consigne du ``.env`` qui ne lui correspondrait pas."""
    class _Refusing(_SpyClient):
        def create_job(self, kind, subject, **kw):
            raise client.EngineError(400, {"erreur": "subject invalide"})

    out = _console()
    rc = client.submit_and_follow(out, _Refusing(), kind="app",
                                  subject="invalide", request=_APP_REQUEST,
                                  dry_run=False, yes=True, isatty=lambda: False)
    assert rc == 1
    assert out.text == "✗ soumission refusée par le démon : subject invalide"


def test_hub_refusal_display_is_unchanged():
    """Hub (livraison 1, à l'octet près) : un 400 du démon garde le message
    brut d'origine — ni mise en forme, ni consigne des secrets d'app."""
    class _Refusing(_SpyClient):
        def create_job(self, kind, subject, **kw):
            raise client.EngineError(400, {"erreur": "soumission invalide"})

    out = _console()
    rc = client.action_update_hub_via_engine(out, client=_Refusing(), yes=True)
    assert rc == 1
    assert out.text == ("✗ soumission refusée par le démon : "
                        "HTTP 400 : {'erreur': 'soumission invalide'}")


def test_hub_secret_named_missing_value_is_still_asked(monkeypatch):
    """Le Hub garde le comportement de la livraison 1 : une valeur manquante
    à nom de secret lui est demandée au terminal (seuls les jobs d'app
    l'écartent)."""
    answers = iter(["une-valeur"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    fake = _FakeClient(plan=_plan_missing("HUB_PASSWORD"),
                       states=["awaiting_approval", "running", "succeeded"])
    out = _console()
    rc = client.action_update_hub_via_engine(out, client=fake, yes=True,
                                             isatty=lambda: True)
    assert rc == 0
    assert fake.approved_values == {"HUB_PASSWORD": "une-valeur"}
    assert ".env de l'app" not in out.text


# ── Lecture du journal : EngineClient.list_jobs (livraison 5, tâche 5) ───────


def test_list_jobs_requests_compact_view():
    """``list_jobs`` lit ``GET /jobs?compact=1`` (vue sans ``log_tail``,
    limite serveur 50) et rend la liste des jobs ; ``active=1`` se combine
    au compact (les vues arrivent du plus récent au plus ancien)."""
    jobs = [{"id": "job-1", "kind": "app", "subject": "monapp",
             "state": "succeeded", "restore_point": "/r/job-1"}]
    with _http_stub({"/jobs": {"jobs": jobs}}) as (base, recorded):
        assert client.EngineClient(base, "t").list_jobs() == jobs
    assert recorded["path"] == "/jobs?compact=1"

    with _http_stub({"/jobs": {"jobs": jobs}}) as (base, recorded):
        assert client.EngineClient(base, "t").list_jobs(active=True) == jobs
    assert recorded["path"] == "/jobs?compact=1&active=1"


def test_list_jobs_tolerates_a_body_without_jobs():
    """Un corps sans liste ``jobs`` (démon inattendu) → liste vide, jamais
    une exception : l'appelant tranche sur une liste, pas sur un type."""
    with _http_stub({"/jobs": {}}) as (base, _rec):
        assert client.EngineClient(base, "t").list_jobs() == []


# ── Sélection de l'origine d'un retour manuel (livraison 5, tâche 5) ─────────
# Réplique exacte du ruling du centre (HUB_base updates.py:613-623) : le
# DERNIER job terminal du sujet, éligible s'il est ``succeeded`` ∧ kind
# app|hub ∧ point de restauration conservé. Un ``kind=rollback`` plus vieux
# dans l'historique n'est pas une origine ; un retour réussi est le dernier
# terminal → il FERME le sujet jusqu'à la prochaine mise à jour réussie
# (ruling L4-2 — « un rollback ne s'annule pas », can_rollback=false au
# centre après un retour réussi).


def _journal_job(job_id, *, kind="app", subject="monapp", state="succeeded",
                 restore_point="", versions=None, verdict=None):
    """Un job tel que la vue compacte de ``GET /jobs`` le rend."""
    return {"id": job_id, "kind": kind, "subject": subject, "state": state,
            "restore_point": restore_point,
            "versions": versions if versions is not None
            else {"from": "4.10.0", "to": "4.11.0"},
            "verdict": verdict or {},
            "created_at": "2026-12-09T10:00:00+00:00"}


def test_find_last_rollback_origin_selects_last_succeeded_update():
    """Historique réaliste (plus récent d'abord) : une update réussie avec
    point, un ancien retour réussi, une plus vieille update — l'origine est
    la DERNIÈRE mise à jour réussie du sujet ; le ``kind=rollback`` plus
    vieux n'est pas confondu avec une origine."""
    jobs = [
        _journal_job("job-2", restore_point="/r/job-2"),
        _journal_job("job-rb", kind="rollback", state="rolled_back"),
        _journal_job("job-1", restore_point="/r/job-1"),
    ]
    origin = client.find_last_rollback_origin(jobs, "monapp")
    assert origin is not None and origin["id"] == "job-2"


def test_find_last_rollback_origin_closes_after_a_successful_rollback():
    """Dernier terminal du sujet = retour réussi (``kind=rollback``,
    ``rolled_back``) → ``None``, même si une update réussie plus ancienne
    garde son point : un retour ne se retourne pas."""
    jobs = [
        _journal_job("job-rb", kind="rollback", state="rolled_back"),
        _journal_job("job-1", restore_point="/r/job-1"),
    ]
    assert client.find_last_rollback_origin(jobs, "monapp") is None


def test_find_last_rollback_origin_refuses_when_last_terminal_is_not_eligible():
    """Dernier terminal en échec (pas de point), dernier terminal non
    terminal, journal vide → ``None`` : le refus est NOMINAL (exit 1 avec
    remède), jamais un job soumis qui meurt en 400/409."""
    assert client.find_last_rollback_origin(
        [_journal_job("job-f", state="failed")], "monapp") is None
    assert client.find_last_rollback_origin(
        [_journal_job("job-nu", state="running", restore_point="/r/n")],
        "monapp") is None
    assert client.find_last_rollback_origin(
        [_journal_job("job-annule", state="cancelled",
                      restore_point="/r/a")], "monapp") is None
    assert client.find_last_rollback_origin([], "monapp") is None


def test_find_last_rollback_origin_ignores_other_subjects():
    """Les jobs d'un autre sujet ne comptent pas : l'origine est celle de CE
    sujet."""
    jobs = [_journal_job("job-autre", subject="autreapp",
                         restore_point="/r/a")]
    assert client.find_last_rollback_origin(jobs, "monapp") is None
    jobs.append(_journal_job("job-1", restore_point="/r/1"))
    assert client.find_last_rollback_origin(jobs, "monapp")["id"] == "job-1"


def test_find_last_rollback_origin_accepts_the_hub_subject():
    """Le Hub est un sujet comme les autres (``kind=hub``,
    ``subject="hub"``) — même éligibilité."""
    jobs = [_journal_job("job-hub", kind="hub", subject="hub",
                         restore_point="/r/hub")]
    assert client.find_last_rollback_origin(jobs, "hub")["id"] == "job-hub"


# ── submit_and_follow : les états gagnants deviennent un paramètre ───────────


def test_submit_and_follow_success_states():
    """``success_states`` définit les états VAINQUEURS (le retour manuel :
    ``rolled_back`` → 0) ; le DÉFAUT reste inchangé : ``succeeded`` → 0,
    ``rolled_back`` → 3, sinon 1."""
    fake = _fake_client(states=["preparing", "rolling_back", "rolled_back"])
    rc = client.submit_and_follow(
        _console(), fake, kind="rollback", subject="monapp",
        request={"restore_of": "j1"}, dry_run=False, yes=True,
        isatty=lambda: False, success_states=frozenset({"rolled_back"}))
    assert rc == 0

    for final, expected in (("succeeded", 0), ("rolled_back", 3),
                            ("failed", 1)):
        fake = _fake_client(states=["preparing", "running", final])
        assert client.submit_and_follow(
            _console(), fake, kind="app", subject="monapp",
            request={"mode": "update"}, dry_run=False, yes=True,
            isatty=lambda: False) == expected

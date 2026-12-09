# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

import io
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from hubctl_cli import actions, env_manager
from hubctl_cli import engine_client
from hubctl_cli import engine_identity as ident
from hubctl_cli import engine_proc
from hubctl_cli.tests import engine_helpers as helpers


@pytest.fixture(autouse=True)
def _stop_poll_worker():
    """Hubctl#2 : les tests qui passent par main_loop/menu laissent un poll
    worker daemon — arrêt en teardown pour ne pas polluer la suite
    (subprocess.run globaux des tests suivants)."""
    yield
    from hubctl_cli import menu
    menu.stop_poll_worker()


@pytest.fixture(autouse=True)
def _no_real_engine(monkeypatch):
    """Aucun test de ce fichier ne parle à un démon réel ni à Docker : la
    découverte du démon (``connect()``) et l'exécuteur du moteur
    (``engine_proc.run``) lèvent, sauf si le test leur substitue un client
    espion (:func:`_engine`) ou le parc d'une fixture (:func:`_park`). Le
    parc de développement peut avoir un démon vivant — jamais touché."""
    def forbidden(what):
        def fail(*_a, **_k):
            raise AssertionError(f"{what} : rien de réel dans les tests "
                                 "— substituez un espion (_engine, _park)")
        return fail
    monkeypatch.setattr(engine_client, "connect", forbidden("connect()"))
    monkeypatch.setattr(engine_proc, "run", forbidden("engine_proc.run"))
    monkeypatch.setattr(engine_proc, "probe_json", forbidden("engine_proc.probe_json"))


def test_no_real_engine_guard_is_active(monkeypatch, tmp_path):
    """La garde autouse de ce fichier est en place : sans substitution, un
    appel réel à la découverte du démon ou à l'exécuteur du moteur lève —
    jamais le démon vivant du parc de développement (jeton lisible sur
    disque), jamais Docker.

    Le test reste inoffensif si la garde manquait : la découverte s'arrête
    avant toute sonde (``resolve_base_url`` ne renvoie aucun candidat) et la
    commande est ``true``."""
    monkeypatch.setattr(engine_client, "resolve_base_url", lambda **_kw: None)
    with pytest.raises(AssertionError, match="rien de réel"):
        engine_client.connect()
    with pytest.raises(AssertionError, match="rien de réel"):
        engine_proc.run(["true"], log_path=tmp_path / "run.log")




def test_hub_make_builds_make_command():
    with mock.patch.object(actions.utils, "run_shell", return_value=0) as rs:
        actions.hub_make("down", dry_run=True)
    args = rs.call_args.args[0]
    assert args[0] == "make"
    assert "-C" in args
    assert args[-1] == "down"


def test_app_make_targets_app_dir():
    with mock.patch.object(actions.utils, "run_shell", return_value=0) as rs:
        actions.app_make("suivi-exemple", "logs", dry_run=True)
    args = rs.call_args.args[0]
    assert str(actions.hub_state.APPS_DIR / "suivi-exemple") in args
    assert args[-1] == "logs"


def test_app_make_passes_compose_progress_quiet():
    """Tout `make` d'app lancé par hubctl passe COMPOSE_PROGRESS=quiet.

    La sortie Docker (pull/build/up verbeux) polluait le terminal et les
    logs de `app install`/`update` sur les 38 apps du parc — sans toucher
    aux Makefiles : c'est compose qui lit la variable. Un `make` lancé à
    la main dans le terminal reste verbeux (aucun env injecté).
    """
    with mock.patch.object(actions.utils, "run_shell", return_value=0) as rs:
        actions.app_make("suivi-exemple", "up", dry_run=True)
    env = rs.call_args.kwargs["env"]
    assert env["COMPOSE_PROGRESS"] == "quiet"
    # le reste de l'environnement est conservé (PATH, DOCKER_HOST, tokens…)
    assert set(os.environ) <= set(env)


def test_disk_guard_blocks_when_critical():
    fake = mock.Mock(percent_free=3.0, free=1, total=100)
    with mock.patch.object(actions.hub_state, "get_disk_usage", return_value=fake):
        assert actions.disk_guard() is False


def test_disk_guard_ok_when_low_but_not_critical():
    fake = mock.Mock(percent_free=10.0, free=1, total=100)
    with mock.patch.object(actions.hub_state, "get_disk_usage", return_value=fake):
        assert actions.disk_guard() is True


def test_disk_guard_ok_when_plenty():
    fake = mock.Mock(percent_free=50.0, free=1, total=100)
    with mock.patch.object(actions.hub_state, "get_disk_usage", return_value=fake):
        assert actions.disk_guard() is True




def test_repo_name_from_url():
    assert actions.repo_name_from_url("git@github.com:exemple/APP_EXEMPLE.git") == "APP_EXEMPLE"
    assert actions.repo_name_from_url("https://github.com/exemple/APP_EXEMPLE.git") == "APP_EXEMPLE"
    assert actions.repo_name_from_url("git@github.com:Org/my-app") == "my-app"
    assert actions.repo_name_from_url("") is None
    assert actions.repo_name_from_url("nom avec espaces/") is None


def _menu_canvas():
    c = mock.MagicMock()
    c.inner_cols = 98
    c.inner_rows = 28
    c.set_layout = mock.MagicMock()
    return c


def _mock_vault_mgr():
    mgr = mock.MagicMock()
    mgr.vault = mock.MagicMock()
    mgr.vault.is_locked = True
    mgr.backup_all = mock.MagicMock(return_value={"env": 1, "files": 1})
    return mgr


def test_pause_waits_for_enter():
    from hubctl_cli import menu
    canvas = _menu_canvas()
    with mock.patch("sys.stdin.fileno", return_value=0), \
         mock.patch.object(menu.keys, "read_key", side_effect=[menu.keys.KeyEnter()]):
        menu.pause(canvas)
    assert canvas.render.call_count >= 1


def test_main_loop_quits_on_zero_key():
    from hubctl_cli import menu
    canvas = _menu_canvas()
    vault_mgr = _mock_vault_mgr()
    with mock.patch("sys.stdin.fileno", return_value=0), \
         mock.patch.object(menu.keys, "read_key",
                           side_effect=[menu.keys.KeyChar("0")]), \
         mock.patch.object(menu.widgets, "confirm", return_value=True):
        menu.main_loop(canvas, vault_mgr)
    canvas.render.assert_called()


def test_main_loop_escape_confirms_then_quits():
    from hubctl_cli import menu
    canvas = _menu_canvas()
    vault_mgr = _mock_vault_mgr()
    with mock.patch("sys.stdin.fileno", return_value=0), \
         mock.patch.object(menu.keys, "read_key",
                           side_effect=[menu.keys.KeyEsc()]), \
         mock.patch.object(menu.widgets, "confirm", return_value=True):
        menu.main_loop(canvas, vault_mgr)
    canvas.render.assert_called()


def test_main_loop_ctrlc_at_menu_exits():
    from hubctl_cli import menu
    canvas = _menu_canvas()
    vault_mgr = _mock_vault_mgr()
    with mock.patch("sys.stdin.fileno", return_value=0), \
         mock.patch.object(menu.keys, "read_key",
                           side_effect=[menu.keys.KeyCtrlC()]):
        with pytest.raises(KeyboardInterrupt):
            menu.main_loop(canvas, vault_mgr)


# ── action_init tests ──

def _mock_console():
    c = mock.MagicMock()
    return c








def _fake_path(name):
    p = mock.MagicMock()
    p.configure_mock(**{"parent.mkdir": mock.Mock(), "__str__.return_value": f"/fake/parc/{name}"})
    return p




# ── Workshop move tests ──

from pathlib import Path
from rich.console import Console


def _fake_console():
    return Console(force_terminal=True, width=120)










import json
from unittest import mock


def test_ensure_jwt_keys_does_not_write_to_dotenv(tmp_path, monkeypatch):
    """H10 régression : ne PAS écrire AUTO_GENERATE_KEYS dans le .env de prod."""
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    hub_dir = tmp_path
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)

    dotenv = tmp_path / ".env"
    dotenv.write_text("APP_ENV=production\n")  # prod, pas de AUTO_GENERATE_KEYS

    actions._ensure_jwt_keys()

    content = dotenv.read_text()
    assert "AUTO_GENERATE_KEYS" not in content, (
        "H10: _ensure_jwt_keys ne doit PAS persister AUTO_GENERATE_KEYS dans le .env de prod"
    )
    assert "APP_ENV=production" in content  # .env non modifié


def test_ensure_hub_env_adds_missing_key(tmp_path, monkeypatch):
    """Serveur pré-3.71.1 : APPS_HOST_PATH absente du .env → ajoutée automatiquement.

    Le contenu existant est préservé (merge atomique), la valeur pointe vers
    APPS_DIR réel du parc — réparation persistante, zéro action manuelle.
    """
    hub_dir = tmp_path / "HUB_base"
    hub_dir.mkdir()
    apps_dir = tmp_path / "APPS"
    apps_dir.mkdir()
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)
    monkeypatch.setattr(actions.hub_state, "APPS_DIR", apps_dir)

    dotenv = hub_dir / ".env"
    dotenv.write_text("POSTGRES_PASSWORD=x\nADMIN_USERNAME=a\n")

    actions.ensure_hub_env()

    env = env_manager.read_env(dotenv)
    assert env["APPS_HOST_PATH"] == str(apps_dir.resolve())
    assert env["POSTGRES_PASSWORD"] == "x"  # contenu existant préservé
    assert env["ADMIN_USERNAME"] == "a"


def test_ensure_hub_env_never_overwrites_custom_value(tmp_path, monkeypatch):
    """Une APPS_HOST_PATH déjà définie (custom) n'est jamais écrasée."""
    hub_dir = tmp_path
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)
    monkeypatch.setattr(actions.hub_state, "APPS_DIR", tmp_path / "APPS")

    dotenv = hub_dir / ".env"
    dotenv.write_text("APPS_HOST_PATH=/srv/custom/APPS\n")

    actions.ensure_hub_env()

    assert env_manager.read_env(dotenv)["APPS_HOST_PATH"] == "/srv/custom/APPS"


def test_ensure_hub_env_fills_empty_value(tmp_path, monkeypatch):
    """APPS_HOST_PATH présente mais vide (= absente) → remplie."""
    hub_dir = tmp_path
    apps_dir = tmp_path / "APPS"
    apps_dir.mkdir()
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)
    monkeypatch.setattr(actions.hub_state, "APPS_DIR", apps_dir)

    dotenv = hub_dir / ".env"
    dotenv.write_text("APPS_HOST_PATH=\n")

    actions.ensure_hub_env()

    assert env_manager.read_env(dotenv)["APPS_HOST_PATH"] == str(apps_dir.resolve())


def test_ensure_hub_env_dry_run_writes_nothing(tmp_path, monkeypatch):
    """dry_run : aucun fichier écrit."""
    hub_dir = tmp_path
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)
    monkeypatch.setattr(actions.hub_state, "APPS_DIR", tmp_path / "APPS")

    actions.ensure_hub_env(dry_run=True)

    assert not (hub_dir / ".env").exists()


def test_cleanup_orphan_tests_only_targets_hubctl_projects(monkeypatch):
    """Seuls les projets -test correspondant au hub ou à une app réelle sont nettoyés.
    Les projets -test étrangers (load-test, integration-test) doivent être préservés."""
    projects = [
        {"Name": "suivi-exemple-test"},   # hubctl-owned (app réelle)
        {"Name": "hub-test"},              # hubctl-owned (hub)
        {"Name": "load-test"},             # ÉTRANGER — ne doit PAS être nettoyé
        {"Name": "integration-test"},      # ÉTRANGER — ne doit PAS être nettoyé
    ]

    cleaned: list[str] = []

    class _FakeRun:
        def __call__(self, cmd, **kwargs):
            if "ls" in cmd:
                return mock.Mock(stdout=json.dumps(projects), returncode=0)
            if "down" in cmd:
                # Capture le nom du projet nettoyé
                idx = cmd.index("-p")
                cleaned.append(cmd[idx + 1])
                return mock.Mock(stdout="", returncode=0)
            return mock.Mock(stdout="", returncode=0)

    monkeypatch.setattr(actions.subprocess, "run", _FakeRun())

    # Simuler get_apps : une seule app "suivi-exemple"
    fake_app = mock.Mock()
    fake_app.name = "suivi-exemple"
    monkeypatch.setattr(actions.hub_state, "get_apps", lambda: [fake_app])
    monkeypatch.setattr(actions.hub_state, "get_workshop_apps", lambda: [])

    actions.cleanup_orphan_tests()

    assert "suivi-exemple-test" in cleaned, "L'app hubctl doit être nettoyée"
    assert "hub-test" in cleaned, "Le hub-test doit être nettoyé"
    assert "load-test" not in cleaned, "Le projet étranger load-test ne doit PAS être nettoyé"
    assert "integration-test" not in cleaned, "Le projet étranger integration-test ne doit PAS être nettoyé"


# ── action_update : mise à jour par le moteur (tâche 12, livraison 2) ──

# ── Plan d'app : render_app_plan (tâche 12, livraison 2) ──
# Formateur pur du plan que le moteur attache à un job d'app. Les clés
# spécifiques d'une app (identity, socle, warnings) sont celles que les
# tâches 6 à 9 produisent ; toute section absente est simplement omise.


def _app_plan(**overrides) -> dict:
    """Plan d'app factice complet (versions, identité résolue, socle,
    fusion du .env, étapes hôte) ; ``overrides`` remplacent une section."""
    plan = {
        "subject": "monapp", "from_version": "4.10.0", "to_version": "4.11.0",
        "identity": {"folder": "Mon_App", "app_slug": "monapp",
                     "compose_project": "mon_app",
                     "remote_url": "https://exemple.test/org/monapp.git",
                     "path": "/parc/APPS/Mon_App"},
        "socle": {"pin": "2.46.0", "resolved": "2.46.0"},
        "env": {"added": ["NEW_KEY"], "removed": ["OLD_KEY"],
                "missing_required": []},
        "host_steps": [{"id": "unit:exemple.service",
                        "detail": "gabarit modifié"}],
    }
    plan.update(overrides)
    return plan


def test_render_app_plan_shows_identity_and_socle():
    """Le plan d'app montre les versions de → à, l'identité résolue (dossier
    réel signalé quand il diffère du slug, projet compose, source), le socle
    (pin → résolu), la fusion du ``.env`` et les étapes hôte."""
    env = {"added": ["NEW_KEY"], "removed": ["OLD_KEY"],
           "missing_required": ["SMTP_HOST"]}
    text = actions.render_app_plan(_app_plan(env=env))
    assert text.splitlines()[0] == "plan : monapp — 4.10.0 → 4.11.0"
    assert "APPS/Mon_App" in text and "diffère du slug" in text
    assert "projet compose : mon_app" in text
    assert "source : https://exemple.test/org/monapp.git" in text
    assert "socle : pin 2.46.0" in text and "résolu" in text
    assert ".env ajouté : NEW_KEY" in text
    assert ".env retiré : OLD_KEY" in text
    assert ".env obligatoire manquant : SMTP_HOST" in text
    assert "étape hôte : unit:exemple.service — gabarit modifié" in text


def test_render_app_plan_does_not_flag_folder_equal_to_slug():
    """Dossier = slug : rien n'est signalé — l'écart ne s'affiche que s'il
    existe (12 apps réelles concernées, Review Focus 1)."""
    identity = {**_app_plan()["identity"], "folder": "monapp"}
    text = actions.render_app_plan(_app_plan(identity=identity))
    assert "APPS/monapp" in text and "diffère" not in text


def test_render_app_plan_unresolved_socle_and_warnings():
    """Socle non résolu et avertissements du moteur : affichés — la CLI ne
    fait qu'afficher, le moteur (tâches 6 à 9) les produit."""
    plan = _app_plan(socle={"pin": "2.46.0", "resolved": None},
                     warnings=["base non couverte par la sauvegarde",
                               {"code": "base_exotic", "detail": "port 5432 hors postgres"}],
                     env={"added": [], "removed": [], "missing_required": []},
                     host_steps=[])
    text = actions.render_app_plan(plan)
    assert "socle : pin 2.46.0" in text and "non résolu" in text
    assert "Avertissements :" in text
    assert "base non couverte par la sauvegarde" in text
    assert "port 5432 hors postgres" in text


def test_render_app_plan_tolerates_missing_sections():
    """Un plan réduit (moteur ancien, court-circuit « déjà à jour ») ne lève
    jamais : seules les sections présentes s'affichent."""
    text = actions.render_app_plan({"from_version": "4.10.0",
                                    "to_version": "4.10.0"})
    assert text == "plan : ? — 4.10.0 → 4.10.0"
    assert actions.render_app_plan({}) == "plan : ? — ? → ?"


# ── action_update_app_via_engine ──
# L'identité est résolue par la CLI à la soumission (lecture seule), le
# marqueur d'atelier est refusé AVANT toute soumission, la demande du job
# porte {mode, identity}. Le parc vient de helpers.make_app_parc ; docker
# n'est jamais appelé (exécuteur factice), git tourne sur les dépôts locaux.


def _console() -> Console:
    """Console rich réelle capturée (aucun terminal) : le rendu du markup et
    des tableaux est celui de la CLI."""
    return Console(file=io.StringIO(), width=200, force_terminal=False)


def _console_text(con: Console) -> str:
    return con.file.getvalue()


class _ParkRunner:
    """Exécuteur de test (contrat ``engine_proc.run``) : ``git`` passe par un
    vrai sous-processus sur les dépôts LOCAUX de la fixture, tout le reste
    (docker…) est un succès factice à sortie programmée. Rien n'est
    journalisé (``log_path`` ignoré)."""

    def __init__(self, stdout: str = "") -> None:
        self.stdout = stdout
        self.calls: list[list[str]] = []

    def __call__(self, cmd, *, log_path, cwd=None, env=None, timeout=600.0,
                 capture=False, **_kw):
        self.calls.append(list(cmd))
        if cmd and cmd[0] == "git":
            result = subprocess.run(
                cmd, cwd=str(cwd) if cwd is not None else None, env=env,
                capture_output=True, text=True, timeout=30)
            return engine_proc.CmdResult(returncode=result.returncode,
                                         stdout=result.stdout)
        return engine_proc.CmdResult(returncode=0, stdout=self.stdout)


def _park(monkeypatch, fx, *, live: str = "") -> _ParkRunner:
    """Pointe la CLI sur le parc de la fixture (racine du parc) et branche
    l'exécuteur factice — ``live`` est la sortie de ``docker ps``."""
    monkeypatch.setattr(actions.hub_state, "PARC_ROOT", fx.parc)
    runner = _ParkRunner(stdout=live)
    monkeypatch.setattr(engine_proc, "run", runner)
    return runner


class _SpyClient:
    """Client espion du moteur (aucun réseau) : ``created`` est la liste des
    demandes reçues par ``create_job`` ; ``calls`` journalise l'ordre des
    appels (``create:<subject>``, ``get:<job>``…) ; le job mène au verdict
    ``succeeded`` et sert ``plan`` à l'approbation."""

    def __init__(self, sent: list | None = None, *, plan: dict | None = None,
                 states: list | None = None) -> None:
        self.created = sent if sent is not None else []
        self.calls: list[str] = []
        self.plan = plan if plan is not None else _app_plan()
        self.states = list(states) if states is not None else [
            "awaiting_approval", "running", "succeeded"]
        self.approvals: list[dict] = []
        self.approved = False

    def create_job(self, kind, subject, *, dry_run=False, auto_approve=False,
                   request=None):
        self.created.append({"kind": kind, "subject": subject,
                             "dry_run": dry_run, "auto_approve": auto_approve,
                             "request": request})
        job_id = f"job-{len(self.created)}"
        self.calls.append(f"create:{subject}")
        return 202, {"job": {"id": job_id, "state": "queued",
                             "plan": None, "request": {}}}

    def get_job(self, job_id):
        self.calls.append(f"get:{job_id}")
        state = self.states.pop(0) if self.states else "succeeded"
        return {"id": job_id, "state": state, "plan": self.plan,
                "request": {}, "verdict": {"detail": f"verdict : {state}"}}

    def events(self, job_id, *, after=0):     # le journal avance : pas de veille
        return [{"seq": after + 1, "type": "state_changed", "state": None,
                 "step": None}]

    def approve(self, job_id, values):
        self.approved = True
        self.approvals.append(dict(values))
        return 200, {"id": job_id}

    def cancel(self, job_id):
        return 200, {"id": job_id}


def _spy_client(sent: list, **kw) -> _SpyClient:
    """Client espion : enregistre dans ``sent`` les requêtes soumises, pose
    un verdict ``succeeded``."""
    return _SpyClient(sent, **kw)


def _fake_client(plan: dict | None = None, **kw) -> _SpyClient:
    """Client espion servant ``plan`` ; ``created`` = requêtes reçues."""
    return _SpyClient(None, plan=plan, **kw)


def test_update_app_workshop_refused_before_submission(tmp_path, monkeypatch):
    """Un atelier actif (marqueur ``.workshop.env``) sur la cible : refus
    AVANT soumission, retour 1, remède — le moteur n'est jamais sollicité."""
    fx = helpers.make_app_parc(tmp_path)
    (fx.app_dir / ".workshop.env").write_text("X=1\n")
    _park(monkeypatch, fx)
    sent = []
    out = _console()
    rc = actions.action_update_app_via_engine(out, "monapp",
                                              client=_spy_client(sent), yes=True)
    assert rc == 1 and sent == [] and "atelier" in _console_text(out)
    assert "hubctl atelier --close-all" in _console_text(out)   # le remède est donné


def test_update_app_unknown_slug_prints_detail_and_remedy(tmp_path, monkeypatch):
    """Slug inconnu : l':class:`ident.IdentityError` devient un message
    lisible (``detail``) avec son ``remedy`` ; retour 1, RIEN de soumis."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)
    sent = []
    out = _console()
    rc = actions.action_update_app_via_engine(out, "absente",
                                              client=_spy_client(sent), yes=True)
    text = _console_text(out)
    assert rc == 1 and sent == []
    assert "APP_SLUG=absente" in text                  # le détail
    assert "hubctl update apps-scan" in text           # le remède


def test_update_app_submits_the_resolved_identity(tmp_path, monkeypatch):
    """La demande du job porte ``mode=update`` et l'identité RÉSOLUE (dossier
    réel, projet compose, source, slug, chemin) — les cinq clés que le moteur
    valide ; le job est ``kind=app`` pour le slug demandé."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)
    sent = []
    out = _console()
    rc = actions.action_update_app_via_engine(out, "monapp",
                                              client=_spy_client(sent), yes=True)
    assert rc == 0
    assert len(sent) == 1
    assert sent[0]["kind"] == "app" and sent[0]["subject"] == "monapp"
    assert sent[0]["dry_run"] is False and sent[0]["auto_approve"] is False
    assert sent[0]["request"]["mode"] == "update"
    assert sent[0]["request"]["identity"] == helpers.identity_request_of(fx)
    assert set(sent[0]["request"]["identity"]) == set(ident.REQUEST_KEYS)
    out_text = _console_text(out)
    assert "4.10.0 → 4.11.0" in out_text             # le plan d'app s'affiche
    assert "APPS/Mon_App" in out_text               # … avec l'identité résolue


def test_update_app_divergent_folder_submits_real_folder(tmp_path, monkeypatch):
    """Dossier ≠ slug : la demande nomme le VRAI dossier et le VRAI projet
    compose (le conteneur vivant), jamais un projet déduit du slug."""
    fx = helpers.make_app_parc(tmp_path, folder="Mon_App", slug="mon-app")
    _park(monkeypatch, fx, live=json.dumps(
        {"Labels": "com.docker.compose.project=projet-reel,"
                   "com.docker.compose.project.working_dir=" + str(fx.app_dir)}))
    sent = []
    rc = actions.action_update_app_via_engine(_console(), "mon-app",
                                              client=_spy_client(sent), yes=True)
    assert rc == 0
    identity = sent[0]["request"]["identity"]
    assert sent[0]["subject"] == "mon-app"
    assert (identity["folder"], identity["compose_project"]) == ("Mon_App", "projet-reel")
    assert identity["app_slug"] == "mon-app"


def test_update_app_dry_run_auto_approves(tmp_path, monkeypatch):
    """``--dry-run`` : le job part en auto-approbation (rien ne sera touché),
    exactement comme pour le Hub."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)
    fake = _fake_client(states=["preparing", "succeeded"])
    assert actions.action_update_app_via_engine(
        _console(), "monapp", dry_run=True, client=fake, yes=False,
        isatty=lambda: False) == 0
    assert fake.created[0]["dry_run"] is True
    assert fake.created[0]["auto_approve"] is True and fake.approved is False


# ── action_rollback : retour manuel (livraison 5, tâche 5) ──
# L'origine vient du JOURNAL du démon (GET /jobs?compact=1), jamais de la
# table miroir du Hub ; --confirm est exigé sans prompt en plus (ruling 4) ;
# le texte §13 exact accompagne la garde ; la soumission est kind=rollback +
# restore_of, avec dry_run/auto_approve toujours falsy (le moteur les
# refuse, fix 6129a8b) ; verdict rolled_back → 0.


class _RollbackClient(_SpyClient):
    """Espion du retour manuel : ``list_jobs`` sert la vue compacte du
    journal (jobs du plus récent au plus ancien) et ``create_job`` accepte
    ``create_code=409`` (garde de file du moteur : job actif du sujet)."""

    def __init__(self, jobs, *, states=None, create_code: int = 202,
                 verdicts: dict[str, dict] | None = None):
        super().__init__(
            None,
            states=states if states is not None
            else ["preparing", "rolling_back", "rolled_back"])
        self._jobs = list(jobs)
        self.create_code = create_code
        self.verdicts = dict(verdicts or {})   # état → champs du verdict

    def get_job(self, job_id):
        self.calls.append(f"get:{job_id}")
        state = self.states.pop(0) if self.states else "succeeded"
        verdict = {"detail": f"verdict : {state}"}
        verdict.update(self.verdicts.get(state) or {})
        return {"id": job_id, "state": state, "plan": self.plan,
                "request": {}, "verdict": verdict}

    def list_jobs(self, *, active=None):
        return list(self._jobs)

    def create_job(self, kind, subject, *, dry_run=False, auto_approve=False,
                   request=None):
        self.created.append({"kind": kind, "subject": subject,
                             "dry_run": dry_run, "auto_approve": auto_approve,
                             "request": request})
        if self.create_code == 409:
            return 409, {"detail": "un job est en cours sur monapp : retour "
                                   "manuel refusé",
                         "job": {"id": "job-actif", "state": "running"}}
        job_id = f"job-{len(self.created)}"
        self.calls.append(f"create:{subject}")
        return 202, {"job": {"id": job_id, "state": "queued",
                             "plan": None, "request": {}}}


def _job_view(job_id, *, kind="app", subject="monapp", state="succeeded",
              restore_point=""):
    """Un job du journal du démon, tel que GET /jobs?compact=1 le rend."""
    return {"id": job_id, "kind": kind, "subject": subject, "state": state,
            "restore_point": restore_point,
            "versions": {"from": "4.10.0", "to": "4.11.0"},
            "verdict": {"from_version": "4.10.0", "detail": "ok"},
            "created_at": "2026-12-09T10:00:00+00:00"}


def test_rollback_without_confirm_refuses_with_loss_text(tmp_path, monkeypatch):
    """Sans --confirm : la cible (« retour vers »), le texte §13 exact REMPLI
    à la version cible (pas l'id de job — comme le centre,
    ``rollbackConfirmText``) et la consigne, retour 2 — AUCUN job soumis au
    moteur ; l'id de l'origine n'apparaît qu'au résumé post-``--confirm``."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)
    fake = _RollbackClient(
        [_job_view("job-origine", restore_point="/r/job-origine")])
    out = _console()
    rc = actions.action_rollback(out, target="monapp", confirm=False,
                                 yes=True, client=fake)
    text = _console_text(out)
    assert rc == 2 and fake.created == []          # aucun POST /jobs
    assert ("retour vers : 4.10.0" in text
            and text.index("retour vers : 4.10.0")
            < text.index("la base et la configuration"))
    assert ("la base et la configuration reviennent à l'état d'avant la mise "
            "à jour 4.10.0 ; ce qui a été écrit depuis est perdu ; "
            "indisponibilité ~1-2 min") in text
    assert "les volumes (uploads/storage) ne sont pas restaurés." in text
    assert "relancez avec --confirm pour confirmer." in text
    assert "job-origine" not in text               # l'id reste au résumé


def test_rollback_target_prefers_versions_from_over_verdict(
        tmp_path, monkeypatch):
    """La cible suit le MIROIR (``_rollback_target``, updates.py:626-636) :
    le « from » du champ ``versions`` d'abord, sinon le ``from_version`` du
    verdict — versions.from=4.10.0 gagne sur verdict.from_version=9.9.9, à
    la garde (« retour vers ») comme au §13."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)
    job = _job_view("job-origine", restore_point="/r/job-origine")
    job["versions"] = {"from": "4.10.0", "to": "4.11.0"}
    job["verdict"] = {"from_version": "9.9.9", "detail": "ok"}
    fake = _RollbackClient([job])
    out = _console()
    rc = actions.action_rollback(out, target="monapp", confirm=False,
                                 yes=True, client=fake)
    text = _console_text(out)
    assert rc == 2
    assert "retour vers : 4.10.0" in text
    assert "9.9.9" not in text


def test_rollback_without_restore_point_refuses(tmp_path, monkeypatch):
    """Aucune origine éligible (dernier terminal du sujet sans point
    conservé) : refus nominal avec son remède, retour 1 — RIEN de soumis
    (jamais un job qui meurt en 400/409 incompréhensible, Review Focus 3)."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)
    fake = _RollbackClient([_job_view("job-recent", state="failed")])
    out = _console()
    rc = actions.action_rollback(out, target="monapp", confirm=True,
                                 yes=True, client=fake)
    text = _console_text(out)
    assert rc == 1 and fake.created == []
    assert "aucun point de restauration conservé pour monapp" in text
    assert ("le point est créé par la prochaine mise à jour réussie et "
            "disparaît après un retour réussi") in text


def test_rollback_selects_last_succeeded_update_with_restore_point(
        tmp_path, monkeypatch):
    """Trois jobs terminaux du sujet (plus récent d'abord) : update réussie
    avec point, ancien retour réussi, vieille update — l'origine soumise est
    la DERNIÈRE mise à jour réussie avec point conservé."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)
    fake = _RollbackClient([
        _job_view("job-2", restore_point="/r/job-2"),
        _job_view("job-rb", kind="rollback", state="rolled_back"),
        _job_view("job-1", restore_point="/r/job-1"),
    ])
    out = _console()
    rc = actions.action_rollback(out, target="monapp", confirm=True,
                                 yes=True, client=fake)
    assert rc == 0
    assert fake.created[0]["request"] == {"restore_of": "job-2"}
    assert "job-2" in _console_text(out)          # l'origine au résumé


def test_rollback_submits_kind_rollback_with_restore_of(tmp_path, monkeypatch):
    """Le corps de POST /jobs est exactement {kind: rollback, subject: slug,
    restore_of: origine, dry_run: False, auto_approve: False} (le moteur
    refuse tout drapeau truthy sur un retour, 6129a8b) ; verdict
    rolled_back → 0, avec le rappel du ruling L4-2 (point conservé, pas de
    nouveau retour avant la prochaine mise à jour réussie) et le résumé
    avant soumission (ruling 4 : origine, cible, point)."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)
    fake = _RollbackClient(
        [_job_view("job-origine", restore_point="/r/job-origine")])
    out = _console()
    rc = actions.action_rollback(out, target="monapp", confirm=True,
                                 yes=True, client=fake)
    text = _console_text(out)
    assert rc == 0
    assert fake.created == [{"kind": "rollback", "subject": "monapp",
                             "dry_run": False, "auto_approve": False,
                             "request": {"restore_of": "job-origine"}}]
    assert "point d'origine conservé" in text
    assert "prochaine mise à jour réussie" in text
    # le résumé avant soumission : origine (versions de → à), cible, point
    assert "4.10.0 → 4.11.0" in text
    assert "version d'origine 4.10.0" in text
    assert "/r/job-origine" in text


def test_rollback_failed_prints_verdict_remedy(tmp_path, monkeypatch):
    """Verdict ``rollback_failed`` : retour 1 ET le remède du démon (« procédure
    manuelle : le point de restauration est conservé… ») est affiché — le
    suivi seul n'imprime que le detail du verdict, jamais son remède."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)
    fake = _RollbackClient(
        [_job_view("job-origine", restore_point="/r/job-origine")],
        states=["preparing", "rolling_back", "rollback_failed"],
        verdicts={"rollback_failed": {
            "remedy": "procédure manuelle : le point de restauration est "
                      "conservé sous /restore — replay du dump via psql"}})
    out = _console()
    rc = actions.action_rollback(out, target="monapp", confirm=True,
                                 yes=True, client=fake)
    text = _console_text(out)
    assert rc == 1
    assert "rollback_failed" in text               # le verdict (suivi)
    assert "procédure manuelle" in text            # son remède (rappel)


def test_rollback_reports_active_job(tmp_path, monkeypatch):
    """409 job actif du sujet : retour 1, l'identifiant du job en cours est
    montré (cf. submit_and_follow, garde de file du moteur)."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)
    fake = _RollbackClient([_job_view("job-origine", restore_point="/r/o")],
                           create_code=409)
    out = _console()
    rc = actions.action_rollback(out, target="monapp", confirm=True,
                                 yes=True, client=fake)
    assert rc == 1
    assert "job-actif" in _console_text(out)


def test_rollback_subject_hub_skips_app_identity(tmp_path, monkeypatch):
    """``rollback hub`` : sujet « hub » sans AUCUNE résolution d'app — un
    parc vide ou cassé ne peut pas faire échouer la commande."""
    def forbidden(slug):
        raise AssertionError("hub ne doit résoudre aucune identité d'app")

    monkeypatch.setattr(actions, "resolve_app_update_identity", forbidden)
    fake = _RollbackClient([_job_view("job-hub", kind="hub", subject="hub",
                                      restore_point="/r/hub")])
    out = _console()
    rc = actions.action_rollback(out, target="hub", confirm=True,
                                 yes=True, client=fake)
    assert rc == 0
    assert fake.created[0]["kind"] == "rollback"
    assert fake.created[0]["subject"] == "hub"


def test_rollback_unknown_app_prints_detail_and_remedy(tmp_path, monkeypatch):
    """Slug inconnu : le détail + le remède de l'IdentityError, retour 1 —
    le moteur n'est jamais contacté."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)
    fake = _RollbackClient([])
    out = _console()
    rc = actions.action_rollback(out, target="absente", confirm=True,
                                 yes=True, client=fake)
    text = _console_text(out)
    assert rc == 1 and fake.created == []
    assert "APP_SLUG=absente" in text              # le détail
    assert "remède" in text                        # le remède


def test_rollback_unreachable_daemon_returns_4(tmp_path, monkeypatch):
    """Moteur injoignable avant toute sélection : message avec la consigne,
    retour 4 — jamais d'exécution locale parallèle."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)

    def unreachable():
        raise engine_client.EngineUnreachable("aucun démon joignable (test)")

    monkeypatch.setattr(engine_client, "connect", unreachable)
    out = _console()
    rc = actions.action_rollback(out, target="monapp", confirm=True,
                                 yes=True, client=None)
    assert rc == 4
    assert "systemctl status hubctl-update" in _console_text(out)


# ── action_apps_scan : rapport d'adoption du parc ──


def _tree(root: Path) -> dict[str, tuple[int, int]]:
    """Empreinte d'un arbre : {chemin relatif: (taille, mode)} de chaque
    fichier — pour prouver qu'un scan n'écrit rien."""
    snapshot: dict[str, tuple[int, int]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            stat = path.stat()
            snapshot[str(path.relative_to(root))] = (stat.st_size, stat.st_mode)
    return snapshot


def test_apps_scan_prints_table_counts_and_manual_apps(tmp_path, monkeypatch):
    """``hubctl update apps-scan`` : un dossier par app — ``dossier | slug |
    projet compose | remote | atelier | arbre | état`` —, des compteurs, puis
    les apps « à reprendre à la main » avec leur raison. Retour 0 : c'est un
    rapport, une app non gérée n'est pas une erreur de la commande. Rien
    n'est écrit (lecture seule)."""
    fx = helpers.make_app_parc(tmp_path)
    (fx.app_dir / ".workshop.env").write_text("X=1\n")        # atelier actif
    apps = fx.app_dir.parent
    legacy = apps / "legacyapp"                               # compose + Makefile, pas de .git
    legacy.mkdir()
    (legacy / "docker-compose.yml").write_text("services: {}\n")
    (legacy / "Makefile").write_text("up:\n\t@echo up\n")
    (apps / "docs").mkdir()                                   # ni compose ni Makefile
    _park(monkeypatch, fx)
    before = _tree(fx.parc)

    out = _console()
    rc = actions.action_apps_scan(out)
    text = _console_text(out)

    assert rc == 0
    assert _tree(fx.parc) == before                           # rien n'est écrit
    for column in ("dossier", "slug", "projet compose", "remote", "atelier",
                   "arbre", "état"):
        assert column in text
    # l'app gérée : son identité résolue, l'atelier signalé, l'arbre propre
    assert "monapp" in text and "gérée" in text
    assert fx.remote_app.name in text                       # la source
    # les apps à reprendre à la main, avec leur raison
    assert "à reprendre à la main" in text
    assert "legacyapp" in text and "pas de dépôt git" in text
    assert "docs" in text and "pas une app" in text
    # les compteurs
    assert "3 dossiers" in text and "1 gérée" in text
    assert "2 à reprendre à la main" in text and "1 en atelier" in text
    assert "0 à l'arbre modifié" in text
    # sur un terminal étroit, la source se replie mais n'est jamais tronquée
    narrow = _console()
    narrow.width = 100
    assert actions.action_apps_scan(narrow) == 0
    assert fx.remote_app.name in _console_text(narrow)
    assert "…" not in _console_text(narrow)


def test_apps_scan_flags_dirty_tree(tmp_path, monkeypatch):
    """Un fichier SUIVI modifié signale l'arbre « modifié » (les non suivis,
    comme le ``.env``, ne comptent pas) ; l'app reste gérée."""
    fx = helpers.make_app_parc(tmp_path)
    (fx.app_dir / "VERSION").write_text("0.0.1\n")           # suivi, modifié
    _park(monkeypatch, fx)
    out = _console()
    assert actions.action_apps_scan(out) == 0
    text = _console_text(out)
    assert "modifié" in text and "gérée" in text
    assert "propre" not in text


def test_apps_scan_without_apps_dir_reports_nothing(tmp_path, monkeypatch):
    """Parc sans dossier ``APPS/`` (clone neuf) : rapport vide, retour 0,
    aucune erreur."""
    _park(monkeypatch, SimpleNamespace(parc=tmp_path / "parc"))
    out = _console()
    assert actions.action_apps_scan(out) == 0
    text = _console_text(out)
    assert "Aucun dossier" in text and "0 dossier" in text


# ── action_update : un seul chemin, par le moteur ──
# Le Hub passe par le moteur (une fois, bloquant) ; toute autre cible est une
# app soumise l'une après l'autre (le moteur est sériel) ; `*`/`all` prend
# les apps gérées du scan d'adoption. L'ancien pool parallèle est retiré.


def _two_app_park(tmp_path: Path):
    """Un parc de test avec DEUX apps gérées (l'une à dossier ≠ slug) :
    ``(première fixture, racine du parc)``."""
    first = helpers.make_app_parc(tmp_path / "one", folder="monapp", slug="monapp")
    second = helpers.make_app_parc(tmp_path / "two", folder="Mon_App", slug="mon-app")
    shutil.move(str(second.app_dir), str(first.app_dir.parent / "Mon_App"))
    return first


def _no_host_checks(monkeypatch) -> None:
    """Ni garde disque ni clés JWT : ces tests ne touchent qu'au dispatch."""
    monkeypatch.setattr(actions, "disk_guard", lambda con=None: True)
    monkeypatch.setattr(actions, "_ensure_jwt_keys", lambda *a, **k: None)


def _engine(monkeypatch, fake) -> None:
    """Le démon « découvert » est le client espion — aucun réseau."""
    monkeypatch.setattr(engine_client, "connect", lambda: fake)


def _hub_spy(monkeypatch, calls: list, rc: int = 0):
    """Remplace la mise à jour du Hub par un espion (jamais de réseau)."""
    def fake_engine(con, **kw):
        calls.append(kw)
        return rc
    monkeypatch.setattr(actions, "action_update_hub_via_engine", fake_engine)


def _subjects(sent: list[dict]) -> list[str]:
    return [job["subject"] for job in sent]


def test_legacy_parallel_path_is_gone():
    """Un seul chemin de code : l'ancien chemin CLI de mise à jour des apps
    n'existe plus — ni sa résolution des cibles, ni son pool parallèle, ni
    le worker stop → pull → build → up in-process, ni ses utilitaires git,
    son retour arrière et son choix de cible make, restés sans appelant. Le
    retour manuel reviendra par un job ``kind=rollback`` (livraison
    ultérieure), écrit depuis ses tests."""
    with pytest.raises(ImportError):
        from hubctl_cli.actions import _update_targets_pool  # noqa: F401
    with pytest.raises(ImportError):
        from hubctl_cli.actions import _resolve_update_targets  # noqa: F401
    with pytest.raises(ImportError):
        from hubctl_cli.actions import _update_target  # noqa: F401
    with pytest.raises(ImportError):
        from hubctl_cli.actions import _rollback  # noqa: F401
    with pytest.raises(ImportError):
        from hubctl_cli.actions import _git_up_to_date  # noqa: F401
    with pytest.raises(ImportError):
        from hubctl_cli.actions import _ensure_branch_attached  # noqa: F401
    with pytest.raises(ImportError):
        from hubctl_cli.actions import _up_target_for  # noqa: F401


def test_legacy_install_helpers_are_gone():
    """Le déploiement d'une app passe par le moteur (livraison 2, tâche 13) :
    les helpers d'installation restés sans appelant n'existent plus — ni la
    garantie des images du socle ni le lien de contexte de build ``socle``
    (le moteur a ses propres ``_ensure_socle_images`` et son work space
    résout ``../../HUBsocle`` naturellement), ni leur sonde ``docker image
    inspect`` et leur budget, ni le validateur de nom de l'ancienne
    détection de configuration."""
    with pytest.raises(ImportError):
        from hubctl_cli.actions import _ensure_socle_image  # noqa: F401
    with pytest.raises(ImportError):
        from hubctl_cli.actions import _ensure_socle_context  # noqa: F401
    with pytest.raises(ImportError):
        from hubctl_cli.actions import _docker_image_exists  # noqa: F401
    with pytest.raises(ImportError):
        from hubctl_cli.actions import INSTALL_SOCLE_TIMEOUT  # noqa: F401
    with pytest.raises(ImportError):
        from hubctl_cli.actions import valid_app_name  # noqa: F401
    with pytest.raises(ImportError):
        from hubctl_cli.actions import APP_NAME_RE  # noqa: F401


def test_update_multi_targets_runs_sequential_jobs(tmp_path, monkeypatch):
    """Deux slugs → deux jobs ``app``, soumis L'UN APRÈS L'AUTRE (le moteur
    est sériel : le second n'est soumis qu'après le verdict du premier),
    dans l'ordre des cibles."""
    fx = _two_app_park(tmp_path)
    _park(monkeypatch, fx)
    _no_host_checks(monkeypatch)
    sent: list[dict] = []
    fake = _spy_client(sent)
    _engine(monkeypatch, fake)
    rc = actions.action_update(_console(), ["monapp", "mon-app"], yes=True)
    assert rc == 0
    assert _subjects(sent) == ["monapp", "mon-app"]
    assert all(job["kind"] == "app" for job in sent)
    second = fake.calls.index("create:mon-app")
    last_of_first = max(i for i, call in enumerate(fake.calls)
                        if call.startswith("get:job-1"))
    assert last_of_first < second, "le 2e job attend le verdict du 1er"


def test_update_counts_app_failures_and_continues(tmp_path, monkeypatch):
    """Une app en échec ne bloque pas la suivante ; le retour est le nombre
    d'échecs (comme l'ancien pool)."""
    fx = _two_app_park(tmp_path)
    _park(monkeypatch, fx)
    _no_host_checks(monkeypatch)
    sent: list[dict] = []
    fake = _spy_client(sent)
    _engine(monkeypatch, fake)

    def scripted(job_id):
        """Le premier job échoue ; le second mène au verdict ``succeeded``."""
        job = _SpyClient.get_job(fake, job_id)
        if job_id == "job-1" and job["state"] == "succeeded":
            job["state"] = "failed"
        return job

    monkeypatch.setattr(fake, "get_job", scripted)
    rc = actions.action_update(_console(), ["monapp", "mon-app"], yes=True)
    assert rc == 1
    assert _subjects(sent) == ["monapp", "mon-app"]


@pytest.mark.parametrize("terminal, expected", [
    ("succeeded", 0), ("failed", 1), ("rolled_back", 3)])
def test_update_single_app_returns_the_engine_code(tmp_path, monkeypatch, terminal, expected):
    """Une cible app SEULE rend le code du moteur, comme ``update hub`` —
    décision du mainteneur (08/12) : un retour arrière (3) doit se
    distinguer d'un échec sec (1) pour le script d'un admin. Héritée de
    l'ancienne CLI, la réduction en « nombre d'échecs » masquait le retour
    arrière ; la doc de la livraison 2 décrivait déjà l'alignement."""
    fx = _two_app_park(tmp_path)
    _park(monkeypatch, fx)
    _no_host_checks(monkeypatch)
    fake = _spy_client([])
    _engine(monkeypatch, fake)

    def scripted(job_id):
        job = _SpyClient.get_job(fake, job_id)
        if job["state"] == "succeeded":
            job["state"] = terminal
        return job

    monkeypatch.setattr(fake, "get_job", scripted)
    assert actions.action_update(_console(), ["monapp"], yes=True) == expected


def test_update_single_app_keeps_engine_codes_that_stop_the_series(tmp_path, monkeypatch):
    """Les codes qui arrêtent la série (2 confirmation impossible, 4 moteur
    injoignable) passent tels quels, cible unique ou non."""
    fx = _two_app_park(tmp_path)
    _park(monkeypatch, fx)
    _no_host_checks(monkeypatch)
    for code in (2, 4):
        monkeypatch.setattr(actions, "action_update_app_via_engine",
                            lambda *a, **kw: code)
        assert actions.action_update(_console(), ["monapp"], yes=True) == code


def test_update_several_apps_still_count_failures(tmp_path, monkeypatch):
    """Plusieurs cibles : le NOMBRE d'échecs (contrat hérité, inchangé) — un
    retour arrière compte pour un échec, la série continue."""
    monkeypatch.setattr(actions, "resolve_app_update_identity", lambda slug: slug)
    monkeypatch.setattr(actions, "disk_guard", lambda con: True)
    monkeypatch.setattr(actions, "_ensure_jwt_keys", lambda *a, **kw: None)
    codes = iter([3, 0, 1])
    monkeypatch.setattr(actions, "action_update_app_via_engine",
                        lambda *a, **kw: next(codes))
    assert actions.action_update(_console(), ["a", "b", "c"], yes=True) == 2


@pytest.mark.parametrize("joker", ["*", "all"])
def test_update_all_uses_scan_managed(tmp_path, monkeypatch, joker):
    """``update *`` (alias ``all``) : le Hub passe une fois par le moteur,
    puis les apps GÉRÉES du scan d'adoption — ni les non-apps, ni les apps à
    reprendre à la main ; plus jamais ``hub_state.get_active_apps``."""
    fx = _two_app_park(tmp_path)
    apps = fx.app_dir.parent
    (apps / "docs").mkdir()                                   # non-app
    legacy = apps / "legacyapp"                               # sans .git
    legacy.mkdir()
    (legacy / "docker-compose.yml").write_text("services: {}\n")
    (legacy / "Makefile").write_text("up:\n\t@echo up\n")
    _park(monkeypatch, fx)
    _no_host_checks(monkeypatch)

    def forbidden():
        raise AssertionError("le joker ne lit plus hub_state.get_active_apps")

    monkeypatch.setattr(actions.hub_state, "get_active_apps", forbidden)
    hub_calls: list[dict] = []
    _hub_spy(monkeypatch, hub_calls)
    sent: list[dict] = []
    _engine(monkeypatch, _spy_client(sent))
    rc = actions.action_update(_console(), [joker], dry_run=False, yes=True)
    assert rc == 0
    assert len(hub_calls) == 1 and hub_calls[0]["yes"] is True
    assert sorted(_subjects(sent)) == ["mon-app", "monapp"]
    assert all(job["kind"] == "app" for job in sent)


def test_update_hub_first_and_blocking(tmp_path, monkeypatch):
    """Le Hub passe TOUJOURS en premier et reste bloquant : en échec, aucune
    app n'est soumise — même quand il arrive en seconde position."""
    fx = _two_app_park(tmp_path)
    _park(monkeypatch, fx)
    _no_host_checks(monkeypatch)
    hub_calls: list[dict] = []
    _hub_spy(monkeypatch, hub_calls, rc=1)
    sent: list[dict] = []
    fake = _spy_client(sent)
    _engine(monkeypatch, fake)
    out = _console()
    rc = actions.action_update(out, ["monapp", "hub"], yes=True)
    assert rc == 1 and sent == [] and len(hub_calls) == 1
    assert "apps non mises à jour" in _console_text(out)


def test_update_hub_once_then_apps(tmp_path, monkeypatch):
    """``hub monapp hub`` : le Hub n'est soumis qu'UNE fois, avant les apps."""
    fx = _two_app_park(tmp_path)
    _park(monkeypatch, fx)
    _no_host_checks(monkeypatch)
    hub_calls: list[dict] = []
    _hub_spy(monkeypatch, hub_calls)
    sent: list[dict] = []
    fake = _spy_client(sent)
    _engine(monkeypatch, fake)
    rc = actions.action_update(_console(), ["hub", "monapp", "hub", "monapp"],
                               yes=True)
    assert rc == 0
    assert len(hub_calls) == 1 and _subjects(sent) == ["monapp"]


def test_update_unknown_target_is_refused_before_any_submission(tmp_path, monkeypatch):
    """Cible inconnue (faute de frappe) : refusée AVANT toute soumission — le
    Hub compris — avec le détail et le remède de la résolution d'identité."""
    fx = helpers.make_app_parc(tmp_path)
    _park(monkeypatch, fx)
    _no_host_checks(monkeypatch)
    hub_calls: list[dict] = []
    _hub_spy(monkeypatch, hub_calls)
    out = _console()
    rc = actions.action_update(out, ["hub", "inconnue"], yes=True)
    text = _console_text(out)
    assert rc == 1 and hub_calls == []
    assert "APP_SLUG=inconnue" in text and "hubctl update apps-scan" in text


@pytest.mark.parametrize("code", [2, 4])
def test_update_stops_on_confirmation_or_engine_loss(tmp_path, monkeypatch, code):
    """Confirmation impossible (2) ou moteur injoignable (4) : les apps
    suivantes ne sont pas soumises — la cause ne s'améliorera pas pour
    elles ; le code du moteur est rendu tel quel."""
    fx = _two_app_park(tmp_path)
    _park(monkeypatch, fx)
    _no_host_checks(monkeypatch)
    submitted: list[str] = []

    def fake_app(con, slug, **kw):
        submitted.append(slug)
        return code
    monkeypatch.setattr(actions, "action_update_app_via_engine", fake_app)
    rc = actions.action_update(_console(), ["monapp", "mon-app"], yes=False)
    assert rc == code and submitted == ["monapp"]


def test_update_without_target_lists_the_three_forms():
    """Garde défensive : sans cible, l'erreur nomme les trois formes."""
    with pytest.raises(ValueError) as caught:
        actions.action_update(console=mock.MagicMock(), targets=[])
    message = str(caught.value)
    for form in ("hub", "app <slug>", "apps-scan"):
        assert form in message


def test_action_update_sans_cible_leve_erreur():
    with pytest.raises(ValueError):
        actions.action_update(console=mock.MagicMock(), targets=[])


def test_action_update_all_menu_delegue(monkeypatch):
    """Le menu (action_update_all) conserve son comportement « tout »."""
    calls = {}

    def fake_action_update(console=None, targets=None, *, dry_run=False):
        calls["targets"] = targets
        return 0

    monkeypatch.setattr(actions, "action_update", fake_action_update)
    actions.action_update_all()
    assert calls["targets"] == ["*"]






def test_is_healthy_body_with_spaces_after_colon():
    """L'ancien code matchait '"status":"healthy"' littéralement → un corps
    `{"status": "healthy"}` (espace après le `:`, format json.dumps par défaut)
    n'était JAMAIS reconnu sain → health check faux négatif → rollbacks destructeurs.
    """
    assert actions._is_healthy_body('{"status": "healthy"}') is True


def test_is_healthy_body_without_spaces():
    assert actions._is_healthy_body('{"status":"healthy"}') is True


def test_is_healthy_body_with_extra_fields():
    assert actions._is_healthy_body('{"status": "healthy", "version": "1.2.3"}') is True


def test_is_healthy_body_unhealthy_status():
    assert actions._is_healthy_body('{"status": "unhealthy"}') is False
    assert actions._is_healthy_body('{"status":"starting"}') is False


def test_is_healthy_body_accepte_status_ok_apps_node():
    """Apps Node d'ancien template (ex. mon-app) : /api/health répond
    {"status":"ok", …} — reconnues saines au même titre que "healthy",
    sinon health check faux négatif systématique → rollback à chaque
    création d'atelier, quel que soit le timeout."""
    assert actions._is_healthy_body('{"status":"ok"}') is True
    assert actions._is_healthy_body('{"status":"ok","timestamp":"2026-10-10T16:33:12Z"}') is True
    assert actions._is_healthy_body('{"status": "OK"}') is False  # sensibilité exacte conservée


def test_is_healthy_body_non_json():
    assert actions._is_healthy_body("<html>404 Not Found</html>") is False
    assert actions._is_healthy_body("Service Unavailable") is False


def test_is_healthy_body_empty():
    assert actions._is_healthy_body("") is False
    assert actions._is_healthy_body(None) is False


# ── ALTER USER : échappement SQL du mot de passe (#3) ──


def test_build_alter_user_sql_escapes_single_quotes():
    """Un mot de passe contenant une apostrophe (ex: 'OConnor123') ne doit pas
    casser le ALTER USER ni permettre une injection SQL. Standard SQL : doubler
    les quotes à l'intérieur d'un string literal."""
    sql = actions._build_alter_user_sql("hubadmin", "My'Pass'Word")
    # Les ' internes au password sont doublées (échappement SQL) → pas d'injection.
    assert "My''Pass''Word" in sql
    # L'instruction reste bien formée (un seul statement, terminé par ;).
    assert sql.endswith(";")
    assert sql.count(";") == 1


def test_build_alter_user_sql_simple_password_unchanged():
    sql = actions._build_alter_user_sql("hubadmin", "plainsecret123")
    assert sql == "ALTER USER hubadmin WITH PASSWORD 'plainsecret123';"


def test_build_alter_user_sql_rejects_invalid_username():
    """Un POSTGRES_USER contenant un caractère non-identifiant doit être refusé
    (et non interpolé tel quel dans le SQL)."""
    import pytest
    with pytest.raises(ValueError):
        actions._build_alter_user_sql("hub';DROP--", "x")
    with pytest.raises(ValueError):
        actions._build_alter_user_sql("", "x")


def test_health_check_reads_app_port(tmp_path, monkeypatch):
    """H3: _health_check doit lire API_PORT du .env de l'app cible."""
    app_dir = tmp_path / "myapp"
    app_dir.mkdir()
    (app_dir / ".env").write_text("API_PORT=9999\n")
    monkeypatch.setattr(actions.hub_state, "active_apps_dir", lambda: tmp_path)

    curl_result = mock.Mock(stdout='{"status":"healthy"}', returncode=0)

    def fake_run(cmd, **kwargs):
        # Capture the URL to verify the port
        if "curl" in cmd:
            test_health_check_reads_app_port.curl_url = cmd[-1]
        return curl_result

    test_health_check_reads_app_port.curl_url = None
    monkeypatch.setattr(actions.subprocess, "run", fake_run)
    monkeypatch.setattr(actions.time, "sleep", lambda x: None)

    actions._health_check("myapp", timeout=1)

    assert "9999" in test_health_check_reads_app_port.curl_url, (
        f"health_check doit utiliser API_PORT=9999, URL vue: {test_health_check_reads_app_port.curl_url}"
    )


























# ── Task 2: _detect_host_ip ──

def test_detect_host_ip_returns_string():
    ip = actions._detect_host_ip()
    assert isinstance(ip, str)
    assert len(ip) > 0
    # Doit ressembler à une IP v4 ou v6
    parts = ip.split(".")
    if len(parts) == 4:
        assert all(0 <= int(p) <= 255 for p in parts)


def test_detect_host_ip_fallback(monkeypatch):
    import socket
    # Simule échec de connexion
    def fake_socket(*args, **kwargs):
        raise OSError("no route")
    monkeypatch.setattr(socket, "socket", fake_socket)
    ip = actions._detect_host_ip()
    assert ip == "127.0.0.1"  # fallback


# ── Task 1: action_logs + action_restart + _compose_file ──













# ── Task 2: health + db-shell ──

















def test_ensure_jwt_keys_skips_when_present(tmp_path, monkeypatch):
    from hubctl_cli import actions, hub_state
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "jwt_private_key.pem").write_text("x")
    (secrets / "jwt_public_key.pem").write_text("x")
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", tmp_path)
    with mock.patch.object(actions.utils, "run_shell") as rs:
        actions._ensure_jwt_keys(dry_run=False)
    rs.assert_not_called()


def test_ensure_jwt_keys_generates_when_missing(tmp_path, monkeypatch):
    from hubctl_cli import actions, hub_state
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", tmp_path)
    with mock.patch.object(actions.utils, "run_shell", return_value=0) as rs:
        actions._ensure_jwt_keys(mock.Mock(), dry_run=False)
    cmds = [c.args[0] for c in rs.call_args_list]
    assert any(c[:2] == ["openssl", "genrsa"] for c in cmds)
    assert any(c[:2] == ["openssl", "rsa"] for c in cmds)
    assert any(c[:2] == ["chmod", "600"] for c in cmds)


def test_ensure_jwt_keys_dry_run_no_openssl(tmp_path, monkeypatch):
    from hubctl_cli import actions, hub_state
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", tmp_path)
    with mock.patch.object(actions.utils, "run_shell", return_value=0) as rs:
        actions._ensure_jwt_keys(mock.Mock(), dry_run=True)
    cmds = [c.args[0] for c in rs.call_args_list]
    assert not any(c[:2] == ["openssl", "genrsa"] for c in cmds)


# ── Task 5: Blue-green helpers ──















# ── Task 6: Blue-green deploy ──













# ── Workshop create tests ([→] sans suppression de prod) ──

















    # Aucun effet secondaire : on ne doit pas avoir tenté de git pull.
    # (test passe si pas d'exception levée — le code retourne tôt avec un message.)


# ── Task 3: action_prod_deploy --copy-db (destructif, CLI-only) ──







# ── Task 4: action_workshop_remove ([×] suppression atelier) ──







# ── Task 2: action_vpn (helpers + sync + status) ──











    # Un warning a été imprimé (on vérifie juste que ça ne plante pas et que compose up a été appelé)






# ── Task 3: action_vpn on/off (flag DB + reconcile) ──









# ── Task 4: hook boot WG (action_start_stop start+hub → vpn sync) ──







def _raise(*a, **k):
    raise RuntimeError("boom")




# ── Task 3: _generate_dotenv tests ──

import secrets
import string


def _random_pwd(length=16):
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _mock_env_path(monkeypatch, tmp_path, exists=False):
    """Configure un HUB_DIR temporaire pour les tests de _generate_dotenv."""
    hub_dir = tmp_path / "HUB_base"
    hub_dir.mkdir(parents=True, exist_ok=True)
    if exists:
        (hub_dir / ".env").write_text("POSTGRES_PASSWORD=dummy\n")
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)
    return hub_dir


def test_generate_dotenv_creates_fresh(monkeypatch, tmp_path):
    hub_dir = _mock_env_path(monkeypatch, tmp_path, exists=False)
    console = _mock_console()
    result = actions._generate_dotenv(console, force=False, dry_run=False)
    assert result is not None
    assert "admin_username" in result
    assert "admin_password" in result
    assert len(result["admin_password"]) >= 12
    env_file = hub_dir / ".env"
    assert env_file.exists()
    content = env_file.read_text()
    assert "POSTGRES_PASSWORD=" in content
    assert "ADMIN_PASSWORD=" in content
    assert "SECRETS_ENCRYPTION_KEY=" in content
    assert "DATABASE_URL=" in content
    assert "POSTGRES_USER=hubadmin" in content


def test_generate_dotenv_prompt_overwrite(monkeypatch, tmp_path):
    _mock_env_path(monkeypatch, tmp_path, exists=True)
    console = _mock_console()
    # Non-TTY → doit abort sans confirmation
    import sys
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    result = actions._generate_dotenv(console, force=False, dry_run=False)
    assert result is None  # aborted


def test_generate_dotenv_force_overwrite(monkeypatch, tmp_path):
    hub_dir = _mock_env_path(monkeypatch, tmp_path, exists=True)
    console = _mock_console()
    result = actions._generate_dotenv(console, force=True, dry_run=False)
    assert result is not None
    assert "admin_password" in result
    env_file = hub_dir / ".env"
    content = env_file.read_text()
    assert "POSTGRES_PASSWORD=" in content
    # L'ancienne valeur ne doit pas apparaître
    assert "dummy" not in content


def test_generate_dotenv_dry_run_no_write(monkeypatch, tmp_path):
    hub_dir = _mock_env_path(monkeypatch, tmp_path, exists=False)
    console = _mock_console()
    result = actions._generate_dotenv(console, force=False, dry_run=True)
    assert result is not None
    assert "admin_password" in result
    env_file = hub_dir / ".env"
    assert not env_file.exists()  # rien écrit sur le disque


def test_generate_dotenv_creates_env_from_template(monkeypatch, tmp_path):
    """Vérifie que toutes les variables obligatoires du docker-compose sont présentes."""
    hub_dir = _mock_env_path(monkeypatch, tmp_path, exists=False)
    console = _mock_console()
    result = actions._generate_dotenv(console, force=False, dry_run=False)
    env_file = hub_dir / ".env"
    content = env_file.read_text()
    required_vars = [
        "POSTGRES_USER=", "POSTGRES_PASSWORD=", "POSTGRES_DB=",
        "ADMIN_USERNAME=", "ADMIN_PASSWORD=", "ADMIN_EMAIL=",
        "SECRETS_ENCRYPTION_KEY=", "DATABASE_URL=",
        "HUB_API_PORT=", "HUB_FRONTEND_PORT=", "HUB_HTTPS_PORT=",
        "ALLOWED_ORIGINS=", "APP_WHITELIST_NETWORKS=",
        "HOST_UID=", "HOST_DOCKER_GID=",
    ]
    for var in required_vars:
        assert var in content, f"Variable obligatoire manquante: {var}"

def test_generate_dotenv_whitelist_includes_host_subnet(monkeypatch, tmp_path):
    """La whitelist générée inclut le /24 du subnet détecté de l'hôte.

    Avant : APP_WHITELIST_NETWORKS était en dur (10.42.0.0/16,192.168.1.0/24)
    → allocate-ports/auto-enregistrement en 403 sur toute machine hors
    192.168.1.0/24 (constaté fresh-install Debian, subnet 10.0.2.0/24).
    """
    hub_dir = _mock_env_path(monkeypatch, tmp_path, exists=False)
    console = _mock_console()
    monkeypatch.setattr(actions, "_detect_host_ip", lambda: "10.0.2.15")
    result = actions._generate_dotenv(console, force=False, dry_run=False)
    assert result is not None
    content = (hub_dir / ".env").read_text()
    assert "APP_WHITELIST_NETWORKS=10.42.0.0/16,10.0.2.0/24" in content
    # Le subnet magique legacy ne doit plus apparaître quand le subnet réel
    # est détecté
    assert "192.168.1.0/24" not in content

def test_generate_dotenv_whitelist_fallback_loopback(monkeypatch, tmp_path):
    """Sans réseau détecté (IP loopback), la whitelist legacy est conservée."""
    hub_dir = _mock_env_path(monkeypatch, tmp_path, exists=False)
    console = _mock_console()
    monkeypatch.setattr(actions, "_detect_host_ip", lambda: "127.0.0.1")
    result = actions._generate_dotenv(console, force=False, dry_run=False)
    assert result is not None
    content = (hub_dir / ".env").read_text()
    assert "APP_WHITELIST_NETWORKS=10.42.0.0/16,192.168.1.0/24" in content

    # Fernet key doit être valide
    import re
    fkey_match = re.search(r"SECRETS_ENCRYPTION_KEY=(\S+)", content)
    assert fkey_match
    from cryptography.fernet import Fernet
    Fernet(fkey_match.group(1))  # ne doit pas lever d'exception


# ── action_bootstrap tests ──

def _patch_bootstrap_mocks(monkeypatch, tmp_path):
    """Setup commun pour les tests d'action_bootstrap."""
    hub_dir = tmp_path / "HUB_base"
    hub_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)
    monkeypatch.setattr(actions.hub_state, "PARC_ROOT", tmp_path)
    monkeypatch.setattr(actions.hub_state, "APPS_DIR", tmp_path / "APPS")
    # Mock docker
    mock_docker_check = mock.Mock(return_value=True)
    monkeypatch.setattr(actions.hub_state, "check_docker", mock_docker_check)
    # Ne pas écrire dans le vrai ~/.bashrc / ~/.config/poulidor/parc.sh du user
    monkeypatch.setattr(actions, "_install_shell_marker", lambda *a, **kw: None)
    # Ni toucher au token hôte / aux unités systemd hubctl-atelier et
    # hubctl-update réelles
    monkeypatch.setattr(actions, "_ensure_atelier_service", lambda *a, **kw: None)
    monkeypatch.setattr(actions, "_ensure_update_service", lambda *a, **kw: None)
    return hub_dir


def test_action_bootstrap_full_flow(monkeypatch, tmp_path):
    """Test du flux complet avec mocks."""
    hub_dir = _patch_bootstrap_mocks(monkeypatch, tmp_path)
    console = _mock_console()
    # Créer le docker-compose.yml pour que hub_make ne faille pas
    (hub_dir / "docker-compose.yml").write_text("services: {}\n")
    (hub_dir / "Makefile").write_text("up-prod:\n\tdocker compose up -d\n")
    (hub_dir / "secrets").mkdir(exist_ok=True)

    with mock.patch.object(actions, "_generate_dotenv",
                           return_value={"admin_username": "admin", "admin_password": "testpwd", "host_ip": "10.0.0.1"}) as mock_gen, \
         mock.patch.object(actions, "_ensure_jwt_keys") as mock_jwt, \
         mock.patch.object(actions, "_cleanup_existing_hub_containers") as mock_cleanup, \
         mock.patch.object(actions, "_sync_db_password_if_needed") as mock_sync, \
         mock.patch.object(actions, "hub_make", return_value=0) as mock_make, \
         mock.patch.object(actions, "_health_check", return_value=True) as mock_health, \
         mock.patch.object(actions, "disk_guard", return_value=True):
        result = actions.action_bootstrap(console, force=False, dry_run=False)

    assert result == 0
    mock_gen.assert_called_once()
    mock_jwt.assert_called_once()
    mock_cleanup.assert_called_once()
    mock_make.assert_called_once()
    mock_health.assert_called_once()
    # Vérifie que le résumé a été affiché
    assert console.print.call_count >= 1


def test_action_bootstrap_fails_when_no_dotenv_generated(monkeypatch, tmp_path):
    _patch_bootstrap_mocks(monkeypatch, tmp_path)
    console = _mock_console()
    with mock.patch.object(actions, "_generate_dotenv", return_value=None):
        result = actions.action_bootstrap(console, force=False, dry_run=False)
    assert result == 1


def test_action_bootstrap_fails_when_make_fails(monkeypatch, tmp_path):
    hub_dir = _patch_bootstrap_mocks(monkeypatch, tmp_path)
    (hub_dir / "docker-compose.yml").write_text("services: {}\n")
    (hub_dir / "Makefile").write_text("up-prod:\n\tdocker compose up -d\n")
    (hub_dir / "secrets").mkdir(exist_ok=True)
    console = _mock_console()
    with mock.patch.object(actions, "_generate_dotenv",
                           return_value={"admin_username": "admin", "admin_password": "x", "host_ip": "1.2.3.4"}), \
         mock.patch.object(actions, "_ensure_jwt_keys"), \
         mock.patch.object(actions, "_cleanup_existing_hub_containers"), \
         mock.patch.object(actions, "_sync_db_password_if_needed"), \
         mock.patch.object(actions, "hub_make", return_value=1):
        result = actions.action_bootstrap(console, force=False, dry_run=False)
    assert result == 1


def test_action_bootstrap_fails_when_health_fails(monkeypatch, tmp_path):
    hub_dir = _patch_bootstrap_mocks(monkeypatch, tmp_path)
    (hub_dir / "docker-compose.yml").write_text("services: {}\n")
    (hub_dir / "Makefile").write_text("up-prod:\n\tdocker compose up -d\n")
    (hub_dir / "secrets").mkdir(exist_ok=True)
    console = _mock_console()
    with mock.patch.object(actions, "_generate_dotenv",
                           return_value={"admin_username": "admin", "admin_password": "x", "host_ip": "1.2.3.4"}), \
         mock.patch.object(actions, "_ensure_jwt_keys"), \
         mock.patch.object(actions, "_cleanup_existing_hub_containers"), \
         mock.patch.object(actions, "_sync_db_password_if_needed"), \
         mock.patch.object(actions, "hub_make", return_value=0), \
         mock.patch.object(actions, "_health_check", return_value=False):
        result = actions.action_bootstrap(console, force=False, dry_run=False)
    assert result == 1


def test_action_bootstrap_dry_run(monkeypatch, tmp_path):
    hub_dir = _patch_bootstrap_mocks(monkeypatch, tmp_path)
    (hub_dir / "docker-compose.yml").write_text("services: {}\n")
    (hub_dir / "Makefile").write_text("up-prod:\n\tdocker compose up -d\n")
    (hub_dir / "secrets").mkdir(exist_ok=True)
    console = _mock_console()
    with mock.patch.object(actions, "_generate_dotenv",
                           return_value={"admin_username": "admin", "admin_password": "drypwd", "host_ip": "1.1.1.1"}), \
         mock.patch.object(actions, "_ensure_jwt_keys") as jwt_mock, \
         mock.patch.object(actions, "_sync_db_password_if_needed") as sync_mock, \
         mock.patch.object(actions, "hub_make", return_value=0) as make_mock:
        result = actions.action_bootstrap(console, force=False, dry_run=True)
    assert result == 0
    # En dry-run, hub_make ne doit pas être appelé
    make_mock.assert_not_called()


# ── _cleanup_existing_hub_containers ──

def test_cleanup_calls_compose_down_then_rm_orphans(monkeypatch, tmp_path):
    """compose down gracieux + docker rm -f pour les conteneurs orphelins."""
    hub_dir = tmp_path / "HUB_base"
    hub_dir.mkdir(parents=True, exist_ok=True)
    (hub_dir / "docker-compose.yml").write_text("services: {}\n")
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if "inspect" in cmd:
            name = cmd[-1]
            return mock.Mock(returncode=0 if name == "hub-db" else 1)
        return mock.Mock(returncode=0)

    monkeypatch.setattr(actions.subprocess, "run", fake_run)
    actions._cleanup_existing_hub_containers(console=_mock_console(), dry_run=False)

    # compose down a été appelé
    assert any("down" in c for c in calls)
    # hub-db existait → docker rm -f hub-db
    rm_calls = [c for c in calls if "rm" in c]
    assert any("hub-db" in c for c in rm_calls)
    # hub-api et hub-frontend n'existaient pas → pas de rm
    assert not any("hub-api" in c for c in rm_calls)
    assert not any("hub-frontend" in c for c in rm_calls)


def test_cleanup_dry_run_no_docker_commands(monkeypatch, tmp_path):
    """En dry-run, aucune commande docker n'est exécutée."""
    hub_dir = tmp_path / "HUB_base"
    hub_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)

    calls = []
    monkeypatch.setattr(actions.subprocess, "run",
                        lambda *a, **kw: calls.append(a) or mock.Mock(returncode=0))
    actions._cleanup_existing_hub_containers(console=_mock_console(), dry_run=True)
    assert len(calls) == 0


def test_cleanup_no_orphans_means_no_rm(monkeypatch, tmp_path):
    """Si aucun conteneur n'existe (inspect retourne 1), pas de docker rm."""
    hub_dir = tmp_path / "HUB_base"
    hub_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return mock.Mock(returncode=1)  # tous les inspect échouent

    monkeypatch.setattr(actions.subprocess, "run", fake_run)
    actions._cleanup_existing_hub_containers(console=_mock_console(), dry_run=False)

    rm_calls = [c for c in calls if "rm" in c]
    assert len(rm_calls) == 0


# ── _sync_db_password_if_needed ──

def test_sync_db_password_skips_when_no_volume(monkeypatch, tmp_path):
    """Si le volume PostgreSQL n'existe pas (fresh install), la fonction skip."""
    hub_dir = tmp_path / "HUB_base"
    hub_dir.mkdir(parents=True, exist_ok=True)
    (hub_dir / ".env").write_text("POSTGRES_PASSWORD=newpass\nPOSTGRES_USER=hubadmin\n")
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)

    calls = []
    monkeypatch.setattr(actions.subprocess, "run",
                        lambda *a, **kw: calls.append(a) or mock.Mock(returncode=0, stdout=""))

    actions._sync_db_password_if_needed(console=_mock_console(), dry_run=False)
    # Seul l'appel `docker volume ls` doit avoir lieu
    assert len(calls) == 1
    assert "volume" in calls[0][0] and "ls" in calls[0][0]


def test_sync_db_password_syncs_when_volume_exists(monkeypatch, tmp_path):
    """Si le volume existe, la fonction démarre le DB, attend qu'il soit sain, puis ALTER USER."""
    hub_dir = tmp_path / "HUB_base"
    hub_dir.mkdir(parents=True, exist_ok=True)
    (hub_dir / ".env").write_text("POSTGRES_PASSWORD=newpass123\nPOSTGRES_USER=hubadmin\n")
    (hub_dir / "docker-compose.yml").write_text("services: {}\n")
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)

    calls = []
    psql_inputs = []

    def fake_run(cmd, **kwargs):
        cmd_list = list(cmd)
        calls.append(cmd_list)
        if "volume" in cmd_list and "ls" in cmd_list:
            return mock.Mock(returncode=0, stdout="hub_base_postgres_data\n")
        if "inspect" in cmd_list:
            return mock.Mock(returncode=0, stdout="healthy\n")
        if "psql" in cmd_list:
            psql_inputs.append(kwargs.get("input", ""))
            return mock.Mock(returncode=0, stdout="ALTER ROLE\n", stderr="")
        return mock.Mock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(actions.subprocess, "run", fake_run)

    actions._sync_db_password_if_needed(console=_mock_console(), dry_run=False)

    # Le ALTER USER doit avoir été appelé avec le bon mot de passe
    psql_calls = [c for c in calls if "psql" in c]
    assert len(psql_calls) == 1
    # La connexion psql doit utiliser POSTGRES_USER (hubadmin), pas 'postgres'
    assert "hubadmin" in psql_calls[0]
    # Le mot de passe doit être passé via stdin (input=)
    assert len(psql_inputs) == 1
    assert "newpass123" in psql_inputs[0]


def test_sync_db_password_dry_run_no_docker(monkeypatch, tmp_path):
    """En dry-run, aucune commande docker n'est exécutée."""
    hub_dir = tmp_path / "HUB_base"
    hub_dir.mkdir(parents=True, exist_ok=True)
    (hub_dir / ".env").write_text("POSTGRES_PASSWORD=x\n")
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", hub_dir)

    calls = []
    monkeypatch.setattr(actions.subprocess, "run",
                        lambda *a, **kw: calls.append(a) or mock.Mock(returncode=0))

    actions._sync_db_password_if_needed(console=_mock_console(), dry_run=True)
    assert len(calls) == 0


# ── Fonctions d'installation d'app ──
# Le déploiement d'une app passe par le moteur de jobs (livraison 2, tâche 13) :
# le `.env` naît de `engine_env.render_app_env` (test_engine_env,
# test_engine_tx_install) ; ce qui reste côté CLI — aperçu de la source, ops
# Hub, soumission, certificat, coffre — est testé dans test_app_install.py.


# ── Task 5: _build_and_start_app + _sync_app_coffre ──





# ── _sync_app_coffre ──





# ── action_add_app (flow complet) ──

    # Pas d'exception = succès




    # Le dossier doit être supprimé
    # (selon l'implémentation, soit shutil.rmtree, soit un check)




# ── regressions: sync_app_coffre vers le coffre reel ──



    # Ne doit pas lever d'exception


# ── Task 6 : ports réels dans résumé + OIDC_ISSUER (correctif changement de port) ──


def test_summary_urls_uses_configured_ports(tmp_path, monkeypatch):
    """Le résumé affiche les ports du .env, pas 80/8000 en dur."""
    env_dir = tmp_path / "HUB_base"
    env_dir.mkdir()
    (env_dir / ".env").write_text(
        "HUB_FRONTEND_PORT=18080\nHUB_HTTPS_PORT=18443\nHUB_API_PORT=18000\n")
    # HUB_DIR = dossier contenant le .env (cf. _mock_env_path)
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", env_dir)
    urls = dict(actions._summary_urls("192.0.2.7"))
    assert urls["Hub (HTTPS)"] == "https://192.0.2.7:18443"
    assert urls["Hub (HTTP)"] == "http://192.0.2.7:18080"
    assert urls["API"] == "http://192.0.2.7:18000"


def test_summary_urls_defaults_when_env_empty(tmp_path, monkeypatch):
    """Sans .env renseigné : https sans :443, API sur :8000."""
    env_dir = tmp_path / "HUB_base"
    env_dir.mkdir()
    (env_dir / ".env").write_text("")
    # HUB_DIR = dossier contenant le .env (cf. _mock_env_path)
    monkeypatch.setattr(actions.hub_state, "HUB_DIR", env_dir)
    urls = dict(actions._summary_urls("192.0.2.7"))
    assert urls["Hub (HTTPS)"] == "https://192.0.2.7"
    # Défaut 80 → port implicite (http sans port), cf. spec _summary_urls
    assert urls["Hub (HTTP)"] == "http://192.0.2.7"
    assert urls["API"] == "http://192.0.2.7:8000"


def test_generate_dotenv_issuer_matches_api_port(monkeypatch, tmp_path):
    """OIDC_ISSUER du template = http://{host_ip}:{HUB_API_PORT du .env généré}.

    Adaptation à la mécanique réelle (pas de helper _generate_dotenv_content) :
    on génère le .env dans un HUB_DIR temporaire et on compare les deux valeurs
    écrites — le contrat est la cohérence issuer ↔ HUB_API_PORT.
    """
    hub_dir = _mock_env_path(monkeypatch, tmp_path, exists=False)
    console = _mock_console()
    monkeypatch.setattr(actions, "_detect_host_ip", lambda: "192.0.2.7")
    result = actions._generate_dotenv(console, force=True, dry_run=False)
    assert result is not None
    content = (hub_dir / ".env").read_text()
    issuer_line = next(l for l in content.splitlines() if l.startswith("OIDC_ISSUER="))
    api_port_line = next(l for l in content.splitlines() if l.startswith("HUB_API_PORT="))
    port = api_port_line.split("=", 1)[1].strip()
    assert issuer_line == f"OIDC_ISSUER=http://192.0.2.7:{port}"


# ── action_atelier_close_all (--close-all : fermeture en masse des ateliers) ──


def _ws_app(name):
    return actions.hub_state.AppInfo(
        name=name, path=Path(name), version="1.0.0", git_dirty=False, size_bytes=0)


def test_close_all_sans_ateliers(monkeypatch):
    """Aucun atelier actif → message + rc 0, aucune suppression."""
    monkeypatch.setattr(actions.hub_state, "get_workshop_apps", lambda: [])
    removed = []
    monkeypatch.setattr(actions, "_remove_workshop",
                        lambda c, slug, dry_run=False: removed.append(slug) or True)
    rc = actions.action_atelier_close_all(_mock_console())
    assert rc == 0
    assert removed == []


def test_close_all_ferme_chaque_atelier(monkeypatch):
    """Un atelier par app détectée, dans l'ordre, via _remove_workshop.

    NB : APPS_DIR n'est pas patché ici (historique) — depuis Task 5 le succès
   vide le manifeste des groupes : on isole ``clear_all`` pour que la suite
    n'efface jamais l'état réel du parc.
    """
    monkeypatch.setattr(actions.hub_state, "get_workshop_apps",
                        lambda: [_ws_app("app-exemple"), _ws_app("suivi-exemple")])
    monkeypatch.setattr(actions, "_ws_read_env",
                        lambda slug: {"APP_SLUG": f"{slug}-ws", "WS_REF": "main",
                                      "WS_COMMIT": "abc12345def67890"})
    monkeypatch.setattr(actions.ws_groups, "clear_all", lambda: None)
    removed = []
    monkeypatch.setattr(actions, "_remove_workshop",
                        lambda c, slug, dry_run=False: removed.append(slug) or True)
    rc = actions.action_atelier_close_all(_mock_console(), oui=True)
    assert removed == ["app-exemple", "suivi-exemple"]
    assert rc == 0


def test_close_all_continue_sur_echec(monkeypatch):
    """Un atelier en échec n'interrompt pas les suivants ; rc = 1."""
    monkeypatch.setattr(actions.hub_state, "get_workshop_apps",
                        lambda: [_ws_app("a"), _ws_app("b")])
    monkeypatch.setattr(actions, "_ws_read_env", lambda slug: {})
    calls = []

    def fake_remove(con, slug, dry_run=False):
        calls.append(slug)
        return slug != "a"  # « a » échoue

    monkeypatch.setattr(actions, "_remove_workshop", fake_remove)
    rc = actions.action_atelier_close_all(_mock_console(), oui=True)
    assert calls == ["a", "b"], "l'échec de « a » ne doit pas bloquer « b »"
    assert rc == 1


def test_close_all_exception_compte_comme_echec(monkeypatch):
    """Une exception de _remove_workshop est capturée, comptée, rc = 1."""
    monkeypatch.setattr(actions.hub_state, "get_workshop_apps",
                        lambda: [_ws_app("a"), _ws_app("b")])
    monkeypatch.setattr(actions, "_ws_read_env", lambda slug: {})

    def boom(con, slug, dry_run=False):
        if slug == "a":
            raise RuntimeError("docker down")
        return True

    monkeypatch.setattr(actions, "_remove_workshop", boom)
    rc = actions.action_atelier_close_all(_mock_console(), oui=True)
    assert rc == 1


def test_close_all_refuse_non_interactif_sans_oui(monkeypatch):
    """Non-TTY sans --yes → refus (rc 2), aucune suppression."""
    import sys
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(actions.hub_state, "get_workshop_apps", lambda: [_ws_app("app-exemple")])
    monkeypatch.setattr(actions, "_ws_read_env", lambda slug: {})
    removed = []
    monkeypatch.setattr(actions, "_remove_workshop",
                        lambda c, slug, dry_run=False: removed.append(slug) or True)
    rc = actions.action_atelier_close_all(_mock_console())
    assert removed == []
    assert rc == 2


def test_close_all_confirmation_negative(monkeypatch):
    """Réponse négative à la confirmation → annulation propre (rc 0)."""
    import builtins
    import sys
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda *a: "n")
    monkeypatch.setattr(actions.hub_state, "get_workshop_apps", lambda: [_ws_app("app-exemple")])
    monkeypatch.setattr(actions, "_ws_read_env", lambda slug: {})
    removed = []
    monkeypatch.setattr(actions, "_remove_workshop",
                        lambda c, slug, dry_run=False: removed.append(slug) or True)
    rc = actions.action_atelier_close_all(_mock_console())
    assert removed == []
    assert rc == 0


def test_close_all_confirmation_positive(monkeypatch):
    """Réponse positive à la confirmation → fermeture (clear_all isolé : les
    chemins non patchés ici ne doivent jamais toucher le manifeste réel)."""
    import builtins
    import sys
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda *a: "o")
    monkeypatch.setattr(actions.hub_state, "get_workshop_apps", lambda: [_ws_app("app-exemple")])
    monkeypatch.setattr(actions, "_ws_read_env", lambda slug: {})
    monkeypatch.setattr(actions.ws_groups, "clear_all", lambda: None)
    removed = []
    monkeypatch.setattr(actions, "_remove_workshop",
                        lambda c, slug, dry_run=False: removed.append(slug) or True)
    rc = actions.action_atelier_close_all(_mock_console())
    assert removed == ["app-exemple"]
    assert rc == 0


def test_close_all_dry_run_propage_dry_run(monkeypatch):
    """--dry-run global : _remove_workshop appelé avec dry_run=True."""
    monkeypatch.setattr(actions.hub_state, "get_workshop_apps", lambda: [_ws_app("app-exemple")])
    monkeypatch.setattr(actions, "_ws_read_env", lambda slug: {})
    calls = []
    monkeypatch.setattr(actions, "_remove_workshop",
                        lambda c, slug, dry_run=False: calls.append((slug, dry_run)) or True)
    rc = actions.action_atelier_close_all(_mock_console(), dry_run=True, oui=True)
    assert calls == [("app-exemple", True)]
    assert rc == 0


# ── précheck `app install` : plancher compose/buildx (A1, non bloquant) ─────


def _recording_console():
    """Console d'enregistrement large : les assertions portent sur le texte,
    jamais sur l'enroulement à 80 colonnes de rich (cf. test_doctor)."""
    from rich.console import Console
    return Console(record=True, width=250)


def _patch_precheck_env(monkeypatch, tmp_path, compose, buildx):
    """Précheck isolé : hub sain, Docker joignable, APPS/ créable — et les
    deux lectures de version toolchain simulées (jamais de subprocess réel)."""
    monkeypatch.setattr(actions, "_hub_precheck", lambda con: True)
    monkeypatch.setattr(actions.hub_state, "check_docker", lambda: True)
    monkeypatch.setattr(actions.hub_state, "APPS_DIR", tmp_path / "APPS")
    monkeypatch.setattr(actions.park_checks, "_compose_version", lambda: compose)
    monkeypatch.setattr(actions.park_checks, "_buildx_version", lambda: buildx)


def test_install_precheck_toolchain_avertit_sans_bloquer(monkeypatch, tmp_path):
    """Combo compose < 5.7.0 + buildx ≥ 0.37.2 : une ligne ⚠ avant le clone,
    mais le précheck reste un succès — l'installation n'est PAS bloquée.

    Cadrage docker 29 (option A1) : c'est le `make build` post-install qui
    gate sur un combo cassé, pas l'installation elle-même.
    """
    _patch_precheck_env(monkeypatch, tmp_path, (5, 6, 1), (0, 39, 1))
    con = _recording_console()
    assert actions._install_precheck(con) is True
    out = con.export_text()
    assert "⚠" in out
    assert "builds d'apps fines bloqués" in out
    assert "docker-compose-plugin" in out


def test_install_precheck_toolchain_info_preventive(monkeypatch, tmp_path):
    """Info préventive (compose < 5.7.0 + buildx ancien) : rendue en ℹ cyan,
    PAS en ⚠ — contrat Finding.info (« ne compte jamais comme un problème »,
    park_checks.py) ; cohérent avec le rendu doctor (ℹ cyan, actions.py).
    Le remède est déjà dans le detail de l'info : pas de suffixe remède."""
    _patch_precheck_env(monkeypatch, tmp_path, (5, 6, 1), (0, 30, 5))
    con = _recording_console()
    assert actions._install_precheck(con) is True
    out = con.export_text()
    assert "ℹ" in out
    assert "⚠" not in out


def test_install_precheck_toolchain_sain_silencieux(monkeypatch, tmp_path):
    """Combo sain (5.8.1 + 0.39.1) : aucun ⚠, le précheck reste identique."""
    _patch_precheck_env(monkeypatch, tmp_path, (5, 8, 1), (0, 39, 1))
    con = _recording_console()
    assert actions._install_precheck(con) is True
    assert "⚠" not in con.export_text()


def test_install_precheck_toolchain_docker_absent_silencieux(monkeypatch, tmp_path):
    """Docker/compose absents (lecture None) : aucun ⚠, jamais un crash du
    précheck — `check_docker` a déjà son propre message dans ce cas."""
    _patch_precheck_env(monkeypatch, tmp_path, None, None)
    con = _recording_console()
    assert actions._install_precheck(con) is True
    assert "⚠" not in con.export_text()


# ── hubctl app remove <slug> ─────────────────────────────────────────────────


def _remove_env(tmp_path, monkeypatch):
    """APPS/<slug> existant (avec compose) + backups redirigés vers tmp_path."""
    apps_dir = tmp_path / "APPS"
    app = apps_dir / "mon-app"
    app.mkdir(parents=True)
    (app / "docker-compose.yml").write_text("services: {}\n")
    monkeypatch.setattr(actions.hub_state, "APPS_DIR", apps_dir)
    monkeypatch.setattr(actions.hub_state, "backups_dir", lambda: tmp_path / "backups")
    return apps_dir, app


def test_app_remove_refuse_sans_yes_en_non_interactif(tmp_path, monkeypatch):
    """Sans --yes ni callable de confirmation (non-interactif) : refus clair
    (« --yes requis »), RIEN n'est exécuté — pas de down, backup ni rmtree."""
    apps_dir, app = _remove_env(tmp_path, monkeypatch)
    console = mock.Mock()
    with mock.patch.object(actions.utils, "run_shell") as rs, \
         mock.patch.object(actions.shutil, "rmtree") as rm:
        rc = actions.action_app_remove(console, "mon-app", yes=False)
    assert rc == 1
    rs.assert_not_called()
    rm.assert_not_called()
    assert app.exists()
    assert not list((tmp_path / "backups").glob("mon-app-*.tar.gz"))


def test_app_remove_yes_execute_dans_l_ordre(tmp_path, monkeypatch):
    """--yes : compose down -v, puis backup tar.gz, puis rmtree — ordre vérifié,
    archive créée, app retirée, code 0."""
    apps_dir, app = _remove_env(tmp_path, monkeypatch)
    console = mock.Mock()
    calls = []
    real_tar_open = actions.tarfile.open
    real_rmtree = actions.shutil.rmtree

    def fake_run_shell(cmd, **kwargs):
        calls.append(tuple(cmd))
        return 0

    def fake_tar_open(archive, mode):
        calls.append(("backup",))
        return real_tar_open(archive, mode)

    def fake_rmtree(path, **kwargs):
        calls.append(("rmtree",))
        return real_rmtree(path, **kwargs)

    with mock.patch.object(actions.utils, "run_shell", side_effect=fake_run_shell), \
         mock.patch.object(actions.tarfile, "open", side_effect=fake_tar_open), \
         mock.patch.object(actions.shutil, "rmtree", side_effect=fake_rmtree):
        rc = actions.action_app_remove(console, "mon-app", yes=True)
    assert rc == 0
    downs = [c for c in calls if isinstance(c, tuple) and "down" in c]
    assert len(downs) == 1 and "-v" in downs[0]
    assert calls.index(("backup",)) < calls.index(("rmtree",))
    assert calls.index(downs[0]) < calls.index(("backup",))
    assert calls.index(downs[0]) < calls.index(("rmtree",))
    assert not app.exists()
    backups = list((tmp_path / "backups").glob("mon-app-*.tar.gz"))
    assert len(backups) == 1


def test_app_remove_dry_run_plan_sans_execution(tmp_path, monkeypatch):
    """dry-run : le plan est affiché, rien n'est exécuté — l'app reste en place,
    pas d'archive."""
    apps_dir, app = _remove_env(tmp_path, monkeypatch)
    console = mock.Mock()
    with mock.patch.object(actions.utils, "run_shell") as rs, \
         mock.patch.object(actions.tarfile, "open") as tf, \
         mock.patch.object(actions.shutil, "rmtree") as rm:
        rc = actions.action_app_remove(console, "mon-app", yes=True, dry_run=True)
    assert rc == 0
    rs.assert_not_called()
    tf.assert_not_called()
    rm.assert_not_called()
    assert app.exists()


def test_app_remove_slug_inexistant_erreur_claire(tmp_path, monkeypatch):
    """App absente de APPS/ → code 1, message clair, rien n'est exécuté."""
    apps_dir = tmp_path / "APPS"
    apps_dir.mkdir()
    monkeypatch.setattr(actions.hub_state, "APPS_DIR", apps_dir)
    monkeypatch.setattr(actions.hub_state, "backups_dir", lambda: tmp_path / "backups")
    console = mock.Mock()
    with mock.patch.object(actions.utils, "run_shell") as rs, \
         mock.patch.object(actions.shutil, "rmtree") as rm:
        rc = actions.action_app_remove(console, "inconnue", yes=True)
    assert rc == 1
    rs.assert_not_called()
    rm.assert_not_called()


def test_app_remove_confirmation_refusee_n_execute_rien(tmp_path, monkeypatch):
    """Confirmation interactive refusée (confirm → False) : rien n'est exécuté,
    code 1."""
    apps_dir, app = _remove_env(tmp_path, monkeypatch)
    console = mock.Mock()
    confirm = mock.Mock(return_value=False)
    with mock.patch.object(actions.utils, "run_shell") as rs, \
         mock.patch.object(actions.shutil, "rmtree") as rm:
        rc = actions.action_app_remove(console, "mon-app", confirm=confirm)
    assert rc == 1
    confirm.assert_called_once()
    rs.assert_not_called()
    rm.assert_not_called()
    assert app.exists()


def test_app_remove_confirmation_acceptee_execute(tmp_path, monkeypatch):
    """Confirmation interactive acceptée (confirm → True) : la suppression
    s'exécute, code 0."""
    apps_dir, app = _remove_env(tmp_path, monkeypatch)
    console = mock.Mock()
    confirm = mock.Mock(return_value=True)
    with mock.patch.object(actions.utils, "run_shell", return_value=0), \
         mock.patch.object(actions.shutil, "rmtree", side_effect=actions.shutil.rmtree):
        rc = actions.action_app_remove(console, "mon-app", confirm=confirm)
    assert rc == 0
    assert not app.exists()

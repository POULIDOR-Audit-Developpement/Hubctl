# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine.py — point d'entrée ``hubctl engine run <job-id>`` et
passage de témoin (tâche 12 du plan « refonte du système de mise à jour »).

Contrats testés :
- AUCUN import différé dans les modules ``engine_*.py`` (spec §7) : la
  bascule remplace les fichiers du parc sous les pieds du job — le code
  en mémoire ne doit jamais mélanger deux versions ;
- :func:`hubctl_cli.engine.handover` : quand le code de hubctl a changé
  sous les pieds du démon (empreinte ≠ ``HUBCTL_ENGINE_FINGERPRINT``), le
  job tue son père (``HUBCTL_ENGINE_PARENT_PID``) — le ``Restart=
  on-failure`` de l'unité INCHANGÉE relance le code neuf, qui rattache le
  journal (spec §19). Le témoin n'est passé QUE par le job, jamais par le
  démon, et :func:`handover` ne lève JAMAIS ;
- :func:`hubctl_cli.engine.run_job` : job inconnu → 2 (jamais d'état
  écrit) ; ``kind`` ni ``hub`` ni ``app`` → ``failed`` + 1 ; toute exception
  inattendue → ``failed`` (``rollback_failed`` si l'état était
  ``rolling_back``) avec la cause dans ``error`` ;
- dispatch par ``kind`` (livraison 2, tâche 11) : ``app`` construit une
  ``AppTx`` avec les exécuteurs réels du moteur et pilote
  ``execute_app`` — mise à jour comme installation ; sans identité complète
  dans la requête, le job finit ``failed`` raison ``identity``, message
  clair, retour 1.

Les jobs ``app`` vivent ici sur la fixture de parc (``engine_helpers``) : le
vrai démon tourne sur cette machine, aucun test ne touche au vrai parc ni à
docker — ``run_job`` lit le parc et les exécuteurs sur les modules à chaque
appel, et les tests les remplacent pour la durée du test (``_engine_seams``).
"""
import ast
import os
import shutil
from pathlib import Path

import pytest

from hubctl_cli import engine
from hubctl_cli import engine_journal as jrn
from hubctl_cli import engine_proc as proc
from hubctl_cli import engine_tx as txmod
from hubctl_cli.tests import engine_helpers as helpers
from hubctl_cli.tests.test_engine_tx_app import (_app_docker, _docker_failing,
                                                 _healthy)


# ── Aucun import différé (spec §7) ──────────────────────────────────────────


def test_engine_modules_have_no_deferred_imports():
    pkg = Path(engine.__file__).parent
    for path in sorted(pkg.glob("engine*.py")):
        tree = ast.parse(path.read_text())
        offenders = [n.lineno for n in ast.walk(tree)
                     if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                     for s in ast.walk(n) if isinstance(s, (ast.Import, ast.ImportFrom))]
        assert offenders == [], f"{path.name}: imports différés lignes {offenders}"


# ── Passage de témoin (spec §19, déclenché par le JOB) ──────────────────────


def test_handover_kills_parent_only_when_code_changed(monkeypatch, tmp_path):
    kills = []
    monkeypatch.setattr(engine.os, "kill", lambda pid, sig: kills.append(pid))
    monkeypatch.setenv("HUBCTL_ENGINE_PARENT_PID", "4242")
    monkeypatch.setenv("HUBCTL_ENGINE_FINGERPRINT", "same")
    monkeypatch.setattr(engine, "code_fingerprint", lambda d: "same")
    engine.handover()                                   # code inchangé → rien
    assert kills == []
    monkeypatch.setattr(engine, "code_fingerprint", lambda d: "other")
    engine.handover()
    assert kills == [4242]


def test_handover_without_parent_env_does_nothing(monkeypatch):
    kills = []
    monkeypatch.setattr(engine.os, "kill", lambda pid, sig: kills.append(pid))
    monkeypatch.delenv("HUBCTL_ENGINE_PARENT_PID", raising=False)
    monkeypatch.setenv("HUBCTL_ENGINE_FINGERPRINT", "other")
    monkeypatch.setattr(engine, "code_fingerprint", lambda d: "other")
    engine.handover()  # lancé à la main (hors démon) : aucun père à tuer
    assert kills == []


def test_handover_without_fingerprint_env_does_nothing(monkeypatch):
    kills = []
    monkeypatch.setattr(engine.os, "kill", lambda pid, sig: kills.append(pid))
    monkeypatch.setenv("HUBCTL_ENGINE_PARENT_PID", "4242")
    monkeypatch.delenv("HUBCTL_ENGINE_FINGERPRINT", raising=False)
    monkeypatch.setattr(engine, "code_fingerprint", lambda d: "other")
    engine.handover()  # pas d'empreinte de référence : aucun kill
    assert kills == []


def test_handover_never_raises(monkeypatch):
    """Pid illisible, lecture impossible… : le passage de témoin ne lève
    JAMAIS — le verdict du job est déjà écrit, rien ne doit le masquer."""
    monkeypatch.setattr(engine, "code_fingerprint", lambda d: "other")
    monkeypatch.setenv("HUBCTL_ENGINE_PARENT_PID", "pas-un-pid")
    monkeypatch.setenv("HUBCTL_ENGINE_FINGERPRINT", "other")
    engine.handover()  # int() invalide → ignoré


# ── run_job — charge le job et pilote la transaction ────────────────────────


def test_run_job_unknown_id_returns_2(tmp_path):
    assert engine.run_job("20990101-000000-hub-hub-dead", state_root=tmp_path) == 2


def test_run_job_wrong_kind_marks_failed(tmp_path):
    """Un ``kind`` hors du dispatch (``hub``, ``app`` et ``rollback`` sont
    les trois gérés — le retour manuel depuis la livraison 4) : ``failed``
    et retour 1, sans verdict ni transaction."""
    journal = tmp_path / "journal"
    job = jrn.create_job(journal, kind="autre", subject="monapp", request={})
    rc = engine.run_job(job["id"], state_root=tmp_path)
    assert rc == 1
    final = jrn.read_job(journal, job["id"])
    assert final["state"] == "failed"
    assert "autre" in str(final.get("error"))
    assert final["verdict"] is None


def test_run_job_unexpected_exception_marks_failed(monkeypatch, tmp_path):
    journal = tmp_path / "journal"
    job = jrn.create_job(journal, kind="hub", subject="hub", request={})

    def boom(_tx):
        raise RuntimeError("boom")

    monkeypatch.setattr(txmod, "execute", boom)
    rc = engine.run_job(job["id"], state_root=tmp_path)
    assert rc == 1
    final = jrn.read_job(journal, job["id"])
    assert final["state"] == "failed"
    assert "boom" in str(final.get("error"))


def test_run_job_exception_during_rollback_marks_rollback_failed(monkeypatch, tmp_path):
    """Exception inattendue alors que l'état était ``rolling_back`` →
    ``rollback_failed`` (le point de restauration reste consultable)."""
    journal = tmp_path / "journal"
    job = jrn.create_job(journal, kind="hub", subject="hub", request={})
    jrn.set_state(journal, job["id"], "rolling_back",
                  verdict={"detail": "porte de santé non passée"},
                  error="porte de santé non passée")

    def boom(_tx):
        raise RuntimeError("boom")

    monkeypatch.setattr(txmod, "execute", boom)
    rc = engine.run_job(job["id"], state_root=tmp_path)
    assert rc == 1
    assert jrn.read_job(journal, job["id"])["state"] == "rollback_failed"


def test_run_job_fills_timings_on_terminal_state(monkeypatch, tmp_path):
    """Livraison 5, tâche 6 (spec §15) : au verdict — et AVANT la passation
    de témoin — ``run_job`` remplit ``job['timings']`` depuis les événements,
    sans en écrire aucun. Un run factice qui traverse preparing →
    awaiting_approval → running → succeeded donne des durées non vides,
    dans l'ordre des étapes, « prechecks » en tête ; l'échec précoce
    (``kind`` non géré) ne passe pas par là : timings reste ``{}``."""
    journal = tmp_path / "journal"
    job = jrn.create_job(journal, kind="hub", subject="hub", request={})

    def fake_execute(tx):
        jrn.set_state(tx.journal_root, str(tx.job["id"]),
                      "preparing", step="prechecks")
        jrn.set_state(tx.journal_root, str(tx.job["id"]), "awaiting_approval")
        jrn.set_state(tx.journal_root, str(tx.job["id"]),
                      "running", step="switch")
        jrn.set_state(tx.journal_root, str(tx.job["id"]), "succeeded")

    monkeypatch.setattr(txmod, "execute", fake_execute)
    assert engine.run_job(job["id"], state_root=tmp_path) == 0
    final = jrn.read_job(journal, job["id"])
    assert final["state"] == "succeeded"
    timings = final["timings"]
    assert timings and "prechecks" in timings
    assert list(timings) == ["prechecks", "switch"]
    assert all(isinstance(sec, float) and sec >= 0.0 for sec in timings.values())


# ── run_job — dispatch par kind (livraison 2, tâche 11) ──────────────────────

# L'exécuteur git réel, saisi à l'import : les tests remplacent
# ``engine_proc.run`` (que ``run_job`` lit sur le module à chaque appel), et
# l'exécuteur hybride ne doit pas reboucler sur lui-même.
_REAL_RUN = proc.run


class _SeamedRunner(helpers.HybridRunner):
    """Exécuteur hybride insensible au remplacement de ``engine_proc.run`` :
    le ``git`` VRAI exécuteur pour les commandes git (remotes de test =
    chemins locaux), le faux programmable pour tout le reste."""

    def __call__(self, cmd, **kw):
        if cmd and cmd[0] == "git":
            self.calls.append((list(cmd), dict(kw)))
            if self.before_call is not None:
                self.before_call(cmd, kw)
            return _REAL_RUN(["git", "-c", "protocol.file.allow=always", *cmd[1:]], **kw)
        return super().__call__(cmd, **kw)


def _engine_seams(monkeypatch, fx, version, *, docker=None):
    """Remplace, pour la durée du test, ce que ``run_job`` lit de réel : le
    parc (celui de la fixture — JAMAIS le vrai), l'exécuteur (hybride : vrai
    git, docker factice), la sonde (saine à ``version``), la veille de la
    porte de santé et la détection des étapes hôte (aucune). Retourne
    l'exécuteur, pour juger les commandes.

    Le post-verdict d'une installation (livraison 3) a ses deux coutures : la
    grâce laissée au certificat — la veille d'un job ``run_job`` est la vraie
    (``time.sleep``), elle vaut 0 s — et le coffre, que la garde de
    ``conftest.py`` tient à l'écart du poste (absent : ``skipped``)."""
    runner = _SeamedRunner(script={"docker": docker or _app_docker()})
    monkeypatch.setattr(engine.hub_state, "PARC_ROOT", fx.parc)
    monkeypatch.setattr(engine.engine_proc, "run", runner)
    monkeypatch.setattr(engine.engine_proc, "probe_json", _healthy(version))
    monkeypatch.setattr(engine.engine_proc, "_PROBE_INTERVAL", 0.0)
    monkeypatch.setattr(engine.engine_host, "host_steps", lambda *a, **k: [])
    monkeypatch.setattr(txmod, "_CERT_GRACE_SECONDS", 0.0)
    return runner


def test_run_job_dispatches_app_update(tmp_path, monkeypatch):
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = _engine_seams(monkeypatch, fx, "4.11.0")
    job = jrn.create_job(fx.journal_root, kind="app", subject="monapp",
                         request={"mode": "update", "identity": helpers.identity_request_of(fx),
                                  "auto_approve": True})
    assert engine.run_job(job["id"], state_root=fx.state_root) == 0
    final = jrn.read_job(fx.journal_root, job["id"])
    assert final["state"] == "succeeded"
    assert (final["verdict"]["reason"], final["verdict"]["to_version"]) == ("updated", "4.11.0")
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.11.0"
    assert [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]] == [
        ["docker", "compose", "-p", "monapp", "images", "--format", "json"],
        ["docker", "compose", "-p", "monapp", "build"],
        ["docker", "compose", "-p", "monapp", "stop"],
        ["docker", "compose", "-p", "monapp", "up", "-d"]]


def test_run_job_sets_the_deployment_umask(tmp_path, monkeypatch):
    """Le démon tourne avec ``UMask=0077`` (unité systemd durcie). Sans
    correction, tout ce que le JOB crée — clones et worktrees de l'espace de
    travail, donc les images construites et, à l'installation, l'arbre de
    l'app déplacé dans le parc — naît en ``0600`` : l'api d'une app y tourne
    en utilisateur non root et ne peut pas lire son propre code (recette VM
    du 08/12 : ``PermissionError: /app/main.py``, boucle de redémarrage).
    Le job pose le umask d'un déploiement fait à la main ; ce qui doit rester
    privé l'est par un ``chmod`` explicite — le ``.env`` vivant reste en
    ``0600``."""
    previous = os.umask(0o077)                   # le contexte du démon
    try:
        fx = helpers.make_app_parc(tmp_path)
        helpers.publish_app_release(fx, "4.11.0")
        _engine_seams(monkeypatch, fx, "4.11.0")
        assert os.stat(fx.app_dir / "VERSION").st_mode & 0o777 == 0o600   # né sous 077
        job = jrn.create_job(fx.journal_root, kind="app", subject="monapp",
                             request={"mode": "update", "identity": helpers.identity_request_of(fx),
                                      "auto_approve": True})
        assert engine.run_job(job["id"], state_root=fx.state_root) == 0
        assert os.stat(fx.app_dir / "VERSION").st_mode & 0o777 == 0o644   # né sous le umask du job
        assert os.stat(fx.app_dir / ".env").st_mode & 0o777 == 0o600      # privé, par chmod explicite
        assert os.umask(0o022) == 0o022                                    # le job a posé 022
    finally:
        os.umask(previous)


def test_run_job_app_without_identity_fails_cleanly(tmp_path):
    journal = tmp_path / "journal"
    job = jrn.create_job(journal, kind="app", subject="x",
                         request={"auto_approve": True})
    assert engine.run_job(job["id"], state_root=tmp_path) == 1
    final = jrn.read_job(journal, job["id"])
    assert final["verdict"]["reason"] == "identity"
    assert "identité" in str(final["error"]) and final["verdict"]["remedy"]   # message clair
    assert final["error"] == final["verdict"]["detail"]


def test_run_job_dispatches_app_install(tmp_path, monkeypatch):
    """``kind="app"`` en mode ``install`` : la transaction d'installation
    (clone, ``.env`` généré, bascule) jusqu'au verdict ``installed`` — le
    dossier de l'app naît dans le parc de la fixture. Le post-verdict est du
    job (livraison 3, tâche 1) : l'api puis le frontend sont relancés pour le
    certificat de la CA du Hub, et le verdict en porte l'issue."""
    fx = helpers.make_app_parc(tmp_path)
    shutil.rmtree(fx.app_dir)                    # l'app n'existe pas encore
    helpers.publish_app_release(fx, "4.11.0")
    runner = _engine_seams(monkeypatch, fx, "4.11.0")
    job = jrn.create_job(fx.journal_root, kind="app", subject="monapp",
                         request={"mode": "install",
                                  "identity": helpers.identity_request_of(fx),
                                  "values": {"APP_SLUG": "monapp", "API_PORT": "9101"},
                                  "auto_approve": True})
    assert engine.run_job(job["id"], state_root=fx.state_root) == 0
    final = jrn.read_job(fx.journal_root, job["id"])
    assert (final["state"], final["verdict"]["reason"]) == ("succeeded", "installed")
    assert final["verdict"]["detail"] == "App monapp installée : 4.11.0"
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.11.0"
    assert [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]] == [
        ["docker", "compose", "-p", "monapp", "build"],
        ["docker", "compose", "-p", "monapp", "up", "-d"],
        ["docker", "compose", "-p", "monapp", "restart", "api"],
        ["docker", "compose", "-p", "monapp", "restart", "frontend"]]
    assert final["verdict"]["finalize"] == {"cert": "unknown", "coffre": "skipped"}


@pytest.mark.parametrize("mode", ["update", "install"])
def test_run_job_app_without_identity_fails_whatever_the_job_state(
        tmp_path, monkeypatch, mode):
    """L'identité incomplète est refusée AVANT la transaction, quel que soit
    l'état repris — même un job ``rolling_back``, qu'aucun retour arrière ni
    annulation ne saurait mener sans dossier ni projet : ``failed`` raison
    ``identity``, message clair, et aucune commande lancée."""
    journal = tmp_path / "journal"
    job = jrn.create_job(journal, kind="app", subject="x",
                         request={"mode": mode, "auto_approve": True})
    jrn.set_state(journal, job["id"], "rolling_back", error="reprise après coupure")

    def never(cmd, **kw):
        raise AssertionError(f"aucune commande ne devait partir : {cmd}")

    monkeypatch.setattr(engine.hub_state, "PARC_ROOT", tmp_path / "parc")
    monkeypatch.setattr(engine.engine_proc, "run", never)
    assert engine.run_job(job["id"], state_root=tmp_path) == 1
    final = jrn.read_job(journal, job["id"])
    assert (final["state"], final["verdict"]["reason"]) == ("failed", "identity")
    assert "incomplète" in final["error"] and final["verdict"]["remedy"]
    assert final["verdict"]["detail"] == final["error"]


def test_run_job_app_builds_transaction_with_engine_executors(tmp_path, monkeypatch):
    """Le job ``app`` reçoit les exécuteurs RÉELS du moteur (``run``,
    ``probe_json``, ``host_steps``), les budgets de l'environnement, le parc
    du moteur, l'état demandé et le ``dry_run`` de la requête — puis
    ``execute_app`` le pilote (jamais ``execute``, celui du Hub)."""
    seen = {}

    class Spy(txmod.AppTx):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            seen.update(kwargs)

    piloted = []
    monkeypatch.setattr(txmod, "AppTx", Spy)
    monkeypatch.setattr(txmod, "execute_app", lambda tx: piloted.append(tx) or 0)
    monkeypatch.setattr(txmod, "execute",
                        lambda tx: piloted.append("execute du Hub : à tort"))
    journal = tmp_path / "journal"
    job = jrn.create_job(journal, kind="app", subject="monapp",
                         request={"mode": "install", "dry_run": True,
                                  "identity": {"folder": "monapp", "app_slug": "monapp",
                                               "compose_project": "monapp"}})
    assert engine.run_job(job["id"], state_root=tmp_path) == 1   # état resté ``queued`` : pilote factice
    assert seen["run"] is engine.engine_proc.run
    assert seen["probe"] is engine.engine_proc.probe_json
    assert seen["host_check"] is engine.engine_host.host_steps
    assert isinstance(seen["budgets"], proc.Budgets)
    assert seen["parc_root"] is engine.hub_state.PARC_ROOT
    assert seen["state_root"] == tmp_path and seen["job"] == job
    assert seen["dry_run"] is True                      # celui de la requête
    assert piloted and isinstance(piloted[0], Spy)
    assert jrn.read_job(journal, job["id"])["state"] == "queued"


@pytest.mark.parametrize("mode, state", [("update", "rollback_failed"),
                                         ("install", "failed")])
def test_run_job_app_exception_during_rollback_marks_state(tmp_path, monkeypatch,
                                                            mode, state):
    """Exception inattendue alors que le job app était ``rolling_back`` :
    ``rollback_failed`` pour une mise à jour (le point de restauration reste
    consultable) — mais ``failed`` pour une installation, qui n'a pas de
    retour arrière : jamais un état « rollback » pour elle."""
    journal = tmp_path / "journal"
    job = jrn.create_job(journal, kind="app", subject="monapp",
                         request={"mode": mode, "approved": True,
                                  "identity": {"folder": "monapp", "app_slug": "monapp",
                                               "compose_project": "monapp"}})
    jrn.set_state(journal, job["id"], "rolling_back",
                  verdict={"detail": "reprise après coupure"}, error="reprise après coupure")

    def boom(_tx):
        raise RuntimeError("boom")

    monkeypatch.setattr(txmod, "execute_app", boom)
    rc = engine.run_job(job["id"], state_root=tmp_path)
    assert rc == 1
    final = jrn.read_job(journal, job["id"])
    assert final["state"] == state
    assert "boom" in str(final.get("error"))


def test_run_job_app_still_hands_over(tmp_path, monkeypatch):
    """Le passage de témoin (spec §19) suit le verdict de tout job, ``app``
    compris — succès comme échec."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = _engine_seams(monkeypatch, fx, "4.11.0")
    handed = []
    monkeypatch.setattr(engine, "handover", lambda: handed.append(
        jrn.read_job(fx.journal_root, job["id"])["state"]))
    job = jrn.create_job(fx.journal_root, kind="app", subject="monapp",
                         request={"mode": "update", "identity": helpers.identity_request_of(fx),
                                  "auto_approve": True})
    assert engine.run_job(job["id"], state_root=fx.state_root) == 0
    assert handed == ["succeeded"]                  # après l'état terminal
    helpers.publish_app_release(fx, "4.12.0")
    _docker_failing(runner, lambda cmd: cmd[:2] == ["docker", "compose"]
                    and cmd[-2:] == ["up", "-d"], nth=1)
    job = jrn.create_job(fx.journal_root, kind="app", subject="monapp",
                         request={"mode": "update", "identity": helpers.identity_request_of(fx),
                                  "auto_approve": True})
    assert engine.run_job(job["id"], state_root=fx.state_root) == 3
    assert handed == ["succeeded", "rolled_back"]

# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du retour MANUEL d'une mise à jour — ``kind=rollback`` (livraison 4,
tâche 1 du plan ; spéc §13).

Le Hub (miroir) soumet ``kind=rollback`` avec ``request.restore_of`` : le job
d'origine de la mise à jour à défaire, dont le point de restauration est
conservé. Contrats testés :

- la soumission est gardée AVANT toute écriture (:func:`update_serve.create_job`,
  tests dans ``test_engine_serve.py``) ;
- le moteur dispatche ``rollback`` comme les autres kinds (:func:`engine.run_job`)
  : la transaction est :class:`HubTx` ou :class:`AppTx` selon le kind du job
  d'origine, le pilote rejoue le flux de restauration EXISTANT (aucune
  nouvelle primitive) ;
- le ``restore/`` du job d'origine est COPIÉ sous le ``job_dir`` du nouveau
  job (les primitives lisent ``tx.job_dir/"restore"``), la mécanique rejoue le
  dump, le ``.env``, le dépôt et les images DEPUIS CETTE COPIE, la porte de
  santé repasse sur la version d'origine ;
- verdict du voyage : ``from_version`` = la version d'où part le retour (le
  ``to_version`` d'origine), ``to_version`` = la version d'origine restaurée,
  détail « retour manuel depuis la mise à jour <origine> » ;
- un succès ne consomme que la COPIE : le point du job d'origine reste en
  place (ruling mainteneur du 09/12), purgé par la prochaine mise à jour
  réussie du sujet — la purge existante n'est pas appelée ici ;
- un échec (mécanique, santé) conclut ``rollback_failed`` : la copie reste
  consultable, le point d'origine aussi ;
- GARDE ÉPINGLÉ : un succès sans vrai changement (``already_up_to_date``,
  ``dry_run``) ne purge RIEN — le point du dernier vrai changement et ses
  étiquettes survivent (la purge ne part que de ``succeed``/``succeed_app``).

Aucun docker réel, aucun réseau : parc de test (:mod:`engine_helpers`),
exécuteur hybride (vrai git, docker factice), sonde saine à la version
VIVANTE (les deux portes de santé passent : celle de la mise à jour
d'origine, celle du retour manuel).
"""
import json
import os
from pathlib import Path

import pytest

from hubctl_cli import engine
from hubctl_cli import engine_env as env
from hubctl_cli import engine_journal as jrn
from hubctl_cli import engine_proc as proc
from hubctl_cli import engine_tx as txmod
from hubctl_cli import update_serve as serve
from hubctl_cli.tests import engine_helpers as helpers
from hubctl_cli.tests.test_engine_tx_app import _app_docker, _docker_failing

# L'exécuteur git réel, saisi à l'import (cf. test_engine.py) : les tests
# remplacent ``engine_proc.run`` — l'hybride ne doit pas reboucler.
_REAL_RUN = proc.run


class _SeamedRunner(helpers.HybridRunner):
    """Exécuteur hybride insensible au remplacement de ``engine_proc.run`` :
    le ``git`` VRAI pour les commandes git (remotes de test = chemins
    locaux), le docker factice programmé pour tout le reste."""

    def __call__(self, cmd, **kw):
        if cmd and cmd[0] == "git":
            self.calls.append((list(cmd), dict(kw)))
            if self.before_call is not None:
                self.before_call(cmd, kw)
            return _REAL_RUN(["git", "-c", "protocol.file.allow=always", *cmd[1:]], **kw)
        return super().__call__(cmd, **kw)


def _seams(monkeypatch, fx, *, app=False, docker=None) -> _SeamedRunner:
    """Remplace, pour la durée du test, ce que ``run_job`` lit de réel : le
    parc de la fixture (JAMAIS le vrai), l'exécuteur hybride, la sonde —
    saine à la version VIVANTE (la porte de santé passe à chaque bascule :
    celle de la mise à jour d'origine, celle du retour manuel) —, la veille
    de la porte de santé et la détection des étapes hôte (aucune)."""
    version_file = (fx.app_dir if app else fx.hub_dir) / "VERSION"

    def probe(url, *, timeout=0.0):
        return {"status": "healthy", "version": version_file.read_text().strip()}

    runner = _SeamedRunner(script={"docker": docker or _app_docker()})
    monkeypatch.setattr(engine.hub_state, "PARC_ROOT", fx.parc)
    monkeypatch.setattr(engine.engine_proc, "run", runner)
    monkeypatch.setattr(engine.engine_proc, "probe_json", probe)
    monkeypatch.setattr(engine.engine_proc, "_PROBE_INTERVAL", 0.0)
    monkeypatch.setattr(engine.engine_host, "host_steps", lambda *a, **k: [])
    monkeypatch.setattr(txmod, "_CERT_GRACE_SECONDS", 0.0)
    return runner


def _hub_docker(dump: bytes = b"-- dump hub de test\n"):
    """Docker factice d'un Hub : le ``pg_dump`` du point de restauration écrit
    son dump dans ``stdout_path`` comme le vrai exécuteur ; tout réussit."""
    def docker(cmd, kw):
        if "pg_dump" in cmd:
            Path(kw["stdout_path"]).write_bytes(dump)
        return proc.CmdResult(returncode=0)
    return docker


def _origin_app_update(fx, runner) -> dict:
    """La mise à jour d'origine d'une app (4.10.0 → 4.11.0), menée à son
    verdict par le vrai ``run_job`` : ``succeeded``, point de restauration
    conservé (rétention = 1 : le dernier est le précédent)."""
    origin = jrn.create_job(fx.journal_root, kind="app", subject="monapp",
                            request={"mode": "update",
                                     "identity": helpers.identity_request_of(fx),
                                     "auto_approve": True})
    assert engine.run_job(origin["id"], state_root=fx.state_root) == 0
    final = jrn.read_job(fx.journal_root, origin["id"])
    assert final["state"] == "succeeded"          # le vrai changement a eu lieu
    return origin


def _manual_rollback_job(fx, origin: dict) -> dict:
    """Le job du retour manuel, tel que le démon le stocke : ``restore_of``
    et — l'origine étant une app — l'identité reprise du job d'origine
    (``create_job`` la recopie : le payload du job doit tout porter)."""
    identity = dict(((jrn.read_job(fx.journal_root, origin["id"])
                      .get("request")) or {}).get("identity") or {})
    return jrn.create_job(fx.journal_root, kind="rollback", subject="monapp",
                          request={"restore_of": origin["id"],
                                   **({"identity": identity} if identity else {})})


# ── Retour manuel d'une app ──────────────────────────────────────────────────


def test_run_manual_rollback_app_restores_db_env_images_and_health(tmp_path, monkeypatch):
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = _seams(monkeypatch, fx, app=True)
    live_head = helpers.app_head(fx)
    origin = _origin_app_update(fx, runner)
    origin_dir = jrn.job_dir(fx.journal_root, origin["id"])
    manifeste = json.loads((origin_dir / "restore" / "manifest.json").read_text(
        encoding="utf-8"))
    env_avant = (origin_dir / "restore" / "env.bak").read_bytes()
    dump = (origin_dir / "restore" / "app_db.sql").read_bytes()
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.11.0"
    runner.calls.clear()
    # le dump que le replay porte à psql, capturé à la volée : la copie existe
    # encore PENDANT la mécanique, plus après (un succès la consomme)
    vu = {}

    def _voir_replay(cmd, kw):
        path = kw.get("stdin_path")
        if isinstance(path, Path) and path.name == "app_db.sql":
            vu["dump"] = path.read_bytes()

    runner.before_call = _voir_replay

    # le retour manuel : kind=rollback + le job d'origine à défaire
    job = _manual_rollback_job(fx, origin)
    assert engine.run_job(job["id"], state_root=fx.state_root) == 3
    final = jrn.read_job(fx.journal_root, job["id"])
    assert final["state"] == "rolled_back"
    verdict = final["verdict"]
    assert verdict["reason"] == "rolled_back"
    assert verdict["detail"] == f"retour manuel depuis la mise à jour {origin['id']}"
    # le voyage : de la 4.11.0 défaite vers la 4.10.0 d'origine
    assert (verdict["from_version"], verdict["to_version"]) == ("4.11.0", "4.10.0")
    assert verdict["remedy"] is None
    # le vivant est revenu à la 4.10.0 : VERSION, .env (la copie du point),
    # dépôt vivant au SHA d'origine
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert (fx.app_dir / ".env").read_bytes() == env_avant
    assert os.stat(fx.app_dir / ".env").st_mode & 0o777 == 0o600
    assert helpers.app_head(fx) == live_head
    # la mécanique a rejoué le dump DEPUIS LA COPIE (mêmes octets que l'origine)
    copy_dir = jrn.job_dir(fx.journal_root, job["id"]) / "restore"
    replay = next((c, kw) for c, kw in runner.calls if "ON_ERROR_STOP=1" in c)
    assert replay[0][:2] == ["docker", "exec"] and "-i" in replay[0]
    assert replay[1]["stdin_path"] == copy_dir / "app_db.sql"
    assert vu["dump"] == dump
    assert [c for c, _kw in runner.calls if c[:2] == ["docker", "tag"]] == [
        ["docker", "tag", "monapp-api:rollback-4.10.0", "monapp-api:latest"],
        ["docker", "tag", "monapp-frontend:rollback-4.10.0", "monapp-frontend:latest"]]
    # la porte de santé a bien été rejouée sur la version d'origine
    assert manifeste["versions"] == {"from": "4.10.0", "to": "4.11.0"}
    # un succès ne consomme que la COPIE — le point d'origine est conservé
    assert not copy_dir.exists()
    assert (origin_dir / "restore" / "manifest.json").is_file()
    assert (origin_dir / "restore" / "app_db.sql").read_bytes() == dump
    assert (origin_dir / "restore" / "env.bak").read_bytes() == env_avant


# ── Retour manuel du Hub ─────────────────────────────────────────────────────


def test_run_manual_rollback_hub(tmp_path, monkeypatch):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = _seams(monkeypatch, fx, docker=_hub_docker())
    live_head = helpers.meta_head(fx)
    origin = helpers.new_hub_job(fx, request={"auto_approve": True})
    assert engine.run_job(origin["id"], state_root=fx.state_root) == 0
    assert jrn.read_job(fx.journal_root, origin["id"])["state"] == "succeeded"
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.101.0"
    origin_dir = jrn.job_dir(fx.journal_root, origin["id"])
    dump = (origin_dir / "restore" / "hub_auth.sql").read_bytes()
    runner.calls.clear()

    job = jrn.create_job(fx.journal_root, kind="rollback", subject="hub",
                         request={"restore_of": origin["id"]})
    assert engine.run_job(job["id"], state_root=fx.state_root) == 3
    final = jrn.read_job(fx.journal_root, job["id"])
    assert final["state"] == "rolled_back"
    verdict = final["verdict"]
    assert verdict["reason"] == "rolled_back"
    assert verdict["detail"] == f"retour manuel depuis la mise à jour {origin['id']}"
    assert (verdict["from_version"], verdict["to_version"]) == ("3.101.0", "3.100.0")
    # le Hub vivant est revenu : VERSION, méta au SHA d'origine, .env d'origine
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.100.0"
    assert helpers.meta_head(fx) == live_head
    assert env.parse_env((fx.hub_dir / ".env").read_text(encoding="utf-8")) \
        == env.parse_env(helpers.DEFAULT_LIVE_ENV)
    # le dump est rejoué depuis la COPIE
    replay = next(kw for c, kw in runner.calls if "ON_ERROR_STOP=1" in c)
    assert replay["stdin_path"] == (jrn.job_dir(fx.journal_root, job["id"])
                                    / "restore" / "hub_auth.sql")
    # la copie est consommée ; le point d'origine est conservé
    assert not (jrn.job_dir(fx.journal_root, job["id"]) / "restore").exists()
    assert (origin_dir / "restore" / "manifest.json").is_file()


# ── Un retour manuel en échec ────────────────────────────────────────────────


def test_rollback_failure_concludes_rollback_failed(tmp_path, monkeypatch):
    """Mécanique en échec (le replay du dump rend 1) : ``rollback_failed``
    (retour 1), verdict complet avec remède — la COPIE du point reste
    consultable pour réessayer, et le point d'origine aussi (ruling 09/12 :
    jamais de purge sur un échec)."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = _seams(monkeypatch, fx, app=True)
    origin = _origin_app_update(fx, runner)
    origin_dir = jrn.job_dir(fx.journal_root, origin["id"])
    runner.calls.clear()
    _docker_failing(runner, lambda cmd: "ON_ERROR_STOP=1" in cmd)

    job = _manual_rollback_job(fx, origin)
    assert engine.run_job(job["id"], state_root=fx.state_root) == 1
    final = jrn.read_job(fx.journal_root, job["id"])
    assert final["state"] == "rollback_failed"
    verdict = final["verdict"]
    assert verdict["reason"] == "rollback_failed"
    assert f"retour manuel depuis la mise à jour {origin['id']}" in verdict["detail"]
    assert verdict["remedy"]                      # la procédure manuelle est dite
    # la copie ET le point d'origine restent en place
    assert (jrn.job_dir(fx.journal_root, job["id"]) / "restore" / "manifest.json").is_file()
    assert (origin_dir / "restore" / "manifest.json").is_file()


# ── Reprise d'un retour manuel interrompu (spec §8) ──────────────────────────


def test_recover_interrupted_manual_rollback_concludes_rolled_back(
        tmp_path, monkeypatch):
    """Coupure pendant le retour arrière d'un retour MANUEL (spec §8, revue
    finale, Minor 4) : le job ``kind=rollback`` est laissé en
    ``rolling_back``, exécutant mort. ``recover_jobs`` le rattache — retour
    arrière en cours → il reste ``rolling_back``, la cause de la reprise
    notée en ``error`` — puis l'exécution reprise (le chemin ``rollback_tx``
    de la reprise, générique comme pour hub/app) conclut ``rolled_back`` ;
    le point d'origine reste intact (ruling 09/12), la copie est consommée."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = _seams(monkeypatch, fx, app=True)
    origin = _origin_app_update(fx, runner)
    origin_dir = jrn.job_dir(fx.journal_root, origin["id"])
    # simulate crash : le retour manuel en pleine restauration, runner mort
    job = _manual_rollback_job(fx, origin)
    jrn.set_state(fx.journal_root, job["id"], "rolling_back")

    # la reprise rattache le job (aucun runner.pid vivant)
    assert serve.recover_jobs(fx.journal_root) == [job["id"]]
    repris = jrn.read_job(fx.journal_root, job["id"])
    assert repris["state"] == "rolling_back"
    assert "retour arrière interrompu" in (repris.get("error") or "")

    # l'exécution reprise (l'ouvrier relance l'exécutant : même mécanique que
    # les reprises hub/app) conclut le retour, depuis la COPIE du point
    assert engine.run_job(job["id"], state_root=fx.state_root) == 3
    final = jrn.read_job(fx.journal_root, job["id"])
    assert final["state"] == "rolled_back"
    assert final["verdict"]["reason"] == "rolled_back"
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    # la copie est consommée ; le point d'origine est intact
    assert not (jrn.job_dir(fx.journal_root, job["id"]) / "restore").exists()
    assert (origin_dir / "restore" / "manifest.json").is_file()


# ── GARDE ÉPINGLÉ : un succès sans vrai changement ne purge RIEN ─────────────
# Ce test DOIT passer dès son écriture (avant toute implémentation du retour
# manuel) : la purge des points de restauration ne part que de ``succeed``/
# ``succeed_app``, après un VRAI basculement. Un ``already_up_to_date`` ou un
# ``dry_run`` — des succès sans mutation — ne touchent ni le ``restore/`` ni
# les étiquettes du dernier vrai changement (rétention = 1, spéc §13).


def test_no_op_success_keeps_previous_restore_point(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner()
    tx = txmod.HubTx(parc_root=fx.parc, state_root=fx.state_root,
                     job=helpers.new_hub_job(fx, request={"auto_approve": True}),
                     run=runner,
                     probe=lambda url, *, timeout=0.0: {
                         "status": "healthy", "version": "3.101.0"},
                     host_check=lambda *a, **k: [],
                     budgets=proc.Budgets(health=0.5),
                     sleep=lambda _seconds: None)
    assert txmod.execute(tx) == 0                  # le VRAI changement : 3.100.0 → 3.101.0
    vrai = jrn.read_job(fx.journal_root, tx.job["id"])
    assert vrai["verdict"]["reason"] == "updated"
    point = jrn.job_dir(fx.journal_root, vrai["id"]) / "restore"
    manifeste = json.loads((point / "manifest.json").read_text(encoding="utf-8"))
    assert manifeste["images"]                     # les étiquettes du vrai changement

    runner.calls.clear()
    # deux succès SANS changement, sur le même sujet : déjà à jour, puis à sec
    deja = txmod.HubTx(parc_root=fx.parc, state_root=fx.state_root,
                       job=helpers.new_hub_job(fx), run=runner,
                       probe=lambda url, *, timeout=0.0: {
                           "status": "healthy", "version": "3.101.0"},
                       host_check=lambda *a, **k: [],
                       budgets=proc.Budgets(health=0.5),
                       sleep=lambda _seconds: None)
    assert txmod.execute(deja) == 0
    assert deja.job["verdict"]["reason"] == "already_up_to_date"
    # une cible NOUVELLE pour que le plan à sec ait quelque chose à simuler
    helpers.publish_release(fx, "3.102.0")
    a_sec = txmod.HubTx(parc_root=fx.parc, state_root=fx.state_root,
                        job=helpers.new_hub_job(fx, request={"dry_run": True}),
                        run=runner, dry_run=True,
                        probe=lambda url, *, timeout=0.0: {
                            "status": "healthy", "version": "3.101.0"},
                        host_check=lambda *a, **k: [],
                        budgets=proc.Budgets(health=0.5),
                        sleep=lambda _seconds: None)
    assert txmod.execute(a_sec) == 0
    assert a_sec.job["verdict"]["reason"] == "dry_run"

    # le point du VRAI changement est intact : restore/ + manifeste + dump +
    # env.bak, et ses étiquettes :rollback-3.100.0 n'ont pas été retirées
    assert (point / "manifest.json").is_file()
    assert json.loads((point / "manifest.json").read_text(encoding="utf-8")) == manifeste
    assert (point / "env.bak").is_file()
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "rmi"]
                and "rollback-3.100.0" in c[2:]]

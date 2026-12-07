# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Correctifs de sûreté du moteur de mise à jour (livraison 2) — Hub et apps.

Quatre garde-fous découverts pendant la livraison, sur les deux chemins de
transaction (``HubTx`` et ``AppTx``) :

1. une cible changée en reprise exige une nouvelle approbation : sur
   ``POST /jobs/<id>/resume``, la machine à états relance ``prepare`` (la
   source a pu publier depuis) ; l'approbation portait sur l'ANCIEN plan —
   elle ne vaut plus pour le nouveau (spéc §7-2 : « la confirmation de
   l'admin qui lance la suite »). ``request.approved`` revient à faux,
   l'événement ``approval_reset`` journalise l'ancienne et la nouvelle
   cible ; ``auto_approve`` (consentement explicite à exécuter sans
   confirmation) n'est pas retiré ;
2. les images attendues sont re-vérifiées AVANT le point de restauration :
   la fenêtre d'approbation dure jusqu'à 24 h et un nettoyage d'images
   nocturne suffit à faire disparaître la leur — l'échec doit être PROPRE
   (``failed``/``image_missing``, rien de vivant modifié), jamais un
   retour arrière complet, base comprise, pour un parc intact ;
3. un retour arrière dont la porte de santé ne repasse pas ÉCHOUE : sans
   service sain ni point de restauration, l'admin n'avait ni l'un ni
   l'autre — état ``rollback_failed``, point de restauration conservé,
   procédure manuelle au remède (spéc §13) ;
4. (dans ``test_update_serve.py``) le test du garde de réparation attend
   ses threads : ils débordaient sur le fichier de tests suivant.

Les fixtures et exécuteurs factices sont ceux de :mod:`engine_helpers` ;
les scénarios réutilisent les helpers des deux fichiers de transaction
(``_ready_to_approve``, ``_app_ready_to_approve``…). Aucun docker réel,
aucun réseau : les remotes de test sont des chemins de fichiers.
"""
import pytest

from hubctl_cli import engine_journal as jrn
from hubctl_cli import engine_proc as proc
from hubctl_cli import engine_tx as txmod
from hubctl_cli.tests import engine_helpers as helpers
from hubctl_cli.tests import test_engine_tx_app as app_tests
from hubctl_cli.tests import test_engine_tx_hub as hub_tests


def _live_mutations(runner) -> list[str]:
    """Commandes docker enregistrées qui touchent le VIVANT : ``tag``,
    ``exec``, ``rmi`` et ``compose stop``/``up`` — jamais le ``build`` de
    l'espace de travail ni les lectures (``image inspect``, ``ps``,
    ``compose images``)."""
    marks = []
    for cmd, _kw in runner.calls:
        if cmd[0] != "docker":
            continue
        if cmd[1] in ("tag", "exec", "rmi"):
            marks.append(" ".join(cmd[:4]))
        elif cmd[1] == "compose" and any(word in cmd[2:] for word in ("stop", "up")):
            marks.append(" ".join(cmd))
    return marks


def _events(fx, job_id: str, kind: str) -> list[dict]:
    """Événements du job d'un type donné, dans l'ordre du journal."""
    return [event for event in jrn.read_events(fx.journal_root, job_id)
            if event.get("type") == kind]


# ── Correctif 1 : une cible changée en reprise exige une nouvelle approbation ──

# Versions du scénario, par kind : la vivante, celle du plan approuvé, puis
# celle que la source publie pendant l'interruption.
_VERSIONS = {"hub": ("3.100.0", "3.101.0", "3.102.0"),
             "app": ("4.10.0", "4.11.0", "4.12.0")}


def _approved_job_interrupted(tmp_path, kind, *, move, **flags):
    """(fixture, exécuteur, transaction, SHA approuvé, SHA de la cible) d'un
    job APPROUVÉ dont le premier plan est prêt (``awaiting_approval``,
    ``request.approved`` vrai), coupé avant la borne (``interrupted``) avec
    reprise demandée (``request.resume``) ; ``flags`` s'ajoutent à la
    demande. La source a publié une release de plus si ``move`` (la cible a
    changé), rien sinon. La sonde est saine sur la version visée : sans
    garde, le job repris irait jusqu'à son terme."""
    _live, approved, later = _VERSIONS[kind]
    if kind == "hub":
        fx, _runner, tx = hub_tests._ready_to_approve(tmp_path, version=approved)

        def publish():
            return helpers.publish_release(fx, later)
    else:
        fx = helpers.make_app_parc(tmp_path)
        _runner, tx = app_tests._app_ready_to_approve(tmp_path, fx,
                                                       version=approved)

        def publish():
            return helpers.publish_app_release(fx, later)
    job_id = tx.job["id"]
    approved_sha = tx.job["plan"]["target_sha"]
    # coupure avant la bascule → interrupted ; la source bouge ; reprise demandée
    jrn.set_state(fx.journal_root, job_id, "interrupted",
                  request={**tx.job["request"], "resume": True, **flags})
    target_sha = publish() if move else approved_sha
    version = later if move else approved
    runner = helpers.HybridRunner(
        script={"docker": app_tests._app_docker()} if kind == "app" else None)
    if kind == "hub":
        tx = hub_tests._tx(fx, runner, job_id=job_id,
                           probe=hub_tests._healthy(version),
                           budgets=proc.Budgets(health=0.5), sleep=hub_tests._instant)
    else:
        tx = app_tests._app_tx_of(fx, runner, job_id, version=version)
    return fx, runner, tx, approved_sha, target_sha


def _assert_single_reset(fx, job_id, *, previous, target) -> None:
    """Un seul événement ``approval_reset``, portant l'ancienne cible
    (``(SHA, version)`` approuvée) et la nouvelle (``(SHA, version)`` du
    plan en attente)."""
    resets = _events(fx, job_id, "approval_reset")
    assert len(resets) == 1, [event["type"] for event in
                              jrn.read_events(fx.journal_root, job_id)]
    assert (resets[0].get("previous_target_sha"), resets[0].get("previous_version")) \
        == previous
    assert (resets[0].get("target_sha"), resets[0].get("version")) == target


def test_hub_resume_after_target_change_requires_new_approval(tmp_path):
    """L'admin a approuvé le plan 3.101.0 ; coupure avant la borne, puis
    reprise alors que la source a publié 3.102.0 : la reprise repasse par
    ``prepare`` (nouveau plan, nouvelle cible) et l'approbation ne vaut PLUS
    pour lui — le job reste en ``awaiting_approval``, ``request.approved``
    est faux sur disque, l'événement ``approval_reset`` journalise l'ancienne
    et la nouvelle cible, et rien de vivant n'a été touché."""
    fx, runner, tx, old_sha, new_sha = _approved_job_interrupted(
        tmp_path, "hub", move=True)
    job_id = tx.job["id"]
    live_head = helpers.meta_head(fx)
    code = txmod.execute(tx)
    assert tx.job["state"] == "awaiting_approval", \
        "la cible a changé : l'approbation de l'ancien plan ne vaut plus"
    assert code == 1
    job = jrn.read_job(fx.journal_root, job_id)
    assert job["plan"]["target_sha"] == new_sha != old_sha
    assert job["plan"]["to_version"] == "3.102.0"
    assert job["request"]["approved"] is False          # persisté
    assert job["request"]["resume"] is True
    _assert_single_reset(fx, job_id, previous=(old_sha, "3.101.0"),
                         target=(new_sha, "3.102.0"))
    # rien de vivant n'a bougé : aucune mutation docker, parc intact
    assert _live_mutations(runner) == []
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.100.0"
    assert helpers.meta_head(fx) == live_head


def test_app_resume_after_target_change_requires_new_approval(tmp_path):
    """Même garde pour un job app : approuvé sur 4.11.0, coupé avant la
    borne, repris alors que la source a publié 4.12.0 — nouvelle approbation
    exigée (``request.approved`` faux, événement ``approval_reset``), rien
    de vivant n'a été touché."""
    fx, runner, tx, old_sha, new_sha = _approved_job_interrupted(
        tmp_path, "app", move=True)
    job_id = tx.job["id"]
    live_head = helpers.app_head(fx)
    code = txmod.execute_app(tx)
    assert tx.job["state"] == "awaiting_approval", \
        "la cible a changé : l'approbation de l'ancien plan ne vaut plus"
    assert code == 1
    job = jrn.read_job(fx.journal_root, job_id)
    assert job["plan"]["target_sha"] == new_sha != old_sha
    assert job["plan"]["to_version"] == "4.12.0"
    assert job["request"]["approved"] is False          # persisté
    assert job["request"]["resume"] is True
    _assert_single_reset(fx, job_id, previous=(old_sha, "4.11.0"),
                         target=(new_sha, "4.12.0"))
    assert _live_mutations(runner) == []
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert helpers.app_head(fx) == live_head


@pytest.mark.parametrize("kind", ["hub", "app"])
def test_resume_with_unchanged_target_keeps_approval(tmp_path, kind):
    """La cible n'a pas bougé pendant l'interruption : le plan repris est
    le même — l'approbation de l'admin vaut encore (comportement inchangé) :
    aucun ``approval_reset``, ``request.approved`` reste vrai, le job va
    jusqu'à son terme."""
    fx, _runner, tx, old_sha, target_sha = _approved_job_interrupted(
        tmp_path, kind, move=False)
    job_id = tx.job["id"]
    assert target_sha == old_sha
    execute = txmod.execute if kind == "hub" else txmod.execute_app
    assert execute(tx) == 0
    assert tx.job["state"] == "succeeded"
    job = jrn.read_job(fx.journal_root, job_id)
    assert job["request"]["approved"] is True
    assert _events(fx, job_id, "approval_reset") == []
    approved = _VERSIONS[kind][1]
    assert job["plan"]["to_version"] == approved
    live = fx.hub_dir if kind == "hub" else fx.app_dir
    assert (live / "VERSION").read_text().strip() == approved


def test_hub_resume_after_target_change_keeps_auto_approve(tmp_path):
    """``auto_approve`` est le consentement EXPLICITE à exécuter sans
    confirmation : la cible ait-elle changé, il n'est pas retiré — le job
    repris va jusqu'à son terme (seul ``approved`` est revenu à faux)."""
    fx, _runner, tx, old_sha, new_sha = _approved_job_interrupted(
        tmp_path, "hub", move=True, auto_approve=True)
    job_id = tx.job["id"]
    assert txmod.execute(tx) == 0
    assert tx.job["state"] == "succeeded"
    job = jrn.read_job(fx.journal_root, job_id)
    assert job["request"]["auto_approve"] is True
    assert job["request"]["approved"] is False
    _assert_single_reset(fx, job_id, previous=(old_sha, "3.101.0"),
                         target=(new_sha, "3.102.0"))
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.102.0"


# ── Correctif 2 : les images sont re-vérifiées AVANT le point de restauration ──


def _docker_with_image_gone(base, missing):
    """Fabrique de ``CmdResult`` : celle de ``base`` (docker factice), mais
    ``docker image inspect`` échoue pour l'image nommée par
    ``missing["image"]`` (``None`` : aucune ne manque). Le test pose le nom
    APRÈS la préparation — l'image disparaît du démon docker pendant la
    fenêtre d'approbation, comme après un nettoyage d'images nocturne."""
    def docker(cmd, kw):
        if cmd[1:3] == ["image", "inspect"] and cmd[3] == missing["image"]:
            return proc.CmdResult(returncode=1)
        return base(cmd, kw)
    return docker


def _ok(cmd, kw):
    return proc.CmdResult(returncode=0)


def test_hub_missing_image_fails_clean_before_restore_point(tmp_path):
    """Une image attendue par le ``up -d`` disparaît pendant la fenêtre
    d'approbation (jusqu'à 24 h : un nettoyage d'images nocturne suffit).
    Elle est re-vérifiée AVANT le point de restauration : ``failed`` raison
    ``image_missing``, retour 1 — aucun ``tag``/``exec``/``stop``/``up``, pas
    de ``restore/``, pas d'événement ``switch_started`` ; jamais un retour
    arrière complet, base comprise, pour un parc intact."""
    fx, runner, tx = hub_tests._ready_to_approve(tmp_path, version="3.101.0")
    live_head = helpers.meta_head(fx)
    gone = {"image": None}       # la préparation a vérifié toutes les images
    runner.script["docker"] = _docker_with_image_gone(_ok, gone)
    gone["image"] = "hub_base-hub-api:latest"    # disparaît pendant l'attente
    assert txmod.execute(tx) == 1
    assert tx.job["state"] == "failed"
    assert tx.job["verdict"]["reason"] == "image_missing"
    assert "hub_base-hub-api:latest" in tx.job["verdict"]["detail"]
    assert tx.job["verdict"]["remedy"]
    # rien de vivant n'a été modifié : ni tag, ni dump, ni arrêt, ni remontée
    assert _live_mutations(runner) == []
    assert not (tx.job_dir / "restore").exists()
    assert _events(fx, tx.job["id"], "switch_started") == []
    assert tx.job["switch_started"] is False            # le drapeau non plus
    # échec avant la bascule : nettoyage complet, comme tout ``failed``
    assert not tx.work_dir.exists()
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.100.0"
    assert helpers.meta_head(fx) == live_head


def test_app_missing_image_fails_clean_before_restore_point(tmp_path):
    """Même garde pour un job app — sur la SECONDE image attendue : chaque
    image est contrôlée, pas seulement la première. Disparue pendant la
    fenêtre d'approbation : ``failed`` raison ``image_missing``, retour 1,
    aucune mutation docker, pas de ``restore/``, le vivant intact."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    gone = {"image": None}       # aucune image ne manque pendant la préparation
    runner, tx = app_tests._app_ready_to_approve(
        tmp_path, fx, docker=_docker_with_image_gone(app_tests._app_docker(), gone))
    live_head = helpers.app_head(fx)
    live_env = (fx.app_dir / ".env").read_bytes()
    gone["image"] = "monapp-frontend:latest"   # disparaît pendant l'attente
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed"
    assert tx.job["verdict"]["reason"] == "image_missing"
    assert "monapp-frontend:latest" in tx.job["verdict"]["detail"]
    assert _live_mutations(runner) == []
    assert not (tx.job_dir / "restore").exists()
    assert _events(fx, tx.job["id"], "switch_started") == []
    assert tx.job["switch_started"] is False
    assert not tx.work_dir.exists()
    assert app_tests._no_worktree_left(tx, fx.app_dir, fx.socle_dir)
    assert helpers.app_head(fx) == live_head
    assert (fx.app_dir / ".env").read_bytes() == live_env
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"

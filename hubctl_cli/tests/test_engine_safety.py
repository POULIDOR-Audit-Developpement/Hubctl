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
            # ni l'étiquette de retour arrière posée à la préparation (sur
            # l'image en service, AVANT le build), ni sa défaite quand le job
            # n'est pas appliqué : le vivant ne change pas
            if cmd[1] in ("tag", "rmi") and any(
                    ":rollback-" in part for part in cmd[2:4]):
                continue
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


def _runner_of(kind):
    """Exécuteur factice du kind (l'app a besoin de son docker en service)."""
    return helpers.HybridRunner(
        script={"docker": app_tests._app_docker()} if kind == "app" else None)


def _tx_of(kind, fx, runner, job_id, *, version):
    """Transaction d'un job EXISTANT du journal, sonde saine sur ``version``,
    porte de santé courte et veille instantanée."""
    if kind == "hub":
        return hub_tests._tx(fx, runner, job_id=job_id,
                             probe=hub_tests._healthy(version),
                             budgets=proc.Budgets(health=0.5), sleep=hub_tests._instant)
    return app_tests._app_tx_of(fx, runner, job_id, version=version)


def _approved_job_interrupted(tmp_path, kind, *, move, **flags):
    """(fixture, exécuteur, transaction, SHA approuvé, SHA de la cible) d'un
    job APPROUVÉ dont le premier plan est prêt (``awaiting_approval``,
    ``request.approved`` vrai), coupé avant la borne (``interrupted``) avec
    reprise demandée (``request.resume``) ; ``flags`` s'ajoutent à la
    demande (``approved=False`` : job non approuvé). La source a publié une
    release de plus si ``move`` (la cible a changé), rien sinon. La sonde
    est saine sur la version visée : sans garde, le job repris irait jusqu'à
    son terme."""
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
    runner = _runner_of(kind)
    return fx, runner, _tx_of(kind, fx, runner, job_id, version=version), \
        approved_sha, target_sha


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
    assert job["request"]["resume"] is False         # consommé par la reprise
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
    assert job["request"]["resume"] is False         # consommé par la reprise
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


# ── Complément A : la garde vaut aussi derrière une étape hôte ───────────────

# Une étape hôte requise par la cible (gabarit d'unité systemd modifié).
_HOST_STEP = [{"id": "unit:hubctl-update.service", "detail": "gabarit modifié"}]


def _execute_of(kind):
    """La machine à états du kind."""
    return txmod.execute if kind == "hub" else txmod.execute_app


def _live_dir(kind, fx):
    """Dossier vivant du composant (``VERSION``, ``.env``)."""
    return fx.hub_dir if kind == "hub" else fx.app_dir


def _assert_resume_with_host_steps_requires_new_approval(tmp_path, kind):
    """Étapes du scénario, pour un kind : reprise sur une cible changée qui
    exige une étape hôte → ``blocked_host_step``, approbation retirée ;
    « recontrôler » (détection vide) → ``awaiting_approval`` sans rien
    exécuter ; l'approbation du nouveau plan lance la transaction."""
    live, approved, later = _VERSIONS[kind]
    execute = _execute_of(kind)
    fx, runner, tx, old_sha, new_sha = _approved_job_interrupted(
        tmp_path, kind, move=True)
    tx.host_check = lambda *a, **kw: list(_HOST_STEP)   # la nouvelle cible exige une étape hôte
    job_id = tx.job["id"]
    assert execute(tx) == 1
    assert tx.job["state"] == "blocked_host_step"
    job = jrn.read_job(fx.journal_root, job_id)
    assert job["plan"]["target_sha"] == new_sha != old_sha
    assert job["request"]["approved"] is False          # retirée dès maintenant, persistée
    _assert_single_reset(fx, job_id, previous=(old_sha, approved),
                         target=(new_sha, later))
    assert _live_mutations(runner) == []
    # « recontrôler » une fois l'étape hôte faite : la détection vide ramène
    # le job en attente et il n'exécute RIEN — il attend un clic
    jrn.set_state(fx.journal_root, job_id, "blocked_host_step",
                  request={**job["request"], "recheck": True})
    runner = _runner_of(kind)
    assert execute(_tx_of(kind, fx, runner, job_id, version=later)) == 1
    job = jrn.read_job(fx.journal_root, job_id)
    assert job["state"] == "awaiting_approval"
    assert job["request"]["approved"] is False
    assert _live_mutations(runner) == []
    assert (_live_dir(kind, fx) / "VERSION").read_text().strip() == live
    # l'approbation du NOUVEAU plan le lance : la transaction va à son terme
    jrn.set_state(fx.journal_root, job_id, "awaiting_approval",
                  request={**job["request"], "approved": True})
    runner = _runner_of(kind)
    assert execute(_tx_of(kind, fx, runner, job_id, version=later)) == 0
    assert (_live_dir(kind, fx) / "VERSION").read_text().strip() == later


def test_hub_resume_target_change_with_host_steps_requires_new_approval(tmp_path):
    """Complément du correctif 1 : la cible a changé ET elle exige une étape
    hôte. L'approbation de l'ancien plan est retirée dès la reprise finie en
    ``blocked_host_step`` ; après « recontrôler » (détection vide), le job
    revient en ``awaiting_approval`` et attend un clic au lieu de s'exécuter
    sur un plan que l'admin n'a jamais approuvé."""
    _assert_resume_with_host_steps_requires_new_approval(tmp_path, "hub")


def test_app_resume_target_change_with_host_steps_requires_new_approval(tmp_path):
    """Même garde pour un job app (voir le test Hub)."""
    _assert_resume_with_host_steps_requires_new_approval(tmp_path, "app")


# ── Complément B : les drapeaux resume et recheck sont consommés UNE fois ─────


class _PowerLoss(BaseException):
    """Coupure brutale de l'exécuteur — pas une ``Exception`` : le filet du
    job ne l'attrape pas, comme un SIGKILL du sous-processus."""


def _cut_before(runner, match) -> None:
    """Coupe l'exécuteur à la première commande vérifiant ``match``."""
    fired = []

    def cut(cmd, kw):
        if match(cmd) and not fired:
            fired.append(1)
            raise _PowerLoss("coupure")

    runner.before_call = cut


@pytest.mark.parametrize("kind", ["hub", "app"])
def test_resume_flag_is_consumed_once(tmp_path, kind):
    """Un job coupé DEUX fois ne repart pas seul : ``request.resume`` n'autorise
    QU'UNE reprise. Posé par un clic, il est remis à faux et persisté AVANT que
    le job ne poursuive — donc déjà consommé quand la reprise est coupée
    pendant la préparation. Rattaché ``interrupted`` par le démon, le job ne
    relance ni fetch ni build : il attend un nouveau clic, qui le repose."""
    _live, approved, _later = _VERSIONS[kind]
    execute = _execute_of(kind)
    fx, runner, tx, _old_sha, _target_sha = _approved_job_interrupted(
        tmp_path, kind, move=False, approved=False)
    job_id = tx.job["id"]

    def stored():
        return jrn.read_job(fx.journal_root, job_id)

    # 1re reprise : coupée pendant la nouvelle préparation
    _cut_before(runner, lambda cmd: cmd[:2] == ["git", "fetch"])
    with pytest.raises(_PowerLoss):
        execute(tx)
    assert stored()["request"]["resume"] is False    # consommé AVANT de poursuivre
    # le démon rattache le job coupé (interrupted, demande inchangée) : il
    # attend un nouveau clic — rien n'est relancé
    jrn.set_state(fx.journal_root, job_id, "interrupted", error="reprise après coupure")
    runner = _runner_of(kind)
    tx = _tx_of(kind, fx, runner, job_id, version=approved)
    assert execute(tx) == 1
    assert (tx.job["state"], runner.calls) == ("interrupted", [])
    # un nouveau clic le repose : la reprise repart (comportement après clic inchangé)
    jrn.set_state(fx.journal_root, job_id, "interrupted",
                  request={**tx.job["request"], "resume": True})
    runner = _runner_of(kind)
    tx = _tx_of(kind, fx, runner, job_id, version=approved)
    assert execute(tx) == 1
    assert tx.job["state"] == "awaiting_approval"
    assert [c for c, _kw in runner.calls if c[:2] == ["git", "fetch"]]
    assert stored()["request"]["resume"] is False


@pytest.mark.parametrize("kind", ["hub", "app"])
def test_recheck_flag_is_consumed_once(tmp_path, kind):
    """Un job toujours bloqué ne repasse pas seul le contrôle d'étapes hôte :
    ``request.recheck`` n'autorise QU'UN contrôle. Consommé et persisté avant
    la détection, il ne reste pas posé — au tick suivant, plus rien ne se
    passe. Un nouveau clic le repose : la détection vide ramène le job en
    attente (comportement après clic inchangé)."""
    execute = _execute_of(kind)
    fx, job_id = (hub_tests._blocked_by_host_step(tmp_path) if kind == "hub"
                  else app_tests._app_blocked_by_host_step(tmp_path))

    def detector(steps):
        """Transaction du job bloqué dont la détection compte ses appels."""
        runner = _runner_of(kind)
        tx = _tx_of(kind, fx, runner, job_id, version=_VERSIONS[kind][2])
        checks = []

        def detect(*a, **kw):
            checks.append(1)
            return list(steps)

        tx.host_check = detect
        return tx, checks

    def click():
        jrn.set_state(fx.journal_root, job_id, "blocked_host_step",
                      request={**jrn.read_job(fx.journal_root, job_id)["request"],
                               "recheck": True})

    # « recontrôler » : la détection rejoue UNE fois, le job reste bloqué
    click()
    tx, checks = detector(_HOST_STEP)
    assert execute(tx) == 1
    assert (tx.job["state"], checks) == ("blocked_host_step", [1])
    assert jrn.read_job(fx.journal_root, job_id)["request"]["recheck"] is False
    # tick suivant : rien ne se passe tout seul, la détection n'est pas rejouée
    tx, checks = detector(_HOST_STEP)
    assert execute(tx) == 1
    assert (tx.job["state"], checks) == ("blocked_host_step", [])
    # un nouveau clic le repose : détection vide → le job repart en attente
    click()
    tx, checks = detector([])
    assert execute(tx) == 1
    assert (tx.job["state"], checks) == ("awaiting_approval", [1])
    assert jrn.read_job(fx.journal_root, job_id)["request"]["recheck"] is False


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


# ── Correctif 3 : un retour arrière dont la santé ne repasse pas ÉCHOUE ──────

# Détail de la porte de santé rejouée d'une sonde jamais saine (budget épuisé).
_UNHEALTHY_DETAIL = "porte de santé non passée après 0 s : status='starting'"


def _assert_rollback_failed_unhealthy(tx, *, live_version, new_version):
    """Le job finit ``rollback_failed`` (retour 1) pour une porte de santé
    qui ne repasse pas sur la version d'origine : le verdict porte la cause
    suivie du constat, le remède est la procédure manuelle (spéc §13)."""
    assert tx.job["state"] == "rollback_failed"
    verdict = tx.job["verdict"]
    assert verdict["reason"] == "rollback_failed"
    assert verdict["detail"] == (
        f"porte de santé non passée : {_UNHEALTHY_DETAIL} — la porte de santé "
        f"n'est pas repassée sur {live_version} : {_UNHEALTHY_DETAIL}")
    assert tx.job["error"] == (
        f"la porte de santé n'est pas repassée sur {live_version} : {_UNHEALTHY_DETAIL}")
    assert (verdict["from_version"], verdict["to_version"]) == (live_version, new_version)
    assert verdict["remedy"] and "procédure manuelle" in verdict["remedy"]
    assert "point de restauration est conservé" in verdict["remedy"]


def test_hub_rollback_with_unhealthy_old_version_ends_rollback_failed_and_keeps_restore_point(
        tmp_path):
    """La nouvelle version ne redevient jamais saine → retour arrière ; la
    mécanique réussit, mais l'ANCIENNE version ne repasse pas davantage la
    porte de santé. L'admin n'a alors ni service sain ni de quoi réessayer :
    le job finit ``rollback_failed`` (retour 1) au lieu de « rolled_back », le
    point de restauration est CONSERVÉ — jamais purgé — et le remède est la
    procédure manuelle (spéc §13 : jamais de « ✓ Rollback terminé »
    mensonger). L'espace de travail suit : conservé, comme pour toute
    mécanique en échec."""
    fx, runner, tx = hub_tests._ready_to_approve(tmp_path, version="3.101.0")
    tx.probe = hub_tests._unhealthy       # ni la nouvelle ni l'ancienne n'est saine
    assert txmod.execute(tx) == 1
    _assert_rollback_failed_unhealthy(tx, live_version="3.100.0", new_version="3.101.0")
    # la mécanique a bien eu lieu : le parc est revenu à l'ancienne version…
    cmds = [" ".join(c) for c, _kw in runner.calls]
    assert any("ON_ERROR_STOP=1" in c for c in cmds)          # replay du dump
    assert "docker compose -p hub_base up -d" in cmds         # ancienne version remontée
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.100.0"
    # …mais le point de restauration n'est PAS consommé : tags ``:rollback-*``
    # intacts, ``restore/`` en place, espace de travail conservé
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "rmi"]]
    assert (tx.job_dir / "restore" / "manifest.json").exists()
    assert (tx.job_dir / "restore" / "env.bak").exists()
    assert tx.work_dir.exists()


def test_app_rollback_with_unhealthy_old_version_ends_rollback_failed_and_keeps_restore_point(
        tmp_path):
    """Même garde pour un job app : retour arrière mécaniquement réussi mais
    ancienne version jamais saine → ``rollback_failed`` (retour 1), point de
    restauration CONSERVÉ (dump, ``.env``, manifeste), procédure manuelle
    sous le projet compose de l'app — dépôt remis à son SHA d'origine
    compris."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = app_tests._app_ready_to_approve(tmp_path, fx)
    live_head = helpers.app_head(fx)
    tx.probe = app_tests._unhealthy
    assert txmod.execute_app(tx) == 1
    _assert_rollback_failed_unhealthy(tx, live_version="4.10.0", new_version="4.11.0")
    assert "docker compose -p monapp up -d" in tx.job["verdict"]["remedy"]
    assert "SHA d'origine" in tx.job["verdict"]["remedy"]
    # l'app vivante est revenue à l'ancienne version…
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert helpers.app_head(fx) == live_head
    # …et le point de restauration reste entier, prêt pour la reprise manuelle
    restore = tx.job_dir / "restore"
    assert (restore / "manifest.json").exists()
    assert (restore / "app_db.sql").exists() and (restore / "env.bak").exists()
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "rmi"]]
    assert tx.work_dir.exists()

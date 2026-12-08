# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_tx — préparation de la mise à jour du Hub (tâche 8 du
plan « refonte du système de mise à jour », spéc §7-1).

La préparation ne touche RIEN de vivant : fetch par HTTPS sur URL explicite
(PAT jamais en argv), cible figée (SHA), espace de travail = méta complet
avec sous-modules aux SHA figés, .env final calculé UNE fois (0600), build
par ``docker compose -p <projet> build`` DANS l'espace de travail, images
attendues vérifiées AVANT toute approbation, étapes hôte détectées. Sorties :
``awaiting_approval``, ``blocked_host_step``, ``succeeded``
(``already_up_to_date`` / ``dry_run``) ou ``failed``
(prechecks/disk/source/build/image_missing).

Les helpers de ce fichier (``_tx``, ``_ready_to_approve``, ``_unhealthy``,
``_unhealthy_new_only``, ``_healthy``, ``COMPOSE_WITH_REQUIRED_BRAND_NEW``)
sont réutilisés par les tâches 9 à 11.
"""
import dataclasses
import errno
import json
import os
import subprocess
import types
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hubctl_cli import engine_env as env
from hubctl_cli import engine_journal as jrn
from hubctl_cli import engine_proc as proc
from hubctl_cli import engine_tx as txmod
from hubctl_cli import hub_state
from hubctl_cli.tests import engine_helpers as helpers


COMPOSE_WITH_REQUIRED_BRAND_NEW = """services:
  db:
    image: postgres:16-alpine
    environment:
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
      BRAND_NEW: ${BRAND_NEW:?réponse attendue à l'approbation}
  hub-api:
    build:
      context: ./docker
  hub-frontend:
    build:
      context: ./frontend
"""


# ── Helpers partagés (tâches 9 à 11) ─────────────────────────────────────────


def _unhealthy(url, *, timeout=0.0):
    """Sonde jamais saine : la porte de santé ne passe pas."""
    return {"status": "starting", "version": "0.0.0"}


def _healthy(version):
    """Sonde toujours saine, avec le numéro de version donné."""
    def probe(url, *, timeout=0.0):
        return {"status": "healthy", "version": version}
    return probe


def _unhealthy_new_only(fx, new="3.101.0"):
    """Sonde réaliste : la NOUVELLE version ne redevient jamais saine ;
    l'ancienne, revenue en service après le retour arrière, est saine à son
    numéro. Un retour arrière dont l'ancienne version n'est pas saine
    ÉCHOUE (``rollback_failed``) : les tests d'un retour arrière réussi ont
    donc besoin de cette sonde, et non de ``_unhealthy``."""
    def probe(url, *, timeout=0.0):
        live = (fx.hub_dir / "VERSION").read_text().strip()
        return ({"status": "starting", "version": live} if live == new
                else {"status": "healthy", "version": live})
    return probe


def _instant(_seconds: float) -> None:
    """Veille de test : la porte de santé sonde sans attendre."""
    return None


def _tx(fx, runner, *, host_check=None, job_id=None, request=None,
        probe=None, budgets=None, sleep=None) -> txmod.HubTx:
    """HubTx de test sur la fixture (job existant ou neuf). Sonde, budgets
    et veille sont injectables : les tests de bascule passent une sonde
    saine, un budget de santé court et une veille instantanée."""
    if job_id is not None:
        job = jrn.read_job(fx.journal_root, job_id)
    else:
        job = helpers.new_hub_job(fx, request=request)
    return txmod.HubTx(
        parc_root=fx.parc, state_root=fx.state_root, job=job, run=runner,
        probe=probe if probe is not None else _unhealthy,
        host_check=host_check if host_check is not None else (lambda *a, **k: []),
        budgets=budgets if budgets is not None else proc.Budgets(),
        sleep=sleep if sleep is not None else time.sleep,
    )


def _ready_to_approve(tmp_path, version="3.101.0"):
    """(fixture, exécuteur, transaction) prêts pour l'approbation : release
    publiée, prepare déjà joué, job en awaiting_approval et approuvé. La
    sonde répond saine avec la version visée (la porte de santé passera),
    et les commandes de la préparation sont purgées : les tests ne jugent
    que la suite (approbation → point de restauration → bascule)."""
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, version)
    runner = helpers.HybridRunner()
    tx = _tx(fx, runner, request={"approved": True}, probe=_healthy(version),
             budgets=proc.Budgets(health=0.5), sleep=_instant)
    plan = txmod.prepare(tx)
    assert plan is not None, tx.job.get("verdict")
    assert tx.job["state"] == "awaiting_approval"
    runner.calls.clear()
    return fx, runner, tx


# ── Le plan demandé des valeurs obligatoires AVANT toute bascule ─────────────


def test_missing_required_env_is_asked_before_switch(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0",
                            env_example="POSTGRES_PASSWORD=change\nAPPS_HOST_PATH=\nHUB_API_PORT=8000\nBRAND_NEW=\n",
                            compose=COMPOSE_WITH_REQUIRED_BRAND_NEW)
    runner = helpers.HybridRunner()
    tx = txmod.HubTx(parc_root=fx.parc, state_root=fx.state_root,
                     job=helpers.new_hub_job(fx), run=runner, probe=_unhealthy,
                     host_check=lambda *a, **k: [], budgets=proc.Budgets())
    plan = txmod.prepare(tx)
    assert plan["env"]["missing_required"] == ["BRAND_NEW"] and plan["to_version"] == "3.101.0"
    assert tx.job["state"] == "awaiting_approval"
    # seules écritures docker : les étiquettes de retour arrière, posées à la
    # préparation AVANT le build, sur l'image en service — jamais un tag
    # vers ``:latest``, jamais un ``exec``
    assert [c for c, _ in runner.calls if c[0] == "docker" and c[1] == "tag"] == [
        ["docker", "tag", "hub_base-hub-api:latest", "hub_base-hub-api:rollback-3.100.0"],
        ["docker", "tag", "hub_base-hub-frontend:latest",
         "hub_base-hub-frontend:rollback-3.100.0"]]
    assert not [c for c, _ in runner.calls if c[0] == "docker" and c[1] == "exec"]
    # le .env de travail existe en 0600, valeurs vivantes conservées
    work_env = tx.work_dir / "HUB_base" / ".env"
    text = work_env.read_text()
    assert "POSTGRES_PASSWORD=secret" in text and "BRAND_NEW=" in text
    assert os.stat(work_env).st_mode & 0o777 == 0o600


# ── La préparation ne touche jamais l'arbre vivant ───────────────────────────


def test_prepare_builds_plan_without_touching_live_tree(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    target_sha = helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner()
    tx = _tx(fx, runner)
    plan = txmod.prepare(tx)
    # le plan : de→à, SHA figé, images attendues, projet compose
    assert plan["from_version"] == "3.100.0" and plan["to_version"] == "3.101.0"
    assert plan["target_sha"] == target_sha and plan["already_up_to_date"] is False
    assert plan["project"] == "hub_base"
    assert plan["images_expected"] == ["hub_base-hub-api:latest",
                                       "hub_base-hub-frontend:latest"]
    assert plan["host_steps"] == [] and plan["env"]["missing_required"] == []
    # le vivant est intact : VERSION inchangée, arbre suivi propre
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.100.0"
    status = subprocess.run(["git", "status", "--porcelain"], cwd=fx.parc,
                            capture_output=True, text=True, check=True).stdout
    assert not [line for line in status.splitlines() if not line.startswith("??")]
    # UN build, dans l'espace de travail ; aucune commande docker sous le vivant
    builds = [(c, kw) for c, kw in runner.calls
              if c[:2] == ["docker", "compose"] and "build" in c]
    assert len(builds) == 1 and builds[0][0][:5] == ["docker", "compose", "-p", "hub_base", "build"]
    assert str(tx.work_dir) in str(builds[0][1]["cwd"])
    # (la seule commande docker lancée depuis le vivant est la LECTURE des
    # images en service — aucun build, aucune écriture)
    assert not [(c, kw) for c, kw in runner.calls
                if c[0] == "docker" and "images" not in c
                and kw.get("cwd") and str(fx.hub_dir) in str(kw["cwd"])]
    # AVANT le build : les images en service sont connues du démon (garde
    # avant la première étiquette) ; APRÈS : les images attendues sont
    # vérifiées localement avant l'approbation
    docker = [c for c, _ in runner.calls if c[0] == "docker"]
    build = next(i for i, c in enumerate(docker) if "build" in c)
    def inspects(cmds):
        return [c[3] for c in cmds if c[:3] == ["docker", "image", "inspect"]]
    assert inspects(docker[:build]) == ["hub_base-hub-api:latest",
                                        "hub_base-hub-frontend:latest"]
    assert inspects(docker[build:]) == ["hub_base-hub-api:latest",
                                        "hub_base-hub-frontend:latest"]
    # plan figé sur disque et dans le job
    assert json.loads((tx.job_dir / "plan.json").read_text(encoding="utf-8")) == plan
    assert tx.job["plan"] == plan and tx.job["state"] == "awaiting_approval"


def test_prepare_already_up_to_date_ends_succeeded(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)   # vivant déjà à la tête du remote
    runner = helpers.HybridRunner()
    tx = _tx(fx, runner)
    plan = txmod.prepare(tx)
    assert tx.job["state"] == "succeeded"
    assert tx.job["verdict"]["reason"] == "already_up_to_date"
    assert plan["already_up_to_date"] is True
    assert not [c for c, _ in runner.calls if c[0] == "docker"]
    assert not tx.work_dir.exists()


# ── Les gardes qui terminent en failed, avant toute mutation ─────────────────


def test_prepare_prechecks_failure_ends_failed_before_any_mutation(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    # arbre suivi sali dans le vivant : le gitlink HUB_base du méta diverge
    (fx.hub_dir / "CHANGELOG.md").write_text("modif locale non commitée\n")
    runner = helpers.HybridRunner()
    tx = _tx(fx, runner)
    plan = txmod.prepare(tx)
    assert plan is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "prechecks"
    assert tx.job["verdict"]["remedy"]
    assert not [c for c, _ in runner.calls if c[0] == "docker"]
    assert not tx.work_dir.exists()


def test_prepare_disk_guard_fails_closed(tmp_path, monkeypatch):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner()
    tx = _tx(fx, runner)
    disk = SimpleNamespace(percent_free=3.0, free=3 * 1024**3,
                           total=100 * 1024**3, used=97 * 1024**3)
    monkeypatch.setattr(txmod.hub_state, "get_disk_usage", lambda: disk)
    plan = txmod.prepare(tx)
    assert plan is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "disk"
    assert not [c for c, _ in runner.calls if "fetch" in c]  # rien n'a été fetché


# ── Échecs de build et d'image, dans l'espace de travail ─────────────────────


def test_prepare_build_failure_ends_failed(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner(
        script={"docker": lambda cmd, kw: proc.CmdResult(returncode=1 if "build" in cmd else 0)})
    tx = _tx(fx, runner)
    plan = txmod.prepare(tx)
    assert plan is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "build"
    # aucune bascule : le vivant reste en 3.100.0
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.100.0"
    assert not [c for c, _ in runner.calls
                if c[:2] == ["docker", "compose"]
                and "build" not in c and "images" not in c]


def test_prepare_expected_image_missing_ends_failed(tmp_path):
    """Le build réussit mais un tag attendu par le ``up -d`` manque ENSUITE :
    ``failed`` raison ``image_missing``. (Une image en service inconnue du
    démon AVANT le build est un autre refus, plus précoce :
    ``test_hub_prepare_without_running_containers_names_the_missing_image``.)"""
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    built = {"done": False}

    def no_images_after_build(cmd, kw):
        if cmd[:2] == ["docker", "compose"] and "build" in cmd:
            built["done"] = True
        if built["done"] and cmd[1:3] == ["image", "inspect"]:
            return proc.CmdResult(returncode=1)
        return proc.CmdResult(returncode=0)

    runner = helpers.HybridRunner(script={"docker": no_images_after_build})
    tx = _tx(fx, runner)
    plan = txmod.prepare(tx)
    assert plan is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "image_missing"
    inspects = [c for c, _ in runner.calls if c[:3] == ["docker", "image", "inspect"]]
    assert len(inspects) == 4  # 2 images en service contrôlées avant le build, 2 attendues après


def test_dry_run_releases_workspace_and_succeeds(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner()
    tx = dataclasses.replace(_tx(fx, runner), dry_run=True)
    plan = txmod.prepare(tx)
    assert plan["already_up_to_date"] is False
    assert tx.job["state"] == "succeeded" and tx.job["verdict"]["reason"] == "dry_run"
    assert not tx.work_dir.exists()  # espace de travail purgé


# ── Lecture du compose ───────────────────────────────────────────────────────


def test_build_services_in_file_order_and_skips_image_only():
    text = """services:
  front:
    image: nginx:1
  api:
    build:
      context: ./api
  db:
    image: postgres:16-alpine
  worker:
    build:
      context: ./worker
"""
    assert txmod.build_services(text) == ["api", "worker"]


def test_build_services_on_real_hub_compose():
    compose_file = hub_state.HUB_DIR / "docker-compose.yml"
    if not compose_file.exists():
        pytest.skip("HUB_base/docker-compose.yml absent (hors parc réel)")
    services = txmod.build_services(compose_file.read_text(encoding="utf-8"))
    # hub-api et hub-frontend, dans l'ordre du fichier (Ruling : hub-dns,
    # construit depuis le chantier B, apparaît aussi dans le résultat).
    assert "hub-api" in services and "hub-frontend" in services
    assert services.index("hub-api") < services.index("hub-frontend")


def test_image_name_matches_compose_default_naming():
    assert txmod.image_name("hub_base", "hub-api") == "hub_base-hub-api:latest"
    assert txmod.image_name("hub_base", "hub-api", tag="rollback-3.100.0") \
        == "hub_base-hub-api:rollback-3.100.0"


def test_db_target_reads_live_env(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    tx = _tx(fx, helpers.HybridRunner())
    assert txmod.db_target(tx) == ("hub-db", "hubadmin", "hub_auth")
    helpers.set_hub_env(fx, "POSTGRES_USER=admin\nPOSTGRES_DB=hub_prod\n")
    assert txmod.db_target(tx) == ("hub-db", "admin", "hub_prod")


# ── Le PAT ne transite jamais par argv ───────────────────────────────────────


def test_prepare_never_passes_pat_in_argv(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    pat = "ghp_secret_token_42"
    fx.state_root.mkdir(parents=True, exist_ok=True)
    (fx.state_root / "update_source.json").write_text(
        json.dumps({"url": str(fx.remote_meta)}), encoding="utf-8")
    pat_path = fx.state_root / "update_source.pat"
    pat_path.write_text(f"{pat}\n", encoding="utf-8")
    os.chmod(pat_path, 0o600)
    runner = helpers.HybridRunner()
    tx = _tx(fx, runner)
    plan = txmod.prepare(tx)
    assert plan["source_url"] == str(fx.remote_meta)
    assert tx.job["state"] == "awaiting_approval"
    for cmd, kw in runner.calls:
        assert pat not in " ".join(cmd)                      # jamais en argv
        env = kw.get("env") or {}
        assert pat not in " ".join(str(v) for v in env.values())  # jamais en clair
    # l'authentification passe par GIT_CONFIG_* (en-tête par commande)
    fetch_envs = [kw.get("env") or {} for cmd, kw in runner.calls
                  if cmd[0] == "git" and "fetch" in cmd]
    assert any(e.get("GIT_CONFIG_KEY_0") == "http.extraheader" for e in fetch_envs)


# ── Gitlink hors de la branche suivie : fetch du SHA explicite avant de refuser ──


def test_prepare_fetches_gitlink_sha_not_on_branch(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    # release HUB_base publiée hors de TOUTE branche de la source : le commit
    # d'une pull request (ref `refs/pull/<n>/head`). Une simple branche
    # secondaire ne conviendrait pas : le `git fetch origin` des pré-checks
    # la ramènerait déjà dans le parc vivant (refspec `refs/heads/*`).
    hub_src = helpers._scratch(fx, "hub_base")
    _git_out("checkout", "-b", "release/candidate", cwd=hub_src)
    for version in ("3.101.0-rc.1", "3.101.0-rc.2"):
        (hub_src / "VERSION").write_text(f"{version}\n")
        _git_out("add", "-A", cwd=hub_src)
        _git_out("commit", "-m", f"release HUB_base {version}", cwd=hub_src)
    stray = _git_out("rev-parse", "HEAD~1", cwd=hub_src)      # même pas une pointe de ref
    _git_out("push", "origin", "release/candidate:refs/pull/7/head", cwd=hub_src)
    # le dépôt nu local ne sert un SHA hors pointes de refs que sur autorisation
    # (les forges l'ont activée : uploadpack.allowAnySHA1InWant)
    _git_out("config", "uploadpack.allowAnySHA1InWant", "true", cwd=fx.remote_hub_base)
    # le méta fige ce gitlink et publie sur main ; le parc vivant reste en arrière
    meta_src = helpers._scratch(fx, "meta")
    # le commit n'est atteignable que par ce ref (jamais une branche) : le
    # refspec par défaut d'un clone ne le ramène pas, il faut le demander
    _git_out("fetch", "origin", "refs/pull/7/head", cwd=meta_src / "HUB_base")
    _git_out("checkout", "--detach", stray, cwd=meta_src / "HUB_base")
    (meta_src / "VERSION").write_text("3.101.0-rc.1\n")
    _git_out("add", "-A", cwd=meta_src)
    _git_out("commit", "-m", "release 3.101.0-rc.1", cwd=meta_src)
    _git_out("push", "origin", "main", cwd=meta_src)
    unknown = subprocess.run(["git", "cat-file", "-e", stray], cwd=fx.hub_dir,
                             capture_output=True)
    assert unknown.returncode != 0                 # précondition : absent du vivant
    runner = helpers.HybridRunner()
    tx = _tx(fx, runner)
    plan = txmod.prepare(tx)
    assert plan is not None, tx.job.get("verdict")
    assert tx.job["state"] == "awaiting_approval"
    assert plan["to_version"] == "3.101.0-rc.1"
    # le commit a été demandé à la source par son SHA explicite, puis figé
    assert [c for c, _ in runner.calls if c[:2] == ["git", "fetch"] and c[-1] == stray]
    assert (tx.work_dir / "HUB_base" / "VERSION").read_text().strip() == "3.101.0-rc.1"


# ── Tâche 9 : approbation, point de restauration, bascule, santé, succès ─────


def _mark(cmd):  # empreinte courte d'une commande docker
    if cmd[1] == "tag":      return "tag:" + cmd[3].split(":")[0].removeprefix("hub_base-")
    if cmd[1] == "exec":     return "dump" if "pg_dump" in cmd else "psql"
    if cmd[1] == "compose":  return cmd[cmd.index("-p") + 2] if "build" not in cmd else "build"
    return cmd[1]


def _git_out(*args: str, cwd) -> str:
    """Sortie dépouillée d'une commande git de test (échec = exception)."""
    result = subprocess.run(["git", *args], cwd=cwd, check=True,
                            capture_output=True, text=True)
    return result.stdout.strip()


def test_full_success_path_command_order(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")   # prepare() déjà joué
    assert txmod.execute(tx) == 0
    # Ruling (tâche 9) : la bascule RE-VÉRIFIE les images attendues avant de
    # toucher le vivant (spéc §7 : « la bascule ne build pas » est une
    # garantie vérifiée). Elles le sont d'abord AVANT le point de restauration
    # (fenêtre d'approbation : l'une a pu disparaître — l'échec y est propre),
    # puis une dernière fois dans la bascule (filet de dernier recours) —
    # d'où quatre marqueurs « image » ; et le point de restauration ne
    # re-marque rien (recette VM du 08/12 : les étiquettes de retour arrière
    # sont posées à la préparation, AVANT le build) : il contrôle les siennes.
    assert [_mark(c) for c, _ in runner.calls if c[0] == "docker"] == [
        "image", "image", "image", "image", "dump", "image", "image", "up"]
    assert tx.job["state"] == "succeeded" and tx.job["verdict"]["reason"] == "updated"
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.101.0"
    assert not tx.work_dir.exists()          # espace de travail purgé en fin de job


def test_switch_marks_switch_started_before_first_mutation(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path)
    seen = []
    # Seules les commandes docker de MUTATION sont soumises au drapeau : les
    # lectures (``docker image inspect``, re-vérification des images d'AVANT
    # le point de restauration) ne touchent rien.
    mutations = ("tag", "exec", "compose")

    def note(cmd, kw):
        if cmd[0] == "docker" and cmd[1] in mutations:
            seen.append(jrn.read_job(fx.journal_root, tx.job["id"])["switch_started"])

    runner.before_call = note
    txmod.execute(tx)
    assert seen and all(seen)          # le drapeau est posé avant la première commande docker de mutation
    # l'événement switch_started (borne de reprise, spéc §8) est au journal
    events = [e["type"] for e in jrn.read_events(fx.journal_root, tx.job["id"])]
    assert "switch_started" in events


def test_switch_on_attached_branch_fast_forwards(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path)
    helpers.attach_branch(fx)          # poste de dev : méta et sous-module sur main
    assert txmod.execute(tx) == 0
    target_sha = tx.job["plan"]["target_sha"]
    # le méta vivant reste sur main, avancé au SHA cible (fast-forward)
    assert _git_out("rev-parse", "--abbrev-ref", "HEAD", cwd=fx.parc) == "main"
    assert _git_out("rev-parse", "HEAD", cwd=fx.parc) == target_sha
    # le sous-module est rattaché à main, au SHA figé par le méta
    assert _git_out("rev-parse", "--abbrev-ref", "HEAD", cwd=fx.hub_dir) == "main"
    gitlink = _git_out("ls-tree", "HEAD", "HUB_base", cwd=fx.parc).split()[2]
    assert _git_out("rev-parse", "HEAD", cwd=fx.hub_dir) == gitlink
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.101.0"
    status = _git_out("status", "--porcelain", cwd=fx.parc)
    assert not [line for line in status.splitlines() if not line.startswith("??")]


def test_submodule_left_detached_when_its_branch_tip_differs(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path)
    helpers.attach_branch(fx)
    # la branche locale du sous-module porte des commits au-delà du gitlink
    subprocess.run(["git", "commit", "--allow-empty", "-m", "commit local"],
                   cwd=fx.hub_dir, check=True, capture_output=True)
    local_tip = _git_out("rev-parse", "main", cwd=fx.hub_dir)
    assert txmod.execute(tx) == 0
    # pas de fast-forward possible → sous-module détaché au gitlink, branche
    # locale intacte, jamais de méta sale
    assert helpers._is_detached(fx.hub_dir)
    gitlink = _git_out("ls-tree", "HEAD", "HUB_base", cwd=fx.parc).split()[2]
    assert _git_out("rev-parse", "HEAD", cwd=fx.hub_dir) == gitlink
    assert _git_out("rev-parse", "main", cwd=fx.hub_dir) == local_tip
    status = _git_out("status", "--porcelain", cwd=fx.parc)
    assert not [line for line in status.splitlines() if not line.startswith("??")]


def test_restore_point_dump_failure_prevents_switch(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path)
    runner.script["docker"] = lambda cmd, kw: (
        proc.CmdResult(returncode=1) if "pg_dump" in cmd else proc.CmdResult(returncode=0))
    assert txmod.execute(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "dump"
    # pas de bascule sans point de restauration complet
    assert not [c for c, _ in runner.calls if c[:2] == ["docker", "compose"]]
    events = [e["type"] for e in jrn.read_events(fx.journal_root, tx.job["id"])]
    assert "switch_started" not in events
    assert not tx.work_dir.exists() and not (tx.job_dir / "restore").exists()


def _write_restore_manifest(job_dir: Path) -> Path:
    """Point de restauration minimal d'un job précédent (pour la rétention)."""
    restore = job_dir / "restore"
    restore.mkdir(parents=True, exist_ok=True)
    jrn.write_json_atomic(restore / "manifest.json", {
        "project": "hub_base",
        "images": [["hub-api", "rollback-3.100.0"]],
        "db": {"container": "hub-db", "user": "hubadmin", "name": "hub_auth"},
        "services": ["hub-api"],
        "versions": {"from": "3.100.0", "to": "3.101.0"},
        "git": {"meta_branch": "main", "meta_sha": "0" * 40,
                "submodules": {"HUB_base": "1" * 40},
                "submodules_branch": {"HUB_base": None}},
    })
    return restore


def test_previous_restore_point_is_purged_after_success(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")
    prior = helpers.new_hub_job(fx)
    jrn.set_state(fx.journal_root, prior["id"], "succeeded")
    prior_restore = _write_restore_manifest(jrn.job_dir(fx.journal_root, prior["id"]))
    assert txmod.execute(tx) == 0
    assert not prior_restore.exists()          # le précédent est purgé (rétention = 1)
    assert [c for c, _ in runner.calls if c[:2] == ["docker", "rmi"]] == [
        ["docker", "rmi", "hub_base-hub-api:rollback-3.100.0"]]
    # celui du job courant devient « le précédent » : il reste en place
    assert (tx.job_dir / "restore" / "manifest.json").exists()


def test_approval_values_reach_the_live_env(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path)
    job_id = tx.job["id"]
    jrn.set_state(fx.journal_root, job_id, "awaiting_approval",
                  request={"approved": True, "values": {"HUB_API_PORT": "8001"}})
    tx.job.clear()
    tx.job.update(jrn.read_job(fx.journal_root, job_id))
    assert txmod.execute(tx) == 0
    values = env.parse_env((fx.hub_dir / ".env").read_text(encoding="utf-8"))
    assert values["HUB_API_PORT"] == "8001" and values["POSTGRES_PASSWORD"] == "secret"
    assert os.stat(fx.hub_dir / ".env").st_mode & 0o777 == 0o600


ENV_EXAMPLE_WITH_BRAND_NEW = ("POSTGRES_PASSWORD=change\nAPPS_HOST_PATH=\n"
                              "HUB_API_PORT=8000\nBRAND_NEW=\n")


def test_failure_before_switch_ends_failed_and_cleans_workdir(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0", env_example=ENV_EXAMPLE_WITH_BRAND_NEW,
                            compose=COMPOSE_WITH_REQUIRED_BRAND_NEW)
    runner = helpers.HybridRunner()
    tx = _tx(fx, runner, request={"approved": True})   # approuvé SANS les valeurs
    assert txmod.prepare(tx) is not None
    assert tx.job["state"] == "awaiting_approval"
    assert txmod.execute(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "values"
    # rien de vivant n'a bougé ; espace de travail et restore/ sont retirés
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.100.0"
    assert not tx.work_dir.exists() and not (tx.job_dir / "restore").exists()


# ── Tâche 10 : échecs après la bascule et retour arrière, base comprise ──────


def test_health_timeout_rolls_back_with_db_restore(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")
    tx.probe = _unhealthy_new_only(fx)   # la nouvelle jamais saine, l'ancienne saine à son retour
    assert txmod.execute(tx) == 3
    cmds = [" ".join(c) for c, _ in runner.calls]
    assert any("pg_terminate_backend" in c for c in cmds)
    assert any(c.startswith("docker exec hub-db psql") and "DROP DATABASE" in c for c in cmds)
    assert any("CREATE DATABASE" in c for c in cmds)
    replay = next(k for c, k in runner.calls if "ON_ERROR_STOP=1" in c)
    assert replay["stdin_path"].name == "hub_auth.sql"
    assert tx.job["state"] == "rolled_back" and tx.job["verdict"]["reason"] == "rolled_back"
    assert helpers.meta_head(fx) != tx.job["plan"]["target_sha"]     # le méta vivant est revenu
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.100.0"
    values = env.parse_env((fx.hub_dir / ".env").read_text(encoding="utf-8"))
    assert values == env.parse_env(helpers.DEFAULT_LIVE_ENV)         # .env restauré


def test_enospc_at_switch_env_copy_rolls_back_not_failed(tmp_path, monkeypatch):
    """Revue C : une exception non-TxError survenue APRÈS la borne de
    bascule — ici ``OSError(ENOSPC)`` au moment de la copie du ``.env``
    final vers le vivant — déclenche le retour arrière (état
    ``rolled_back``), JAMAIS un ``failed`` terminal ; le ``.env`` vivant
    reste intact."""
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")
    real_copyfile = txmod.shutil.copyfile
    copies = {"n": 0}

    def enospc_at_switch(src, dst, **kw):
        copies["n"] += 1
        if copies["n"] == 2:  # copie n°2 : le .env final → vivant (bascule)
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copyfile(src, dst)

    monkeypatch.setattr(txmod.shutil, "copyfile", enospc_at_switch)
    tx.probe = _unhealthy_new_only(fx)   # l'ancienne version revient saine
    assert txmod.execute(tx) == 3
    assert tx.job["state"] == "rolled_back"        # retour arrière tenté
    assert tx.job["state"] != "failed"             # jamais terminal ``failed``
    assert (fx.hub_dir / ".env").read_text(encoding="utf-8") \
        == helpers.DEFAULT_LIVE_ENV                # .env vivant intact


def test_switch_env_copy_never_truncates_live_env(tmp_path, monkeypatch):
    """Revue C : la copie du ``.env`` est atomique — un ENOSPC pendant la
    bascule (la copie tronque sa destination avant d'échouer, comme le vrai
    ``copyfile``) ne laisse JAMAIS le ``.env`` vivant tronqué : le retour
    arrière remet le contenu d'origine et le job finit ``rolled_back``."""
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")
    real_copyfile = txmod.shutil.copyfile
    copies = {"n": 0}

    def enospc_truncating(src, dst, **kw):
        copies["n"] += 1
        if copies["n"] == 2:  # copie n°2 : le .env final → vivant (bascule)
            Path(dst).write_text("", encoding="utf-8")   # tronque sa cible
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copyfile(src, dst)

    monkeypatch.setattr(txmod.shutil, "copyfile", enospc_truncating)
    tx.probe = _unhealthy_new_only(fx)   # l'ancienne version revient saine
    assert txmod.execute(tx) == 3
    assert tx.job["state"] == "rolled_back"
    # le .env vivant n'est jamais laissé tronqué : contenu d'origine
    assert (fx.hub_dir / ".env").read_text(encoding="utf-8") \
        == helpers.DEFAULT_LIVE_ENV


def test_restore_point_dump_is_private_0600(tmp_path, monkeypatch):
    """Revue I1 : le dump PostgreSQL (``restore/<base>.sql`` — données de
    la base : hashes, tokens) n'est jamais lisible par d'autres que le
    moteur : 0600, quelle que soit l'umask."""
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")

    def dump(cmd, kw):
        if "pg_dump" in cmd:
            Path(kw["stdout_path"]).write_bytes(b"-- dump postgres\n")
        return proc.CmdResult(returncode=0)

    runner.script["docker"] = dump
    old_umask = os.umask(0o022)          # umask standard : le dump naît 0644
    try:
        txmod.create_restore_point(tx)
    finally:
        os.umask(old_umask)
    dump_path = tx.job_dir / "restore" / "hub_auth.sql"
    assert os.stat(dump_path).st_mode & 0o777 == 0o600


def test_non_ancestor_target_fails_before_boundary(tmp_path):
    """Revue I2 : la revérification des images et le contrôle d'ancestralité
    ont lieu AVANT la borne de bascule — une cible non atteignable en
    fast-forward (méta vivant divergé : ``git merge-base --is-ancestor``
    faux) termine en ``failed`` AVANT la borne, sans aucune commande docker
    de bascule (pas d'``up``, pas de ``pg_terminate_backend``/``DROP``) :
    jamais un retour arrière destructeur pour un échec propre."""
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")
    # le méta vivant diverge : un commit local dont la cible n'est pas
    # atteignable en fast-forward
    (fx.parc / "LOCAL.md").write_text("divergence locale\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=fx.parc, check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-m", "commit local divergent"],
                   cwd=fx.parc, check=True, capture_output=True)
    assert txmod.execute(tx) == 1
    assert tx.job["state"] == "failed"
    cmds = [" ".join(c) for c, _ in runner.calls]
    assert not any("compose" in c and " up" in c for c in cmds)
    assert not any("pg_terminate_backend" in c for c in cmds)
    assert not any("DROP DATABASE" in c for c in cmds)
    events = [e["type"] for e in jrn.read_events(fx.journal_root, tx.job["id"])]
    assert "switch_started" not in events   # l'échec a eu lieu AVANT la borne
    assert not tx.work_dir.exists()         # nettoyage complet, comme failed


def test_rolled_back_releases_worktrees_and_workdir(tmp_path):
    """Revue I3 : ``rolled_back`` libère l'espace de travail comme le fait
    ``succeed`` — worktrees du job retirés des dépôts vivants (``git
    worktree list`` sans entrée du job) et dossier ``work/<id>`` supprimé
    (sinon ~1 Go et des entrées résiduelles)."""
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")
    tx.probe = _unhealthy_new_only(fx)   # la nouvelle jamais saine, l'ancienne saine à son retour
    assert txmod.execute(tx) == 3
    assert tx.job["state"] == "rolled_back"
    assert not tx.work_dir.exists()
    for repo in (fx.parc, fx.hub_dir):
        listing = subprocess.run(["git", "worktree", "list", "--porcelain"],
                                 cwd=repo, check=True, capture_output=True,
                                 text=True).stdout
        assert str(tx.work_dir) not in listing


def test_rollback_failure_keeps_restore_point_and_ends_rollback_failed(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")
    tx.probe = _unhealthy
    # le replay du dump rend 1 : le retour arrière échoue
    runner.script["docker"] = lambda cmd, kw: (
        proc.CmdResult(returncode=1) if "ON_ERROR_STOP=1" in cmd
        else proc.CmdResult(returncode=0))
    assert txmod.execute(tx) == 1
    assert tx.job["state"] == "rollback_failed"
    assert tx.job["verdict"]["reason"] == "rollback_failed"
    assert tx.job["verdict"]["remedy"]                    # procédure manuelle affichée
    assert (tx.job_dir / "restore" / "manifest.json").exists()   # conservé


def test_rollback_checks_the_replay_return_code(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")
    tx.probe = _unhealthy
    runner.script["docker"] = lambda cmd, kw: (
        proc.CmdResult(returncode=1) if "ON_ERROR_STOP=1" in cmd
        else proc.CmdResult(returncode=0))
    assert txmod.execute(tx) == 1
    assert tx.job["state"] != "rolled_back"               # jamais « ✓ Rollback » mensonger
    replay = next((c, k) for c, k in runner.calls if "ON_ERROR_STOP=1" in c)
    assert replay[1]["stdin_path"].name == "hub_auth.sql"  # le dump entier, en stdin


def test_health_gate_expects_from_version_after_rollback(tmp_path, monkeypatch):
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")
    tx.probe = _unhealthy
    expected_seen = []

    def spy(t, *, expected):
        expected_seen.append(expected)
        if len(expected_seen) == 1:
            return proc.HealthResult(ok=False, detail="nouvelle version jamais saine")
        return proc.HealthResult(ok=True, detail="ancienne version saine",
                                 version=expected)

    monkeypatch.setattr(txmod, "check_health", spy)
    assert txmod.execute(tx) == 3
    # première porte : la cible ; porte rejouée après bascule : la version d'origine
    assert expected_seen == ["3.101.0", "3.100.0"]
    assert tx.job["state"] == "rolled_back"


def test_rollback_without_restore_point_ends_rollback_failed(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path)
    # aucun point de restauration : le retour arrière échoue fermé
    txmod.rollback(tx, cause="essai sans filet")
    assert tx.job["state"] == "rollback_failed"
    assert tx.job["verdict"]["remedy"]
    assert not [c for c, _ in runner.calls if c[0] == "docker"]   # rien n'a été tenté


def test_successful_rollback_purges_its_restore_point(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")
    tx.probe = _unhealthy_new_only(fx)   # la nouvelle jamais saine, l'ancienne saine à son retour
    assert txmod.execute(tx) == 3
    assert tx.job["state"] == "rolled_back"
    # rétention = 1 : le point de restauration consommé est purgé (tags et restore/)
    assert not (tx.job_dir / "restore").exists()
    assert [c for c, _ in runner.calls if c[:2] == ["docker", "rmi"]] == [
        ["docker", "rmi", "hub_base-hub-api:rollback-3.100.0"],
        ["docker", "rmi", "hub_base-hub-frontend:rollback-3.100.0"]]


# ── Tâche 11 : étapes hôte bloquantes et décisions de reprise ────────────────


def _blocked_by_host_step(tmp_path):
    """(fixture, job-id) d'un job arrêté en blocked_host_step avant toute
    mutation (une unité systemd a changé dans la cible)."""
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner()
    step = [{"id": "unit:hubctl-update.service", "detail": "gabarit modifié"}]
    tx = _tx(fx, runner, host_check=lambda *a, **k: step)
    txmod.execute(tx)
    assert tx.job["state"] == "blocked_host_step"
    return fx, tx.job["id"]


def test_host_step_blocks_before_any_mutation(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner()
    step = [{"id": "unit:hubctl-update.service", "detail": "gabarit modifié"}]
    tx = _tx(fx, runner, host_check=lambda *a, **k: step)
    txmod.execute(tx)
    assert tx.job["state"] == "blocked_host_step"
    assert tx.job["plan"]["host_steps"] == step
    # rien de vivant n'a bougé : aucun ``exec``, aucun arrêt ni démarrage,
    # aucune étiquette vers ``:latest``. Le build a eu lieu dans l'espace de
    # travail (jamais sous le vivant) et seules les étiquettes de retour
    # arrière ont été posées — la reprise après « recontrôler » trouve les
    # images de la nouvelle version déjà construites.
    docker = [c for c, _ in runner.calls if c[0] == "docker"]
    assert not [c for c in docker if c[1] == "exec"]
    assert not [c for c in docker if c[:2] == ["docker", "compose"]
                and any(word in c for word in ("stop", "up"))]
    assert not [c for c in docker if c[1] == "tag" and ":rollback-" not in c[3]]
    builds = [kw for c, kw in runner.calls
              if c[:2] == ["docker", "compose"] and "build" in c]
    assert builds and all(str(fx.hub_dir) not in str(kw["cwd"]) for kw in builds)
    assert tx.job["plan"]["rollback_images"] == [
        ["hub-api", "rollback-3.100.0"], ["hub-frontend", "rollback-3.100.0"]]


def test_blocked_host_step_carries_the_single_remedy(tmp_path):
    fx, job_id = _blocked_by_host_step(tmp_path)
    job = jrn.read_job(fx.journal_root, job_id)
    # une seule consigne, dans le plan et dans le verdict
    assert job["plan"]["remedy"] == "sudo ./install.sh"
    assert job["verdict"]["remedy"] == "sudo ./install.sh"


def test_recheck_resumes_without_rebuilding(tmp_path):
    fx, job_id = _blocked_by_host_step(tmp_path)          # job laissé en blocked_host_step
    jrn.set_state(fx.journal_root, job_id, "blocked_host_step",
                  request={**jrn.read_job(fx.journal_root, job_id)["request"], "recheck": True})
    runner = helpers.HybridRunner()
    tx = _tx(fx, runner, host_check=lambda *a, **k: [], job_id=job_id)
    txmod.execute(tx)
    assert tx.job["state"] == "awaiting_approval"          # ni approuvé ni en auto-approbation
    assert not [c for c, _ in runner.calls if "build" in c]


def test_recheck_still_blocked_keeps_the_updated_list(tmp_path):
    fx, job_id = _blocked_by_host_step(tmp_path)
    jrn.set_state(fx.journal_root, job_id, "blocked_host_step",
                  request={**jrn.read_job(fx.journal_root, job_id)["request"], "recheck": True})
    other = [{"id": "compose:docker-compose", "detail": "compose trop ancien"}]
    runner = helpers.HybridRunner()
    tx = _tx(fx, runner, host_check=lambda *a, **k: other, job_id=job_id)
    txmod.execute(tx)
    assert tx.job["state"] == "blocked_host_step"
    assert tx.job["plan"]["host_steps"] == other           # liste à jour


def test_recovery_after_switch_started_rolls_back(tmp_path):
    job = {"state": "running", "switch_started": True}
    events = [{"type": "switch_started"}, {"type": "step_started"}]
    assert txmod.decide_recovery(job, events) == "rollback"


def test_recovery_before_switch_marks_interrupted(tmp_path):
    assert txmod.decide_recovery({"state": "preparing", "switch_started": False}, []) == "interrupted"


def test_decide_recovery_ignores_non_active_states(tmp_path):
    assert txmod.decide_recovery({"state": "succeeded"}, []) is None
    assert txmod.decide_recovery({"state": "failed"}, []) is None
    assert txmod.decide_recovery({"state": "rolled_back"}, []) is None
    assert txmod.decide_recovery({"state": "awaiting_approval"}, []) is None
    assert txmod.decide_recovery({"state": "blocked_host_step"}, []) is None
    assert txmod.decide_recovery({"state": "rolling_back"}, []) == "rollback"


def test_resume_reruns_prepare_after_interruption(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner()
    tx = _tx(fx, runner)
    txmod.prepare(tx)                                     # premier plan
    old_sha = tx.job["plan"]["target_sha"]
    job_id = tx.job["id"]
    # coupure avant la bascule → interrupted ; la cible bouge ; reprise demandée
    jrn.set_state(fx.journal_root, job_id, "interrupted",
                  request={"resume": True})
    new_sha = helpers.publish_release(fx, "3.102.0")
    tx.job.clear()
    tx.job.update(jrn.read_job(fx.journal_root, job_id))
    assert txmod.execute(tx) == 1
    assert tx.job["state"] == "awaiting_approval"          # nouveau plan, nouvelle approbation
    assert tx.job["plan"]["target_sha"] == new_sha != old_sha
    assert tx.job["plan"]["to_version"] == "3.102.0"


def test_rolling_back_job_resumes_its_rollback(tmp_path):
    fx, runner, tx = _ready_to_approve(tmp_path, version="3.101.0")
    job_id = tx.job["id"]
    txmod.approve(tx, {})
    txmod.create_restore_point(tx)
    # coupure pendant le retour arrière : la cause est mémorisée au verdict
    jrn.set_state(fx.journal_root, job_id, "rolling_back",
                  verdict={"reason": "post_switch", "detail": "coupure pendant la bascule",
                           "from_version": "3.100.0", "to_version": "3.101.0",
                           "remedy": None})
    tx.job.clear()
    tx.job.update(jrn.read_job(fx.journal_root, job_id))
    tx.probe = _healthy("3.100.0")                         # l'ancienne version revient saine
    assert txmod.execute(tx) == 3
    assert tx.job["state"] == "rolled_back"
    assert "coupure pendant la bascule" in tx.job["verdict"]["detail"]


# ── Images en service marquées AVANT le build (recette VM du 08/12) ───────────
# Un build prend son nom (``:latest``) à l'image qui le portait : après lui,
# plus rien ne désigne l'ancienne — sur le magasin containerd d'une
# installation fraîche (Docker 29), elle a même disparu du démon alors qu'un
# conteneur la lance encore. L'étiquette de retour arrière est donc posée
# AVANT le build, sur l'image que le conteneur lance RÉELLEMENT ; avant cette
# correction, « l'image de retour arrière » du Hub était l'image NEUVE.

_API_ID = "sha256:" + "a" * 64
_FRONT_ID = "sha256:" + "b" * 64
_HUB_RUNNING = (f'[{{"ID":"{_API_ID}","ContainerName":"hub-api",'
                f'"Repository":"","Tag":""}},'
                f'{{"ID":"{_FRONT_ID}","ContainerName":"hub-frontend",'
                f'"Repository":"","Tag":""}}]')


def _docker_cmds(runner):
    return [c for c, _kw in runner.calls if c[0] == "docker"]


def test_hub_prepare_tags_running_images_before_the_build(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner(stdout={"docker": _HUB_RUNNING})
    tx = _tx(fx, runner)
    assert txmod.prepare(tx) is not None, tx.job.get("verdict")
    docker = _docker_cmds(runner)
    build = next(i for i, c in enumerate(docker) if "build" in c)
    assert [c for c in docker[:build] if c[1] == "tag"] == [
        ["docker", "tag", _API_ID, "hub_base-hub-api:rollback-3.100.0"],
        ["docker", "tag", _FRONT_ID, "hub_base-hub-frontend:rollback-3.100.0"]]
    assert not [c for c in docker[build:] if c[1] == "tag"]      # jamais après le build
    assert tx.job["plan"]["rollback_images"] == [
        ["hub-api", "rollback-3.100.0"], ["hub-frontend", "rollback-3.100.0"]]


def test_hub_restore_point_never_tags_the_new_build(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner(stdout={"docker": _HUB_RUNNING})
    tx = _tx(fx, runner, request={"approved": True}, probe=_healthy("3.101.0"),
             budgets=proc.Budgets(health=0.5), sleep=_instant)
    assert txmod.prepare(tx) is not None
    runner.calls.clear()
    manifest = txmod.create_restore_point(tx)
    docker = _docker_cmds(runner)
    assert not [c for c in docker if c[1] == "tag"]           # le build est déjà passé
    assert [c[-1] for c in docker if c[1:3] == ["image", "inspect"]] == [
        "hub_base-hub-api:rollback-3.100.0", "hub_base-hub-frontend:rollback-3.100.0"]
    assert manifest["images"] == [
        ["hub-api", "rollback-3.100.0"], ["hub-frontend", "rollback-3.100.0"]]


def test_hub_dry_run_leaves_the_live_tags_untouched(tmp_path):
    """Le dry-run ne s'applique pas : après son build, ``:latest`` rendu à
    l'image en service et l'étiquette de retour arrière du job retirée — le
    démon retrouve son état d'avant, l'image construite cesse d'être désignée
    par le nom qu'attend le ``up -d`` vivant."""
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner(stdout={"docker": _HUB_RUNNING})
    tx = dataclasses.replace(_tx(fx, runner), dry_run=True)
    assert txmod.prepare(tx) is not None, tx.job.get("verdict")
    docker = _docker_cmds(runner)
    build = next(i for i, c in enumerate(docker) if "build" in c)
    for service in ("hub-api", "hub-frontend"):
        back = docker.index(["docker", "tag", f"hub_base-{service}:rollback-3.100.0",
                             f"hub_base-{service}:latest"])
        drop = docker.index(["docker", "rmi", f"hub_base-{service}:rollback-3.100.0"])
        assert build < back < drop
    assert tx.job["state"] == "succeeded" and tx.job["verdict"]["reason"] == "dry_run"


def test_hub_failure_before_switch_restores_the_live_tags(tmp_path):
    """Échec avant la bascule (dump impossible) : rien n'est appliqué —
    ``:latest`` rendu à l'image en service, étiquette du job retirée."""
    fx, runner, tx = _ready_to_approve(tmp_path)
    runner.calls.clear()
    runner.script["docker"] = lambda cmd, kw: (
        proc.CmdResult(returncode=1) if "pg_dump" in cmd else proc.CmdResult(returncode=0))
    assert txmod.execute(tx) == 1
    docker = _docker_cmds(runner)
    for service in ("hub-api", "hub-frontend"):
        assert ["docker", "tag", f"hub_base-{service}:rollback-3.100.0",
                f"hub_base-{service}:latest"] in docker
        assert ["docker", "rmi", f"hub_base-{service}:rollback-3.100.0"] in docker
    assert tx.job["state"] == "failed" and not (tx.job_dir / "restore").exists()


def test_hub_rollback_replay_feeds_the_dump_to_psql(tmp_path):
    """Le dump est rejoué par ``docker exec -i … psql`` : sans ``-i``,
    ``docker exec`` ne transmet pas l'entrée standard, ``psql`` ne lit rien
    et rend 0 — le moteur aurait annoncé un retour arrière réussi sur une
    base VIDE, après ``DROP``/``CREATE`` (constaté sur la VM de recette du
    08/12, jamais vu des tests unitaires : le docker factice n'exécute rien).
    La garde est dans l'exécuteur factice lui-même : tout ``docker exec``
    alimenté par ``stdin_path`` sans ``-i`` fait échouer le test."""
    fx, runner, tx = _ready_to_approve(tmp_path)
    tx.probe = _unhealthy_new_only(fx)   # la nouvelle jamais saine, l'ancienne saine à son retour
    assert txmod.execute(tx) == 3
    replays = [c for c, kw in runner.calls
               if c[0] == "docker" and "ON_ERROR_STOP=1" in c]
    assert replays == [["docker", "exec", "-i", "hub-db", "psql",
                        "-U", "hubadmin", "-d", "hub_auth", "-v", "ON_ERROR_STOP=1"]]


def _docker_unknown_image(runner, reference: str, stdout: str) -> None:
    """Le démon ne connaît plus l'image ``reference`` (« No such image » sur
    ``docker image inspect``) ; les autres commandes docker gardent la sortie
    ``stdout``."""
    def docker(cmd, kw):
        if cmd[1:3] == ["image", "inspect"] and cmd[3] == reference:
            return proc.CmdResult(returncode=1)
        return proc.CmdResult(returncode=0, timed_out=False, duration=0.0, stdout=stdout)
    runner.script["docker"] = docker


def test_hub_prepare_refuses_when_a_running_image_is_unknown_to_the_daemon(tmp_path):
    """Un conteneur lance une image que le démon ne connaît plus : son
    étiquette ``:latest`` a été reprise par un build POSTÉRIEUR à son
    démarrage — sur le magasin containerd d'une installation cliente, un
    build même entièrement en cache change l'identité de l'image (recette VM
    du 08/12 : le Hub y a été laissé ainsi par le plan à sec du moteur
    0.29.0). Le moteur ne peut pas promettre un retour arrière sur une image
    qu'il ne sait pas désigner : refus AVANT le build et avant toute
    étiquette, avec le service, la cause et la réparation ; rien ne bouge."""
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner()
    _docker_unknown_image(runner, _API_ID, _HUB_RUNNING)
    tx = _tx(fx, runner)
    assert txmod.prepare(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "restore_point"
    detail, remedy = tx.job["verdict"]["detail"], tx.job["verdict"]["remedy"]
    assert "« hub-api »" in detail and "« hub-frontend »" not in detail   # le service fautif, lui seul
    assert "le démon ne connaît plus" in detail and "sha256:aaaa" in detail
    # le remède FORCE la recréation du seul service fautif : sans --force-recreate,
    # « up -d » ne recrée rien quand :latest contient le même manifeste que le
    # conteneur (build en cache) — recette VM du 08/12 : remède rendu 0, état inchangé
    assert remedy.endswith(f"cd {fx.hub_dir} && docker compose -p hub_base up -d "
                           "--force-recreate hub-api")
    docker = _docker_cmds(runner)
    assert not [c for c in docker if c[1] == "tag"]           # aucune étiquette posée
    assert not [c for c in docker if "build" in c]            # aucun build
    assert not tx.work_dir.exists()
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.100.0"


def test_hub_prepare_without_running_containers_names_the_missing_image(tmp_path):
    """Hub arrêté (aucune image en service) et image conventionnelle abscente
    du démon : même refus propre — l'image introuvable est nommée, avec la
    commande qui construit et démarre le projet."""
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner()
    _docker_unknown_image(runner, "hub_base-hub-api:latest", "[]")
    tx = _tx(fx, runner)
    assert txmod.prepare(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "restore_point"
    detail, remedy = tx.job["verdict"]["detail"], tx.job["verdict"]["remedy"]
    assert "hub_base-hub-api:latest" in detail and "hub_base-hub-frontend:latest" not in detail
    assert remedy.endswith(f"cd {fx.hub_dir} && docker compose -p hub_base up -d --build hub-api")
    assert not [c for c in _docker_cmds(runner) if c[1] == "tag" or "build" in c]


def test_dry_run_blocked_by_a_host_step_never_applies_after_recheck(tmp_path):
    """Un plan à sec ne s'applique JAMAIS. Bloqué par une étape hôte, il sort
    de la préparation AVANT la sortie « dry_run » ; après « recontrôler »
    (détection vide) il arrivait en ``awaiting_approval`` avec ``auto_approve``
    — posé pour un plan à sec — et BASCULAIT POUR DE VRAI (livraisons 1 et 2 ;
    trouvé en relisant les sorties de la préparation). Il se termine ici comme
    à la préparation : verdict ``dry_run``, rien de vivant ne bouge, et le
    démon retrouve son état d'avant (``:latest`` rendu à l'image en service)."""
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    step = [{"id": "unit:hubctl-update.service", "detail": "gabarit modifié"}]
    runner = helpers.HybridRunner()
    tx = dataclasses.replace(
        _tx(fx, runner, host_check=lambda *a, **k: step,
            request={"dry_run": True, "auto_approve": True}), dry_run=True)
    assert txmod.execute(tx) == 1 and tx.job["state"] == "blocked_host_step"
    job_id = tx.job["id"]
    jrn.set_state(fx.journal_root, job_id, "blocked_host_step",
                  request={**tx.job["request"], "recheck": True})
    runner = helpers.HybridRunner()
    tx = dataclasses.replace(          # la sonde dirait « saine » : le piège est tendu
        _tx(fx, runner, host_check=lambda *a, **k: [], job_id=job_id,
            probe=_healthy("3.101.0"), budgets=proc.Budgets(health=0.5),
            sleep=_instant), dry_run=True)
    assert txmod.execute(tx) == 0
    job = jrn.read_job(fx.journal_root, job_id)
    assert job["state"] == "succeeded" and job["verdict"]["reason"] == "dry_run"
    docker = _docker_cmds(runner)
    assert not [c for c in docker if c[1] == "exec"]                    # aucun dump
    assert not [c for c in docker if c[:2] == ["docker", "compose"]]    # ni stop, ni up
    assert helpers.meta_head(fx) != job["plan"]["target_sha"]           # le méta vivant n'a pas bougé
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.100.0"
    assert docker == [                                                   # le démon comme avant
        ["docker", "tag", "hub_base-hub-api:rollback-3.100.0", "hub_base-hub-api:latest"],
        ["docker", "rmi", "hub_base-hub-api:rollback-3.100.0"],
        ["docker", "tag", "hub_base-hub-frontend:rollback-3.100.0", "hub_base-hub-frontend:latest"],
        ["docker", "rmi", "hub_base-hub-frontend:rollback-3.100.0"]]
    assert not tx.work_dir.exists()


def test_hub_prepare_unexpected_exception_after_the_tags_leaves_the_daemon_as_before(tmp_path):
    """Une exception NON ``TxError`` après la pose des étiquettes (ici un
    disque plein au build) : elle remonte — le moteur la convertit en
    ``failed`` — mais les étiquettes de la préparation sont défaites et
    ``:latest`` rendu à l'image en service. Sans cela, un job en échec
    laissait ``:latest`` sur un build non approuvé, indéfiniment."""
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner(stdout={"docker": _HUB_RUNNING})

    def explode(cmd, kw):
        if cmd[:2] == ["docker", "compose"] and "build" in cmd:
            raise OSError(28, "No space left on device")

    runner.before_call = explode
    tx = _tx(fx, runner)
    with pytest.raises(OSError):
        txmod.prepare(tx)
    docker = _docker_cmds(runner)
    assert [c for c in docker if c[1] == "tag"][:2] == [        # posées sur l'image en service
        ["docker", "tag", _API_ID, "hub_base-hub-api:rollback-3.100.0"],
        ["docker", "tag", _FRONT_ID, "hub_base-hub-frontend:rollback-3.100.0"]]
    assert [c for c in docker if c[1] == "tag"][2:] == [        # puis défaites
        ["docker", "tag", "hub_base-hub-api:rollback-3.100.0", "hub_base-hub-api:latest"],
        ["docker", "tag", "hub_base-hub-frontend:rollback-3.100.0", "hub_base-hub-frontend:latest"]]
    assert [c for c in docker if c[1] == "rmi"] == [
        ["docker", "rmi", "hub_base-hub-api:rollback-3.100.0"],
        ["docker", "rmi", "hub_base-hub-frontend:rollback-3.100.0"]]
    assert not tx.work_dir.exists()


def test_hub_failure_at_restore_point_undoes_the_prepare_tags(tmp_path):
    """Job approuvé dont le point de restauration échoue AVANT la bascule
    (dump impossible) : ``failed``, rien de vivant n'a bougé — et le démon
    retrouve son état d'avant le job : ``:latest`` rendu à l'image en service,
    étiquettes de retour arrière retirées."""
    fx, runner, tx = _ready_to_approve(tmp_path)
    base = runner.script.get("docker")
    def docker(cmd, kw):
        if "pg_dump" in cmd:
            return proc.CmdResult(returncode=1)
        return base(cmd, kw) if base is not None else proc.CmdResult(returncode=0)
    runner.script["docker"] = docker
    assert txmod.execute(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "dump"
    assert not [c for c, _ in runner.calls if c[:2] == ["docker", "compose"]]
    assert [c for c, _ in runner.calls if c[1] == "tag"] == [
        ["docker", "tag", "hub_base-hub-api:rollback-3.100.0", "hub_base-hub-api:latest"],
        ["docker", "tag", "hub_base-hub-frontend:rollback-3.100.0", "hub_base-hub-frontend:latest"]]
    assert [c for c, _ in runner.calls if c[1] == "rmi"] == [
        ["docker", "rmi", "hub_base-hub-api:rollback-3.100.0"],
        ["docker", "rmi", "hub_base-hub-frontend:rollback-3.100.0"]]



def _fake_clock(txmod, monkeypatch, tx):
    """Horloge fictive pour l'attente de postgres : ``tx.sleep`` avance le
    temps sans attendre. La porte de santé de la nouvelle version échoue
    vite (budget court) sans mêler ses veilles à celles de l'attente.
    Retourne la liste des veilles de l'ATTENTE de la base."""
    clock = types.SimpleNamespace(now=0.0)
    monkeypatch.setattr(txmod, "time", types.SimpleNamespace(monotonic=lambda: clock.now))
    gate_sleeps, waits = [], []

    def sleep(seconds):
        (waits if seconds != proc._PROBE_INTERVAL else gate_sleeps).append(seconds)
        clock.now += seconds

    tx.sleep = sleep
    tx.budgets = dataclasses.replace(tx.budgets, health=0.05)
    return waits

def _postgres_starting(runner, failures):
    """Les ``failures`` premières commandes ``psql`` vers la base échouent comme
    pendant le démarrage de postgres (code 2 : connexion refusée)."""
    base = runner.script.get("docker")
    left = {"n": failures}

    def docker(cmd, kw):
        if cmd[:2] == ["docker", "exec"] and "psql" in cmd and left["n"] > 0:
            left["n"] -= 1
            return proc.CmdResult(returncode=2)
        if base is not None:
            return base(cmd, kw)
        return proc.CmdResult(returncode=0)

    runner.script["docker"] = docker
    return left


def test_hub_rollback_waits_for_postgres_to_accept_connections(tmp_path, monkeypatch):
    """Même attente que pour les apps : si hub-db vient d'être relancé (base
    tombée, relance par un admin), la première requête du retour arrière
    n'arrive pas sur une base qui démarre."""
    fx, runner, tx = _ready_to_approve(tmp_path)
    tx.probe = _unhealthy_new_only(fx)
    left = _postgres_starting(runner, 2)
    sleeps = _fake_clock(txmod, monkeypatch, tx)
    assert txmod.execute(tx) == 3
    assert tx.job["state"] == "rolled_back" and left["n"] == 0
    probes = [c for c, _ in runner.calls if "SELECT 1" in c]
    assert len(probes) == 3 and all(c[:3] == ["docker", "exec", "hub-db"] for c in probes)
    assert len(sleeps) == 2


def test_hub_rollback_fails_clearly_when_postgres_never_answers(tmp_path, monkeypatch):
    fx, runner, tx = _ready_to_approve(tmp_path)
    tx.probe = _unhealthy_new_only(fx)
    _postgres_starting(runner, 10 ** 6)
    monkeypatch.setattr(txmod, "_PG_READY_TIMEOUT", 4.0)
    _fake_clock(txmod, monkeypatch, tx)
    assert txmod.execute(tx) == 1
    assert tx.job["state"] == "rollback_failed"
    assert "n'accepte pas de connexions" in tx.job["verdict"]["detail"]
    assert (tx.job_dir / "restore").exists()


def _noted_job(tmp_path):
    """(fixture, job-id) d'un job Hub en attente dont la préparation a
    réellement posé (et noté) ses étiquettes de retour arrière."""
    fx = helpers.make_hub_parc(tmp_path)
    helpers.publish_release(fx, "3.101.0")
    runner = helpers.HybridRunner(stdout={"docker": _HUB_RUNNING})
    tx = _tx(fx, runner)
    assert txmod.prepare(tx) is not None and tx.job["state"] == "awaiting_approval"
    return fx, tx.job["id"]


def test_prepare_notes_its_rollback_tags_on_the_job(tmp_path):
    """Les étiquettes posées sont notées sur le job dès leur pose — sans
    événement ni changement d'horloge : un job annulé, expiré ou interrompu
    avant l'écriture du plan doit pouvoir les défaire."""
    fx, job_id = _noted_job(tmp_path)
    job = jrn.read_job(fx.journal_root, job_id)
    assert job["rollback_tags"] == {"project": "hub_base", "images": [
        ["hub-api", "rollback-3.100.0"], ["hub-frontend", "rollback-3.100.0"]]}
    events = jrn.read_events(fx.journal_root, job_id)
    assert [e["step"] for e in events if e["type"] == "state_changed"] == [
        "prechecks", "fetch", "workspace", "env", "build", "images", "host_steps",
        "host_steps"]                                  # la note n'ajoute AUCUN événement


def test_undo_rollback_tags_rends_latest_to_the_running_image(tmp_path):
    """Job en attente jamais appliqué : ``:latest`` rendu à l'image en service,
    étiquette de retour arrière retirée — dans cet ordre, pour chaque service."""
    fx, job_id = _noted_job(tmp_path)
    calls = []

    def run(cmd, **kw):
        calls.append((list(cmd), kw))
        return proc.CmdResult(returncode=0)

    undone = txmod.undo_rollback_tags(fx.journal_root, job_id, run=run,
                                      secrets=("glpat-fake",))
    assert undone == [["hub-api", "rollback-3.100.0"],
                      ["hub-frontend", "rollback-3.100.0"]]
    assert [cmd for cmd, _kw in calls] == [
        ["docker", "tag", "hub_base-hub-api:rollback-3.100.0", "hub_base-hub-api:latest"],
        ["docker", "rmi", "hub_base-hub-api:rollback-3.100.0"],
        ["docker", "tag", "hub_base-hub-frontend:rollback-3.100.0", "hub_base-hub-frontend:latest"],
        ["docker", "rmi", "hub_base-hub-frontend:rollback-3.100.0"]]
    assert all(kw["secrets"] == ("glpat-fake",) for _cmd, kw in calls)   # jamais de PAT dans un journal


def test_undo_rollback_tags_never_touches_a_job_that_reached_its_restore_point(tmp_path):
    """Le vivant a pu être modifié : rendre ``:latest`` à l'ancienne image
    pendant que la nouvelle tourne serait une fausse manœuvre. Au retour
    arrière seul d'en décider."""
    fx, job_id = _noted_job(tmp_path)
    jrn.set_state(fx.journal_root, job_id, "running", switch_started=True)
    calls = []
    assert txmod.undo_rollback_tags(fx.journal_root, job_id,
                                    run=lambda cmd, **kw: calls.append(cmd)) == []
    assert calls == []


def test_undo_rollback_tags_without_tags_is_a_no_op(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    job = helpers.new_hub_job(fx)
    calls = []
    assert txmod.undo_rollback_tags(fx.journal_root, job["id"],
                                    run=lambda cmd, **kw: calls.append(cmd)) == []
    assert calls == []

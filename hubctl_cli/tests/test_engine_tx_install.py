# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_tx — installation d'une app par le moteur (tâche 9 de la
livraison 2 du plan « refonte du système de mise à jour », spéc §12).

Un job ``kind=app`` en ``mode="install"`` installe une app qui n'existe pas
encore sur le parc : l'identité est CONSTRUITE par la CLI à la soumission
(``{folder, compose_project, remote_url, app_slug, path}``), rien n'existe en
vivant — ``validate_identity`` ne s'applique pas. Contrats testés :

- ``engine_env.render_app_env`` : le ``.env`` naît du ``.env.example`` cloné,
  des valeurs décisionnelles de la requête, de secrets générés PAR NOM
  (``POSTGRES_PASSWORD``, ``SECRETS_ENCRYPTION_KEY`` : aucun compose ne les
  déclare en ``${VAR:-défaut}``) et des secrets « placeholder » du compose ;
  port HTTPS = port HTTP + 1, ``HTTPS_ENABLED=true`` par défaut ;
- ``prepare_app_install`` : rien de vivant n'est touché — clone réel (pas un
  worktree) sous ``work/<job>/APPS/<slug>/``, structure du gabarit validée,
  socle au pin (celui de l'exemple, sinon celui du parc), ``.env`` généré une
  fois (0600), images du socle garanties, build, images, étapes hôte, plan
  ``mode="install"`` (``from_version`` vide) ;
- ``switch_install`` : refus AVANT la borne si le dossier est apparu entre
  temps, borne ``switch_started``, déplacement du clone vers ``APPS/<slug>/``,
  ``docker compose -p <projet> up -d`` — jamais ``make``, jamais ``sync-env`` ;
- échec après la borne : il n'y a pas d'état antérieur — ``_install_undo``
  (``docker compose down`` SANS ``-v``, dossier créé retiré, ``failed`` raison
  ``install``), jamais ``rollback_app``, jamais ``rolled_back`` ;
- post-verdict (livraison 3, tâche 1) : la porte de santé passée, le job
  FINALISE avant le verdict ``installed`` — relance de l'``api`` puis du
  ``frontend`` pour que cert_sync écrive le certificat de la CA du Hub,
  constat du certificat, synchronisation du coffre — étape
  ``install_finalize``, résultat dans ``verdict["finalize"]`` (``cert``,
  ``coffre``) et avertissements dans ``verdict["warnings"]``. Un échec de
  cette finalisation n'annule JAMAIS l'installation (l'app tourne).

Les helpers de ``test_engine_tx_app`` (``_app_docker``, ``_healthy``,
``_unhealthy``, ``_instant``, ``_docker_failing``, ``_no_worktree_left``) sont
importés : mêmes faux, mêmes conventions (règle 9 : aucun docker réel). Le
coffre du poste est éloigné par la garde de ``conftest.py`` : les tests qui
ont besoin d'un coffre en créent un réel sous ``tmp_path``.
"""
import dataclasses
import errno
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from hubctl_cli import engine_env as env
from hubctl_cli import engine_identity as ident
from hubctl_cli import engine_journal as jrn
from hubctl_cli import engine_proc as proc
from hubctl_cli import engine_tx as txmod
from hubctl_cli import hub_state
from hubctl_cli import vault_manager as vm
from hubctl_cli.coffre import Vault
from hubctl_cli import park_checks as park
from hubctl_cli.tests import engine_helpers as helpers
from hubctl_cli.tests.test_engine_tx_app import (_PowerLoss, _app_docker, _app_mark,
                                                 _app_marks, _crash_on,
                                                 _docker_failing, _docker_failing_all,
                                                 _healthy, _instant,
                                                 _no_worktree_left, _set_pat,
                                                 _unhealthy)
from hubctl_cli.tests.test_install_finalize import _Pki, _coffre

# Valeurs décisionnelles d'une soumission d'installation (ce que la CLI met
# dans ``request.values`` : ports alloués par le Hub, slug, hôte du Hub).
INSTALL_VALUES = {"APP_SLUG": "monapp", "API_PORT": "9101", "FRONTEND_PORT": "4201"}


# ── Helpers ──────────────────────────────────────────────────────────────────


def _git(*args: str, cwd) -> str:
    """Sortie dépouillée d'une commande git de test (échec = exception)."""
    result = subprocess.run(["git", *args], cwd=cwd, check=True,
                            capture_output=True, text=True)
    return result.stdout.strip()


def _remove_live_app(fx) -> None:
    """Retire ``APPS/<dossier>`` du vivant (installation : le dossier de l'app
    n'existe pas encore)."""
    shutil.rmtree(fx.app_dir)


def _install_tx(fx, runner, *, values=None, identity=None, job_id=None,
                probe=None) -> txmod.AppTx:
    """AppTx de test pour un job ``app`` en mode installation (job existant ou
    neuf : mode ``install``, identité de la fixture, valeurs fournies)."""
    if job_id is not None:
        job = jrn.read_job(fx.journal_root, job_id)
    else:
        identity = identity or helpers.identity_request_of(fx)
        job = jrn.create_job(fx.journal_root, kind="app",
                             subject=identity["app_slug"],
                             request={"mode": "install", "identity": identity,
                                      "values": dict(values or {})})
    return txmod.AppTx(
        parc_root=fx.parc, state_root=fx.state_root, job=job, run=runner,
        probe=probe if probe is not None else _unhealthy,
        host_check=lambda *a, **k: [], budgets=proc.Budgets())


def _install_ready_to_approve(tmp_path, fx, *, version="4.11.0", docker=None,
                              values=None, **release):
    """(exécuteur, transaction) prêts pour l'approbation d'une INSTALLATION :
    release publiée par l'appelant — ou publiée ici avec ``release`` quand la
    source n'a pas bougé —, ``prepare_app_install`` déjà joué, job
    ``awaiting_approval`` et approuvé. La sonde répond saine avec la version
    visée, son budget est court et la veille instantanée. Sans ``values``,
    celles d'une soumission de la CLI (``INSTALL_VALUES``). Les commandes de la
    préparation sont purgées : les tests ne jugent que la suite."""
    identity = helpers.identity_request_of(fx)
    # la source n'a pas bougé depuis la fixture : VERSION y est encore celle
    # de départ (un dépôt nu n'a pas de « rien à publier » qui se voit)
    published = subprocess.run(["git", "show", "main:VERSION"], cwd=fx.remote_app,
                               check=True, capture_output=True, text=True).stdout
    if published.strip() == helpers._APP_VERSION.strip():
        helpers.publish_app_release(fx, version, **release)   # pas de release publiée
    job = jrn.create_job(fx.journal_root, kind="app", subject=identity["app_slug"],
                         request={"mode": "install", "identity": identity,
                                  "values": dict(INSTALL_VALUES if values is None
                                                 else values),
                                  "approved": True})
    runner = helpers.HybridRunner(script={"docker": docker or _app_docker()})
    tx = dataclasses.replace(
        _install_tx(fx, runner, job_id=job["id"]), probe=_healthy(version),
        budgets=proc.Budgets(health=0.2), sleep=_instant)
    plan = txmod.prepare_app_install(tx)
    assert plan is not None, tx.job.get("verdict")
    assert tx.job["state"] == "awaiting_approval"
    runner.calls.clear()
    return runner, tx


def _compose_calls(runner) -> list[tuple[list[str], dict]]:
    """Commandes ``docker compose`` enregistrées."""
    return [(c, kw) for c, kw in runner.calls if c[:2] == ["docker", "compose"]]


def _approve(fx, tx, **request_fields) -> None:
    """Approuve le job SUR DISQUE (champs de requête fusionnés dans l'état
    courant) et recharge la transaction — comme le ferait la CLI."""
    job_id = tx.job["id"]
    jrn.set_state(fx.journal_root, job_id, tx.job["state"],
                  request={**tx.job["request"], **request_fields})
    tx.job.clear()
    tx.job.update(jrn.read_job(fx.journal_root, job_id))


# ── Le .env d'une installation naît du .env.example (tâche 9) ────────────────


def test_install_env_generates_and_keeps_values(tmp_path):
    text = env.render_app_env(
        "APP_SLUG=\nAPI_PORT=\nFRONTEND_PORT=\nPOSTGRES_PASSWORD=change\nSECRETS_ENCRYPTION_KEY=\n",
        {"APP_SLUG": "monapp", "API_PORT": "9101", "FRONTEND_PORT": "4201"},
        "x:\n  - ${POSTGRES_PASSWORD:-change}\n")
    parsed = env.parse_env(text)
    assert parsed["APP_SLUG"] == "monapp" and parsed["FRONTEND_HTTPS_PORT"] == "4202"
    assert parsed["POSTGRES_PASSWORD"] not in ("", "change") and len(parsed["SECRETS_ENCRYPTION_KEY"]) == 44


# ── Installation complète : le clone devient l'app vivante ───────────────────


def test_install_happy_path_moves_clone_and_starts(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    _remove_live_app(fx)                                    # installation : le dossier n'existe pas
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    assert txmod.execute_app(tx) == 0
    assert (fx.parc / "APPS" / "monapp" / "VERSION").read_text().strip() == "4.11.0"
    assert any(c[:2] == ["docker", "compose"] and "up" in c for c, _ in runner.calls)
    assert not tx.work_dir.exists()


def test_install_health_failure_removes_created_app(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "install"
    assert not (fx.parc / "APPS" / "monapp").exists()


def test_install_undo_captures_the_app_logs_before_down(tmp_path):
    """Même règle qu'au retour arrière : le journal de l'app en échec est
    capturé AVANT ``down`` — les conteneurs retirés emportent leur journal —
    et le remède du verdict le cite."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy
    assert txmod.execute_app(tx) == 1
    up = next(i for i, (c, _kw) in enumerate(runner.calls)
              if c[:2] == ["docker", "compose"] and "up" in c)
    first_cmd, first_kw = runner.calls[up + 1]
    assert first_cmd[:2] == ["docker", "compose"] and "logs" in first_cmd
    assert first_kw["log_path"].name == "app_failed.log"
    assert "down" in " ".join(runner.calls[up + 2][0])
    assert "app_failed.log" in (tx.job["verdict"]["remedy"] or "")


def _forbid_rollback_app(monkeypatch) -> list:
    """Interdit à ``rollback_app`` d'être appelée (un job d'installation n'a
    aucun état antérieur) ; retourne la liste des appels tentés."""
    calls = []

    def never(tx, *, cause):
        calls.append(cause)
        raise AssertionError(f"rollback_app appelée pour une installation : {cause}")

    monkeypatch.setattr(txmod, "rollback_app", never)
    return calls


# ── Préparation : rien de vivant n'est touché ────────────────────────────────


@pytest.mark.parametrize("occupant", ["app-installée", "reste", "fichier"])
def test_install_existing_folder_blocks_before_mutation(tmp_path, occupant):
    """``APPS/<slug>`` existe déjà — l'app est installée, il reste une
    installation précédente, ou un simple fichier porte ce nom : refus
    ``identity`` à l'étape identité, AVANT tout clone, tout docker, toute
    garde disque ; rien de vivant ne bouge, aucun espace de travail."""
    fx = helpers.make_app_parc(tmp_path)
    identity = helpers.identity_request_of(fx)           # lu avant de poser l'occupant
    head, live_env = helpers.app_head(fx), (fx.app_dir / ".env").read_bytes()
    if occupant == "reste":
        _remove_live_app(fx)
        fx.app_dir.mkdir(parents=True)
        (fx.app_dir / "reste.txt").write_text("à garder\n", encoding="utf-8")
    elif occupant == "fichier":
        _remove_live_app(fx)
        fx.app_dir.parent.mkdir(parents=True, exist_ok=True)
        fx.app_dir.write_text("un fichier, pas un dossier\n", encoding="utf-8")
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, identity=identity)
    assert txmod.prepare_app_install(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "identity"
    assert "le dossier APPS/monapp existe déjà" in tx.job["verdict"]["detail"]
    remedy = tx.job["verdict"]["remedy"] or ""
    assert "hubctl update app monapp" in remedy        # la suite logique d'une app installée
    assert tx.job["step"] == "identity" and tx.job["plan"] is None
    assert runner.calls == []                          # rien lancé : ni clone, ni docker
    assert not tx.work_dir.exists()
    # l'occupant est intact
    if occupant == "app-installée":
        assert helpers.app_head(fx) == head
        assert (fx.app_dir / ".env").read_bytes() == live_env
    elif occupant == "reste":
        assert (fx.app_dir / "reste.txt").read_text() == "à garder\n"
    else:
        assert fx.app_dir.read_text() == "un fichier, pas un dossier\n"


def test_install_generated_secrets_never_in_journal(tmp_path):
    """Les secrets générés à la préparation vivent dans le ``.env`` du work
    space — jamais dans ``job.json``, ``plan.json`` ou ``events.jsonl`` (le
    plan n'en porte que les NOMS) ; le ``.env`` vivant est celui-là même,
    généré une seule fois."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    generated = env.parse_env(
        (tx.work_dir / "APPS" / "monapp" / ".env").read_text(encoding="utf-8"))
    secrets = [generated["POSTGRES_PASSWORD"], generated["SECRETS_ENCRYPTION_KEY"]]
    assert all(len(value) >= 32 for value in secrets)

    def assert_journal_clean():
        paths = [path for path in sorted(tx.job_dir.rglob("*")) if path.is_file()]
        assert (tx.job_dir / "job.json") in paths
        assert (tx.job_dir / "events.jsonl") in paths
        for path in paths:
            text = path.read_text(encoding="utf-8", errors="replace")
            for secret in secrets:
                assert secret not in text, path

    assert_journal_clean()
    plan = json.loads((tx.job_dir / "plan.json").read_text(encoding="utf-8"))
    assert {"POSTGRES_PASSWORD", "SECRETS_ENCRYPTION_KEY"} <= set(plan["env"]["added"])
    assert txmod.execute_app(tx) == 0
    live = env.parse_env((fx.parc / "APPS" / "monapp" / ".env").read_text(encoding="utf-8"))
    assert live["POSTGRES_PASSWORD"] == generated["POSTGRES_PASSWORD"]
    assert live["SECRETS_ENCRYPTION_KEY"] == generated["SECRETS_ENCRYPTION_KEY"]
    assert_journal_clean()


def test_install_prepare_clones_into_workspace_and_builds(tmp_path):
    """La préparation d'une installation : clone RÉEL de la branche ``main``
    sous ``work/<job>/APPS/<slug>/`` (un dépôt, pas un worktree), structure
    validée, socle du work space au pin (celui du parc : l'exemple n'en a
    pas), ``.env`` né de l'exemple (valeurs de la requête, secrets générés,
    alignements de ``sync-env``), images du socle garanties puis build sous
    le projet compose de l'identité — tout dans le work space ; plan
    ``mode="install"`` aux seize clés du contrat ; rien en vivant."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    target = helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, values=INSTALL_VALUES)
    plan = txmod.prepare_app_install(tx)
    assert (plan["kind"], plan["subject"], plan["mode"]) == ("app", "monapp", "install")
    assert plan["from_version"] is None and plan["to_version"] == "4.11.0"
    assert plan["target_sha"] == target and plan["source_url"] == str(fx.remote_app)
    assert plan["identity"] == helpers.identity_request_of(fx)
    assert plan["project"] == "monapp" and plan["host_steps"] == []
    assert plan["already_up_to_date"] is False
    assert plan["images_expected"] == {}                  # rien n'est en service
    assert plan["build_images"] == ["monapp-api:latest", "monapp-frontend:latest"]
    assert plan["socle"] == {"pin": "2.46.0", "resolved": True}
    assert plan["warnings"] == []
    assert set(plan) == {"kind", "subject", "mode", "identity", "from_version",
                         "to_version", "target_sha", "source_url", "env", "socle",
                         "host_steps", "already_up_to_date", "images_expected",
                         "project", "warnings", "build_images"}
    assert tx.job["state"] == "awaiting_approval"
    assert tx.job["versions"] == {"from": None, "to": "4.11.0"}
    assert json.loads((tx.job_dir / "plan.json").read_text(encoding="utf-8")) == plan
    transitions = [(e["state"], e["step"])
                   for e in jrn.read_events(fx.journal_root, tx.job["id"])
                   if e["type"] == "state_changed"]
    assert transitions == [
        ("preparing", "identity"), ("preparing", "fetch"), ("preparing", "socle"),
        ("preparing", "env"), ("preparing", "build"), ("preparing", "images"),
        ("preparing", "host_steps"), ("awaiting_approval", "host_steps")]
    # le work space : la forme du parc, un vrai dépôt pour l'app, un worktree pour le socle
    work_app = tx.work_dir / "APPS" / "monapp"
    assert sorted(p.name for p in tx.work_dir.iterdir()) == ["APPS", "HUBsocle"]
    assert (work_app / ".git").is_dir() and (work_app / "VERSION").read_text().strip() == "4.11.0"
    assert _git("rev-parse", "HEAD", cwd=work_app) == target
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=work_app) == "main"
    assert _git("remote", "get-url", "origin", cwd=work_app) == str(fx.remote_app)
    assert _git("status", "--porcelain", cwd=work_app) == ""      # le .env est ignoré
    assert (tx.work_dir / "HUBsocle" / "VERSION").read_text().strip() == "2.46.0"
    assert f"worktree {tx.work_dir / 'HUBsocle'}" in _git(
        "worktree", "list", "--porcelain", cwd=fx.socle_dir)
    # le .env : exemple + valeurs de la requête + secrets générés + alignements
    values = env.parse_env((work_app / ".env").read_text(encoding="utf-8"))
    assert (values["APP_SLUG"], values["API_PORT"], values["FRONTEND_PORT"]) == (
        "monapp", "9101", "4201")
    assert values["FRONTEND_HTTPS_PORT"] == "4202"
    assert values["HTTPS_ENABLED"] == "true"
    assert values["APP_VERSION"] == "4.11.0"             # = VERSION : cuite au build
    # l'app ne déclare pas APP_SOCLE_VERSION (ni exemple, ni compose) : rien
    # d'inventé dans le .env — le pin du plan et le socle du work space sont
    # bien ceux du parc (ruling T15 : alignement de ``make sync-env``)
    assert "APP_SOCLE_VERSION" not in values
    assert plan["socle"] == {"pin": "2.46.0", "resolved": True}
    assert len(values["POSTGRES_PASSWORD"]) == 32 and values["POSTGRES_PASSWORD"] != "change"
    assert len(values["SECRETS_ENCRYPTION_KEY"]) == 44
    assert values["NEW_KEY"] == ""                       # clé de l'exemple, valeur de l'exemple
    assert os.stat(work_app / ".env").st_mode & 0o777 == 0o600
    assert plan["env"] == {"added": list(values), "removed": [], "missing_required": []}
    # les commandes : clone explicite, images du socle puis build, dans le work space
    clone = [c for c, _kw in runner.calls if c[:2] == ["git", "clone"]]
    assert clone == [["git", "clone", "--branch", "main", str(fx.remote_app), str(work_app)]]
    compose = _compose_calls(runner)
    assert [c for c, _kw in compose] == [["docker", "compose", "-p", "monapp", "build"]]
    assert compose[0][1]["cwd"] == work_app
    assert compose[0][1]["timeout"] == proc.Budgets().build
    inspects = [c[3] for c, _kw in runner.calls if c[:3] == ["docker", "image", "inspect"]]
    assert inspects == ["poulidor/socle-api:2.46.0", "poulidor/socle-web:2.46.0",
                        "monapp-api:latest", "monapp-frontend:latest"]
    # aucun docker ne tourne ailleurs que dans le work space (les lectures
    # ``docker image inspect`` n'ont pas de dossier)
    assert not [(c, kw) for c, kw in runner.calls
                if c[0] == "docker" and kw.get("cwd")
                and str(tx.work_dir) not in str(kw["cwd"])]
    assert not [c for c, _kw in runner.calls if c[0] == "make" or "sync-env" in " ".join(c)]
    # rien en vivant
    assert not (fx.parc / "APPS" / "monapp").exists()
    assert (fx.socle_dir / "VERSION").read_text().strip() == "2.46.0"


def _publish_without(fx, name: str) -> None:
    """Publie une release de l'app SANS le fichier ``name`` (un dépôt qui ne
    suit pas le gabarit d'app)."""
    app_src = helpers._scratch(fx, "app")
    _git("rm", "-q", "--", name, cwd=app_src)
    (app_src / "VERSION").write_text("4.11.0\n", encoding="utf-8")
    _git("commit", "-q", "-m", f"release sans {name}", cwd=app_src)
    _git("push", "-q", "origin", "main", cwd=app_src)


@pytest.mark.parametrize("absent", ["Makefile", "VERSION", ".env.example",
                                    "docker-compose.yml"])
def test_install_prepare_refuses_repo_not_conforming(tmp_path, absent):
    """La source ne suit pas le gabarit d'app (un des quatre fichiers requis
    manque) : ``failed`` raison ``identity`` dès le clone — remède « dépôt non
    conforme au gabarit d'app » —, aucun worktree posé, rien de construit, le
    work space purgé ; jamais une installation à moitié viable."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    _publish_without(fx, absent)
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, values=INSTALL_VALUES)
    assert txmod.prepare_app_install(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "identity"
    assert "dépôt non conforme au gabarit d'app" in (tx.job["verdict"]["remedy"] or "")
    assert absent in tx.job["verdict"]["detail"]
    assert tx.job["step"] == "fetch" and tx.job["plan"] is None
    assert [c for c, _kw in runner.calls if c[:2] == ["git", "clone"]]     # cloné, puis contrôlé
    assert not [c for c, _kw in runner.calls if c[0] == "docker"]          # rien construit
    assert not [c for c, _kw in runner.calls if "worktree" in c]           # rien posé dans le parc
    assert not tx.work_dir.exists()
    assert not (fx.parc / "APPS" / "monapp").exists()


def test_install_prepare_source_unreachable_fails_source(tmp_path):
    """Source de l'app injoignable : ``failed`` raison ``source`` à l'étape
    fetch — le détail nomme la source en cause —, aucun docker, work space
    purgé, rien en vivant."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    dead = str(tmp_path / "source-absente.git")
    identity = {**helpers.identity_request_of(fx), "remote_url": dead}
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, values=INSTALL_VALUES, identity=identity)
    assert txmod.prepare_app_install(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "source"
    assert "source de l'app" in tx.job["verdict"]["detail"]
    assert dead in " ".join(" ".join(c) for c, _kw in runner.calls
                            if c[:2] == ["git", "clone"])
    assert not [c for c, _kw in runner.calls if c[0] == "docker"]
    assert not tx.work_dir.exists()
    assert not (fx.parc / "APPS" / "monapp").exists()


@pytest.mark.parametrize("remote_url, detail, remedy_part", [
    (None, "remote_url", "hubctl app install"),
    ("https://compte:jeton-fictif@forge.example/org/app.git", "identifiants",
     "update_source.pat"),
], ids=["absente", "identifiants-incorporés"])
def test_install_prepare_refuses_remote_missing_or_with_credentials(
        tmp_path, remote_url, detail, remedy_part):
    """Même contrôle que la mise à jour (tâche 6) : une ``remote_url`` absente
    ou portant des identifiants incorporés est refusée en raison ``identity``
    AVANT toute commande — ils partiraient dans l'``argv`` du clone ; le
    remède est celui d'une installation (on repart de la CLI)."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    clean = helpers.identity_request_of(fx)
    identity = {**clean, "remote_url": remote_url}
    job = jrn.create_job(fx.journal_root, kind="app", subject="monapp",
                         request={"mode": "install", "identity": clean,
                                  "values": dict(INSTALL_VALUES)})
    # Première ligne de défense : la garde du journal refuse une URL avec
    # identifiants. Ce test éprouve la SECONDE — le moteur — sur un job.json
    # écrit avant cette garde (job repris), réécrit avec l'écrivain du journal.
    job["request"]["identity"] = identity
    jrn.write_json_atomic(jrn.job_dir(fx.journal_root, job["id"]) / "job.json", job)
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, job_id=job["id"])
    assert txmod.prepare_app_install(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "identity"
    assert detail in tx.job["verdict"]["detail"]
    remedy = tx.job["verdict"]["remedy"] or ""
    assert remedy_part in remedy and "hubctl app install" in remedy
    assert runner.calls == []                        # rien lancé : le jeton ne part jamais
    assert not tx.work_dir.exists()
    assert not (fx.parc / "APPS" / "monapp").exists()


@pytest.mark.parametrize("identity, expected", [
    ({}, "incomplète"),                                       # aucune identité
    ({"folder": "monapp", "app_slug": "monapp"}, "incomplète"),   # projet compose absent
    ({"folder": "../ailleurs", "app_slug": "monapp", "compose_project": "monapp"},
     "n'est pas un dossier"),                                 # jamais un chemin
], ids=["absente", "incomplète", "chemin"])
def test_install_prepare_request_without_identity_fails_identity(tmp_path, identity,
                                                                  expected):
    """Un job d'installation à identité absente, incomplète ou mal formée
    (soumission hors CLI) finit en ``failed`` raison ``identity`` — jamais en
    ``KeyError`` : rien n'est lu ni lancé avant le contrôle de forme."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    job = jrn.create_job(fx.journal_root, kind="app", subject="monapp",
                         request={"mode": "install", "identity": identity,
                                  "values": dict(INSTALL_VALUES)})
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, job_id=job["id"])
    assert tx.identity == identity
    assert txmod.prepare_app_install(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "identity"
    assert expected in tx.job["verdict"]["detail"]
    assert tx.job["verdict"]["remedy"] and runner.calls == []
    assert not tx.work_dir.exists()


def test_install_prepare_refuses_values_slug_diverging_from_identity(tmp_path):
    """La requête installe le slug de son identité (dossier, projet compose) ;
    des valeurs qui en déclareraient un autre installeraient une app sous
    deux slugs — refus ``identity`` avant toute commande."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, values={**INSTALL_VALUES, "APP_SLUG": "autre-app"})
    assert txmod.prepare_app_install(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "identity"
    assert "autre-app" in tx.job["verdict"]["detail"]
    assert "monapp" in tx.job["verdict"]["detail"]
    assert tx.job["verdict"]["remedy"] and runner.calls == []
    assert not tx.work_dir.exists()


def _publish_socle_release(fx, version: str) -> str:
    """Commite une release sur ``main`` du dépôt nu du socle et retourne son
    SHA ; le checkout vivant du parc reste en arrière."""
    socle_src = helpers._scratch(fx, "socle")
    (socle_src / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    _git("add", "-A", cwd=socle_src)
    _git("commit", "-q", "-m", f"socle {version}", cwd=socle_src)
    _git("push", "-q", "origin", "main", cwd=socle_src)
    return _git("rev-parse", "HEAD", cwd=socle_src)


def _socle_image_inspects(runner) -> list[str]:
    """Tags ``poulidor/socle-*`` contrôlés par ``docker image inspect``."""
    return [c[3] for c, _kw in runner.calls
            if c[:3] == ["docker", "image", "inspect"]
            and c[3].startswith("poulidor/socle-")]


def _example_with_pin(pin: str) -> str:
    """``.env.example`` de release épinglant le socle donné."""
    return f"API_PORT=\nPOSTGRES_PASSWORD=change\nAPP_SOCLE_VERSION={pin}\n"


def test_install_pin_is_the_parc_socle_version_even_if_the_example_is_stale(tmp_path):
    """Le pin d'une installation est le socle CONSTRUIT DU PARC —
    l'alignement que ``make sync-env`` appliquait (``sync_socle_version.py`` :
    « aligne APP_SOCLE_VERSION sur le socle construit localement »). La
    valeur de l'exemple cloné est un gabarit, souvent périmé
    (le template porte une version ancienne) : la suivre installerait l'app
    sur un socle que le parc n'a pas construit — images à rebâtir, ou pull
    Docker Hub refusé (offline-first). Le socle du parc EST le checkout
    vivant : aucun fetch réseau."""
    fx = helpers.make_app_parc(tmp_path)          # socle vivant du parc : 2.46.0
    _remove_live_app(fx)
    # 2.45.1 : un pin QUI EXISTE dans l'historique du socle, plus ancien que le parc
    helpers.publish_app_release(fx, "4.11.0", env_example=_example_with_pin("2.45.1"))
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, values=INSTALL_VALUES)
    plan = txmod.prepare_app_install(tx)
    assert plan["socle"] == {"pin": "2.46.0", "resolved": True}
    assert (tx.work_dir / "HUBsocle" / "VERSION").read_text().strip() == "2.46.0"
    values = env.parse_env((tx.work_dir / "APPS" / "monapp" / ".env").read_text(
        encoding="utf-8"))
    assert values["APP_SOCLE_VERSION"] == "2.46.0"
    assert _socle_image_inspects(runner) == ["poulidor/socle-api:2.46.0",
                                             "poulidor/socle-web:2.46.0"]
    assert not [c for c, kw in runner.calls           # le socle du parc : aucun fetch
                if c[:2] == ["git", "fetch"] and kw.get("cwd") == fx.socle_dir]


def test_install_pin_falls_back_to_the_example_without_parc_socle(tmp_path):
    """Parc sans socle lisible (pas de ``VERSION`` dans le checkout vivant) :
    repli sur le pin de l'exemple cloné — plus ancien que la tête du socle
    vivant — que le work space checkout, que portent les images garanties et
    que garde le ``.env`` ; le pin se résout dans l'historique fetché de la
    source du socle, le socle vivant reste intact."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    (fx.socle_dir / "VERSION").unlink()             # parc sans version de socle lisible
    helpers.publish_app_release(fx, "4.11.0", env_example=_example_with_pin("2.45.1"))
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, values=INSTALL_VALUES)
    plan = txmod.prepare_app_install(tx)
    assert plan["socle"] == {"pin": "2.45.1", "resolved": True}
    assert (tx.work_dir / "HUBsocle" / "VERSION").read_text().strip() == "2.45.1"
    assert _socle_image_inspects(runner) == ["poulidor/socle-api:2.45.1",
                                             "poulidor/socle-web:2.45.1"]
    values = env.parse_env((tx.work_dir / "APPS" / "monapp" / ".env").read_text(
        encoding="utf-8"))
    assert values["APP_SOCLE_VERSION"] == "2.45.1"
    fetches = [kw for c, kw in runner.calls
               if c[:2] == ["git", "fetch"] and kw.get("cwd") == fx.socle_dir]
    assert len(fetches) == 1                      # la source du socle, une fois
    assert not (fx.socle_dir / "VERSION").exists()   # le vivant n'a pas été écrit


def test_install_resolves_pin_on_fetched_socle_ref(tmp_path):
    """Installation cliente : le socle vivant est en HEAD détaché, sans
    branche ``main`` locale, et le pin de l'exemple n'y est pas encore — il
    arrive par le fetch de la source du socle et se résout sur
    ``refs/remotes/engine/main``."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    new_sha = _publish_socle_release(fx, "2.47.0")
    _git("checkout", "--detach", cwd=fx.socle_dir)
    _git("branch", "-D", "main", cwd=fx.socle_dir)       # plus de « main » local
    (fx.socle_dir / "VERSION").unlink()                   # parc sans version lisible : pin de l'exemple
    helpers.publish_app_release(fx, "4.11.0", env_example=_example_with_pin("2.47.0"))
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, values=INSTALL_VALUES)
    plan = txmod.prepare_app_install(tx)
    assert plan["socle"] == {"pin": "2.47.0", "resolved": True}
    fetches = [c for c, kw in runner.calls
               if c[:2] == ["git", "fetch"] and kw.get("cwd") == fx.socle_dir]
    assert len(fetches) == 1 and str(fx.remote_socle) in fetches[0]
    assert fetches[0][-1] == "+refs/heads/main:refs/remotes/engine/main"
    assert (tx.work_dir / "HUBsocle" / "VERSION").read_text().strip() == "2.47.0"
    assert _git("rev-parse", "HEAD", cwd=tx.work_dir / "HUBsocle") == new_sha
    assert _socle_image_inspects(runner) == ["poulidor/socle-api:2.47.0",
                                             "poulidor/socle-web:2.47.0"]
    # le socle vivant reste détaché à son commit d'origine
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=fx.socle_dir) == "HEAD"
    assert not (fx.socle_dir / "VERSION").exists()


def test_install_pin_unresolvable_fails_socle(tmp_path):
    """En repli (parc sans socle lisible), le pin de l'exemple n'existe pas
    dans l'historique fetché de la source du socle : ``failed`` raison
    ``socle``, remède ``./hubctl socle build``, à l'étape socle — aucun
    worktree posé, rien de construit, rien en vivant."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    (fx.socle_dir / "VERSION").unlink()                   # parc sans version lisible : pin de l'exemple
    helpers.publish_app_release(fx, "4.11.0", env_example=_example_with_pin("0.0.0"))
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, values=INSTALL_VALUES)
    assert txmod.prepare_app_install(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "socle"
    assert "hubctl socle build" in (tx.job["verdict"]["remedy"] or "")
    assert "0.0.0" in tx.job["verdict"]["detail"]
    assert tx.job["step"] == "socle" and tx.job["plan"] is None
    assert not [c for c, _kw in runner.calls if c[0] == "docker"]
    assert not [c for c, _kw in runner.calls if "worktree" in c]
    assert not tx.work_dir.exists()
    assert not (fx.parc / "APPS" / "monapp").exists()


def test_install_without_any_pin_uses_live_socle_head(tmp_path):
    """Ni pin à l'exemple ni ``VERSION`` dans le socle du parc : la tête du
    socle vivant, sans fetch réseau, aucune image de socle contrôlée (sa
    version n'est pas connue) ; rien d'inventé dans le ``.env``."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    helpers.publish_app_release(fx, "4.11.0")
    (fx.socle_dir / "VERSION").unlink()
    socle_head = _git("rev-parse", "HEAD", cwd=fx.socle_dir)
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, values=INSTALL_VALUES)
    plan = txmod.prepare_app_install(tx)
    assert plan["socle"] == {"pin": None, "resolved": True}
    assert tx.job["state"] == "awaiting_approval"
    assert not [c for c, _kw in runner.calls if c[:2] == ["git", "fetch"]]  # un clone, aucun fetch
    assert _git("rev-parse", "HEAD", cwd=tx.work_dir / "HUBsocle") == socle_head
    assert _socle_image_inspects(runner) == []
    assert "APP_SOCLE_VERSION" not in env.parse_env(
        (tx.work_dir / "APPS" / "monapp" / ".env").read_text(encoding="utf-8"))


def test_install_dry_run_releases_workspace(tmp_path):
    """``dry_run`` : la préparation va au bout (clone, build compris), rien
    n'est appliqué — ``succeeded``/``dry_run``, work space purgé et worktree
    du socle retiré, aucun dossier en vivant."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner()
    tx = dataclasses.replace(_install_tx(fx, runner, values=INSTALL_VALUES),
                             dry_run=True)
    plan = txmod.prepare_app_install(tx)
    assert plan["mode"] == "install"
    assert tx.job["state"] == "succeeded" and tx.job["verdict"]["reason"] == "dry_run"
    assert (tx.job["verdict"]["from_version"], tx.job["verdict"]["to_version"]) == (
        None, "4.11.0")
    assert not tx.work_dir.exists()
    assert _no_worktree_left(tx, fx.socle_dir)
    assert [c for c, _kw in _compose_calls(runner) if "build" in c]      # simulation complète
    assert not (fx.parc / "APPS" / "monapp").exists()
    assert json.loads((tx.job_dir / "plan.json").read_text(encoding="utf-8")) == plan


def test_install_host_step_blocks_before_the_app_exists(tmp_path):
    """Une étape hôte est requise : arrêt en ``blocked_host_step`` — rien en
    vivant, work space et build conservés pour la reprise. « Recontrôler »
    une détection vide ramène le job en ``awaiting_approval`` sans rebuild ;
    approuvé, il installe."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    helpers.publish_app_release(fx, "4.11.0")
    step = [{"id": "unit:hubctl-update.service", "detail": "gabarit modifié"}]
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _install_tx(fx, runner, values=INSTALL_VALUES)
    tx.host_check = lambda *a, **k: step
    job_id = tx.job["id"]
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "blocked_host_step"
    assert tx.job["plan"]["host_steps"] == step
    assert tx.job["plan"]["remedy"] == "sudo ./install.sh"
    assert tx.job["verdict"]["reason"] == "host_steps"
    assert not (fx.parc / "APPS" / "monapp").exists()
    assert tx.work_dir.exists()                            # conservé pour la reprise
    assert [c for c, _kw in _compose_calls(runner) if "build" in c]
    # « recontrôler » : détection vide → approbation ; approuvé → installation
    request = jrn.read_job(fx.journal_root, job_id)["request"]
    jrn.set_state(fx.journal_root, job_id, "blocked_host_step",
                  request={**request, "recheck": True, "approved": True})
    resumed = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = dataclasses.replace(_install_tx(fx, resumed, job_id=job_id),
                             probe=_healthy("4.11.0"),
                             budgets=proc.Budgets(health=0.2), sleep=_instant)
    tx.host_check = lambda *a, **k: []
    assert txmod.execute_app(tx) == 0
    assert tx.job["state"] == "succeeded"
    assert not [c for c, _kw in resumed.calls if "build" in c]      # aucun rebuild
    assert (fx.parc / "APPS" / "monapp" / "VERSION").read_text().strip() == "4.11.0"


# ── La bascule : la borne précède la première mutation ──────────────────────


def _events(tx, kind="state_changed"):
    return [(e["state"], e["step"]) for e in jrn.read_events(tx.journal_root, tx.job["id"])
            if e["type"] == kind]


def test_install_switch_marks_switch_started_before_first_mutation(tmp_path, monkeypatch):
    """La borne précède la première mutation : les images attendues sont
    revérifiées AVANT elle (un échec propre ici finit en ``failed``, rien à
    défaire), puis l'événement ``switch_started`` est posé, puis le clone est
    déplacé — déjà en place quand le ``up -d`` part. À chaque commande docker
    d'après la borne, l'événement est au journal et le drapeau est posé."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    seen = []

    def note(cmd, kw):
        if cmd[0] == "docker":
            job = jrn.read_job(fx.journal_root, tx.job["id"])
            events = [e["type"] for e in jrn.read_events(fx.journal_root, tx.job["id"])]
            seen.append((cmd[1], job["switch_started"], "switch_started" in events))

    runner.before_call = note
    move_order = []
    real_move = txmod._move_install_tree

    def spy(source, destination, reappeared):
        job = jrn.read_job(fx.journal_root, tx.job["id"])
        move_order.append((job["state"], job["switch_started"], _events(tx)[-1]))
        return real_move(source, destination, reappeared)

    monkeypatch.setattr(txmod, "_move_install_tree", spy)
    txmod.switch_install(tx)
    assert [step for step, _flag, _event in seen] == ["image", "image", "compose"]
    assert [list(flags) for _step, *flags in seen] == [
        [False, False], [False, False],      # revérification des images : avant la borne
        [True, True]]                        # le ``up -d`` : après
    assert move_order == [("running", True, ("running", "switch"))]
    assert (tx.job["state"], tx.job["step"], tx.job["switch_started"]) == (
        "running", "switch", True)
    assert (tx.app_dir / ".env").is_file()                   # le clone est en place
    assert not (tx.work_dir / "APPS" / "monapp").exists()    # plus dans le work space


def test_install_switch_refuses_folder_created_meanwhile(tmp_path, monkeypatch):
    """``APPS/<slug>`` est apparu entre la préparation et la bascule
    (installation concurrente, reste posé à la main) : refus ``identity``
    AVANT la borne — pas d'événement ``switch_started``, aucun ``docker
    compose``, l'occupant intact, work space purgé ; jamais un clone glissé
    dans un dossier existant."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    tx.app_dir.mkdir(parents=True)
    (tx.app_dir / "pose-a-la-main.txt").write_text("à garder\n", encoding="utf-8")
    calls = _forbid_rollback_app(monkeypatch)
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "identity"
    assert "le dossier APPS/monapp existe déjà" in tx.job["verdict"]["detail"]
    assert "switch_started" not in [e["type"] for e in jrn.read_events(
        fx.journal_root, tx.job["id"])]
    assert not _compose_calls(runner)
    assert (tx.app_dir / "pose-a-la-main.txt").read_text(encoding="utf-8") == "à garder\n"
    assert not tx.work_dir.exists() and _no_worktree_left(tx, fx.socle_dir)
    assert calls == []


def test_install_switch_without_api_port_fails_before_boundary(tmp_path):
    """Ni les valeurs de la requête ni l'exemple ne donnent ``API_PORT`` : la
    porte de santé ne pourrait pas être sondée (jamais un port deviné).
    Refus ``identity`` AVANT la borne — plutôt qu'une installation puis une
    annulation pour rien ; la valeur se répond à l'approbation du job."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx, values={})
    assert tx.job["state"] == "awaiting_approval"       # demandée à l'approbation
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "identity"
    assert "API_PORT" in tx.job["verdict"]["detail"]
    assert tx.job["verdict"]["remedy"]
    assert "switch_started" not in [e["type"] for e in jrn.read_events(
        fx.journal_root, tx.job["id"])]
    assert not _compose_calls(runner)
    assert not tx.app_dir.exists() and not tx.work_dir.exists()
    # la valeur d'approbation débloque la même installation
    runner, tx = _install_ready_to_approve(tmp_path, fx, values={})
    _approve(fx, tx, values={"API_PORT": "9101"})
    assert txmod.execute_app(tx) == 0
    assert tx.job["state"] == "succeeded"
    assert env.parse_env((tx.app_dir / ".env").read_text(encoding="utf-8"))["API_PORT"] == "9101"


def test_install_up_failure_undoes_created_app(tmp_path, monkeypatch):
    """Le ``up -d`` de la bascule échoue : l'installation est DÉFAITE —
    ``docker compose -p <projet> down`` SANS ``-v``, lancé depuis le dossier
    créé AVANT sa suppression — puis ``failed`` raison ``install`` avec
    l'étape en cause au détail et le remède de l'installation ; jamais
    ``rollback_app``, jamais ``rolled_back`` ; work space purgé, worktree du
    socle retiré."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    _docker_failing(runner, lambda cmd: cmd[:2] == ["docker", "compose"]
                    and cmd[-2:] == ["up", "-d"])
    calls = _forbid_rollback_app(monkeypatch)
    seen = {}

    def note(cmd, kw):
        if cmd[:2] == ["docker", "compose"] and "down" in cmd:
            folder = Path(kw["cwd"])
            seen["down_from_created_folder"] = (
                folder == tx.app_dir and (folder / "docker-compose.yml").is_file()
                and (folder / ".env").is_file())

    runner.before_call = note
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "install"
    assert "docker compose -p monapp up -d a échoué" in tx.job["verdict"]["detail"]
    assert tx.job["error"] == tx.job["verdict"]["detail"]
    remedy = tx.job["verdict"]["remedy"] or ""
    assert remedy.startswith("corrigez puis relancez hubctl app install")
    assert (tx.job["verdict"]["from_version"], tx.job["verdict"]["to_version"]) == (
        None, "4.11.0")
    assert [c for c, _kw in _compose_calls(runner)] == [
        ["docker", "compose", "-p", "monapp", "up", "-d"],
        ["docker", "compose", "-p", "monapp", "logs", "--no-color", "--tail", "200"],
        ["docker", "compose", "-p", "monapp", "down"]]
    down_kw = _compose_calls(runner)[2][1]
    assert down_kw["timeout"] == proc.Budgets().up
    assert seen == {"down_from_created_folder": True}
    assert not [c for c, _kw in runner.calls
                if c[0] == "make" or "sync-env" in " ".join(c) or "-v" in c]
    assert not tx.app_dir.exists()
    assert not tx.work_dir.exists() and _no_worktree_left(tx, fx.socle_dir)
    assert calls == []
    assert _events(tx)[-3:] == [("running", "switch"),
                                ("rolling_back", "install_undo"),
                                ("failed", "install_undo")]


# ── L'annulation : arrêt sans volume, dossier retiré, cause toujours dite ───


def test_install_undo_down_failure_still_removes_folder_and_reports_it(
        tmp_path, monkeypatch):
    """L'arrêt du projet compose échoue pendant l'annulation : la cause
    première reste au détail, l'échec de l'arrêt est consigné (avec la
    commande à lancer), le dossier créé est retiré quand même, le remède
    garde « corrigez puis relancez hubctl app install » et dit ce qu'il
    reste à faire à la main."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy
    _docker_failing(runner, lambda cmd: cmd[:2] == ["docker", "compose"]
                    and "down" in cmd)
    calls = _forbid_rollback_app(monkeypatch)
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "install"
    detail = tx.job["verdict"]["detail"]
    assert detail.startswith("porte de santé non passée : ")       # la cause d'abord
    assert "l'arrêt du projet compose monapp a échoué" in detail
    assert "logs/down.log" in detail and "docker compose -p monapp down" in detail
    remedy = tx.job["verdict"]["remedy"] or ""
    assert remedy.startswith("corrigez puis relancez hubctl app install")
    assert "docker compose -p monapp down" in remedy
    assert not tx.app_dir.exists()                           # retiré quand même
    assert not tx.work_dir.exists() and _no_worktree_left(tx, fx.socle_dir)
    assert calls == []


def test_install_undo_failure_to_remove_folder_is_reported(tmp_path, monkeypatch):
    """Le dossier créé ne peut pas être supprimé (droits) : l'échec est
    consigné au détail et au remède — l'admin sait qu'il doit le retirer
    avant de relancer —, le job finit bien ``failed`` raison ``install``."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    real_rmtree = txmod.shutil.rmtree

    def stubborn(path, *args, **kwargs):
        if Path(path) == tx.app_dir:
            raise OSError(errno.EACCES, "Permission non accordée")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(txmod.shutil, "rmtree", stubborn)
    tx.probe = _unhealthy
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "install"
    detail = tx.job["verdict"]["detail"]
    assert detail.startswith("porte de santé non passée : ")
    assert "n'a pas pu être supprimé" in detail and "Permission non accordée" in detail
    remedy = tx.job["verdict"]["remedy"] or ""
    assert remedy.startswith("corrigez puis relancez hubctl app install")
    assert "retirez-le avant de relancer" in remedy
    assert tx.app_dir.is_dir()                               # toujours là : dit, pas masqué
    assert not tx.work_dir.exists()


def test_install_recovery_after_boundary_undoes_install(tmp_path, monkeypatch):
    """Coupure pendant le ``up -d`` : le démon relève la bascule attestée
    (événement ``switch_started``) et reprend en ``rolling_back`` — pour une
    installation, la reprise DÉFAIT (``down`` sans ``-v``, dossier retiré,
    ``failed`` raison ``install`` portant la cause notée par le démon) ; elle
    ne repasse jamais par ``rollback_app``."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    _crash_on(runner, lambda cmd: cmd[:2] == ["docker", "compose"] and "up" in cmd)
    with pytest.raises(_PowerLoss):
        txmod.execute_app(tx)
    job = jrn.read_job(fx.journal_root, tx.job["id"])
    assert (job["state"], job["step"], job["switch_started"]) == ("running", "switch", True)
    assert tx.app_dir.is_dir()                   # le clone a été déplacé, l'app n'a pas démarré
    assert txmod.decide_recovery(job, jrn.read_events(fx.journal_root, job["id"])) == "rollback"
    calls = _forbid_rollback_app(monkeypatch)
    cause = ("reprise après coupure : la bascule avait commencé (attestée "
             "par le journal) — retour arrière")
    jrn.set_state(fx.journal_root, job["id"], "rolling_back", error=cause)   # comme le démon
    resumed = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _install_tx(fx, resumed, job_id=job["id"])
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "install"
    assert tx.job["verdict"]["detail"] == cause
    assert [c for c, _kw in _compose_calls(resumed)] == [
        ["docker", "compose", "-p", "monapp", "logs", "--no-color", "--tail", "200"],
        ["docker", "compose", "-p", "monapp", "down"]]
    assert not tx.app_dir.exists() and not tx.work_dir.exists()
    assert _no_worktree_left(tx, fx.socle_dir)
    assert calls == []


def test_install_crash_before_boundary_is_simply_rerun(tmp_path):
    """Coupure AVANT la borne (pendant la revérification des images) : rien
    n'a été touché, le job reste en ``awaiting_approval`` — la reprise du
    démon ne le classe pas ``interrupted`` — et sa ré-exécution, approuvé,
    installe sans autre forme de procès."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    _crash_on(runner, lambda cmd: cmd[:2] == ["docker", "image"])
    with pytest.raises(_PowerLoss):
        txmod.execute_app(tx)
    job = jrn.read_job(fx.journal_root, tx.job["id"])
    assert (job["state"], job["switch_started"]) == ("awaiting_approval", False)
    assert not tx.app_dir.exists() and tx.work_dir.exists()
    assert txmod.decide_recovery(job, jrn.read_events(fx.journal_root, job["id"])) is None
    resumed = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = dataclasses.replace(_install_tx(fx, resumed, job_id=job["id"]),
                             probe=_healthy("4.11.0"), budgets=proc.Budgets(health=0.2),
                             sleep=_instant)
    assert txmod.execute_app(tx) == 0
    assert tx.job["state"] == "succeeded"
    assert (tx.app_dir / "VERSION").read_text().strip() == "4.11.0"


# ── ``execute_app`` : la machine à états du mode installation ────────────────


def test_install_execute_waits_for_approval_then_runs_when_approved(tmp_path):
    """``execute_app`` pilote l'installation depuis ``queued`` ; en
    ``awaiting_approval`` sans approbation il rend la main (rien ne se
    poursuit seul, rien n'existe en vivant) ; approuvé, il va jusqu'au
    verdict ``installed``."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = dataclasses.replace(_install_tx(fx, runner, values=INSTALL_VALUES),
                             probe=_healthy("4.11.0"), budgets=proc.Budgets(health=0.2),
                             sleep=_instant)
    assert tx.job["state"] == "queued"
    assert txmod.execute_app(tx) == 1                       # préparé, en attente
    assert tx.job["state"] == "awaiting_approval"
    assert (tx.job["plan"]["mode"], tx.job["plan"]["from_version"]) == ("install", None)
    played = len(runner.calls)
    assert txmod.execute_app(tx) == 1                       # toujours pas approuvé
    assert len(runner.calls) == played
    assert not tx.app_dir.exists()
    _approve(fx, tx, approved=True)
    assert txmod.execute_app(tx) == 0
    assert tx.job["state"] == "succeeded"
    # la finalisation du job (certificat, coffre) a son propre test
    verdict = {key: value for key, value in tx.job["verdict"].items()
               if key not in ("finalize", "warnings")}
    assert verdict == {"reason": "installed", "from_version": None,
                       "to_version": "4.11.0",
                       "detail": "App monapp installée : 4.11.0",
                       "remedy": None}
    assert os.stat(tx.app_dir / ".env").st_mode & 0o777 == 0o600


def test_install_before_switch_failure_cleans_workspace(tmp_path, monkeypatch):
    """Approuvé SANS une variable obligatoire (``${VAR:?}`` du compose) : refus
    ``values`` AVANT la borne → ``failed`` ; rien n'existe en vivant, aucun
    ``docker compose``, worktree du socle retiré et work space purgé. La
    valeur d'approbation débloque l'installation."""
    release = {"env_example": "API_PORT=\nPOSTGRES_PASSWORD=change\nBRAND_NEW=\n",
               "compose": helpers.APP_COMPOSE.replace(
                   "      - POSTGRES_DB=${POSTGRES_DB}\n",
                   "      - POSTGRES_DB=${POSTGRES_DB}\n"
                   "      - BRAND_NEW: ${BRAND_NEW:?réponse attendue à l'approbation}\n")}
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx, **release)
    assert tx.job["plan"]["env"]["missing_required"] == ["BRAND_NEW"]
    calls = _forbid_rollback_app(monkeypatch)
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "values"
    assert "BRAND_NEW" in tx.job["verdict"]["detail"]
    assert "switch_started" not in [e["type"] for e in jrn.read_events(
        fx.journal_root, tx.job["id"])]
    assert not _compose_calls(runner)
    assert not tx.app_dir.exists() and not tx.work_dir.exists()
    assert _no_worktree_left(tx, fx.socle_dir)
    assert calls == []
    # la valeur d'approbation débloque
    runner, tx = _install_ready_to_approve(tmp_path, fx, **release)
    _approve(fx, tx, values={**INSTALL_VALUES, "BRAND_NEW": "réponse"})
    assert txmod.execute_app(tx) == 0
    live = env.parse_env((tx.app_dir / ".env").read_text(encoding="utf-8"))
    assert live["BRAND_NEW"] == "réponse" and live["API_PORT"] == "9101"
    assert live["POSTGRES_PASSWORD"] != "change"


def test_install_redacts_pat_on_every_command(tmp_path):
    """Règle 6 : TOUTE commande git ou docker de l'installation passe
    ``secrets=(pat,)`` — le clone compris, qui reçoit le PAT par en-tête
    (jamais en clair, jamais en argv) — et aucun fichier du job ne le porte."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    helpers.publish_app_release(fx, "4.11.0")
    _set_pat(fx, "ghpXYZ123")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = dataclasses.replace(_install_tx(fx, runner, values=INSTALL_VALUES),
                             probe=_healthy("4.11.0"), budgets=proc.Budgets(health=0.2),
                             sleep=_instant)
    _approve(fx, tx, approved=True)
    assert txmod.execute_app(tx) == 0
    commands = [(c, kw) for c, kw in runner.calls if c[0] in ("git", "docker")]
    clone = next(i for i, (c, _kw) in enumerate(commands) if c[:2] == ["git", "clone"])
    assert commands[:clone] == []                   # rien avant le chargement du PAT
    assert {c[0] for c, _kw in commands[clone:]} == {"git", "docker"}
    assert all(kw.get("secrets") == ("ghpXYZ123",) for _c, kw in commands[clone:])
    assert commands[clone][1]["env"]["GIT_CONFIG_KEY_0"] == "http.extraheader"
    assert all("ghpXYZ123" not in " ".join(c) for c, _kw in commands)
    assert all("ghpXYZ123" not in str(v) for _c, kw in commands
               for v in (kw.get("env") or {}).values())             # jamais en clair
    for path in sorted(tx.job_dir.rglob("*")):
        if path.is_file():
            assert "ghpXYZ123" not in path.read_text(encoding="utf-8",
                                                      errors="replace"), path


# ── Reprise, filesystems, identité : la bascule installe une app gérable ─────


def test_install_resume_after_interruption_reclones(tmp_path):
    """Coupure avant la bascule → ``interrupted`` ; la reprise (``resume``)
    refait la préparation : clone et worktree du socle de la tentative
    précédente sont purgés AVANT un clone neuf — la cible a pu bouger, et les
    secrets régénérés n'ont jamais servi."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = dataclasses.replace(_install_tx(fx, runner, values=INSTALL_VALUES),
                             probe=_healthy("4.12.0"), budgets=proc.Budgets(health=0.2),
                             sleep=_instant)
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "awaiting_approval"
    job_id = tx.job["id"]
    old_sha = tx.job["plan"]["target_sha"]
    old_secrets = env.parse_env((tx.work_dir / "APPS" / "monapp" / ".env").read_text(
        encoding="utf-8"))
    jrn.set_state(fx.journal_root, job_id, "interrupted",
                  request={**tx.job["request"], "resume": True, "approved": True})
    new_sha = helpers.publish_app_release(fx, "4.12.0")
    resumed = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = dataclasses.replace(_install_tx(fx, resumed, job_id=job_id),
                             probe=_healthy("4.12.0"), budgets=proc.Budgets(health=0.2),
                             sleep=_instant)
    # La cible a changé pendant l'interruption : l'approbation portait sur
    # l'ancien plan. Elle est retirée (correctif de sûreté F1, spéc §7-2) — le
    # job attend une nouvelle confirmation au lieu d'exécuter un plan que
    # l'admin n'a pas vu.
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "awaiting_approval"
    assert tx.job["request"]["approved"] is False
    assert any(e["type"] == "approval_reset"
               for e in jrn.read_events(fx.journal_root, job_id))
    # nouvelle approbation : la transaction va au bout sur la cible nouvelle
    request = {**tx.job["request"], "approved": True}
    jrn.set_state(fx.journal_root, job_id, "awaiting_approval", request=request)
    tx.job["request"] = request
    assert txmod.execute_app(tx) == 0
    assert tx.job["state"] == "succeeded" and tx.job["plan"]["to_version"] == "4.12.0"
    assert tx.job["plan"]["target_sha"] == new_sha != old_sha
    live = env.parse_env((tx.app_dir / ".env").read_text(encoding="utf-8"))
    assert live["POSTGRES_PASSWORD"] != old_secrets["POSTGRES_PASSWORD"]
    assert (tx.app_dir / "VERSION").read_text().strip() == "4.12.0"
    assert not tx.work_dir.exists()
    # seul le checkout vivant du socle reste enregistré comme worktree
    assert _git("worktree", "list", "--porcelain", cwd=fx.socle_dir).count("worktree ") == 1


def test_install_creates_apps_dir_when_missing(tmp_path):
    """Parc sans dossier ``APPS/`` (installation fraîche : git ne suit pas les
    dossiers vides) : la bascule crée les parents du dossier de l'app."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    shutil.rmtree(fx.parc / "APPS")
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    assert not (fx.parc / "APPS").exists()
    assert txmod.execute_app(tx) == 0
    assert (fx.parc / "APPS" / "monapp" / "VERSION").read_text().strip() == "4.11.0"


def test_install_moves_across_filesystems_keeping_env_private(tmp_path, monkeypatch):
    """L'état du moteur et le parc sur des filesystems distincts :
    ``os.rename`` rend ``EXDEV`` — repli de ``shutil.move`` (copie puis
    suppression) ; l'arbre arrive entier, le ``.env`` reste 0600, le dépôt
    est valide, le work space est vide."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx)

    def cross_device(src, dst):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    moves = []
    real_move = txmod.shutil.move

    def spy(src, dst, *args, **kwargs):
        moves.append((Path(src), Path(dst)))
        return real_move(src, dst, *args, **kwargs)

    monkeypatch.setattr(txmod.os, "rename", cross_device)
    monkeypatch.setattr(txmod.shutil, "move", spy)
    assert txmod.execute_app(tx) == 0
    assert moves == [(tx.work_dir / "APPS" / "monapp", tx.app_dir)]
    assert (tx.app_dir / "VERSION").read_text().strip() == "4.11.0"
    assert os.stat(tx.app_dir / ".env").st_mode & 0o777 == 0o600
    assert _git("status", "--porcelain", cwd=tx.app_dir) == ""
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=tx.app_dir) == "main"
    assert not tx.work_dir.exists()


def test_install_env_slug_of_the_identity_wins_over_the_example(tmp_path):
    """L'exemple déclare le slug du gabarit (``mon-app``) et la requête n'en
    fournit pas : le ``.env`` déclare le slug de l'IDENTITÉ — dossier, projet
    compose, conteneurs et déclaration sont le même slug, comme le CLI
    l'écrivait ; jamais une app installée sous deux slugs."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    helpers.publish_app_release(
        fx, "4.11.0",
        env_example="APP_SLUG=mon-app\nAPI_PORT=\nPOSTGRES_PASSWORD=change\n")
    runner = helpers.HybridRunner()
    tx = _install_tx(fx, runner, values={"API_PORT": "9101"})
    plan = txmod.prepare_app_install(tx)
    assert plan["env"]["missing_required"] == []
    values = env.parse_env((tx.work_dir / "APPS" / "monapp" / ".env").read_text(
        encoding="utf-8"))
    assert values["APP_SLUG"] == "monapp"
    assert "mon-app" not in values.values()


def test_install_leaves_a_managed_app_for_later_updates(tmp_path):
    """Après l'installation, l'app est une app GÉRÉE du parc : les pré-checks
    d'une mise à jour passent, l'identité de la requête se revalide contre le
    disque — un job ``update`` peut suivre immédiatement ; la tête vivante
    est le SHA cible du clone."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx, values={"API_PORT": "9101"})
    assert txmod.execute_app(tx) == 0
    findings = park.run_app_prechecks(tx.app_dir, fx.parc)
    assert all(finding.ok for finding in findings), findings
    validated = ident.validate_identity(helpers.HybridRunner(), fx.parc,
                                        helpers.identity_request_of(fx))
    assert (validated.folder, validated.compose_project, validated.app_slug_env,
            validated.branch) == ("monapp", "monapp", "monapp", "main")
    assert helpers.app_head(fx) == tx.job["plan"]["target_sha"]
    assert _git("remote", "get-url", "origin", cwd=tx.app_dir) == str(fx.remote_app)


def test_install_never_calls_rollback_app(tmp_path, monkeypatch):
    """Un job d'installation n'a aucun état antérieur : ``rollback_app`` n'est
    JAMAIS appelée (sans manifeste, elle finirait en ``rollback_failed``) —
    sur l'échec du ``up -d`` comme sur la porte de santé."""
    calls = _forbid_rollback_app(monkeypatch)
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    runner, tx = _install_ready_to_approve(tmp_path, fx)
    _docker_failing(runner, lambda cmd: cmd[:2] == ["docker", "compose"]
                    and cmd[-2:] == ["up", "-d"])
    assert txmod.execute_app(tx) == 1
    assert tx.job["verdict"]["reason"] == "install"
    fx = helpers.make_app_parc(tmp_path / "sante")
    shutil.rmtree(tmp_path / "sante" / "parc" / "APPS" / "monapp")
    runner, tx = _install_ready_to_approve(tmp_path / "sante", fx)
    tx.probe = _unhealthy
    assert txmod.execute_app(tx) == 1
    assert tx.job["verdict"]["reason"] == "install"
    assert calls == []


def test_install_honours_identity_folder_and_project(tmp_path):
    """L'installation opère sur le dossier et le projet compose de l'IDENTITÉ,
    jamais sur une valeur déduite du slug : dossier ``dossier_app``, slug
    ``slug-app`` — les commandes compose portent ``-p dossier_app``, le
    ``.env`` déclare le slug."""
    fx = helpers.make_app_parc(tmp_path, folder="dossier_app", slug="slug-app")
    identity = helpers.identity_request_of(fx)           # lu avant de retirer le vivant
    assert (identity["folder"], identity["app_slug"]) == ("dossier_app", "slug-app")
    shutil.rmtree(fx.app_dir)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = dataclasses.replace(
        _install_tx(fx, runner, values={"APP_SLUG": "slug-app", "API_PORT": "9101"},
                    identity=identity),
        probe=_healthy("4.11.0"), budgets=proc.Budgets(health=0.2), sleep=_instant)
    _approve(fx, tx, approved=True)
    assert txmod.execute_app(tx) == 0
    assert tx.job["state"] == "succeeded"
    assert tx.app_dir == fx.parc / "APPS" / "dossier_app"
    assert (tx.app_dir / "VERSION").read_text().strip() == "4.11.0"
    compose = [c for c, _kw in _compose_calls(runner)]
    assert compose == [["docker", "compose", "-p", "dossier_app", "build"],
                       ["docker", "compose", "-p", "dossier_app", "up", "-d"],
                       ["docker", "compose", "-p", "dossier_app", "restart", "api"],
                       ["docker", "compose", "-p", "dossier_app", "restart", "frontend"]]
    values = env.parse_env((tx.app_dir / ".env").read_text(encoding="utf-8"))
    assert values["APP_SLUG"] == "slug-app"
    assert tx.job["verdict"]["detail"] == "App slug-app installée : 4.11.0"


# ── Livraison 3, tâche 1 : le post-verdict (finalisation de l'installation) ──
#
# La porte de santé passée, le job FINALISE avant le verdict ``installed`` :
# relance de l'api (cert_sync réécrit ssl/ à son démarrage), porte de santé
# de l'api relancée, grâce laissée au certificat, relance du frontend (nginx
# charge les certificats au sien), constat du certificat, coffre — étape
# ``install_finalize``. Rien de tout cela n'annule jamais l'installation
# (l'app tourne) : un avertissement au verdict, sortie 0.


def _fail_on(runner, *marks: str) -> None:
    """Rend le code 1 toute commande docker dont l'empreinte
    (:func:`_app_mark`) est dans ``marks`` — le ``fail_on("restart:frontend")``
    du brief."""
    _docker_failing_all(runner, lambda cmd: cmd[0] == "docker" and _app_mark(cmd) in marks)


def _ready(tmp_path, **release):
    """(fixture, exécuteur, transaction) d'une installation approuvée, prête
    à s'exécuter — l'app vivante retirée, la préparation déjà jouée."""
    fx = helpers.make_app_parc(tmp_path)
    _remove_live_app(fx)
    return (fx, *_install_ready_to_approve(tmp_path, fx, **release))


def _write_cert(app_dir: Path, pem: bytes) -> None:
    """Ce que cert_sync écrit au démarrage de l'api (ou generate-ssl.sh)."""
    (app_dir / "ssl").mkdir(parents=True, exist_ok=True)
    (app_dir / "ssl" / "server.crt").write_bytes(pem)


def _warnings(tx, *words: str) -> list[str]:
    """Avertissements du verdict qui contiennent tous les ``words``."""
    return [warning for warning in tx.job["verdict"]["warnings"]
            if all(word in warning for word in words)]


def test_install_finalize_restarts_api_then_frontend(tmp_path):
    fx, runner, tx = _ready(tmp_path)
    assert txmod.execute_app(tx) == 0
    marks = [_app_mark(c) for c, _ in runner.calls if c[0] == "docker"]
    assert marks[-3:] == ["up", "restart:api", "restart:frontend"]   # après la porte de santé
    assert tx.job["verdict"]["reason"] == "installed"
    assert tx.job["verdict"]["finalize"]["coffre"] == "skipped"  # pas de coffre dans la fixture
    assert (tx.app_dir / "VERSION").read_text().strip() == "4.11.0"   # l'app est là
    assert not tx.work_dir.exists()


def test_install_finalize_failure_keeps_installed(tmp_path, monkeypatch):
    fx, runner, tx = _ready(tmp_path)
    calls = _forbid_rollback_app(monkeypatch)
    _fail_on(runner, "restart:frontend")       # le compose restart frontend rend 1
    assert txmod.execute_app(tx) == 0                       # l'app tourne : pas d'annulation
    assert any("frontend" in warning for warning in tx.job["verdict"]["warnings"])
    assert (tx.job["state"], tx.job["verdict"]["reason"]) == ("succeeded", "installed")
    assert (tx.app_dir / "VERSION").read_text().strip() == "4.11.0"
    assert calls == []


def test_install_finalize_runs_after_the_health_gate_under_its_step(tmp_path):
    """Ordre : la porte de santé de la bascule (3 sondes saines) est passée
    quand l'api est relancée, celle de sa relance aussi quand le frontend
    l'est ; chaque commande de la finalisation voit le job en
    ``running``/``install_finalize`` ; le verdict suit."""
    fx, runner, tx = _ready(tmp_path)
    seen, probes = [], []
    base = tx.probe

    def probe(url, *, timeout=0.0):
        probes.append(url)
        return base(url, timeout=timeout)

    def note(cmd, kw):
        if cmd[0] == "docker":
            job = jrn.read_job(fx.journal_root, tx.job["id"])
            seen.append((_app_mark(cmd), job["state"], job["step"], len(probes)))

    tx.probe, runner.before_call = probe, note
    assert txmod.execute_app(tx) == 0
    restarts = [entry for entry in seen if entry[0].startswith("restart:")]
    assert [entry[0] for entry in restarts] == ["restart:api", "restart:frontend"]
    assert {entry[1:3] for entry in restarts} == {("running", "install_finalize")}
    assert restarts[0][3] == 3                  # la porte de la bascule : 3 sondes
    assert restarts[1][3] == 6                  # puis celle de l'api relancée
    assert _events(tx)[-3:] == [("running", "switch"),
                                ("running", "install_finalize"),
                                ("succeeded", "install_finalize")]
    assert tx.job["step"] == "install_finalize"


def test_install_finalize_reports_its_outcome_in_the_verdict(tmp_path):
    """Le verdict ``installed`` porte la finalisation : ``finalize`` (cert,
    coffre) et ses avertissements. Sans certificat ni coffre : le certificat
    est ``unknown`` — et dit —, le coffre est passé sans bruit."""
    fx, runner, tx = _ready(tmp_path)
    assert txmod.execute_app(tx) == 0
    verdict = tx.job["verdict"]
    assert {key: verdict[key] for key in ("reason", "from_version", "to_version",
                                          "detail", "remedy")} == {
        "reason": "installed", "from_version": None, "to_version": "4.11.0",
        "detail": "App monapp installée : 4.11.0", "remedy": None}
    assert verdict["finalize"] == {"cert": "unknown", "coffre": "skipped"}
    assert len(verdict["warnings"]) == 1
    assert "ssl/server.crt" in verdict["warnings"][0]
    assert json.loads((tx.job_dir / "job.json").read_text(encoding="utf-8"))["verdict"] == verdict


def test_install_finalize_waits_ten_seconds_for_the_certificate(tmp_path):
    """cert_sync écrit ``ssl/server.crt`` au démarrage de l'api : la grâce
    accordée est de 10 s, par pas de 2 s — et jamais plus, même s'il ne vient
    pas (avertissement, l'installation reste réussie)."""
    fx, runner, tx = _ready(tmp_path)
    slept = []
    tx.sleep = slept.append
    assert txmod.execute_app(tx) == 0
    assert slept[-5:] == [2.0] * 5                 # 10 s au total
    assert sum(slept[-5:]) == 10.0
    assert _warnings(tx, "ssl/server.crt", "absent")      # toujours absent : dit


def test_install_finalize_waits_for_the_cert_before_restarting_the_frontend(tmp_path):
    """Le frontend n'est relancé QU'UNE FOIS le certificat attendu : nginx
    charge les certificats à son démarrage — le relancer pendant la grâce,
    c'est lui faire servir l'ancien (ou aucun)."""
    fx, runner, tx = _ready(tmp_path)
    order = []
    tx.sleep = lambda seconds: order.append(("grâce", seconds))
    runner.before_call = lambda cmd, kw: order.append(("docker", _app_mark(cmd)))
    assert txmod.execute_app(tx) == 0
    # la suite, hors les veilles des portes de santé (l'intervalle de leurs sondes)
    gate = proc._PROBE_INTERVAL
    steps = [entry for entry in order
             if (entry[0] == "grâce" and entry[1] != gate)
             or entry[1] in ("up", "restart:api", "restart:frontend")]
    assert steps == [
        ("docker", "up"), ("docker", "restart:api"),
        ("grâce", 2.0), ("grâce", 2.0), ("grâce", 2.0), ("grâce", 2.0),
        ("grâce", 2.0), ("docker", "restart:frontend")]


def test_install_finalize_does_not_wait_once_the_certificate_is_there(tmp_path):
    fx, runner, tx = _ready(tmp_path)
    slept = []
    tx.sleep = slept.append

    def cert_sync(cmd, kw):
        if _app_mark(cmd) == "restart:api":
            _write_cert(tx.app_dir, _Pki().self_signed)

    runner.before_call = cert_sync
    assert txmod.execute_app(tx) == 0
    gate = proc._PROBE_INTERVAL                    # les deux portes de santé, rien d'autre
    assert slept == [gate, gate, gate, gate]
    assert tx.job["verdict"]["finalize"]["cert"] == "self_signed"
    assert _app_marks(runner)[-2:] == ["restart:api", "restart:frontend"]


@pytest.mark.parametrize("cert, ca_du_parc, attendu, avertit", [
    ("park_signed", True, "ok", False),
    ("self_signed", True, "self_signed", True),
    ("other_signed", True, "unknown", True),
    ("park_signed", False, "unknown", True),
], ids=["ca-du-parc", "auto-signé", "autre-ca", "ca-du-parc-absente"])
def test_install_finalize_reports_the_certificate_written_by_cert_sync(
        tmp_path, cert, ca_du_parc, attendu, avertit):
    """Le certificat que cert_sync a réécrit au démarrage de l'api relancée :
    ``ok`` seulement s'il est signé par la CA du parc — celle que le Hub sert
    et qui signe ses apps, lue sur disque (le moteur n'appelle jamais le
    Hub) ; auto-signé, d'une autre autorité ou sans CA pour le vérifier :
    l'état est dit, et un avertissement avec."""
    fx, runner, tx = _ready(tmp_path)
    pki = _Pki()
    ca = fx.parc / "HUB_base" / "certs" / "ca" / "ca.crt"
    if ca_du_parc:
        ca.parent.mkdir(parents=True)
        ca.write_bytes(pki.ca_pem)

    def cert_sync(cmd, kw):
        if _app_mark(cmd) == "restart:api":
            _write_cert(tx.app_dir, getattr(pki, cert))

    runner.before_call = cert_sync
    assert txmod.execute_app(tx) == 0
    assert tx.job["verdict"]["finalize"]["cert"] == attendu
    assert bool(_warnings(tx, "ssl/server.crt")) is avertit


def test_install_finalize_skips_the_restarts_for_an_http_app(tmp_path):
    """Une app qui sert en HTTP (``HTTPS_ENABLED=false`` : elle le déclare) n'a
    aucun certificat à recharger : ni relance, ni attente, ni avertissement
    — le coffre, lui, suit toujours."""
    fx, runner, tx = _ready(
        tmp_path, env_example="API_PORT=\nPOSTGRES_PASSWORD=change\nHTTPS_ENABLED=false\n")
    slept = []
    tx.sleep = slept.append
    assert txmod.execute_app(tx) == 0
    assert _app_marks(runner) == ["up"]
    assert tx.job["verdict"]["finalize"] == {"cert": "unknown", "coffre": "skipped"}
    assert tx.job["verdict"]["warnings"] == []
    assert slept == [proc._PROBE_INTERVAL] * 2        # la porte de la bascule, rien d'autre


def test_install_finalize_without_api_service_never_restarts(tmp_path):
    """App d'un autre gabarit, sans service ``api`` : la relance pour le
    certificat n'a pas de sens — aucun ``restart`` n'est lancé, un
    avertissement dit pourquoi, l'installation est réussie."""
    compose = helpers.APP_COMPOSE.replace("  api:\n", "  backend:\n")
    fx, runner, tx = _ready(tmp_path, compose=compose)
    assert txmod.execute_app(tx) == 0
    assert _app_marks(runner) == ["up"]
    assert tx.job["verdict"]["reason"] == "installed"
    assert any("api" in warning for warning in tx.job["verdict"]["warnings"])


def test_install_finalize_api_down_after_its_restart_is_a_warning(tmp_path, monkeypatch):
    """L'api ne revient pas après SA relance : l'installation n'est PAS
    annulée pour autant (le moteur ne défait jamais ce qu'il a réussi) —
    l'avertissement le dit, le job finit ``installed``, retour 0."""
    fx, runner, tx = _ready(tmp_path)
    calls = _forbid_rollback_app(monkeypatch)
    probes = []

    def probe(url, *, timeout=0.0):
        probes.append(url)
        # les 3 sondes saines de la porte de la bascule, plus rien après la relance
        return {"status": "healthy", "version": "4.11.0"} if len(probes) <= 3 else _unhealthy(url)

    tx.probe = probe
    assert txmod.execute_app(tx) == 0
    assert (tx.job["state"], tx.job["verdict"]["reason"]) == ("succeeded", "installed")
    assert _warnings(tx, "api", "relance")
    assert tx.app_dir.is_dir() and calls == []


def test_install_finalize_api_restart_failure_is_a_warning(tmp_path):
    fx, runner, tx = _ready(tmp_path)
    _fail_on(runner, "restart:api")
    assert txmod.execute_app(tx) == 0
    warnings = tx.job["verdict"]["warnings"]
    assert any("restart api" in warning and "install_finalize.log" in warning for warning in warnings)
    # la relance du frontend n'en dépend pas : elle a bien eu lieu
    assert _app_marks(runner)[-2:] == ["restart:api", "restart:frontend"]


def test_install_finalize_unexpected_error_in_the_restarts_keeps_the_coffre(
        tmp_path, monkeypatch):
    """Filet sur la relance : une erreur imprévue (ici de la sonde, à la porte
    de santé de l'api relancée) devient un avertissement — et le coffre,
    indépendant, est synchronisé quand même."""
    fx, runner, tx = _ready(tmp_path)
    monkeypatch.setattr(hub_state, "APPS_DIR", fx.parc / "APPS")
    monkeypatch.setattr(hub_state, "HUB_DIR", fx.parc / "HUB_base")
    monkeypatch.setattr(vm, "_backup_db", lambda vault, *, on_log=None: False)
    coffre = _coffre(tmp_path)
    monkeypatch.setattr(hub_state, "vault_path", lambda: coffre)
    base, probes = tx.probe, []

    def probe(url, *, timeout=0.0):
        probes.append(url)
        if len(probes) > 3:              # la porte de santé de l'api relancée
            raise RuntimeError("panne imprévue de la sonde")
        return base(url, timeout=timeout)

    tx.probe = probe
    assert txmod.execute_app(tx) == 0
    assert tx.job["verdict"]["finalize"]["coffre"] == "synced"
    assert _warnings(tx, "relance", "RuntimeError")
    assert not [entry for entry in _app_marks(runner) if entry == "restart:frontend"]


def test_install_finalize_unexpected_error_never_fails_the_install(tmp_path, monkeypatch):
    """Filet du moteur : la finalisation lève une erreur imprévue avant même
    de commencer (ici en journalisant son étape) — l'installation est réussie
    (l'app tourne), le verdict le dit avec un avertissement et un coffre non
    synchronisé."""
    fx, runner, tx = _ready(tmp_path)
    real_save = txmod._save

    def save(transaction, state, **fields):
        if fields.get("step") == "install_finalize":
            raise RuntimeError("panne imprévue de la finalisation")
        return real_save(transaction, state, **fields)

    monkeypatch.setattr(txmod, "_save", save)
    assert txmod.execute_app(tx) == 0
    assert (tx.job["state"], tx.job["verdict"]["reason"]) == ("succeeded", "installed")
    assert tx.job["verdict"]["finalize"] == {"cert": "unknown", "coffre": "failed"}
    assert len(tx.job["verdict"]["warnings"]) == 1
    assert "RuntimeError" in tx.job["verdict"]["warnings"][0]
    assert tx.app_dir.is_dir()


def test_install_finalize_pushes_the_installed_env_to_the_coffre(tmp_path, monkeypatch):
    """Un coffre que la clé locale déverrouille : la vraie sauvegarde part
    (docker en moins) et le ``.env`` de l'app qui vient d'être installée
    entre au coffre — sans qu'aucun de ses secrets ne finisse dans le
    journal du job."""
    fx, runner, tx = _ready(tmp_path)
    monkeypatch.setattr(hub_state, "APPS_DIR", fx.parc / "APPS")
    monkeypatch.setattr(hub_state, "HUB_DIR", fx.parc / "HUB_base")        # pas de Hub ici
    monkeypatch.setattr(vm, "_backup_db", lambda vault, *, on_log=None: False)   # docker exec
    coffre = _coffre(tmp_path)
    monkeypatch.setattr(hub_state, "vault_path", lambda: coffre)
    assert txmod.execute_app(tx) == 0
    assert tx.job["verdict"]["finalize"] == {"cert": "unknown", "coffre": "synced"}
    assert not _warnings(tx, "coffre")
    vault = Vault(coffre)
    assert vault.unlock_stored()
    live = env.parse_env((tx.app_dir / ".env").read_text(encoding="utf-8"))
    assert vault.get_entry("app:monapp")["POSTGRES_PASSWORD"] == live["POSTGRES_PASSWORD"]
    assert vault.get_entry("app:monapp")["API_PORT"] == "9101"
    for path in sorted(tx.job_dir.rglob("*")):
        if path.is_file():
            assert live["POSTGRES_PASSWORD"] not in path.read_text(
                encoding="utf-8", errors="replace"), path


def test_install_finalize_coffre_failure_keeps_installed(tmp_path, monkeypatch):
    fx, runner, tx = _ready(tmp_path)
    coffre = _coffre(tmp_path)
    monkeypatch.setattr(hub_state, "vault_path", lambda: coffre)

    def backup_all(self, *, on_log=None):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(vm.VaultManager, "backup_all", backup_all)
    assert txmod.execute_app(tx) == 0
    assert (tx.job["state"], tx.job["verdict"]["reason"]) == ("succeeded", "installed")
    assert tx.job["verdict"]["finalize"]["coffre"] == "failed"
    assert _warnings(tx, "coffre", "No space left on device", "hubctl vault backup")


def test_install_finalize_journals_its_outcome_under_its_step(tmp_path):
    """Le journal de l'étape existe et dit l'issue — le volet « journal » de
    l'UI (``logs/<étape>.log``) n'est jamais vide sur cette étape."""
    fx, runner, tx = _ready(tmp_path)
    assert txmod.execute_app(tx) == 0
    log = (tx.job_dir / "logs" / "install_finalize.log").read_text(encoding="utf-8")
    assert "certificat unknown" in log and "coffre skipped" in log
    assert "ssl/server.crt" in log                 # l'avertissement y est aussi

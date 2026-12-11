# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_tx — transaction d'app (``AppTx``) et préchecks d'app
(tâche 5 de la livraison 2 du plan « refonte du système de mise à jour »),
puis préparation d'un job app en mode mise à jour (tâche 6), transaction
complète (tâche 7 : approbation, point de restauration, bascule, santé,
succès) et retour arrière (tâche 8).

Contrats testés :
- ``BaseTx`` : les champs génériques de ``HubTx`` sont extraits sans changement
  — la livraison 1 construit toujours ``HubTx`` positionnellement, avec
  ``hub_dir``, ``meta_dir``, ``project`` et ``db_target()`` inchangés ;
- ``AppTx`` : l'identité (dossier réel, projet compose, slug) vient de la
  requête du job — jamais déduite du slug ; ``env`` = ``.env`` vivant (vide
  s'il est absent : installation) ; ``pg_service`` lu dans le compose ;
  ``db_target()`` par labels ; ``health_url()`` sur le port API du ``.env`` ;
- ``db_container`` : conteneur PostgreSQL résolu par les labels compose
  (projet + service) — son nom ne se déduit PAS du projet ;
- ``compose_images`` : ``{service: image:tag}`` des images réellement en
  service, en lecture stdlib quelle que soit la forme de la sortie de docker ;
- ``run_app_prechecks`` : refuse AVANT toute mutation (atelier, HEAD détaché,
  suivi sale, fichiers requis, slug) et ne bloque jamais sur du non-suivi ;
- ``prepare_app`` : même contrat que ``prepare`` (Hub) — rien de vivant n'est
  touché, le plan est figé sur disque, la préparation finit en
  ``awaiting_approval`` (ou ``succeeded`` : déjà à jour, ``dry_run`` ;
  ``blocked_host_step`` ; ``failed`` : identity, workshop, prechecks, disk,
  source, socle, build, image_missing). L'identité de la requête est validée
  en premier ; la source de l'app est celle de l'identité (JAMAIS l'URL du
  méta de ``update_source.json``), le PAT est le fichier hôte unique ; le
  socle du work space est checkout à la version du pin ``APP_SOCLE_VERSION``
  (résolue sur le ref FETCHÉ — une installation cliente n'a pas de branche
  locale), sa tête vivante sans pin et sans fetch réseau ; ses images manquantes
  sont construites localement, jamais pullées.
- tâches 7 et 8 (``execute_app``) : le plan gagne ``build_images`` et
  ``warnings`` ; le point de restauration ne re-marque que les services
  construits (postgres jamais) et dump la base ; la bascule contrôle l'app
  vivante AVANT la borne (ancestralité, porte de santé sondable), avance le
  dépôt vivant et relance le projet compose de l'identité sous ``stop`` puis
  ``up -d`` ; les valeurs décisionnelles du ``.env`` ne sont jamais réécrites ;
  après la borne, tout échec repasse par le retour arrière (base restaurée,
  ``.env``, dépôt, images) — jamais de « ✓ Rollback terminé » mensonger.

Les helpers de ce fichier (``_app_tx``, ``_unhealthy``, ``_track``,
``_set_env``, ``_set_pat``, ``_RecordingRunner``, ``_app_ready_to_approve``,
``_app_at_switch``, ``_app_docker``, ``_docker_failing``) sont réutilisés par
les tâches 7 à 9.
"""
import dataclasses
import errno
import json
import os
import shutil
import subprocess
import types
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hubctl_cli import engine_env as env
from hubctl_cli import engine_git as git
from hubctl_cli import engine_journal as jrn
from hubctl_cli import engine_proc as proc
from hubctl_cli import engine_tx as txmod
from hubctl_cli import park_checks as park
from hubctl_cli.tests import engine_helpers as helpers


# ── Helpers partagés (tâches 6 à 9) ──────────────────────────────────────────


def _unhealthy(url, *, timeout=0.0):
    """Sonde jamais saine : la porte de santé ne passe pas."""
    return {"status": "starting", "version": "0.0.0"}


def _app_tx(fx, runner, *, mode="update", job_id=None, values=None,
            probe=None, extra_request=None) -> txmod.AppTx:
    """AppTx de test sur la fixture (job existant ou neuf). Le job neuf porte
    la requête complète d'un job ``app`` : mode, identité de la fixture
    (dossier réel, projet compose, source, slug) et valeurs fournies."""
    if job_id is not None:
        job = jrn.read_job(fx.journal_root, job_id)
    else:
        identity = helpers.identity_request_of(fx)
        job = jrn.create_job(fx.journal_root, kind="app",
                             subject=identity["app_slug"],
                             request={"mode": mode, "identity": identity,
                                      "values": values or {},
                                      **(extra_request or {})})
    return txmod.AppTx(
        parc_root=fx.parc, state_root=fx.state_root, job=job, run=runner,
        probe=probe if probe is not None else _unhealthy,
        host_check=lambda *a, **k: [], budgets=proc.Budgets())


def _track(fx, name):
    """Pose un fichier de l'app dans l'index : suivi par git, non commité."""
    subprocess.run(["git", "-C", str(fx.app_dir), "add", "--", name],
                   check=True, capture_output=True, text=True)


# ── Helpers de la préparation (tâche 6, réutilisés par les tâches 7 à 9) ────


def _set_env(fx, values: dict) -> None:
    """Réécrit les clés données du ``.env`` vivant de l'app (les autres lignes
    restent à l'identique, mode 0600 conservé). Une valeur ``None`` RETIRE la
    clé — de quoi simuler un ``.env`` sans ``APP_SOCLE_VERSION``."""
    env_path = fx.app_dir / ".env"
    text = env_path.read_text(encoding="utf-8")
    for key, value in values.items():
        if value is None:
            text = "".join(line for line in text.splitlines(keepends=True)
                           if line.split("=", 1)[0].strip() != key)
    text = env.apply_values(text, {k: v for k, v in values.items() if v is not None})
    env_path.write_text(text, encoding="utf-8")
    os.chmod(env_path, 0o600)


def _set_pat(fx, pat: str) -> None:
    """Écrit le PAT de l'hôte (``<state_root>/update_source.pat``, 0600) — le
    fichier unique partagé par le méta et les apps."""
    fx.state_root.mkdir(parents=True, exist_ok=True)
    pat_path = fx.state_root / "update_source.pat"
    pat_path.write_text(f"{pat}\n", encoding="utf-8")
    os.chmod(pat_path, 0o600)


class _RecordingRunner(helpers.HybridRunner):
    """Exécuteur espion : le ``git`` VRAI exécuteur (les remotes de test sont
    des chemins locaux), docker factice ; chaque argv est de plus recopié dans
    la liste donnée à la construction (espion ``argv``, pattern livraison 1)."""

    def __init__(self, argv: list) -> None:
        super().__init__(script={"docker": _app_docker()})   # l'app est en service
        self.argv = argv

    def __call__(self, cmd, **kw):
        self.argv.append(list(cmd))
        return super().__call__(cmd, **kw)


def _git(*args: str, cwd) -> str:
    """Sortie dépouillée d'une commande git de test (échec = exception)."""
    result = subprocess.run(["git", *args], cwd=cwd, check=True,
                            capture_output=True, text=True)
    return result.stdout.strip()


def _first_git_fetch(runner) -> int:
    """Rang de la première commande ``git fetch`` enregistrée par l'exécuteur
    — le moment où le PAT de l'hôte est chargé."""
    return next(i for i, (c, _kw) in enumerate(runner.calls)
                if c[:2] == ["git", "fetch"])


# ── BaseTx : l'extraction ne change rien pour la livraison 1 ─────────────────


def test_hubtx_unchanged_fields(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    job = helpers.new_hub_job(fx)
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    # construction positionnelle, comme la livraison 1
    tx = txmod.HubTx(fx.parc, fx.state_root, job, runner, _unhealthy,
                     lambda *a, **k: [], proc.Budgets())
    assert issubclass(txmod.HubTx, txmod.BaseTx)
    assert isinstance(tx, txmod.BaseTx)
    assert [field.name for field in dataclasses.fields(txmod.HubTx)] == [
        "parc_root", "state_root", "job", "run", "probe", "host_check",
        "budgets", "sleep", "dry_run"]
    assert tx.sleep is time.sleep and tx.dry_run is False
    assert tx.hub_dir == fx.hub_dir and tx.meta_dir == fx.parc
    assert tx.project == "hub_base"
    # db_target() du Hub : fonction module de la livraison 1, inchangée
    assert txmod.db_target(tx) == ("hub-db", "hubadmin", "hub_auth")
    assert tx.journal_root == fx.journal_root
    assert tx.job_dir == fx.journal_root / job["id"]
    assert tx.work_dir == fx.state_root / "work" / job["id"]
    assert tx.log("switch") == fx.journal_root / job["id"] / "logs" / "switch.log"
    assert runner.calls == []                  # lectures seules : aucune commande


# ── AppTx : l'identité vient de la requête, jamais du slug ───────────────────


def test_apptx_reads_identity_from_request(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    tx = _app_tx(fx, helpers.HybridRunner(script={"docker": _app_docker()}))            # job avec request identité
    assert tx.app_dir == fx.app_dir and tx.project == "monapp"
    assert tx.env["POSTGRES_DB"] == "app_db"


def test_apptx_job_and_common_context(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    tx = _app_tx(fx, helpers.HybridRunner(script={"docker": _app_docker()}), values={"NEW_KEY": "x"})
    assert isinstance(tx, txmod.BaseTx) and tx.job["kind"] == "app"
    assert tx.identity == helpers.identity_request_of(fx)
    assert tx.job["subject"] == "monapp"
    assert tx.job["request"] == {"mode": "update",
                                 "identity": helpers.identity_request_of(fx),
                                 "values": {"NEW_KEY": "x"}}
    assert tx.socle_dir == fx.socle_dir == fx.parc / "HUBsocle"
    assert tx.journal_root == fx.journal_root
    assert tx.job_dir == fx.journal_root / tx.job["id"]
    assert tx.work_dir == fx.state_root / "work" / tx.job["id"]
    assert tx.log("build") == tx.job_dir / "logs" / "build.log"


def test_apptx_uses_real_folder_and_project_when_slug_diverges(tmp_path):
    """Dossier ≠ slug (cas réel du parc) : la transaction opère sur le VRAI
    dossier et le VRAI projet compose portés par l'identité — jamais sur un
    projet compose fantôme déduit du slug."""
    fx = helpers.make_app_parc(tmp_path, folder="dossier_app", slug="slug-app")
    tx = _app_tx(fx, helpers.HybridRunner(script={"docker": _app_docker()}))
    assert tx.app_dir == fx.app_dir == fx.parc / "APPS" / "dossier_app"
    assert tx.project == "dossier_app"
    assert tx.identity["app_slug"] == "slug-app"
    assert tx.job["subject"] == "slug-app"


def test_apptx_env_is_empty_without_live_file(tmp_path):
    """Mode installation : l'app n'existe pas encore en vivant."""
    fx = helpers.make_app_parc(tmp_path)
    tx = _app_tx(fx, helpers.HybridRunner(script={"docker": _app_docker()}), mode="install")
    (fx.app_dir / ".env").unlink()
    assert tx.env == {} and tx.job["request"]["mode"] == "install"


@pytest.mark.parametrize("image_line", [
    "image: postgres:15-alpine",
    'image: "postgres:16-bookworm"',
    "image: postgres   # l'image officielle du parc",
])
def test_apptx_pg_service_detected_from_compose(tmp_path, image_line):
    fx = helpers.make_app_parc(tmp_path)
    (fx.app_dir / "docker-compose.yml").write_text(
        "services:\n"
        "  cache:\n"
        "    image: redis:7-alpine\n"
        "  db:\n"
        "    " + image_line + "\n"
        "    environment:\n"
        "      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}\n"
        "  api:\n"
        "    build:\n"
        "      context: .\n"
        "    image: monapp-api   # un service construit peut avoir une image\n",
        encoding="utf-8")
    tx = _app_tx(fx, helpers.HybridRunner(script={"docker": _app_docker()}))
    assert tx.pg_service == "db"


@pytest.mark.parametrize("compose", [
    "services:\n  db:\n    image: mysql:8\n",     # pas de PostgreSQL
    None,                                        # compose absent (installation)
])
def test_apptx_pg_service_missing_is_a_db_error(tmp_path, compose):
    fx = helpers.make_app_parc(tmp_path)
    compose_path = fx.app_dir / "docker-compose.yml"
    if compose is None:
        compose_path.unlink()
    else:
        compose_path.write_text(compose, encoding="utf-8")
    tx = _app_tx(fx, helpers.HybridRunner(script={"docker": _app_docker()}))
    with pytest.raises(txmod.TxError) as excinfo:
        tx.pg_service
    assert excinfo.value.reason == "db"


def test_apptx_db_target_resolves_container_by_labels(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    runner = helpers.HybridRunner(stdout={"docker": "nom-reel-postgres\n"})
    tx = _app_tx(fx, runner)
    assert tx.db_target() == ("nom-reel-postgres", "app_user", "app_db")


def test_db_container_resolves_via_labels(tmp_path):
    """Le template pose ``container_name: ${APP_SLUG}-postgres`` : le nom réel
    ne se déduit PAS du projet — il est lu sur les labels compose."""
    fx = helpers.make_app_parc(tmp_path, folder="dossier_app", slug="slug-app")
    runner = helpers.HybridRunner(
        stdout={"docker": "slug-app-postgres\nslug-app-postgres-2\n"})
    tx = _app_tx(fx, runner)
    assert txmod.db_container(tx) == "slug-app-postgres"      # première ligne
    cmd, kwargs = runner.calls[0]
    assert cmd == ["docker", "ps",
                   "--filter", "label=com.docker.compose.project=dossier_app",
                   "--filter", "label=com.docker.compose.service=postgres",
                   "--format", "{{.Names}}"]
    assert kwargs["capture"] is True      # sans capture, run() ne rend pas stdout


@pytest.mark.parametrize("docker_result", [
    proc.CmdResult(returncode=1, timed_out=False),               # docker en échec
    proc.CmdResult(returncode=0, timed_out=False, stdout="\n"),  # aucun conteneur
])
def test_db_container_unresolved_is_a_db_error(tmp_path, docker_result):
    fx = helpers.make_app_parc(tmp_path)
    runner = helpers.HybridRunner(
        script={"docker": lambda cmd, kw: docker_result})
    tx = _app_tx(fx, runner)
    with pytest.raises(txmod.TxError) as excinfo:
        txmod.db_container(tx)
    assert excinfo.value.reason == "db"


def test_apptx_health_url_reads_api_port(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    tx = _app_tx(fx, helpers.HybridRunner(script={"docker": _app_docker()}))
    assert tx.health_url() == "http://127.0.0.1:9101/api/health"
    (fx.app_dir / ".env").write_text("APP_SLUG=monapp\nAPI_PORT=9202\n")
    assert tx.health_url() == "http://127.0.0.1:9202/api/health"


def test_apptx_health_url_without_api_port_fails_loudly(tmp_path):
    """Pas de port deviné : un ``.env`` sans ``API_PORT`` est un refus
    explicite, jamais une sonde sur un mauvais port."""
    fx = helpers.make_app_parc(tmp_path)
    tx = _app_tx(fx, helpers.HybridRunner(script={"docker": _app_docker()}))
    (fx.app_dir / ".env").write_text("APP_SLUG=monapp\n")
    with pytest.raises(txmod.TxError) as excinfo:
        tx.health_url()
    assert excinfo.value.reason == "identity"
    assert "API_PORT" in excinfo.value.detail


# ── compose_images : les images réellement en service ────────────────────────

# Une des formes que ``docker compose images --format json`` peut rendre :
# objet cléé par nom de conteneur (lue en défense ; la forme de v5.8.1,
# relevée sur une VM de recette, est le tableau d'objets ci-dessous). Ni
# « Service » ni « Image » à l'intérieur : le service se déduit du nom du
# conteneur et des services déclarés par le compose.
_COMPOSE_V5_IMAGES = """{
    "monapp-api": {
        "ID": "sha256:1111111111111111111111111111111111111111111111111111111111",
        "Repository": "monapp-api",
        "Tag": "latest",
        "Platform": {
            "architecture": "amd64",
            "os": "linux"
        },
        "Size": 123456789,
        "Created": "2026-12-01T10:00:00Z",
        "LastTagTime": "0001-01-01T00:00:00Z"
    },
    "monapp-frontend": {
        "ID": "sha256:2222",
        "Repository": "monapp-frontend",
        "Tag": "latest",
        "Platform": {
            "architecture": "amd64",
            "os": "linux"
        },
        "Size": 234567890,
        "Created": "2026-12-01T10:00:00Z",
        "LastTagTime": "0001-01-01T00:00:00Z"
    },
    "monapp-postgres": {
        "ID": "sha256:3333",
        "Repository": "postgres",
        "Tag": "15-alpine",
        "Platform": {
            "architecture": "amd64",
            "os": "linux"
        },
        "Size": 345678901,
        "Created": null,
        "LastTagTime": "0001-01-01T00:00:00Z"
    }
}
"""

_IMAGES_EXPECTED = {"api": "monapp-api:latest",
                    "frontend": "monapp-frontend:latest",
                    "postgres": "postgres:15-alpine"}


def _compose_images(fx, stdout, *, project="monapp", script=None):
    runner = helpers.HybridRunner(stdout={"docker": stdout},
                                  script=({"docker": script} if script else None))
    log_path = fx.parc.parent / "images.log"
    images = txmod.compose_images(runner, fx.app_dir, project,
                                  log_path=log_path)
    return runner, log_path, images


def test_compose_images_parses_json(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    runner, log_path, images = _compose_images(fx, _COMPOSE_V5_IMAGES)
    assert images == _IMAGES_EXPECTED
    cmd, kwargs = runner.calls[0]
    assert cmd == ["docker", "compose", "-p", "monapp", "images",
                   "--format", "json"]
    assert kwargs["cwd"] == fx.app_dir and kwargs["log_path"] == log_path
    assert kwargs["capture"] is True  # sans capture, run() ne rend pas stdout


# Sortie RÉELLE de ``docker compose -p testapp images --format json`` sur la
# VM de recette (Docker Compose v5.8.1, 08/12/2026), après le build de la
# nouvelle version dans l'espace de travail : les images des services
# construits ont perdu leur étiquette au profit des images neuves —
# ``Repository`` et ``Tag`` vides — et sont référencées par leur ``ID``.
_COMPOSE_V581_JSON = (
    '[{"ID":"sha256:c026df207bcefa3e39e6180fb639aaa34e33da2bc4d7fdb586647ae944a741b7",'
    '"ContainerName":"testapp-api","Repository":"","Tag":"","Platform":"unknown","Size":0},'
    '{"ID":"sha256:ab6dbb9b242296fc98f29d6b1912ae44c9f00cfde7314f593df754e5eea29e8e",'
    '"ContainerName":"testapp-frontend","Repository":"","Tag":"","Platform":"unknown","Size":0},'
    '{"ID":"71280c83ff4f237f613c69f706729310e1ab65f70f6c06824bc53ba6b7480875",'
    '"ContainerName":"testapp-postgres","Repository":"postgres","Tag":"15-alpine",'
    '"Platform":"linux/amd64","Size":416564364,'
    '"Created":"2026-11-18T21:33:45.131150152Z",'
    '"LastTagTime":"2026-12-08T00:54:53.770019072Z"}]\n')


def test_compose_images_reads_the_real_v581_output_after_a_build(tmp_path):
    """``--format '{{json .}}'`` est REFUSÉ par ``docker compose images`` —
    même sur Compose v5.8.1, la version du parc (« format value "{{json .}}"
    could not be parsed: parsing failed », code 1) : constaté sur le poste
    de dev ET sur la VM de recette du 08/12, où toute mise à jour d'app
    s'arrêtait en ``image_missing``. La forme mot-clé ``--format json`` rend
    un tableau d'objets ; après un build, l'image en service d'un service
    construit n'est plus étiquetée : elle est référencée par son ``ID``."""
    fx = helpers.make_app_parc(tmp_path, folder="testapp", slug="testapp")
    runner, _log_path, images = _compose_images(fx, _COMPOSE_V581_JSON,
                                                 project="testapp")
    assert runner.calls[0][0] == ["docker", "compose", "-p", "testapp",
                                  "images", "--format", "json"]
    assert images == {
        "api": "sha256:c026df207bcefa3e39e6180fb639aaa34e33da2bc4d7fdb586647ae944a741b7",
        "frontend": "sha256:ab6dbb9b242296fc98f29d6b1912ae44c9f00cfde7314f593df754e5eea29e8e",
        "postgres": "postgres:15-alpine"}


def test_compose_images_is_authoritative_over_declared_image(tmp_path):
    """Ce qui est en service fait foi — même si le compose déclare
    ``image:`` pour un service construit."""
    fx = helpers.make_app_parc(tmp_path)
    (fx.app_dir / "docker-compose.yml").write_text(
        helpers.APP_COMPOSE.replace(
            "      dockerfile: Dockerfile.backend\n",
            "      dockerfile: Dockerfile.backend\n"
            "    image: poulidor/socle-api:2.46.0\n"),
        encoding="utf-8")
    _runner, _log, images = _compose_images(fx, _COMPOSE_V5_IMAGES)
    assert images["api"] == "monapp-api:latest"


def test_compose_images_follows_the_identity_project(tmp_path):
    """Dossier ≠ slug : les conteneurs portent le slug (``container_name:`` du
    template), les images le projet compose du dossier — le service se
    reconnaît quand même."""
    fx = helpers.make_app_parc(tmp_path, folder="dossier_app", slug="slug-app")
    stdout = _COMPOSE_V5_IMAGES
    for service in ("api", "frontend", "postgres"):          # noms des conteneurs
        stdout = stdout.replace(f'"monapp-{service}": {{',
                                f'"slug-app-{service}": {{')
    for service in ("api", "frontend"):                      # dépôts des images
        stdout = stdout.replace(f'"monapp-{service}"',
                                f'"dossier_app-{service}"')
    _runner, _log, images = _compose_images(fx, stdout, project="dossier_app")
    assert images == {"api": "dossier_app-api:latest",
                      "frontend": "dossier_app-frontend:latest",
                      "postgres": "postgres:15-alpine"}


@pytest.mark.parametrize("stdout", [
    # ``--format json`` (compose v5) : un seul tableau, une ligne, conteneur
    # dans « ContainerName »
    '[{"ID":"sha256:1","ContainerName":"monapp-api","Repository":"monapp-api",'
    '"Tag":"latest","Platform":"linux/amd64","Size":1},'
    '{"ID":"sha256:3","ContainerName":"monapp-postgres","Repository":"postgres",'
    '"Tag":"15-alpine","Platform":"linux/amd64","Size":2}]\n',
    # anciennes versions : un objet JSON par ligne, service donné par docker
    '{"Container":"monapp-api","Repository":"monapp-api","Tag":"latest",'
    '"Service":"api","Size":"123MB"}\n'
    '{"Container":"monapp-postgres","Repository":"postgres","Tag":"15-alpine",'
    '"Service":"postgres","Size":"400MB"}\n',
    # idem, objets concaténés sans séparateur
    '{"Container":"monapp-api","Repository":"monapp-api","Tag":"latest",'
    '"Service":"api"}'
    '{"Container":"monapp-postgres","Repository":"postgres","Tag":"15-alpine",'
    '"Service":"postgres"}',
    # conteneurs à réplique (nommage compose par défaut <projet>-<service>-<n>)
    '[{"ContainerName":"monapp-api-1","Repository":"monapp-api","Tag":"latest"},'
    '{"ContainerName":"monapp-postgres-1","Repository":"postgres",'
    '"Tag":"15-alpine"}]',
], ids=["tableau", "json-lines", "concaténés", "répliques"])
def test_compose_images_accepts_other_output_shapes(tmp_path, stdout):
    fx = helpers.make_app_parc(tmp_path)
    _runner, _log, images = _compose_images(fx, stdout)
    assert images == {"api": "monapp-api:latest", "postgres": "postgres:15-alpine"}


def test_compose_images_keeps_container_name_when_service_unknown(tmp_path):
    """Un ``container_name:`` hors convention ne perd pas son image : elle
    reste rapportée sous le nom du conteneur."""
    fx = helpers.make_app_parc(tmp_path)
    stdout = ('{"base-de-donnees": {"ID": "sha256:3", "Repository": "postgres",'
              '"Tag": "15-alpine"}}')
    _runner, _log, images = _compose_images(fx, stdout)
    assert images == {"base-de-donnees": "postgres:15-alpine"}


def test_compose_images_names_untagged_image_by_its_id(tmp_path):
    """Après un build, l'image de l'ancien conteneur perd son étiquette
    (compose la montre ``<none>``) : sa seule référence exacte est son ID —
    jamais un ``:latest``, qui désignerait alors l'image NEUVE."""
    fx = helpers.make_app_parc(tmp_path)
    stdout = json.dumps({
        "monapp-api": {"ID": "sha256:abc123", "Repository": "", "Tag": "",
                       "Size": 1},
        "monapp-frontend": {"ID": "sha256:def456",
                            "Repository": "monapp-frontend", "Tag": "latest",
                            "Size": 2},
    })
    _runner, _log, images = _compose_images(fx, stdout)
    assert images == {"api": "sha256:abc123",
                      "frontend": "monapp-frontend:latest"}


def test_compose_images_empty_project_is_empty(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    _runner, _log, images = _compose_images(fx, "")
    assert images == {}


@pytest.mark.parametrize("docker_result", [
    proc.CmdResult(returncode=1, timed_out=False),       # compose en échec
    proc.CmdResult(returncode=0, timed_out=False, stdout="pas du JSON\n"),
])
def test_compose_images_unusable_output_is_an_images_error(tmp_path,
                                                            docker_result):
    fx = helpers.make_app_parc(tmp_path)
    with pytest.raises(txmod.TxError) as excinfo:
        _compose_images(fx, "", script=lambda cmd, kw: docker_result)
    assert excinfo.value.reason == "images"


# ── Préchecks d'app : refuser AVANT toute mutation ───────────────────────────


def test_run_app_prechecks_clean_app_has_no_problem(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    findings = park.run_app_prechecks(fx.app_dir, fx.parc)
    assert findings and all(f.ok for f in findings), findings
    assert {f.check for f in findings} == {"app.branch", "app.clean",
                                           "app.files", "app.slug"}


def test_workshop_marker_blocks_before_any_mutation(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    (fx.app_dir / ".workshop.env").write_text("X=1\n")
    findings = park.run_app_prechecks(fx.app_dir, fx.parc)
    blocked = [f for f in findings if not f.ok]
    assert any("atelier" in f.detail.lower() for f in blocked)
    assert any("atelier" in (f.remedy or "").lower() for f in blocked)
    assert [f.check for f in blocked] == ["app.workshop"]
    assert (fx.app_dir / ".workshop.env").read_text() == "X=1\n"   # rien touché


def test_run_app_prechecks_dirty_tracked_blocks_and_untracked_passes(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    (fx.app_dir / "opencode.json").write_text("{}\n")
    _track(fx, "opencode.json")                   # modifié + suivi
    (fx.app_dir / "DATA").mkdir()
    (fx.app_dir / "DATA" / "export.csv").write_text("x")
    findings = park.run_app_prechecks(fx.app_dir, fx.parc)
    problems = [f for f in findings if not f.ok]
    assert problems                               # exactement le blocage suivi
    assert [f.check for f in problems] == ["app.clean"]
    assert "opencode.json" in problems[0].detail


# ── Tâche 6 : préparation d'un job app (update) ──────────────────────────────


def test_app_prepare_builds_plan_without_touching_live_tree(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    plan = txmod.prepare_app(tx)
    assert (plan["from_version"], plan["to_version"]) == ("4.10.0", "4.11.0")
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"      # vivant intact
    assert plan["socle"] == {"pin": "2.46.0", "resolved": True}
    assert tx.job["state"] == "awaiting_approval"
    build = [c for c, _ in runner.calls if c[:2] == ["docker", "compose"] and "build" in c]
    assert build and "-p" in build[0] and "monapp" in build[0]


def test_app_prepare_already_up_to_date(tmp_path):
    fx = helpers.make_app_parc(tmp_path)                                  # pas de release
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    plan = txmod.prepare_app(tx)
    assert plan["already_up_to_date"] is True
    assert tx.job["state"] == "succeeded"
    assert tx.job["verdict"]["reason"] == "already_up_to_date"
    assert (plan["from_version"], plan["to_version"]) == ("4.10.0", "4.10.0")
    assert plan["target_sha"] == helpers.app_head(fx)
    assert not [c for c, _ in runner.calls if c[0] == "docker"]          # rien à construire
    assert not tx.work_dir.exists()                                      # aucun espace de travail


def test_app_pin_unresolvable_fails_with_remedy(tmp_path):
    # Une release est publiée : sans elle l'app est « déjà à jour » et le
    # court-circuit (avant l'étape socle, cf. ordre du plan) s'appliquerait.
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    _set_env(fx, {"APP_SOCLE_VERSION": "0.0.0"})
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "socle"
    assert "hubctl socle build" in (tx.job["verdict"]["remedy"] or "")
    # le pin a été cherché dans l'historique FETCHÉ de la source du socle
    assert [c for c, kw in runner.calls
            if c[:2] == ["git", "fetch"] and kw.get("cwd") == fx.socle_dir]
    assert "0.0.0" in tx.job["verdict"]["detail"]
    # rien de vivant n'a bougé : ni work space, ni build, ni écriture
    assert not tx.work_dir.exists()
    assert not [c for c, _ in runner.calls if c[0] == "docker"]
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert tx.job["step"] == "socle"


def test_app_job_never_leaks_pat(tmp_path):
    fx = helpers.make_app_parc(tmp_path, folder="prive", slug="prive")
    _set_pat(fx, "ghpXYZ123")                                             # update_source.pat
    calls = []
    runner = _RecordingRunner(calls)                                      # vrai git, espion argv
    tx = _app_tx(fx, runner)
    txmod.prepare_app(tx)
    assert all("ghpXYZ123" not in " ".join(c) for c in calls)
    job_text = (tx.job_dir / "job.json").read_text()
    assert "ghpXYZ123" not in job_text
    # le job s'est terminé proprement (déjà à jour : un seul fetch, celui de
    # l'app), et le PAT a bien servi : en-tête par commande, jamais en clair
    assert tx.job["state"] == "succeeded" and calls, "la préparation a tourné"
    fetches = [kw for c, kw in runner.calls if c[:2] == ["git", "fetch"]]
    assert len(fetches) == 1
    assert fetches[0]["env"]["GIT_CONFIG_KEY_0"] == "http.extraheader"
    assert all("ghpXYZ123" not in str(v) for _c, kw in runner.calls
               for v in (kw.get("env") or {}).values())             # jamais en clair
    # aucun fichier du job (journal, événements, journaux de commandes) ne le porte
    for path in sorted(tx.job_dir.rglob("*")):
        if path.is_file():
            assert "ghpXYZ123" not in path.read_text(encoding="utf-8",
                                                     errors="replace"), path


def test_app_prepare_redacts_pat_on_every_command(tmp_path):
    """Règle 6 : TOUTE commande git ou docker postérieure au chargement du PAT
    passe ``secrets=(pat,)`` à l'exécuteur — y compris celles que lancent
    ``engine_git`` (fetch, rev-parse, worktree) et ``compose_images``."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    _set_pat(fx, "ghpXYZ123")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx)["already_up_to_date"] is False
    first_fetch = _first_git_fetch(runner)
    commands = [(c, kw) for c, kw in runner.calls[first_fetch:]
                if c[0] in ("git", "docker")]
    assert any(c[0] == "docker" for c, _kw in commands)
    assert all(kw.get("secrets") == ("ghpXYZ123",) for _c, kw in commands)
    # avant le chargement du PAT, la seule commande est la lecture de branche
    # de la validation d'identité : locale, sans PAT dans l'environnement
    assert [c for c, _kw in runner.calls[:first_fetch]] == [
        ["git", "rev-parse", "--abbrev-ref", "HEAD"]]
    assert all("GIT_CONFIG_" not in str(kw.get("env") or {})
               for _c, kw in runner.calls[:first_fetch])


def test_app_prepare_failure_releases_workspace_with_redacted_runner(tmp_path):
    """Même en échec, la libération du work space (``git worktree remove`` /
    ``prune``) passe par l'exécuteur rédigeant : aucune commande git ou docker
    du job n'échappe à la règle."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    _set_pat(fx, "ghpXYZ123")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})   # l'app est en service
    _docker_failing(runner, lambda cmd: cmd[:2] == ["docker", "compose"] and "build" in cmd)
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["verdict"]["reason"] == "build"
    release = [c for c, _kw in runner.calls if "worktree" in c]
    assert release and not tx.work_dir.exists()
    assert all(kw.get("secrets") == ("ghpXYZ123",)
               for _c, kw in runner.calls[_first_git_fetch(runner):]
               if _c[0] in ("git", "docker"))


def test_app_prepare_workshop_refused_before_any_mutation(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    (fx.app_dir / ".workshop.env").write_text("WS_PROJECT=monapp-ws\n")
    head, env_before = helpers.app_head(fx), (fx.app_dir / ".env").read_bytes()
    env_mtime = (fx.app_dir / ".env").stat().st_mtime_ns
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "workshop"
    assert "atelier" in (tx.job["verdict"]["detail"].lower())
    assert "atelier" in (tx.job["verdict"]["remedy"] or "")
    assert tx.job["step"] == "prechecks"
    # aucun docker, même pas de fetch : la seule commande est la lecture de
    # branche de la validation d'identité
    assert [c for c, _kw in runner.calls] == [["git", "rev-parse", "--abbrev-ref", "HEAD"]]
    # rien de vivant n'a bougé : arbre, HEAD, .env (contenu et date), marqueur
    assert helpers.app_head(fx) == head
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert (fx.app_dir / ".env").read_bytes() == env_before
    assert (fx.app_dir / ".env").stat().st_mtime_ns == env_mtime
    assert (fx.app_dir / ".workshop.env").read_text() == "WS_PROJECT=monapp-ws\n"
    assert not tx.work_dir.exists()
    assert tx.job["plan"] is None


def test_app_prepare_identity_missing_folder_fails(tmp_path):
    """Le dossier de l'app disparaît entre la soumission et l'exécution : le
    moteur refuse au moindre doute, sans lancer la moindre commande."""
    fx = helpers.make_app_parc(tmp_path)
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    shutil.rmtree(fx.app_dir)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "identity"
    assert tx.job["verdict"]["remedy"]                   # le remède de l'erreur
    assert "monapp" in tx.job["verdict"]["detail"]
    assert tx.job["step"] == "identity" and tx.job["plan"] is None
    assert runner.calls == []                            # rien n'a été lancé
    assert not tx.work_dir.exists()


def test_app_prepare_identity_mismatch_fails_before_any_command(tmp_path):
    """Le ``.env`` vivant ne déclare plus le slug de la requête (identité
    périmée ou falsifiée) : refus en raison ``identity``, avant tout ``git
    fetch`` et tout ``docker``."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    head = helpers.app_head(fx)
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    _set_env(fx, {"APP_SLUG": "autre-app"})              # diverge de la requête
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "identity"
    assert tx.job["verdict"]["remedy"]
    assert not [c for c, _kw in runner.calls if c[:2] == ["git", "fetch"]]
    assert not [c for c, _kw in runner.calls if c[0] == "docker"]
    assert tx.job["plan"] is None and not tx.work_dir.exists()
    assert helpers.app_head(fx) == head                  # rien n'a bougé
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_prepare_request_without_identity_fails_identity(tmp_path):
    """Un job ``app`` à requête incomplète (soumission hors CLI) finit en
    ``failed`` raison ``identity`` — jamais en ``KeyError`` : rien n'est lu
    dans le dossier de l'app avant la validation."""
    fx = helpers.make_app_parc(tmp_path)
    job = jrn.create_job(fx.journal_root, kind="app", subject="monapp",
                         request={"mode": "update"})
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner, job_id=job["id"])
    assert tx.identity == {}
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "identity"
    assert "incomplète" in tx.job["verdict"]["detail"]
    assert tx.job["verdict"]["remedy"] and runner.calls == []


def test_app_prepare_missing_remote_fails(tmp_path):
    """L'identité ne porte pas d'URL de source (app sans remote) : refus en
    raison ``identity``. L'URL du MÉTA (``update_source.json``) ne sert
    JAMAIS d'app — elle ne doit apparaître dans aucune commande."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    fx.state_root.mkdir(parents=True, exist_ok=True)
    meta_url = str(tmp_path / "remote" / "meta.git")
    (fx.state_root / "update_source.json").write_text(
        json.dumps({"url": meta_url}), encoding="utf-8")
    identity = helpers.identity_request_of(fx)
    identity["remote_url"] = None
    job = jrn.create_job(fx.journal_root, kind="app",
                         subject=identity["app_slug"],
                         request={"mode": "update", "identity": identity,
                                  "values": {}})
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner, job_id=job["id"])
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "identity"
    assert tx.job["verdict"]["remedy"]
    assert "remote_url" in tx.job["verdict"]["detail"]
    assert not [c for c, _kw in runner.calls if "fetch" in c]
    assert not [c for c, _kw in runner.calls if c[0] == "docker"]
    assert not any(meta_url in " ".join(c) for c, _kw in runner.calls)
    assert not tx.work_dir.exists() and tx.job["step"] == "fetch"


def test_app_prepare_refuses_source_url_with_embedded_credentials(tmp_path):
    """Hors brief, contrainte globale « PAT jamais en argv » : une URL de
    source portant des identifiants incorporés partirait telle quelle dans
    l'``argv`` du fetch. Refus en raison ``identity``, avant toute commande —
    le PAT n'a qu'un lieu, le fichier hôte."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    identity = {**helpers.identity_request_of(fx),
                "remote_url": "https://compte:jeton-fictif@forge.example/org/app.git"}
    job = jrn.create_job(fx.journal_root, kind="app", subject=identity["app_slug"],
                         request={"mode": "update", "identity": helpers.identity_request_of(fx),
                                  "values": {}})
    # Première ligne de défense : la garde du journal (tâche 10) refuse déjà
    # une telle URL à la création. Ce test éprouve la SECONDE — le moteur
    # lui-même — sur un job.json écrit avant cette garde (job repris après
    # mise à jour du démon), réécrit ici avec l'écrivain atomique du journal.
    job["request"]["identity"] = identity
    jrn.write_json_atomic(jrn.job_dir(fx.journal_root, job["id"]) / "job.json", job)
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner, job_id=job["id"])
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "identity"
    assert "identifiants" in tx.job["verdict"]["detail"]
    assert "update_source.pat" in (tx.job["verdict"]["remedy"] or "")
    assert not [c for c, _kw in runner.calls if "fetch" in c]
    assert all("jeton-fictif" not in " ".join(c) for c, _kw in runner.calls)
    assert not tx.work_dir.exists() and tx.job["plan"] is None


def test_dry_run_app_releases_workspace(tmp_path):
    """``dry_run`` : la préparation va au bout (build compris), rien n'est
    appliqué — le job finit ``succeeded``/``dry_run`` et l'espace de travail
    est purgé, worktrees des DEUX dépôts vivants retirés."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    head = helpers.app_head(fx)
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = dataclasses.replace(_app_tx(fx, runner), dry_run=True)
    plan = txmod.prepare_app(tx)
    assert plan["already_up_to_date"] is False
    assert tx.job["state"] == "succeeded" and tx.job["verdict"]["reason"] == "dry_run"
    assert not tx.work_dir.exists()                      # espace de travail purgé
    for repo in (fx.app_dir, fx.socle_dir):              # plus aucune entrée de worktree
        listing = _git("worktree", "list", "--porcelain", cwd=repo)
        assert str(tx.work_dir) not in listing
    assert "build" in " ".join(" ".join(c) for c, _kw in runner.calls)   # simulation complète
    assert helpers.app_head(fx) == head                  # le vivant n'a pas bougé
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert json.loads((tx.job_dir / "plan.json").read_text(encoding="utf-8")) == plan


def test_app_env_final_aligns_app_version_on_target(tmp_path):
    """``make sync-env`` alignait ``APP_VERSION`` (argument de build de l'api
    et du frontend) sur ``VERSION`` avant chaque build. Le moteur, qui ne
    rejoue pas ``sync-env``, écrit cet alignement dans le ``.env`` final :
    la version cuite au build est celle de la cible — sinon les images
    portent l'ancien numéro et la porte de santé compare des versions
    différentes (faux échec, retour arrière). Le ``.env`` vivant n'est pas
    écrit pendant la préparation."""
    fx = helpers.make_app_parc(tmp_path)
    _set_env(fx, {"APP_VERSION": "4.10.0"})
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is not None, tx.job.get("verdict")
    work_env = env.parse_env(
        (tx.work_dir / "APPS" / "monapp" / ".env").read_text(encoding="utf-8"))
    assert work_env["APP_VERSION"] == "4.11.0"
    live = env.parse_env((fx.app_dir / ".env").read_text(encoding="utf-8"))
    assert live["APP_VERSION"] == "4.10.0"


def test_app_env_merge_preserves_decisional_values(tmp_path):
    """Le ``.env`` du work space part du ``.env`` vivant (valeurs
    décisionnelles intactes : secrets, ports, slug, pin, hôte, sous-réseau),
    ajoute les nouvelles clés de l'``.env.example`` cible et reçoit les valeurs
    décisionnelles fournies par l'appelant. Le ``.env`` vivant n'est jamais
    écrit pendant la préparation."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    live_before = (fx.app_dir / ".env").read_bytes()
    live_mtime = (fx.app_dir / ".env").stat().st_mtime_ns
    live_values = env.parse_env(live_before.decode("utf-8"))
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner, values={"NEW_KEY": "choix-decisionnel"})
    plan = txmod.prepare_app(tx)
    work_env = tx.work_dir / "APPS" / "monapp" / ".env"
    text = work_env.read_text(encoding="utf-8")
    values = env.parse_env(text)
    assert "POSTGRES_PASSWORD=secret" in text and "API_PORT=9101" in text
    assert "APP_SLUG=monapp" in text and "APP_SOCLE_VERSION=2.46.0" in text
    assert values["POSTGRES_DB"] == "app_db" and values["FRONTEND_PORT"] == "4201"
    assert "NEW_KEY=choix-decisionnel" in text          # nouvelle clé, valeur fournie
    assert plan["env"]["added"] == ["NEW_KEY"]
    assert plan["env"]["missing_required"] == []
    assert "APP_SLUG" in plan["env"]["removed"]         # signalée (absente de l'exemple)…
    assert "APP_SLUG=monapp" in text                   # …mais jamais perdue
    # aucune valeur vivante n'a changé (décisionnelles comprises : hôte du Hub,
    # sous-réseau, base, utilisateur, ports)
    assert {k: v for k, v in values.items() if k != "NEW_KEY"} == live_values
    assert os.stat(work_env).st_mode & 0o777 == 0o600
    # le .env vivant n'est JAMAIS écrit pendant la préparation
    assert (fx.app_dir / ".env").read_bytes() == live_before
    assert (fx.app_dir / ".env").stat().st_mtime_ns == live_mtime


def test_app_env_without_values_keeps_example_defaults(tmp_path):
    """Sans valeur fournie, une nouvelle clé de l'exemple arrive avec SA
    valeur ; une variable obligatoire (``${VAR:?}``) du compose cible encore
    vide est listée pour l'approbation — jamais un démarrage qui échoue."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(
        fx, "4.11.0", env_example="API_PORT=\nPOSTGRES_PASSWORD=change\nNEW_KEY=etat initial\n",
        compose=helpers.APP_COMPOSE.replace(
            "      - POSTGRES_DB=${POSTGRES_DB}\n",
            "      - POSTGRES_DB=${POSTGRES_DB}\n"
            "      - BRAND_NEW: ${BRAND_NEW:?réponse attendue à l'approbation}\n"))
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    plan = txmod.prepare_app(tx)
    assert plan["env"]["missing_required"] == ["BRAND_NEW"]
    assert tx.job["state"] == "awaiting_approval"        # demandée à l'approbation
    work_env = tx.work_dir / "APPS" / "monapp" / ".env"
    values = env.parse_env(work_env.read_text(encoding="utf-8"))
    assert values["NEW_KEY"] == "etat initial" and values["POSTGRES_PASSWORD"] == "secret"
    assert "BRAND_NEW" not in values


# ── Tâche 6 : le socle au pin — images locales, checkout du work space ──────


def _publish_socle_release(fx, version: str) -> str:
    """Commite une release sur ``main`` du dépôt nu du socle et retourne son
    SHA ; le checkout vivant du parc reste en arrière."""
    socle_src = helpers._scratch(fx, "socle")
    (socle_src / "VERSION").write_text(f"{version}\n")
    _git("add", "-A", cwd=socle_src)
    _git("commit", "-m", f"socle {version}", cwd=socle_src)
    _git("push", "origin", "main", cwd=socle_src)
    return _git("rev-parse", "HEAD", cwd=socle_src)


def _socle_image_inspects(runner) -> list[str]:
    """Tags ``poulidor/socle-*`` contrôlés par ``docker image inspect``."""
    return [c[3] for c, _kw in runner.calls
            if c[:3] == ["docker", "image", "inspect"]
            and c[3].startswith("poulidor/socle-")]


def test_app_prepare_builds_missing_socle_image(tmp_path):
    """Image de base du socle absente au pin : construite LOCALEMENT depuis le
    work space ``HUBsocle/`` (jamais pullée — offline-first), AVANT le build
    de l'app ; celles qui existent ne sont pas rebâties."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")

    runner = helpers.HybridRunner(script={"docker": _app_docker()})   # l'app est en service
    _docker_failing(runner, lambda cmd: cmd[1:3] == ["image", "inspect"]
                    and cmd[3] == "poulidor/socle-api:2.46.0")   # l'image api manque
    tx = _app_tx(fx, runner)
    plan = txmod.prepare_app(tx)
    assert plan["socle"] == {"pin": "2.46.0", "resolved": True}
    assert tx.job["state"] == "awaiting_approval"
    assert _socle_image_inspects(runner) == [
        "poulidor/socle-api:2.46.0", "poulidor/socle-web:2.46.0"]
    builds = [(c, kw) for c, kw in runner.calls if c[:2] == ["docker", "build"]]
    assert len(builds) == 1                               # la web existe : pas de build
    command, kw = builds[0]
    assert command == ["docker", "build", "-f", "images/api/Dockerfile",
                       "--build-arg", "SOCLE_VERSION=2.46.0",
                       "-t", "poulidor/socle-api:2.46.0", "."]
    assert kw["cwd"] == tx.work_dir / "HUBsocle"          # depuis le work space, au pin
    assert (kw["cwd"] / "VERSION").read_text().strip() == "2.46.0"
    assert kw["timeout"] == proc.Budgets().build and kw["secrets"] == ()
    # les images du socle sont garanties AVANT le build de l'app
    order = ["socle" if c[1] == "build" else "app"
             for c, _kw in runner.calls
             if c[1] == "build" or (c[:2] == ["docker", "compose"] and "build" in c)]
    assert order == ["socle", "app"]


def test_app_prepare_builds_every_missing_socle_image(tmp_path):
    """Deux images manquantes → deux builds locaux, dans l'ordre du socle."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})   # l'app est en service
    _docker_failing_all(runner, lambda cmd: cmd[1:3] == ["image", "inspect"]
                        and cmd[3].startswith("poulidor/socle-"))   # les deux manquent
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx)["already_up_to_date"] is False
    builds = [c for c, _kw in runner.calls if c[:2] == ["docker", "build"]]
    assert [c[c.index("-t") + 1] for c in builds] == [
        "poulidor/socle-api:2.46.0", "poulidor/socle-web:2.46.0"]


def test_app_prepare_existing_socle_images_are_not_rebuilt(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx)["socle"] == {"pin": "2.46.0", "resolved": True}
    assert _socle_image_inspects(runner) == [
        "poulidor/socle-api:2.46.0", "poulidor/socle-web:2.46.0"]
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "build"]]
    assert not [c for c, _kw in runner.calls if "pull" in c]           # offline-first


def test_app_prepare_socle_image_build_failure_fails_closed(tmp_path):
    """Le build local d'une image du socle échoue : refus fermé AVANT le
    build de l'app (qui irait sinon chercher l'image ailleurs), remède
    ``./hubctl socle build`` — jamais un avertissement sans suite."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")

    runner = helpers.HybridRunner(script={"docker": _app_docker()})   # l'app est en service
    _docker_failing(runner, lambda cmd: cmd[1] == "build")             # le build local échoue
    _docker_failing(runner, lambda cmd: cmd[1:3] == ["image", "inspect"]
                    and cmd[3] == "poulidor/socle-web:2.46.0")         # l'image web manque
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "image_missing"
    assert "poulidor/socle-web:2.46.0" in tx.job["verdict"]["detail"]
    assert "hubctl socle build" in (tx.job["verdict"]["remedy"] or "")
    # l'app n'est pas bâtie : sans ses images de base, son build est sans objet
    # (la seule commande compose est la lecture des images en service)
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]
                and "images" not in c]
    assert not tx.work_dir.exists() and tx.job["plan"] is None
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_prepare_without_pin_uses_live_socle_head(tmp_path):
    """Sans ``APP_SOCLE_VERSION`` (app héritée, fork sans socle) : la tête du
    socle VIVANT, sans fetch réseau — même si la source du socle a avancé
    (ruling T6). Aucune image de socle n'est contrôlée : sa version n'est pas
    connue."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    socle_head = _git("rev-parse", "HEAD", cwd=fx.socle_dir)
    _publish_socle_release(fx, "2.47.0")                 # la source avance…
    _set_env(fx, {"APP_SOCLE_VERSION": None})            # …et plus de pin
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    plan = txmod.prepare_app(tx)
    assert plan["socle"] == {"pin": None, "resolved": True}
    assert tx.job["state"] == "awaiting_approval"
    # …mais le socle n'est pas fetché : un seul fetch, celui de l'app
    fetches = [(c, kw) for c, kw in runner.calls if c[:2] == ["git", "fetch"]]
    assert len(fetches) == 1 and fetches[0][1]["cwd"] == fx.app_dir
    work_socle = tx.work_dir / "HUBsocle"
    assert (work_socle / "VERSION").read_text().strip() == "2.46.0"
    assert _git("rev-parse", "HEAD", cwd=work_socle) == socle_head
    assert _git("rev-parse", "HEAD", cwd=fx.socle_dir) == socle_head   # vivant intact
    assert _socle_image_inspects(runner) == []
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "build"]]


def test_app_prepare_resolves_pin_on_fetched_ref(tmp_path):
    """Installation cliente : le socle vivant est en HEAD détaché, SANS
    branche locale ``main``, et la version épinglée n'y est pas encore — elle
    arrive par le fetch et se résout sur ``refs/remotes/engine/main``."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    new_sha = _publish_socle_release(fx, "2.47.0")
    _git("checkout", "--detach", cwd=fx.socle_dir)
    _git("branch", "-D", "main", cwd=fx.socle_dir)       # plus de « main » local
    assert "main" not in _git("branch", "--list", cwd=fx.socle_dir)
    _set_env(fx, {"APP_SOCLE_VERSION": "2.47.0"})
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    plan = txmod.prepare_app(tx)
    assert plan["socle"] == {"pin": "2.47.0", "resolved": True}
    assert tx.job["state"] == "awaiting_approval"
    # le socle a été fetché par URL explicite (l'origin de son checkout vivant)
    fetches = [c for c, kw in runner.calls
               if c[:2] == ["git", "fetch"] and kw.get("cwd") == fx.socle_dir]
    assert len(fetches) == 1 and str(fx.remote_socle) in fetches[0]
    assert fetches[0][-1] == "+refs/heads/main:refs/remotes/engine/main"
    work_socle = tx.work_dir / "HUBsocle"
    assert (work_socle / "VERSION").read_text().strip() == "2.47.0"
    assert _git("rev-parse", "HEAD", cwd=work_socle) == new_sha
    assert _socle_image_inspects(runner) == [
        "poulidor/socle-api:2.47.0", "poulidor/socle-web:2.47.0"]
    # le socle vivant reste détaché à son commit d'origine
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=fx.socle_dir) == "HEAD"
    assert (fx.socle_dir / "VERSION").read_text().strip() == "2.46.0"


@pytest.mark.parametrize("pin", ["2.46.0", None], ids=["avec-pin", "sans-pin"])
def test_app_prepare_without_socle_checkout_fails_socle(tmp_path, pin):
    """Le checkout ``HUBsocle`` a disparu du parc : le work space ne peut pas
    reproduire la forme du parc (``HUBsocle/`` à côté de l'app) — refus en
    raison ``socle``, avec ou sans pin, avant tout build."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    shutil.rmtree(fx.socle_dir)
    if pin is None:
        _set_env(fx, {"APP_SOCLE_VERSION": None})
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "socle"
    assert "HUBsocle" in tx.job["verdict"]["detail"]
    assert "submodule update" in (tx.job["verdict"]["remedy"] or "")
    assert not [c for c, _kw in runner.calls if c[0] == "docker"]
    assert not tx.work_dir.exists() and tx.job["plan"] is None


def test_app_prepare_compose_images_unreadable_fails_image_missing(tmp_path):
    """La lecture des images en service du projet échoue (sortie de docker
    illisible) : refus fermé, en raison ``image_missing`` — sans elles, le
    point de restauration n'aurait rien à marquer pour le retour arrière."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(stdout={"docker": "pas du JSON\n"})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "image_missing"
    assert "images en service" in tx.job["verdict"]["detail"]
    assert "images.log" in (tx.job["verdict"]["remedy"] or "")   # vers le journal de l'étape
    assert not tx.work_dir.exists() and tx.job["plan"] is None
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_prepare_host_step_blocks_after_build(tmp_path):
    """Une étape hôte est requise : arrêt en ``blocked_host_step`` avec le
    plan figé et l'unique consigne — rien de vivant n'est touché. Le build a
    déjà eu lieu (ordre du plan) : la reprise après « recontrôler » n'en
    relance donc aucun, l'espace de travail reste valable."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    step = [{"id": "unit:hubctl-update.service", "detail": "gabarit modifié"}]
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    tx.host_check = lambda *a, **k: step
    plan = txmod.prepare_app(tx)
    assert tx.job["state"] == "blocked_host_step"
    assert plan["host_steps"] == step and plan["already_up_to_date"] is False
    assert plan["remedy"] == "sudo ./install.sh"
    assert tx.job["verdict"]["reason"] == "host_steps"
    assert tx.job["verdict"]["remedy"] == "sudo ./install.sh"
    assert "gabarit modifié" in tx.job["verdict"]["detail"]
    assert [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"] and "build" in c]
    assert tx.work_dir.exists()                            # conservé pour la reprise
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"   # vivant intact
    assert json.loads((tx.job_dir / "plan.json").read_text(encoding="utf-8")) == plan


# ── Tâche 6 : forme du plan, ordre des étapes, commandes ─────────────────────


def test_app_prepare_plan_shape_and_step_order(tmp_path):
    """Le plan porte exactement les clés du contrat, dans l'ordre des étapes
    du plan ; le work space reproduit la forme du parc ; aucune commande
    docker ne tourne sous le vivant."""
    fx = helpers.make_app_parc(tmp_path)
    target_sha = helpers.publish_app_release(fx, "4.11.0")
    live_head = helpers.app_head(fx)
    runner = helpers.HybridRunner(stdout={"docker": _COMPOSE_V5_IMAGES})
    tx = _app_tx(fx, runner)
    plan = txmod.prepare_app(tx)
    assert set(plan) == {"kind", "subject", "mode", "identity", "from_version",
                         "to_version", "target_sha", "source_url", "env", "socle",
                         "host_steps", "already_up_to_date", "images_expected",
                         "project", "warnings", "build_images", "rollback_images"}
    assert (plan["kind"], plan["subject"], plan["mode"]) == ("app", "monapp", "update")
    assert plan["identity"] == helpers.identity_request_of(fx)
    assert plan["target_sha"] == target_sha and plan["source_url"] == str(fx.remote_app)
    assert plan["project"] == "monapp" and plan["host_steps"] == []
    assert plan["already_up_to_date"] is False
    assert plan["warnings"] == []                 # aucune persistance hors postgres
    # images en service du projet {service: image}, lues depuis le work space
    assert plan["images_expected"] == _IMAGES_EXPECTED
    # tags qu'attend le up -d vivant (services construits) : la bascule les
    # revérifie ; postgres n'en fait jamais partie
    assert plan["build_images"] == ["monapp-api:latest", "monapp-frontend:latest"]
    assert plan["rollback_images"] == [["api", "rollback-4.10.0"],
                                       ["frontend", "rollback-4.10.0"]]
    assert plan["env"] == {"added": ["NEW_KEY"], "removed": [
        "APP_SLUG", "FRONTEND_PORT", "APP_SOCLE_VERSION", "POSTGRES_HOST",
        "POSTGRES_USER", "POSTGRES_DB", "HUB_HOST", "APP_SUBNET"],
        "missing_required": []}
    assert tx.job["state"] == "awaiting_approval" and tx.job["plan"] == plan
    assert json.loads((tx.job_dir / "plan.json").read_text(encoding="utf-8")) == plan
    assert tx.job["versions"] == {"from": "4.10.0", "to": "4.11.0"}
    # l'ordre des étapes est celui du plan ; la transition finale vers
    # ``awaiting_approval`` porte la dernière étape
    transitions = [(e["state"], e["step"])
                   for e in jrn.read_events(fx.journal_root, tx.job["id"])
                   if e["type"] == "state_changed"]
    assert transitions == [
        ("preparing", "identity"), ("preparing", "prechecks"), ("preparing", "fetch"),
        ("preparing", "socle"), ("preparing", "workspace"), ("preparing", "env"),
        ("preparing", "build"), ("preparing", "images"), ("preparing", "host_steps"),
        ("awaiting_approval", "host_steps")]
    # le work space reproduit la forme du parc : APPS/<dossier>/ + HUBsocle/
    work_app = tx.work_dir / "APPS" / "monapp"
    assert sorted(p.name for p in tx.work_dir.iterdir()) == ["APPS", "HUBsocle"]
    assert (work_app / "VERSION").read_text().strip() == "4.11.0"
    assert (tx.work_dir / "HUBsocle" / "VERSION").read_text().strip() == "2.46.0"
    assert (work_app / ".env").is_file()                  # le .env final du build
    # compose : la lecture des images en service (AVANT le build : ce sont
    # elles que le point de restauration marque), puis le build, dans le work
    # space, sous le projet de l'identité — jamais sous le vivant
    compose = [(c, kw) for c, kw in runner.calls if c[:2] == ["docker", "compose"]]
    assert [c for c, _kw in compose] == [
        ["docker", "compose", "-p", "monapp", "images", "--format", "json"],
        ["docker", "compose", "-p", "monapp", "build"]]
    assert all(kw["cwd"] == work_app for _c, kw in compose)
    assert not [(c, kw) for c, kw in runner.calls
                if c[0] == "docker" and kw.get("cwd")
                and str(fx.app_dir) in str(kw["cwd"]) and str(tx.work_dir) not in str(kw["cwd"])]
    # AVANT le build : les images en service sont connues du démon (garde
    # avant la première étiquette) ; APRÈS : les tags qu'attendra le up -d
    # sont vérifiés localement (outre le socle)
    docker = [c for c, _kw in runner.calls if c[0] == "docker"]
    build = next(i for i, c in enumerate(docker) if "build" in c)
    def inspects(cmds):
        return [c[3] for c in cmds if c[:3] == ["docker", "image", "inspect"]
                and not c[3].startswith("poulidor/socle-")]
    assert inspects(docker[:build]) == ["monapp-api:latest", "monapp-frontend:latest"]
    assert inspects(docker[build:]) == ["monapp-api:latest", "monapp-frontend:latest"]
    # le vivant est intact : HEAD, VERSION, arbre suivi propre
    assert helpers.app_head(fx) == live_head
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert _git("status", "--porcelain", cwd=fx.app_dir) == ""


def test_app_prepare_uses_real_folder_and_project_when_slug_diverges(tmp_path):
    """Dossier ≠ slug : le work space prend le VRAI dossier et le build le
    VRAI projet compose de l'identité — jamais un projet ``-p <slug>`` fantôme."""
    fx = helpers.make_app_parc(tmp_path, folder="dossier_app", slug="slug-app")
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    plan = txmod.prepare_app(tx)
    assert (plan["project"], plan["subject"]) == ("dossier_app", "slug-app")
    compose = [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]]
    assert compose and all(c[:4] == ["docker", "compose", "-p", "dossier_app"]
                           for c in compose)
    assert not any("slug-app" in " ".join(c) for c, _kw in runner.calls if c[0] == "docker")
    assert (tx.work_dir / "APPS" / "dossier_app" / "VERSION").read_text().strip() == "4.11.0"
    assert not (tx.work_dir / "APPS" / "slug-app").exists()


def test_app_prepare_fetches_normalized_url_with_host_pat(tmp_path, monkeypatch):
    """Le fetch passe par l'URL de l'identité, normalisée en HTTPS, branche
    ``main`` ; le PAT est celui du fichier hôte — l'URL du MÉTA de
    ``update_source.json`` n'est jamais utilisée pour une app."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    _set_pat(fx, "ghpXYZ123")
    (fx.state_root / "update_source.json").write_text(
        json.dumps({"url": "git@forge.example:org/meta.git"}), encoding="utf-8")
    identity = {**helpers.identity_request_of(fx),
                "remote_url": "git@forge.example:org/app.git"}
    job = jrn.create_job(fx.journal_root, kind="app", subject=identity["app_slug"],
                         request={"mode": "update", "identity": identity, "values": {}})
    seen = {}

    def fake_fetch(run, repo, url, ref, *, pat, log_path, timeout):
        seen.update(repo=repo, url=url, ref=ref, pat=pat, timeout=timeout)
        return helpers.app_head(fx)                      # déjà à la cible

    monkeypatch.setattr(git, "fetch_ref", fake_fetch)
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner, job_id=job["id"])
    plan = txmod.prepare_app(tx)
    assert seen == {"repo": fx.app_dir, "url": "https://forge.example/org/app.git",
                    "ref": "main", "pat": "ghpXYZ123",
                    "timeout": proc.Budgets().fetch}
    assert plan["source_url"] == "https://forge.example/org/app.git"
    assert plan["already_up_to_date"] is True


def test_app_prepare_fetch_failure_ends_source_error(tmp_path):
    """Source de l'app injoignable : ``failed`` raison ``source``, avant tout
    docker ; le remote du clone vivant n'est jamais utilisé ni modifié."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    dead = str(tmp_path / "source-absente.git")
    identity = {**helpers.identity_request_of(fx), "remote_url": dead}
    job = jrn.create_job(fx.journal_root, kind="app", subject=identity["app_slug"],
                         request={"mode": "update", "identity": identity, "values": {}})
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner, job_id=job["id"])
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "source"
    assert "source de l'app" in tx.job["verdict"]["detail"]   # de QUELLE source il s'agit
    assert tx.job["step"] == "fetch" and tx.job["plan"] is None
    assert [c for c, _kw in runner.calls if c[:2] == ["git", "fetch"] and dead in c]
    assert not [c for c, _kw in runner.calls if c[0] == "docker"]
    assert not tx.work_dir.exists()
    assert _git("remote", "get-url", "origin", cwd=fx.app_dir) == str(fx.remote_app)
    assert _git("for-each-ref", "refs/remotes/engine", cwd=fx.app_dir) == ""


def test_app_prepare_dirty_tracked_tree_fails_prechecks(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    (fx.app_dir / "opencode.json").write_text("{}\n")
    _track(fx, "opencode.json")                   # modifié + suivi : jamais écrasé
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "prechecks"
    assert "app.clean" in tx.job["verdict"]["detail"]
    assert "opencode.json" in tx.job["verdict"]["detail"]
    assert tx.job["verdict"]["remedy"]
    assert not [c for c, _kw in runner.calls if "fetch" in c]   # rien n'a été fetché
    assert not [c for c, _kw in runner.calls if c[0] == "docker"]
    assert (fx.app_dir / "opencode.json").read_text() == "{}\n"
    assert not tx.work_dir.exists()


def test_app_prepare_disk_guard_fails_closed(tmp_path, monkeypatch):
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    disk = SimpleNamespace(percent_free=3.0, free=3 * 1024**3,
                           total=100 * 1024**3, used=97 * 1024**3)
    monkeypatch.setattr(txmod.hub_state, "get_disk_usage", lambda: disk)
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "disk"
    assert not [c for c, _kw in runner.calls if "fetch" in c]   # rien n'a été fetché
    assert not [c for c, _kw in runner.calls if c[0] == "docker"]
    assert not tx.work_dir.exists()


def _no_worktree_left(tx, *repos) -> bool:
    return all(str(tx.work_dir) not in _git("worktree", "list", "--porcelain", cwd=repo)
               for repo in repos)


def test_app_prepare_build_failure_ends_failed(tmp_path):
    """Le build de l'app échoue dans le work space : ``failed`` raison
    ``build``, vivant intact, worktrees des deux dépôts retirés et espace de
    travail purgé."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    live_head = helpers.app_head(fx)
    runner = helpers.HybridRunner(script={"docker": _app_docker()})   # l'app est en service
    _docker_failing(runner, lambda cmd: cmd[:2] == ["docker", "compose"] and "build" in cmd)
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "build"
    assert "monapp build" in tx.job["verdict"]["detail"]
    assert "build.log" in tx.job["verdict"]["remedy"]
    # pas d'autre compose que la lecture des images en service (avant le build)
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]
                and "build" not in c and "images" not in c]
    # rien n'est appliqué : l'étiquette de retour arrière posée avant le build est défaite
    for service in ("api", "frontend"):
        assert ["docker", "tag", f"monapp-{service}:rollback-4.10.0",
                f"monapp-{service}:latest"] in [c for c, _kw in runner.calls]
        assert ["docker", "rmi", f"monapp-{service}:rollback-4.10.0"] in [c for c, _kw in runner.calls]
    assert not tx.work_dir.exists()
    assert _no_worktree_left(tx, fx.app_dir, fx.socle_dir)
    assert helpers.app_head(fx) == live_head
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_prepare_expected_image_missing_ends_failed(tmp_path):
    """Le build réussit mais un tag attendu par le ``up -d`` manque ensuite :
    ``failed`` raison ``image_missing`` — « la bascule ne build pas » est une
    garantie vérifiée, jamais espérée."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")

    runner = helpers.HybridRunner(script={"docker": _app_docker()})   # l'app est en service
    _docker_failing_after_build(runner, lambda cmd: cmd[1:3] == ["image", "inspect"]
                                and cmd[3].endswith(":latest"))   # manquent APRÈS le build
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "image_missing"
    assert "monapp-api:latest" in tx.job["verdict"]["detail"]
    assert "monapp-frontend:latest" in tx.job["verdict"]["detail"]
    assert tx.job["verdict"]["remedy"]
    assert not tx.work_dir.exists()
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


# ── Tâche 7 : approbation, point de restauration, bascule, santé, succès ─────
#
# Helpers (``_healthy``, ``_instant``, ``_app_docker``, ``_app_ready_to_approve``,
# ``_app_mark``, ``_docker_failing``) réutilisés par les tâches 8 et 9.


def _healthy(version):
    """Sonde toujours saine, avec le numéro de version donné."""
    def probe(url, *, timeout=0.0):
        return {"status": "healthy", "version": version}
    return probe


def _instant(_seconds: float) -> None:
    """Veille de test : la porte de santé sonde sans attendre."""
    return None


def _app_docker(*, images=_COMPOSE_V5_IMAGES, container="monapp-postgres"):
    """Fabrique de ``CmdResult`` : docker factice d'une app EN SERVICE — le
    conteneur postgres répond par son nom réel (lu sur les labels), ``compose
    images`` rend la capture donnée, ``pg_dump`` écrit son dump dans
    ``stdout_path`` comme le vrai exécuteur ; tout réussit."""
    def docker(cmd, kw):
        if cmd[1] == "ps":
            return proc.CmdResult(returncode=0, stdout=f"{container}\n")
        if cmd[:2] == ["docker", "compose"] and "images" in cmd:
            return proc.CmdResult(returncode=0, stdout=images)
        if "pg_dump" in cmd:
            Path(kw["stdout_path"]).write_bytes(b"-- dump postgres de test\n")
        return proc.CmdResult(returncode=0)
    return docker


def _docker_failing_all(runner, match, *, result=None):
    """Fait échouer TOUTES les commandes docker vérifiant ``match`` (les
    autres gardent le comportement programmé)."""
    base = runner.script["docker"]

    def docker(cmd, kw):
        if match(cmd):
            return result if result is not None else proc.CmdResult(returncode=1)
        return base(cmd, kw)

    runner.script["docker"] = docker


def _docker_failing_after_build(runner, match, *, result=None):
    """Fait échouer les commandes docker vérifiant ``match`` seulement une
    fois le build passé (les autres gardent le comportement programmé)."""
    base = runner.script["docker"]
    built = {"done": False}

    def docker(cmd, kw):
        if cmd[:2] == ["docker", "compose"] and "build" in cmd:
            built["done"] = True
        if built["done"] and match(cmd):
            return result if result is not None else proc.CmdResult(returncode=1)
        return base(cmd, kw)

    runner.script["docker"] = docker


def _docker_failing(runner, match, *, nth=1, result=None):
    """Fait échouer la n-ière commande docker vérifiant ``match`` (les autres
    gardent le comportement programmé) — pour injecter un échec précis."""
    base = runner.script["docker"]
    seen = {"n": 0}

    def docker(cmd, kw):
        if match(cmd):
            seen["n"] += 1
            if seen["n"] == nth:
                return result if result is not None else proc.CmdResult(returncode=1)
        return base(cmd, kw)

    runner.script["docker"] = docker


# Un service de persistance hors PostgreSQL : ses volumes ne sont couverts par
# aucun dump (le point de restauration ne garde que la base postgres).
_CACHE_SERVICE = (
    "  cache:\n"
    "    image: redis:7-alpine\n"
    "    volumes:\n"
    "      - ./cache-data:/data\n")


@pytest.mark.parametrize("compose", [
    # la base du compose : couverte par le dump, jamais signalée
    "services:\n"
    "  postgres:\n"
    "    image: postgres:15-alpine\n"
    "    volumes:\n"
    "      - ./DATA/postgres:/var/lib/postgresql/data\n",
    'services:\n  db:\n    image: "postgres:16-bookworm"\n    volumes: []\n',
    # aucun volume : rien à restaurer
    "services:\n  api:\n    build:\n      context: .\n",
    # les volumes NOMMÉS (définitions, hors de ``services:``) ne sont pas un service
    "services:\n  api:\n    build:\n      context: .\n"
    "volumes:\n  app-data:\n",
], ids=["postgres", "postgres-entre-guillemets", "sans-volume", "volumes-nommés"])
def test_non_postgres_data_warnings_is_empty_when_covered(compose):
    assert txmod.non_postgres_data_warnings([compose]) == []


@pytest.mark.parametrize("service_body", [
    "    image: redis:7-alpine\n",             # cache avec persistance
    "    build:\n      context: .\n",          # service construit (image construite ≠ postgres)
], ids=["image", "construit"])
def test_non_postgres_data_warnings_flags_every_volume_service(service_body):
    compose = ("services:\n"
               "  postgres:\n"
               "    image: postgres:15-alpine\n"
               "    volumes:\n"
               "      - ./DATA/postgres:/var/lib/postgresql/data\n"
               "  cache:\n" + service_body +
               "    volumes:\n"
               "      - ./cache-data:/data\n")
    assert txmod.non_postgres_data_warnings([compose]) == [
        "retour arrière sans restauration de données pour le service cache"]


def test_non_postgres_data_warnings_one_per_service_in_file_order():
    base = ("services:\n  cache:\n    image: redis:7-alpine\n"
            "    volumes:\n      - ./c:/data\n")
    override = ("services:\n  worker:\n    build:\n      context: .\n"
                "    volumes:\n      - ./w:/data\n")
    assert txmod.non_postgres_data_warnings([base, override, base]) == [
        "retour arrière sans restauration de données pour le service cache",
        "retour arrière sans restauration de données pour le service worker"]
    assert txmod.non_postgres_data_warnings([]) == []


def test_app_plan_warns_on_non_postgres_data_store(tmp_path):
    """Ruling T12 : le moteur produit l'avertissement (la CLI l'affiche) — un
    service doté de ``volumes:`` hors postgres n'est pas couvert par le retour
    arrière ; sans un tel service, ``warnings`` est vide."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(
        fx, "4.11.0",
        compose=helpers.APP_COMPOSE.replace("networks:\n",
                                            _CACHE_SERVICE + "networks:\n"))
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx(fx, runner)
    plan = txmod.prepare_app(tx)
    assert plan["warnings"] == [
        "retour arrière sans restauration de données pour le service cache"]
    assert tx.job["plan"]["warnings"] == plan["warnings"]
    assert json.loads((tx.job_dir / "plan.json").read_text(
        encoding="utf-8"))["warnings"] == plan["warnings"]


def _app_ready_to_approve(tmp_path, fx, *, version="4.11.0", docker=None,
                          values=None, **release):
    """(exécuteur, transaction) prêts pour l'approbation d'une app : release
    publiée par l'appelant — ou publiée ici, avec ``release`` (``env_example``,
    ``compose``), quand la source n'a pas bougé : l'appelant qui ne l'a pas
    faite obtient quand même le scénario de mise à jour —, ``prepare_app`` déjà
    joué, job ``awaiting_approval`` et approuvé. La sonde répond saine avec la
    version visée (la porte de santé passera), son budget est court et la
    veille instantanée. Les commandes de la préparation sont purgées : les
    tests ne jugent que la suite (approbation → point de restauration →
    bascule)."""
    identity = helpers.identity_request_of(fx)
    source_head = _git("rev-parse", "main", cwd=fx.remote_app)
    if helpers.app_head(fx) == source_head:              # pas de release publiée
        helpers.publish_app_release(fx, version, **release)
    job = jrn.create_job(fx.journal_root, kind="app", subject=identity["app_slug"],
                         request={"mode": "update", "identity": identity,
                                  "values": values or {}, "approved": True})
    runner = helpers.HybridRunner(script={"docker": docker or _app_docker()})
    tx = dataclasses.replace(
        _app_tx(fx, runner, job_id=job["id"]), probe=_healthy(version),
        budgets=proc.Budgets(health=0.2), sleep=_instant)
    plan = txmod.prepare_app(tx)
    assert plan is not None, tx.job.get("verdict")
    assert tx.job["state"] == "awaiting_approval"
    runner.calls.clear()
    return runner, tx


def _app_approve(env_key: str):
    """(exemple, compose) d'une release exigeant une variable obligatoire
    ``env_key`` à l'approbation."""
    return {"env_example": f"API_PORT=\nPOSTGRES_PASSWORD=change\n{env_key}=\n",
            "compose": helpers.APP_COMPOSE.replace(
                "      - POSTGRES_DB=${POSTGRES_DB}\n",
                "      - POSTGRES_DB=${POSTGRES_DB}\n"
                f"      - {env_key}: ${{{env_key}:?réponse attendue à l'approbation}}\n")}


def test_app_approve_writes_work_env_and_recomputes_missing(tmp_path):
    """``approve_app`` suit les règles de ``approve`` : les valeurs d'approbation
    vont dans le ``.env`` du work space (0600, jamais le vivant) et
    ``plan.env.missing_required`` est recalculé ; une variable obligatoire
    encore vide → ``TxError("values")`` : jamais un démarrage qui échoue."""
    fx = helpers.make_app_parc(tmp_path)
    runner, tx = _app_ready_to_approve(tmp_path, fx, **_app_approve("BRAND_NEW"))
    assert tx.job["plan"]["env"]["missing_required"] == ["BRAND_NEW"]
    with pytest.raises(txmod.TxError) as excinfo:
        txmod.approve_app(tx, {})
    assert excinfo.value.reason == "values"
    assert "BRAND_NEW" in excinfo.value.detail and excinfo.value.remedy
    assert not [c for c, _kw in runner.calls]            # rien lancé : le vivant intact
    txmod.approve_app(tx, {"BRAND_NEW": "réponse", "NEW_KEY": "choix"})
    work_env = tx.work_dir / "APPS" / "monapp" / ".env"
    values = env.parse_env(work_env.read_text(encoding="utf-8"))
    assert values["BRAND_NEW"] == "réponse" and values["NEW_KEY"] == "choix"
    assert values["POSTGRES_PASSWORD"] == "secret" and values["API_PORT"] == "9101"
    assert os.stat(work_env).st_mode & 0o777 == 0o600
    assert tx.job["plan"]["env"]["missing_required"] == []
    assert json.loads((tx.job_dir / "plan.json").read_text(encoding="utf-8")) \
        == tx.job["plan"]
    assert "BRAND_NEW" not in (fx.app_dir / ".env").read_text(encoding="utf-8")


# ── Images en service marquées AVANT le build (recette VM du 08/12) ───────────
# Un build prend son nom (``:latest``) à l'image qui le portait : après lui,
# plus rien ne désigne l'ancienne — sur le magasin containerd d'une
# installation fraîche (Docker 29), elle a même disparu du démon alors qu'un
# conteneur la lance encore (« No such image » sur toute mise à jour d'app de
# la recette). L'étiquette de retour arrière est donc posée AVANT le build,
# sur la référence EXACTE de l'image que le conteneur lance — jamais un nom
# de dépôt sans étiquette, qui désignerait l'image NEUVE.

_RUNNING_UNTAGGED = _COMPOSE_V581_JSON.replace("testapp", "monapp")
_RUNNING_API_ID = "sha256:c026df207bcefa3e39e6180fb639aaa34e33da2bc4d7fdb586647ae944a741b7"
_RUNNING_FRONT_ID = "sha256:ab6dbb9b242296fc98f29d6b1912ae44c9f00cfde7314f593df754e5eea29e8e"
_ROLLBACK = [["api", "rollback-4.10.0"], ["frontend", "rollback-4.10.0"]]


def _docker_cmds(runner):
    return [c for c, _kw in runner.calls if c[0] == "docker"]


def test_app_prepare_tags_running_images_before_the_build(tmp_path):
    """Sortie réelle de Compose v5.8.1 après des builds antérieurs (les
    images en service n'ont plus d'étiquette) : la référence exacte est
    l'identifiant, et le marquage précède le build."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(
        script={"docker": _app_docker(images=_RUNNING_UNTAGGED)})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is not None, tx.job.get("verdict")
    docker = _docker_cmds(runner)
    build = next(i for i, c in enumerate(docker) if "build" in c)
    assert [c for c in docker[:build] if c[1] == "tag"] == [
        ["docker", "tag", _RUNNING_API_ID, "monapp-api:rollback-4.10.0"],
        ["docker", "tag", _RUNNING_FRONT_ID, "monapp-frontend:rollback-4.10.0"]]
    assert not [c for c in docker[build:] if c[1] == "tag"]      # jamais après le build
    assert tx.job["plan"]["rollback_images"] == _ROLLBACK
    assert tx.job["plan"]["images_expected"] == {
        "api": _RUNNING_API_ID, "frontend": _RUNNING_FRONT_ID,
        "postgres": "postgres:15-alpine"}


def test_app_prepare_tags_a_still_tagged_running_image_by_its_exact_reference(tmp_path):
    """L'image en service porte encore son étiquette (le build n'a pas encore
    eu lieu) : référence exacte ``dépôt:étiquette`` — jamais le dépôt nu,
    qui vaut ``:latest`` et désignerait l'image NEUVE après le build."""
    stdout = _images_stdout(
        api={"ID": "sha256:abc123"},                         # plus d'étiquette
        frontend={"ID": "sha256:def456", "Repository": "monapp-frontend",
                  "Tag": "latest"},
        postgres={"ID": "sha256:3333", "Repository": "postgres",
                  "Tag": "15-alpine"})
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(
        script={"docker": _app_docker(images=stdout)})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is not None, tx.job.get("verdict")
    docker = _docker_cmds(runner)
    build = next(i for i, c in enumerate(docker) if "build" in c)
    assert [c for c in docker[:build] if c[1] == "tag"] == [
        ["docker", "tag", "sha256:abc123", "monapp-api:rollback-4.10.0"],
        ["docker", "tag", "monapp-frontend:latest",
         "monapp-frontend:rollback-4.10.0"]]


def test_app_restore_point_verifies_the_rollback_tags_and_dumps(tmp_path):
    """Point de restauration d'une app : rien ne se re-marque — les étiquettes
    ont été posées à la préparation, AVANT le build — on les contrôle ; le
    dump part du conteneur résolu sur les labels compose ; le ``.env`` vivant
    est copié puis le manifeste écrit en dernier. Le DRAPEAU
    ``switch_started`` est posé (dump et copie sont déjà une mutation), pas
    l'ÉVÉNEMENT (borne de bascule) ; rien de vivant ne bouge."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    live_head, live_env = helpers.app_head(fx), (fx.app_dir / ".env").read_bytes()
    runner, tx = _app_ready_to_approve(
        tmp_path, fx, docker=_app_docker(images=_RUNNING_UNTAGGED))
    manifest = txmod.create_restore_point_app(tx)
    docker = _docker_cmds(runner)
    assert not [c for c in docker if c[1] == "tag"]          # le build est déjà passé
    assert docker == [
        ["docker", "ps",
         "--filter", "label=com.docker.compose.project=monapp",
         "--filter", "label=com.docker.compose.service=postgres",
         "--format", "{{.Names}}"],
        ["docker", "image", "inspect", "monapp-api:rollback-4.10.0"],
        ["docker", "image", "inspect", "monapp-frontend:rollback-4.10.0"],
        ["docker", "exec", "monapp-postgres", "pg_dump", "-U", "app_user", "app_db"]]
    dump_kw = [kw for c, kw in runner.calls if c[0] == "docker"][-1]
    assert dump_kw["stdout_path"] == tx.job_dir / "restore" / "app_db.sql"
    assert dump_kw["timeout"] == proc.Budgets().dump             # budget dump
    assert (tx.job_dir / "restore" / "app_db.sql").read_bytes() == b"-- dump postgres de test\n"
    assert (tx.job_dir / "restore" / "env.bak").read_bytes() == live_env
    assert os.stat(tx.job_dir / "restore" / "env.bak").st_mode & 0o777 == 0o600
    assert manifest == {
        "project": "monapp",
        # [[service, étiquette de restauration]] — services construits seulement
        "images": _ROLLBACK,
        "in_service": {"api": _RUNNING_API_ID, "frontend": _RUNNING_FRONT_ID},
        "db": {"container": "monapp-postgres", "user": "app_user",
               "name": "app_db", "service": "postgres"},
        "services": ["api", "frontend"],
        "versions": {"from": "4.10.0", "to": "4.11.0"},
        "git": {"branch": "main", "sha": live_head}}
    assert json.loads((tx.job_dir / "restore" / "manifest.json").read_text(
        encoding="utf-8")) == manifest
    assert tx.job["switch_started"] is True                    # le drapeau…
    assert (tx.job["state"], tx.job["step"]) == ("running", "restore_point")
    assert tx.job["restore_point"] == str(tx.job_dir / "restore" / "manifest.json")
    assert "switch_started" not in [e["type"] for e in jrn.read_events(   # …pas l'événement
        fx.journal_root, tx.job["id"])]
    # rien de vivant n'a bougé : ni dépôt, ni .env, ni conteneur
    assert helpers.app_head(fx) == live_head and (fx.app_dir / ".env").read_bytes() == live_env
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert not [c for c in docker if c[:2] == ["docker", "compose"]]


def test_app_prepare_without_running_image_for_a_built_service_fails_before_build(tmp_path):
    """Aucune image en service pour un service construit (conteneur absent,
    nom hors convention) : sans elle, le retour arrière n'aurait rien à
    restaurer — refus ``restore_point`` AVANT le build et toute mutation."""
    stdout = _images_stdout(api=_TAGGED,
                            postgres={"ID": "sha256:3333", "Repository": "postgres",
                                      "Tag": "15-alpine"})       # frontend absent
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(
        script={"docker": _app_docker(images=stdout)})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "restore_point"
    assert "frontend" in tx.job["verdict"]["detail"] and tx.job["verdict"]["remedy"]
    docker = _docker_cmds(runner)
    assert not [c for c in docker if "build" in c or c[1] in ("tag", "exec")]


def test_app_dry_run_leaves_the_live_tags_untouched(tmp_path):
    """Le dry-run ne s'applique pas : après son build, ``:latest`` rendu à
    l'image en service et l'étiquette de retour arrière du job retirée — le
    démon retrouve son état d'avant, l'image construite cesse d'être désignée
    par le nom qu'attend le ``up -d`` vivant."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(
        script={"docker": _app_docker(images=_RUNNING_UNTAGGED)})
    tx = dataclasses.replace(_app_tx(fx, runner), dry_run=True)
    assert txmod.prepare_app(tx) is not None, tx.job.get("verdict")
    docker = _docker_cmds(runner)
    build = next(i for i, c in enumerate(docker) if "build" in c)
    for service in ("api", "frontend"):
        back = docker.index(["docker", "tag", f"monapp-{service}:rollback-4.10.0",
                             f"monapp-{service}:latest"])
        drop = docker.index(["docker", "rmi", f"monapp-{service}:rollback-4.10.0"])
        assert build < back < drop
    assert tx.job["state"] == "succeeded" and tx.job["verdict"]["reason"] == "dry_run"


def test_app_failure_before_switch_restores_the_live_tags(tmp_path):
    """Échec avant la bascule (dump impossible) : rien n'est appliqué —
    ``:latest`` rendu à l'image en service, étiquette du job retirée."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(
        tmp_path, fx, docker=_app_docker(images=_RUNNING_UNTAGGED))
    runner.calls.clear()
    runner.script["docker"] = lambda cmd, kw: (
        proc.CmdResult(returncode=1) if "pg_dump" in cmd else proc.CmdResult(returncode=0))
    assert txmod.execute_app(tx) == 1
    docker = _docker_cmds(runner)
    for service in ("api", "frontend"):
        assert ["docker", "tag", f"monapp-{service}:rollback-4.10.0",
                f"monapp-{service}:latest"] in docker
        assert ["docker", "rmi", f"monapp-{service}:rollback-4.10.0"] in docker
    assert tx.job["state"] == "failed" and not (tx.job_dir / "restore").exists()


def _images_stdout(**services: dict) -> str:
    """Sortie de ``compose images`` (objet cléé par conteneur, compose v5)
    pour les services donnés : ``{service: champs}`` ; les noms de conteneurs
    et de dépôts suivent la fixture (``monapp-<service>``)."""
    return json.dumps({
        f"monapp-{service}": {"ID": f"sha256:{index}", "Repository": "",
                              "Tag": "", **info}
        for index, (service, info) in enumerate(services.items(), start=1)})


_TAGGED = {"Repository": "monapp-api", "Tag": "latest"}


def test_app_restore_point_without_db_settings_fails_closed(tmp_path):
    """Ni utilisateur ni base lisible dans le ``.env`` vivant : jamais un
    ``pg_dump`` aux arguments vides — refus ``db`` avant toute mutation."""
    fx = helpers.make_app_parc(tmp_path)
    _set_env(fx, {"POSTGRES_DB": None})
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    assert tx.job["state"] == "awaiting_approval"
    with pytest.raises(txmod.TxError) as excinfo:
        txmod.create_restore_point_app(tx)
    assert excinfo.value.reason == "db"
    assert "POSTGRES_DB" in excinfo.value.detail and excinfo.value.remedy
    assert not [c for c, _kw in runner.calls if c[1] in ("tag", "exec")]


def test_app_restore_point_dump_is_private_0600(tmp_path, monkeypatch):
    """Revue I1 : le dump (données de la base) n'est lisible que par le
    moteur — 0600, quelle que soit l'umask."""
    fx = helpers.make_app_parc(tmp_path)
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    old_umask = os.umask(0o022)          # umask standard : le dump naît 0644
    try:
        txmod.create_restore_point_app(tx)
    finally:
        os.umask(old_umask)
    dump_path = tx.job_dir / "restore" / "app_db.sql"
    assert dump_path.is_file()
    assert os.stat(dump_path).st_mode & 0o777 == 0o600


def test_app_restore_point_redacts_pat_on_every_command(tmp_path):
    """Règle 6 : toute commande git ou docker du point de restauration passe
    ``secrets=(pat,)`` à l'exécuteur — la lecture du conteneur par labels et
    les lectures git comprises — et aucun fichier du job ne porte le PAT."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    _set_pat(fx, "ghpXYZ123")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    txmod.create_restore_point_app(tx)
    commands = [(c, kw) for c, kw in runner.calls if c[0] in ("git", "docker")]
    assert {c[0] for c, _kw in commands} == {"git", "docker"}
    assert [c for c, _kw in commands if c[0] == "docker"]      # ordre : ps, tags, dump
    assert all(kw.get("secrets") == ("ghpXYZ123",) for _c, kw in commands), commands
    assert all("ghpXYZ123" not in " ".join(c) for c, _kw in commands)
    for path in sorted(tx.job_dir.rglob("*")):
        if path.is_file():
            assert "ghpXYZ123" not in path.read_text(encoding="utf-8",
                                                     errors="replace"), path


def _app_at_switch(tmp_path, fx, **kw):
    """(exécuteur, transaction) d'une app approuvée dont le point de
    restauration est posé — prêt pour ``switch_app`` ; les commandes déjà
    jouées sont purgées."""
    runner, tx = _app_ready_to_approve(tmp_path, fx, **kw)
    txmod.create_restore_point_app(tx)
    runner.calls.clear()
    return runner, tx


def test_app_switch_marks_switch_started_before_first_mutation(tmp_path):
    """La borne précède la première commande de bascule : à chaque commande
    docker de ``switch_app``, l'événement ``switch_started`` est au journal et
    le drapeau est posé ; l'état est ``running``, étape ``switch``."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_at_switch(tmp_path, fx)
    seen = []

    def note(cmd, kw):
        if cmd[0] == "docker":
            job = jrn.read_job(fx.journal_root, tx.job["id"])
            events = [e["type"] for e in jrn.read_events(fx.journal_root, tx.job["id"])]
            seen.append((cmd[1], job["switch_started"], "switch_started" in events))

    runner.before_call = note
    txmod.switch_app(tx)
    assert [step for step, _flag, _event in seen] == ["image", "image", "compose", "compose"]
    assert all(flag and event for _step, flag, event in seen), seen
    assert (tx.job["state"], tx.job["step"]) == ("running", "switch")
    assert tx.job["switch_started"] is True


def test_app_switch_copies_final_env_and_fast_forwards(tmp_path):
    """Bascule courte d'une app : revérification des images attendues, ``.env``
    final écrit tel quel dans le vivant (0600, jamais ``sync-env``), dépôt
    vivant avancé au SHA cible (``merge --ff-only``, reste sur ``main``),
    ``stop`` de tout le projet puis ``up -d`` sous le projet de l'identité —
    jamais ``make``."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_at_switch(tmp_path, fx)
    target = tx.job["plan"]["target_sha"]
    txmod.switch_app(tx)
    work_env = (tx.work_dir / "APPS" / "monapp" / ".env").read_bytes()
    assert (fx.app_dir / ".env").read_bytes() == work_env
    assert os.stat(fx.app_dir / ".env").st_mode & 0o777 == 0o600
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=fx.app_dir) == "main"
    assert helpers.app_head(fx) == target
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.11.0"
    assert _git("status", "--porcelain", cwd=fx.app_dir) == ""
    compose = [(c, kw) for c, kw in runner.calls if c[:2] == ["docker", "compose"]]
    assert [c for c, _kw in compose] == [
        ["docker", "compose", "-p", "monapp", "stop"],
        ["docker", "compose", "-p", "monapp", "up", "-d"]]
    assert all(kw["cwd"] == fx.app_dir and kw["timeout"] == proc.Budgets().up
               for _c, kw in compose)
    inspects = [c[3] for c, _kw in runner.calls if c[:3] == ["docker", "image", "inspect"]]
    assert inspects == ["monapp-api:latest", "monapp-frontend:latest"]
    assert [c for c, _kw in runner.calls if c[:2] == ["git", "merge"]] == [
        ["git", "merge", "--ff-only", target]]
    assert not [c for c, _kw in runner.calls
                if c[0] == "make" or "sync-env" in " ".join(c)]


_HTTPS_OVERLAY = """services:
  frontend:
    ports:
      - "${FRONTEND_PORT:-4250}:80"
      - "${FRONTEND_HTTPS_PORT:?}:443"
"""


def test_app_switch_ups_with_the_https_overlay(tmp_path):
    """Recette VM « pub-check » (11/12/2026) : le ``up -d`` vivant d'une
    bascule d'app doit reproduire la sélection du ``make up`` — base puis
    overlay ``docker-compose.https.yml`` quand la cible porte l'overlay et
    que ``HTTPS_ENABLED != false``. Sans lui, le port 443 publié disparaît à
    chaque mise à jour d'app (le Hub garde des liens https morts)."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0",
                                extra_files={"docker-compose.https.yml": _HTTPS_OVERLAY})
    _set_env(fx, {"HTTPS_ENABLED": "true", "FRONTEND_HTTPS_PORT": "4111"})
    runner, tx = _app_at_switch(tmp_path, fx)
    txmod.switch_app(tx)
    compose = [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]]
    assert compose == [
        ["docker", "compose", "-p", "monapp", "stop"],
        ["docker", "compose", "-p", "monapp", "-f", "docker-compose.yml",
         "-f", "docker-compose.https.yml", "up", "-d"]]


def test_app_switch_ignores_the_https_overlay_when_disabled(tmp_path):
    """``HTTPS_ENABLED=false`` : l'overlay est ignoré même présent dans la
    cible — ``up -d`` sur le seul compose de base, comme le ``make up``."""
    fx = helpers.make_app_parc(tmp_path, app_extra_files={
        "docker-compose.https.yml": _HTTPS_OVERLAY})
    helpers.publish_app_release(fx, "4.11.0")
    _set_env(fx, {"HTTPS_ENABLED": "false"})
    runner, tx = _app_at_switch(tmp_path, fx)
    txmod.switch_app(tx)
    compose = [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]]
    assert compose == [
        ["docker", "compose", "-p", "monapp", "stop"],
        ["docker", "compose", "-p", "monapp", "up", "-d"]]


def test_app_rollback_ups_with_the_https_overlay(tmp_path):
    """Retour arrière d'app : le ``up -d`` final remonte avec l'overlay HTTPS
    quand l'arbre vivant d'origine en porte un et que le ``.env`` restauré
    garde ``HTTPS_ENABLED=true`` — sinon un retour arrière ferait lui aussi
    disparaître le port 443 publié."""
    fx = helpers.make_app_parc(tmp_path, app_extra_files={
        "docker-compose.https.yml": _HTTPS_OVERLAY})
    helpers.publish_app_release(fx, "4.11.0")
    _set_env(fx, {"HTTPS_ENABLED": "true", "FRONTEND_HTTPS_PORT": "4101"})
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy_new_only(fx)                   # la nouvelle, jamais saine
    assert txmod.execute_app(tx) == 3
    assert tx.job["state"] == "rolled_back"
    ups = [c for c, _kw in runner.calls
           if c[:2] == ["docker", "compose"] and c[-2:] == ["up", "-d"]]
    assert ups[-1] == ["docker", "compose", "-p", "monapp",
                       "-f", "docker-compose.yml", "-f", "docker-compose.https.yml",
                       "up", "-d"]


def test_app_switch_refuses_diverged_live_app_before_boundary(tmp_path):
    """Revue I2 : le contrôle d'ancestralité précède la borne — une app
    vivante qui a divergé de sa source (commit local : la cible n'est pas
    atteignable en fast-forward) est refusée en raison ``source`` AVANT
    l'événement ``switch_started`` : ni ``stop`` ni ``up``, le vivant intact —
    jamais un retour arrière destructeur pour un échec propre."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_at_switch(tmp_path, fx)
    live_env = (fx.app_dir / ".env").read_bytes()
    target = tx.job["plan"]["target_sha"]
    (fx.app_dir / "LOCAL.md").write_text("divergence locale\n", encoding="utf-8")
    _git("add", "-A", cwd=fx.app_dir)
    _git("commit", "-m", "commit local divergent", cwd=fx.app_dir)
    diverged = helpers.app_head(fx)
    with pytest.raises(txmod.TxError) as excinfo:
        txmod.switch_app(tx)
    assert excinfo.value.reason == "source"
    assert "fast-forward" in excinfo.value.detail and excinfo.value.remedy
    assert [c for c, _kw in runner.calls if c[:2] == ["git", "merge-base"]] == [
        ["git", "merge-base", "--is-ancestor", diverged, target]]
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]]
    assert not [c for c, _kw in runner.calls if c[:2] == ["git", "merge"]]
    assert "switch_started" not in [e["type"] for e in jrn.read_events(fx.journal_root, tx.job["id"])]
    assert helpers.app_head(fx) == diverged
    assert (fx.app_dir / ".env").read_bytes() == live_env
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_switch_without_api_port_fails_before_boundary(tmp_path):
    """Le ``.env`` final ne porte pas d'``API_PORT`` : la porte de santé de
    l'app ne pourrait pas être sondée (jamais un port deviné). Refus
    ``identity`` AVANT la borne — plutôt qu'une bascule puis un retour
    arrière, base comprise, pour rien."""
    fx = helpers.make_app_parc(tmp_path)
    _set_env(fx, {"API_PORT": None})
    runner, tx = _app_at_switch(tmp_path, fx)
    with pytest.raises(txmod.TxError) as excinfo:
        txmod.switch_app(tx)
    assert excinfo.value.reason == "identity"
    assert "API_PORT" in excinfo.value.detail and excinfo.value.remedy
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]]
    assert "switch_started" not in [e["type"] for e in jrn.read_events(fx.journal_root, tx.job["id"])]
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_check_health_reads_live_api_port(tmp_path):
    """``check_health_app`` sonde ``health_url()`` — ``/api/health`` sur le
    port API du ``.env`` vivant — et exige le numéro de version attendu ;
    ``expected=None`` (VERSION absente de la cible) : porte sur le seul
    statut."""
    fx = helpers.make_app_parc(tmp_path)
    tx = _app_tx(fx, helpers.HybridRunner(script={"docker": _app_docker()}), probe=_healthy("4.10.0"))
    tx.budgets, tx.sleep = proc.Budgets(health=0.3), _instant
    gate = txmod.check_health_app(tx, expected="4.11.0")
    assert gate.ok is False
    assert "4.11.0" in gate.detail and "4.10.0" in gate.detail
    gate = txmod.check_health_app(tx, expected="4.10.0")
    assert gate.ok is True and gate.version == "4.10.0"
    gate = txmod.check_health_app(tx, expected=None)
    assert gate.ok is True and gate.version == "4.10.0"
    probed = []

    def probe(url, *, timeout=0.0):
        probed.append(url)
        return {"status": "ok", "version": "4.11.0"}

    tx.probe = probe
    assert txmod.check_health_app(tx, expected="4.11.0").ok is True
    assert probed and set(probed) == {"http://127.0.0.1:9101/api/health"}


def _app_mark(cmd):
    """Empreinte courte d'une commande docker (marqueurs du brief). Adaptée
    au minimum : ``docker image inspect`` et ``docker ps`` — lectures de la
    vraie séquence (revérification des images attendues, conteneur de la base
    par labels) — ne marquent rien ; la comparaison porte sur l'ordre
    RELATIF des marqueurs ``tag…`` → ``dump`` → ``stop`` → ``up`` →
    ``restart:<service>`` (post-verdict d'une installation, livraison 3)."""
    if cmd[1] == "tag":     return "tag:" + cmd[2].split("/")[-1].split(":")[0]
    if cmd[1] == "exec":    return "dump" if "pg_dump" in cmd else "psql"
    if cmd[1] == "compose":
        if "restart" in cmd: return "restart:" + cmd[-1]
        return "up" if "up" in cmd else ("stop" if "stop" in cmd else "images")
    if cmd[1] in ("image", "ps"): return ""
    return cmd[1]


def _app_marks(runner) -> list[str]:
    """Marqueurs des commandes docker enregistrées, lectures ignorées."""
    return [mark for mark in (_app_mark(c) for c, _kw in runner.calls if c[0] == "docker") if mark]


def test_app_full_success_path_command_order(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)          # prepare_app déjà joué
    assert txmod.execute_app(tx) == 0
    # ordre RELATIF après l'approbation : dump → stop → up. Les étiquettes de
    # retour arrière ont été posées à la préparation, AVANT le build (sur
    # l'image alors en service) : plus rien ne se re-marque ici.
    assert _app_marks(runner) == ["dump", "stop", "up"]
    assert tx.job["state"] == "succeeded"
    assert tx.job["verdict"] == {"reason": "updated", "from_version": "4.10.0",
                                 "to_version": "4.11.0",
                                 "detail": "App monapp mise à jour : 4.10.0 → 4.11.0",
                                 "remedy": None}
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.11.0"
    assert not tx.work_dir.exists()                           # espace de travail purgé
    assert _no_worktree_left(tx, fx.app_dir, fx.socle_dir)    # des DEUX dépôts vivants
    # le point de restauration du job courant devient « le précédent »
    assert (tx.job_dir / "restore" / "manifest.json").exists()


def test_app_switch_preserves_decisional_values(tmp_path):
    """Revue 2 : une mise à jour ne réécrit jamais les valeurs décisionnelles
    du ``.env`` (slug, ports, hôte du Hub, sous-réseau, mots de passe, clés) :
    le ``.env`` vivant après la bascule est le vivant d'avant, plus les clés
    nouvelles de l'exemple — rien d'autre."""
    fx = helpers.make_app_parc(tmp_path)
    before = env.parse_env((fx.app_dir / ".env").read_text(encoding="utf-8"))
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    assert txmod.execute_app(tx) == 0
    env_text = (fx.app_dir / ".env").read_text()
    assert "POSTGRES_PASSWORD=secret" in env_text and "API_PORT=9101" in env_text
    assert "APP_SLUG=monapp" in env_text
    assert "NEW_KEY=" in env_text
    assert env.parse_env(env_text) == {**before, "NEW_KEY": ""}
    assert os.stat(fx.app_dir / ".env").st_mode & 0o777 == 0o600


def _app_tx_of(fx, runner, job_id, *, version="4.11.0"):
    """Transaction d'un job app EXISTANT, sonde saine à ``version``, porte de
    santé courte, veille instantanée (reprise d'un job du journal)."""
    return dataclasses.replace(
        _app_tx(fx, runner, job_id=job_id), probe=_healthy(version),
        budgets=proc.Budgets(health=0.2), sleep=_instant)


def test_app_restore_point_dump_failure_prevents_switch(tmp_path):
    """Un ``pg_dump`` en échec : ``failed`` raison ``dump`` AVANT la bascule —
    pas de ``stop``/``up``, pas d'événement ``switch_started`` —, point de
    restauration retiré, worktrees retirés et espace de travail purgé ; rien
    de vivant n'a bougé."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    _docker_failing(runner, lambda cmd: "pg_dump" in cmd)
    live_head = helpers.app_head(fx)
    live_env = (fx.app_dir / ".env").read_bytes()
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "dump"
    assert "app_db" in tx.job["verdict"]["detail"]
    assert "dump.log" in (tx.job["verdict"]["remedy"] or "")
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]]
    assert "switch_started" not in [e["type"] for e in jrn.read_events(fx.journal_root, tx.job["id"])]
    assert not tx.work_dir.exists() and not (tx.job_dir / "restore").exists()
    assert _no_worktree_left(tx, fx.app_dir, fx.socle_dir)
    assert helpers.app_head(fx) == live_head and (fx.app_dir / ".env").read_bytes() == live_env
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_previous_restore_point_purged_after_success(tmp_path):
    """Rétention = 1 par SUJET — le slug de l'app, jamais son dossier : après
    un succès, le point de restauration du job précédent du même sujet est
    purgé (tags ``:rollback-*`` puis ``restore/``) ; ceux des autres sujets
    restent, et celui du job courant devient « le précédent »."""
    fx = helpers.make_app_parc(tmp_path, folder="dossier_app", slug="slug-app")
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    assert tx.job["subject"] == "slug-app"                  # le sujet est le slug

    def prior_point(subject, state):
        prior = jrn.create_job(fx.journal_root, kind="app", subject=subject,
                               request={"mode": "update"})
        jrn.set_state(fx.journal_root, prior["id"], state)
        restore = jrn.job_dir(fx.journal_root, prior["id"]) / "restore"
        restore.mkdir(parents=True)
        jrn.write_json_atomic(restore / "manifest.json", {
            "project": "dossier_app",
            "images": [["api", "rollback-4.9.0"], ["frontend", "rollback-4.9.0"]],
            "db": {"container": "slug-app-postgres", "user": "app_user",
                   "name": "app_db"},
            "versions": {"from": "4.9.0", "to": "4.10.0"},
            "git": {"branch": "main", "sha": "0" * 40}})
        return restore

    same_subject = prior_point("slug-app", "rolled_back")    # même sujet : purgé
    folder_name = prior_point("dossier_app", "failed")      # le dossier N'EST PAS le sujet
    other_slug = prior_point("autre-app", "succeeded")
    assert txmod.execute_app(tx) == 0
    assert not same_subject.exists()
    assert folder_name.exists() and other_slug.exists()
    assert [c for c, _kw in runner.calls if c[:2] == ["docker", "rmi"]] == [
        ["docker", "rmi", "dossier_app-api:rollback-4.9.0"],
        ["docker", "rmi", "dossier_app-frontend:rollback-4.9.0"]]
    assert (tx.job_dir / "restore" / "manifest.json").exists()


def test_app_switch_uses_identity_project(tmp_path):
    """Revue 1 : dossier ≠ slug — toute commande compose porte le projet
    compose de l'identité (celui du dossier réel), jamais un projet
    ``-p <slug>`` fantôme ; les tags de restauration suivent le projet."""
    fx = helpers.make_app_parc(tmp_path, folder="dossier_app", slug="slug-app")
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    project = tx.identity["compose_project"]
    assert (project, tx.project) == ("dossier_app", "dossier_app")
    assert txmod.execute_app(tx) == 0
    compose = [(c, kw) for c, kw in runner.calls if c[:2] == ["docker", "compose"]]
    assert [c for c, _kw in compose] == [
        ["docker", "compose", "-p", "dossier_app", "stop"],
        ["docker", "compose", "-p", "dossier_app", "up", "-d"]]
    assert all(kw["cwd"] == fx.app_dir for _c, kw in compose)      # le vrai dossier
    assert not [c for c, _kw in runner.calls
                if c[0] == "docker" and "slug-app" in " ".join(c)]
    assert all(c[3].startswith("dossier_app-")
               for c, _kw in runner.calls if c[:2] == ["docker", "tag"])
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.11.0"


def test_app_failure_before_switch_ends_failed_and_cleans_workdir(tmp_path):
    """Approuvé SANS les valeurs obligatoires : ``TxError("values")`` avant la
    borne → ``failed`` ; rien de vivant n'a bougé, aucune commande docker,
    worktrees retirés, espace de travail et ``restore/`` absents."""
    fx = helpers.make_app_parc(tmp_path)
    runner, tx = _app_ready_to_approve(tmp_path, fx, **_app_approve("BRAND_NEW"))
    live_head = helpers.app_head(fx)
    live_env = (fx.app_dir / ".env").read_bytes()
    assert tx.job["state"] == "awaiting_approval"
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "values"
    assert "BRAND_NEW" in tx.job["verdict"]["detail"]
    # les seules commandes docker défont les étiquettes de la préparation :
    # ``:latest`` rendu à l'image en service, étiquette de retour arrière retirée
    assert [c for c, _kw in runner.calls if c[0] == "docker"] == [
        ["docker", "tag", "monapp-api:rollback-4.10.0", "monapp-api:latest"],
        ["docker", "rmi", "monapp-api:rollback-4.10.0"],
        ["docker", "tag", "monapp-frontend:rollback-4.10.0", "monapp-frontend:latest"],
        ["docker", "rmi", "monapp-frontend:rollback-4.10.0"]]
    assert helpers.app_head(fx) == live_head and (fx.app_dir / ".env").read_bytes() == live_env
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert not tx.work_dir.exists() and not (tx.job_dir / "restore").exists()
    assert _no_worktree_left(tx, fx.app_dir, fx.socle_dir)


def test_app_execute_waits_for_approval_then_auto_approve_runs_all(tmp_path):
    """``execute_app`` pilote le job depuis ``queued`` (préparation) ; en
    ``awaiting_approval`` sans approbation il rend la main (rien ne se
    poursuit seul) ; ``auto_approve`` suffit à poursuivre jusqu'au verdict."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    identity = helpers.identity_request_of(fx)
    job = jrn.create_job(fx.journal_root, kind="app", subject=identity["app_slug"],
                         request={"mode": "update", "identity": identity, "values": {}})
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx_of(fx, runner, job["id"])
    assert tx.job["state"] == "queued"
    assert txmod.execute_app(tx) == 1                       # préparé, en attente
    assert tx.job["state"] == "awaiting_approval"
    played = len(runner.calls)
    assert txmod.execute_app(tx) == 1                       # toujours pas approuvé
    assert len(runner.calls) == played                      # rien n'a joué depuis
    # seules étiquettes posées : celles de retour arrière, à la préparation
    assert [c[3] for c, _kw in runner.calls if c[:2] == ["docker", "tag"]] == [
        "monapp-api:rollback-4.10.0", "monapp-frontend:rollback-4.10.0"]
    jrn.set_state(fx.journal_root, job["id"], "awaiting_approval",
                  request={**tx.job["request"], "auto_approve": True})
    tx.job.clear()
    tx.job.update(jrn.read_job(fx.journal_root, job["id"]))
    assert txmod.execute_app(tx) == 0
    assert tx.job["state"] == "succeeded" and tx.job["verdict"]["reason"] == "updated"
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.11.0"


def _app_blocked_by_host_step(tmp_path):
    """(fixture, job-id) d'un job app arrêté en ``blocked_host_step`` avant
    toute mutation (une unité systemd a changé)."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    step = [{"id": "unit:hubctl-update.service", "detail": "gabarit modifié"}]
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = dataclasses.replace(
        _app_tx(fx, runner), probe=_healthy("4.11.0"),
        budgets=proc.Budgets(health=0.2), sleep=_instant)
    tx.host_check = lambda *a, **k: step
    txmod.execute_app(tx)
    assert tx.job["state"] == "blocked_host_step"
    return fx, tx.job["id"]


def test_app_recheck_resumes_without_rebuilding(tmp_path):
    """« Recontrôler » sur un job bloqué par une étape hôte : la détection
    rejouée vide ramène le job en ``awaiting_approval`` sans rebuild (le work
    space et le plan restent valables) ; toujours bloqué, la liste est mise
    à jour."""
    fx, job_id = _app_blocked_by_host_step(tmp_path)
    request = jrn.read_job(fx.journal_root, job_id)["request"]

    def resumed(host_steps):
        runner = helpers.HybridRunner(script={"docker": _app_docker()})
        tx = _app_tx_of(fx, runner, job_id)
        tx.host_check = lambda *a, **k: host_steps
        return runner, tx

    other = [{"id": "compose:docker-compose", "detail": "compose trop ancien"}]
    jrn.set_state(fx.journal_root, job_id, "blocked_host_step",
                  request={**request, "recheck": True})
    runner, tx = resumed(other)
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "blocked_host_step"
    assert tx.job["plan"]["host_steps"] == other and tx.job["verdict"]["remedy"] == "sudo ./install.sh"
    assert not [c for c, _kw in runner.calls if "build" in c]
    jrn.set_state(fx.journal_root, job_id, "blocked_host_step",
                  request={**request, "recheck": True})
    runner, tx = resumed([])
    assert txmod.execute_app(tx) == 1                       # ni approuvé ni auto-approuvé
    assert tx.job["state"] == "awaiting_approval"
    assert tx.job["plan"]["host_steps"] == []
    assert not [c for c, _kw in runner.calls if "build" in c]
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "tag"]]
    assert tx.work_dir.exists()                             # le work space reste valable
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_resume_reruns_prepare_after_interruption(tmp_path):
    """Coupure avant la bascule → ``interrupted`` ; la reprise refait la
    préparation : nouveau plan, nouvelle approbation (l'identité de la
    requête est conservée)."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    identity = helpers.identity_request_of(fx)
    job = jrn.create_job(fx.journal_root, kind="app", subject=identity["app_slug"],
                         request={"mode": "update", "identity": identity, "values": {}})
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = _app_tx_of(fx, runner, job["id"])                 # premier plan : 4.11.0
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "awaiting_approval"
    old_sha, job_id = tx.job["plan"]["target_sha"], tx.job["id"]
    # coupure avant la bascule → interrupted ; la cible bouge ; reprise demandée
    jrn.set_state(fx.journal_root, job_id, "interrupted",
                  request={**tx.job["request"], "resume": True})
    new_sha = helpers.publish_app_release(fx, "4.12.0")
    tx = dataclasses.replace(tx, job=jrn.read_job(fx.journal_root, job_id),
                             probe=_healthy("4.12.0"))
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "awaiting_approval"          # nouveau plan, nouvelle approbation
    assert tx.job["plan"]["target_sha"] == new_sha != old_sha
    assert tx.job["plan"]["to_version"] == "4.12.0"
    # jamais de re-marquage vers ``:latest`` avant la bascule : seules les
    # étiquettes de retour arrière de la préparation sont posées (deux fois :
    # un plan par préparation)
    assert {c[3] for c, _kw in runner.calls if c[:2] == ["docker", "tag"]} == {
        "monapp-api:rollback-4.10.0", "monapp-frontend:rollback-4.10.0"}
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_diverged_live_app_ends_failed_without_mutation(tmp_path):
    """L'app vivante a divergé de sa source : le job finit ``failed`` raison
    ``source`` (règle 3), sans aucun ``stop``/``up``, sans événement de
    bascule — nettoyage complet, le vivant intact."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    (fx.app_dir / "LOCAL.md").write_text("divergence locale\n", encoding="utf-8")
    _git("add", "-A", cwd=fx.app_dir)
    _git("commit", "-m", "commit local divergent", cwd=fx.app_dir)
    diverged, live_env = helpers.app_head(fx), (fx.app_dir / ".env").read_bytes()
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "source"
    assert "fast-forward" in tx.job["verdict"]["detail"] and tx.job["verdict"]["remedy"]
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]]
    assert "switch_started" not in [e["type"] for e in jrn.read_events(fx.journal_root, tx.job["id"])]
    assert not tx.work_dir.exists() and not (tx.job_dir / "restore").exists()
    assert _no_worktree_left(tx, fx.app_dir, fx.socle_dir)
    assert helpers.app_head(fx) == diverged and (fx.app_dir / ".env").read_bytes() == live_env
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_switch_detached_live_repo_checks_out_target(tmp_path):
    """Branche détachée entre la préparation et l'approbation : la bascule
    pose la cible en détaché (``checkout --detach``), jamais de ``merge``."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_at_switch(tmp_path, fx)
    target = tx.job["plan"]["target_sha"]
    _git("checkout", "--detach", cwd=fx.app_dir)
    txmod.switch_app(tx)
    assert [c for c, _kw in runner.calls if c[:2] == ["git", "checkout"]] == [
        ["git", "checkout", "--detach", target]]
    assert not [c for c, _kw in runner.calls if c[:2] == ["git", "merge"]]
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=fx.app_dir) == "HEAD"
    assert helpers.app_head(fx) == target
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.11.0"


def test_app_switch_redacts_pat_on_every_command(tmp_path):
    """Règle 6 : TOUTE commande git ou docker de la suite approuvée (point de
    restauration, bascule, purge, libération) passe ``secrets=(pat,)`` ;
    aucun fichier du job ne porte le PAT."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    _set_pat(fx, "ghpXYZ123")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    assert txmod.execute_app(tx) == 0
    commands = [(c, kw) for c, kw in runner.calls if c[0] in ("git", "docker")]
    assert {c[0] for c, _kw in commands} == {"git", "docker"}
    assert [c[:2] for c, _kw in commands if c[0] == "git"][:2] == [["git", "rev-parse"], ["git", "rev-parse"]]
    assert all(kw.get("secrets") == ("ghpXYZ123",) for _c, kw in commands), commands
    assert all("ghpXYZ123" not in " ".join(c) for c, _kw in commands)
    assert all("ghpXYZ123" not in str(v) for _c, kw in commands
               for v in (kw.get("env") or {}).values())             # jamais en clair
    for path in sorted(tx.job_dir.rglob("*")):
        if path.is_file():
            assert "ghpXYZ123" not in path.read_text(encoding="utf-8",
                                                     errors="replace"), path


def test_app_health_gate_without_target_version_checks_status_only(tmp_path, monkeypatch):
    """VERSION absente de l'app cible : la porte de santé contrôle le seul
    statut (``expected=None``) et le plan le signale par un avertissement."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    app_src = helpers._scratch(fx, "app")
    _git("rm", "-q", "VERSION", cwd=app_src)
    _git("commit", "-q", "-m", "release sans VERSION", cwd=app_src)
    _git("push", "-q", "origin", "main", cwd=app_src)
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    assert tx.job["plan"]["to_version"] is None
    assert any("VERSION" in warning for warning in tx.job["plan"]["warnings"])
    seen = []
    real_gate = proc.health_gate

    def spy(url, *, expected_version=None, **kw):
        seen.append(expected_version)
        return real_gate(url, expected_version=expected_version, **kw)

    monkeypatch.setattr(txmod.engine_proc, "health_gate", spy)
    assert txmod.execute_app(tx) == 0
    assert seen == [None]
    assert tx.job["state"] == "succeeded" and tx.job["verdict"]["reason"] == "updated"


# ── Tâche 8 : échecs après la bascule et retour arrière, base comprise ──────


def test_app_rollback_without_restore_point_ends_rollback_failed(tmp_path):
    """Aucun point de restauration : le retour arrière échoue fermé —
    ``rollback_failed`` avec la procédure manuelle en remède, aucune commande
    docker tentée."""
    fx = helpers.make_app_parc(tmp_path)
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    txmod.rollback_app(tx, cause="essai sans filet")
    assert tx.job["state"] == "rollback_failed"
    assert tx.job["verdict"]["reason"] == "rollback_failed"
    assert "essai sans filet" in tx.job["verdict"]["detail"]
    assert tx.job["verdict"]["remedy"]                 # procédure manuelle
    assert not [c for c, _kw in runner.calls if c[0] == "docker"]   # rien tenté


def test_app_health_timeout_rolls_back_with_db_restore(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy_new_only(fx)   # la nouvelle jamais saine, l'ancienne saine à son retour
    assert txmod.execute_app(tx) == 3
    cmds = [" ".join(c) for c, _ in runner.calls]
    assert any("pg_terminate_backend" in c for c in cmds)
    assert any("DROP DATABASE" in c for c in cmds)
    replay = next(k for c, k in runner.calls if "ON_ERROR_STOP=1" in c)
    assert replay["stdin_path"].name == "app_db.sql"
    assert tx.job["state"] == "rolled_back" and helpers.app_head(fx) != tx.job["plan"]["target_sha"]


def test_rollback_captures_the_failed_app_logs_before_stopping(tmp_path):
    """Le verdict doit être expliqué (spéc §7-6 : étape en échec, extrait de
    log, remède). Une fois l'app en échec arrêtée, plus rien ne dit pourquoi
    la porte de santé n'est pas passée (recette VM du 08/12 : api en boucle
    de redémarrage sur un ``PermissionError``, invisible du journal du job).
    Son journal est capturé AVANT l'arrêt du projet ; un échec de capture ne
    retarde ni ne masque le retour arrière."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy_new_only(fx)   # la nouvelle jamais saine, l'ancienne saine à son retour
    assert txmod.execute_app(tx) == 3
    after = _calls_after_switch_up(runner)
    first_cmd, first_kw = after[0]
    assert first_cmd[:2] == ["docker", "compose"] and "logs" in first_cmd
    assert first_cmd[first_cmd.index("-p") + 1] == "monapp"
    assert first_kw["cwd"] == fx.app_dir and first_kw["log_path"].name == "app_failed.log"
    assert "stop" in " ".join(after[1][0])           # puis l'arrêt du projet
    assert tx.job["state"] == "rolled_back"


def test_rollback_survives_a_failing_log_capture(tmp_path):
    """La capture est au mieux : un exécuteur qui lève n'empêche pas le
    retour arrière d'aller au bout."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy_new_only(fx)
    real_call = runner.__call__

    def call(cmd, **kw):
        if "logs" in cmd:
            raise OSError("docker injoignable pour les journaux")
        return real_call(cmd, **kw)

    runner.call = call
    monkey = dataclasses.replace(tx, run=call)
    assert txmod.execute_app(monkey) == 3
    assert tx.job["state"] == "rolled_back"


def _calls_after_switch_up(runner) -> list:
    """Commandes enregistrées APRÈS le ``up -d`` de la bascule : celles du
    retour arrière (et de la fin de job)."""
    up = next(i for i, (c, _kw) in enumerate(runner.calls)
              if c[:2] == ["docker", "compose"] and "up" in c)
    return runner.calls[up + 1:]


def _unhealthy_new_only(fx, new="4.11.0"):
    """Sonde réaliste : la NOUVELLE version ne redevient jamais saine ;
    l'ancienne, revenue en service, est saine à son numéro."""
    def probe(url, *, timeout=0.0):
        live = (fx.app_dir / "VERSION").read_text().strip()
        return ({"status": "starting", "version": live} if live == new
                else {"status": "healthy", "version": live})
    return probe


def test_app_rollback_restores_db_env_repo_and_images(tmp_path):
    """Revue 5 : retour arrière complet — projet arrêté, base relancée puis
    restaurée proprement (connexions terminées, ``DROP``/``CREATE``, replay du
    dump avec code vérifié), ``.env`` restauré, dépôt vivant remis à son SHA
    d'origine sur sa branche, images précédentes re-marquées ``:latest``,
    ``up -d``, porte de santé rejouée sur la version d'origine ; le point de
    restauration consommé est purgé et l'espace de travail libéré."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    live_head = helpers.app_head(fx)
    live_env = (fx.app_dir / ".env").read_bytes()
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy_new_only(fx)                   # la nouvelle, jamais saine
    assert txmod.execute_app(tx) == 3
    assert tx.job["state"] == "rolled_back"
    assert tx.job["verdict"]["reason"] == "rolled_back"
    assert tx.job["verdict"]["detail"] == tx.job["error"]           # detail = cause
    assert tx.job["verdict"]["detail"].startswith("porte de santé non passée")
    assert (tx.job["verdict"]["from_version"], tx.job["verdict"]["to_version"]) == ("4.10.0", "4.11.0")
    assert tx.job["verdict"]["remedy"] is None           # rien à faire à la main
    # le vivant est revenu : version, .env (contenu et mode), dépôt sur main au SHA d'origine
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert (fx.app_dir / ".env").read_bytes() == live_env
    assert os.stat(fx.app_dir / ".env").st_mode & 0o777 == 0o600
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=fx.app_dir) == "main"
    assert helpers.app_head(fx) == live_head
    assert _git("status", "--porcelain", cwd=fx.app_dir) == ""
    # la mécanique, dans l'ordre
    tail = _calls_after_switch_up(runner)
    docker = [(c, kw) for c, kw in tail if c[0] == "docker"]
    assert [c for c, _kw in docker] == [
        ["docker", "compose", "-p", "monapp", "logs", "--no-color", "--tail", "200"],
        ["docker", "compose", "-p", "monapp", "stop"],
        ["docker", "compose", "-p", "monapp", "up", "-d", "postgres"],
        ["docker", "ps",
         "--filter", "label=com.docker.compose.project=monapp",
         "--filter", "label=com.docker.compose.service=postgres",
         "--format", "{{.Names}}"],
        ["docker", "exec", "monapp-postgres", "psql", "-U", "app_user",
         "-d", "postgres", "-c", "SELECT 1"],            # la base relancée répond
        ["docker", "exec", "monapp-postgres", "psql", "-U", "app_user",
         "-d", "postgres", "-c",
         "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
         "WHERE datname = 'app_db' AND pid <> pg_backend_pid()"],
        ["docker", "exec", "monapp-postgres", "psql", "-U", "app_user",
         "-d", "postgres", "-c", 'DROP DATABASE IF EXISTS "app_db"'],
        ["docker", "exec", "monapp-postgres", "psql", "-U", "app_user",
         "-d", "postgres", "-c", 'CREATE DATABASE "app_db" OWNER "app_user"'],
        ["docker", "exec", "-i", "monapp-postgres", "psql", "-U", "app_user",
         "-d", "app_db", "-v", "ON_ERROR_STOP=1"],   # -i : le dump arrive à psql
        ["docker", "tag", "monapp-api:rollback-4.10.0", "monapp-api:latest"],
        ["docker", "tag", "monapp-frontend:rollback-4.10.0", "monapp-frontend:latest"],
        ["docker", "compose", "-p", "monapp", "up", "-d"],
        ["docker", "rmi", "monapp-api:rollback-4.10.0"],
        ["docker", "rmi", "monapp-frontend:rollback-4.10.0"]]
    replay_kw = next(kw for c, kw in docker if "ON_ERROR_STOP=1" in c)
    assert replay_kw["stdin_path"] == tx.job_dir / "restore" / "app_db.sql"
    assert replay_kw["timeout"] == proc.Budgets().dump           # budget dump
    logs_kw = docker[0][1]                 # journal de l'app en échec, borné à 60 s
    assert logs_kw["cwd"] == fx.app_dir and logs_kw["timeout"] == 60.0
    compose = [kw for c, kw in docker
               if c[:2] == ["docker", "compose"] and "logs" not in c]
    assert all(kw["cwd"] == fx.app_dir and kw["timeout"] == proc.Budgets().up for kw in compose)
    assert [c for c, _kw in tail if c[0] == "git" and "worktree" not in c] == [
        ["git", "checkout", "main"],
        ["git", "reset", "--hard", live_head]]       # retour arrière seul
    # fin de job : point de restauration consommé purgé, espace de travail libéré
    assert not (tx.job_dir / "restore").exists()
    assert not tx.work_dir.exists()
    assert _no_worktree_left(tx, fx.app_dir, fx.socle_dir)


def test_app_rollback_failure_keeps_restore_point(tmp_path):
    """Le replay du dump échoue : ``rollback_failed`` — jamais « ✓ Rollback
    terminé » —, la procédure manuelle en remède et le point de restauration
    CONSERVÉ (dump, ``.env``, manifeste), espace de travail compris."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy_new_only(fx)
    _docker_failing(runner, lambda cmd: "ON_ERROR_STOP=1" in cmd)   # le replay rend 1
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "rollback_failed"
    assert tx.job["verdict"]["reason"] == "rollback_failed"
    assert "porte de santé non passée" in tx.job["verdict"]["detail"]
    assert "replay du dump a échoué" in tx.job["verdict"]["detail"]
    remedy = tx.job["verdict"]["remedy"]
    assert remedy and "procédure manuelle" in remedy
    assert "docker compose -p monapp up -d" in remedy        # sous le projet de l'app
    # le dépôt vivant en est encore à la cible : la procédure manuelle le dit
    assert "SHA d'origine" in remedy and "manifeste" in remedy
    restore = tx.job_dir / "restore"
    assert (restore / "manifest.json").exists()
    assert (restore / "app_db.sql").exists() and (restore / "env.bak").exists()
    assert tx.work_dir.exists()                              # conservé pour la reprise
    assert (restore / "env.bak").stat().st_mode & 0o777 == 0o600
    # le retour arrière s'est arrêté là : ni dépôt ni images remis, jamais re-tagué
    assert not [c for c, _kw in _calls_after_switch_up(runner) if c[1] in ("tag", "rmi")]
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.11.0"


@pytest.mark.parametrize("match, nth, expected", [
    (lambda cmd: cmd[:2] == ["docker", "compose"] and "stop" in cmd, 2, "arrêt du projet"),
    (lambda cmd: cmd[:2] == ["docker", "compose"] and "up" in cmd and "postgres" in cmd,
     1, "relance du service postgres"),
    (lambda cmd: "pg_terminate_backend" in " ".join(cmd), 1, "terminaison des connexions"),
    (lambda cmd: "DROP DATABASE" in " ".join(cmd), 1, "DROP DATABASE"),
    (lambda cmd: "CREATE DATABASE" in " ".join(cmd), 1, "CREATE DATABASE"),
    (lambda cmd: "ON_ERROR_STOP=1" in cmd, 1, "replay du dump"),
    (lambda cmd: cmd[1] == "tag" and cmd[3].endswith(":latest"), 1, "re-marquage"),
    (lambda cmd: cmd[:2] == ["docker", "compose"] and cmd[-2:] == ["up", "-d"], 2,
     "up -d a échoué"),
], ids=["stop", "up-postgres", "terminate", "drop", "create", "replay", "retag", "up"])
def test_app_rollback_checks_every_return_code(tmp_path, match, nth, expected):
    """Chaque étape de la mécanique vérifie son code de retour : l'échec de la
    moindre d'entre elles finit en ``rollback_failed`` (jamais ``rolled_back``),
    point de restauration conservé, avec l'étape en cause au détail."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy_new_only(fx)
    _docker_failing(runner, match, nth=nth)
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "rollback_failed"
    assert tx.job["verdict"]["reason"] == "rollback_failed"
    assert expected in tx.job["verdict"]["detail"], tx.job["verdict"]["detail"]
    assert (tx.job_dir / "restore" / "manifest.json").exists()


@pytest.mark.parametrize("missing", ["app_db.sql", "env.bak"])
def test_app_rollback_without_dump_or_env_backup_fails_closed(tmp_path, missing):
    """Point de restauration incomplet (dump ou copie du ``.env`` absente) :
    ``rollback_failed`` AVANT toute commande — jamais un ``DROP`` sans dump à
    rejouer, jamais une app laissée arrêtée pour un constat détectable
    d'avance ; le ``.env`` vivant est intact."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    live_env = (fx.app_dir / ".env").read_bytes()
    txmod.create_restore_point_app(tx)
    (tx.job_dir / "restore" / missing).unlink()
    runner.calls.clear()
    txmod.rollback_app(tx, cause="essai")
    assert tx.job["state"] == "rollback_failed"
    assert missing in tx.job["verdict"]["detail"]
    assert not [c for c, _kw in runner.calls if c[0] == "docker"]
    assert (tx.app_dir / ".env").read_bytes() == live_env
    assert (tx.job_dir / "restore" / "manifest.json").exists()


class _PowerLoss(BaseException):
    """Coupure brutale de l'exécutant — pas une ``Exception`` : le filet du
    job ne l'attrape pas, comme un SIGKILL du sous-processus."""


def _crash_on(runner, match):
    """Coupe l'exécutant (une fois) à la première commande docker vérifiant
    ``match`` ; les autres gardent le comportement programmé."""
    base = runner.script["docker"]
    fired = {"n": 0}

    def docker(cmd, kw):
        if match(cmd) and not fired["n"]:
            fired["n"] += 1
            raise _PowerLoss("coupure")
        return base(cmd, kw)

    runner.script["docker"] = docker


def test_app_recovery_decision_rolls_back_after_switch_started(tmp_path):
    """``decide_recovery`` sur un job APP : bascule attestée par le journal
    (événement ``switch_started``) → ``rollback`` ; coupure avant la borne,
    pendant le point de restauration (drapeau posé, événement absent) →
    ``interrupted``."""
    fx = helpers.make_app_parc(tmp_path / "apres-la-borne")
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path / "apres-la-borne", fx)
    _crash_on(runner, lambda cmd: cmd[:2] == ["docker", "compose"] and "up" in cmd)
    with pytest.raises(_PowerLoss):
        txmod.execute_app(tx)
    job = jrn.read_job(fx.journal_root, tx.job["id"])
    assert (job["state"], job["step"], job["switch_started"]) == ("running", "switch", True)
    assert txmod.decide_recovery(job, jrn.read_events(fx.journal_root, tx.job["id"])) == "rollback"
    fx = helpers.make_app_parc(tmp_path / "avant-la-borne")
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path / "avant-la-borne", fx)
    _crash_on(runner, lambda cmd: "pg_dump" in cmd)
    with pytest.raises(_PowerLoss):
        txmod.execute_app(tx)
    job = jrn.read_job(fx.journal_root, tx.job["id"])
    assert (job["state"], job["switch_started"]) == ("running", True)   # le drapeau…
    assert txmod.decide_recovery(job, jrn.read_events(fx.journal_root, tx.job["id"])) == "interrupted"


def test_app_rolling_back_job_resumes_its_rollback(tmp_path):
    """Coupure pendant la bascule, puis reprise par le démon : le job
    ``rolling_back`` reprend son retour arrière et finit ``rolled_back``
    (retour 3) ; la cause notée par le démon est celle du verdict."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    live_head = helpers.app_head(fx)
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    _crash_on(runner, lambda cmd: cmd[:2] == ["docker", "compose"] and "up" in cmd)
    with pytest.raises(_PowerLoss):
        txmod.execute_app(tx)
    job_id = tx.job["id"]
    assert txmod.decide_recovery(
        jrn.read_job(fx.journal_root, job_id),
        jrn.read_events(fx.journal_root, job_id)) == "rollback"
    cause = ("reprise après coupure : la bascule avait commencé (attestée "
             "par le journal) — retour arrière")
    jrn.set_state(fx.journal_root, job_id, "rolling_back", error=cause)   # comme le démon
    tx = _app_tx_of(fx, runner, job_id)
    tx.probe = _unhealthy_new_only(fx)
    assert txmod.execute_app(tx) == 3
    assert tx.job["state"] == "rolled_back"
    assert tx.job["verdict"]["detail"] == cause
    assert helpers.app_head(fx) == live_head
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert not (tx.job_dir / "restore").exists() and not tx.work_dir.exists()
    assert _no_worktree_left(tx, fx.app_dir, fx.socle_dir)


@pytest.mark.parametrize("vanished, code, state", [
    ("avant", 1, "failed"), ("pendant", 3, "rolled_back")],
    ids=["avant-le-point-de-restauration", "pendant-le-point-de-restauration"])
def test_app_image_missing_fails_clean_or_rolls_back(tmp_path, vanished, code, state):
    """Règle 3 : une image attendue par le ``up -d`` a disparu depuis la
    préparation. Où elle manque décide de l'issue — les images sont
    re-vérifiées AVANT le point de restauration, puis une dernière fois dans
    ``switch_app`` (filet de dernier recours) :

    - ``avant`` : disparue pendant la fenêtre d'approbation → échec propre,
      ``failed`` raison ``image_missing`` (retour 1) : aucun ``tag``/``exec``/
      ``stop``/``up``, pas de point de restauration — jamais un retour
      arrière, base comprise, pour un parc intact ;
    - ``pendant`` : disparue PENDANT le point de restauration (la
      revérification d'avant l'a laissée passer) → la bascule est annoncée,
      ``TxError("image_missing")`` de ``switch_app`` suit le chemin du retour
      arrière (retour 3), le vivant est revenu.
    """
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    live_head = helpers.app_head(fx)
    live_env = (fx.app_dir / ".env").read_bytes()
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    # la 1re inspection de l'image précède le point de restauration, la 2e
    # est celle de ``switch_app``
    _docker_failing(runner, lambda cmd: cmd[1:4] == ["image", "inspect", "monapp-api:latest"],
                    nth=1 if vanished == "avant" else 2)
    tx.probe = _unhealthy_new_only(fx)
    assert txmod.execute_app(tx) == code
    assert tx.job["state"] == state
    assert "monapp-api:latest" in tx.job["verdict"]["detail"]
    assert "introuvables" in tx.job["verdict"]["detail"]
    if vanished == "avant":
        # rien de vivant n'a été touché : ni dump, ni arrêt, ni bascule — les
        # seules commandes docker défont les étiquettes de la préparation
        assert _app_marks(runner) == ["tag:monapp-api", "rmi", "tag:monapp-frontend", "rmi"]
        assert [c for c, _kw in runner.calls if c[:2] == ["docker", "rmi"]] == [
            ["docker", "rmi", "monapp-api:rollback-4.10.0"],
            ["docker", "rmi", "monapp-frontend:rollback-4.10.0"]]
        assert not (tx.job_dir / "restore").exists()
    else:
        # la bascule s'est arrêtée avant son stop : les seules commandes
        # compose sont celles du retour arrière (journal de l'app en échec
        # d'abord, puis l'arrêt)
        assert [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]] == [
            ["docker", "compose", "-p", "monapp", "logs", "--no-color", "--tail", "200"],
            ["docker", "compose", "-p", "monapp", "stop"],
            ["docker", "compose", "-p", "monapp", "up", "-d", "postgres"],
            ["docker", "compose", "-p", "monapp", "up", "-d"]]
    assert helpers.app_head(fx) == live_head and (fx.app_dir / ".env").read_bytes() == live_env
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_switch_up_failure_rolls_back(tmp_path):
    """Le ``up -d`` de la bascule échoue : ``TxError("switch")`` après la borne
    → retour arrière complet → ``rolled_back`` (retour 3)."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    _docker_failing(runner, lambda cmd: cmd[:2] == ["docker", "compose"]
                    and cmd[-2:] == ["up", "-d"], nth=1)
    tx.probe = _unhealthy_new_only(fx)
    assert txmod.execute_app(tx) == 3
    assert tx.job["state"] == "rolled_back"
    assert "up -d a échoué" in tx.job["verdict"]["detail"]
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert not (tx.job_dir / "restore").exists()


def test_app_enospc_at_switch_env_copy_rolls_back_not_failed(tmp_path, monkeypatch):
    """Revue C : une exception non-``TxError`` survenue APRÈS la borne — ici
    ``OSError(ENOSPC)`` à la copie du ``.env`` final vers le vivant — déclenche
    le retour arrière (``rolled_back``), JAMAIS un ``failed`` terminal ; le
    ``.env`` vivant finit intact."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    live_env = (fx.app_dir / ".env").read_bytes()
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    real_copyfile = txmod.shutil.copyfile
    copies = {"n": 0}

    def enospc_at_switch(src, dst, **kw):
        copies["n"] += 1
        if copies["n"] == 2:          # copie n°2 : le .env final → vivant (bascule)
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_copyfile(src, dst)

    monkeypatch.setattr(txmod.shutil, "copyfile", enospc_at_switch)
    tx.probe = _unhealthy_new_only(fx)
    assert txmod.execute_app(tx) == 3
    assert tx.job["state"] == "rolled_back"            # retour arrière, pas ``failed``
    assert (fx.app_dir / ".env").read_bytes() == live_env


def test_app_rollback_redacts_pat_on_every_command(tmp_path):
    """Règle 6 vécue jusqu'au retour arrière : TOUTE commande git ou docker
    (dump, replay psql, reset git, rmi) passe ``secrets=(pat,)`` ; aucun
    fichier du job ne porte le PAT."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    _set_pat(fx, "ghpXYZ123")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy_new_only(fx)
    assert txmod.execute_app(tx) == 3
    commands = [(c, kw) for c, kw in runner.calls if c[0] in ("git", "docker")]
    assert any("reset" in c for c, _kw in commands) and any("rmi" in c for c, _kw in commands)
    assert all(kw.get("secrets") == ("ghpXYZ123",) for _c, kw in commands), commands
    assert all("ghpXYZ123" not in " ".join(c) for c, _kw in commands)
    for path in sorted(tx.job_dir.rglob("*")):
        if path.is_file():
            assert "ghpXYZ123" not in path.read_text(encoding="utf-8",
                                                     errors="replace"), path


def test_app_health_gate_expects_from_version_after_rollback(tmp_path, monkeypatch):
    """Première porte : la version cible ; porte rejouée après le retour
    arrière : la version d'ORIGINE, à son numéro."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy
    seen = []

    def spy(tx_, *, expected):
        seen.append(expected)
        if len(seen) == 1:
            return proc.HealthResult(ok=False, detail="nouvelle version jamais saine")
        return proc.HealthResult(ok=True, detail="ancienne version saine", version=expected)

    monkeypatch.setattr(txmod, "check_health_app", spy)
    assert txmod.execute_app(tx) == 3
    assert seen == ["4.11.0", "4.10.0"]
    assert tx.job["state"] == "rolled_back"


def test_app_rollback_detached_live_repo_returns_to_sha(tmp_path):
    """Dépôt vivant détaché au moment du point de restauration (le manifeste
    ne porte pas de branche) : il revient à son SHA d'origine par
    ``checkout --detach``, jamais par ``reset``."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    live_head = helpers.app_head(fx)
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    _git("checkout", "--detach", cwd=fx.app_dir)       # entre approbation et exécution
    tx.probe = _unhealthy_new_only(fx)
    assert txmod.execute_app(tx) == 3
    git_commands = [c for c, _kw in _calls_after_switch_up(runner)
                    if c[0] == "git" and "worktree" not in c]
    assert git_commands == [["git", "checkout", "--detach", live_head]]
    assert helpers.app_head(fx) == live_head
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=fx.app_dir) == "HEAD"


def test_app_rollback_old_version_unhealthy_reports_it(tmp_path):
    """L'ancienne version non plus ne redevient pas saine : le retour
    arrière a ÉCHOUÉ — jamais de « ✓ Rollback terminé » mensonger (spec
    §13). État ``rollback_failed`` (retour 1) ; le verdict porte la cause
    suivie du constat de la porte de santé rejouée, le remède est la
    procédure manuelle, et le point de restauration est CONSERVÉ : l'admin a
    de quoi réessayer. La mécanique, elle, a bien eu lieu — l'app vivante
    est revenue à l'ancienne version."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "rollback_failed"
    verdict = tx.job["verdict"]
    assert verdict["reason"] == "rollback_failed"
    detail = verdict["detail"]
    assert detail.startswith("porte de santé non passée : ")
    assert "— la porte de santé n'est pas repassée sur 4.10.0 : " in detail
    assert tx.job["error"] == ("la porte de santé n'est pas repassée sur 4.10.0 : "
                               "porte de santé non passée après 0 s : status='starting'")
    assert "procédure manuelle" in verdict["remedy"]
    assert (tx.job_dir / "restore").exists()          # conservé, pas purgé
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_rollback_replay_feeds_the_dump_to_psql(tmp_path):
    """Même garde que pour le Hub : le dump est rejoué par ``docker exec -i``
    — sans ``-i``, ``psql`` ne reçoit rien, rend 0, et la base reste vide
    après ``DROP``/``CREATE`` (recette VM du 08/12 : la table de contrôle
    disparaissait au retour arrière)."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy_new_only(fx)
    assert txmod.execute_app(tx) == 3
    replays = [c for c, kw in runner.calls
               if c[0] == "docker" and "ON_ERROR_STOP=1" in c]
    assert replays == [["docker", "exec", "-i", "monapp-postgres", "psql",
                        "-U", "app_user", "-d", "app_db", "-v", "ON_ERROR_STOP=1"]]


def test_app_prepare_refuses_when_a_running_image_is_unknown_to_the_daemon(tmp_path):
    """Même refus que pour le Hub : un conteneur lance une image que le
    démon ne connaît plus (étiquette ``:latest`` reprise par un build
    postérieur à son démarrage, sans recréation des conteneurs). Avant le
    build, avant toute étiquette ; le service, la cause et la réparation."""
    stdout = _images_stdout(
        api={"ID": "sha256:abc123"},
        frontend={"ID": "sha256:def456", "Repository": "monapp-frontend",
                  "Tag": "latest"},
        postgres={"ID": "sha256:3333", "Repository": "postgres", "Tag": "15-alpine"})
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(script={"docker": _app_docker(images=stdout)})
    _docker_failing_all(runner, lambda cmd: cmd[1:3] == ["image", "inspect"]
                        and cmd[3] == "sha256:abc123")           # No such image
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "restore_point"
    detail, remedy = tx.job["verdict"]["detail"], tx.job["verdict"]["remedy"]
    assert "« api »" in detail and "« frontend »" not in detail
    assert "le démon ne connaît plus" in detail
    assert remedy.endswith(f"cd {fx.app_dir} && docker compose -p monapp up -d "
                           "--force-recreate api")
    docker = _docker_cmds(runner)
    assert not [c for c in docker if c[1] == "tag"]
    assert not [c for c in docker if "build" in c]
    assert not tx.work_dir.exists()
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_app_dry_run_blocked_by_a_host_step_never_applies_after_recheck(tmp_path):
    """Même garde que pour le Hub : un plan à sec bloqué par une étape hôte ne
    s'applique pas après « recontrôler » — verdict ``dry_run``, rien de vivant
    ne bouge, ``:latest`` rendu à l'image en service."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    step = [{"id": "unit:hubctl-update.service", "detail": "gabarit modifié"}]
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = dataclasses.replace(
        _app_tx(fx, runner, probe=_healthy("4.11.0"),
                extra_request={"dry_run": True, "auto_approve": True}), dry_run=True)
    tx.host_check = lambda *a, **k: step
    assert txmod.execute_app(tx) == 1 and tx.job["state"] == "blocked_host_step"
    job_id = tx.job["id"]
    jrn.set_state(fx.journal_root, job_id, "blocked_host_step",
                  request={**tx.job["request"], "recheck": True})
    runner = helpers.HybridRunner(script={"docker": _app_docker()})
    tx = dataclasses.replace(_app_tx_of(fx, runner, job_id), dry_run=True)   # sonde saine : le piège est tendu
    tx.host_check = lambda *a, **k: []
    assert txmod.execute_app(tx) == 0
    job = jrn.read_job(fx.journal_root, job_id)
    assert job["state"] == "succeeded" and job["verdict"]["reason"] == "dry_run"
    docker = _docker_cmds(runner)
    assert not [c for c in docker if c[1] == "exec"]
    assert not [c for c in docker if c[:2] == ["docker", "compose"]]
    assert helpers.app_head(fx) != job["plan"]["target_sha"]
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert docker == [
        ["docker", "tag", "monapp-api:rollback-4.10.0", "monapp-api:latest"],
        ["docker", "rmi", "monapp-api:rollback-4.10.0"],
        ["docker", "tag", "monapp-frontend:rollback-4.10.0", "monapp-frontend:latest"],
        ["docker", "rmi", "monapp-frontend:rollback-4.10.0"]]
    assert not tx.work_dir.exists()


def test_app_prepare_unexpected_exception_after_the_tags_leaves_the_daemon_as_before(tmp_path):
    """Une exception NON ``TxError`` après la pose des étiquettes : elle
    remonte (``failed`` par le moteur), étiquettes défaites, ``:latest`` rendu."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})

    def explode(cmd, kw):
        if cmd[:2] == ["docker", "compose"] and "build" in cmd:
            raise OSError(28, "No space left on device")

    runner.before_call = explode
    tx = _app_tx(fx, runner)
    with pytest.raises(OSError):
        txmod.prepare_app(tx)
    tags = [c for c in _docker_cmds(runner) if c[1] == "tag"]
    assert tags[2:] == [
        ["docker", "tag", "monapp-api:rollback-4.10.0", "monapp-api:latest"],
        ["docker", "tag", "monapp-frontend:rollback-4.10.0", "monapp-frontend:latest"]]
    assert [c for c in _docker_cmds(runner) if c[1] == "rmi"] == [
        ["docker", "rmi", "monapp-api:rollback-4.10.0"],
        ["docker", "rmi", "monapp-frontend:rollback-4.10.0"]]
    assert not tx.work_dir.exists()


def test_app_failure_at_restore_point_undoes_the_prepare_tags(tmp_path):
    """Job approuvé dont le point de restauration échoue avant la bascule :
    ``failed``, rien de vivant n'a bougé, démon comme avant le job."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    _docker_failing_all(runner, lambda cmd: "pg_dump" in cmd)
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "dump"
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]]
    assert [c for c, _kw in runner.calls if c[1] == "tag"] == [
        ["docker", "tag", "monapp-api:rollback-4.10.0", "monapp-api:latest"],
        ["docker", "tag", "monapp-frontend:rollback-4.10.0", "monapp-frontend:latest"]]
    assert [c for c, _kw in runner.calls if c[1] == "rmi"] == [
        ["docker", "rmi", "monapp-api:rollback-4.10.0"],
        ["docker", "rmi", "monapp-frontend:rollback-4.10.0"]]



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
    base = runner.script["docker"]
    left = {"n": failures}

    def docker(cmd, kw):
        if cmd[:2] == ["docker", "exec"] and "psql" in cmd and left["n"] > 0:
            left["n"] -= 1
            return proc.CmdResult(returncode=2)
        return base(cmd, kw)

    runner.script["docker"] = docker
    return left


def test_app_rollback_waits_for_postgres_to_accept_connections(tmp_path, monkeypatch):
    """Retour arrière d'app : le projet est arrêté puis la base relancée —
    postgres n'accepte pas les connexions tout de suite. Sous charge (recette
    VM du 08/12, deux VM à la fois), ``psql`` rendait 2 sur la toute première
    requête : « terminaison des connexions impossible » → ``rollback_failed``,
    l'app restait ARRÊTÉE. Le moteur attend désormais que la base réponde."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy_new_only(fx)       # la nouvelle jamais saine, l'ancienne saine à son retour
    left = _postgres_starting(runner, 2)
    sleeps = _fake_clock(txmod, monkeypatch, tx)
    assert txmod.execute_app(tx) == 3
    assert tx.job["state"] == "rolled_back" and left["n"] == 0
    probes = [c for c, _kw in runner.calls if "SELECT 1" in c]
    assert len(probes) == 3 and all(c[:3] == ["docker", "exec", "monapp-postgres"] for c in probes)
    assert len(sleeps) == 2 and all(0 < s <= 1.0 for s in sleeps)   # on réinterroge, on ne boucle pas à vide


def test_app_rollback_fails_clearly_when_postgres_never_answers(tmp_path, monkeypatch):
    """La base ne répond jamais : le retour arrière attend son budget, puis
    ``rollback_failed`` avec un verdict qui nomme la cause — le point de
    restauration est conservé, jamais un « retour arrière réussi »."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner, tx = _app_ready_to_approve(tmp_path, fx)
    tx.probe = _unhealthy_new_only(fx)
    _postgres_starting(runner, 10 ** 6)
    monkeypatch.setattr(txmod, "_PG_READY_TIMEOUT", 4.0)
    sleeps = _fake_clock(txmod, monkeypatch, tx)
    assert txmod.execute_app(tx) == 1
    assert tx.job["state"] == "rollback_failed"
    assert "n'accepte pas de connexions" in tx.job["verdict"]["detail"]
    assert len([c for c, _kw in runner.calls if "SELECT 1" in c]) == 5
    assert sum(sleeps) <= 4.0 and len(sleeps) == 4
    assert (tx.job_dir / "restore").exists()


def test_undo_rollback_tags_cleans_a_waiting_job_with_a_stale_switch_flag(tmp_path):
    """Revue I-1 : un job coupé pendant son point de restauration (drapeau
    posé, événement ``switch_started`` pas encore écrit) est rattaché
    ``interrupted`` par le démon, repris, et retombe en attente avec le
    drapeau périmé. Son état est un état d'attente : il n'a JAMAIS basculé
    (une bascule exige ``running``) — l'annulation ou l'expiration doit
    défaire les étiquettes de sa préparation. Et jamais pour un job actif :
    en bascule ou en retour arrière, c'est le retour arrière qui décide."""
    fx = helpers.make_app_parc(tmp_path)
    job = jrn.create_job(fx.journal_root, kind="app", subject="monapp", request={})
    jrn.set_state(fx.journal_root, job["id"], "awaiting_approval",
                  switch_started=True,
                  plan={"project": "monapp",
                        "rollback_images": [["api", "rollback-4.10.0"]]})
    calls = []
    undone = txmod.undo_rollback_tags(
        fx.journal_root, job["id"], run=lambda cmd, **kw: calls.append(list(cmd)))
    assert undone == [["api", "rollback-4.10.0"]]
    assert [c[:2] for c in calls] == [["docker", "tag"], ["docker", "rmi"]]
    # un job ACTIF (en bascule, en retour arrière) n'est jamais touché
    jrn.set_state(fx.journal_root, job["id"], "rolling_back", switch_started=True)
    assert txmod.undo_rollback_tags(
        fx.journal_root, job["id"], run=lambda cmd, **kw: calls.append(list(cmd))) == []
    assert len(calls) == 2


def test_app_prepare_failure_of_the_verdict_itself_still_undoes_the_tags(tmp_path, monkeypatch):
    """Revue M-2 : même l'écriture du verdict en échec (ENOSPC typique) ne doit
    pas empêcher la défaite des étiquettes et la purge de l'espace de travail —
    sinon ``:latest`` reste sur un build non approuvé."""
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner(script={"docker": _app_docker()})   # l'app est en service
    # une TxError de la préparation (image attendue manquante APRÈS le build)
    _docker_failing_after_build(runner, lambda cmd: cmd[1:3] == ["image", "inspect"]
                                and cmd[3].endswith(":latest"))
    tx = _app_tx(fx, runner)
    # … et l'écriture du verdict elle-même échoue (ENOSPC typique)
    monkeypatch.setattr(txmod, "_fail",
                        lambda *a, **kw: (_ for _ in ()).throw(
                            OSError(28, "No space left on device")))
    with pytest.raises(OSError):
        txmod.prepare_app(tx)
    tags = [c for c in _docker_cmds(runner) if c[1] == "tag"]
    assert tags[2:] == [                      # posées à la préparation, puis défaites
        ["docker", "tag", "monapp-api:rollback-4.10.0", "monapp-api:latest"],
        ["docker", "tag", "monapp-frontend:rollback-4.10.0", "monapp-frontend:latest"]]
    assert [c for c in _docker_cmds(runner) if c[1] == "rmi"] == [
        ["docker", "rmi", "monapp-api:rollback-4.10.0"],
        ["docker", "rmi", "monapp-frontend:rollback-4.10.0"]]
    assert not tx.work_dir.exists()

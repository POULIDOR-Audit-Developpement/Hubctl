# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_tx — transaction d'app (``AppTx``) et préchecks d'app
(tâche 5 de la livraison 2 du plan « refonte du système de mise à jour »).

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
  suivi sale, fichiers requis, slug) et ne bloque jamais sur du non-suivi.

Les helpers de ce fichier (``_app_tx``, ``_unhealthy``, ``_track``) sont
réutilisés par les tâches 6 à 9.
"""
import dataclasses
import json
import subprocess
import time

import pytest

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
            probe=None) -> txmod.AppTx:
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
                                      "values": values or {}})
    return txmod.AppTx(
        parc_root=fx.parc, state_root=fx.state_root, job=job, run=runner,
        probe=probe if probe is not None else _unhealthy,
        host_check=lambda *a, **k: [], budgets=proc.Budgets())


def _track(fx, name):
    """Pose un fichier de l'app dans l'index : suivi par git, non commité."""
    subprocess.run(["git", "-C", str(fx.app_dir), "add", "--", name],
                   check=True, capture_output=True, text=True)


# ── BaseTx : l'extraction ne change rien pour la livraison 1 ─────────────────


def test_hubtx_unchanged_fields(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    job = helpers.new_hub_job(fx)
    runner = helpers.HybridRunner()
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
    tx = _app_tx(fx, helpers.HybridRunner())            # job avec request identité
    assert tx.app_dir == fx.app_dir and tx.project == "monapp"
    assert tx.env["POSTGRES_DB"] == "app_db"


def test_apptx_job_and_common_context(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    tx = _app_tx(fx, helpers.HybridRunner(), values={"NEW_KEY": "x"})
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
    tx = _app_tx(fx, helpers.HybridRunner())
    assert tx.app_dir == fx.app_dir == fx.parc / "APPS" / "dossier_app"
    assert tx.project == "dossier_app"
    assert tx.identity["app_slug"] == "slug-app"
    assert tx.job["subject"] == "slug-app"


def test_apptx_env_is_empty_without_live_file(tmp_path):
    """Mode installation : l'app n'existe pas encore en vivant."""
    fx = helpers.make_app_parc(tmp_path)
    tx = _app_tx(fx, helpers.HybridRunner(), mode="install")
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
    tx = _app_tx(fx, helpers.HybridRunner())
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
    tx = _app_tx(fx, helpers.HybridRunner())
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
    tx = _app_tx(fx, helpers.HybridRunner())
    assert tx.health_url() == "http://127.0.0.1:9101/api/health"
    (fx.app_dir / ".env").write_text("APP_SLUG=monapp\nAPI_PORT=9202\n")
    assert tx.health_url() == "http://127.0.0.1:9202/api/health"


def test_apptx_health_url_without_api_port_fails_loudly(tmp_path):
    """Pas de port deviné : un ``.env`` sans ``API_PORT`` est un refus
    explicite, jamais une sonde sur un mauvais port."""
    fx = helpers.make_app_parc(tmp_path)
    tx = _app_tx(fx, helpers.HybridRunner())
    (fx.app_dir / ".env").write_text("APP_SLUG=monapp\n")
    with pytest.raises(txmod.TxError) as excinfo:
        tx.health_url()
    assert excinfo.value.reason == "identity"
    assert "API_PORT" in excinfo.value.detail


# ── compose_images : les images réellement en service ────────────────────────

# Sortie réelle de ``docker compose images --format '{{json .}}'`` avec compose
# v5.8.1 (celui du parc) : un objet JSON indenté, cléé par nom de conteneur —
# ni « Service » ni « Image » à l'intérieur : le service se déduit du nom du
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
                   "--format", "{{json .}}"]
    assert kwargs["cwd"] == fx.app_dir and kwargs["log_path"] == log_path
    assert kwargs["capture"] is True  # sans capture, run() ne rend pas stdout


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

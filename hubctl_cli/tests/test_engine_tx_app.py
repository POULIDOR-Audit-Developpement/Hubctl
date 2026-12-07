# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_tx — transaction d'app (``AppTx``) et préchecks d'app
(tâche 5 de la livraison 2 du plan « refonte du système de mise à jour »),
puis préparation d'un job app en mode mise à jour (tâche 6).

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

Les helpers de ce fichier (``_app_tx``, ``_unhealthy``, ``_track``,
``_set_env``, ``_set_pat``, ``_RecordingRunner``) sont réutilisés par les
tâches 6 à 9.
"""
import dataclasses
import json
import os
import shutil
import subprocess
import time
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
        super().__init__()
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


# ── Tâche 6 : préparation d'un job app (update) ──────────────────────────────


def test_app_prepare_builds_plan_without_touching_live_tree(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner(script={"docker": lambda cmd, kw: (
        proc.CmdResult(returncode=1)
        if cmd[:2] == ["docker", "compose"] and "build" in cmd
        else proc.CmdResult(returncode=0))})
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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

    def docker(cmd, kw):
        if cmd[1:3] == ["image", "inspect"] and cmd[3] == "poulidor/socle-api:2.46.0":
            return proc.CmdResult(returncode=1)            # l'image api manque
        return proc.CmdResult(returncode=0)

    runner = helpers.HybridRunner(script={"docker": docker})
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
    runner = helpers.HybridRunner(script={"docker": lambda cmd, kw: (
        proc.CmdResult(returncode=1) if cmd[1:3] == ["image", "inspect"]
        and cmd[3].startswith("poulidor/socle-") else proc.CmdResult(returncode=0))})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx)["already_up_to_date"] is False
    builds = [c for c, _kw in runner.calls if c[:2] == ["docker", "build"]]
    assert [c[c.index("-t") + 1] for c in builds] == [
        "poulidor/socle-api:2.46.0", "poulidor/socle-web:2.46.0"]


def test_app_prepare_existing_socle_images_are_not_rebuilt(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner()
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

    def docker(cmd, kw):
        if cmd[1] == "build":
            return proc.CmdResult(returncode=1)            # le build local échoue
        if cmd[1:3] == ["image", "inspect"] and cmd[3] == "poulidor/socle-web:2.46.0":
            return proc.CmdResult(returncode=1)            # l'image web manque
        return proc.CmdResult(returncode=0)

    runner = helpers.HybridRunner(script={"docker": docker})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "image_missing"
    assert "poulidor/socle-web:2.46.0" in tx.job["verdict"]["detail"]
    assert "hubctl socle build" in (tx.job["verdict"]["remedy"] or "")
    # l'app n'est pas bâtie : sans ses images de base, son build est sans objet
    assert not [c for c, _kw in runner.calls if c[:2] == ["docker", "compose"]]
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
                         "project"}
    assert (plan["kind"], plan["subject"], plan["mode"]) == ("app", "monapp", "update")
    assert plan["identity"] == helpers.identity_request_of(fx)
    assert plan["target_sha"] == target_sha and plan["source_url"] == str(fx.remote_app)
    assert plan["project"] == "monapp" and plan["host_steps"] == []
    assert plan["already_up_to_date"] is False
    # images en service du projet {service: image}, lues depuis le work space
    assert plan["images_expected"] == _IMAGES_EXPECTED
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
    # compose : un build puis la lecture des images, dans le work space,
    # sous le projet de l'identité — jamais sous le vivant
    compose = [(c, kw) for c, kw in runner.calls if c[:2] == ["docker", "compose"]]
    assert [c for c, _kw in compose] == [
        ["docker", "compose", "-p", "monapp", "build"],
        ["docker", "compose", "-p", "monapp", "images", "--format", "{{json .}}"]]
    assert all(kw["cwd"] == work_app for _c, kw in compose)
    assert not [(c, kw) for c, kw in runner.calls
                if c[0] == "docker" and kw.get("cwd")
                and str(fx.app_dir) in str(kw["cwd"]) and str(tx.work_dir) not in str(kw["cwd"])]
    # les tags qu'attendra le up -d sont vérifiés localement (outre le socle)
    inspects = [c[3] for c, _kw in runner.calls
                if c[:3] == ["docker", "image", "inspect"]
                and not c[3].startswith("poulidor/socle-")]
    assert inspects == ["monapp-api:latest", "monapp-frontend:latest"]
    # le vivant est intact : HEAD, VERSION, arbre suivi propre
    assert helpers.app_head(fx) == live_head
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert _git("status", "--porcelain", cwd=fx.app_dir) == ""


def test_app_prepare_uses_real_folder_and_project_when_slug_diverges(tmp_path):
    """Dossier ≠ slug : le work space prend le VRAI dossier et le build le
    VRAI projet compose de l'identité — jamais un projet ``-p <slug>`` fantôme."""
    fx = helpers.make_app_parc(tmp_path, folder="dossier_app", slug="slug-app")
    helpers.publish_app_release(fx, "4.11.0")
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner()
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
    runner = helpers.HybridRunner(script={"docker": lambda cmd, kw: (
        proc.CmdResult(returncode=1)
        if cmd[:2] == ["docker", "compose"] and "build" in cmd
        else proc.CmdResult(returncode=0))})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "build"
    assert "monapp build" in tx.job["verdict"]["detail"]
    assert "build.log" in tx.job["verdict"]["remedy"]
    assert not [c for c, _kw in runner.calls
                if c[:2] == ["docker", "compose"] and "build" not in c]  # pas d'autre compose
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

    def no_app_images(cmd, kw):
        if cmd[1:3] == ["image", "inspect"] and cmd[3].startswith("monapp-"):
            return proc.CmdResult(returncode=1)
        return proc.CmdResult(returncode=0)

    runner = helpers.HybridRunner(script={"docker": no_app_images})
    tx = _app_tx(fx, runner)
    assert txmod.prepare_app(tx) is None
    assert tx.job["state"] == "failed" and tx.job["verdict"]["reason"] == "image_missing"
    assert "monapp-api:latest" in tx.job["verdict"]["detail"]
    assert "monapp-frontend:latest" in tx.job["verdict"]["detail"]
    assert tx.job["verdict"]["remedy"]
    assert not tx.work_dir.exists()
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"

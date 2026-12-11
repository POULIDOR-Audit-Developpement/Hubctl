# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Transaction du Hub — préparation et plan (tâche 8 du plan « refonte du
système de mise à jour », spéc §7-1) ; transaction d'app (livraison 2).

``prepare`` écrit ``plan.json`` et fige tout ce que la bascule devra
exécuter, SANS rien toucher de vivant :

1. pré-checks du parc (``park_checks.run_update_prechecks``) et garde
   disque (< 5 % libre → refus fermé) ;
2. source : fetch HTTPS sur URL explicite (``load_source_config`` puis
   ``resolve_source_url``), PAT jamais en ``argv`` (spéc §10) ;
3. cible : SHA figé du méta sur ``main``, sous-modules fetchés puis
   contrôlés (le gitlink doit exister dans l'historique fetché) ;
4. espace de travail : méta complet + sous-modules materialisés par
   worktrees détachés sous ``work/<job-id>/`` ;
5. ``.env`` final calculé UNE fois (fusion ``.env.example`` + valeurs
   déjà fournies), écrit 0600 dans l'espace de travail — la bascule ne
   repasse jamais par ``sync-env`` ;
6. étiquettes de retour arrière posées AVANT le build sur l'image que le
   conteneur lance réellement, puis build ``docker compose -p <projet>
   build`` dans l'espace de travail, puis vérification locale des tags
   d'images attendus (la bascule ne build pas, spéc §7) ;
7. étapes hôte (``install.sh --check``) — non vide →
   ``blocked_host_step``, avant toute mutation du vivant (le build, lui,
   a déjà eu lieu dans l'espace de travail) ;
8. plan figé → ``awaiting_approval`` (ou fin ``dry_run``).

``prepare_app`` (jobs ``kind=app``, mode mise à jour) suit la même économie
pour une app du parc : l'identité de la requête (dossier réel, projet
compose, source) est validée en premier, un atelier actif refuse avant tout,
la source est celle de l'identité — JAMAIS l'URL du méta —, le socle du work
space est checkout à la version du pin ``APP_SOCLE_VERSION`` (résolu sur le
ref fetché ; sa tête vivante sans pin, sans fetch réseau), ses images
manquantes sont construites localement (jamais pullées), puis build, images
en service et étapes hôte précèdent le plan.

La suite d'un job app — ``execute_app`` — reprend le fil du Hub pour une
cible d'app (livraison 2, tâches 7 et 8) : approbation, point de
restauration (images EN SERVICE des services construits re-marquées, dump de
la base PostgreSQL, ``.env`` vivant copié), bascule courte (contrôles AVANT la
borne, ``.env`` final écrit tel quel, dépôt vivant avancé au SHA cible,
``stop``/``up -d`` sous le projet compose de l'identité — jamais ``make`` ni
``sync-env``), porte de santé sur le numéro de version, verdict ; un échec
après la borne repasse par le retour arrière, base comprise.

Le mode INSTALLATION d'un job app (``request.mode == "install"``, tâche 9)
n'a rien de vivant : l'identité est construite par la CLI à la soumission
(le moteur ne la résout pas), le work space abrite un CLONE RÉEL de la
source (pas un worktree : aucun dépôt vivant d'où le détacher), le ``.env``
y naît de l'``.env.example`` (secrets générés une fois), et la bascule
déplace ce clone vers ``APPS/<dossier>/`` avant le ``up -d``. Sans état
antérieur, pas de point de restauration ni de retour arrière : un échec
après la borne DÉFAIT l'installation (``docker compose down`` sans ``-v``,
dossier créé retiré, ``failed`` raison ``install``) — jamais ``rolled_back``.

Le post-verdict d'une installation (livraison 3, tâche 1) : la porte de
santé passée, :func:`_install_finalize` FINALISE avant le verdict — relance
de l'``api`` puis du ``frontend`` (cert_sync réécrit ``ssl/`` au démarrage
de l'api, nginx charge les certificats au sien), constat du certificat,
synchronisation du coffre (:mod:`hubctl_cli.install_finalize`, hors moteur
pour ses dépendances). Ces opérations hôte que le Hub ne peut pas faire
depuis son conteneur n'ont plus qu'un chemin : le job. Un échec de cette
finalisation n'annule JAMAIS l'installation (l'app tourne) : avertissement
au verdict, sortie 0.

Aucun import différé dans les modules du moteur (spéc §7) : la bascule
remplace les fichiers du parc sous les pieds du job.
"""

import errno
import json
import os
import shutil
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from hubctl_cli import engine_env, engine_git, engine_host, engine_identity
from hubctl_cli import engine_journal
from hubctl_cli import engine_proc, env_manager, hub_state, park_checks, socle
from hubctl_cli import install_finalize

META_BRANCH = "main"
SUBMODULE_BRANCH = "main"
MIN_PERCENT_FREE = 5.0
_IMAGE_INSPECT_TIMEOUT = 60.0


class TxError(Exception):
    """Échec de transaction porteur de sa catégorie : ``reason`` ∈
    {values, dump, prechecks, disk, source, build, image_missing, …},
    ``detail`` lisible et ``remedy`` éventuel."""

    def __init__(self, reason: str, detail: str = "",
                 remedy: str | None = None) -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail
        self.remedy = remedy


@dataclass
class BaseTx:
    """Contexte commun d'une transaction du moteur, Hub ou app (livraison 2,
    tâche 5) : parc, état moteur, job, exécuteurs injectés (``run``,
    ``probe``, ``host_check``) et budgets par étape.
    Mutable : les tests (et la reprise) remplacent la sonde ou la veille
    entre deux phases (Ruling tâche 10 : le plan teste ``tx.probe = …``)."""

    parc_root: Path
    state_root: Path
    job: dict
    run: Callable[..., engine_proc.CmdResult]
    probe: Callable[..., object]
    host_check: Callable[..., list]
    budgets: engine_proc.Budgets
    sleep: Callable[[float], object] = time.sleep
    dry_run: bool = False

    @property
    def journal_root(self) -> Path:
        return engine_journal.journal_root(self.state_root)

    @property
    def job_dir(self) -> Path:
        return engine_journal.job_dir(self.journal_root, str(self.job["id"]))

    @property
    def work_dir(self) -> Path:
        return engine_journal.work_root(self.state_root) / str(self.job["id"])

    def log(self, step: str) -> Path:
        return self.job_dir / "logs" / f"{step}.log"


@dataclass
class HubTx(BaseTx):
    """Transaction du Hub (livraison 1, inchangée) : le méta EST le parc,
    HUB_base son sous-module."""

    @property
    def hub_dir(self) -> Path:
        return self.parc_root / "HUB_base"

    @property
    def meta_dir(self) -> Path:
        return self.parc_root

    @property
    def project(self) -> str:
        return self.hub_dir.name.lower()


# ── Petits utilitaires partagés par toutes les étapes ────────────────────────


def _save(tx: BaseTx, state: str, **fields) -> dict:
    """Change l'état sur disque et synchronise le job de la transaction."""
    updated = engine_journal.set_state(tx.journal_root, str(tx.job["id"]),
                                       state, **fields)
    tx.job.clear()
    tx.job.update(updated)
    return updated


def _verdict(reason: str, detail: str, *, from_version: str | None = None,
             to_version: str | None = None,
             remedy: str | None = None) -> dict:
    return {"reason": reason, "from_version": from_version,
            "to_version": to_version, "detail": detail, "remedy": remedy}


def _fail(tx: BaseTx, error: TxError, *, from_version: str | None = None,
          to_version: str | None = None) -> None:
    """Termine le job en ``failed`` avec la catégorie et le remède de l'erreur."""
    _save(tx, "failed",
          verdict=_verdict(error.reason, error.detail,
                           from_version=from_version, to_version=to_version,
                           remedy=error.remedy),
          error=error.detail or error.reason)


def fail_without_transaction(journal_root: Path, job_id: str, error: TxError) -> None:
    """Termine en ``failed`` un job refusé AVANT toute transaction (requête
    d'app sans identité complète — tâche 11) : verdict de la catégorie de
    l'erreur (``identity``) et de son remède, la cause dans ``error``. Aucun
    espace de travail, aucune commande : rien n'a été lancé."""
    engine_journal.set_state(journal_root, job_id, "failed",
                             verdict=_verdict(error.reason, error.detail,
                                              remedy=error.remedy),
                             error=error.detail or error.reason)


def _read_or_empty(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _copy_atomic(src: Path, dst: Path) -> None:
    """Copie atomique d'un ``.env`` (temporaire dans le même dossier +
    ``os.replace``, à la manière de ``write_json_atomic``) : un ENOSPC ou
    toute erreur pendant la copie laisse la destination INTACTE — jamais un
    ``.env`` vivant tronqué, le Hub reste pilotable (revue C). Le mode du
    source est reporté sur le temporaire avant le remplacement."""
    dst = Path(dst)
    tmp = dst.with_name(dst.name + ".tmp")
    try:
        shutil.copyfile(src, tmp)
        shutil.copymode(src, tmp)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink()


def _live_version(tx: HubTx) -> str | None:
    return _read_or_empty(tx.hub_dir / "VERSION").strip() or None


def _write_plan(tx: BaseTx, plan: dict) -> None:
    engine_journal.write_json_atomic(tx.job_dir / "plan.json", plan)


def _release_workspace(tx: BaseTx,
                       worktree_items: list[tuple[Path, str, Path]], *,
                       run: Callable[..., engine_proc.CmdResult] | None = None
                       ) -> None:
    """Libère les worktrees et supprime l'espace de travail (fin de job).
    ``run`` : l'exécuteur des commandes git de libération — celui de la
    transaction par défaut."""
    if worktree_items:
        engine_git.release_worktrees(tx.run if run is None else run, worktree_items,
                                     log_path=tx.log("workspace"))
    shutil.rmtree(tx.work_dir, ignore_errors=True)


# ── Lecture du compose et des images ─────────────────────────────────────────


def build_services(compose_text: str) -> list[str]:
    """Services qui portent un bloc ``build:``, dans l'ordre du fichier.

    Lecture stdlib, sans YAML : clés de service à deux espaces sous
    ``services:``, blocs ``build:`` à quatre (convention du parc).
    """
    services: list[str] = []
    in_services = False
    current: str | None = None
    for raw in compose_text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_services = stripped == "services:"
            current = None
            continue
        if not in_services:
            continue
        key = stripped.split("#", 1)[0].strip()
        if indent == 2 and key.endswith(":"):
            current = key[:-1].strip()
            continue
        if current is not None and key == "build:" and current not in services:
            services.append(current)
    return services


def image_name(project: str, service: str, tag: str = "latest") -> str:
    """Nom d'image attendu par le ``up -d`` vivant : les composes du parc ne
    déclarent pas d'``image:`` → ``<projet>-<service>:<tag>`` (spéc §7)."""
    return f"{project}-{service}:{tag}"


def non_postgres_data_warnings(compose_texts: list[str]) -> list[str]:
    """Avertissements du plan d'app pour les données que le retour arrière ne
    restaure PAS (livraison 2, ruling T12) : le point de restauration ne
    couvre que la base PostgreSQL — un service doté d'un bloc ``volumes:``
    dont l'image n'est pas ``postgres*`` (service construit compris) garde
    ses données hors de tout dump. Un avertissement par service, dans l'ordre
    du fichier et sans doublon ; ``[]`` sinon. Le moteur le produit, la CLI
    l'affiche."""
    order: list[str] = []
    images: dict[str, str] = {}
    with_volumes: set[str] = set()
    for compose_text in compose_texts:
        for service, indent, key in _service_lines(compose_text):
            if indent == 2:
                if service not in order:
                    order.append(service)
                continue
            if indent != 4:
                continue
            name, _sep, value = key.partition(":")
            if name.strip() == "image":
                images[service] = value.strip().strip("\"'")
            elif name.strip() == "volumes":
                with_volumes.add(service)
    return [f"retour arrière sans restauration de données pour le service "
            f"{service}"
            for service in order
            if service in with_volumes
            and not images.get(service, "").startswith("postgres")]


def _service_lines(compose_text: str) -> Iterator[tuple[str, int, str]]:
    """Lignes utiles d'un compose, sans YAML : ``(service, indentation,
    clé)``, dans l'ordre du fichier — même lecture que :func:`build_services`
    (clés de service à deux espaces sous ``services:``, attributs en
    dessous, commentaires ignorés ; convention du parc)."""
    in_services = False
    current: str | None = None
    for raw in compose_text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_services = stripped == "services:"
            current = None
            continue
        if not in_services:
            continue
        key = stripped.split("#", 1)[0].strip()
        if indent == 2 and key.endswith(":"):
            current = key[:-1].strip()
        if current is not None:
            yield current, indent, key


def service_names(compose_text: str) -> list[str]:
    """Services déclarés par un compose, dans l'ordre du fichier."""
    return [service for service, indent, _key in _service_lines(compose_text)
            if indent == 2]


def service_images(compose_text: str) -> dict[str, str]:
    """``{service: image}`` des services qui déclarent ``image:`` (valeur
    dépouillée de ses guillemets), dans l'ordre du fichier."""
    images: dict[str, str] = {}
    for service, indent, key in _service_lines(compose_text):
        if indent == 4 and key.startswith("image:"):
            images[service] = key[len("image:"):].strip().strip("\"'")
    return images


def db_target(tx: HubTx) -> tuple[str, str, str]:
    """(conteneur, utilisateur, base) lus dans le ``.env`` vivant : le
    conteneur du Hub est ``hub-db``, ``POSTGRES_USER`` (défaut ``hubadmin``)
    et ``POSTGRES_DB`` (défaut ``hub_auth``)."""
    values = env_manager.read_env(tx.hub_dir / ".env")
    return ("hub-db",
            values.get("POSTGRES_USER") or "hubadmin",
            values.get("POSTGRES_DB") or "hub_auth")


# ── Transaction d'app (jobs kind=app, livraison 2) ──────────────────────────
#
# L'identité d'une app (dossier réel, projet compose, source, slug) est résolue
# par la CLI à la soumission et voyage dans ``job["request"]["identity"]`` : la
# transaction n'en déduit rien du slug. Dossier ≠ slug dans le parc — jamais
# de projet compose fantôme ``-p <slug>``.

_APP_COMPOSE = "docker-compose.yml"

# Budget des lectures docker rapides (docker ps, compose images), en secondes.
_DOCKER_READ_TIMEOUT = 60.0


@dataclass
class AppTx(BaseTx):
    """Contexte d'une transaction d'app : dossier réel de l'app, projet
    compose et ``.env`` vivant, tous lus dans l'identité de la requête."""

    @property
    def identity(self) -> dict:
        """Identité de la requête du job ; ``{}`` si la demande n'en porte
        pas (un job incomplet est refusé avant la transaction)."""
        return dict((self.job.get("request") or {}).get("identity") or {})

    @property
    def app_dir(self) -> Path:
        """Dossier RÉEL de l'app dans le parc : ``APPS/<dossier>`` de
        l'identité — le dossier, jamais le slug."""
        return self.parc_root / "APPS" / str(self.identity["folder"])

    @property
    def socle_dir(self) -> Path:
        """Checkout HUBsocle du parc."""
        return self.parc_root / "HUBsocle"

    @property
    def project(self) -> str:
        """Projet compose de l'app : celui de l'identité."""
        return str(self.identity["compose_project"])

    @property
    def env(self) -> dict[str, str]:
        """Valeurs du ``.env`` vivant de l'app ; ``{}`` si le fichier est
        absent (installation : rien n'existe encore)."""
        return engine_env.parse_env(_read_or_empty(self.app_dir / ".env"))

    @property
    def pg_service(self) -> str:
        """Service compose portant l'image PostgreSQL (``image: postgres…``) ;
        ``TxError("db")`` s'il n'y en a pas."""
        compose_path = self.app_dir / _APP_COMPOSE
        for service, image in service_images(
                _read_or_empty(compose_path)).items():
            if image.startswith("postgres"):
                return service
        raise TxError(
            "db", f"aucun service à image postgres dans {compose_path}",
            remedy="le docker-compose.yml de l'app doit porter la base dans "
                   "un service `image: postgres…`")

    def db_target(self, *, secrets: tuple[str, ...] = ()) -> tuple[str, str, str]:
        """(conteneur, utilisateur, base) de l'app : conteneur résolu par les
        labels compose (:func:`db_container`), ``POSTGRES_USER`` et
        ``POSTGRES_DB`` du ``.env`` vivant. ``secrets`` : valeurs rédigées
        des journaux de la lecture docker (PAT de l'hôte)."""
        values = self.env
        return (db_container(self, secrets=secrets),
                values.get("POSTGRES_USER") or "",
                values.get("POSTGRES_DB") or "")

    def health_url(self) -> str:
        """Porte de santé de l'app : ``/api/health`` sur le port API publié
        (``API_PORT`` du ``.env`` vivant). Port absent →
        ``TxError("identity")`` : jamais un port deviné."""
        port = self.env.get("API_PORT", "").strip()
        if not port:
            raise TxError(
                "identity", f"API_PORT absent du .env de {self.app_dir}",
                remedy="renseigner API_PORT dans le .env de l'app, puis "
                       "relancer")
        return f"http://127.0.0.1:{port}/api/health"


def db_container(tx: AppTx, *, secrets: tuple[str, ...] = ()) -> str:
    """Nom du conteneur PostgreSQL de l'app, résolu par les labels compose
    (projet + service) : le template pose ``container_name:
    ${APP_SLUG}-postgres``, le nom réel ne se déduit donc PAS du projet.
    ``TxError("db")`` si docker échoue ou si aucun conteneur ne répond.
    ``secrets`` : valeurs rédigées du journal de la commande."""
    result = tx.run(
        ["docker", "ps",
         "--filter", f"label=com.docker.compose.project={tx.project}",
         "--filter", f"label=com.docker.compose.service={tx.pg_service}",
         "--format", "{{.Names}}"],
        log_path=tx.log("db"), capture=True, timeout=_DOCKER_READ_TIMEOUT,
        secrets=secrets)
    if result.returncode != 0:
        raise TxError("db", f"docker ps a échoué (code {result.returncode})",
                      remedy="voir logs/db.log dans le dossier du job")
    names = result.stdout.strip().splitlines()
    if not names:
        raise TxError(
            "db", f"aucun conteneur {tx.pg_service} en service pour le "
                  f"projet {tx.project}",
            remedy="vérifier que l'app est démarrée : docker compose -p "
                   f"{tx.project} ps")
    return names[0].strip()


def compose_images(run, workdir: Path, project: str, *,
                   log_path: Path) -> dict[str, str]:
    """``{service: image:tag}`` des images réellement en service dans le
    projet compose — autoritaire, même si le compose déclare ``image:`` ;
    l'``ID`` de l'image quand elle n'est plus étiquetée (après un build,
    celle de l'ancien conteneur).

    ``docker compose -p <projet> images --format json`` — la forme
    MOT-CLÉ : un gabarit Go (``--format '{{json .}}'``) est REFUSÉ par
    ``docker compose images``, même sur Compose v5.8.1 (« format value
    "{{json .}}" could not be parsed: parsing failed », code 1 — constaté
    sur le poste de dev et sur la VM de recette du 08/12, où toute mise à
    jour d'app s'arrêtait en ``image_missing``). La sortie varie selon la
    version de compose et toutes se lisent ici, en stdlib : tableau
    d'objets (v5.8.1 : ``ContainerName``, ``ID``, ``Repository``, ``Tag``),
    objet cléé par nom de conteneur, ou un objet JSON par ligne. Seules les
    versions anciennes nomment le service : sinon il se déduit du nom du
    conteneur et des services déclarés par le ``docker-compose.yml`` de
    ``workdir`` ; à défaut, l'image reste rapportée sous le nom du
    conteneur. ``TxError("images")`` si la commande échoue ou si sa sortie
    n'est pas du JSON."""
    result = run(["docker", "compose", "-p", project, "images", "--format",
                  "json"],
                 cwd=Path(workdir), log_path=log_path, capture=True,
                 timeout=_DOCKER_READ_TIMEOUT)
    if result.returncode != 0:
        raise TxError(
            "images", f"docker compose -p {project} images a échoué "
                      f"(code {result.returncode})",
            remedy=f"voir {log_path} dans le dossier du job")
    declared = service_names(_read_or_empty(Path(workdir) / _APP_COMPOSE))
    return _images_from_output(result.stdout, declared, project)


def _json_values(text: str) -> Iterator[object]:
    """Valeurs JSON successives d'une sortie docker, quelle qu'en soit la
    mise en forme (tableau, objet, un objet par ligne, objets concaténés) ;
    ``TxError("images")`` si elle n'est pas du JSON."""
    decoder = json.JSONDecoder()
    position, length = 0, len(text)
    while position < length:
        while position < length and text[position].isspace():
            position += 1
        if position >= length:
            return
        try:
            value, position = decoder.raw_decode(text, position)
        except ValueError as error:
            raise TxError(
                "images", "sortie de docker compose images illisible") from error
        yield value


def _service_of_container(container: str, declared: list[str],
                          project: str) -> str:
    """Service d'un conteneur d'après son nom : nommage compose par défaut
    ``<projet>-<service>[-<réplique>]``, ou ``container_name:`` (template :
    ``${APP_SLUG}-<service>``) — le plus long des services déclarés qui
    termine le nom. Le nom du conteneur lui-même si rien ne correspond."""
    body = container.removeprefix(f"{project}-")
    if body != container:
        if body in declared:
            return body
        head, _, replica = body.rpartition("-")
        if replica.isdigit() and head in declared:
            return head
    for service in sorted(declared, key=len, reverse=True):
        if container.endswith(f"-{service}"):
            return service
    return container


def _images_from_output(text: str, declared: list[str],
                        project: str) -> dict[str, str]:
    """``{service: image}`` d'une sortie de ``docker compose images`` :
    ``Repository:Tag`` quand l'image est étiquetée ; son ``ID`` sinon (une
    image qui a perdu son étiquette — après un build, celle de l'ancien
    conteneur — n'a pas d'autre référence exacte : jamais un ``:latest``
    deviné, qui désignerait l'image neuve) ; ``Image`` en dernier recours
    (versions anciennes de compose)."""
    images: dict[str, str] = {}
    for value in _json_values(text):
        if isinstance(value, list):
            entries = [(None, item) for item in value]
        elif isinstance(value, dict) and value and all(
                isinstance(item, dict) for item in value.values()):
            entries = list(value.items())          # cléé par nom de conteneur
        elif isinstance(value, dict):
            entries = [(None, value)]
        else:
            entries = []
        for container, info in entries:
            if not isinstance(info, dict):
                continue
            name = (container or info.get("ContainerName")
                    or info.get("Container"))
            service = info.get("Service") or _service_of_container(
                str(name or ""), declared, project)
            repository, tag = (str(info.get("Repository") or ""),
                               str(info.get("Tag") or ""))
            image = (f"{repository}:{tag}" if repository and tag
                     else str(info.get("ID") or info.get("Image") or ""))
            if service and image:
                images[str(service)] = image
    return images


# ── Étapes internes de la préparation ────────────────────────────────────────


def _resolve_submodules(tx: HubTx, target_sha: str, pat: str | None,
                        fetch_log: Path) -> tuple[str | None, str, list[tuple[str, str]]]:
    """Fetch de chaque sous-module du ``.gitmodules`` cible (branche
    ``main`` par défaut) puis contrôle du gitlink : ``(to_version, chemin
    HUB_base, [(chemin, sha figé), …])``. ``TxError("source")`` sinon."""
    modules = engine_git.gitmodules_at(tx.run, tx.meta_dir, target_sha,
                                       log_path=fetch_log)
    links = engine_git.gitlink_shas(tx.run, tx.meta_dir, target_sha,
                                    log_path=fetch_log)
    resolved: list[tuple[str, str]] = []
    hub_rel: str | None = None
    to_version: str | None = None
    for name, info in modules.items():
        path = info.get("path") or name
        live = tx.parc_root / path
        if not (live / ".git").exists():
            raise TxError("source", f"sous-module {path} absent du parc vivant",
                          remedy=f"git -C {tx.parc_root} submodule update --init --recursive")
        url = engine_git.effective_submodule_url(tx.run, tx.meta_dir, name,
                                                 info.get("url") or "",
                                                 log_path=fetch_log)
        engine_git.fetch_ref(tx.run, live, url, SUBMODULE_BRANCH, pat=pat,
                             log_path=fetch_log, timeout=tx.budgets.fetch)
        link_sha = links.get(path)
        if link_sha is None:
            raise TxError("source",
                          f"le méta cible ne fige pas le sous-module {path}",
                          remedy="vérifier la branche suivie du méta")
        if not engine_git.has_commit(tx.run, live, link_sha, log_path=fetch_log):
            # Gitlink hors de la branche suivie (commit d'une pull request,
            # d'une branche secondaire) : le demander à la source par son SHA
            # explicite AVANT de refuser (livraison 2, tâche 1). Un échec ici
            # ne change rien : le refus expliqué suit, inchangé.
            try:
                engine_git.fetch_commit(tx.run, live, url, link_sha, pat=pat,
                                        log_path=fetch_log,
                                        timeout=tx.budgets.fetch)
            except engine_git.SourceError:
                pass
        if not engine_git.has_commit(tx.run, live, link_sha, log_path=fetch_log):
            raise TxError(
                "source",
                f"le commit figé du sous-module {path} ({link_sha[:7]}) est "
                "introuvable dans la branche suivie de la source",
                remedy="vérifier la source : le pointeur du méta doit exister côté source")
        resolved.append((path, link_sha))
        if name == "HUB_base":
            hub_rel = path
            to_version = engine_git.target_version(tx.run, live, link_sha,
                                                   log_path=fetch_log)
    if hub_rel is None:
        raise TxError("source", "le méta cible ne déclare pas de sous-module HUB_base",
                      remedy="vérifier la branche suivie du méta")
    return to_version, hub_rel, resolved


def _prepare_env(tx: HubTx, target_hub: Path) -> dict:
    """Calcule le ``.env`` final UNE fois : fusion de l'``.env.example`` de
    la cible dans l'``.env`` vivant, puis valeurs déjà fournies
    (``job["request"]["values"]``). Écrit 0600 dans l'espace de travail et
    retourne ``{"added", "removed", "missing_required"}`` pour le plan."""
    return _write_final_env(tx, target_hub, tx.hub_dir / ".env")


def _compose_texts(target_dir: Path) -> list[str]:
    """Textes des composes d'une cible (``docker-compose*.yml``), par nom de
    fichier — Hub et app, même lecture (variables obligatoires, avertissements)."""
    return [_read_or_empty(path)
            for path in sorted(Path(target_dir).glob("docker-compose*.yml"))]


def _write_final_env(tx: BaseTx, target_dir: Path, live_env: Path, *,
                     align: dict[str, str] | None = None) -> dict:
    """Corps commun de la fusion du ``.env`` (Hub et app) : fusion de
    l'``.env.example`` de la cible (``target_dir``) dans le ``.env`` vivant
    (``live_env``, jamais écrit), variables obligatoires lues sur les
    composes de la cible, puis valeurs déjà fournies
    (``job["request"]["values"]``), puis ``align`` — les alignements que
    ``sync-env`` aurait écrits et que la bascule ne rejouera jamais (côté
    app : ``APP_VERSION`` = ``VERSION`` de la cible, argument de build).
    Écrit le résultat 0600 dans l'espace de travail et retourne
    ``{"added", "removed", "missing_required"}``."""
    example_text = _read_or_empty(target_dir / ".env.example")
    required = engine_env.required_vars(*_compose_texts(target_dir))
    merge = engine_env.merge_env(example_text, _read_or_empty(live_env), required)
    values = dict((tx.job.get("request") or {}).get("values") or {})
    final_text = engine_env.apply_values(merge.text, values)
    if align:
        final_text = engine_env.apply_values(final_text, align)
    missing = sorted(key for key in required
                     if not engine_env.parse_env(final_text).get(key, "").strip())
    env_path = target_dir / ".env"
    env_path.write_text(final_text, encoding="utf-8")
    os.chmod(env_path, 0o600)
    return {"added": merge.added, "removed": merge.removed,
            "missing_required": missing}


def _build(tx: HubTx | AppTx, target_dir: Path, *,
           secrets: tuple[str, ...] = ()) -> None:
    """Build des images dans l'espace de travail, par ``docker compose -p
    <projet> build`` direct — jamais ``make build``, qui relancerait
    ``sync-env`` (spéc §7)."""
    result = tx.run(["docker", "compose", "-p", tx.project, "build"],
                    cwd=target_dir, log_path=tx.log("build"),
                    timeout=tx.budgets.build, secrets=secrets)
    if result.returncode != 0:
        raise TxError("build",
                      f"docker compose -p {tx.project} build a échoué "
                      f"(code {result.returncode})",
                      remedy="voir logs/build.log dans le dossier du job")


def _unknown_images(tx: BaseTx, sources: dict[str, str], *,
                     secrets: tuple[str, ...] = ()) -> list[tuple[str, str]]:
    """``[(service, référence)]`` des images sources que le démon ne connaît
    pas (``docker image inspect`` en échec) — lecture seule."""
    unknown: list[tuple[str, str]] = []
    for service, source in sources.items():
        result = tx.run(["docker", "image", "inspect", source],
                        log_path=tx.log("restore_images"),
                        timeout=_IMAGE_INSPECT_TIMEOUT, secrets=secrets)
        if result.returncode != 0:
            unknown.append((service, source))
    return unknown


def _unknown_image_text(project: str, unknown: list[tuple[str, str]],
                        workdir: Path | None) -> tuple[str, str]:
    """(détail, remède) du refus « image source inconnue du démon » — une
    image désignée par son identifiant a perdu son étiquette au profit d'un
    build postérieur ; une image désignée par son nom n'existe pas."""
    where = f"cd {workdir} && " if workdir is not None else ""
    by_id = [(service, ref) for service, ref in unknown if ref.startswith("sha256:")]
    by_name = [(service, ref) for service, ref in unknown if not ref.startswith("sha256:")]
    parts: list[str] = []
    if by_id:
        parts.append(
            "le conteneur de " + ", ".join(f"« {service} »" for service, _ref in by_id)
            + " lance une image que le démon ne connaît plus ("
            + ", ".join(ref[:19] + "…" for _service, ref in by_id)
            + ") : son étiquette a été reprise par un build postérieur à son "
              "démarrage, sans que les conteneurs soient recréés (build à la "
              "main, ou plan à sec d'une version antérieure du moteur) — le "
              "plus souvent sans changement, mais le moteur ne peut pas le "
              "prouver")
    if by_name:
        parts.append(
            "aucun conteneur en service pour "
            + ", ".join(f"« {service} »" for service, _ref in by_name)
            + " et image introuvable : " + ", ".join(ref for _service, ref in by_name))
    detail = ("impossible de poser l'étiquette de retour arrière : "
              + " ; ".join(parts)
              + ". Sans l'image en service, un retour arrière n'aurait rien à restaurer.")
    # --force-recreate est OBLIGATOIRE : quand :latest contient le même
    # manifeste que le conteneur (build en cache : l'index seul a changé),
    # « up -d » ne recrée rien — remède rendu 0, état inchangé (recette VM du
    # 08/12). Limité aux services fautifs : la base et les autres services ne
    # redémarrent pas pour autant.
    if by_name:
        remedy = (f"construire puis démarrer les services absents, et relancer : {where}"
                  f"docker compose -p {project} up -d --build "
                  + " ".join(service for service, _ref in by_name))
    else:
        remedy = ("recréer ces conteneurs depuis les images en cours (ils redémarrent), "
                  f"puis relancer : {where}docker compose -p {project} up -d "
                  "--force-recreate " + " ".join(service for service, _ref in by_id))
    return detail, remedy


def _tag_rollback_images(tx: BaseTx, project: str, built: list[str],
                         running: dict[str, str], from_version: str, *,
                         secrets: tuple[str, ...] = (),
                         fallback_to_names: bool = False,
                         workdir: Path | None = None) -> list[list[str]]:
    """Pose AVANT le build l'étiquette de retour arrière de chaque service
    construit : ``<projet>-<service>:rollback-<version courante>``, sur
    l'image que son conteneur lance RÉELLEMENT (``running``, lu par
    :func:`compose_images` — référence exacte : identifiant ou
    ``dépôt:étiquette`` d'alors).

    Pourquoi avant : un build prend son nom (``:latest``) à l'image qui le
    portait. Après lui, plus rien ne désigne l'ancienne — sur le magasin
    containerd d'une installation fraîche (Docker 29), elle a même disparu
    du démon alors qu'un conteneur la lance encore (recette VM du 08/12 :
    « No such image » côté app ; côté Hub, l'étiquette « de retour arrière »
    désignait l'image NEUVE). Retourne ``[[service, étiquette]]`` pour le
    manifeste. ``TxError("restore_point")`` sans image en service pour un
    service construit — sauf ``fallback_to_names`` (le Hub : ses images
    portent par convention le nom attendu, et le nom vaut encore pour
    l'ancienne image AVANT le build)."""
    tag = f"rollback-{from_version}"
    # les garde-fous passent AVANT le premier tag : un service construit sans
    # image en service arrête tout, aucune étiquette orpheline
    sources: dict[str, str] = {}
    missing = [service for service in built
               if not (running.get(service)
                       or (fallback_to_names and image_name(project, service)))]
    for service in built:
        sources[service] = (running.get(service) or image_name(project, service))
    if missing:
        raise TxError(
            "restore_point",
            "aucune image en service pour le ou les services construits : "
            + ", ".join(missing),
            remedy=f"vérifier que le projet {project} est démarré "
                   f"(docker compose -p {project} ps), puis relancer — sans "
                   "l'image en service, le retour arrière n'aurait rien à "
                   "restaurer")
    # Chaque source doit être connue du démon, et le contrôle passe AVANT le
    # premier tag : un conteneur peut lancer une image que le démon ne connaît
    # plus. Sur le magasin containerd d'une installation cliente, un build —
    # même entièrement en cache — donne à ``:latest`` une nouvelle identité
    # (l'index OCI porte une attestation de provenance régénérée) : les
    # conteneurs déjà lancés gardent l'ancienne, que le démon ne sait plus
    # désigner. Un build à la main sans recréation, ou un plan à sec sous le
    # moteur 0.29.0, suffisent (recette VM du 08/12). Nommer l'image sans
    # pouvoir la marquer, c'est promettre un retour arrière qui n'aurait rien
    # à restaurer : refus expliqué, rien n'est posé.
    unknown = _unknown_images(tx, sources, secrets=secrets)
    if unknown:
        detail, remedy = _unknown_image_text(project, unknown, workdir)
        raise TxError("restore_point", detail, remedy=remedy)
    images: list[list[str]] = []
    for service in built:
        source = sources[service]
        target = image_name(project, service, tag)
        result = tx.run(["docker", "tag", source, target],
                        log_path=tx.log("restore_images"),
                        timeout=_IMAGE_INSPECT_TIMEOUT, secrets=secrets)
        if result.returncode != 0:
            raise TxError(
                "restore_point",
                f"tag de restauration impossible pour {source} "
                f"(code {result.returncode})",
                remedy=f"vérifier que l'image est connue du démon : "
                       f"docker image inspect {source}")
        images.append([service, tag])
    _note_rollback_tags(tx, project, images)
    return images


def _verify_rollback_images(tx: BaseTx, project: str,
                            images: list[list[str]], *,
                            secrets: tuple[str, ...] = ()) -> None:
    """Le point de restauration ne re-marque rien : il contrôle que les
    étiquettes posées à la préparation existent toujours ; une disparue →
    ``TxError("restore_point")``, avant la moindre mutation."""
    for service, tag in images:
        name = image_name(project, service, tag)
        result = tx.run(["docker", "image", "inspect", name],
                        log_path=tx.log("restore_point"),
                        timeout=_IMAGE_INSPECT_TIMEOUT, secrets=secrets)
        if result.returncode != 0:
            raise TxError(
                "restore_point",
                f"l'image de retour arrière {name} a disparu depuis la "
                "préparation",
                remedy="relancer la mise à jour : la préparation repose "
                       "l'étiquette de retour arrière")


def _undo_rollback_tags(tx: BaseTx, project: str, images: list[list[str]], *,
                        secrets: tuple[str, ...] = ()) -> None:
    """Job NON APPLIQUÉ (dry-run, échec avant la bascule) : rend ``:latest``
    à l'image en service et retire l'étiquette de retour arrière que la
    préparation a posée — le démon retrouve son état d'avant le job, l'image
    construite et non approuvée cesse d'être désignée par le nom qu'attend
    le ``up -d`` vivant. Au mieux : ne lève jamais."""
    for service, tag in images:
        live = image_name(project, service)
        rollback = image_name(project, service, tag)
        for cmd in (["docker", "tag", rollback, live], ["docker", "rmi", rollback]):
            try:
                tx.run(cmd, log_path=tx.log("restore_images"),
                       timeout=_IMAGE_INSPECT_TIMEOUT, secrets=secrets)
            except Exception:
                pass


# postgres vient d'être (re)démarré : délai accordé pour accepter des
# connexions avant la première requête du retour arrière. Recette VM du
# 08/12, deux VM à la fois : ``psql`` rendait 2 sur la toute première requête
# (« terminaison des connexions impossible ») → ``rollback_failed``, l'app
# restait ARRÊTÉE. Sans charge, la base était prête à temps.
_PG_READY_TIMEOUT = 120.0
_PG_READY_TICK = 1.0


def _wait_postgres(tx: BaseTx, psql: Callable[..., engine_proc.CmdResult], *,
                   budget: float | None = None) -> None:
    """Attend que la base accepte les connexions (``SELECT 1``) — on
    réinterroge, on ne boucle pas à vide. ``TxError("rollback")`` au bout du
    budget : un retour arrière dont la base ne répond pas est un échec
    nommé, jamais une requête lancée à l'aveugle."""
    budget = _PG_READY_TIMEOUT if budget is None else budget
    deadline = time.monotonic() + budget
    while True:
        result = psql("-d", "postgres", "-c", "SELECT 1")
        if result.returncode == 0 and not result.timed_out:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TxError(
                "rollback",
                f"la base n'accepte pas de connexions après {int(budget)} s",
                remedy="vérifier le conteneur de base (docker compose -p "
                       "<projet> ps, puis ses journaux) avant de rejouer la "
                       "procédure manuelle")
        tx.sleep(min(_PG_READY_TICK, remaining))


def _note_rollback_tags(tx: BaseTx, project: str,
                        images: list[list[str]]) -> None:
    """Les étiquettes viennent d'être posées : notées aussitôt sur le job,
    sans événement ni changement d'horloge — un job interrompu avant
    l'écriture du plan, annulé ou expiré doit pouvoir les défaire
    (:func:`undo_rollback_tags`)."""
    try:
        job_id = str(tx.job["id"])
        job = engine_journal.read_job(tx.journal_root, job_id)
        job["rollback_tags"] = {"project": project,
                                "images": [list(pair) for pair in images]}
        engine_journal.write_json_atomic(
            engine_journal.job_dir(tx.journal_root, job_id)
            / engine_journal.JOB_FILE, job)
    except Exception:
        pass            # au mieux : la note ne doit jamais arrêter un job


def undo_rollback_tags(journal_root: Path, job_id: str, *,
                       run: Callable[..., engine_proc.CmdResult] | None = None,
                       secrets: tuple[str, ...] = ()) -> list[list[str]]:
    """Côté démon — job ANNULÉ ou EXPIRÉ sans avoir été appliqué : rend
    ``:latest`` à l'image en service et retire les étiquettes de retour
    arrière que sa préparation a posées (notes :func:`_note_rollback_tags`).
    Sans cela, un job en attente qu'on annule laissait ``:latest`` sur un
    build non approuvé, indéfiniment. Un job qui a atteint son point de
    restauration (drapeau ``switch_started``) n'est JAMAIS touché : le vivant
    a pu l'être, seul son retour arrière est compétent. Au mieux, ne lève
    jamais ; retourne les images traitées."""
    run = engine_proc.run if run is None else run
    try:
        job = engine_journal.read_job(journal_root, job_id)
    except Exception:
        return []
    state = str(job.get("state") or "")
    if state not in ("queued", "awaiting_approval", "blocked_host_step",
                     "interrupted", "cancelled"):
        # états actifs (``running``, ``rolling_back`` : le vivant a pu être
        # touché — au retour arrière seul de décider) et terminaux (succès,
        # échec, retour arrière : leurs étiquettes appartiennent au point de
        # restauration ou à l'histoire) : jamais un undo par le démon.
        return []
    if state == "cancelled" and job.get("switch_started"):
        # annulé après avoir atteint son point de restauration : dans le
        # doute, ne jamais toucher le vivant.
        return []
    # revue I-1 : un job dans un état d'attente n'a JAMAIS basculé (une
    # bascule exige ``running``) — même si le drapeau ``switch_started`` du
    # premier essai subsiste : coupé pendant son point de restauration
    # (drapeau posé, événement pas encore écrit), rattaché ``interrupted``,
    # repris puis retombé en attente, il serait sinon refusé à l'annulation
    # et ``:latest`` resterait sur un build non approuvé.
    noted = dict(job.get("rollback_tags") or {})
    plan = dict(job.get("plan") or {})
    project = str(noted.get("project") or plan.get("project") or "")
    raw = noted.get("images") or plan.get("rollback_images") or []
    images = [list(pair) for pair in raw if pair]
    if not project or not images:
        return []
    job_dir = engine_journal.job_dir(journal_root, job_id)
    (job_dir / "logs").mkdir(parents=True, exist_ok=True)
    log = job_dir / "logs" / "restore_images.log"
    for service, tag in images:
        rollback = image_name(project, service, tag)
        for cmd in (["docker", "tag", rollback, image_name(project, service)],
                    ["docker", "rmi", rollback]):
            try:
                run(cmd, log_path=log, timeout=_IMAGE_INSPECT_TIMEOUT,
                    secrets=secrets)
            except Exception:
                pass
    return images


def _running_images(tx: BaseTx, project: str, workdir: Path, *,
                    secrets: tuple[str, ...] = ()) -> dict[str, str]:
    """``{service: image}`` des images que les conteneurs du projet lancent
    réellement ; ``{}`` si le projet n'a rien en service ou si la lecture
    échoue (le Hub y replie sur les noms conventionnels)."""
    try:
        return compose_images(_with_secrets(tx.run, secrets), workdir, project,
                              log_path=tx.log("images"))
    except TxError:
        return {}


def _verify_images(tx: HubTx | AppTx, images_expected: list[str], *,
                   secrets: tuple[str, ...] = ()) -> None:
    """Contrôle local par ``docker image inspect`` des tags d'images attendus
    par le ``up -d`` vivant — « la bascule ne build pas » est une garantie
    vérifiée (spéc §7). Appelé trois fois : à la préparation, après le
    build ; AVANT le point de restauration d'un job approuvé (la fenêtre
    d'approbation dure jusqu'à 24 h : l'image a pu disparaître — l'échec y
    est propre, rien de vivant n'a été modifié) ; dans la bascule, en
    dernier recours (image disparue PENDANT le point de restauration)."""
    missing: list[str] = []
    for name in images_expected:
        result = tx.run(["docker", "image", "inspect", name],
                        log_path=tx.log("images"),
                        timeout=_IMAGE_INSPECT_TIMEOUT, secrets=secrets)
        if result.returncode != 0:
            missing.append(name)
    if missing:
        raise TxError("image_missing",
                      "images attendues par la bascule introuvables : "
                      + ", ".join(missing),
                      remedy="relancer la préparation : le build doit précéder "
                             "la vérification des images")


def _finish_already_up_to_date(tx: HubTx, source_url: str, target_sha: str,
                               from_version: str | None) -> dict:
    """Court-circuit « déjà à jour » (spéc §7, idempotence) : job
    ``succeeded``, aucun espace de travail, aucune image."""
    plan = {
        "kind": tx.job.get("kind"),
        "subject": tx.job.get("subject"),
        "from_version": from_version,
        "to_version": from_version,
        "target_sha": target_sha,
        "source_url": source_url,
        "env": {"added": [], "removed": [], "missing_required": []},
        "host_steps": [],
        "already_up_to_date": True,
        "images_expected": [],
        "project": tx.project,
    }
    _write_plan(tx, plan)
    _save(tx, "succeeded", plan=plan,
          versions={"from": from_version, "to": from_version},
          verdict=_verdict("already_up_to_date", "le parc est déjà à la cible",
                           from_version=from_version, to_version=from_version))
    return plan


def _host_step_text(steps: list[dict]) -> str:
    """Le libellé du verdict d'un arrêt pour étapes hôte (spéc §9)."""
    return "étapes hôte requises : " + "; ".join(
        str(step.get("detail") or step.get("id") or "?") for step in steps)


def _disk_guard() -> None:
    """Garde disque (Hub et app) : moins de :data:`MIN_PERCENT_FREE` % libre →
    refus fermé, avant tout fetch."""
    usage = hub_state.get_disk_usage()
    if usage.percent_free < MIN_PERCENT_FREE:
        raise TxError(
            "disk",
            f"disque presque plein : {usage.percent_free} % libre "
            f"(garde : {MIN_PERCENT_FREE:g} % minimum)",
            remedy="libérer de l'espace disque avant de relancer la mise à jour")


# ── La préparation ───────────────────────────────────────────────────────────


def prepare(tx: HubTx) -> dict | None:
    """Prépare la mise à jour du Hub et retourne le plan (``None`` en cas
    d'échec). États de sortie : ``awaiting_approval``, ``blocked_host_step``,
    ``succeeded`` (``already_up_to_date`` ou ``dry_run``) ou ``failed``
    (verdict ``prechecks``/``disk``/``source``/``build``/``image_missing``).
    Rien de vivant n'est touché."""
    from_version: str | None = _live_version(tx)
    to_version: str | None = None
    worktree_items: list[tuple[Path, str, Path]] = []
    rollback_images: list[list[str]] = []
    _save(tx, "preparing", step="prechecks")
    try:
        problems = [finding for finding
                    in park_checks.run_update_prechecks(tx.parc_root)
                    if not finding.ok]
        if problems:
            raise TxError(
                "prechecks",
                " ; ".join(f"{f.check} : {f.detail}" for f in problems),
                remedy=" ; ".join(f.remedy for f in problems if f.remedy) or None)
        _disk_guard()

        _save(tx, "preparing", step="fetch")
        config = engine_git.load_source_config(tx.state_root)
        source_url = engine_git.resolve_source_url(tx.meta_dir, config.url)
        fetch_log = tx.log("fetch")
        target_sha = engine_git.fetch_ref(tx.run, tx.meta_dir, source_url,
                                          META_BRANCH, pat=config.pat,
                                          log_path=fetch_log,
                                          timeout=tx.budgets.fetch)
        if target_sha == engine_git.head_sha(tx.run, tx.meta_dir,
                                             log_path=fetch_log):
            return _finish_already_up_to_date(tx, source_url, target_sha,
                                              from_version)
        to_version, hub_rel, submodules = _resolve_submodules(
            tx, target_sha, config.pat, fetch_log)

        _save(tx, "preparing", step="workspace")
        tx.work_dir.parent.mkdir(parents=True, exist_ok=True)
        worktree_items = [(tx.meta_dir, target_sha, tx.work_dir)]
        worktree_items += [(tx.parc_root / path, sha, tx.work_dir / path)
                           for path, sha in submodules]
        engine_git.materialize(tx.run, worktree_items,
                               log_path=tx.log("workspace"))
        target_hub = tx.work_dir / hub_rel

        _save(tx, "preparing", step="env")
        env_info = _prepare_env(tx, target_hub)

        compose_text = _read_or_empty(target_hub / "docker-compose.yml")
        plan = {
            "kind": tx.job.get("kind"),
            "subject": tx.job.get("subject"),
            "from_version": from_version,
            "to_version": to_version,
            "target_sha": target_sha,
            "source_url": source_url,
            "env": env_info,
            "host_steps": [],
            "already_up_to_date": False,
            "images_expected": [image_name(tx.project, service)
                                for service in build_services(compose_text)],
            "project": tx.project,
        }

        _save(tx, "preparing", step="build")
        # AVANT le build : l'étiquette de retour arrière sur l'image que le
        # conteneur lance réellement (cf. _tag_rollback_images)
        hub_secrets = _pat_secrets(tx)
        rollback_images = _tag_rollback_images(
            tx, tx.project, build_services(compose_text),
            _running_images(tx, tx.project, tx.hub_dir, secrets=hub_secrets),
            str(from_version), secrets=hub_secrets, fallback_to_names=True,
            workdir=tx.hub_dir)
        plan["rollback_images"] = rollback_images
        _build(tx, target_hub)
        _save(tx, "preparing", step="images")
        _verify_images(tx, plan["images_expected"])

        # même ordre que pour une app : le build a lieu dans l'espace de
        # travail AVANT la porte des étapes hôte. Bloqué AVANT le build, le
        # job repartait après « recontrôler » vers l'approbation sans avoir
        # construit la nouvelle version (livraison 1) — les images
        # « attendues » contrôlées étaient alors les anciennes, qui portent
        # le même nom.
        _save(tx, "preparing", step="host_steps")
        found_steps = list(tx.host_check(tx.run, tx.parc_root,
                                         log_path=tx.log("host_steps"),
                                         timeout=tx.budgets.host_check))
        plan["host_steps"] = found_steps
        if found_steps:
            # arrêt avant toute mutation du vivant ; le build a déjà eu lieu
            # dans l'espace de travail : la reprise après « recontrôler »
            # n'en relance aucun
            plan["remedy"] = engine_host.HOST_STEP_REMEDY
            _write_plan(tx, plan)
            _save(tx, "blocked_host_step", plan=plan,
                  versions={"from": from_version, "to": to_version},
                  verdict=_verdict("host_steps", _host_step_text(found_steps),
                                   from_version=from_version, to_version=to_version,
                                   remedy=engine_host.HOST_STEP_REMEDY))
            return plan

        _write_plan(tx, plan)
        if tx.dry_run:
            _undo_rollback_tags(tx, tx.project, rollback_images,
                                secrets=hub_secrets)
            _release_workspace(tx, worktree_items)
            _save(tx, "succeeded", plan=plan,
                  versions={"from": from_version, "to": to_version},
                  verdict=_verdict("dry_run",
                                   "simulation : aucun changement appliqué",
                                   from_version=from_version,
                                   to_version=to_version))
            return plan
        _save(tx, "awaiting_approval", plan=plan,
              versions={"from": from_version, "to": to_version})
        return plan
    except TxError as error:
        # revue M-2 : le nettoyage AVANT le verdict — si l'écriture du verdict
        # échoue (ENOSPC typique), les étiquettes sont déjà défaites
        _undo_rollback_tags(tx, tx.project, rollback_images,
                            secrets=_pat_secrets(tx))
        _release_workspace(tx, worktree_items)
        _fail(tx, error, from_version=from_version, to_version=to_version)
        return None
    except engine_git.SourceError as error:
        _undo_rollback_tags(tx, tx.project, rollback_images,
                            secrets=_pat_secrets(tx))
        _release_workspace(tx, worktree_items)
        _fail(tx, TxError("source", str(error)),
              from_version=from_version, to_version=to_version)
        return None
    except Exception:
        # inattendu (disque plein, docker absent…) : l'exception remonte — le
        # moteur la convertit en ``failed`` — mais rien de ce que la
        # préparation a posé ne reste : ``:latest`` rendu à l'image en service
        _undo_rollback_tags(tx, tx.project, rollback_images,
                            secrets=_pat_secrets(tx))
        _release_workspace(tx, worktree_items)
        raise


# ── Préparation d'un job app, mode mise à jour (livraison 2, tâche 6) ────────
#
# Même contrat que ``prepare`` : rien de vivant n'est touché et le plan est
# figé sur disque. L'identité de la requête est validée en PREMIER — rien
# n'est lu dans le dossier de l'app avant qu'elle ne colle au disque. La
# source de l'app est celle de l'identité (URL normalisée, fetch explicite) :
# l'URL du méta (``update_source.json``) ne lui sert JAMAIS, seul le PAT de
# l'hôte (``update_source.pat``) est partagé.

# Branche suivie : celle de l'app et celle du socle.
APP_BRANCH = "main"
SOCLE_BRANCH = "main"
# Ref que ``fetch_ref`` vient de poser dans le checkout vivant du socle : sur
# une installation cliente le sous-module est en HEAD détaché, sans branche
# locale ``main`` — le pin s'y résout (ruling T1).
SOCLE_ENGINE_REF = f"refs/remotes/engine/{SOCLE_BRANCH}"
_SOCLE_DIRNAME = "HUBsocle"
_SOCLE_PIN_KEY = "APP_SOCLE_VERSION"

_WORKSHOP_REMEDY = ("terminez ou videz l'atelier de cette app avant de "
                    "relancer la mise à jour")
SOCLE_REMEDY = "./hubctl socle build"


def _with_secrets(run: Callable[..., engine_proc.CmdResult],
                  secrets: tuple[str, ...]
                  ) -> Callable[..., engine_proc.CmdResult]:
    """L'exécuteur du job, toutes commandes rédigées : ``secrets`` passe à
    chaque appel, y compris ceux que lancent ``engine_git`` (leur API ne porte
    pas de rédaction) — le PAT n'atteint jamais un journal, quel que soit
    l'émetteur de la commande."""
    def runner(cmd, **kw):
        kw.setdefault("secrets", secrets)
        return run(cmd, **kw)
    return runner


def _app_prechecks(tx: AppTx) -> None:
    """Pré-checks de l'app, lecture seule : un constat bloquant termine le
    job avant la moindre commande — un atelier actif d'abord (raison
    ``workshop``, son remède : rien ne doit muter l'app de production tant que
    le marqueur existe), tout autre constat en ``prechecks``."""
    findings = park_checks.run_app_prechecks(tx.app_dir, tx.parc_root)
    workshop = [finding for finding in findings
                if not finding.ok and "atelier" in finding.detail.lower()]
    if workshop:
        raise TxError("workshop", workshop[0].detail,
                      remedy=workshop[0].remedy or _WORKSHOP_REMEDY)
    problems = [finding for finding in findings if not finding.ok]
    if problems:
        raise TxError(
            "prechecks",
            " ; ".join(f"{f.check} : {f.detail}" for f in problems),
            remedy=" ; ".join(f.remedy for f in problems if f.remedy) or None)


def _app_source_url(tx: AppTx, *, installing: bool = False) -> str:
    """URL de source de l'app, normalisée en HTTPS : celle de l'identité —
    jamais l'origin du clone vivant, jamais l'URL du méta. Refus
    ``identity`` si elle manque, ou si elle porte des identifiants incorporés
    (``https://compte:jeton@hôte/…``) : ils partiraient dans l'``argv`` du
    fetch — le PAT n'a qu'un lieu, le fichier hôte. ``installing`` : remèdes
    d'une installation (aucun clone vivant à corriger : on repart de la
    CLI)."""
    remote_url = str(tx.identity.get("remote_url") or "").strip()
    if not remote_url:
        # le moteur ne la devine jamais (spéc §10)
        raise TxError(
            "identity",
            "la requête du job ne porte pas l'URL de la source de l'app "
            "(remote_url absent de l'identité)",
            remedy=("resoumettez l'installation depuis la CLI de ce parc "
                    "(hubctl app install <url>) : elle construit l'identité"
                    if installing else
                    "vérifiez le remote du clone de l'app, puis resoumettez "
                    "le job depuis la CLI de ce parc "
                    "(hubctl update app <slug>) : elle résout l'identité"))
    source_url = engine_git.normalize_git_url(remote_url)
    try:
        parts = urlsplit(source_url)
    except ValueError as error:
        raise TxError("identity",
                      f"l'URL de la source de l'app est illisible : {error}",
                      remedy=("corrigez l'URL de la source, puis resoumettez "
                              "l'installation depuis la CLI de ce parc "
                              "(hubctl app install <url>)"
                              if installing else
                              "corrigez le remote du clone de l'app, puis "
                              "resoumettez le job depuis la CLI de ce parc")
                      ) from error
    if parts.username is not None or parts.password is not None:
        raise TxError(
            "identity",
            "l'URL de la source de l'app porte des identifiants incorporés "
            f"(…@{parts.netloc.rpartition('@')[2]}) : ils partiraient dans la "
            "ligne de commande du " + ("clone" if installing else "fetch"),
            remedy="retirez les identifiants "
                   + ("de l'URL de la source" if installing
                      else "du remote du clone de l'app")
                   + " — le PAT se configure dans "
                   "~/.config/hubctl/update_source.pat "
                   "(hubctl update --set-source) — puis resoumettez le job "
                   "depuis la CLI de ce parc ("
                   + ("hubctl app install <url>)" if installing
                      else "hubctl update app <slug>)"))
    return source_url


def _app_target(tx: AppTx, run: Callable[..., engine_proc.CmdResult],
                source_url: str, pat: str | None) -> tuple[str, str]:
    """``(SHA fetché, tête vivante)`` de l'app sur la branche suivie, par
    fetch de l'URL explicite de son identité (les objets arrivent dans le
    clone vivant, sous ``refs/remotes/engine/``) ; ``TxError("source")`` si la
    source est injoignable — le détail nomme la source en cause."""
    fetch_log = tx.log("fetch")
    try:
        target_sha = engine_git.fetch_ref(run, tx.app_dir, source_url, APP_BRANCH,
                                          pat=pat, log_path=fetch_log,
                                          timeout=tx.budgets.fetch)
        live_sha = engine_git.head_sha(run, tx.app_dir, log_path=fetch_log)
    except engine_git.SourceError as error:
        raise TxError("source", f"source de l'app : {error}") from error
    return target_sha, live_sha


def _app_socle_pin(tx: AppTx) -> str | None:
    """Pin de socle de l'app : ``APP_SOCLE_VERSION`` du ``.env`` vivant,
    dépouillé ; ``None`` s'il est absent ou vide (aucun pin à respecter)."""
    return (tx.env.get(_SOCLE_PIN_KEY) or "").strip() or None


def _socle_at_pin(tx: AppTx, run: Callable[..., engine_proc.CmdResult], pin: str,
                  pat: str | None) -> str:
    """Commit du socle dont ``VERSION`` vaut le pin, cherché dans l'historique
    FETCHÉ de la source du socle (l'``origin`` du checkout vivant, normalisé —
    même PAT que l'app) : le work space se checkout à la version du pin.
    ``TxError("socle")``, remède ``./hubctl socle build``, si le pin n'y est
    pas ; ``TxError("source")`` si la source est illisible ou injoignable."""
    socle_log = tx.log("socle")
    try:
        socle_url = engine_git.resolve_source_url(tx.socle_dir, None)
        engine_git.fetch_ref(run, tx.socle_dir, socle_url, SOCLE_BRANCH, pat=pat,
                             log_path=socle_log, timeout=tx.budgets.fetch)
        sha = engine_git.socle_commit_for_version(
            run, tx.socle_dir, pin, log_path=socle_log, ref=SOCLE_ENGINE_REF)
    except engine_git.SourceError as error:
        raise TxError("source", f"source du socle : {error}") from error
    if sha is None:
        raise TxError(
            "socle",
            f"la version de socle épinglée ({_SOCLE_PIN_KEY}={pin}) est "
            "introuvable dans l'historique fetché de la source du socle",
            remedy=f"{SOCLE_REMEDY} — puis vérifiez {_SOCLE_PIN_KEY} dans le "
                   ".env de l'app : la version épinglée doit exister dans la "
                   "branche main de la source du socle")
    return sha


def _app_socle_sha(tx: AppTx, run: Callable[..., engine_proc.CmdResult],
                   pin: str | None, pat: str | None) -> str:
    """Commit du socle à matérialiser dans le work space : celui du pin
    (:func:`_socle_at_pin`) ; sans pin, la tête du socle vivant, SANS fetch
    réseau (ruling T6). Le work space reproduit la forme du parc —
    ``HUBsocle/`` à côté de l'app, ses composes y pointent par chemin
    relatif — : un checkout absent est un refus ``socle``, avec ou sans pin."""
    if not (tx.socle_dir / ".git").exists():
        raise TxError(
            "socle",
            f"le checkout {_SOCLE_DIRNAME} est absent de {tx.parc_root} : "
            "l'espace de travail ne peut pas reproduire la forme du parc",
            remedy=f"git -C {tx.parc_root} submodule update --init {_SOCLE_DIRNAME}")
    if pin:
        return _socle_at_pin(tx, run, pin, pat)
    try:
        return engine_git.head_sha(run, tx.socle_dir, log_path=tx.log("socle"))
    except engine_git.SourceError as error:
        raise TxError(
            "socle", f"la tête du socle vivant est illisible : {error}",
            remedy=f"vérifier le checkout {_SOCLE_DIRNAME} du parc") from error


def _app_build_images(tx: AppTx, target_app: Path) -> list[str]:
    """Tags qu'attendra le ``up -d`` vivant pour chaque service construit du
    compose cible : l'``image:`` déclarée, sinon ``<projet>-<service>:latest``
    (convention du parc : les composes n'en déclarent pas)."""
    compose_text = _read_or_empty(target_app / _APP_COMPOSE)
    declared = service_images(compose_text)
    return [declared.get(service) or image_name(tx.project, service)
            for service in build_services(compose_text)]


def _ensure_socle_images(tx: AppTx, run: Callable[..., engine_proc.CmdResult],
                         pin: str, work_socle: Path) -> None:
    """Images de base du socle au pin, garanties LOCALES avant le build de
    l'app (spéc §7-1, offline-first : jamais pullées) — port de
    ``_ensure_socle_image``. Chaque ``poulidor/socle-*:<pin>`` est contrôlée
    par ``docker image inspect`` ; celle qui manque est construite depuis le
    work space ``HUBsocle/`` (checkout à la version du pin) par les commandes
    de :func:`socle.socle_build_commands`. Un build en échec →
    ``TxError("image_missing")`` : sans elles, le build de l'app irait
    chercher ces images ailleurs."""
    for command in socle.socle_build_commands(pin):
        tag = command[command.index("-t") + 1]
        result = run(["docker", "image", "inspect", tag],
                     log_path=tx.log("images"),
                     timeout=_IMAGE_INSPECT_TIMEOUT)
        if result.returncode == 0:
            continue                                    # présente : jamais rebâtie
        result = run(command, cwd=work_socle, log_path=tx.log("socle_build"),
                     timeout=tx.budgets.build)
        if result.returncode != 0 or result.timed_out:
            raise TxError(
                "image_missing",
                f"image du socle {tag} absente, et sa construction locale a "
                f"échoué (code {result.returncode})",
                remedy=f"{SOCLE_REMEDY} — puis relancez la mise à jour ; "
                       "voir logs/socle_build.log dans le dossier du job")


def _app_plan(tx: AppTx, **fields) -> dict:
    """Plan d'un job app : les clés du contrat, toutes toujours présentes ;
    ``fields`` remplace les valeurs de l'issue « déjà à jour » (défauts).

    ``images_expected`` : ``{service: image}`` des images réellement EN
    SERVICE dans le projet compose, capturé APRÈS le build — donc l'ID des
    images anciennes, que le build vient de détaguer : c'est la référence
    exacte de ce que le point de restauration doit marquer ``:rollback-*``
    (un ``:latest`` désignerait l'image NEUVE). ``env.removed`` signale les
    clés du ``.env`` vivant absentes de l'exemple : elles RESTENT dans le
    ``.env`` final. ``workshop_blocked`` est absent : un atelier actif termine
    le job en ``failed`` (raison ``workshop``) avant tout plan.
    """
    plan = {
        "kind": tx.job.get("kind"),
        "subject": tx.job.get("subject"),
        "mode": "update",
        "identity": tx.identity,
        "from_version": None,
        "to_version": None,
        "target_sha": None,
        "source_url": None,
        "env": {"added": [], "removed": [], "missing_required": []},
        "socle": {"pin": None, "resolved": True},
        "host_steps": [],
        "already_up_to_date": True,
        "images_expected": {},
        "project": tx.project,
        "warnings": [],
        "build_images": [],
    }
    plan.update(fields)
    return plan


def _finish_app_already_up_to_date(tx: AppTx, source_url: str, target_sha: str,
                                   from_version: str | None,
                                   pin: str | None) -> dict:
    """Court-circuit « déjà à jour » d'une app (spéc §7, idempotence) : job
    ``succeeded``, aucun espace de travail, aucune image, aucune commande
    docker. Le socle n'a pas été consulté (rien ne change) : comme sans pin,
    rien ne bloque — ``resolved`` est vrai."""
    plan = _app_plan(tx, from_version=from_version, to_version=from_version,
                     target_sha=target_sha, source_url=source_url,
                     socle={"pin": pin, "resolved": True})
    _write_plan(tx, plan)
    _save(tx, "succeeded", plan=plan,
          versions={"from": from_version, "to": from_version},
          verdict=_verdict("already_up_to_date",
                           f"l'app {tx.job.get('subject')} est déjà à la cible",
                           from_version=from_version, to_version=from_version))
    return plan


def _app_version_alignment(tx: AppTx, work_app: Path,
                           to_version: str | None) -> dict[str, str] | None:
    """Alignement de ``APP_VERSION`` sur la version de la cible pour le
    ``.env`` final d'une mise à jour — l'alignement que ``make sync-env``
    appliquait avant chaque build. ``None`` si la cible n'annonce pas de
    version ou si l'app ne connaît pas cette clé (ni dans son ``.env``
    vivant, ni dans l'``.env.example`` cible) : jamais de clé inventée."""
    if not to_version:
        return None
    example = engine_env.parse_env(_read_or_empty(work_app / ".env.example"))
    if _APP_VERSION_KEY not in example and _APP_VERSION_KEY not in tx.env:
        return None
    return {_APP_VERSION_KEY: to_version}


def _undo_own_rollback_tags_app(tx: AppTx, images: list[list[str]]) -> None:
    """Fin de préparation d'app sans étiquette posée (requête sans identité
    complète, refus avant le build) : rien à défaire — et ``tx.project``
    n'est même pas lisible."""
    if images:
        _undo_rollback_tags(tx, tx.project, images, secrets=_pat_secrets(tx))


def prepare_app(tx: AppTx) -> dict | None:
    """Prépare la mise à jour d'une app et retourne le plan (``None`` en cas
    d'échec). États de sortie : ``awaiting_approval``, ``blocked_host_step``,
    ``succeeded`` (``already_up_to_date`` ou ``dry_run``) ou ``failed``
    (verdict ``identity``/``workshop``/``prechecks``/``disk``/``source``/
    ``socle``/``build``/``image_missing``). Rien de vivant n'est touché.

    Ordre : identité → pré-checks → garde disque → fetch de la source de
    l'identité (SHA figé ; déjà à la cible → ``already_up_to_date``) →
    socle au pin → work space (``APPS/<dossier>/`` + ``HUBsocle/``) →
    ``.env`` final → build (images du socle garanties d'abord) → images →
    étapes hôte → plan. La forme du plan est celle de :func:`_app_plan`.
    """
    from_version: str | None = None
    to_version: str | None = None
    worktree_items: list[tuple[Path, str, Path]] = []
    rollback_images: list[list[str]] = []
    run: Callable[..., engine_proc.CmdResult] = tx.run
    _save(tx, "preparing", step="identity")
    try:
        try:
            engine_identity.validate_identity(tx.run, tx.parc_root, tx.identity,
                                              log_path=tx.log("identity"))
        except engine_identity.IdentityError as error:
            # le moteur ne devine jamais : refus avec le remède de l'erreur
            raise TxError("identity", error.detail or error.reason,
                          remedy=error.remedy) from error
        from_version = _read_or_empty(tx.app_dir / "VERSION").strip() or None
        pin = _app_socle_pin(tx)

        _save(tx, "preparing", step="prechecks")
        _app_prechecks(tx)
        _disk_guard()

        _save(tx, "preparing", step="fetch")
        source_url = _app_source_url(tx)
        # le PAT du fichier hôte unique (``update_source.pat``) ; son URL
        # (``update_source.json``) est celle du MÉTA : jamais lue ici.
        pat = engine_git.load_source_config(tx.state_root).pat
        secrets = (pat,) if pat else ()
        # à partir d'ici TOUTE commande du job rédige le PAT (règle 6)
        run = _with_secrets(tx.run, secrets)
        target_sha, live_sha = _app_target(tx, run, source_url, pat)
        if target_sha == live_sha:
            return _finish_app_already_up_to_date(
                tx, source_url, target_sha, from_version, pin)
        to_version = engine_git.target_version(run, tx.app_dir, target_sha,
                                               log_path=tx.log("fetch"))
        warnings: list[str] = []
        if to_version is None:
            # sans numéro annoncé, la porte de santé ne contrôlera que le statut
            warnings.append(
                "la cible ne publie pas de fichier VERSION : la porte de "
                "santé ne contrôlera que le statut du service")

        _save(tx, "preparing", step="socle")
        socle_sha = _app_socle_sha(tx, run, pin, pat)
        socle_info = {"pin": pin, "resolved": True}

        _save(tx, "preparing", step="workspace")
        tx.work_dir.mkdir(parents=True, exist_ok=True)
        work_app = _work_app_dir(tx)
        work_socle = tx.work_dir / _SOCLE_DIRNAME
        worktree_items = [(tx.app_dir, target_sha, work_app),
                          (tx.socle_dir, socle_sha, work_socle)]
        engine_git.materialize(run, worktree_items,
                               log_path=tx.log("workspace"))

        _save(tx, "preparing", step="env")
        # ``make sync-env`` alignait APP_VERSION (argument de build de l'api
        # et du frontend) sur VERSION avant chaque build : la bascule ne
        # rejoue pas sync-env, l'alignement vit dans le ``.env`` final —
        # la version cuite au build est celle de la cible. Seulement si l'app
        # connaît cette clé (vivante ou exemple) : jamais de clé inventée.
        env_info = _write_final_env(
            tx, work_app, tx.app_dir / ".env",
            align=_app_version_alignment(tx, work_app, to_version))

        _save(tx, "preparing", step="build")
        # AVANT le build : ce que les conteneurs de l'app lancent réellement,
        # et son étiquette de retour arrière (cf. _tag_rollback_images) — un
        # build prend son nom (``:latest``) à l'image qui le portait ; après
        # lui, plus rien ne désigne l'ancienne (recette VM du 08/12).
        try:
            images_expected = compose_images(run, work_app, tx.project,
                                             log_path=tx.log("images"))
        except TxError as error:
            raise TxError(
                "image_missing",
                f"les images en service de l'app sont illisibles : {error.detail}",
                remedy=error.remedy
                or f"voir {tx.log('images')} dans le dossier du job") from error
        rollback_images = _tag_rollback_images(
            tx, tx.project,
            build_services(_read_or_empty(work_app / _APP_COMPOSE)),
            images_expected, str(from_version), secrets=secrets,
            workdir=tx.app_dir)
        if pin:
            _ensure_socle_images(tx, run, pin, work_socle)   # d'abord les images de base
        _build(tx, work_app, secrets=secrets)

        _save(tx, "preparing", step="images")
        # « la bascule ne build pas » est une garantie vérifiée (spéc §7) :
        # les tags qu'attendra le ``up -d`` vivant doivent exister localement —
        # ils sont figés dans le plan, la bascule les revérifie.
        build_images = _app_build_images(tx, work_app)
        _verify_images(tx, build_images, secrets=secrets)

        _save(tx, "preparing", step="host_steps")
        found_steps = list(tx.host_check(tx.run, tx.parc_root,
                                         log_path=tx.log("host_steps"),
                                         timeout=tx.budgets.host_check))
        plan = _app_plan(
            tx, from_version=from_version, to_version=to_version,
            target_sha=target_sha, source_url=source_url, env=env_info,
            socle=socle_info, host_steps=found_steps,
            already_up_to_date=False, images_expected=images_expected,
            build_images=build_images, rollback_images=rollback_images,
            # données que le retour arrière ne restaure pas (ruling T12) et
            # cible sans numéro de version
            warnings=warnings + non_postgres_data_warnings(_compose_texts(work_app)))
        if found_steps:
            # arrêt avant toute mutation du vivant ; le build a déjà eu lieu
            # (ordre du plan) : la reprise après « recontrôler » n'en relance aucun
            plan["remedy"] = engine_host.HOST_STEP_REMEDY
            _write_plan(tx, plan)
            _save(tx, "blocked_host_step", plan=plan,
                  versions={"from": from_version, "to": to_version},
                  verdict=_verdict("host_steps", _host_step_text(found_steps),
                                   from_version=from_version,
                                   to_version=to_version,
                                   remedy=engine_host.HOST_STEP_REMEDY))
            return plan

        _write_plan(tx, plan)
        if tx.dry_run:
            _undo_rollback_tags(tx, tx.project, rollback_images,
                                secrets=secrets)
            _release_workspace(tx, worktree_items, run=run)
            _save(tx, "succeeded", plan=plan,
                  versions={"from": from_version, "to": to_version},
                  verdict=_verdict("dry_run",
                                   "simulation : aucun changement appliqué",
                                   from_version=from_version,
                                   to_version=to_version))
            return plan
        _save(tx, "awaiting_approval", plan=plan,
              versions={"from": from_version, "to": to_version})
        return plan
    except TxError as error:
        _undo_own_rollback_tags_app(tx, rollback_images)
        _release_workspace(tx, worktree_items, run=run)
        _fail(tx, error, from_version=from_version, to_version=to_version)
        return None
    except engine_git.SourceError as error:
        _undo_own_rollback_tags_app(tx, rollback_images)
        _release_workspace(tx, worktree_items, run=run)
        _fail(tx, TxError("source", str(error)),
              from_version=from_version, to_version=to_version)
        return None
    except Exception:
        # inattendu : l'exception remonte (``failed`` par le moteur), rien de
        # posé par la préparation ne reste
        _undo_own_rollback_tags_app(tx, rollback_images)
        _release_workspace(tx, worktree_items, run=run)
        raise


# ── Approbation, point de restauration, bascule, santé, succès (tâche 9) ─────
#
# Sémantique des deux marqueurs de bascule :
# - le DRAPEAU ``switch_started`` (job.json) est posé dès le début du point
#   de restauration : poser des tags docker est déjà une mutation ;
# - l'ÉVÉNEMENT ``switch_started`` (events.jsonl, posé par ``switch``) est
#   la borne de reprise (spéc §8, tâche 11) : une TxError survenue avant lui
#   termine en ``failed`` (rien de vivant modifié), après lui en retour
#   arrière (tâche 10).

_GIT_SWITCH_TIMEOUT = 120.0


def _git_env() -> dict[str, str]:
    """Environnement d'une commande git directe du moteur (jamais interactif)."""
    return {**os.environ, **engine_git.GIT_ENV}


def _pat_secrets(tx: BaseTx) -> tuple[str, ...]:
    """Le PAT, s'il existe, en secrets de rédaction pour ``tx.run`` — jamais
    en argv, jamais dans un journal (Hub et app : même fichier hôte)."""
    pat = engine_git.load_source_config(tx.state_root).pat
    return (pat,) if pat else ()


def _read_manifest(tx: BaseTx) -> dict | None:
    """Manifeste du point de restauration du job, ``None`` s'il est absent."""
    try:
        return json.loads(
            (tx.job_dir / "restore" / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _target_hub_dir(tx: HubTx, log_path: Path) -> Path:
    """Le HUB_base de l'espace de travail : le chemin du sous-module cible
    (``HUB_base`` par défaut, comme :attr:`HubTx.hub_dir` côté vivant)."""
    sha = (tx.job.get("plan") or {}).get("target_sha")
    if sha:
        modules = engine_git.gitmodules_at(tx.run, tx.meta_dir, sha,
                                           log_path=log_path)
        for name, info in modules.items():
            if name == "HUB_base":
                return tx.work_dir / (info.get("path") or name)
    return tx.work_dir / "HUB_base"


def _submodule_paths(tx: HubTx, plan: dict, log_path: Path) -> list[str]:
    """Chemins des sous-modules du méta cible (d'après le ``.gitmodules``
    figé), dans l'ordre du fichier."""
    sha = plan.get("target_sha")
    if not sha:
        return []
    modules = engine_git.gitmodules_at(tx.run, tx.meta_dir, str(sha),
                                       log_path=log_path)
    return [info.get("path") or name for name, info in modules.items()]


def _worktree_items(tx: HubTx) -> list[tuple[Path, str, Path]]:
    """Reconstitue les worktrees du job (méta + sous-modules), d'après le
    manifeste (SHA figés) ou le ``.gitmodules`` cible — pour la libération
    en fin de job."""
    target_sha = (tx.job.get("plan") or {}).get("target_sha")
    if not target_sha or not tx.work_dir.exists():
        return []
    items = [(tx.meta_dir, str(target_sha), tx.work_dir)]
    manifest = _read_manifest(tx)
    submodules = (manifest or {}).get("git", {}).get("submodules")
    if submodules:
        for path, sha in submodules.items():
            items.append((tx.parc_root / str(path), str(sha), tx.work_dir / str(path)))
    else:
        for path in _submodule_paths(tx, tx.job.get("plan") or {},
                                     tx.log("workspace")):
            items.append((tx.parc_root / path, str(target_sha), tx.work_dir / path))
    return items


def _apply_approval(tx: BaseTx, target_dir: Path,
                    values: dict[str, str]) -> None:
    """Corps commun de l'approbation (Hub et app) : écrit les valeurs dans le
    ``.env`` de l'espace de travail (``target_dir``) et recalcule
    ``plan.env.missing_required``. Une variable obligatoire encore vide →
    ``TxError("values")`` : jamais un démarrage qui échoue (spéc §7-2)."""
    plan = dict(tx.job.get("plan") or {})
    env_path = target_dir / ".env"
    final_text = engine_env.apply_values(_read_or_empty(env_path), dict(values))
    required = engine_env.required_vars(*_compose_texts(target_dir))
    missing = sorted(key for key in required
                     if not engine_env.parse_env(final_text).get(key, "").strip())
    if missing:
        raise TxError("values",
                      "variables obligatoires sans valeur : " + ", ".join(missing),
                      remedy="répondre aux variables demandées sur le job en attente")
    env_path.write_text(final_text, encoding="utf-8")
    os.chmod(env_path, 0o600)
    env_info = dict(plan.get("env") or {})
    env_info["missing_required"] = missing
    plan["env"] = env_info
    tx.job["plan"] = plan
    _write_plan(tx, plan)


def approve(tx: HubTx, values: dict[str, str]) -> None:
    """Écrit les valeurs d'approbation dans le ``.env`` de l'espace de
    travail et recalcule ``plan.env.missing_required``. Une variable
    obligatoire encore vide → ``TxError("values")`` : jamais un démarrage
    qui échoue (spéc §7-2)."""
    _apply_approval(tx, _target_hub_dir(tx, tx.log("approve")), values)


def create_restore_point(tx: HubTx) -> dict:
    """Pose le point de restauration (rétention = 1, spéc §13) : chaque
    image attendue re-marquée ``:rollback-<version courante>``, ``pg_dump``
    de la base vers ``restore/<base>.sql`` (sortie brute, budget ``dump``,
    la base reste debout), ``.env`` vivant copié en ``restore/env.bak``,
    manifeste écrit en dernier. Un ``pg_dump`` en échec → ``TxError("dump")`` :
    pas de bascule sans point de restauration complet. Les étiquettes de
    retour arrière ne se posent PAS ici : elles l'ont été à la préparation,
    AVANT le build (cf. :func:`_tag_rollback_images`) — ici on les contrôle."""
    plan = dict(tx.job.get("plan") or {})
    # le drapeau est posé ici : le dump et la copie sont déjà une mutation ;
    # l'événement ``switch_started`` (posé par ``switch``) reste la borne.
    _save(tx, "running", step="restore_point", switch_started=True)
    log = tx.log("restore_point")
    secrets = _pat_secrets(tx)
    restore = tx.job_dir / "restore"
    restore.mkdir(parents=True, exist_ok=True)
    project = tx.project
    # rien ne se re-marque ici : les étiquettes de retour arrière ont été
    # posées AVANT le build de la préparation, sur l'image alors en service
    images = [list(pair) for pair in (plan.get("rollback_images") or [])]
    if not images:
        raise TxError(
            "restore_point",
            "le plan ne porte aucune image de retour arrière : la préparation "
            "n'a pas pu marquer les images en service",
            remedy="relancer la mise à jour")
    _verify_rollback_images(tx, project, images, secrets=secrets)
    container, user, db = db_target(tx)
    dump_path = restore / f"{db}.sql"
    result = tx.run(["docker", "exec", container, "pg_dump", "-U", user, db],
                    log_path=tx.log("dump"), stdout_path=dump_path,
                    timeout=tx.budgets.dump, secrets=secrets)
    if result.returncode != 0 or result.timed_out:
        raise TxError("dump",
                      f"pg_dump de la base {db} a échoué (code {result.returncode})",
                      remedy="voir logs/dump.log dans le dossier du job — "
                             "pas de bascule sans point de restauration complet")
    if dump_path.exists():          # créé par run() (stdout_path) ; absent
        os.chmod(dump_path, 0o600)  # seulement dans les faux des tests (revue I1)
    env_live = tx.hub_dir / ".env"
    if not env_live.is_file():
        raise TxError("restore_point", ".env vivant introuvable")
    env_bak = restore / "env.bak"
    _copy_atomic(env_live, env_bak)
    os.chmod(env_bak, 0o600)
    git_info: dict = {"meta_branch": None, "meta_sha": None,
                      "submodules": {}, "submodules_branch": {}}
    git_info["meta_branch"] = engine_git.current_branch(tx.run, tx.meta_dir,
                                                        log_path=log)
    git_info["meta_sha"] = engine_git.head_sha(tx.run, tx.meta_dir, log_path=log)
    for path in _submodule_paths(tx, plan, log):
        repo = tx.parc_root / path
        git_info["submodules"][path] = engine_git.head_sha(tx.run, repo,
                                                           log_path=log)
        git_info["submodules_branch"][path] = engine_git.current_branch(
            tx.run, repo, log_path=log)
    manifest = {
        "project": project,
        "images": images,
        "db": {"container": container, "user": user, "name": db},
        "services": [service for service, _tag in images],
        "versions": {"from": plan.get("from_version"), "to": plan.get("to_version")},
        "git": git_info,
    }
    manifest_path = restore / "manifest.json"
    engine_journal.write_json_atomic(manifest_path, manifest)
    _save(tx, "running", step="restore_point", restore_point=str(manifest_path))
    return manifest


def _reattach_submodules(tx: HubTx, git_info: dict, log_path: Path,
                         step: str) -> None:
    """Rattache chaque sous-module qui était sur une branche avant la
    bascule : au SHA où l'alignement vient de le poser (le gitlink), et
    seulement si sa branche peut y avancer en fast-forward (aucune perte de
    commit local) — sinon il reste détaché : jamais de méta sale."""
    branches = git_info.get("submodules_branch") or {}
    env = _git_env()
    for path, branch in branches.items():
        if not branch:
            continue                                   # détaché : ne rien faire
        repo = tx.parc_root / str(path)
        target = engine_git.head_sha(tx.run, repo, log_path=log_path)
        tip = tx.run(["git", "rev-parse", str(branch)], cwd=repo, log_path=log_path,
                     env=env, capture=True, timeout=_GIT_SWITCH_TIMEOUT)
        if tip.returncode != 0:
            continue                                   # branche inconnue : détaché
        head = tip.stdout.strip()
        fast_forward = head == target or tx.run(
            ["git", "merge-base", "--is-ancestor", head, target],
            cwd=repo, log_path=log_path, env=env,
            timeout=_GIT_SWITCH_TIMEOUT).returncode == 0
        if not fast_forward:
            continue
        result = tx.run(["git", "checkout", "-B", str(branch), target],
                        cwd=repo, log_path=log_path, env=env,
                        timeout=_GIT_SWITCH_TIMEOUT, secrets=_pat_secrets(tx))
        if result.returncode != 0:
            raise TxError(step, f"rattachement du sous-module {path} impossible "
                          f"(code {result.returncode})")


def _ancestor_code(tx: BaseTx, repo: Path, ref: str, target_sha: str, *,
                   log: Path, secrets: tuple[str, ...]) -> int | None:
    """Code de retour de ``git merge-base --is-ancestor <ref> <cible>`` dans
    un dépôt vivant (Hub et app) : 0 quand ``ref`` — sa tête — est un ancêtre
    de la cible, autre chose sinon (le ``merge --ff-only`` de la bascule est
    alors impossible). Contrôle AVANT la borne de bascule (revue I2)."""
    result = tx.run(["git", "merge-base", "--is-ancestor", ref, target_sha],
                    cwd=repo, log_path=log, env=_git_env(),
                    timeout=_GIT_SWITCH_TIMEOUT, secrets=secrets)
    return result.returncode


def _advance_repo(tx: BaseTx, repo: Path, target_sha: str, *, branch: str | None,
                  log: Path, secrets: tuple[str, ...], subject: str) -> None:
    """Fait avancer un dépôt vivant au SHA figé — plus de pull réseau pendant
    la bascule (Hub et app, même règle) : ``merge --ff-only`` sur une branche
    attachée, ``checkout --detach`` sinon. ``TxError("switch")`` sinon ;
    ``subject`` nomme le dépôt dans le détail."""
    if branch:
        result = tx.run(["git", "merge", "--ff-only", target_sha],
                        cwd=repo, log_path=log, env=_git_env(),
                        timeout=_GIT_SWITCH_TIMEOUT, secrets=secrets)
    else:
        result = tx.run(["git", "checkout", "--detach", target_sha],
                        cwd=repo, log_path=log, env=_git_env(),
                        timeout=_GIT_SWITCH_TIMEOUT, secrets=secrets)
    if result.returncode != 0:
        raise TxError("switch",
                      f"{subject} n'a pas pu avancer au SHA cible "
                      f"(code {result.returncode})")


def switch(tx: HubTx) -> None:
    """Bascule courte (spéc §7-4) : revérification des images attendues
    (dernier recours : elles l'ont déjà été avant le point de restauration,
    :func:`_run_approved`) et contrôle d'ancestralité AVANT la borne (revue
    I2 : un échec propre — image disparue, cible non atteignable en
    fast-forward depuis le méta vivant — n'a encore RIEN modifié, jamais un
    retour arrière destructeur pour rien), puis l'événement
    ``switch_started`` (borne de reprise), ``.env`` final écrit tel quel
    dans le vivant (0600, jamais ``sync-env``), méta vivant avancé au SHA
    figé (``merge --ff-only`` sur une branche, ``checkout --detach``
    sinon), sous-modules alignés puis rattachés, ``up -d`` depuis des
    images déjà construites."""
    plan = dict(tx.job.get("plan") or {})
    target_sha = plan.get("target_sha")
    log = tx.log("switch")
    secrets = _pat_secrets(tx)
    # Revérifications AVANT la borne (revue I2) : rien de vivant n'est
    # encore modifié — un échec propre ici termine en ``failed`` (nettoyage).
    _verify_images(tx, plan.get("images_expected") or [])
    branch = engine_git.current_branch(tx.run, tx.meta_dir, log_path=log)
    if target_sha:
        # en détaché, l'ancêtre attendu est le SHA d'origine du manifeste
        ref = branch or (_read_manifest(tx) or {}).get("git", {}).get(
            "meta_sha") or "HEAD"
        # ``merge --ff-only`` suppose le méta vivant ancêtre de la cible
        code = _ancestor_code(tx, tx.meta_dir, str(ref), str(target_sha),
                              log=log, secrets=secrets)
        if code != 0:
            raise TxError("switch",
                          "la cible n'est pas atteignable en fast-forward "
                          "depuis le méta vivant (merge-base --is-ancestor "
                          f"en échec, code {code})",
                          remedy="le méta vivant a divergé de la source : "
                                 "constater l'état local puis relancer la "
                                 "mise à jour")
    # la borne : à partir d'ici, les commandes de bascule touchent le vivant
    _save(tx, "running", step="switch", switch_started=True)
    engine_journal.append_event(tx.journal_root, str(tx.job["id"]),
                                "switch_started", step="switch")
    # le .env final, calculé une fois à la préparation, écrit tel quel —
    # copie ATOMIQUE : un ENOSPC ici ne vide jamais le .env vivant (revue C)
    env_live = tx.hub_dir / ".env"
    _copy_atomic(_target_hub_dir(tx, log) / ".env", env_live)
    os.chmod(env_live, 0o600)
    # le méta vivant avance au SHA figé — plus de pull réseau pendant la bascule
    if target_sha:
        _advance_repo(tx, tx.meta_dir, str(target_sha), branch=branch, log=log,
                      secrets=secrets, subject="le méta vivant")
    result = tx.run(["git", "submodule", "update", "--init", "--recursive"],
                    cwd=tx.meta_dir, log_path=log, env=_git_env(),
                    timeout=_GIT_SWITCH_TIMEOUT, secrets=secrets)
    if result.returncode != 0:
        raise TxError("switch", f"alignement des sous-modules impossible "
                      f"(code {result.returncode})")
    _reattach_submodules(tx, (_read_manifest(tx) or {}).get("git") or {},
                         log, "switch")
    result = tx.run(["docker", "compose", "-p", tx.project, "up", "-d"],
                    cwd=tx.hub_dir, log_path=tx.log("up"),
                    timeout=tx.budgets.up, secrets=secrets)
    if result.returncode != 0:
        raise TxError("switch",
                      f"docker compose -p {tx.project} up -d a échoué "
                      f"(code {result.returncode})",
                      remedy="voir logs/up.log dans le dossier du job")


def check_health(tx: HubTx, *, expected: str) -> engine_proc.HealthResult:
    """Porte de santé sur ``/api/health`` : status sain et numéro de version
    attendu (spéc §7-5), plafond ``budgets.health``."""
    port = env_manager.read_env(tx.hub_dir / ".env").get("HUB_API_PORT") or "8000"
    return engine_proc.health_gate(
        f"http://127.0.0.1:{port}/api/health",
        expected_version=str(expected) if expected else None,
        max_wait=tx.budgets.health, probe=tx.probe, sleep=tx.sleep)


# ── Retour arrière automatique, base comprise (tâche 10, spéc §13) ────────────


def rollback(tx: HubTx, *, cause: str, verdict_from: str | None = None,
             verdict_to: str | None = None) -> None:
    """Retour arrière automatique : arrêt de la nouvelle version (``hub-db``
    reste debout), base restaurée proprement — connexions résiduelles
    terminées, puis ``DROP``/``CREATE`` et replay du dump avec code de
    retour vérifié (jamais de replay à vif) —, ``.env`` restauré, méta et
    sous-modules remis à leur état d'origine, images précédentes
    re-marquées, ``up -d``, porte de santé rejouée sur la version d'origine.

    ``verdict_from``/``verdict_to`` : le voyage porté au verdict du succès —
    par défaut (retour arrière automatique) les versions ``from``/``to`` de
    la TRANSACTION avortée, lues dans le manifeste ; le retour MANUEL
    (:func:`run_manual_rollback`) les fournit explicitement : il part de la
    version d'origine défaite et rend la version d'origine.

    Issues : ``rolled_back`` (la restauration mécanique a réussi ET
    l'ancienne version repasse la porte de santé ; le point de restauration,
    consommé, est purgé — rétention = 1) ou ``rollback_failed`` (mécanique
    en échec, manifeste absent, ou porte de santé non repassée sur la
    version d'origine ; le point de restauration est conservé, procédure
    manuelle au remède — spec §13 : sans service sain, l'admin n'a que lui
    pour réessayer, jamais de « ✓ Rollback terminé » mensonger)."""
    _save(tx, "rolling_back", step="rollback")
    manifest = _read_manifest(tx)
    if manifest is None:
        _rollback_failed(tx, cause,
                         "aucun point de restauration (restore/manifest.json absent)")
        return
    try:
        _rollback_mechanics(tx, manifest)
    except TxError as error:
        _rollback_failed(tx, cause, error.detail or error.reason)
        return
    plan = dict(tx.job.get("plan") or {})
    versions = manifest.get("versions") or {}
    from_version = versions.get("from") or plan.get("from_version")
    to_version = versions.get("to") or plan.get("to_version")
    health = check_health(tx, expected=str(from_version or ""))
    if not health.ok:
        # l'ancienne version n'est pas revenue saine : le retour arrière a
        # échoué — pas de service sain, le point de restauration reste le
        # seul moyen de réessayer (spec §13 : jamais de « ✓ Rollback
        # terminé » mensonger)
        _rollback_failed(tx, cause, "", health=(from_version, health.detail))
        return
    _save(tx, "rolled_back",
          verdict=_verdict("rolled_back", cause,
                           from_version=verdict_from or from_version,
                           to_version=verdict_to or to_version,
                           remedy=None),
          error=cause)
    _discard_restore_point(tx, manifest)
    # même libération que ``succeed`` (revue I3) : worktrees retirés des
    # dépôts vivants et dossier de travail supprimé — APRÈS l'état final
    engine_git.release_worktrees(tx.run, _worktree_items(tx),
                                 log_path=tx.log("workspace"))
    shutil.rmtree(tx.work_dir, ignore_errors=True)


def _rollback_failed(tx: BaseTx, cause: str, detail: str, *,
                     up_command: str = "docker compose up -d",
                     repo_step: str = "",
                     health: tuple[str | None, str] | None = None) -> None:
    """Retour arrière en échec : le point de restauration est conservé et le
    remède décrit la procédure manuelle — jamais de « ✓ Rollback terminé »
    mensonger (spéc §13). ``up_command`` : la remontée du composant dans
    cette procédure ; ``repo_step`` : l'étape de remise en état de son dépôt
    (vide pour le Hub, dont la procédure est inchangée) — Hub et app.

    Deux causes d'échec, même issue : la mécanique en échec (``detail`` :
    l'étape en cause) ou — elle ayant réussi — une porte de santé qui ne
    repasse pas sur la version d'origine (``health`` : ``(version d'origine,
    constat)``). Sans service sain, l'admin n'a que le point de restauration
    pour réessayer : il n'est jamais purgé, l'espace de travail non plus."""
    plan = dict(tx.job.get("plan") or {})
    if health is None:
        failed, error = f"retour arrière en échec : {detail}", detail or cause
    else:
        failed = error = (f"la porte de santé n'est pas repassée sur "
                          f"{health[0]} : {health[1]}")
    _save(tx, "rollback_failed",
          verdict=_verdict(
              "rollback_failed",
              f"{cause} — {failed}",
              from_version=plan.get("from_version"),
              to_version=plan.get("to_version"),
              remedy="procédure manuelle : le point de restauration est conservé "
                     f"sous {tx.job_dir / 'restore'} — replay du dump via psql "
                     "(terminaison des connexions, DROP/CREATE, ON_ERROR_STOP=1), "
                     "repos de env.bak, re-marquage des images :rollback-* sur "
                     f":latest{repo_step}, puis {up_command}"),
          error=error)


def _rollback_mechanics(tx: HubTx, manifest: dict) -> None:
    """La mécanique du retour arrière ; toute ``TxError`` levée ici conduit à
    ``rollback_failed`` (point de restauration conservé)."""
    project = manifest.get("project") or tx.project
    log = tx.log("rollback")
    secrets = _pat_secrets(tx)
    # arrêt propre de la nouvelle version — hub-db reste debout (spéc §13)
    result = tx.run(["docker", "compose", "-p", project, "stop", "hub-api"],
                    cwd=tx.hub_dir, log_path=log, timeout=tx.budgets.up,
                    secrets=secrets)
    if result.returncode != 0:
        raise TxError("rollback", f"arrêt de hub-api impossible (code {result.returncode})")
    db = dict(manifest.get("db") or {})
    container = str(db.get("container") or "hub-db")
    user = str(db.get("user") or "hubadmin")
    name = str(db.get("name") or "hub_auth")

    def psql(*args: str):
        return tx.run(["docker", "exec", container, "psql", "-U", user, *args],
                      log_path=log, timeout=tx.budgets.dump, secrets=secrets)

    # la base vient d'être (re)démarrée : elle doit accepter les connexions
    _wait_postgres(tx, psql)
    # la base est restaurée proprement : connexions terminées, DROP/CREATE
    result = psql("-d", "postgres", "-c",
                  "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                  f"WHERE datname = '{name}' AND pid <> pg_backend_pid()")
    if result.returncode != 0:
        raise TxError("rollback",
                      f"terminaison des connexions à {name} impossible "
                      f"(code {result.returncode})")
    result = psql("-d", "postgres", "-c", f'DROP DATABASE IF EXISTS "{name}"')
    if result.returncode != 0:
        raise TxError("rollback", f"DROP DATABASE impossible (code {result.returncode})")
    result = psql("-d", "postgres", "-c", f'CREATE DATABASE "{name}" OWNER "{user}"')
    if result.returncode != 0:
        raise TxError("rollback", f"CREATE DATABASE impossible (code {result.returncode})")
    # replay du dump entier, code de retour vérifié
    # ``-i`` OBLIGATOIRE : sans lui, ``docker exec`` ne transmet pas l'entrée
    # standard, ``psql`` ne lit rien et rend 0 — un replay à vide SILENCIEUX
    # après DROP/CREATE (recette VM du 08/12 : base vide, « rolled_back »).
    result = tx.run(["docker", "exec", "-i", container, "psql", "-U", user,
                     "-d", name, "-v", "ON_ERROR_STOP=1"],
                    log_path=log, stdin_path=tx.job_dir / "restore" / f"{name}.sql",
                    timeout=tx.budgets.dump, secrets=secrets)
    if result.returncode != 0 or result.timed_out:
        raise TxError("rollback",
                      f"le replay du dump a échoué (code {result.returncode}) — "
                      "la base n'est pas en état")
    # .env restauré depuis la copie du point de restauration (atomique,
    # revue C : jamais un .env vivant vidé par une copie en échec)
    env_bak = tx.job_dir / "restore" / "env.bak"
    if not env_bak.is_file():
        raise TxError("rollback", "env.bak absent du point de restauration")
    env_live = tx.hub_dir / ".env"
    _copy_atomic(env_bak, env_live)
    os.chmod(env_live, 0o600)
    # méta vivant remis à son état d'origine
    git_info = dict(manifest.get("git") or {})
    branch = git_info.get("meta_branch")
    meta_sha = git_info.get("meta_sha")
    if branch:
        result = tx.run(["git", "checkout", str(branch)], cwd=tx.meta_dir,
                        log_path=log, env=_git_env(),
                        timeout=_GIT_SWITCH_TIMEOUT, secrets=secrets)
        if result.returncode != 0:
            raise TxError("rollback", f"checkout de {branch} impossible "
                          f"(code {result.returncode})")
    if meta_sha:
        if branch:
            result = tx.run(["git", "reset", "--hard", str(meta_sha)],
                            cwd=tx.meta_dir, log_path=log, env=_git_env(),
                            timeout=_GIT_SWITCH_TIMEOUT, secrets=secrets)
        else:
            result = tx.run(["git", "checkout", "--detach", str(meta_sha)],
                            cwd=tx.meta_dir, log_path=log, env=_git_env(),
                            timeout=_GIT_SWITCH_TIMEOUT, secrets=secrets)
        if result.returncode != 0:
            raise TxError("rollback", "le méta vivant n'a pas pu revenir à son "
                          f"SHA d'origine (code {result.returncode})")
    result = tx.run(["git", "submodule", "update", "--init", "--recursive", "--force"],
                    cwd=tx.meta_dir, log_path=log, env=_git_env(),
                    timeout=_GIT_SWITCH_TIMEOUT, secrets=secrets)
    if result.returncode != 0:
        raise TxError("rollback", f"alignement des sous-modules impossible "
                      f"(code {result.returncode})")
    _reattach_submodules(tx, git_info, log, "rollback")
    # images précédentes re-marquées puis remontées
    _retag_previous_images(tx, project, manifest.get("images") or [],
                           log=log, secrets=secrets)
    result = tx.run(["docker", "compose", "-p", project, "up", "-d"],
                    cwd=tx.hub_dir, log_path=log, timeout=tx.budgets.up,
                    secrets=secrets)
    if result.returncode != 0:
        raise TxError("rollback", f"docker compose -p {project} up -d a échoué "
                      f"(code {result.returncode})")


def _retag_previous_images(tx: BaseTx, project: str, images: list, *,
                           log: Path, secrets: tuple[str, ...]) -> None:
    """Re-marque ``:latest`` sur les images précédentes d'un composant (Hub
    et app) : ``docker tag <projet>-<service>:<étiquette>
    <projet>-<service>:latest`` pour chaque ``[service, étiquette]`` du
    manifeste ; ``TxError("rollback")`` sinon."""
    for service, tag in images or []:
        base = f"{project}-{service}"
        result = tx.run(["docker", "tag", f"{base}:{tag}", f"{base}:latest"],
                        log_path=log, timeout=_IMAGE_INSPECT_TIMEOUT,
                        secrets=secrets)
        if result.returncode != 0:
            raise TxError("rollback", f"re-marquage de {base} impossible "
                          f"(code {result.returncode})")


def _discard_restore_point(tx: BaseTx, manifest: dict, *,
                           secrets: tuple[str, ...] = ()) -> None:
    """Un retour arrière réussi consomme son point de restauration
    (rétention = 1, spéc §13) : tags ``:rollback-*`` retirés puis
    ``restore/`` supprimé — best effort."""
    project = manifest.get("project") or tx.project
    for service, tag in manifest.get("images") or []:
        tx.run(["docker", "rmi", f"{project}-{service}:{tag}"],
               log_path=tx.log("rollback"), timeout=_IMAGE_INSPECT_TIMEOUT,
               secrets=secrets)
    shutil.rmtree(tx.job_dir / "restore", ignore_errors=True)


# Rétention = 1 (spéc §13) : ces états terminaux portent encore un point de
# restauration purgable quand un job plus récent réussit.
_RESTORE_KEEP_STATES = ("succeeded", "rolled_back", "failed")


def purge_previous_restore_points(journal_root: Path, subject: str,
                                  keep_job_id: str, *, run=None,
                                  log_path: Path | None = None) -> list[str]:
    """Pour les autres jobs ``succeeded``/``rolled_back``/``failed`` du même
    sujet : retire leur ``restore/`` et leurs tags ``:rollback-*`` (les tags
    sont lus dans leur manifeste). Retourne les identifiants purgés."""
    purged: list[str] = []
    keep = str(keep_job_id)
    for job in engine_journal.list_jobs(journal_root, limit=500):
        job_id = str(job.get("id"))
        if job_id == keep or job.get("subject") != subject:
            continue
        if str(job.get("state")) not in _RESTORE_KEEP_STATES:
            continue
        restore = Path(journal_root) / job_id / "restore"
        manifest = None
        try:
            manifest = json.loads(
                (restore / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = None
        if not manifest and not restore.exists():
            continue
        if run is not None and manifest and log_path is not None:
            project = manifest.get("project")
            for service, tag in manifest.get("images") or []:
                if project:
                    run(["docker", "rmi", f"{project}-{service}:{tag}"],
                        log_path=log_path, timeout=_IMAGE_INSPECT_TIMEOUT)
        shutil.rmtree(restore, ignore_errors=True)
        purged.append(job_id)
    return purged


def _purge_previous(tx: BaseTx, subject: str, *,
                    run: Callable[..., engine_proc.CmdResult],
                    worktree_items: list[tuple[Path, str, Path]]) -> None:
    """Fin de job réussie, commune au Hub et aux apps : purge des points de
    restauration ANTÉRIEURS du même sujet — le nouveau devient « le
    précédent » (rétention = 1, spéc §13) —, libération des worktrees et
    suppression du dossier de travail."""
    purge_previous_restore_points(tx.journal_root, subject, str(tx.job["id"]),
                                  run=run, log_path=tx.log("purge"))
    engine_git.release_worktrees(run, worktree_items,
                                 log_path=tx.log("workspace"))
    shutil.rmtree(tx.work_dir, ignore_errors=True)


def succeed(tx: HubTx, reason: str) -> None:
    """Verdict positif : état ``succeeded`` (verdict complet), purge des
    points de restauration ANTÉRIEURS — le nouveau devient « le précédent »
    (rétention = 1, spéc §13) —, libération des worktrees et suppression du
    dossier de travail."""
    plan = dict(tx.job.get("plan") or {})
    from_version = plan.get("from_version")
    to_version = plan.get("to_version")
    detail = "simulation : aucun changement appliqué" if reason == "dry_run" \
        else f"Hub mis à jour : {from_version} → {to_version}"
    _save(tx, "succeeded",
          verdict=_verdict(reason, detail, from_version=from_version,
                           to_version=to_version, remedy=None))
    _purge_previous(tx, str(tx.job.get("subject")), run=tx.run,
                    worktree_items=_worktree_items(tx))


def _switch_began(tx: BaseTx) -> bool:
    """Vrai si l'événement ``switch_started`` est au journal : la borne de
    reprise (les commandes de bascule ont pu toucher le vivant)."""
    return any(event.get("type") == "switch_started"
               for event in engine_journal.read_events(tx.journal_root,
                                                       str(tx.job["id"])))


def _fail_before_switch(tx: HubTx, plan: dict, error: TxError) -> None:
    """Échec avant la bascule : rien de vivant n'a été modifié — ``failed``
    avec la catégorie de l'erreur, étiquettes de la préparation défaites,
    espace de travail purgé et ``restore/`` retiré."""
    _undo_rollback_tags(tx, tx.project, plan.get("rollback_images") or [],
                        secrets=_pat_secrets(tx))
    engine_git.release_worktrees(tx.run, _worktree_items(tx),
                                 log_path=tx.log("workspace"))
    shutil.rmtree(tx.work_dir, ignore_errors=True)
    shutil.rmtree(tx.job_dir / "restore", ignore_errors=True)
    _fail(tx, error, from_version=plan.get("from_version"),
          to_version=plan.get("to_version"))


def _after_switch_failure(tx: HubTx, cause: str) -> int:
    """Échec après la borne de bascule (événement ``switch_started``) ou
    porte de santé non passée : retour arrière automatique (tâche 10).
    Retourne 3 si le composant est bien revenu, 1 sinon."""
    rollback(tx, cause=cause)
    return 3 if str(tx.job.get("state")) == "rolled_back" else 1


def _run_approved(tx: HubTx) -> int:
    """La suite d'un job approuvé : approbation des valeurs → re-vérification
    des images attendues → point de restauration → bascule → porte de santé
    → succès. Les images sont re-vérifiées AVANT le point de restauration :
    la fenêtre d'approbation dure jusqu'à 24 h et un nettoyage d'images
    suffit à faire disparaître la leur — l'échec est alors propre, la
    première mutation (les tags docker du point de restauration) n'a pas eu
    lieu. Une ``TxError`` avant la borne de bascule termine en ``failed``
    (nettoyage complet) ; après, en retour arrière (tâche 10). Filet (revue
    C) : toute exception non-``TxError`` APRÈS la borne — le vivant est dans
    un état inconnu — déclenche aussi le retour arrière, jamais un
    ``failed`` terminal ; avant la borne, rien de vivant n'a été modifié :
    elle remonte (le moteur la convertit en ``failed``)."""
    request = dict(tx.job.get("request") or {})
    if not (request.get("approved") or request.get("auto_approve")):
        return 1                       # attend l'approbation : ne se poursuit pas seul
    plan = dict(tx.job.get("plan") or {})
    try:
        approve(tx, dict(request.get("values") or {}))
        _verify_images(tx, plan.get("images_expected") or [],
                       secrets=_pat_secrets(tx))
        create_restore_point(tx)
        switch(tx)
        health = check_health(tx, expected=str(plan.get("to_version") or ""))
    except TxError as error:
        if _switch_began(tx):
            return _after_switch_failure(tx, error.detail or error.reason)
        _fail_before_switch(tx, plan, error)
        return 1
    except Exception as error:  # filet revue C : verdict explicite, jamais un crash muet
        if _switch_began(tx):
            return _after_switch_failure(tx, str(error))
        raise                       # avant la borne : ``failed`` reste possible
    if not health.ok:
        return _after_switch_failure(
            tx, f"porte de santé non passée : {health.detail}")
    succeed(tx, "updated")
    return 0


def _reset_approval_if_target_moved(tx: BaseTx, approved_plan: dict) -> None:
    """Une reprise dont la cible a changé retire l'approbation (Hub et app)
    : l'admin a approuvé un plan, pas un autre (spéc §7-2 — « la
    confirmation de l'admin qui lance la suite »). Appelée APRÈS la nouvelle
    préparation d'un job repris (``interrupted`` + ``resume``) avec le plan
    qui était approuvé : si la préparation propose un plan dont la cible
    diffère — état ``awaiting_approval`` ou ``blocked_host_step`` — et que
    la demande porte encore ``approved``, le drapeau revient à faux
    (persisté, l'état ne change pas) et l'événement ``approval_reset``
    journalise l'ancienne et la nouvelle cible. Derrière une étape hôte,
    l'approbation est donc déjà retirée quand « recontrôler » (détection
    vide) ramène le job en ``awaiting_approval`` : il attend un clic au lieu
    de s'exécuter. ``auto_approve`` n'est pas retiré : consentement explicite
    à exécuter sans confirmation. Cible inchangée, ou préparation finie sans
    plan à approuver (``failed``, déjà à jour) : rien ne bouge."""
    state = str(tx.job.get("state") or "")
    if state not in ("awaiting_approval", "blocked_host_step"):
        return
    plan = dict(tx.job.get("plan") or {})
    target_sha = plan.get("target_sha")
    if not target_sha or target_sha == approved_plan.get("target_sha"):
        return                  # cible inchangée : l'approbation vaut pour ce plan
    request = dict(tx.job.get("request") or {})
    if not request.get("approved"):
        return
    request["approved"] = False
    _save(tx, state, request=request)
    engine_journal.append_event(
        tx.journal_root, str(tx.job["id"]), "approval_reset",
        previous_target_sha=approved_plan.get("target_sha"),
        previous_version=approved_plan.get("to_version"),
        target_sha=target_sha, version=plan.get("to_version"))


def _consume_flag(tx: BaseTx, flag: str) -> None:
    """Consomme un drapeau de reprise de la demande — ``resume`` ou
    ``recheck``, posé par un clic de l'admin : remis à faux et persisté, l'état
    inchangé, AVANT que le job ne poursuive. Un clic n'autorise QU'UNE
    reprise : un job coupé de nouveau attend un nouveau clic au lieu de
    repartir seul à chaque balayage du démon (fetch et build relancés), un
    job toujours bloqué ne repasse pas seul le contrôle d'étapes hôte. Un
    nouveau clic (``POST /jobs/<id>/resume`` ou ``/recheck``) le repose."""
    request = dict(tx.job.get("request") or {})
    request[flag] = False
    _save(tx, str(tx.job.get("state") or ""), request=request)


def _dry_run_verdict(plan: dict) -> dict:
    return _verdict("dry_run", "simulation : aucun changement appliqué",
                    from_version=plan.get("from_version"),
                    to_version=plan.get("to_version"))


def _finish_dry_run(tx: HubTx, plan: dict) -> int:
    """Fin d'un plan à sec hors de la sortie de la préparation (derrière une
    étape hôte, après « recontrôler ») : même verdict, même parc — les
    étiquettes de la préparation sont défaites, l'espace de travail purgé."""
    _undo_rollback_tags(tx, tx.project, list(plan.get("rollback_images") or []),
                        secrets=_pat_secrets(tx))
    _release_workspace(tx, _worktree_items(tx))
    _save(tx, "succeeded", plan=plan,
          versions={"from": plan.get("from_version"),
                    "to": plan.get("to_version")},
          verdict=_dry_run_verdict(plan))
    return 0


def _finish_dry_run_app(tx: AppTx, plan: dict) -> int:
    secrets = _pat_secrets(tx)
    _undo_rollback_tags(tx, tx.project, list(plan.get("rollback_images") or []),
                        secrets=secrets)
    _release_workspace(tx, _job_worktree_items(tx),
                       run=_with_secrets(tx.run, secrets))
    _save(tx, "succeeded", plan=plan,
          versions={"from": plan.get("from_version"),
                    "to": plan.get("to_version")},
          verdict=_dry_run_verdict(plan))
    return 0


def _drive(tx: BaseTx, *, prepare: Callable[..., dict | None],
           run_approved: Callable[..., int],
           rollback: Callable[..., None],
           finish_dry_run: Callable[[dict], int]) -> int:
    """Machine à états d'un job, commune au Hub et aux apps : pilote le job
    selon son état, en boucle jusqu'à un état qui ne se poursuit pas seul.
    ``prepare`` (depuis ``queued`` ou une reprise), ``run_approved`` (job
    approuvé) et ``rollback`` (retour arrière repris) sont ceux du kind.
    Une reprise (``interrupted`` + ``resume``) refait la préparation — la
    cible a pu changer : l'approbation alors ne vaut plus
    (:func:`_reset_approval_if_target_moved`). Les drapeaux ``resume`` et
    ``recheck`` sont consommés UNE seule fois (:func:`_consume_flag`) : posés
    par un clic, ils sont persistés à faux avant que le job ne poursuive.
    Retourne 0 si ``succeeded``, 3 si ``rolled_back``, 1 sinon."""
    while True:
        state = str(tx.job.get("state") or "")
        if state == "queued":
            prepare(tx)
            continue
        if state == "awaiting_approval":
            return run_approved(tx)
        if state == "blocked_host_step":
            request = dict(tx.job.get("request") or {})
            if not request.get("recheck"):
                return 1               # attend le « recontrôler » de l'admin
            _consume_flag(tx, "recheck")   # un clic n'autorise qu'UN contrôle
            plan = dict(tx.job.get("plan") or {})
            found = list(tx.host_check(tx.run, tx.parc_root,
                                       log_path=tx.log("host_steps"),
                                       timeout=tx.budgets.host_check))
            plan["host_steps"] = found
            if found:
                # toujours bloqué, avec la liste à jour
                plan["remedy"] = engine_host.HOST_STEP_REMEDY
                tx.job["plan"] = plan
                _write_plan(tx, plan)
                _save(tx, "blocked_host_step", plan=plan,
                      verdict=_verdict("host_steps", _host_step_text(found),
                                       from_version=plan.get("from_version"),
                                       to_version=plan.get("to_version"),
                                       remedy=engine_host.HOST_STEP_REMEDY))
                return 1
            # détection vide : la transaction reprend, l'espace de travail et
            # le plan restent valables — aucun rebuild (spéc §9)
            if tx.dry_run:
                # UN PLAN À SEC NE S'APPLIQUE JAMAIS. Arrivé ici, il était
                # sorti de la préparation AVANT sa sortie « dry_run » (livraison
                # 1 et 2) : avec auto_approve — posé pour un plan à sec — il
                # basculait pour de vrai au « recontrôler ».
                return finish_dry_run(tx, plan)
            tx.job["plan"] = plan
            _write_plan(tx, plan)
            _save(tx, "awaiting_approval", plan=plan)
            continue
        if state == "interrupted":
            request = dict(tx.job.get("request") or {})
            if not request.get("resume"):
                return 1               # attend la reprise d'un clic
            _consume_flag(tx, "resume")    # un clic n'autorise qu'UNE reprise
            approved_plan = dict(tx.job.get("plan") or {})
            prepare(tx)                # cible éventuellement changée : nouveau plan
            _reset_approval_if_target_moved(tx, approved_plan)
            continue
        if state == "rolling_back":
            cause = str((tx.job.get("verdict") or {}).get("detail")
                        or tx.job.get("error") or "reprise du retour arrière")
            rollback(tx, cause=cause)
            return 3 if str(tx.job.get("state")) == "rolled_back" else 1
        if state == "succeeded":
            return 0
        return 1


def execute(tx: HubTx) -> int:
    """Pilote le job selon son état, en boucle jusqu'à un état qui ne se
    poursuit pas seul. Retourne 0 si ``succeeded``, 3 si ``rolled_back``,
    1 sinon."""
    return _drive(tx, prepare=prepare, run_approved=_run_approved,
                  rollback=rollback, finish_dry_run=_finish_dry_run)


def decide_recovery(job: dict, events: list[dict]) -> str | None:
    """Décision de reprise pour un job d'un état actif dont l'exécutant
    n'est plus vivant (spéc §8) : bascule attestée dans le journal (événement
    ``switch_started``) ou état ``rolling_back`` → ``rollback`` (le composant
    est dans un état inconnu — jamais à moitié basculé) ; sinon
    ``interrupted``, artefacts conservés, reprise d'un clic. Hors état actif
    → ``None``."""
    state = str(job.get("state") or "")
    if state not in engine_journal.ACTIVE_STATES:
        return None
    if state == "rolling_back" or any(event.get("type") == "switch_started"
                                      for event in events):
        return "rollback"
    return "interrupted"


# ── Transaction d'app, du verdict à la bascule (livraison 2, tâches 7 et 8) ──
#
# Même modèle que le Hub — approbation, point de restauration, bascule courte,
# porte de santé, verdict, retour arrière — pour une cible d'app : le dossier
# réel de l'app (jamais un clone parasite), le projet compose de l'identité
# (jamais un ``-p <slug>`` fantôme), la base lue sur les labels. Les deux
# marqueurs de bascule gardent leur sens : le DRAPEAU ``switch_started`` est
# posé dès le point de restauration (poser des tags docker est déjà une
# mutation) ; l'ÉVÉNEMENT ``switch_started`` reste la borne — avant lui un
# échec termine en ``failed`` (rien de vivant modifié), après lui en retour
# arrière.


def _work_app_dir(tx: AppTx) -> Path:
    """L'app de l'espace de travail : ``work/<job-id>/APPS/<dossier>``, la
    forme du parc — le dossier réel, jamais le slug. En installation, c'est
    le clone réel de la source (dossier = slug de l'identité) que la bascule
    déplace vers ``APPS/<dossier>/``."""
    return tx.work_dir / engine_identity.APPS_DIRNAME / tx.app_dir.name


def _app_worktree_items(tx: AppTx) -> list[tuple[Path, str, Path]]:
    """Worktrees du job app (l'app et le socle du work space), pour leur
    libération en fin de job ; ``[]`` sans cible ni espace de travail."""
    target_sha = (tx.job.get("plan") or {}).get("target_sha")
    if not target_sha or not tx.work_dir.exists():
        return []
    return [(tx.app_dir, str(target_sha), _work_app_dir(tx)),
            (tx.socle_dir, "", tx.work_dir / _SOCLE_DIRNAME)]


def approve_app(tx: AppTx, values: dict[str, str]) -> None:
    """Écrit les valeurs d'approbation dans le ``.env`` de l'espace de travail
    et recalcule ``plan.env.missing_required`` — mêmes règles que
    :func:`approve` (``TxError("values")`` sur une variable obligatoire
    encore vide : jamais un démarrage qui échoue)."""
    _apply_approval(tx, _work_app_dir(tx), values)


def create_restore_point_app(tx: AppTx) -> dict:
    """Pose le point de restauration d'une app (rétention = 1, spéc §13) :
    chaque service CONSTRUIT a son image en service re-marquée
    ``<projet>-<service>:rollback-<version courante>`` (postgres jamais : son
    conteneur n'est pas reconstruit par la bascule), ``pg_dump`` de la base
    vers ``restore/<base>.sql`` (sortie brute, budget ``dump``, la base reste
    debout), ``.env`` vivant copié en ``restore/env.bak``, manifeste écrit en
    dernier. Un ``pg_dump`` en échec → ``TxError("dump")`` : pas de bascule
    sans point de restauration complet.

    Les lectures et les garde-fous passent AVANT la première écriture (conteneur
    de la base, ``.env`` vivant, état git, étiquettes de retour arrière) : un
    point de restauration incomplet n'est jamais commencé. Les étiquettes de
    retour arrière ne se posent PAS ici : elles l'ont été à la préparation,
    AVANT le build, sur l'image alors en service (cf.
    :func:`_tag_rollback_images`) — ici on les contrôle."""
    plan = dict(tx.job.get("plan") or {})
    # le drapeau est posé ici : le dump et la copie sont déjà une mutation ;
    # l'événement ``switch_started`` (posé par ``switch_app``) reste la borne.
    _save(tx, "running", step="restore_point", switch_started=True)
    log = tx.log("restore_point")
    secrets = _pat_secrets(tx)
    # toutes les commandes du job rédigent le PAT, y compris celles que
    # lancent ``engine_git`` (règle 6)
    run = _with_secrets(tx.run, secrets)
    restore = tx.job_dir / "restore"
    restore.mkdir(parents=True, exist_ok=True)
    project = tx.project
    container, user, db = tx.db_target(secrets=secrets)
    if not user or not db:
        raise TxError(
            "db",
            f"POSTGRES_USER ou POSTGRES_DB absent du .env de {tx.app_dir} : "
            "la base à sauvegarder est inconnue",
            remedy="renseigner POSTGRES_USER et POSTGRES_DB dans le .env de "
                   "l'app, puis relancer la mise à jour")
    built = build_services(_read_or_empty(_work_app_dir(tx) / _APP_COMPOSE))
    images = [list(pair) for pair in (plan.get("rollback_images") or [])]
    if [service for service, _tag in images] != built:
        raise TxError(
            "restore_point",
            "le plan ne porte pas d'étiquette de retour arrière pour chaque "
            "service construit (" + ", ".join(built) + ")",
            remedy="relancer la mise à jour : la préparation repose les "
                   "étiquettes de retour arrière")
    _verify_rollback_images(tx, project, images, secrets=secrets)
    env_live = tx.app_dir / ".env"
    if not env_live.is_file():
        raise TxError("restore_point", ".env vivant introuvable")
    pg_service = tx.pg_service
    branch = engine_git.current_branch(run, tx.app_dir, log_path=log)
    sha = engine_git.head_sha(run, tx.app_dir, log_path=log)
    # à partir d'ici le point de restauration se pose (dump, copie) — les
    # étiquettes de retour arrière sont celles de la préparation (``images``)
    dump_path = restore / f"{db}.sql"
    result = tx.run(["docker", "exec", container, "pg_dump", "-U", user, db],
                    log_path=tx.log("dump"), stdout_path=dump_path,
                    timeout=tx.budgets.dump, secrets=secrets)
    if result.returncode != 0 or result.timed_out:
        raise TxError("dump",
                      f"pg_dump de la base {db} a échoué (code {result.returncode})",
                      remedy="voir logs/dump.log dans le dossier du job — "
                             "pas de bascule sans point de restauration complet")
    if dump_path.exists():          # créé par run() (stdout_path) ; absent
        os.chmod(dump_path, 0o600)  # seulement dans les faux des tests (revue I1)
    env_bak = restore / "env.bak"
    _copy_atomic(env_live, env_bak)
    os.chmod(env_bak, 0o600)
    manifest = {
        "project": project,
        "images": images,
        "in_service": {service: dict(plan.get("images_expected") or {})[service]
                       for service, _tag in images
                       if service in dict(plan.get("images_expected") or {})},
        "db": {"container": container, "user": user, "name": db,
               "service": pg_service},
        "services": [service for service, _tag in images],
        "versions": {"from": plan.get("from_version"), "to": plan.get("to_version")},
        "git": {"branch": branch, "sha": sha},
    }
    manifest_path = restore / "manifest.json"
    engine_journal.write_json_atomic(manifest_path, manifest)
    _save(tx, "running", step="restore_point", restore_point=str(manifest_path))
    return manifest


def _app_https_up_args(app_dir: Path, env: dict[str, str]) -> list[str]:
    """Les arguments ``-f`` du ``up -d`` d'une app : la sélection du
    ``make up`` du template — base puis overlay ``docker-compose.https.yml``
    quand ``HTTPS_ENABLED != false`` et que l'overlay existe dans l'arbre
    vivant (l'overlay n'ajoute que le port 443 du frontend). Sans cette
    sélection, une bascule moteur fait disparaître le HTTPS publié
    (recette VM « pub-check » du 11/12/2026) ; sans overlay dans l'arbre ou
    HTTPS désactivé, liste vide — le compose par défaut, comportement
    inchangé."""
    if ((env.get("HTTPS_ENABLED") or "").strip().lower() != "false"
            and (app_dir / "docker-compose.https.yml").is_file()):
        return ["-f", "docker-compose.yml", "-f", "docker-compose.https.yml"]
    return []


def switch_app(tx: AppTx) -> None:
    """Bascule courte d'une app (spéc §7-4) : contrôles AVANT la borne (revue
    I2) — la porte de santé du ``.env`` final doit être sondable, et l'app
    vivante doit être ancêtre de la cible (``TxError("source")`` : le job
    finit ``failed``, rien de vivant modifié) —, puis la borne — état
    ``running``, étape ``switch``, événement ``switch_started`` —,
    revérification des images que le ``up -d`` vivant attendra, en dernier
    recours (une image disparue PENDANT le point de restauration a passé la
    revérification d'avant ; ``TxError("image_missing")`` suit alors le
    chemin du retour arrière : la bascule est annoncée), ``.env`` final
    écrit tel quel dans le vivant (0600, jamais ``sync-env``), dépôt vivant
    avancé au SHA figé (``merge --ff-only`` sur une branche,
    ``checkout --detach`` sinon — même règle que le Hub), arrêt de TOUT le
    projet compose (postgres compris) puis ``up -d`` depuis des images déjà
    construites — jamais ``make`` ; la sélection des fichiers compose est
    celle du ``make up`` (overlay HTTPS, cf.
    :func:`_app_https_up_args`)."""
    plan = dict(tx.job.get("plan") or {})
    target_sha = plan.get("target_sha")
    log = tx.log("switch")
    secrets = _pat_secrets(tx)
    run = _with_secrets(tx.run, secrets)
    branch = engine_git.current_branch(run, tx.app_dir, log_path=log)
    # Revérifications AVANT la borne : rien de vivant n'est encore modifié —
    # un échec propre ici termine en ``failed`` (nettoyage).
    final_env = engine_env.parse_env(_read_or_empty(_work_app_dir(tx) / ".env"))
    if not final_env.get("API_PORT", "").strip():
        raise TxError(
            "identity",
            "API_PORT absent du .env final de l'app : sa porte de santé ne "
            "pourrait pas être sondée après la bascule",
            remedy="renseigner API_PORT dans le .env de l'app, puis relancer "
                   "la mise à jour")
    if target_sha:
        # la tête VIVANTE de l'app (son SHA, attachée ou détachée) doit être
        # ancêtre de la cible : ``merge --ff-only`` ne peut rien faire d'autre
        try:
            live_sha = engine_git.head_sha(run, tx.app_dir, log_path=log)
        except engine_git.SourceError as error:
            raise TxError(
                "source", f"la tête de l'app vivante est illisible : {error}",
                remedy="vérifier le dépôt de l'app, puis relancer la mise à jour"
            ) from error
        code = _ancestor_code(tx, tx.app_dir, live_sha, str(target_sha),
                              log=log, secrets=secrets)
        if code != 0:
            raise TxError(
                "source",
                "l'app vivante a divergé de sa source : la cible n'est pas "
                "atteignable en fast-forward (merge-base --is-ancestor en "
                f"échec, code {code})",
                remedy="constatez les commits locaux du clone de l'app puis "
                       "alignez-le sur sa source avant de relancer la mise à "
                       "jour")
    # la borne : à partir d'ici, les commandes de bascule touchent le vivant
    _save(tx, "running", step="switch", switch_started=True)
    engine_journal.append_event(tx.journal_root, str(tx.job["id"]),
                                "switch_started", step="switch")
    _verify_images(tx, plan.get("build_images") or [], secrets=secrets)
    # le .env final, calculé une fois à la préparation, écrit tel quel —
    # copie ATOMIQUE : un ENOSPC ici ne vide jamais le .env vivant (revue C)
    env_live = tx.app_dir / ".env"
    _copy_atomic(_work_app_dir(tx) / ".env", env_live)
    os.chmod(env_live, 0o600)
    # le dépôt vivant avance au SHA figé — plus de pull réseau pendant la bascule
    if target_sha:
        _advance_repo(tx, tx.app_dir, str(target_sha), branch=branch, log=log,
                      secrets=secrets, subject="l'app vivante")
    # arrêt de tout le projet (postgres compris), puis remontée depuis les
    # images déjà construites — le compose est celui du vivant, à la cible
    result = tx.run(["docker", "compose", "-p", tx.project, "stop"],
                    cwd=tx.app_dir, log_path=tx.log("stop"),
                    timeout=tx.budgets.up, secrets=secrets)
    if result.returncode != 0:
        raise TxError("switch",
                      f"docker compose -p {tx.project} stop a échoué "
                      f"(code {result.returncode})",
                      remedy="voir logs/stop.log dans le dossier du job")
    result = tx.run(["docker", "compose", "-p", tx.project,
                     *_app_https_up_args(tx.app_dir, final_env), "up", "-d"],
                    cwd=tx.app_dir, log_path=tx.log("up"),
                    timeout=tx.budgets.up, secrets=secrets)
    if result.returncode != 0:
        raise TxError("switch",
                      f"docker compose -p {tx.project} up -d a échoué "
                      f"(code {result.returncode})",
                      remedy="voir logs/up.log dans le dossier du job")


def check_health_app(tx: AppTx, *, expected: str | None) -> engine_proc.HealthResult:
    """Porte de santé de l'app (spéc §7-5) : ``/api/health`` sur le port API
    du ``.env`` vivant (``health_url()``), status sain et numéro de version
    attendu, plafond ``budgets.health`` — défauts de la livraison 1. Version
    attendue inconnue (``None`` : VERSION absente de la cible, ou de
    l'origine) : porte sur le seul statut."""
    return engine_proc.health_gate(
        tx.health_url(),
        expected_version=str(expected) if expected else None,
        max_wait=tx.budgets.health, probe=tx.probe, sleep=tx.sleep)


def succeed_app(tx: AppTx, reason: str, *, finalize: dict | None = None) -> None:
    """Verdict positif d'un job app : état ``succeeded`` (verdict complet),
    purge des points de restauration ANTÉRIEURS du même sujet — le slug de
    l'app ; le nouveau devient « le précédent » (rétention = 1, spéc §13) —,
    libération des worktrees des deux dépôts vivants et suppression du
    dossier de travail.

    ``finalize`` (installation, livraison 3) : l'issue du post-verdict rendue
    par :func:`_install_finalize` — le verdict gagne ``finalize``
    (``{"cert", "coffre"}``) et ``warnings`` (les avertissements de cette
    finalisation, liste toujours présente)."""
    plan = dict(tx.job.get("plan") or {})
    from_version = plan.get("from_version")
    to_version = plan.get("to_version") or "version inconnue"
    subject = tx.job.get("subject")
    if reason == "dry_run":
        detail = "simulation : aucun changement appliqué"
    elif from_version:
        detail = f"App {subject} mise à jour : {from_version} → {to_version}"
    else:
        detail = f"App {subject} installée : {to_version}"
    verdict = _verdict(reason, detail, from_version=from_version,
                       to_version=plan.get("to_version"), remedy=None)
    if finalize is not None:
        verdict["finalize"] = {"cert": finalize["cert"],
                               "coffre": finalize["coffre"]}
        verdict["warnings"] = list(finalize.get("warnings") or [])
    _save(tx, "succeeded", verdict=verdict)
    secrets = _pat_secrets(tx)
    _purge_previous(tx, str(tx.job.get("subject")),
                    run=_with_secrets(tx.run, secrets),
                    worktree_items=_job_worktree_items(tx))


def _fail_before_switch_app(tx: AppTx, plan: dict, error: TxError) -> None:
    """Échec avant la bascule : rien de vivant n'a été modifié — ``failed``
    avec la catégorie de l'erreur, étiquettes de la préparation défaites,
    worktrees retirés des deux dépôts vivants, espace de travail purgé et
    ``restore/`` retiré."""
    secrets = _pat_secrets(tx)
    _undo_rollback_tags(tx, tx.project, plan.get("rollback_images") or [],
                        secrets=secrets)
    engine_git.release_worktrees(_with_secrets(tx.run, secrets),
                                 _app_worktree_items(tx),
                                 log_path=tx.log("workspace"))
    shutil.rmtree(tx.work_dir, ignore_errors=True)
    shutil.rmtree(tx.job_dir / "restore", ignore_errors=True)
    _fail(tx, error, from_version=plan.get("from_version"),
          to_version=plan.get("to_version"))


def _after_switch_failure_app(tx: AppTx, cause: str) -> int:
    """Échec après la borne de bascule (événement ``switch_started``) ou
    porte de santé non passée : retour arrière automatique (tâche 8).
    Retourne 3 si l'app est bien revenue, 1 sinon."""
    rollback_app(tx, cause=cause)
    return 3 if str(tx.job.get("state")) == "rolled_back" else 1


def _run_approved_app(tx: AppTx) -> int:
    """La suite d'un job approuvé : approbation des valeurs → re-vérification
    des images attendues → point de restauration → bascule → porte de santé
    sur la version cible → succès. Les images sont re-vérifiées AVANT le
    point de restauration (fenêtre d'approbation de jusqu'à 24 h : un
    nettoyage d'images suffit à faire disparaître la leur) — l'échec est
    alors propre, la première mutation n'a pas eu lieu. Une ``TxError``
    avant la borne de bascule termine en ``failed`` (nettoyage complet) ;
    après, en retour arrière (tâche 8). Filet (revue C) : toute exception
    non-``TxError`` APRÈS la borne — l'app vivante est dans un état
    inconnu — déclenche aussi le retour arrière, jamais un ``failed``
    terminal ; avant la borne, rien de vivant n'a été modifié : elle
    remonte (le moteur la convertit en ``failed``)."""
    request = dict(tx.job.get("request") or {})
    if not (request.get("approved") or request.get("auto_approve")):
        return 1                       # attend l'approbation : ne se poursuit pas seul
    plan = dict(tx.job.get("plan") or {})
    try:
        approve_app(tx, dict(request.get("values") or {}))
        _verify_images(tx, plan.get("build_images") or [],
                       secrets=_pat_secrets(tx))
        create_restore_point_app(tx)
        switch_app(tx)
        health = check_health_app(tx, expected=plan.get("to_version"))
    except TxError as error:
        if _switch_began(tx):
            return _after_switch_failure_app(tx, error.detail or error.reason)
        _fail_before_switch_app(tx, plan, error)
        return 1
    except Exception as error:  # filet revue C : verdict explicite, jamais un crash muet
        if _switch_began(tx):
            return _after_switch_failure_app(tx, str(error))
        raise                       # avant la borne : ``failed`` reste possible
    if not health.ok:
        return _after_switch_failure_app(
            tx, f"porte de santé non passée : {health.detail}")
    succeed_app(tx, "updated")
    return 0


def execute_app(tx: AppTx) -> int:
    """Pilote un job app selon son état, en boucle jusqu'à un état qui ne se
    poursuit pas seul (même machine à états que le Hub), par le chemin de
    son mode : ``request.mode == "install"`` → installation
    (:func:`prepare_app_install`, :func:`_run_approved_install`,
    :func:`_install_undo` en lieu et place du retour arrière) ; sinon mise à
    jour — ``queued`` → :func:`prepare_app` ; ``awaiting_approval`` approuvé
    → approbation, point de restauration, bascule, porte de santé, verdict ;
    ``blocked_host_step`` + « recontrôler » → nouvelle passe d'étapes hôte,
    vide → ``awaiting_approval`` sans rebuild ; ``interrupted`` + reprise →
    nouvelle préparation ; ``rolling_back`` → :func:`rollback_app`.
    Retourne 0 si ``succeeded``, 3 si ``rolled_back``, 1 sinon."""
    if is_install(tx):
        return _drive(tx, prepare=prepare_app_install,
                      run_approved=_run_approved_install, rollback=_install_undo,
                      finish_dry_run=_finish_dry_run_app)
    return _drive(tx, prepare=prepare_app, run_approved=_run_approved_app,
                  rollback=rollback_app, finish_dry_run=_finish_dry_run_app)


def rollback_app(tx: AppTx, *, cause: str, verdict_from: str | None = None,
                 verdict_to: str | None = None) -> None:
    """Retour arrière automatique d'une app (tâche 8, spéc §13) : arrêt du
    projet, base seule relancée puis restaurée proprement — connexions
    résiduelles terminées, ``DROP``/``CREATE`` et replay du dump avec code de
    retour vérifié (jamais de replay à vif) —, ``.env`` restauré, dépôt vivant
    remis à son état d'origine (``checkout <branche>`` puis ``reset --hard``
    — retour arrière seul), images précédentes re-marquées, ``up -d``, porte
    de santé rejouée sur la version d'origine.

    ``verdict_from``/``verdict_to`` : le voyage porté au verdict du succès —
    par défaut (retour arrière automatique) les versions ``from``/``to`` de
    la TRANSACTION avortée, lues dans le manifeste ; le retour MANUEL
    (:func:`run_manual_rollback`) les fournit explicitement.

    Issues : ``rolled_back`` (la restauration mécanique a réussi ET
    l'ancienne version repasse la porte de santé ; le point de restauration,
    consommé, est purgé — rétention = 1) ou ``rollback_failed`` (mécanique
    en échec — ``TxError("rollback")`` et assimilés —, manifeste absent, ou
    porte de santé non repassée sur la version d'origine ; le point de
    restauration est conservé, procédure manuelle au remède — spec §13 :
    sans service sain, l'admin n'a que lui pour réessayer, jamais de « ✓
    Rollback terminé » mensonger)."""
    _save(tx, "rolling_back", step="rollback")
    try:
        manifest = _read_manifest(tx)
        if manifest is None:
            raise TxError("rollback",
                          "aucun point de restauration (restore/manifest.json "
                          "absent)")
        _rollback_app_mechanics(tx, manifest)
    except TxError as error:
        _rollback_failed_app(tx, cause, error.detail or error.reason)
        return
    plan = dict(tx.job.get("plan") or {})
    versions = manifest.get("versions") or {}
    from_version = versions.get("from") or plan.get("from_version")
    to_version = versions.get("to") or plan.get("to_version")
    try:
        health = check_health_app(
            tx, expected=str(from_version) if from_version else None)
    except TxError as error:
        # porte de santé illisible (.env sans port) : constat d'échec, même issue
        health = engine_proc.HealthResult(ok=False, detail=error.detail or error.reason)
    if not health.ok:
        # l'ancienne version n'est pas revenue saine (ou sa porte est
        # illisible) : le retour arrière a échoué — pas de service sain, le
        # point de restauration reste le seul moyen de réessayer (spec §13)
        _rollback_failed_app(tx, cause, "", health=(from_version, health.detail))
        return
    _save(tx, "rolled_back",
          verdict=_verdict("rolled_back", cause,
                           from_version=verdict_from or from_version,
                           to_version=verdict_to or to_version,
                           remedy=None),
          error=cause)
    secrets = _pat_secrets(tx)
    _discard_restore_point(tx, manifest, secrets=secrets)
    # même libération que ``succeed_app`` (revue I3) : worktrees retirés des
    # dépôts vivants et dossier de travail supprimé — APRÈS l'état final
    engine_git.release_worktrees(_with_secrets(tx.run, secrets),
                                 _app_worktree_items(tx),
                                 log_path=tx.log("workspace"))
    shutil.rmtree(tx.work_dir, ignore_errors=True)


FAILED_APP_LOG = "app_failed"


def _capture_failed_app_logs(tx: AppTx, project: str, *,
                             secrets: tuple[str, ...] = ()) -> None:
    """Journal de l'app en échec, capturé AVANT son arrêt : une fois les
    conteneurs arrêtés — retirés à l'installation — plus rien ne dit
    pourquoi la porte de santé n'est pas passée (recette VM du 08/12 : api
    en boucle de redémarrage sur un ``PermissionError``, invisible du journal
    du job). Le verdict doit être expliqué (spéc §7-6 : étape en échec,
    extrait de log, remède). Au mieux : rien ici ne retarde ni ne masque le
    retour arrière — sort dans ``logs/app_failed.log``."""
    try:
        tx.run(["docker", "compose", "-p", project, "logs", "--no-color",
                "--tail", "200"], cwd=tx.app_dir,
               log_path=tx.log(FAILED_APP_LOG), timeout=60.0, secrets=secrets)
    except Exception:
        pass


def _rollback_app_mechanics(tx: AppTx, manifest: dict) -> None:
    """La mécanique du retour arrière d'app ; toute ``TxError`` levée ici
    conduit à ``rollback_failed`` (point de restauration conservé). Chaque
    code de retour est vérifié — jamais de « ✓ Rollback terminé » mensonger.
    Le point de restauration est contrôlé AVANT la première mutation : un
    constat détectable d'avance n'arrête jamais l'app pour rien."""
    project = manifest.get("project") or tx.project
    log = tx.log("rollback")
    secrets = _pat_secrets(tx)
    db = dict(manifest.get("db") or {})
    user = str(db.get("user") or "")
    name = str(db.get("name") or "")
    if not user or not name:
        raise TxError("rollback",
                      "utilisateur ou base inconnus du point de restauration")
    pg_service = str(db.get("service") or "") or tx.pg_service
    dump = tx.job_dir / "restore" / f"{name}.sql"
    env_bak = tx.job_dir / "restore" / "env.bak"
    if not dump.is_file():
        raise TxError("rollback", f"dump absent du point de restauration : {dump}")
    if not env_bak.is_file():
        raise TxError("rollback", "env.bak absent du point de restauration")
    # d'abord le journal de l'app en échec : l'arrêt l'emporterait
    _capture_failed_app_logs(tx, project, secrets=secrets)
    # arrêt de tout le projet : plus aucune connexion de la nouvelle version
    result = tx.run(["docker", "compose", "-p", project, "stop"],
                    cwd=tx.app_dir, log_path=log, timeout=tx.budgets.up,
                    secrets=secrets)
    if result.returncode != 0:
        raise TxError("rollback", f"arrêt du projet {project} impossible "
                      f"(code {result.returncode})")
    # la base seule relance (son service est celui du point de restauration)
    result = tx.run(["docker", "compose", "-p", project, "up", "-d", pg_service],
                    cwd=tx.app_dir, log_path=log, timeout=tx.budgets.up,
                    secrets=secrets)
    if result.returncode != 0:
        raise TxError("rollback", f"relance du service {pg_service} impossible "
                      f"(code {result.returncode})")
    # le conteneur est résolu par les labels : la relance a pu le recréer
    container = db_container(tx, secrets=secrets)

    def psql(*args: str):
        return tx.run(["docker", "exec", container, "psql", "-U", user, *args],
                      log_path=log, timeout=tx.budgets.dump, secrets=secrets)

    # la base vient d'être (re)démarrée : elle doit accepter les connexions
    _wait_postgres(tx, psql)
    # la base est restaurée proprement : connexions terminées, DROP/CREATE
    result = psql("-d", "postgres", "-c",
                  "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                  f"WHERE datname = '{name}' AND pid <> pg_backend_pid()")
    if result.returncode != 0:
        raise TxError("rollback",
                      f"terminaison des connexions à {name} impossible "
                      f"(code {result.returncode})")
    result = psql("-d", "postgres", "-c", f'DROP DATABASE IF EXISTS "{name}"')
    if result.returncode != 0:
        raise TxError("rollback", f"DROP DATABASE impossible (code {result.returncode})")
    result = psql("-d", "postgres", "-c",
                  f'CREATE DATABASE "{name}" OWNER "{user}"')
    if result.returncode != 0:
        raise TxError("rollback", f"CREATE DATABASE impossible (code {result.returncode})")
    # replay du dump entier, code de retour vérifié
    # ``-i`` OBLIGATOIRE : sans lui, ``docker exec`` ne transmet pas l'entrée
    # standard, ``psql`` ne lit rien et rend 0 — un replay à vide SILENCIEUX
    # après DROP/CREATE (recette VM du 08/12 : base vide, « rolled_back »).
    result = tx.run(["docker", "exec", "-i", container, "psql", "-U", user,
                     "-d", name, "-v", "ON_ERROR_STOP=1"],
                    log_path=log, stdin_path=dump,
                    timeout=tx.budgets.dump, secrets=secrets)
    if result.returncode != 0 or result.timed_out:
        raise TxError("rollback",
                      f"le replay du dump a échoué (code {result.returncode}) — "
                      "la base n'est pas en état")
    # .env restauré depuis la copie du point de restauration (atomique,
    # revue C : jamais un .env vivant vidé par une copie en échec)
    env_live = tx.app_dir / ".env"
    _copy_atomic(env_bak, env_live)
    os.chmod(env_live, 0o600)
    # dépôt vivant remis à son état d'origine — retour arrière seul
    git_info = dict(manifest.get("git") or {})
    branch = git_info.get("branch")
    sha = git_info.get("sha")
    if sha:
        if branch:
            result = tx.run(["git", "checkout", str(branch)], cwd=tx.app_dir,
                            log_path=log, env=_git_env(),
                            timeout=_GIT_SWITCH_TIMEOUT, secrets=secrets)
            if result.returncode != 0:
                raise TxError("rollback", f"checkout de {branch} impossible "
                              f"(code {result.returncode})")
            result = tx.run(["git", "reset", "--hard", str(sha)], cwd=tx.app_dir,
                            log_path=log, env=_git_env(),
                            timeout=_GIT_SWITCH_TIMEOUT, secrets=secrets)
        else:
            result = tx.run(["git", "checkout", "--detach", str(sha)],
                            cwd=tx.app_dir, log_path=log, env=_git_env(),
                            timeout=_GIT_SWITCH_TIMEOUT, secrets=secrets)
        if result.returncode != 0:
            raise TxError("rollback", "l'app vivante n'a pas pu revenir à son "
                          f"SHA d'origine (code {result.returncode})")
    # images précédentes re-marquées puis projet remonté (compose d'origine,
    # même sélection https que la bascule)
    _retag_previous_images(tx, project, manifest.get("images") or [],
                           log=log, secrets=secrets)
    result = tx.run(["docker", "compose", "-p", project,
                     *_app_https_up_args(
                         tx.app_dir,
                         engine_env.parse_env(_read_or_empty(env_live))),
                     "up", "-d"],
                    cwd=tx.app_dir, log_path=log, timeout=tx.budgets.up,
                    secrets=secrets)
    if result.returncode != 0:
        raise TxError("rollback", f"docker compose -p {project} up -d a échoué "
                      f"(code {result.returncode})")


def _rollback_failed_app(tx: AppTx, cause: str, detail: str, *,
                         health: tuple[str | None, str] | None = None) -> None:
    """Retour arrière d'app en échec (mécanique — ``detail`` — ou porte de
    santé non repassée — ``health``, cf. :func:`_rollback_failed`) : point
    de restauration conservé, procédure manuelle sous le projet compose de
    l'app — dépôt vivant remis à son SHA d'origine compris (il peut en être
    resté à la cible)."""
    _rollback_failed(
        tx, cause, detail,
        up_command=f"docker compose -p {tx.project} up -d",
        repo_step=", remise du dépôt de l'app à son SHA d'origine "
                  "(git.branch et git.sha du manifeste)",
        health=health)


# ── Retour manuel d'une mise à jour (livraison 4, spéc §13) ──────────────────
#
# Le Hub (miroir) soumet ``kind=rollback`` avec ``request.restore_of`` : le
# job d'origine de la mise à jour à défaire, dont le point de restauration
# est conservé. Le point d'origine n'est JAMAIS déplacé : il est COPIÉ sous
# le ``job_dir`` du nouveau job — les primitives de restauration lisent
# ``tx.job_dir/"restore"`` (:func:`_read_manifest`, dump, ``env.bak``) — puis
# le flux de restauration EXISTANT est rejoué depuis cette copie (aucune
# nouvelle primitive : :func:`rollback` pour le Hub, :func:`rollback_app`
# pour une app). Un retour manuel réussi ne consomme que la copie
# (:func:`_discard_restore_point` ne touche que ``tx.job_dir``) : le point
# d'origine reste « le précédent », purgé par la prochaine mise à jour
# réussie du sujet (rétention = 1, ruling mainteneur du 09/12) — la purge,
# appelée seulement par ``succeed``/``succeed_app``, est INCHANGÉE.


def rollback_tx(*, parc_root: Path, state_root: Path, job: dict, run,
                probe, host_check, budgets, dry_run: bool) -> BaseTx:
    """Transaction d'un retour manuel (entrée ``"rollback"`` du dispatch) :
    :class:`HubTx` ou :class:`AppTx` selon le kind du job d'origine
    (``request.restore_of``) — le kind du job lui-même ne dit que
    « rollback », c'est l'ORIGINE qui porte la mécanique à rejouer.
    Origine illisible → :class:`AppTx` : rien n'est lancé, le pilote conclut
    ``rollback_failed`` avant toute commande."""
    origin_id = str((job.get("request") or {}).get("restore_of") or "")
    origin_kind = ""
    if origin_id:
        try:
            origin_kind = str(engine_journal.read_job(
                engine_journal.journal_root(state_root), origin_id
            ).get("kind") or "")
        except engine_journal.JobNotFoundError:
            origin_kind = ""
    cls = HubTx if origin_kind == "hub" else AppTx
    return cls(parc_root=parc_root, state_root=state_root, job=job, run=run,
               probe=probe, host_check=host_check, budgets=budgets,
               dry_run=dry_run)


def _copy_restore_point(tx: BaseTx, origin_id: str) -> None:
    """Copie le point de restauration du job d'origine sous le ``job_dir`` de
    CE job — ``TxError("rollback")`` s'il n'a plus de point conservé (le
    disque a pu bouger entre la garde de soumission et l'exécution : une
    mise à jour réussie du même sujet purge les points antérieurs). Une
    reprise repart propre : la copie partielle d'un essai précédent est
    remplacée — jamais un mélange de deux points."""
    origin = engine_journal.job_dir(tx.journal_root, origin_id) / "restore"
    if not (origin / "manifest.json").is_file():
        raise TxError("rollback",
                      f"le job d'origine {origin_id} n'a plus de point de "
                      "restauration conservé")
    target = tx.job_dir / "restore"
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(origin, target)


def run_manual_rollback(tx: BaseTx, origin_job: dict) -> int:
    """Retour manuel d'une mise à jour (``kind=rollback``, livraison 4) :
    copie le ``restore/`` du job d'origine sous CE job puis rejoue le flux
    de restauration de son kind — :func:`rollback` pour le Hub,
    :func:`rollback_app` pour une app. Le verdict dit le VOYAGE du retour :
    ``from_version`` = la version d'où il part (le ``to_version`` d'origine),
    ``to_version`` = la version d'origine retrouvée ; le détail nomme la mise
    à jour défaite. La porte de santé est rejouée avec la version d'origine
    attendue (lue dans la copie du manifeste, par le flux existant). Retourne
    3 si ``rolled_back``, 1 sinon — ``rollback_failed`` : copie impossible,
    mécanique en échec ou porte de santé non repassée ; la copie reste alors
    consultable, le point d'origine aussi."""
    origin_id = str(origin_job.get("id") or "")
    cause = f"retour manuel depuis la mise à jour {origin_id}"
    replay_hub = str(origin_job.get("kind") or "") == "hub"
    try:
        _copy_restore_point(tx, origin_id)
    except TxError as error:
        (_rollback_failed if replay_hub else _rollback_failed_app)(
            tx, cause, error.detail or error.reason)
        return 1
    versions = dict((_read_manifest(tx) or {}).get("versions") or {})
    replay = rollback if replay_hub else rollback_app
    replay(tx, cause=cause,
           verdict_from=versions.get("to"),   # d'où PART ce retour
           verdict_to=versions.get("from"))   # la version d'origine retrouvée
    return 3 if str(tx.job.get("state")) == "rolled_back" else 1


def execute_manual_rollback(tx: BaseTx) -> int:
    """Pilote un job ``kind=rollback`` (dispatch du moteur) : retrouve le job
    d'origine (``request.restore_of``) puis :func:`run_manual_rollback`. Une
    requête d'app sans identité complète — l'identité de l'origine n'a pas pu
    être reprise — ne lance RIEN (même le projet compose de l'app serait
    inconnu). Origine introuvable à l'exécution (elle était gardée à la
    soumission, le disque a pu bouger) → ``rollback_failed`` explicite,
    jamais une trace Python."""
    request = dict(tx.job.get("request") or {})
    origin_id = str(request.get("restore_of") or "")
    cause = f"retour manuel depuis la mise à jour {origin_id or 'inconnue'}"
    if isinstance(tx, AppTx):
        problem = app_request_problem(request)
        if problem is not None:
            _rollback_failed(tx, cause, problem.detail or problem.reason)
            return 1
    origin = None
    if origin_id:
        try:
            origin = engine_journal.read_job(tx.journal_root, origin_id)
        except engine_journal.JobNotFoundError:
            origin = None
    if origin is None:
        _rollback_failed(
            tx, cause,
            f"le job d'origine {origin_id!r} est introuvable : son point de "
            "restauration n'est plus disponible")
        return 1
    return run_manual_rollback(tx, origin)


# ── Installation d'une app (livraison 2, tâche 9, spéc §12) ──────────────────
#
# En mode installation l'app n'existe pas encore en vivant. L'identité est
# CONSTRUITE par la CLI à la soumission (dossier = slug, projet compose,
# source) : le moteur ne la résout pas et ne la recoupe pas avec un disque
# vide — ``validate_identity`` ne s'applique pas —, il en contrôle la forme
# et refuse au moindre doute. Le work space abrite un CLONE RÉEL de la
# source (pas un worktree : aucun dépôt vivant d'où le détacher) et la
# bascule le déplace vers ``APPS/<dossier>/``. Il n'y a pas d'état
# antérieur : jamais de point de restauration, jamais de retour arrière —
# un échec après la borne DÉFAIT l'installation.

INSTALL_MODE = "install"
INSTALL_REMEDY = "corrigez puis relancez hubctl app install"
# Ce qui fait une app installable par le moteur (les mêmes fichiers que les
# pré-checks d'une app gérée, hors dépôt : le clone l'est toujours).
_INSTALL_REQUIRED_FILES = (_APP_COMPOSE, ".env.example", "Makefile", "VERSION")
# Version de l'app dans son ``.env`` : argument de build du compose, cuit
# dans l'image (le socle y écrit /app/VERSION — c'est le numéro que la porte
# de santé attend). ``make sync-env`` l'alignait sur le fichier VERSION à
# chaque build ; le moteur ne passe pas par make : il écrit l'alignement.
_APP_VERSION_KEY = "APP_VERSION"


def is_install_request(request: dict) -> bool:
    """Vrai pour une requête de job d'installation (``mode == "install"``) :
    l'app n'existe pas encore en vivant, le ``.env`` naît dans le work
    space."""
    return str((request or {}).get("mode") or "") == INSTALL_MODE


def is_install(tx: AppTx) -> bool:
    """Vrai pour un job d'installation (voir :func:`is_install_request`)."""
    return is_install_request(tx.job.get("request") or {})


def _simple_name(value: str) -> bool:
    """Vrai pour un simple nom de dossier — jamais un chemin : l'installation
    ne sort jamais de ``APPS/``."""
    return bool(value) and value not in (".", "..") and Path(value).name == value


def app_request_problem(request: dict) -> TxError | None:
    """Contrôle de FORME de l'identité d'une requête de job ``app`` —
    installation comme mise à jour — avant toute transaction : les trois clés
    indispensables (``engine_identity.REQUIRED_REQUEST_KEYS`` : dossier, slug,
    projet compose) non vides, dossier et slug de simples noms de ``APPS/``
    (jamais un chemin). Retourne ``None`` si la requête est complète, sinon
    la ``TxError("identity")`` à lever — le moteur ne devine jamais, et ne
    meurt jamais en ``KeyError`` sur une requête incomplète."""
    identity = (request or {}).get("identity")
    data = identity if isinstance(identity, dict) else {}
    values = {key: str(data.get(key) or "").strip()
              for key in engine_identity.REQUIRED_REQUEST_KEYS}
    missing = [key for key, value in values.items() if not value]
    if missing:
        return TxError(
            "identity",
            "identité de la requête incomplète (request.identity) : "
            + ", ".join(f"« {key} » absent ou vide" for key in missing),
            remedy="soumettez le job depuis la CLI de ce parc (hubctl app "
                   "install <url> ou hubctl update app <slug>) : elle "
                   "construit l'identité")
    for key in ("folder", "app_slug"):
        if not _simple_name(values[key]):
            return TxError(
                "identity",
                f"« {values[key]} » n'est pas un dossier de "
                f"{engine_identity.APPS_DIRNAME}/",
                remedy="soumettez le job depuis la CLI de ce parc : elle "
                       "nomme le dossier réel de l'app sous "
                       f"{engine_identity.APPS_DIRNAME}/")
    return None


def _install_worktree_items(tx: AppTx) -> list[tuple[Path, str, Path]]:
    """Worktrees d'un job d'installation : le socle SEUL du work space — le
    clone de l'app y est un vrai dépôt, pas un worktree (règle 7) ; ``[]``
    sans espace de travail."""
    if not tx.work_dir.exists():
        return []
    return [(tx.socle_dir, "", tx.work_dir / _SOCLE_DIRNAME)]


def _job_worktree_items(tx: AppTx) -> list[tuple[Path, str, Path]]:
    """Worktrees du job à libérer en fin de job : l'app et le socle pour une
    mise à jour ; le socle seul pour une installation, dont le clone est
    déplacé (réussite) ou supprimé avec le work space (échec)."""
    if is_install(tx):
        return _install_worktree_items(tx)
    return _app_worktree_items(tx)


def _release_install_workspace(tx: AppTx,
                               items: list[tuple[Path, str, Path]] | None = None
                               ) -> None:
    """Libère le work space d'une installation (fin de job, échec, reprise) :
    les worktrees réellement posés — ``items``, que la préparation connaît ;
    par défaut celui du socle du work space — retirés du checkout vivant par
    l'exécuteur rédigeant le PAT, puis le dossier supprimé, clone réel de
    l'app compris (règle 7). Rien n'est lancé contre le parc tant que le socle
    du work space n'a pas été posé."""
    if items is None:
        items = _install_worktree_items(tx)
    engine_git.release_worktrees(
        _with_secrets(tx.run, _pat_secrets(tx)), items,
        log_path=tx.log("workspace"))
    shutil.rmtree(tx.work_dir, ignore_errors=True)


def _existing_app_dir_error(tx: AppTx) -> TxError:
    """Le refus d'une installation dont le dossier existe déjà (en vivant ou
    apparu entre la préparation et la bascule) : rien n'est jamais écrasé."""
    folder = tx.app_dir.name
    return TxError(
        "identity",
        f"le dossier {engine_identity.APPS_DIRNAME}/{folder} existe déjà : "
        "l'app est installée sur ce parc, ou il y reste une installation "
        "précédente",
        remedy=f"pour la mettre à jour : hubctl update app "
               f"{tx.identity.get('app_slug')} ; pour la réinstaller, "
               f"retirez vous-même {engine_identity.APPS_DIRNAME}/{folder} "
               "après en avoir sauvegardé ce qui doit l'être, puis relancez "
               "hubctl app install")


def _parc_socle_version(tx: AppTx) -> str | None:
    """Version du socle CONSTRUIT DU PARC (``VERSION`` du checkout vivant
    ``HUBsocle``) ; ``None`` si le parc n'en a pas de lisible."""
    try:
        version = socle.socle_version(tx.socle_dir)
    except OSError:
        return None
    return (version or "").strip() or None


def _install_pin(tx: AppTx, work_app: Path) -> str | None:
    """Pin de socle d'une installation : la version du socle construit du
    parc — l'alignement que ``make sync-env`` appliquait
    (``sync_socle_version.py`` : « aligne APP_SOCLE_VERSION sur le socle
    construit localement »). La valeur de l'``.env.example`` cloné n'est
    qu'un REPLI, quand le parc n'a pas de socle lisible : c'est un gabarit,
    souvent périmé — le suivre installerait l'app sur un socle que le parc
    n'a pas construit. ``None`` sans aucun des deux (la tête du socle vivant
    sera prise)."""
    example = engine_env.parse_env(
        _read_or_empty(work_app / ".env.example")).get(_SOCLE_PIN_KEY, "").strip()
    return _parc_socle_version(tx) or example or None


def _render_install_env(tx: AppTx, work_app: Path, *, to_version: str | None,
                        pin: str | None) -> dict:
    """Le ``.env`` d'une installation, calculé UNE fois et écrit 0600 dans le
    clone du work space : :func:`engine_env.render_app_env` sur l'exemple
    cloné, les valeurs de la requête et le compose ; puis les alignements que
    ``make sync-env`` aurait écrits et que la bascule ne rejouera jamais —
    ``APP_VERSION`` = ``VERSION`` de la source (la version cuite au build,
    celle que la porte de santé attend), le pin de socle — celui du parc
    construit, :func:`_install_pin` — dès que l'app déclare la clé, et le
    slug de l'identité (le défaut de l'exemple est un gabarit). Retourne
    ``{"added", "removed", "missing_required"}`` pour le plan : toutes les
    clés naissent avec l'installation, aucune n'est retirée."""
    values = dict((tx.job.get("request") or {}).get("values") or {})
    compose_texts = _compose_texts(work_app)
    required = engine_env.required_vars(*compose_texts)
    text = engine_env.render_app_env(
        _read_or_empty(work_app / ".env.example"), values,
        _read_or_empty(work_app / _APP_COMPOSE))
    final = engine_env.parse_env(text)
    align = {}
    if to_version:
        align[_APP_VERSION_KEY] = to_version
    if pin and (_SOCLE_PIN_KEY in final or _SOCLE_PIN_KEY in required):
        # le pin fait loi sur la valeur de l'exemple (un gabarit, souvent
        # périmé) dès que l'app déclare la clé — par l'exemple ou parce que
        # son compose l'exige ; jamais de clé inventée sinon.
        align[_SOCLE_PIN_KEY] = pin
    slug = str(tx.identity.get("app_slug") or "").strip()
    if slug:
        # le slug de l'identité fait loi : dossier, projet compose et déclaration
        # sont le même — le défaut de l'exemple (``mon-app``) est un gabarit,
        # comme le CLI l'écrasait. Une valeur de requête divergente a été
        # refusée dès l'étape identité.
        align[engine_identity.APP_SLUG_KEY] = slug
    text = engine_env.apply_values(text, align)
    final = engine_env.parse_env(text)
    env_path = work_app / ".env"
    env_path.write_text(text, encoding="utf-8")
    os.chmod(env_path, 0o600)
    return {"added": list(final), "removed": [],
            "missing_required": sorted(
                key for key in required if not final.get(key, "").strip())}


def prepare_app_install(tx: AppTx) -> dict | None:
    """Prépare l'installation d'une app et retourne le plan (``None`` en cas
    d'échec). Même contrat que :func:`prepare_app` : rien de vivant n'est
    touché et le plan est figé sur disque. États de sortie :
    ``awaiting_approval``, ``blocked_host_step``, ``succeeded``
    (``dry_run``) ou ``failed`` (verdict ``identity``/``disk``/``source``/
    ``socle``/``build``/``image_missing``).

    Ordre : identité (forme de la requête, dossier ``APPS/<dossier>`` absent)
    → garde disque → fetch (CLONE réel de l'URL de l'identité, branche
    ``main``, sous ``work/<job>/APPS/<dossier>/`` ; structure du gabarit
    validée) → socle (pin de l'exemple, sinon du parc ; checkout du work
    space à la version du pin) → ``.env`` généré → build (images du socle
    garanties d'abord) → images → étapes hôte → plan ``mode="install"``,
    ``from_version`` vide, aucune image en service.
    """
    to_version: str | None = None
    worktree_items: list[tuple[Path, str, Path]] = []
    _save(tx, "preparing", step="identity")
    try:
        request = dict(tx.job.get("request") or {})
        problem = app_request_problem(request)
        if problem is not None:
            raise problem
        slug = str(tx.identity.get("app_slug") or "").strip()
        asked_slug = str((request.get("values") or {}).get(
            engine_identity.APP_SLUG_KEY) or "").strip()
        if asked_slug and asked_slug != slug:
            # décision de l'appelant et identité divergent : le moteur ne
            # choisit pas — jamais une app installée sous deux slugs
            raise TxError(
                "identity",
                f"la requête demande le slug « {slug} » (identité) mais sa "
                f"valeur APP_SLUG en déclare un autre (« {asked_slug} »)",
                remedy="resoumettez l'installation depuis la CLI de ce parc "
                       "(hubctl app install <url>) : slug du dossier, du "
                       "projet compose et du .env sont le même")
        if tx.app_dir.exists() or tx.app_dir.is_symlink():
            raise _existing_app_dir_error(tx)
        _disk_guard()

        _save(tx, "preparing", step="fetch")
        source_url = _app_source_url(tx, installing=True)
        # le PAT du fichier hôte unique (``update_source.pat``), partagé par
        # le méta et les apps ; son URL (``update_source.json``) est celle du
        # MÉTA : jamais lue ici.
        pat = engine_git.load_source_config(tx.state_root).pat
        secrets = (pat,) if pat else ()
        # à partir d'ici TOUTE commande du job rédige le PAT (règle 6)
        run = _with_secrets(tx.run, secrets)
        if tx.work_dir.exists():
            # reprise d'une préparation interrompue : le clone repart de zéro
            _release_install_workspace(tx)
        work_app = _work_app_dir(tx)
        try:
            target_sha = engine_git.clone_repo(
                run, source_url, work_app, pat=pat, branch=APP_BRANCH,
                log_path=tx.log("fetch"), timeout=tx.budgets.fetch)
        except engine_git.SourceError as error:
            raise TxError("source", f"source de l'app : {error}") from error
        absent = [name for name in _INSTALL_REQUIRED_FILES
                  if not (work_app / name).is_file()]
        if absent:
            raise TxError(
                "identity",
                "fichiers requis absents de la source " + source_url
                + f" (branche {APP_BRANCH}) : " + ", ".join(absent),
                remedy="dépôt non conforme au gabarit d'app : il doit porter "
                       "docker-compose.yml, .env.example, Makefile et VERSION "
                       "sur sa branche main (gabarit HUBapp_TEMPLATE_base) — "
                       "corrigez la source, puis relancez hubctl app install")
        to_version = _read_or_empty(work_app / "VERSION").strip() or None
        pin = _install_pin(tx, work_app)

        _save(tx, "preparing", step="socle")
        if pin and pin == _parc_socle_version(tx):
            # le socle construit du parc EST le checkout vivant : sa tête, sans
            # fetch réseau (ruling T15 — l'alignement de ``make sync-env``)
            socle_sha = _app_socle_sha(tx, run, None, pat)
        else:
            socle_sha = _app_socle_sha(tx, run, pin, pat)
        work_socle = tx.work_dir / _SOCLE_DIRNAME
        # posé à partir d'ici : un échec ensuite le retirera du checkout vivant
        worktree_items = [(tx.socle_dir, socle_sha, work_socle)]
        engine_git.materialize(run, worktree_items,
                               log_path=tx.log("workspace"))

        _save(tx, "preparing", step="env")
        env_info = _render_install_env(tx, work_app, to_version=to_version,
                                       pin=pin)

        _save(tx, "preparing", step="build")
        if pin:
            _ensure_socle_images(tx, run, pin, work_socle)   # d'abord les images de base
        _build(tx, work_app, secrets=secrets)

        _save(tx, "preparing", step="images")
        # « la bascule ne build pas » : les tags qu'attendra le ``up -d`` sont
        # vérifiés et figés dans le plan, la bascule les revérifie. Rien
        # n'est encore en service : aucune image à re-marquer.
        build_images = _app_build_images(tx, work_app)
        _verify_images(tx, build_images, secrets=secrets)

        _save(tx, "preparing", step="host_steps")
        found_steps = list(tx.host_check(run, tx.parc_root,
                                         log_path=tx.log("host_steps"),
                                         timeout=tx.budgets.host_check))
        plan = _app_plan(
            tx, mode=INSTALL_MODE, from_version=None, to_version=to_version,
            target_sha=target_sha, source_url=source_url, env=env_info,
            socle={"pin": pin, "resolved": True}, host_steps=found_steps,
            already_up_to_date=False, images_expected={},
            build_images=build_images,
            warnings=non_postgres_data_warnings(_compose_texts(work_app)))
        if found_steps:
            # arrêt avant toute mutation du vivant ; le build a déjà eu lieu
            plan["remedy"] = engine_host.HOST_STEP_REMEDY
            _write_plan(tx, plan)
            _save(tx, "blocked_host_step", plan=plan,
                  versions={"from": None, "to": to_version},
                  verdict=_verdict("host_steps", _host_step_text(found_steps),
                                   from_version=None, to_version=to_version,
                                   remedy=engine_host.HOST_STEP_REMEDY))
            return plan

        _write_plan(tx, plan)
        if tx.dry_run:
            _release_install_workspace(tx)
            _save(tx, "succeeded", plan=plan,
                  versions={"from": None, "to": to_version},
                  verdict=_verdict("dry_run",
                                   "simulation : aucun changement appliqué",
                                   from_version=None, to_version=to_version))
            return plan
        _save(tx, "awaiting_approval", plan=plan,
              versions={"from": None, "to": to_version})
        return plan
    except TxError as error:
        _release_install_workspace(tx, worktree_items)
        _fail(tx, error, to_version=to_version)
        return None
    except engine_git.SourceError as error:
        _release_install_workspace(tx, worktree_items)
        _fail(tx, TxError("source", str(error)), to_version=to_version)
        return None


def _move_install_tree(source: Path, destination: Path,
                       reappeared: Callable[[], TxError]) -> None:
    """Déplace le clone du work space vers son dossier définitif du parc :
    ``os.rename``, atomique sur un même filesystem ; d'un filesystem à
    l'autre (``EXDEV`` : l'état du moteur sous ``~/.config``, le parc ailleurs)
    repli de ``shutil.move`` — copie puis suppression, les modes sont
    conservés, le ``.env`` reste 0600 — après un nouveau contrôle : le dossier
    réapparu entre-temps est refusé (``reappeared``), jamais un clone glissé
    DANS un dossier existant. ``TxError("switch")`` si le déplacement échoue ;
    rien de vivant n'est modifié avant."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(source, destination)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:
            if destination.exists() or destination.is_symlink():
                raise reappeared() from error
            raise TxError(
                "switch",
                f"le clone de l'app n'a pas pu être déplacé vers "
                f"{destination} ({error.strerror})",
                remedy="vérifiez les droits sur le parc, puis relancez "
                       "hubctl app install") from error
    # filesystems distincts : copie puis suppression
    if destination.exists() or destination.is_symlink():
        raise reappeared()
    try:
        shutil.move(str(source), str(destination))
    except OSError as error:
        raise TxError(
            "switch",
            f"le clone de l'app n'a pas pu être copié vers {destination} "
            f"({error.strerror})",
            remedy="vérifiez l'espace disque et les droits sur le parc, puis "
               "relancez hubctl app install") from error


def switch_install(tx: AppTx) -> None:
    """Bascule d'une installation (spéc §7-4) : contrôles AVANT la borne — le
    dossier ``APPS/<dossier>`` doit toujours être absent (une installation
    concurrente, un reste d'installation : ``TxError("identity")``), le clone
    du work space doit être là, la porte de santé du ``.env`` final doit être
    sondable (``API_PORT``), les images que le ``up -d`` attend doit exister
    (« la bascule ne build pas » est une garantie vérifiée) —, puis la borne
    — état ``running``, étape ``switch``, événement ``switch_started`` —,
    déplacement du clone vers ``APPS/<dossier>/`` (le ``.env`` final part avec
    l'arbre, 0600) et ``docker compose -p <projet> up -d`` depuis ce dossier.
    Jamais ``make``, jamais ``sync-env`` : plus rien n'est réécrit."""
    plan = dict(tx.job.get("plan") or {})
    secrets = _pat_secrets(tx)
    work_app = _work_app_dir(tx)
    # Revérifications AVANT la borne : rien de vivant n'est encore modifié —
    # un échec propre ici termine en ``failed`` (nettoyage, rien à défaire).
    if tx.app_dir.exists() or tx.app_dir.is_symlink():
        raise _existing_app_dir_error(tx)
    if not (work_app / _APP_COMPOSE).is_file():
        raise TxError(
            "switch",
            f"le clone de l'espace de travail de l'installation a disparu "
            f"({work_app})",
            remedy="relancez l'installation : sa préparation repart d'un "
                   "clone neuf")
    final_env = engine_env.parse_env(_read_or_empty(work_app / ".env"))
    if not final_env.get("API_PORT", "").strip():
        raise TxError(
            "identity",
            "API_PORT absent du .env final de l'app : sa porte de santé ne "
            "pourrait pas être sondée après la bascule",
            remedy="renseignez API_PORT à l'approbation du job (ou dans les "
                   "valeurs de la requête), puis relancez")
    _verify_images(tx, plan.get("build_images") or [], secrets=secrets)
    # la borne : à partir d'ici, la bascule touche le vivant
    _save(tx, "running", step="switch", switch_started=True)
    engine_journal.append_event(tx.journal_root, str(tx.job["id"]),
                                "switch_started", step="switch")
    _move_install_tree(work_app, tx.app_dir,
                       lambda: _existing_app_dir_error(tx))
    env_live = tx.app_dir / ".env"
    if env_live.exists():
        os.chmod(env_live, 0o600)            # le .env final, tel quel, privé
    result = tx.run(["docker", "compose", "-p", tx.project,
                     *_app_https_up_args(tx.app_dir, final_env), "up", "-d"],
                    cwd=tx.app_dir, log_path=tx.log("up"),
                    timeout=tx.budgets.up, secrets=secrets)
    if result.returncode != 0:
        raise TxError("switch",
                      f"docker compose -p {tx.project} up -d a échoué "
                      f"(code {result.returncode})",
                      remedy="voir logs/up.log dans le dossier du job")


def _install_undo(tx: AppTx, *, cause: str) -> None:
    """Défait une installation dont la bascule a échoué (après la borne, porte
    de santé non passée comprise) ou a été interrompue : il n'y a AUCUN état
    antérieur à restaurer — :func:`rollback_app` ne doit jamais servir ici
    (sans manifeste, elle finirait en ``rollback_failed``).

    Le projet compose de l'app est arrêté — ``docker compose -p <projet>
    down`` SANS ``-v``, jamais de volume retiré — depuis le dossier créé,
    puis ce dossier est supprimé. Un arrêt ou une suppression en échec ne
    masque jamais la cause : il est consigné au détail et au remède. Issue
    unique : ``failed``, raison ``install``, détail = la cause (le constat de
    la porte de santé le cas échéant), remède « corrigez puis relancez hubctl
    app install » — jamais ``rolled_back``. Le work space est purgé."""
    plan = dict(tx.job.get("plan") or {})
    _save(tx, "rolling_back", step="install_undo")
    secrets = _pat_secrets(tx)
    notes: list[str] = []
    captured = False
    if tx.app_dir.exists() or tx.app_dir.is_symlink():
        # d'abord le journal de l'app : ``down`` retire ses conteneurs
        _capture_failed_app_logs(tx, tx.project, secrets=secrets)
        captured = True
        result = tx.run(["docker", "compose", "-p", tx.project, "down"],
                        cwd=tx.app_dir, log_path=tx.log("down"),
                        timeout=tx.budgets.up, secrets=secrets)
        if result.returncode != 0 or result.timed_out:
            notes.append(
                f"l'arrêt du projet compose {tx.project} a échoué (code "
                f"{result.returncode}, voir logs/down.log) : des conteneurs "
                f"de l'installation peuvent tourner encore — arrêtez-les : "
                f"docker compose -p {tx.project} down")
        try:
            if tx.app_dir.is_symlink() or tx.app_dir.is_file():
                tx.app_dir.unlink()
            else:
                shutil.rmtree(tx.app_dir)
        except OSError as error:
            notes.append(
                f"le dossier {tx.app_dir} n'a pas pu être supprimé "
                f"({error.strerror}) : retirez-le avant de relancer "
                "l'installation")
    detail = cause + (" — " + " ; ".join(notes) if notes else "")
    remedy = INSTALL_REMEDY
    if captured:
        remedy += (f" ; journal de l'app en échec : logs/{FAILED_APP_LOG}.log "
                   "dans le dossier du job")
    if notes:
        remedy += " ; d'abord, à la main : " + " ; ".join(notes)
    _save(tx, "failed",
          verdict=_verdict("install", detail, from_version=None,
                           to_version=plan.get("to_version"), remedy=remedy),
          error=detail)
    # même libération que ``succeed_app`` (revue I3) : worktree du socle retiré
    # du checkout vivant et work space supprimé — APRÈS l'état final
    _release_install_workspace(tx)


def _fail_before_switch_install(tx: AppTx, plan: dict, error: TxError) -> None:
    """Échec avant la borne d'une installation : rien de vivant n'a été
    modifié — ``failed`` avec la catégorie de l'erreur, worktree du socle
    retiré et work space (clone compris) purgé."""
    _fail(tx, error, from_version=plan.get("from_version"),
          to_version=plan.get("to_version"))
    _release_install_workspace(tx)


# ── Le post-verdict d'une installation (livraison 3, tâche 1) ──────────────

_FINALIZE_STEP = "install_finalize"
# Grâce laissée à cert_sync — tâche de fond au démarrage de l'api : appel à la
# PKI du Hub puis réécriture de ssl/ — pour que ssl/server.crt paraisse, et
# pas de sonde de sa présence.
_CERT_GRACE_SECONDS = 10.0
_CERT_POLL_SECONDS = 2.0
# ``HTTPS_ENABLED`` faux par ces valeurs expresses : le gabarit, son compose
# (``${HTTPS_ENABLED:-true}``) et render_app_env veulent HTTPS par défaut.
_HTTPS_OFF = ("false", "0", "no", "off")
_SSL_DIR = "ssl"
_SERVER_CERT = "server.crt"


def _https_enabled(value: str | None) -> bool:
    """``HTTPS_ENABLED`` du ``.env`` : vrai sauf mention contraire expresse
    (:data:`_HTTPS_OFF`) — une app qui veut du HTTP le déclare."""
    return str(value or "").strip().lower() not in _HTTPS_OFF


def _note(tx: BaseTx, message: str) -> None:
    """Une ligne de synthèse au journal de l'étape de finalisation — celui
    que l'UI montre pour cette étape (``logs/<étape>.log``) — rédigée du PAT
    comme toute sortie du job (règle 6)."""
    path = tx.log(_FINALIZE_STEP)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as log:
        log.write(engine_proc.redact(message, _pat_secrets(tx)) + "\n")


def _restart_service(tx: AppTx, service: str) -> engine_proc.CmdResult:
    """``docker compose -p <projet> restart <service>`` depuis le dossier de
    l'app, sous le budget ``up``, sa sortie au journal de l'étape."""
    return tx.run(["docker", "compose", "-p", tx.project, "restart", service],
                  cwd=tx.app_dir, log_path=tx.log(_FINALIZE_STEP),
                  timeout=tx.budgets.up, secrets=_pat_secrets(tx))


def _failure(result: engine_proc.CmdResult, budget: float) -> str:
    """Pourquoi une commande a échoué : son code, ou son budget dépassé."""
    if result.timed_out:
        return f"délai de {budget:g} s dépassé"
    return f"code {result.returncode}"


def _interrupted(what: str, error: Exception) -> str:
    """L'avertissement d'une finalisation interrompue par une erreur imprévue
    : le type seul (jamais le message, qui peut transporter une valeur lue
    dans un ``.env``) — et l'installation est là, qui tourne."""
    return (f"{what} a été interrompue par une erreur imprévue "
            f"({type(error).__name__}) — l'app est installée et en service ; "
            "si elle sert en HTTPS, resynchronisez son certificat (docker "
            f"compose restart api frontend) et le coffre "
            f"({install_finalize.COFFRE_REMEDIATION})")


def _await_certificate(cert: Path, sleep: Callable[[float], object]) -> None:
    """Laisse à cert_sync au plus :data:`_CERT_GRACE_SECONDS` pour écrire
    ``cert`` — sonde toutes les :data:`_CERT_POLL_SECONDS`, et revient dès
    qu'il est là : le frontend n'est relancé qu'une fois le certificat
    présent sur disque."""
    waited = 0.0
    while not cert.exists() and waited < _CERT_GRACE_SECONDS:
        sleep(_CERT_POLL_SECONDS)
        waited += _CERT_POLL_SECONDS


def _restart_for_certificate(tx: AppTx, services: list[str]) -> list[str]:
    """(1) et (2) du post-verdict : relance l'``api`` — cert_sync réécrit
    ``ssl/`` avec le certificat émis par la PKI du Hub à son démarrage —,
    attend sa porte de santé, laisse au certificat le temps d'apparaître,
    puis relance le ``frontend`` quand le compose en a un (nginx ne peut pas
    être rechargé depuis l'api : il charge les certificats au sien).
    Retourne les avertissements ; :func:`_install_finalize` garde le filet
    qui fait d'une exception imprévue un avertissement."""
    warnings: list[str] = []
    log = f"logs/{_FINALIZE_STEP}.log dans le dossier du job"
    result = _restart_service(tx, "api")
    if result.returncode != 0 or result.timed_out:
        warnings.append(
            "la relance de l'api pour le certificat de la CA du Hub a échoué "
            f"(docker compose -p {tx.project} restart api, "
            f"{_failure(result, tx.budgets.up)}) — "
            f"voir {log} ; cert_sync réécrira ssl/ au prochain démarrage de l'api")
    health = check_health_app(
        tx, expected=(tx.job.get("plan") or {}).get("to_version"))
    if not health.ok:
        warnings.append(
            "l'api ne répond plus après sa relance pour le certificat de la CA "
            f"du Hub ({health.detail}) — voir {log} et docker compose -p "
            f"{tx.project} logs api")
    _await_certificate(tx.app_dir / _SSL_DIR / _SERVER_CERT, tx.sleep)
    if "frontend" in services:
        result = _restart_service(tx, "frontend")
        if result.returncode != 0 or result.timed_out:
            warnings.append(
                "la relance du frontend a échoué (docker compose -p "
                f"{tx.project} restart frontend, "
                f"{_failure(result, tx.budgets.up)}) — nginx "
                "chargera le certificat présent dans ssl/ à son prochain "
                f"redémarrage ; voir {log}")
    return warnings


def _certificate_warning(tx: AppTx, state: str) -> str:
    """(3) du post-verdict : le certificat en service n'est pas celui de la CA
    du Hub — absent, auto-signé, ou émis par une autre autorité."""
    cert = f"{_SSL_DIR}/{_SERVER_CERT}"
    again = ("cert_sync le renouvellera automatiquement (toutes les 6 h), ou "
             f"docker compose -p {tx.project} restart api frontend")
    if not (tx.app_dir / _SSL_DIR / _SERVER_CERT).exists():
        return (f"{cert} toujours absent {_CERT_GRACE_SECONDS:g} s après la relance "
                "de l'api : la PKI du Hub n'a pas émis de certificat pour cette "
                "app — vérifiez qu'elle est approuvée au registre du Hub et que "
                f"la PKI du Hub est initialisée ; {again}")
    if state == install_finalize.CERT_SELF_SIGNED:
        return (f"le certificat en service ({cert}) est auto-signé, pas celui "
                f"de la CA du Hub — {again}")
    return (f"le certificat en service ({cert}) n'est pas vérifié comme émis par "
            "la CA du Hub (autre émetteur, ou CA du parc illisible dans "
            f"HUB_base/certs/ca/ca.crt) — {again}")


def _install_finalize(tx: AppTx) -> dict:
    """Le post-verdict d'une installation (livraison 3, tâche 1) : ce que la
    CLI faisait APRÈS le verdict et que le Hub ne peut pas faire depuis son
    conteneur — chemin unique, le job. Étape ``install_finalize``, APRÈS la
    porte de santé et AVANT ``succeed_app`` :

    1. ``docker compose -p <projet> restart api`` puis porte de santé de
       l'api (:func:`_restart_for_certificate`) ;
    2. si le compose a un service ``frontend`` : ``restart frontend`` ;
    3. avertissement si ``ssl/server.crt`` est toujours absent 10 s après
       (:func:`_certificate_warning`) — absent, auto-signé ou d'une autre
       autorité que la CA du parc, qui est lue sur disque ;
    4. coffre : :func:`hubctl_cli.install_finalize.finalize` — absent ou
       verrouillé → ``skipped`` ; sauvegardé → ``synced`` ; erreur → ``failed``.

    Une app qui sert en HTTP (``HTTPS_ENABLED=false``) n'a ni relance ni
    contrôle du certificat ; sans service ``api`` (autre gabarit), aucune
    relance. Retour ``{"cert", "coffre", "warnings"}`` : les deux premiers
    vont dans ``job["verdict"]["finalize"]``, les avertissements dans
    ``job["verdict"]["warnings"]``. **Un échec de (1)-(4) n'annule jamais
    l'installation** (l'app tourne) : avertissement au verdict, sortie 0 —
    et la relance du certificat et le coffre sont indépendants : une erreur
    imprévue de l'un n'empêche pas l'autre."""
    _save(tx, "running", step=_FINALIZE_STEP)
    warnings: list[str] = []
    https = _https_enabled(tx.env.get("HTTPS_ENABLED"))
    services = service_names(_read_or_empty(tx.app_dir / _APP_COMPOSE))
    restarted = https and "api" in services
    if https and not restarted:
        warnings.append(
            "aucun service `api` au compose de l'app : ni relance ni contrôle "
            "du certificat de la CA du Hub — si elle sert en HTTPS, "
            "resynchronisez-le à la main (docker compose restart api frontend)")
    elif restarted:
        try:
            warnings += _restart_for_certificate(tx, services)
        except Exception as error:  # filet : la finalisation n'annule jamais
            warnings.append(_interrupted(
                "la relance pour le certificat de la CA du Hub", error))
    outcome = install_finalize.finalize(tx)
    warnings += list(outcome.get("warnings") or [])
    if restarted and outcome["cert"] != install_finalize.CERT_OK:
        warnings.append(_certificate_warning(tx, outcome["cert"]))
    _note(tx, f"finalisation : certificat {outcome['cert']} ; coffre {outcome['coffre']}")
    for warning in warnings:
        _note(tx, f"avertissement : {warning}")
    return {"cert": outcome["cert"], "coffre": outcome["coffre"],
            "warnings": warnings}


def _run_approved_install(tx: AppTx) -> int:
    """La suite d'un job d'installation approuvé : approbation des valeurs →
    bascule (le clone devient l'app vivante, ``up -d``) → porte de santé sur
    la version cible → finalisation (:func:`_install_finalize`) → succès
    (``installed``). Une ``TxError`` avant la borne termine en ``failed``
    (work space purgé, rien de vivant modifié) ; après, l'installation est
    DÉFAITE (:func:`_install_undo`) — retour 1 dans les deux cas. Filet
    (revue C) : toute exception non-``TxError`` APRÈS la borne déclenche aussi
    l'annulation, jamais un ``failed`` muet ; avant la borne, elle remonte (le
    moteur la convertit en ``failed``). La finalisation, elle, n'annule
    jamais : une erreur imprévue y devient un avertissement du verdict."""
    request = dict(tx.job.get("request") or {})
    if not (request.get("approved") or request.get("auto_approve")):
        return 1                       # attend l'approbation : ne se poursuit pas seul
    plan = dict(tx.job.get("plan") or {})
    try:
        approve_app(tx, dict(request.get("values") or {}))
        switch_install(tx)
        health = check_health_app(tx, expected=plan.get("to_version"))
    except TxError as error:
        if _switch_began(tx):
            _install_undo(tx, cause=error.detail or error.reason)
        else:
            _fail_before_switch_install(tx, plan, error)
        return 1
    except Exception as error:  # filet revue C : verdict explicite, jamais un crash muet
        if _switch_began(tx):
            _install_undo(tx, cause=str(error))
            return 1
        raise                       # avant la borne : ``failed`` reste possible
    if not health.ok:
        _install_undo(tx, cause=f"porte de santé non passée : {health.detail}")
        return 1
    try:
        outcome = _install_finalize(tx)
    except Exception as error:  # filet : la finalisation n'annule jamais une installation saine
        outcome = {"cert": install_finalize.CERT_UNKNOWN,
                   "coffre": install_finalize.COFFRE_FAILED,
                   "warnings": [_interrupted("la finalisation de l'installation",
                                             error)]}
    succeed_app(tx, "installed", finalize=outcome)
    return 0

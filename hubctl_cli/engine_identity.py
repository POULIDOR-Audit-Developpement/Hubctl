# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Identité d'une app du parc — résolution côté appelant, scan d'adoption,
validation côté moteur ; lecture seule (tâche 4 du plan « refonte du système
de mise à jour — livraison 2 », spéc §16).

Le nom du dossier d'une app diverge souvent du slug du registre (le ``.env``
déclare ``APP_SLUG``, le dossier porte un autre nom) et le projet compose
n'est déductible ni de l'un ni de l'autre : c'est celui sous lequel les
conteneurs vivants ont été lancés. L'identité d'une app est donc **résolue
par l'appelant** (la CLI, à la soumission d'un job) et voyage dans la
requête ; le moteur ne fait que la valider (:func:`validate_identity`) — il
ne devine jamais.

Aucun import différé dans les modules du moteur (spéc §7). Aucune écriture :
la résolution et le scan lisent le disque et interrogent Docker et git par
l'exécuteur injecté ``run`` (contrat ``engine_proc.run``), sans jamais
cloner, écrire un ``.env`` ni modifier un dépôt.
"""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from hubctl_cli import engine_env, engine_git

APPS_DIRNAME = "APPS"
COMPOSE_FILE = "docker-compose.yml"
MAKEFILE = "Makefile"
VERSION_FILE = "VERSION"
WORKSHOP_MARKER = ".workshop.env"
APP_SLUG_KEY = "APP_SLUG"

# Raisons d'une entrée de scan que le moteur ne peut pas gérer
# (``AppScanEntry.reason``) ; une identité non résoluble y porte la ``reason``
# de son :class:`IdentityError`.
REASON_NON_APP = "non-app"
REASON_NO_GIT = "no-git"
REASON_NO_VERSION = "no-version"
REASON_NO_MAKEFILE = "no-makefile"
REASON_NO_APP_SLUG = "no-app-slug"
REASON_DUPLICATE_SLUG = "duplicate-slug"

# Ce qui fait une app gérée, dans l'ordre de contrôle : un dépôt, une
# version publiée, un point d'entrée de build.
_MANAGED_FILES = ((REASON_NO_GIT, ".git"), (REASON_NO_VERSION, VERSION_FILE),
                  (REASON_NO_MAKEFILE, MAKEFILE))

# Labels posés par Docker Compose sur ses conteneurs.
_LABEL_PROJECT = "com.docker.compose.project"
_LABEL_WORKING_DIR = "com.docker.compose.project.working_dir"
_PS_TIMEOUT = 60.0
_GIT_TIMEOUT = 60.0

NOT_FOUND_REMEDY = "vérifiez APP_SLUG ou lancez hubctl update apps-scan"


class IdentityError(Exception):
    """Identité d'app non résoluble ou incohérente : ``reason`` ∈
    {invalid_slug, not_found, slug_mismatch, duplicate-slug, mismatch},
    ``detail`` lisible et ``remedy`` éventuel."""

    def __init__(self, reason: str, detail: str = "",
                 remedy: str | None = None) -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail
        self.remedy = remedy


@dataclass(frozen=True)
class AppIdentity:
    """Identité résolue d'une app : ``slug`` demandé, ``folder`` réel sous
    ``APPS/``, ``path`` de ce dossier, ``compose_project`` sous lequel ses
    conteneurs vivants tournent, ``remote_url`` normalisée en HTTPS (``None``
    sans remote), ``branch`` suivie (``None`` en HEAD détaché) et
    ``app_slug_env`` la valeur ``APP_SLUG`` du ``.env`` vivant (vide si le
    fichier ou la clé manque)."""

    slug: str
    folder: str
    path: Path
    compose_project: str
    remote_url: str | None
    branch: str | None
    app_slug_env: str


@dataclass(frozen=True)
class AppScanEntry:
    """Un dossier de ``APPS/`` classé par :func:`scan_apps`.

    ``managed`` vaut vrai quand l'identité de l'app est résolue
    (``identity``) et que le moteur peut la mettre à jour ; sinon ``reason``
    dit pourquoi (les constantes ``REASON_*``, ou la raison d'une
    :class:`IdentityError`). ``slug`` est la valeur ``APP_SLUG`` du ``.env``
    (``None`` sans), ``workshop`` signale un atelier actif (marqueur
    ``.workshop.env``), ``dirty_tracked`` les fichiers suivis modifiés —
    les non suivis (``??``) sont ignorés."""

    folder: str
    slug: str | None
    identity: AppIdentity | None
    managed: bool = False
    workshop: bool = False
    dirty_tracked: list[str] = field(default_factory=list)
    reason: str | None = None


# ── Lectures du disque ───────────────────────────────────────────────────────


def _log(log_path: Path | None) -> Path:
    """Journal des commandes : celui demandé, sinon aucun — les sorties vont
    à ``os.devnull`` : sans journal demandé, rien n'est écrit, nulle part."""
    return Path(os.devnull) if log_path is None else Path(log_path)


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environnement d'une commande git du moteur (jamais interactif)."""
    env = {**os.environ, **engine_git.GIT_ENV}
    if extra:
        env.update(extra)
    return env


def _read_or_empty(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _app_slug(app_dir: Path) -> str:
    """Valeur ``APP_SLUG`` du ``.env`` vivant, ``""`` si le fichier ou la clé
    manque."""
    return engine_env.parse_env(_read_or_empty(app_dir / ".env")).get(APP_SLUG_KEY, "")


def _git_read(run, *args: str, cwd: Path, log_path: Path,
              env: dict[str, str] | None = None) -> str | None:
    """Sortie brute d'une commande git de lecture ; ``None`` si elle échoue
    — une absence n'est jamais une erreur fatale pour l'identité."""
    result = run(["git", *args], cwd=cwd, log_path=log_path,
                 env=env or _git_env(), capture=True, timeout=_GIT_TIMEOUT)
    if result.returncode != 0:
        return None
    return result.stdout


def _same_dir(left: Path, right: Path) -> bool:
    """Vrai si deux chemins désignent le même dossier — liens symboliques
    compris, le label ``working_dir`` étant le chemin canonique vu par
    Docker ; repli sur la forme normalisée si la résolution échoue."""
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return os.path.normpath(left) == os.path.normpath(right)


def _is_simple_name(value: str) -> bool:
    """Vrai pour un simple nom de dossier — jamais un chemin."""
    return bool(value) and value not in (".", "..") and Path(value).name == value


def _check_slug(slug: str) -> None:
    """Un slug est un simple nom de dossier de ``APPS/`` — jamais un chemin
    : l'identité ne sort jamais de ``APPS/`` (``invalid_slug``)."""
    if not _is_simple_name(slug):
        raise IdentityError(
            "invalid_slug", f"« {slug} » n'est pas un slug d'app",
            remedy="corrigez la valeur APP_SLUG du .env, ou indiquez le slug "
                   "tel qu'il est déclaré dans APPS/<dossier>/.env")


# ── Projet compose ───────────────────────────────────────────────────────────


def _parse_labels(text: object) -> dict[str, str]:
    """``cle=valeur,cle=valeur`` → ``{cle: valeur}``. Un segment sans ``=``
    continue la valeur du label précédent : un dossier de lancement peut
    contenir une virgule."""
    labels: dict[str, str] = {}
    key: str | None = None
    for token in str(text or "").split(","):
        if not token:
            continue
        name, separator, value = token.partition("=")
        if separator and name:
            key = name
            labels[key] = value
        elif key is not None:
            labels[key] += "," + token
    return labels


def _ps_records(stdout: str) -> list[dict]:
    """Objets JSON de la sortie de ``docker ps --format '{{json .}}'`` — un
    par ligne ; les lignes illisibles sont ignorées."""
    records: list[dict] = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        items = data if isinstance(data, list) else [data]
        records.extend(item for item in items if isinstance(item, dict))
    return records


def _live_projects(run, log_path: Path) -> list[tuple[Path, str]]:
    """``[(dossier de lancement, projet compose)]`` des conteneurs vivants
    lancés par Docker Compose ; ``[]`` si Docker est injoignable ou sa
    sortie illisible — jamais d'exception."""
    result = run(["docker", "ps", "--format", "{{json .}}"],
                 log_path=log_path, capture=True, timeout=_PS_TIMEOUT)
    if result.returncode != 0 or result.timed_out:
        return []
    projects: list[tuple[Path, str]] = []
    for record in _ps_records(result.stdout):
        labels = _parse_labels(record.get("Labels"))
        working_dir = labels.get(_LABEL_WORKING_DIR)
        project = labels.get(_LABEL_PROJECT)
        if working_dir and project:
            projects.append((Path(working_dir), project))
    return projects


def _live_compose_project(app_dir: Path,
                          live: list[tuple[Path, str]]) -> str | None:
    """Projet compose du conteneur vivant lancé depuis ``app_dir`` — le VRAI
    projet, jamais un nom déduit du slug ; ``None`` si aucun ne tourne."""
    for working_dir, project in live:
        if _same_dir(working_dir, app_dir):
            return project
    return None


def _compose_scalar(text: str) -> str | None:
    """Valeur scalaire d'une ligne de compose : commentaire retiré,
    guillemets englobants retirés ; ``None`` si vide."""
    value = text.split(" #", 1)[0].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value or None


def _compose_name(app_dir: Path) -> str | None:
    """Champ ``name:`` à la racine du ``docker-compose.yml`` (lecture simple,
    sans YAML) ; ``None`` si le fichier ou le champ manque."""
    for raw in _read_or_empty(app_dir / COMPOSE_FILE).splitlines():
        stripped = raw.strip()
        if raw == raw.lstrip(" ") and stripped.startswith("name:"):
            return _compose_scalar(stripped[len("name:"):])
    return None


# ── Résolution ───────────────────────────────────────────────────────────────


def _resolve_folder(apps_dir: Path, slug: str) -> str:
    """Nom du dossier réel de l'app ``slug`` sous ``apps_dir`` : ``<slug>``
    si son ``.env`` déclare le slug, sinon le dossier qui le déclare, sinon le
    dossier ``<slug>`` lui-même. Un dossier ``<slug>`` dont le ``.env``
    déclare un AUTRE slug n'est jamais pris pour l'app
    (``slug_mismatch``) ; aucun dossier → ``not_found``.

    PLUSIEURS dossiers déclarant le même slug — celui du slug compris — →
    ``duplicate-slug`` : aucun n'est choisi. Le moteur ne devine jamais
    (spéc §16) ; le scan d'adoption expose la même anomalie."""
    _check_slug(slug)
    direct = apps_dir / slug
    matches = _declaring_folders(apps_dir, slug)
    if len(matches) > 1:
        raise IdentityError(
            REASON_DUPLICATE_SLUG,
            f"{len(matches)} dossiers de {apps_dir.name}/ déclarent "
            f"APP_SLUG={slug} : {', '.join(matches)}",
            remedy="deux apps ne peuvent pas partager un slug — corrigez "
                   "APP_SLUG de l'un des dossiers (hubctl update apps-scan "
                   "liste les apps concernées)")
    if matches:
        return matches[0]
    if direct.is_dir():
        declared = _app_slug(direct)
        if declared and declared != slug:
            raise IdentityError(
                "slug_mismatch",
                f"le .env de APPS/{slug} déclare APP_SLUG={declared}",
                remedy="vérifiez le slug demandé : c'est la valeur APP_SLUG "
                       f"du .env qui désigne l'app du dossier APPS/{slug}")
        return slug
    raise IdentityError(
        "not_found",
        f"aucun dossier de {apps_dir.name}/ ne déclare APP_SLUG={slug}",
        remedy=NOT_FOUND_REMEDY)


def _declaring_folders(apps_dir: Path, slug: str) -> list[str]:
    """Noms triés des dossiers de ``apps_dir`` dont le ``.env`` déclare
    ``APP_SLUG=<slug>`` ; ``[]`` si ``apps_dir`` n'existe pas."""
    if not apps_dir.is_dir():
        return []
    return [child.name for child in sorted(apps_dir.iterdir())
            if child.is_dir() and _app_slug(child) == slug]


def _build_identity(run, parc_root: Path, slug: str, folder: str,
                    live: list[tuple[Path, str]], log_path: Path) -> AppIdentity:
    """Identité de l'app ``slug`` installée dans ``APPS/<folder>`` : projet
    compose (conteneur vivant, sinon ``name:`` du compose, sinon le dossier
    en minuscules), remote normalisé, branche suivie."""
    app_dir = Path(parc_root) / APPS_DIRNAME / folder
    remote = _git_read(run, "remote", "get-url", "origin",
                       cwd=app_dir, log_path=log_path)
    remote = remote.strip() if remote else ""
    return AppIdentity(
        slug=slug,
        folder=folder,
        path=app_dir,
        compose_project=(_live_compose_project(app_dir, live)
                         or _compose_name(app_dir) or folder.lower()),
        remote_url=engine_git.normalize_git_url(remote) if remote else None,
        branch=engine_git.current_branch(run, app_dir, log_path=log_path),
        app_slug_env=_app_slug(app_dir),
    )


def resolve_app_identity(run, parc_root: Path, slug: str, *,
                         log_path: Path | None = None) -> AppIdentity:
    """Résout l'identité de l'app ``slug`` d'un parc, depuis le disque et
    Docker — en lecture seule.

    Ordre : ``APPS/<slug>`` accepté si son ``.env`` déclare ``APP_SLUG=
    <slug>`` ; sinon scan des dossiers de ``APPS/`` lisant chaque ``.env``
    (le dossier qui déclare le slug) ; sinon repli sur ``APPS/<slug>``.
    Un dossier ``<slug>`` dont le ``.env`` déclare un autre slug →
    ``IdentityError("slug_mismatch")`` ; plusieurs dossiers déclarant le
    même slug → ``IdentityError("duplicate-slug")`` ; aucun dossier →
    ``IdentityError("not_found")``, remède « vérifiez APP_SLUG ou lancez
    hubctl update apps-scan ».

    ``compose_project`` : label ``com.docker.compose.project`` du conteneur
    vivant dont le label ``com.docker.compose.project.working_dir`` vaut le
    chemin du dossier ; sinon champ ``name:`` du compose ; sinon
    ``folder.lower()``. ``remote_url`` : ``git remote get-url origin``
    normalisé (``None`` sans remote). ``branch`` : branche suivie, ``None``
    en HEAD détaché. ``log_path`` : journal des commandes — sans lui, rien
    n'est écrit.
    """
    parc_root = Path(parc_root)
    log = _log(log_path)
    folder = _resolve_folder(parc_root / APPS_DIRNAME, slug)
    return _build_identity(run, parc_root, slug, folder,
                           _live_projects(run, log), log)


# ── Scan d'adoption ──────────────────────────────────────────────────────────


def _dirty_tracked(run, repo: Path, log_path: Path) -> list[str]:
    """Fichiers SUIVIS modifiés, ajoutés à l'index, supprimés ou renommés
    (``git status --porcelain``) ; les non suivis (``??``) sont ignorés.
    ``GIT_OPTIONAL_LOCKS=0`` : git ne rafraîchit pas l'index — lecture
    stricte, aucune écriture, même dans ``.git``."""
    out = _git_read(run, "status", "--porcelain", cwd=repo, log_path=log_path,
                    env=_git_env({"GIT_OPTIONAL_LOCKS": "0"}))
    if out is None:
        return []
    return [line[3:].strip() for line in out.splitlines()
            if line and line[:2] != "??"]


def _unmanaged_reason(app_dir: Path, slug: str) -> str | None:
    """Raison pour laquelle le moteur ne peut pas gérer ce dossier d'app
    (``slug`` : valeur ``APP_SLUG`` de son ``.env``, vide sans) — ``None``
    s'il peut. Ne lève jamais : une identité non résoluble donne la raison
    de son :class:`IdentityError`."""
    if not (app_dir / COMPOSE_FILE).is_file() and not (app_dir / MAKEFILE).is_file():
        return REASON_NON_APP
    for reason, name in _MANAGED_FILES:
        if not (app_dir / name).exists():
            return reason
    if not slug:
        return REASON_NO_APP_SLUG
    try:
        _check_slug(slug)
    except IdentityError as error:
        return error.reason
    return None


def scan_apps(run, parc_root: Path, *,
              log_path: Path | None = None) -> list[AppScanEntry]:
    """Classe chaque dossier de ``APPS/`` pour l'adoption du parc (spéc §16)
    — en lecture seule, trié par nom ; ``[]`` sans dossier ``APPS/``.

    Par dossier : ni ``docker-compose.yml`` ni ``Makefile`` → ``non-app`` ;
    app non gérée (pas de ``.git``, pas de ``VERSION``, pas de ``Makefile``,
    dans cet ordre) → raison de son premier manque ; sans ``APP_SLUG`` dans
    son ``.env`` → ``no-app-slug`` ; plusieurs dossiers déclarant le même
    slug → ``duplicate-slug`` ; une identité non résoluble porte la raison
    de son :class:`IdentityError`. Les autres sont gérées : ``managed=True``
    et leur identité résolue. ``workshop`` signale un marqueur
    ``.workshop.env`` ; ``dirty_tracked`` les fichiers suivis modifiés.
    Docker est interrogé une seule fois (``docker ps``).
    """
    parc_root = Path(parc_root)
    apps_dir = parc_root / APPS_DIRNAME
    if not apps_dir.is_dir():
        return []
    folders = [child.name for child in sorted(apps_dir.iterdir())
               if child.is_dir()]
    owners: dict[str, list[str]] = {}
    for folder in folders:
        slug = _app_slug(apps_dir / folder)
        if slug:
            owners.setdefault(slug, []).append(folder)
    log = _log(log_path)
    live = _live_projects(run, log) if folders else []
    entries: list[AppScanEntry] = []
    for folder in folders:
        app_dir = apps_dir / folder
        slug = _app_slug(app_dir)
        reason = _unmanaged_reason(app_dir, slug)
        if reason is None and len(owners.get(slug, [])) > 1:
            reason = REASON_DUPLICATE_SLUG      # aucun dossier n'est choisi
        entries.append(AppScanEntry(
            folder=folder,
            slug=slug or None,
            identity=None if reason else _build_identity(
                run, parc_root, slug, folder, live, log),
            managed=reason is None,
            workshop=(app_dir / WORKSHOP_MARKER).exists(),
            dirty_tracked=[] if reason else _dirty_tracked(run, app_dir, log),
            reason=reason,
        ))
    return entries


# ── Requête d'identité et validation côté moteur ───────────────────────────

# Les cinq clés de l'identité embarquée dans la requête d'un job ``app`` ;
# les trois premières sont indispensables au moteur (``remote_url`` peut
# valoir None — la préparation le refuse en raison ``identity`` ; ``path``
# est recoupé quand il est fourni).
REQUEST_KEYS = ("folder", "compose_project", "remote_url", "app_slug", "path")
REQUIRED_REQUEST_KEYS = ("folder", "app_slug", "compose_project")


def identity_request(identity: AppIdentity) -> dict:
    """Dict d'identité embarqué dans la requête d'un job ``app`` — les cinq
    clés de :data:`REQUEST_KEYS`, toutes sérialisables en JSON."""
    return {
        "folder": identity.folder,
        "compose_project": identity.compose_project,
        "remote_url": identity.remote_url,
        "app_slug": identity.slug,
        "path": str(identity.path),
    }


def _mismatch(detail: str, remedy: str) -> IdentityError:
    return IdentityError("mismatch", detail, remedy=remedy)


def validate_identity(run, parc_root: Path, identity: dict, *,
                      log_path: Path | None = None) -> AppIdentity:
    """Contrôle, côté moteur, que l'identité reçue dans la requête d'un job
    correspond au disque — le moteur ne devine jamais (décision du 07/12).

    Refuse (``IdentityError("mismatch", …)``, toujours avec un remède) une
    requête incomplète, un dossier qui n'est pas un simple nom de
    ``APPS/``, un dossier ``APPS/<folder>`` absent, un ``.env`` dont
    ``APP_SLUG`` diffère de ``app_slug``, un ``docker-compose.yml`` absent
    ou un ``path`` qui ne désigne pas ce dossier. Retourne sinon
    l':class:`AppIdentity` reconstruite depuis le dict — ``path`` étant le
    dossier du parc du moteur, la branche celle lue dans le clone vivant.
    Lecture seule : rien n'est écrit, pas même de journal sans ``log_path``.
    """
    parc_root = Path(parc_root)
    log = _log(log_path)
    data = identity if isinstance(identity, dict) else {}
    for key in REQUIRED_REQUEST_KEYS:
        if not str(data.get(key) or "").strip():
            raise _mismatch(
                f"identité de la requête incomplète : « {key} » absent ou vide",
                "soumettez le job depuis la CLI de ce parc "
                "(hubctl update app <slug>) : elle résout l'identité")
    folder = str(data["folder"]).strip()
    slug = str(data["app_slug"]).strip()
    if not _is_simple_name(folder):
        raise _mismatch(
            f"« {folder} » n'est pas un dossier de {APPS_DIRNAME}/",
            "soumettez le job depuis la CLI de ce parc : elle nomme le dossier "
            f"réel de l'app sous {APPS_DIRNAME}/")
    app_dir = parc_root / APPS_DIRNAME / folder
    if not app_dir.is_dir():
        raise _mismatch(
            f"le dossier {APPS_DIRNAME}/{folder} n'existe pas sur ce parc",
            f"installez l'app « {slug} » (hubctl app install <url>) ou "
            "vérifiez le dossier déclaré par la requête")
    declared = _app_slug(app_dir)
    if declared != slug:
        raise _mismatch(
            f"le .env de {APPS_DIRNAME}/{folder} déclare "
            f"APP_SLUG={declared or '<absent>'}, la requête demande « {slug} »",
            f"corrigez APP_SLUG dans {APPS_DIRNAME}/{folder}/.env, ou "
            "resoumettez avec le slug déclaré")
    if not (app_dir / COMPOSE_FILE).is_file():
        raise _mismatch(
            f"{APPS_DIRNAME}/{folder}/{COMPOSE_FILE} est absent",
            f"rétablissez le compose de l'app dans {APPS_DIRNAME}/{folder} "
            "avant de la mettre à jour")
    received_path = str(data.get("path") or "").strip()
    if received_path and not _same_dir(Path(received_path), app_dir):
        raise _mismatch(
            f"le chemin de la requête ({received_path}) n'est pas "
            f"{APPS_DIRNAME}/{folder} de ce parc",
            "vérifiez que la CLI et le moteur opèrent sur le même parc, puis "
            "resoumettez le job")
    return AppIdentity(
        slug=slug,
        folder=folder,
        path=app_dir,
        compose_project=str(data["compose_project"]).strip(),
        remote_url=str(data.get("remote_url") or "").strip() or None,
        branch=engine_git.current_branch(run, app_dir, log_path=log),
        app_slug_env=declared,
    )

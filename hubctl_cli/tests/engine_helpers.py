# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Fixtures de parc temporaire pour les tests du moteur (tâche 5 du plan
« refonte du système de mise à jour » ; tâche 2 de sa livraison 2 pour la
fixture d'app).

Monte dans ``tmp_path`` une forme réduite mais fidèle d'un déploiement du
parc : deux dépôts nus (``remote/meta.git`` et ``remote/hub_base.git``), un
clone vivant ``parc/`` dont le sous-module HUB_base est initialisé en HEAD
détaché (état normal d'un déploiement, règle du 26/11 — le méta vivant,
lui, reste sur ``main`` comme l'exige ``meta.branch`` des pré-checks), les
scripts factices ``hubctl`` et ``install.sh``, un ``.env`` vivant en 0600
et une racine d'état moteur séparée (:data:`ParcFixture.state_root`).

Pour les jobs ``kind=app``, :func:`make_app_parc` suit le même patron dans
le même layout : une app gérée (dépôt nu ``remote/apps/<dossier>.git``,
clone vivant ``parc/APPS/<dossier>/`` sur ``main`` attaché et propre — le
``.env`` vivant, en 0600, est ignoré par le dépôt, jamais suivi) et le
socle du parc (dépôt nu ``remote/socle.git`` à deux versions, clone vivant
``parc/HUBsocle/`` à la tête). Même racine d'état séparée
(:data:`AppFixture.state_root`).

:class:`HybridRunner` est l'exécuteur des tests : les commandes ``git``
passent par le VRAI ``engine_proc.run`` (``-c protocol.file.allow=always``
inséré — les remotes de test sont des chemins locaux), tout le reste
(docker…) est un succès factice programmable. Aucun ``docker`` réel, aucun
réseau : les remotes sont des chemins de fichiers.

Configuration git locale de chaque dépôt de test : ``user.name`` /
``user.email`` neutres, ``commit.gpgsign false``,
``protocol.file.allow always`` (sous-modules locaux).
"""
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from hubctl_cli import engine_env
from hubctl_cli import engine_journal
from hubctl_cli import engine_proc

_BASE_VERSION = "3.100.0\n"
DEFAULT_ENV_EXAMPLE = "POSTGRES_PASSWORD=change\nAPPS_HOST_PATH=\nHUB_API_PORT=8000\n"
DEFAULT_LIVE_ENV = "POSTGRES_PASSWORD=secret\nAPPS_HOST_PATH=/x\nHUB_API_PORT=8000\n"
DEFAULT_COMPOSE = """services:
  db:
    image: postgres:16-alpine
    environment:
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
  hub-api:
    build:
      context: ./docker
    environment:
      HUB_API_PORT: ${HUB_API_PORT}
  hub-frontend:
    build:
      context: ./frontend
"""
_DOCKERFILE = "FROM debian:bookworm-slim\n"

# App de test (jobs kind=app) : version de départ de l'app, versions
# publiées du socle (la dernière = tête du socle vivant et pin de son .env),
# exemple et compose réduits du template d'app.
_APP_VERSION = "4.10.0\n"
_SOCLE_VERSIONS = ("2.45.1", "2.46.0")
APP_ENV_EXAMPLE = "API_PORT=\nPOSTGRES_PASSWORD=change\nNEW_KEY=\n"
APP_COMPOSE = """services:
  postgres:
    image: postgres:15-alpine
    container_name: ${APP_SLUG:-mon-app}-postgres
    environment:
      POSTGRES_USER: ${POSTGRES_USER:-app_user}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-app_password}
      POSTGRES_DB: ${POSTGRES_DB:-app_db}
  api:
    build:
      context: .
      dockerfile: Dockerfile.backend
    container_name: ${APP_SLUG:-mon-app}-api
    environment:
      - API_PORT=${API_PORT}
      - POSTGRES_HOST=${POSTGRES_HOST}
      - POSTGRES_USER=${POSTGRES_USER}
      - POSTGRES_PASSWORD=${POSTGRES_PASSWORD}
      - POSTGRES_DB=${POSTGRES_DB}
    ports:
      - "${API_PORT:-9045}:8000"
    depends_on:
      - postgres
  frontend:
    build:
      context: .
      dockerfile: Dockerfile.frontend
    container_name: ${APP_SLUG:-mon-app}-frontend
    environment:
      - APP_SLUG=${APP_SLUG:-mon-app}
      - FRONTEND_PORT=${FRONTEND_PORT:-4250}
    ports:
      - "${FRONTEND_PORT:-4250}:80"
    depends_on:
      - api
networks:
  app-network:
    name: ${APP_SLUG:-mon-app}-network
"""
_APP_MAKEFILE = """.PHONY: build up
build:
\t@echo "build factice"
up:
\t@echo "up factice"
"""
_APP_UPDATE_ENV = '''#!/usr/bin/env python3
"""Factice de test : ne fusionne rien (stand-in de scripts/update_env.py)."""
if __name__ == "__main__":
    raise SystemExit(0)
'''


@dataclass(frozen=True)
class ParcFixture:
    """Parc de test : dépôts nus, clone vivant, racine d'état du moteur."""

    parc: Path
    remote_meta: Path
    remote_hub_base: Path
    hub_dir: Path
    state_root: Path
    journal_root: Path


@dataclass(frozen=True)
class AppFixture:
    """Parc de test d'une app : racine du parc, racine d'état du moteur
    (séparée du parc, même convention que :class:`ParcFixture`), dépôts nus
    de l'app et du socle, clones vivants de l'app et du socle."""

    parc: Path
    state_root: Path
    journal_root: Path
    remote_app: Path
    remote_socle: Path
    app_dir: Path
    socle_dir: Path


# ── Bas niveau git (chemins locaux, jamais le réseau) ────────────────────────


def _git(*args: str, cwd: Path) -> str:
    """Commande git de fixture, échec = exception (la fixture doit marcher)."""
    result = subprocess.run(["git", *args], cwd=cwd, check=True,
                            capture_output=True, text=True)
    return result.stdout


def _configure(repo: Path) -> None:
    """Configuration locale neutre d'un dépôt de test."""
    for key, value in (
        ("user.name", "Test Moteur"),
        ("user.email", "moteur@test.local"),
        ("commit.gpgsign", "false"),
        ("protocol.file.allow", "always"),
    ):
        _git("config", key, value, cwd=repo)


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-b", "main", cwd=path)
    _configure(path)
    return path


def _write_script(path: Path, body: str) -> None:
    path.write_text(f"#!/usr/bin/env bash\n{body}")
    os.chmod(path, 0o755)


def _publish_bare(source: Path, bare: Path) -> None:
    """Publie un dépôt source vers un dépôt nu (le remote ``origin`` du
    source pointe sur le nu : les releases s'y poussent ensuite)."""
    bare.parent.mkdir(parents=True, exist_ok=True)
    _git("clone", "--bare", str(source), str(bare), cwd=bare.parent)
    _git("remote", "add", "origin", str(bare), cwd=source)


def _live_clone(bare: Path, live: Path) -> None:
    """Clone vivant d'un dépôt nu : branche par défaut attachée, configuration
    locale neutre."""
    live.parent.mkdir(parents=True, exist_ok=True)
    _git("clone", str(bare), str(live), cwd=live.parent)
    _configure(live)


def _scratch(fx: ParcFixture | AppFixture, name: str) -> Path:
    """Clone de travail derrière un dépôt nu (layout posé par make_hub_parc
    et make_app_parc)."""
    return fx.parc.parent / "scratch" / name


# ── La fixture ───────────────────────────────────────────────────────────────


def make_hub_parc(tmp_path: Path) -> ParcFixture:
    """Monte le parc de test et retourne ses chemins (:class:`ParcFixture`)."""
    tmp_path = Path(tmp_path)
    remote = tmp_path / "remote"
    remote.mkdir(parents=True, exist_ok=True)
    remote_hub_base = remote / "hub_base.git"
    remote_meta = remote / "meta.git"

    # HUB_base : la forme minimale d'un Hub (VERSION, .env.example, composes,
    # deux services construits par build:).
    hub_src = _init_repo(tmp_path / "scratch" / "hub_base")
    (hub_src / "VERSION").write_text(_BASE_VERSION)
    (hub_src / ".env.example").write_text(DEFAULT_ENV_EXAMPLE)
    (hub_src / "CHANGELOG.md").write_text("# changelog HUB_base\n")
    # le vrai HUB_base ignore le .env (comme le template) : sans cette ligne,
    # le .env non-suivi rendrait le gitlink « modified » aux yeux du méta et
    # les pré-checks seraient rouges sur tout déploiement.
    (hub_src / ".gitignore").write_text(".env\n")
    (hub_src / "docker").mkdir()
    (hub_src / "docker" / "Dockerfile").write_text(_DOCKERFILE)
    (hub_src / "frontend").mkdir()
    (hub_src / "frontend" / "Dockerfile").write_text(_DOCKERFILE)
    (hub_src / "docker-compose.yml").write_text(DEFAULT_COMPOSE)
    _git("add", "-A", cwd=hub_src)
    _git("commit", "-m", "hub_base initial", cwd=hub_src)
    _git("clone", "--bare", str(hub_src), str(remote_hub_base), cwd=remote)
    _git("remote", "add", "origin", str(remote_hub_base), cwd=hub_src)

    # méta : .gitmodules (HUB_base → le dépôt nu) + gitlink.
    meta_src = _init_repo(tmp_path / "scratch" / "meta")
    _git("-c", "protocol.file.allow=always", "submodule", "add",
         str(remote_hub_base), "HUB_base", cwd=meta_src)
    _git("commit", "-m", "méta initial", cwd=meta_src)
    _git("clone", "--bare", str(meta_src), str(remote_meta), cwd=remote)
    _git("remote", "add", "origin", str(remote_meta), cwd=meta_src)

    # le parc vivant : clone du méta + sous-module initialisé (HEAD détaché).
    parc = tmp_path / "parc"
    _git("clone", str(remote_meta), str(parc), cwd=tmp_path)
    _configure(parc)
    _git("-c", "protocol.file.allow=always", "submodule", "update",
         "--init", "--recursive", cwd=parc)
    hub_dir = parc / "HUB_base"
    _configure(hub_dir)

    _write_script(parc / "hubctl", "exit 0\n")
    _write_script(parc / "install.sh",
                  "echo '{\"host_steps\": [], \"info\": []}'\n")

    env_path = hub_dir / ".env"
    env_path.write_text(DEFAULT_LIVE_ENV, encoding="utf-8")
    os.chmod(env_path, 0o600)

    state_root = tmp_path / "state"
    return ParcFixture(
        parc=parc,
        remote_meta=remote_meta,
        remote_hub_base=remote_hub_base,
        hub_dir=hub_dir,
        state_root=state_root,
        journal_root=state_root / "journal",
    )


def publish_release(fx: ParcFixture, version: str, *, env_example: str | None = None,
                    compose: str | None = None) -> str:
    """Commite une release sur ``main`` des deux dépôts distants (HUB_base :
    VERSION et fichiers fournis ; méta : gitlink avancé et VERSION) et
    retourne le nouveau SHA du méta. Le parc vivant reste en arrière — c'est
    le scénario de mise à jour."""
    hub_src = _scratch(fx, "hub_base")
    (hub_src / "VERSION").write_text(f"{version}\n")
    if env_example is not None:
        (hub_src / ".env.example").write_text(env_example)
    if compose is not None:
        (hub_src / "docker-compose.yml").write_text(compose)
    _git("add", "-A", cwd=hub_src)
    _git("commit", "-m", f"release HUB_base {version}", cwd=hub_src)
    _git("push", "origin", "main", cwd=hub_src)
    hub_sha = _git("rev-parse", "HEAD", cwd=hub_src).strip()

    meta_src = _scratch(fx, "meta")
    sub = meta_src / "HUB_base"
    if not (sub / ".git").exists():
        _git("-c", "protocol.file.allow=always", "submodule", "update",
             "--init", cwd=meta_src)
    _git("fetch", "origin", cwd=sub)
    _git("checkout", "--detach", hub_sha, cwd=sub)
    (meta_src / "VERSION").write_text(f"{version}\n")
    _git("add", "-A", cwd=meta_src)
    _git("commit", "-m", f"release {version}", cwd=meta_src)
    _git("push", "origin", "main", cwd=meta_src)
    return _git("rev-parse", "HEAD", cwd=meta_src).strip()


# ── Helpers des tests ────────────────────────────────────────────────────────


def meta_head(fx: ParcFixture) -> str:
    """SHA de HEAD du méta VIVANT (l'état déployé, pas la source)."""
    result = subprocess.run(["git", "-C", str(fx.parc), "rev-parse", "HEAD"],
                            check=True, capture_output=True, text=True)
    return result.stdout.strip()


def set_hub_env(fx: ParcFixture, text: str) -> None:
    """Réécrit le ``.env`` vivant de HUB_base (mode 0600)."""
    env_path = fx.hub_dir / ".env"
    env_path.write_text(text, encoding="utf-8")
    os.chmod(env_path, 0o600)


def new_hub_job(fx: ParcFixture, request: dict | None = None) -> dict:
    """Crée un job ``hub`` dans le journal de la fixture et le retourne."""
    return engine_journal.create_job(fx.journal_root, kind="hub", subject="hub",
                                     request=dict(request or {}))


def attach_branch(fx: ParcFixture) -> None:
    """Remet le méta vivant et son sous-module sur la branche ``main``
    (cas d'un poste de développement ; un déploiement a le sous-module
    détaché et le méta déjà sur ``main``)."""
    _git("checkout", "main", cwd=fx.parc)
    _git("checkout", "-B", "main", cwd=fx.hub_dir)


def _is_detached(repo: Path) -> bool:
    """Vrai si HEAD du dépôt est détaché (état normal d'un déploiement)."""
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return False
    return result.stdout.strip() in ("", "HEAD")


# ── Fixture d'app et de socle (jobs kind=app) ───────────────────────────────


def _live_app_env(folder: str, slug: str) -> str:
    """``.env`` vivant d'une app de test : les valeurs décisionnelles d'un
    déploiement (slug, ports, pin socle, base, hôte du Hub, sous-réseau)."""
    return (
        f"APP_SLUG={slug}\n"
        "API_PORT=9101\n"
        "FRONTEND_PORT=4201\n"
        f"APP_SOCLE_VERSION={_SOCLE_VERSIONS[-1]}\n"
        f"POSTGRES_HOST={folder}-postgres\n"
        "POSTGRES_USER=app_user\n"
        "POSTGRES_DB=app_db\n"
        "POSTGRES_PASSWORD=secret\n"
        "HUB_HOST=10.0.2.2\n"
        "APP_SUBNET=172.30.10.0/24\n"
    )


def make_app_parc(tmp_path: Path, *, folder: str = "monapp",
                  slug: str = "monapp",
                  app_extra_files: dict[str, str] | None = None) -> AppFixture:
    """Monte un parc de test avec une app gérée et le socle, et retourne ses
    chemins (:class:`AppFixture`).

    ``folder`` est le dossier réel de l'app (``parc/APPS/<folder>/``, dépôt
    nu ``remote/apps/<folder>.git``) et ``slug`` la valeur de ``APP_SLUG`` de
    son ``.env`` vivant — les deux peuvent diverger, comme dans le parc.
    """
    tmp_path = Path(tmp_path)
    remote = tmp_path / "remote"
    parc = tmp_path / "parc"
    remote_app = remote / "apps" / f"{folder}.git"
    remote_socle = remote / "socle.git"

    # l'app : la forme minimale d'une app gérée (VERSION, .env.example, compose
    # avec deux services construits par build:, Makefile, script de fusion).
    # Comme le vrai template, son .gitignore ignore le .env : le .env vivant
    # non suivi ne salit jamais l'arbre du clone.
    app_src = _init_repo(tmp_path / "scratch" / "app")
    (app_src / "VERSION").write_text(_APP_VERSION)
    (app_src / ".env.example").write_text(APP_ENV_EXAMPLE)
    (app_src / ".gitignore").write_text(".env\n.env.pre-*\n")
    (app_src / "docker-compose.yml").write_text(APP_COMPOSE)
    (app_src / "Dockerfile.backend").write_text(_DOCKERFILE)
    (app_src / "Dockerfile.frontend").write_text(_DOCKERFILE)
    (app_src / "Makefile").write_text(_APP_MAKEFILE)
    (app_src / "scripts").mkdir()
    (app_src / "scripts" / "update_env.py").write_text(_APP_UPDATE_ENV)
    for name, content in (app_extra_files or {}).items():
        (app_src / name).write_text(content)
    _git("add", "-A", cwd=app_src)
    _git("commit", "-m", "app initiale", cwd=app_src)
    _publish_bare(app_src, remote_app)

    # le socle : une version publiée par commit, sur main.
    socle_src = _init_repo(tmp_path / "scratch" / "socle")
    for version in _SOCLE_VERSIONS:
        (socle_src / "VERSION").write_text(f"{version}\n")
        _git("add", "-A", cwd=socle_src)
        _git("commit", "-m", f"socle {version}", cwd=socle_src)
    _publish_bare(socle_src, remote_socle)

    # le parc vivant : clones des dépôts nus, sur main attaché.
    app_dir = parc / "APPS" / folder
    _live_clone(remote_app, app_dir)
    socle_dir = parc / "HUBsocle"
    _live_clone(remote_socle, socle_dir)

    env_path = app_dir / ".env"
    env_path.write_text(_live_app_env(folder, slug), encoding="utf-8")
    os.chmod(env_path, 0o600)

    state_root = tmp_path / "state"
    return AppFixture(
        parc=parc,
        state_root=state_root,
        journal_root=state_root / "journal",
        remote_app=remote_app,
        remote_socle=remote_socle,
        app_dir=app_dir,
        socle_dir=socle_dir,
    )


def publish_app_release(fx: AppFixture, version: str, *,
                        env_example: str | None = None,
                        compose: str | None = None,
                        extra_files: dict[str, str] | None = None) -> str:
    """Commite une release sur ``main`` du dépôt nu de l'app (VERSION et
    fichiers fournis) et retourne son SHA. Le parc vivant reste en arrière —
    c'est le scénario de mise à jour ; sur ``main`` attaché et propre, il le
    rattrape d'un seul ``git pull --ff-only``."""
    app_src = _scratch(fx, "app")
    (app_src / "VERSION").write_text(f"{version}\n")
    if env_example is not None:
        (app_src / ".env.example").write_text(env_example)
    if compose is not None:
        (app_src / "docker-compose.yml").write_text(compose)
    for name, content in (extra_files or {}).items():
        (app_src / name).write_text(content)
    _git("add", "-A", cwd=app_src)
    _git("commit", "-m", f"release app {version}", cwd=app_src)
    _git("push", "origin", "main", cwd=app_src)
    return _git("rev-parse", "HEAD", cwd=app_src).strip()


def app_head(fx: AppFixture) -> str:
    """SHA de HEAD du clone vivant de l'app (l'état déployé, pas la source)."""
    return _git("rev-parse", "HEAD", cwd=fx.app_dir).strip()


def identity_request_of(fx: AppFixture, *, folder: str | None = None,
                        slug: str | None = None) -> dict:
    """Dict d'identité minimal pour les tests : ce que la CLI embarque dans
    la requête d'un job ``app`` (dossier réel, projet compose, source, slug,
    chemin).

    Sans ``folder``, celui de la fixture ; sans ``slug``, la valeur
    ``APP_SLUG`` du ``.env`` vivant — ou le dossier si le ``.env`` est absent
    (installation : l'app n'existe pas encore en vivant).
    """
    name = folder or fx.app_dir.name
    if not slug:
        try:
            live_env = (fx.app_dir / ".env").read_text(encoding="utf-8")
        except FileNotFoundError:
            live_env = ""
        slug = engine_env.parse_env(live_env).get("APP_SLUG") or name
    return {
        "folder": name,
        "compose_project": name.lower(),
        "remote_url": str(fx.remote_app),
        "app_slug": slug,
        "path": str(fx.app_dir),
    }


# ── Exécuteur hybride ────────────────────────────────────────────────────────


class HybridRunner:
    """Exécuteur des tests du moteur, avec la signature de ``engine_proc.run``.

    ``git`` → le VRAI exécuteur (``-c protocol.file.allow=always`` inséré :
    remotes de test = chemins locaux). Toute autre commande → succès factice
    (sortie programmée par :attr:`stdout`), sauf si :attr:`script` donne une
    fabrique de ``CmdResult`` pour ``cmd[0]``. Chaque appel est enregistré
    dans :attr:`calls` ; :attr:`before_call` est invoqué avant exécution.
    """

    def __init__(self, *, script: dict[str, Callable[[list, dict], engine_proc.CmdResult]] | None = None,
                 stdout: dict[str, str] | None = None) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self.script: dict[str, Callable[[list, dict], engine_proc.CmdResult]] = dict(script or {})
        self.stdout: dict[str, str] = dict(stdout or {})
        self.before_call: Callable[[list[str], dict], None] | None = None

    def __call__(self, cmd: list[str], **kw):
        recorded = (list(cmd), dict(kw))
        self.calls.append(recorded)
        # Sémantique du vrai ``docker exec`` : sans ``-i``, l'entrée standard
        # n'est PAS transmise au conteneur — un replay de dump (« psql … »
        # avec ``stdin_path``) serait un no-op SILENCIEUX qui rend 0 (recette
        # VM du 08/12 : base vide après un retour arrière « réussi »).
        if (cmd[:2] == ["docker", "exec"] and kw.get("stdin_path")
                and "-i" not in cmd[2:4]):
            raise AssertionError(
                "docker exec sans -i ignore stdin_path : le replay serait un "
                "no-op silencieux — " + " ".join(map(str, cmd)))
        if self.before_call is not None:
            self.before_call(recorded[0], recorded[1])
        if cmd and cmd[0] == "git":
            return engine_proc.run(["git", "-c", "protocol.file.allow=always", *cmd[1:]], **kw)
        factory = self.script.get(cmd[0])
        if factory is not None:
            return factory(recorded[0], recorded[1])
        return engine_proc.CmdResult(returncode=0, timed_out=False, duration=0.0,
                                     stdout=self.stdout.get(cmd[0], ""))

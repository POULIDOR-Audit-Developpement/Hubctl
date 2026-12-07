# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Fixture de parc temporaire pour les tests du moteur (tâche 5 du plan
« refonte du système de mise à jour »).

Monte dans ``tmp_path`` une forme réduite mais fidèle d'un déploiement du
parc : deux dépôts nus (``remote/meta.git`` et ``remote/hub_base.git``), un
clone vivant ``parc/`` dont le sous-module HUB_base est initialisé en HEAD
détaché (état normal d'un déploiement, règle du 26/11 — le méta vivant,
lui, reste sur ``main`` comme l'exige ``meta.branch`` des pré-checks), les
scripts factices ``hubctl`` et ``install.sh``, un ``.env`` vivant en 0600
et une racine d'état moteur séparée (:data:`ParcFixture.state_root`).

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


@dataclass(frozen=True)
class ParcFixture:
    """Parc de test : dépôts nus, clone vivant, racine d'état du moteur."""

    parc: Path
    remote_meta: Path
    remote_hub_base: Path
    hub_dir: Path
    state_root: Path
    journal_root: Path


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


def _scratch(fx: ParcFixture, name: str) -> Path:
    """Clone de travail derrière un dépôt nu (layout posé par make_hub_parc)."""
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
        if self.before_call is not None:
            self.before_call(recorded[0], recorded[1])
        if cmd and cmd[0] == "git":
            return engine_proc.run(["git", "-c", "protocol.file.allow=always", *cmd[1:]], **kw)
        factory = self.script.get(cmd[0])
        if factory is not None:
            return factory(recorded[0], recorded[1])
        return engine_proc.CmdResult(returncode=0, timed_out=False, duration=0.0,
                                     stdout=self.stdout.get(cmd[0], ""))

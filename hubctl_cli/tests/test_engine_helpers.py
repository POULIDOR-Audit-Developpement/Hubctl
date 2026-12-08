# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de la fixture de parc temporaire (tâche 5 du plan « refonte du
système de mise à jour » ; tâche 2 de la livraison 2 pour la fixture d'app).

La fixture monte, dans ``tmp_path``, une forme réduite mais FIDÈLE d'un
déploiement : deux dépôts nus (méta + HUB_base), un clone vivant ``parc/``
avec sous-module initialisé en HEAD détaché, les scripts factices
``install.sh``/``hubctl``, un ``.env`` vivant en 0600 et une racine d'état
moteur. Tout le moteur (tâches 7 à 11) s'appuie dessus : elle doit se
comporter comme un vrai parc — pré-checks verts, releases publiables,
exécuteur hybride pour simuler docker sans jamais l'appeler.

La fixture d'app (:func:`helpers.make_app_parc`) suit le même patron pour
les jobs ``kind=app`` : une app gérée (clone vivant sur ``main`` attaché,
arbre propre, ``.env`` jamais suivi) et le socle du parc (deux versions
publiées, vivant à la tête).
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from hubctl_cli import engine_env as env
from hubctl_cli import engine_journal as jrn
from hubctl_cli import engine_proc as proc
from hubctl_cli import engine_tx as txmod
from hubctl_cli.tests import engine_helpers as helpers


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True,
                            capture_output=True, text=True)
    return result.stdout


def test_fixture_parc_is_a_deployment(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    assert (fx.hub_dir / "VERSION").read_text().strip() == "3.100.0"
    # déploiement : HUB_base en HEAD détaché (état normal, règle du 26/11)…
    assert helpers._is_detached(fx.hub_dir)
    # …et méta vivant sur la branche main (meta.branch des pré-checks l'exige).
    assert not helpers._is_detached(fx.parc)
    sha = helpers.publish_release(fx, "3.101.0")
    assert sha != helpers.meta_head(fx)
    remote_head = _git("rev-parse", "main", cwd=fx.remote_meta).strip()
    assert remote_head == sha


def test_fixture_carries_hub_base_files_and_scripts(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    example = (fx.hub_dir / ".env.example").read_text()
    assert "POSTGRES_PASSWORD=change" in example and "HUB_API_PORT=8000" in example
    compose = (fx.hub_dir / "docker-compose.yml").read_text()
    assert "hub-api:" in compose and "hub-frontend:" in compose and "db:" in compose
    assert (fx.hub_dir / "docker" / "Dockerfile").is_file()
    assert (fx.hub_dir / "frontend" / "Dockerfile").is_file()
    # scripts factices exécutables à la racine du parc
    for name in ("install.sh", "hubctl"):
        script = fx.parc / name
        assert script.is_file() and os.access(script, os.X_OK)
    # .env vivant en 0600 (jamais plus ouvert)
    env_mode = os.stat(fx.hub_dir / ".env").st_mode & 0o777
    assert env_mode == 0o600
    assert "POSTGRES_PASSWORD=secret" in (fx.hub_dir / ".env").read_text()
    # la racine d'état du moteur est séparée du parc
    assert fx.journal_root == fx.state_root / "journal"


def test_set_hub_env_and_new_hub_job(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    helpers.set_hub_env(fx, "A=1\n")
    assert (fx.hub_dir / ".env").read_text() == "A=1\n"
    assert os.stat(fx.hub_dir / ".env").st_mode & 0o777 == 0o600
    job = helpers.new_hub_job(fx, request={"approved": True})
    assert job["state"] == "queued" and job["kind"] == "hub"
    stored = jrn.read_job(fx.journal_root, job["id"])
    assert stored["request"] == {"approved": True}
    assert helpers.new_hub_job(fx)["request"] == {}


def test_attach_branch_restores_main(tmp_path):
    fx = helpers.make_hub_parc(tmp_path)
    # cas d'un poste de développement : les deux dépôts vivants sur main
    helpers.attach_branch(fx)
    assert not helpers._is_detached(fx.parc)
    assert not helpers._is_detached(fx.hub_dir)


def test_hybrid_runner_delegates_git_and_stubs_others(tmp_path, monkeypatch):
    fx = helpers.make_hub_parc(tmp_path)
    log = tmp_path / "l.log"
    runner = helpers.HybridRunner()
    # non-git → succès factice, sortie vide, appel enregistré
    result = runner(["docker", "compose", "-p", "x", "build"], log_path=log)
    assert result.returncode == 0 and result.stdout == ""
    assert runner.calls[-1][0][:2] == ["docker", "compose"]
    # git → le VRAI exécuteur (protocol.file.allow inséré), journal écrit
    result = runner(["git", "rev-parse", "HEAD"], cwd=fx.parc, log_path=log,
                    capture=True)
    assert len(result.stdout.strip()) == 40 and log.exists()
    real_run = helpers.engine_proc.run
    seen_cmds: list[list[str]] = []

    def spy_run(cmd, **kw):
        seen_cmds.append(list(cmd))
        return real_run(cmd, **kw)

    monkeypatch.setattr(helpers.engine_proc, "run", spy_run)
    runner(["git", "fetch", "origin", "main"], cwd=fx.parc, log_path=log)
    assert seen_cmds and seen_cmds[0][1] == "-c" \
        and "protocol.file.allow=always" in seen_cmds[0][:4]
    # stdout programmé par commande
    scheduled = helpers.HybridRunner(stdout={"docker": "programmé"})
    assert scheduled(["docker", "info"], log_path=log).stdout == "programmé"
    # script programmé : contrôle total du CmdResult
    scripted = helpers.HybridRunner(
        script={"docker": lambda cmd, kw: proc.CmdResult(returncode=7)})
    assert scripted(["docker", "ps"], log_path=log).returncode == 7
    # before_call est appelé avant chaque commande
    seen: list[list[str]] = []
    spy = helpers.HybridRunner()
    spy.before_call = lambda cmd, kw: seen.append(cmd)
    spy(["docker", "ps"], log_path=log)
    assert seen == [["docker", "ps"]]


# ── Fixture d'app et de socle (jobs kind=app) ────────────────────────────────


def test_app_fixture_is_a_managed_app(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert "APP_SLUG=monapp" in (fx.app_dir / ".env").read_text()
    sha = helpers.publish_app_release(fx, "4.11.0")
    assert sha != helpers.app_head(fx)


def test_app_fixture_layout_mirrors_hub_fixture(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    assert fx.parc == tmp_path / "parc"
    assert fx.app_dir == fx.parc / "APPS" / "monapp"
    assert fx.socle_dir == fx.parc / "HUBsocle"
    assert fx.remote_app == tmp_path / "remote" / "apps" / "monapp.git"
    assert fx.remote_socle == tmp_path / "remote" / "socle.git"
    # même convention d'état que make_hub_parc / engine_journal.journal_root
    assert fx.state_root == tmp_path / "state"
    assert fx.journal_root == fx.state_root / "journal"
    assert fx.journal_root == jrn.journal_root(fx.state_root)


def test_app_fixture_is_on_attached_main_with_clean_tree(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    assert not helpers._is_detached(fx.app_dir)
    assert _git("rev-parse", "--abbrev-ref", "HEAD",
                cwd=fx.app_dir).strip() == "main"
    assert _git("remote", "get-url", "origin",
                cwd=fx.app_dir).strip() == str(fx.remote_app)
    # vivant et dépôt nu partent de la même tête
    assert _git("rev-parse", "HEAD",
                cwd=fx.app_dir).strip() == helpers.app_head(fx)
    assert _git("rev-parse", "main",
                cwd=fx.remote_app).strip() == helpers.app_head(fx)
    # arbre propre : le .env vivant est ignoré par le dépôt, jamais suivi
    assert _git("status", "--porcelain", cwd=fx.app_dir) == ""
    assert ".env" not in _git("ls-files", cwd=fx.app_dir).split()
    assert ".env" in (fx.app_dir / ".gitignore").read_text().split()
    # .env vivant en 0600 (jamais plus ouvert)
    assert os.stat(fx.app_dir / ".env").st_mode & 0o777 == 0o600


def test_app_fixture_carries_app_files_and_live_env(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    example = env.parse_env((fx.app_dir / ".env.example").read_text())
    # API_PORT vide (la valeur vivante gagne), secret par défaut à neutraliser,
    # NEW_KEY : clé nouvelle que la fusion d'une mise à jour doit ajouter
    assert example == {"API_PORT": "", "POSTGRES_PASSWORD": "change", "NEW_KEY": ""}
    compose = (fx.app_dir / "docker-compose.yml").read_text()
    assert "image: postgres:15-alpine" in compose
    assert "container_name: ${APP_SLUG:-mon-app}-postgres" in compose
    # convention du parc (2 espaces) : lisible par le VRAI lecteur du moteur
    assert txmod.build_services(compose) == ["api", "frontend"]
    for name in ("Dockerfile.backend", "Dockerfile.frontend",
                 "scripts/update_env.py", "Makefile", "VERSION"):
        assert (fx.app_dir / name).is_file()
    # Makefile factice : cibles build/up, recettes valides (tabulations)
    makefile = (fx.app_dir / "Makefile").read_text()
    assert re.findall(r"(?m)^([A-Za-z0-9_-]+):", makefile) == ["build", "up"]
    assert "\nbuild:\n\t" in makefile and "\nup:\n\t" in makefile
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    values = env.parse_env((fx.app_dir / ".env").read_text())
    assert values == {
        "APP_SLUG": "monapp", "API_PORT": "9101", "FRONTEND_PORT": "4201",
        "APP_SOCLE_VERSION": "2.46.0", "POSTGRES_HOST": "monapp-postgres",
        "POSTGRES_USER": "app_user", "POSTGRES_DB": "app_db",
        "POSTGRES_PASSWORD": "secret", "HUB_HOST": "10.0.2.2",
        "APP_SUBNET": "172.30.10.0/24",
    }
    # toute variable obligatoire du compose (${VAR:?…}) est fournie par le .env
    assert env.required_vars(compose) <= values.keys()


def test_app_fixture_env_merges_like_an_update(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    live = (fx.app_dir / ".env").read_text()
    compose = (fx.app_dir / "docker-compose.yml").read_text()
    merged = env.merge_env(helpers.APP_ENV_EXAMPLE, live,
                           env.required_vars(compose))
    # la fusion ajoute la clé nouvelle, conserve les lignes vivantes à
    # l'identique et ne laisse aucune obligatoire vide
    assert merged.added == ["NEW_KEY"]
    assert merged.missing_required == []
    assert merged.text.startswith(live) and merged.text.endswith("NEW_KEY=\n")
    # les clés propres au vivant (absentes de l'exemple) sont signalées
    # mais jamais retirées : rien ne se perd
    own = set(env.parse_env(live)) - set(env.parse_env(helpers.APP_ENV_EXAMPLE))
    assert set(merged.removed) == own and len(own) == 8
    assert env.parse_env(merged.text) == {**env.parse_env(live), "NEW_KEY": ""}


def test_app_fixture_socle_has_two_versions_and_live_at_head(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    commits = _git("log", "--format=%H", "main", cwd=fx.remote_socle).split()
    assert len(commits) == 2                   # du plus récent au plus ancien
    head, first = commits
    assert _git("show", f"{first}:VERSION", cwd=fx.remote_socle).strip() == "2.45.1"
    assert _git("show", f"{head}:VERSION", cwd=fx.remote_socle).strip() == "2.46.0"
    # le socle vivant est un clone du dépôt nu, sur main, à la tête
    assert (fx.socle_dir / "VERSION").read_text().strip() == "2.46.0"
    assert not helpers._is_detached(fx.socle_dir)
    assert _git("rev-parse", "HEAD", cwd=fx.socle_dir).strip() == head
    assert _git("remote", "get-url", "origin",
                cwd=fx.socle_dir).strip() == str(fx.remote_socle)


def test_app_fixture_accepts_divergent_folder_and_slug(tmp_path):
    fx = helpers.make_app_parc(tmp_path, folder="Mon_App", slug="mon-app")
    assert fx.app_dir == tmp_path / "parc" / "APPS" / "Mon_App"
    assert fx.remote_app == tmp_path / "remote" / "apps" / "Mon_App.git"
    assert _git("status", "--porcelain", cwd=fx.app_dir) == ""
    values = env.parse_env((fx.app_dir / ".env").read_text())
    assert values["APP_SLUG"] == "mon-app"
    assert values["POSTGRES_HOST"] == "Mon_App-postgres"
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"


def test_publish_app_release_updates_remote_only(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    before = helpers.app_head(fx)
    sha = helpers.publish_app_release(fx, "4.11.0",
                                      env_example="API_PORT=\nEXTRA=\n")
    # le dépôt nu porte la release sur main (VERSION + fichiers fournis seulement)
    assert _git("rev-parse", "main", cwd=fx.remote_app).strip() == sha
    assert _git("show", "main:VERSION", cwd=fx.remote_app).strip() == "4.11.0"
    assert _git("show", "main:.env.example",
                cwd=fx.remote_app) == "API_PORT=\nEXTRA=\n"
    assert _git("show", "main:docker-compose.yml", cwd=fx.remote_app) == \
        (fx.app_dir / "docker-compose.yml").read_text()
    # …le vivant reste en arrière (scénario de mise à jour), sur main, propre
    assert helpers.app_head(fx) == before
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.10.0"
    assert _git("status", "--porcelain", cwd=fx.app_dir) == ""
    # les releases s'empilent
    again = helpers.publish_app_release(fx, "4.12.0")
    assert again != sha
    assert _git("rev-parse", "main", cwd=fx.remote_app).strip() == again
    assert _git("rev-parse", "main~", cwd=fx.remote_app).strip() == sha
    # le vivant suit origin/main : un seul fast-forward l'amène à la tête,
    # le .env vivant (non suivi, ignoré) n'entrave ni le pull ni le checkout
    _git("pull", "--ff-only", cwd=fx.app_dir)
    assert helpers.app_head(fx) == again
    assert (fx.app_dir / "VERSION").read_text().strip() == "4.12.0"
    assert (fx.app_dir / ".env.example").read_text() == "API_PORT=\nEXTRA=\n"
    assert "POSTGRES_PASSWORD=secret" in (fx.app_dir / ".env").read_text()
    assert os.stat(fx.app_dir / ".env").st_mode & 0o777 == 0o600
    assert _git("status", "--porcelain", cwd=fx.app_dir) == ""


def test_publish_app_release_compose_override(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    compose = ("services:\n  api:\n    build:\n      context: .\n"
               "  db:\n    image: postgres:16-alpine\n")
    helpers.publish_app_release(fx, "4.11.0", compose=compose)
    assert _git("show", "main:docker-compose.yml", cwd=fx.remote_app) == compose
    assert _git("show", "main:.env.example", cwd=fx.remote_app) == \
        (fx.app_dir / ".env.example").read_text()   # non fourni → inchangé


def test_identity_request_of_reads_slug_from_env(tmp_path):
    fx = helpers.make_app_parc(tmp_path, folder="Mon_App", slug="mon-app")
    assert helpers.identity_request_of(fx) == {
        "folder": "Mon_App",
        "compose_project": "mon_app",
        "remote_url": str(fx.remote_app),
        "app_slug": "mon-app",
        "path": str(fx.app_dir),
    }
    # choix explicites : dossier demandé et slug imposé (dossier≠slug réel) ;
    # le chemin et la source restent ceux de la fixture
    request = helpers.identity_request_of(fx, folder="Autre_Dossier",
                                          slug="autre-slug")
    assert request == {
        "folder": "Autre_Dossier",
        "compose_project": "autre_dossier",
        "remote_url": str(fx.remote_app),
        "app_slug": "autre-slug",
        "path": str(fx.app_dir),
    }
    # slug imposé seul : le dossier reste celui de la fixture
    assert helpers.identity_request_of(fx, slug="x")["folder"] == "Mon_App"


def test_identity_request_of_without_live_env_falls_back_to_folder(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    shutil.rmtree(fx.app_dir)                  # mode installation : rien de vivant
    assert helpers.identity_request_of(fx)["app_slug"] == "monapp"
    assert helpers.identity_request_of(fx, folder="Neuf")["app_slug"] == "Neuf"
    neuf = helpers.identity_request_of(fx, folder="Neuf", slug="neuf")
    assert neuf["app_slug"] == "neuf"

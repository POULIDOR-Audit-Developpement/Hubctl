# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de la fixture de parc temporaire (tâche 5 du plan « refonte du
système de mise à jour »).

La fixture monte, dans ``tmp_path``, une forme réduite mais FIDÈLE d'un
déploiement : deux dépôts nus (méta + HUB_base), un clone vivant ``parc/``
avec sous-module initialisé en HEAD détaché, les scripts factices
``install.sh``/``hubctl``, un ``.env`` vivant en 0600 et une racine d'état
moteur. Tout le moteur (tâches 7 à 11) s'appuie dessus : elle doit se
comporter comme un vrai parc — pré-checks verts, releases publiables,
exécuteur hybride pour simuler docker sans jamais l'appeler.
"""
import json
import os
import subprocess
from pathlib import Path

from hubctl_cli import engine_journal as jrn
from hubctl_cli import engine_proc as proc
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

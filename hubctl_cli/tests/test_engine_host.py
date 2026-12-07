# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_host — étapes hôte détectées par ``install.sh --check``
(tâche 7 du plan « refonte du système de mise à jour », spéc §9).

Le moteur n'appelle jamais ``install.sh`` sans ``--check`` et ne prend
aucun privilège : il LIT la liste des étapes hôte qu'une installation à
jour exigerait et la porte au job. Règle d'échec fermé : script absent,
code de sortie non nul ou JSON illisible → une étape ``check:failed`` qui
BLOQUE (jamais une bascule sur une détection muette).
"""
import json

from hubctl_cli import engine_host as host
from hubctl_cli import engine_proc as proc


def _install(tmp_path, body: str) -> None:
    script = tmp_path / "install.sh"
    script.write_text(f"#!/usr/bin/env bash\n{body}")
    script.chmod(0o755)


def test_host_steps_empty_when_check_is_clean(tmp_path):
    _install(tmp_path, "echo '{\"host_steps\": [], \"info\": []}'\n")
    assert host.host_steps(proc.run, tmp_path, log_path=tmp_path / "l.log") == []


def test_host_steps_fails_closed(tmp_path):
    _install(tmp_path, "exit 3\n")
    steps = host.host_steps(proc.run, tmp_path, log_path=tmp_path / "l.log")
    assert steps[0]["id"] == "check:failed"


def test_host_steps_missing_script_fails_closed(tmp_path):
    steps = host.host_steps(proc.run, tmp_path, log_path=tmp_path / "l.log")
    assert steps[0]["id"] == "check:failed"


def test_host_steps_unreadable_json_fails_closed(tmp_path):
    _install(tmp_path, "echo 'pas du json'\n")
    steps = host.host_steps(proc.run, tmp_path, log_path=tmp_path / "l.log")
    assert steps[0]["id"] == "check:failed"


def test_host_steps_payload_without_host_steps_fails_closed(tmp_path):
    _install(tmp_path, "echo '{\"info\": []}'\n")
    steps = host.host_steps(proc.run, tmp_path, log_path=tmp_path / "l.log")
    assert steps[0]["id"] == "check:failed"


def test_host_steps_returns_the_list_in_order(tmp_path):
    steps = [
        {"id": "package:git", "detail": "paquet absent"},
        {"id": "unit:hubctl-update.service", "detail": "gabarit modifié"},
    ]
    payload = json.dumps({"checked_at": "2026-12-07T10:00:00+00:00",
                          "host_steps": steps, "info": []})
    # du bruit avant le JSON : seule la dernière ligne de stdout compte
    _install(tmp_path, f"echo 'vérification…'\necho '{payload}'\n")
    log = tmp_path / "l.log"
    assert host.host_steps(proc.run, tmp_path, log_path=log) == steps
    assert log.exists()  # la sortie complète reste dans le journal


def test_host_step_remedy_is_the_single_consention(tmp_path):
    """L'unique consigne donnée à la main : `sudo ./install.sh` (spéc §9)."""
    assert host.HOST_STEP_REMEDY == "sudo ./install.sh"

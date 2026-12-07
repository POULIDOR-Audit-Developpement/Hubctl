# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Étapes hôte côté moteur — lecture seule via ``install.sh --check``
(tâche 7 du plan « refonte du système de mise à jour », spéc §9).

Le moteur ne prend **aucun privilège** : il n'exécute que le mode
``--check`` sans root, qui liste en JSON les étapes hôte qu'une
installation à jour exigerait. Une seule source de vérité (pas de
contrôles dupliqués côté moteur) ; quand la liste n'est pas vide, le job
s'arrête **avant toute modification** et la seule consigne donnée à la
main est :attr:`HOST_STEP_REMEDY` (``sudo ./install.sh`` — idempotent).

Échec fermé : script absent, code de sortie non nul ou JSON illisible →
l'étape ``check:failed``, qui bloque. Une détection muette n'ouvre jamais
la voie à une bascule.
"""

import json
from pathlib import Path

from hubctl_cli import engine_proc

# L'unique consigne hors moteur (spéc §9) : idempotente, relançable sans risque.
HOST_STEP_REMEDY = "sudo ./install.sh"

_CHECK_TIMEOUT_DEFAULT = 60.0


def _check_failed() -> list[dict]:
    """Réponse d'échec fermé : bloque, en renvoyant vers le journal."""
    return [{
        "id": "check:failed",
        "detail": "install.sh --check n'a pas répondu — voir le journal",
    }]


def _last_json_object(text: str) -> dict | None:
    """Dernier objet JSON non vide d'une sortie (une ligne = un objet)."""
    for line in reversed(text.splitlines()):
        candidate = line.strip()
        if not candidate:
            continue
        try:
            payload = json.loads(candidate)
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None
    return None


def host_steps(run, parc_root: Path, *, log_path: Path,
               timeout: float = _CHECK_TIMEOUT_DEFAULT) -> list[dict]:
    """Liste les étapes hôte qu'exigerait une installation à jour : lance
    ``bash <parc_root>/install.sh --check`` (lecture seule, sans root) et
    retourne ``host_steps`` du JSON de la dernière ligne de stdout. Toute
    détection ratée (script absent, code non nul, JSON illisible) est un
    échec fermé : ``check:failed``, qui bloque la transaction."""
    result = run(["bash", str(Path(parc_root) / "install.sh"), "--check"],
                 cwd=Path(parc_root), log_path=log_path, timeout=timeout,
                 capture=True)
    if result.returncode != 0:
        return _check_failed()
    payload = _last_json_object(result.stdout)
    steps = payload.get("host_steps") if isinstance(payload, dict) else None
    if not isinstance(steps, list):
        return _check_failed()
    return list(steps)

# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Fusion du ``.env`` et variables obligatoires du moteur de mise à jour
(tâche 4 du plan « refonte du système de mise à jour »).

Spécification §7-1 : le ``.env`` final est calculé **une seule fois** à la
préparation, figé, puis écrit tel quel à la bascule — la bascule ne repasse
jamais par ``sync-env`` (qui réécrirait le pin socle et consulterait le
Hub). Logique de fusion :

- les lignes du fichier actuel sont conservées à l'identique (ordre et
  valeurs) — les valeurs existantes gagnent toujours ;
- les clés de l'exemple absentes de l'actuel sont ajoutées en fin, avec la
  valeur de l'exemple ;
- les clés présentes dans l'actuel mais absentes de l'exemple sont
  signalées (``removed``) mais **restent** — jamais de perte de secret ;
- les variables obligatoires (``${VAR:?…}`` des composes) dont la valeur
  finale est vide sont listées (``missing_required``) et demandées à
  l'approbation — jamais un démarrage qui échoue.
"""

import re
from dataclasses import dataclass


# ``${NOM:?…}`` = variable obligatoire (le démarrage du compose échouerait
# sans elle) ; ``${NOM:-…}`` (valeur par défaut) n'est pas obligatoire.
_REQUIRED_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):\?")


def parse_env(text: str) -> dict[str, str]:
    """Interprète un texte ``KEY=VALUE`` (``.env``) : ``{clé: valeur}``.

    Les commentaires (``#``), lignes vides et lignes sans ``=`` sont
    ignorés ; la clé et la valeur sont dépouillées de leurs espaces
    d'extrémité. La valeur reste verbatim (guillemets compris).
    """
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def required_vars(*compose_texts: str) -> set[str]:
    """Noms utilisés avec ``${NOM:?…}`` dans les textes de compose — les
    variables obligatoires que le démarrage exigerait sinon."""
    found: set[str] = set()
    for text in compose_texts:
        found.update(_REQUIRED_RE.findall(text))
    return found


@dataclass(frozen=True)
class EnvMerge:
    """Résultat d'une fusion ``.env`` : texte final + signalements pour le
    plan affiché à l'approbation (spéc §7-2)."""

    text: str
    added: list[str]
    removed: list[str]
    missing_required: list[str]


def merge_env(example_text: str, current_text: str,
              required: set[str]) -> EnvMerge:
    """Fusionne l'``.env.example`` de la cible dans l'``.env`` actuel.

    Les lignes actuelles sont conservées à l'identique (ordre et valeurs) ;
    les clés de l'exemple absentes sont ajoutées en fin avec la valeur de
    l'exemple ; ``removed`` signale les clés présentes dans l'actuel et
    absentes de l'exemple (elles restent) ; ``missing_required`` liste,
    triées, les clés obligatoires dont la valeur finale est vide.
    """
    example = parse_env(example_text)
    current = parse_env(current_text)
    added = [key for key in example if key not in current]
    removed = [key for key in current if key not in example]
    lines = list(current_text.splitlines())
    if added:
        lines.extend(f"{key}={example[key]}" for key in added)
    text = "\n".join(lines)
    if text:
        text += "\n"
    final = parse_env(text)
    missing_required = sorted(
        key for key in required if not final.get(key, "").strip())
    return EnvMerge(text=text, added=added, removed=removed,
                    missing_required=missing_required)


def apply_values(text: str, values: dict[str, str]) -> str:
    """Écrit chaque valeur dans le texte : la ligne d'une clé existante est
    remplacée sur place, les nouvelles clés sont ajoutées en fin — l'ordre
    et les autres lignes (commentaires compris) sont conservés."""
    remaining = dict(values)
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        key = None
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.partition("=")[0].strip()
        if key is not None and key in remaining:
            lines.append(f"{key}={remaining.pop(key)}")
        else:
            lines.append(line)
    lines.extend(f"{key}={value}" for key, value in remaining.items())
    result = "\n".join(lines)
    return f"{result}\n" if result else ""

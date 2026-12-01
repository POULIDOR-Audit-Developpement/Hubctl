# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Manifeste des groupes atelier : état runtime ``APPS/.workshop-groups.json`` (M2a).

Second étage de l'« atelier groupé » (plan 2026-12-01-workshop-group-auto) :
trace quels ateliers ont été montés par une opération de groupe (Task 4
écrit via ``add_or_replace``) et refermés (Task 5 via ``remove_group`` /
``detach_app``). Le Hub (Task 7) lit le JSON **brut** — le schéma est pinné,
ne pas dévier d'un champ :

    {"groups": [{"root": str, "created_at": str, "mounted": [str],
                 "reused": [str], "edges": [[str, str]]}]}

Contrats :
- identifiants = **noms de dossiers** APPS/ (pas les slugs) ; ``edges`` =
  paires de slugs (telles que ``GroupPlan.edges`` de ``dependencies.py``) ;
- ``manifest_path()`` et les lectures : ``hub_state.APPS_DIR`` résolu **à
  l'appel** (jamais une constante de module) — les tests monkeypatchent ;
- tolérance : manifeste absent ou corrompu → ``[]``, jamais une exception
  (l'état du manifeste ne doit jamais casser une opération atelier) ;
- déterminisme : listes triées à l'écriture (``mounted``, ``reused``,
  ``edges``, groupes par ``root``) ; écriture atomique (``.tmp`` +
  ``os.replace``) pour ne jamais laisser un JSON à moitié écrit.

Consommateurs : Tasks 4, 5 (ce module) et 7 (JSON brut, schéma pinné) —
signatures pinnées, ne pas renommer.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from . import hub_state

MANIFEST_NAME = ".workshop-groups.json"


@dataclass
class GroupRecord:
    root: str                       # NOM DE DOSSIER (pas slug)
    created_at: str                 # ISO UTC
    mounted: list[str]              # dossiers montés par l'opération, triés
    reused: list[str]               # dossiers préexistants réutilisés, triés
    edges: list[list[str]]          # paires slugs triées (de GroupPlan.edges)


def manifest_path() -> Path:
    """Chemin du manifeste : ``hub_state.APPS_DIR / ".workshop-groups.json"``
    (résolu à l'appel pour que les tests puissent monkeypatcher APPS_DIR)."""
    return hub_state.APPS_DIR / MANIFEST_NAME


def load_groups() -> list[GroupRecord]:
    """Groupes du manifeste ; ``[]`` si absent ou corrompu (jamais d'exception)."""
    path = manifest_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [
            GroupRecord(
                root=item["root"],
                created_at=item["created_at"],
                mounted=list(item.get("mounted", [])),
                reused=list(item.get("reused", [])),
                edges=[list(edge) for edge in item.get("edges", [])],
            )
            for item in data["groups"]
        ]
    except (OSError, ValueError, KeyError, TypeError):
        # JSON cassé (ValueError), forme inattendue (KeyError/TypeError),
        # lecture impossible (OSError) → manifeste ignoré, pas d'exception.
        return []


def save_groups(groups: list[GroupRecord]) -> None:
    """Écrit le manifeste (atomique : ``.tmp`` puis ``os.replace``), listes
    triées et groupes ordonnés par ``root`` pour un fichier déterministe."""
    path = manifest_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "groups": [
            {
                "root": rec.root,
                "created_at": rec.created_at,
                "mounted": sorted(rec.mounted),
                "reused": sorted(rec.reused),
                "edges": sorted([list(edge) for edge in rec.edges]),
            }
            for rec in sorted(groups, key=lambda rec: rec.root)
        ]
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def get_group(root: str) -> GroupRecord | None:
    """Groupe d'un dossier racine ; None si absent."""
    for rec in load_groups():
        if rec.root == root:
            return rec
    return None


def add_or_replace(rec: GroupRecord) -> None:
    """Insère ``rec``, en remplaçant l'éventuel existant de même ``root``."""
    groups = [g for g in load_groups() if g.root != rec.root]
    groups.append(rec)
    save_groups(groups)


def remove_group(root: str) -> bool:
    """Supprime le groupe ``root`` ; True s'il existait, False sinon."""
    groups = load_groups()
    remaining = [g for g in groups if g.root != root]
    if len(remaining) == len(groups):
        return False
    save_groups(remaining)
    return True


def detach_app(folder: str) -> list[str]:
    """Retire ``folder`` des ``mounted`` et ``reused`` de tous les groupes ;
    purge les groupes restés vides (les deux listes vides) ; retourne les
    racines touchées, triées. Manifeste intact si le dossier n'y figure pas."""
    affected: list[str] = []
    survivors: list[GroupRecord] = []
    for rec in load_groups():
        mounted = [d for d in rec.mounted if d != folder]
        reused = [d for d in rec.reused if d != folder]
        if len(mounted) == len(rec.mounted) and len(reused) == len(rec.reused):
            survivors.append(rec)  # le dossier ne figure pas dans ce groupe
            continue
        affected.append(rec.root)
        if not mounted and not reused:
            continue  # groupe devenu vide → purgé
        rec.mounted = sorted(mounted)
        rec.reused = sorted(reused)
        survivors.append(rec)
    if affected:
        save_groups(survivors)
    return sorted(affected)


def clear_all() -> None:
    """Remet le manifeste à zéro (supprime le fichier ; OK s'il est absent)."""
    path = manifest_path()
    if path.exists():
        path.unlink()

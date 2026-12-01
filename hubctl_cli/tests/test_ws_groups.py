# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du manifeste des groupes atelier (M2a atelier groupé).

Module ``hubctl_cli.ws_groups`` : état runtime ``APPS/.workshop-groups.json``
— trace quels ateliers ont été montés par une opération de groupe (Task 4)
et refermés (Task 5) ; le Hub (Task 7) lit le JSON brut avec ce schéma
pinné, exactement :

    {"groups": [{"root": str, "created_at": str, "mounted": [str],
                 "reused": [str], "edges": [[str, str]]}]}

identifiants = noms de dossiers ; ``edges`` = paires de slugs.

Fixtures locales : ``tmp_path`` EST le APPS_DIR via
``monkeypatch.setattr(ws_groups.hub_state, "APPS_DIR", tmp_path)``
(pas de conftest, pattern ``test_dependencies.py``). Aucun docker, aucun
subprocess : pur filesystem + stdlib json.
"""
import json

import pytest

from hubctl_cli import ws_groups
from hubctl_cli.ws_groups import GroupRecord


# ── Fixture locale : tmp_path EST le APPS_DIR ────────────────────────────────


@pytest.fixture
def apps(tmp_path, monkeypatch):
    """tmp_path EST le APPS_DIR (pattern brief : monkeypatch hub_state.APPS_DIR)."""
    monkeypatch.setattr(ws_groups.hub_state, "APPS_DIR", tmp_path)
    return tmp_path


def _rec(root, *, mounted=(), reused=(), edges=(), created="2026-12-01T10:00:00+00:00"):
    """GroupRecord de test (listes déjà triées pour comparaison post-roundtrip)."""
    return GroupRecord(
        root=root,
        created_at=created,
        mounted=sorted(mounted),
        reused=sorted(reused),
        edges=sorted([list(e) for e in edges]),
    )


# ── manifest_path ────────────────────────────────────────────────────────────


def test_roundtrip(apps):
    # Chemin pinné : APPS_DIR / ".workshop-groups.json", calculé à l'appel
    assert ws_groups.manifest_path() == apps / ".workshop-groups.json"

    # Save : listes non triées en entrée → triées sur disque (déterminisme)
    rec = GroupRecord(
        root="app-dep",
        created_at="2026-12-01T10:00:00+00:00",
        mounted=["z-app", "a-app"],
        reused=["m-app"],
        edges=[["app-dep", "z-svc"], ["a-svc", "app-dep"]],
    )
    ws_groups.save_groups([rec])

    # Écriture atomique : pas de résidu .tmp après save
    assert not (apps / ".workshop-groups.json.tmp").exists()

    # Schéma JSON pinné, exactement ces 5 clés par groupe + wrapper "groups"
    raw = json.loads((apps / ".workshop-groups.json").read_text(encoding="utf-8"))
    assert set(raw.keys()) == {"groups"}
    assert len(raw["groups"]) == 1
    g = raw["groups"][0]
    assert set(g.keys()) == {"root", "created_at", "mounted", "reused", "edges"}
    assert g["root"] == "app-dep"
    assert g["mounted"] == ["a-app", "z-app"]          # trié
    assert g["reused"] == ["m-app"]
    assert g["edges"] == [["a-svc", "app-dep"], ["app-dep", "z-svc"]]  # trié

    # Load : roundtrip fidèle — les listes sont canonisées (triées) sur disque,
    # la dataclass rechargée est donc la version triée de rec
    loaded = ws_groups.load_groups()
    assert loaded == [
        GroupRecord(
            root="app-dep",
            created_at="2026-12-01T10:00:00+00:00",
            mounted=sorted(rec.mounted),
            reused=sorted(rec.reused),
            edges=sorted([list(e) for e in rec.edges]),
        )
    ]
    assert ws_groups.get_group("app-dep") == loaded[0]


def test_load_missing_returns_empty(apps):
    # Fichier absent → [] (jamais d'exception)
    assert ws_groups.load_groups() == []


def test_load_corrupt_returns_empty(apps):
    # JSON invalide → []
    (apps / ".workshop-groups.json").write_text("{oops pas du json", encoding="utf-8")
    assert ws_groups.load_groups() == []
    # JSON valide mais forme inattendue → [] aussi (jamais d'exception)
    (apps / ".workshop-groups.json").write_text('{"groups": 42}', encoding="utf-8")
    assert ws_groups.load_groups() == []


def test_add_or_replace_dedup_by_root(apps):
    ws_groups.add_or_replace(_rec("g1", mounted=["a-app"]))
    ws_groups.add_or_replace(_rec("g2", reused=["b-app"]))
    # Même root → remplace, ne duplique pas
    ws_groups.add_or_replace(_rec("g1", mounted=["c-app"]))
    groups = ws_groups.load_groups()
    assert [g.root for g in groups] == ["g1", "g2"]
    assert groups[0].mounted == ["c-app"]


def test_remove_group(apps):
    ws_groups.add_or_replace(_rec("g1", mounted=["a-app"]))
    ws_groups.add_or_replace(_rec("g2", mounted=["b-app"]))
    assert ws_groups.remove_group("g1") is True
    assert [g.root for g in ws_groups.load_groups()] == ["g2"]
    # Root absent → False, manifeste inchangé
    assert ws_groups.remove_group("g1") is False
    assert [g.root for g in ws_groups.load_groups()] == ["g2"]


def test_detach_app_updates_and_purges_empty(apps):
    ws_groups.add_or_replace(_rec("g-a", mounted=["app-a", "app-x"], reused=["app-b"]))
    ws_groups.add_or_replace(_rec("g-b", mounted=["app-x"]))               # deviendra vide
    ws_groups.add_or_replace(_rec("g-c", mounted=["app-a"], reused=["app-c"]))  # intact
    ws_groups.add_or_replace(_rec("g-d", reused=["app-x", "app-z"]))       # touché via reused

    touched = ws_groups.detach_app("app-x")

    # Racines touchées, triées : g-a (mounted), g-b (purgé), g-d (reused) ; pas g-c
    assert touched == ["g-a", "g-b", "g-d"]

    groups = {g.root: g for g in ws_groups.load_groups()}
    # g-a : app-x sorti de mounted, le reste conservé
    assert groups["g-a"].mounted == ["app-a"]
    assert groups["g-a"].reused == ["app-b"]
    # g-b : mounted ET reused vides → groupe purgé
    assert "g-b" not in groups
    # g-c : ne portait pas app-x → intact
    assert groups["g-c"].mounted == ["app-a"]
    assert groups["g-c"].reused == ["app-c"]
    # g-d : app-x sorti de reused, survit avec app-z
    assert groups["g-d"].reused == ["app-z"]
    # Dossier absent de tous les groupes → aucune racine, manifeste intact
    assert ws_groups.detach_app("app-fantome") == []
    assert set(groups) <= {g.root for g in ws_groups.load_groups()}


def test_clear_all(apps):
    ws_groups.add_or_replace(_rec("g1", mounted=["a-app"]))
    ws_groups.add_or_replace(_rec("g2", reused=["b-app"]))
    ws_groups.clear_all()
    assert ws_groups.load_groups() == []
    # Plus de résidu : le manifeste est reparti de zéro
    assert not (apps / ".workshop-groups.json").exists()
    # clear_all sur un manifeste déjà absent : pas d'exception
    ws_groups.clear_all()

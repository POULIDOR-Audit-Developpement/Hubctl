# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du graphe de dépendances disque → bulle (M1 atelier groupé).

Module ``hubctl_cli.dependencies`` : lit les ``depends.yaml`` du parc
(``APPS/<dossier>/depends.yaml`` puis ``backend/depends.yaml``) et calcule
la bulle transitive 2 directions (deps + dependents) d'une app — fondation
de l'atelier groupé (plan 2026-12-01-workshop-group-auto, Task 2).

Fixtures locales : faux ``APPS/`` dans ``tmp_path`` +
``monkeypatch.setattr(dependencies.hub_state, "APPS_DIR", tmp_path)``
(pas de conftest, pattern ``test_workshop_purge.py``). Aucun docker,
aucun subprocess : pur filesystem.
"""
import pytest

from hubctl_cli import dependencies
from hubctl_cli.dependencies import DepEdge


# ── Fixture locale : faux APPS/ ──────────────────────────────────────────────


def _make_app(
    apps,
    name: str,
    *,
    slug: str | None = None,
    depends: str | None = None,
    backend: bool = False,
):
    """Crée APPS/<name>/ (Makefile), .env optionnel (APP_SLUG=slug),
    depends.yaml optionnel (à la racine ou sous backend/)."""
    d = apps / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "Makefile").write_text("test:\n\techo ok\n", encoding="utf-8")
    if slug is not None:
        (d / ".env").write_text(f"APP_SLUG={slug}\n", encoding="utf-8")
    if depends is not None:
        target = d / "backend" if backend else d
        target.mkdir(exist_ok=True)
        (target / "depends.yaml").write_text(depends, encoding="utf-8")
    return d


@pytest.fixture
def apps(tmp_path, monkeypatch):
    """tmp_path EST le APPS_DIR (pattern brief : monkeypatch hub_state.APPS_DIR)."""
    monkeypatch.setattr(dependencies.hub_state, "APPS_DIR", tmp_path)
    return tmp_path


# ── find_depends_file / load_depends ─────────────────────────────────────────


def test_find_depends_file_backend_variant(apps):
    # Variante backend seule → trouvée (app_dir/depends.yaml puis app_dir/backend/depends.yaml)
    d = _make_app(apps, "app-b", depends="depends_on:\n  - slug: db\n", backend=True)
    assert dependencies.find_depends_file(d) == d / "backend" / "depends.yaml"
    # Priorité : le depends.yaml racine gagne s'il existe ET que la variante backend existe
    (d / "depends.yaml").write_text("depends_on: []\n", encoding="utf-8")
    assert dependencies.find_depends_file(d) == d / "depends.yaml"


@pytest.mark.parametrize("case", ["absent", "casse"])
def test_load_depends_missing_or_broken(apps, case):
    d = _make_app(apps, "app-x")
    if case == "casse":
        (d / "depends.yaml").write_text("depends_on: [ {slug: db\n", encoding="utf-8")
    # Jamais d'exception : absent comme cassé → []
    assert dependencies.load_depends(d) == []


# ── build_slug_dirs ──────────────────────────────────────────────────────────


def test_build_slug_dirs_maps_env_slug(apps):
    # Dossier dont le .env déclare APP_SLUG → clé = slug du .env
    _make_app(apps, "app-dep-v3", slug="app-dep")
    # Dossier sans .env → fallback : nom du dossier
    noenv = _make_app(apps, "canari")
    dirs = dependencies.build_slug_dirs()
    assert dirs["app-dep"] == [apps / "app-dep-v3"]
    assert dirs["canari"] == [noenv]


def test_build_slug_dirs_detects_ambiguity(apps):
    # Deux dossiers déclarant le même APP_SLUG → un slug, 2 dossiers (triés)
    d1 = _make_app(apps, "app-jumelle-a", slug="app-jumelle")
    d2 = _make_app(apps, "app-jumelle-b", slug="app-jumelle")
    dirs = dependencies.build_slug_dirs()
    assert dirs["app-jumelle"] == sorted([d1, d2])


# ── resolve_group (bulle transitive 2 directions) ────────────────────────────


def test_resolve_group_direct_contacts_no_transitive_expansion(apps):
    # Les 4 slugs existent sur disque (sinon warning fantôme + exclusion)
    for name in ("app-exemple", "app-dep", "app-cpta", "gotenberg"):
        _make_app(apps, name)
    edges = [
        DepEdge(source="app-exemple", target="app-dep"),
        DepEdge(source="app-cpta", target="app-exemple"),
        DepEdge(source="app-dep", target="gotenberg"),
    ]
    plan = dependencies.resolve_group("app-exemple", edges)
    # Contacts directs uniquement : deps directes + consommateurs directs.
    # gotenberg (dep d'un contact) est HORS bulle — pas d'expansion transitive
    assert plan.members == ["app-cpta", "app-dep", "app-exemple"]
    assert "gotenberg" not in plan.members
    # Arêtes non orientées de la bulle, dédupliquées, triées
    assert plan.edges == [
        ("app-cpta", "app-exemple"),
        ("app-dep", "app-exemple"),
    ]
    # root=app-exemple : dep directe app-dep, dependent app-cpta
    assert plan.direct_deps == ["app-dep"]
    assert plan.dependents == ["app-cpta"]
    assert plan.warnings == []


def test_resolve_group_cycle(apps):
    # Cycle A→B, B→A : visited anti-cycle, pas de boucle infinie
    _make_app(apps, "A")
    _make_app(apps, "B")
    edges = [DepEdge(source="A", target="B"), DepEdge(source="B", target="A")]
    plan = dependencies.resolve_group("A", edges)
    assert plan.members == ["A", "B"]
    assert plan.edges == [("A", "B")]


def test_resolve_group_edges_restricted_to_bubble(apps):
    """Les edges du plan ne contiennent que les paires DE LA BULLE (revue) :
    une paire étrangère D→E — D et E existant comme apps, hors bulle — n'y
    figure JAMAIS (sinon le manifeste de groupe affiche des liens étrangers),
    members inchangés ; une arête de la bulle vers un slug INCONNU reste hors
    edges. Sous sémantique contacts directs, le fantôme d'un NON-racine (B)
    ne déclenche pas de warning : seuls les contacts de la racine sont
    évalués — le filet de sécurité reste la vue ateliers (missing_deps)."""
    for name in ("A", "B", "D", "E"):
        _make_app(apps, name)
    edges = [
        DepEdge(source="A", target="B"),
        DepEdge(source="B", target="A"),
        DepEdge(source="D", target="E"),          # paire étrangère au parc
        DepEdge(source="B", target="inconnu-x"),  # dep fantôme d'un membre
    ]
    plan = dependencies.resolve_group("A", edges)
    assert plan.members == ["A", "B"]
    # AUCUNE paire avec D ou E ; pas de lien vers le fantôme non plus
    assert plan.edges == [("A", "B")]
    assert not any("inconnu-x" in w for w in plan.warnings)


def test_resolve_group_unknown_slug_warning(apps):
    # edges=None → build_edges() lit le disque ; dep sans dossier → exclu + warning
    _make_app(
        apps,
        "app-seule",
        depends="depends_on:\n  - slug: slug-fantome\n    note: service optionnel\n",
    )
    plan = dependencies.resolve_group("app-seule")
    assert "slug-fantome" not in plan.members
    assert plan.members == ["app-seule"]
    assert any("slug-fantome" in w for w in plan.warnings)


def test_resolve_group_ambiguous_slug_warning(apps):
    # Dep résolue vers un slug à 2 dossiers → membre présent + warning « ambigu »
    _make_app(apps, "proxy-a", slug="app-jumelle")
    _make_app(apps, "proxy-b", slug="app-jumelle")
    _make_app(apps, "consommateur", depends="depends_on:\n  - slug: app-jumelle\n")
    plan = dependencies.resolve_group("consommateur")
    assert "app-jumelle" in plan.members
    assert any("ambigu" in w.lower() for w in plan.warnings)


def test_resolve_group_autonomous(apps):
    # App sans deps et personne ne l'appelle → bulle solo, rien à signaler
    _make_app(apps, "app-island")
    plan = dependencies.resolve_group("app-island")
    assert plan.members == ["app-island"]
    assert plan.edges == []
    assert plan.warnings == []

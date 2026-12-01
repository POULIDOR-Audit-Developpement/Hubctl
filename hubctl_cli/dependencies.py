# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Graphe de dépendances du parc : lecture disque → bulle atelier groupée (M1).

Fondation de l'« atelier groupé » (plan 2026-12-01-workshop-group-auto) :
lit les ``depends.yaml`` des apps (``APPS/<dossier>/depends.yaml`` puis la
variante ``backend/depends.yaml``, gabarit skill app-dependencies) et calcule
la **bulle des contacts directs** d'une app — ses dépendances directes ET
ses consommateurs directs, sans expansion transitive (directive du
01/12/2026 : ne pas monter la totalité du parc pour tester une app).

Contrats :
- tolérance : ``depends.yaml`` absent ou cassé → pas de dépendance (app
  autonome), jamais une exception — réutilise ``actions._read_depends``
  (import local dans les fonctions pour éviter les cycles d'import) ;
- slug ≠ nom de dossier : le slug vient du ``APP_SLUG`` du ``.env``,
  fallback le nom du dossier (même convention que
  ``pra_restore._resolve_app_dir``) ; un slug porté par >1 dossier est
  **ambigu** (signalé, jamais bloquant) ;
- ``resolve_group`` = voisinage à 1 saut (les arêtes comptent dans les deux
  sens) ; membres et arêtes triés pour un résultat déterministe ; warnings
  non bloquants (déps fantômes exclus, slugs ambigus inclus).

Consommateurs : Task 4 (action ``atelier`` groupée) et Task 5 (fermeture
de groupe) — signatures pinnées, ne pas renommer.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import hub_state


@dataclass(frozen=True)
class DepEdge:
    source: str
    target: str
    note: str = ""      # slugs prod


@dataclass(frozen=True)
class GroupPlan:
    root: str                       # slug
    members: list[str]              # slugs triés, root inclus
    edges: list[tuple[str, str]]    # paires non orientées DE LA BULLE, triées, dédupliquées (slugs)
    direct_deps: list[str]          # slugs triés
    dependents: list[str]           # slugs triés
    warnings: list[str]             # messages FR non bloquants


def find_depends_file(app_dir: Path) -> Path | None:
    """Fichier de dépendances d'une app : ``app_dir/depends.yaml`` puis la
    variante ``app_dir/backend/depends.yaml`` (gabarit récent). None si absent."""
    for candidate in (app_dir / "depends.yaml", app_dir / "backend" / "depends.yaml"):
        if candidate.is_file():
            return candidate
    return None


def load_depends(app_dir: Path) -> list[str]:
    """Slugs des dépendances déclarées par une app ; [] si absent/cassé
    (``_read_depends`` est tolérant : jamais d'exception)."""
    from .actions import _read_depends  # import tardif (cycle d'import)

    found = find_depends_file(app_dir)
    if found is None:
        return []
    return [slug for slug, _note in _read_depends(found.parent)]


def _app_slug(d: Path) -> str:
    """Slug d'un dossier d'app : ``APP_SLUG`` du .env, fallback nom du dossier
    (même parsing ligne-à-ligne que ``pra_restore._resolve_app_dir``)."""
    env = d / ".env"
    if env.is_file():
        for line in env.read_text(errors="replace").splitlines():
            if line.startswith("APP_SLUG="):
                value = line.split("=", 1)[1].strip()
                if value:
                    return value
                break  # APP_SLUG vide → fallback nom de dossier
    return d.name


def build_slug_dirs() -> dict[str, list[Path]]:
    """slug → dossiers triés des apps installées (dossiers APPS/ avec Makefile,
    hors dossiers cachés) ; slug = APP_SLUG du .env, fallback nom de dossier.
    Un slug porté par >1 dossier est ambigu (len(liste) > 1)."""
    apps_dir = hub_state.APPS_DIR
    result: dict[str, list[Path]] = {}
    if not apps_dir.is_dir():
        return result
    for d in sorted(apps_dir.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        if not (d / "Makefile").is_file():
            continue
        result.setdefault(_app_slug(d), []).append(d)
    return {slug: sorted(dirs) for slug, dirs in result.items()}


def resolve_app_dirs(slug_or_dir: str) -> list[Path]:
    """Dossiers d'une app par slug (ou nom de dossier) : [] si inconnu ;
    len > 1 si le slug est ambigu (plusieurs dossiers candidats)."""
    return list(build_slug_dirs().get(slug_or_dir, []))


def build_edges() -> list[DepEdge]:
    """Arêtes orientées du parc (source = l'app qui dépend, note incluse),
    dédupliquées et triées par (source, note?) — parcours déterministe."""
    from .actions import _read_depends  # import tardif (cycle d'import)

    edges: list[DepEdge] = []
    seen: set[tuple[str, str, str]] = set()
    for slug, dirs in sorted(build_slug_dirs().items()):
        for d in dirs:
            found = find_depends_file(d)
            if found is None:
                continue
            for dep_slug, note in _read_depends(found.parent):
                key = (slug, dep_slug, note)
                if key in seen:  # slug ambigu : même arête portée par 2 dossiers
                    continue
                seen.add(key)
                edges.append(DepEdge(source=slug, target=dep_slug, note=note))
    return edges


def resolve_group(root: str, edges: list[DepEdge] | None = None) -> GroupPlan:
    """Bulle des **contacts directs** d'une app : ses dépendances directes et
    ses consommateurs directs — sans expansion transitive (directive du
    01/12/2026 : monter la totalité du parc pour tester une app serait
    contre-productif ; ex. réel : la bulle transitive de l'app centrale du parc = 25 ateliers,
    ses contacts directs = 4).

    ``edges=None`` → les arêtes sont lues sur le disque (``build_edges()``).
    Les slugs en contact sans aucun dossier installé sont exclus des membres
    avec un warning (dépendance fantôme) ; un slug ambigu reste membre avec
    un warning — les warnings ne sont JAMAIS bloquants. Les ``edges`` du plan
    ne contiennent que les paires **de la bulle** (les deux bouts membres) :
    jamais une paire étrangère du parc ni un lien vers un fantôme."""
    if edges is None:
        edges = build_edges()

    # Contacts directs de la racine : chaque arête incidente compte dans les
    # deux sens (déps directes + consommateurs directs). Pas de DFS : un
    # contact d'un contact n'est PAS un contact.
    direct: set[str] = set()
    for e in edges:
        if e.source == root:
            direct.add(e.target)
        if e.target == root:
            direct.add(e.source)

    # Membres triés : la racine est toujours membre ; les slugs traversés
    # sont filtrés par existence disque (fantôme → warning + exclusion).
    slug_dirs = build_slug_dirs()
    members: list[str] = []
    warnings: list[str] = []
    for slug in sorted(direct | {root}):
        if slug == root:
            members.append(slug)
            continue
        dirs = slug_dirs.get(slug, [])
        if not dirs:
            warnings.append(
                f"⚠ {slug} : dépendance fantôme (aucune app installée ne porte "
                "ce slug) — exclue du groupe")
            continue
        members.append(slug)
        if len(dirs) > 1:
            names = ", ".join(sorted(d.name for d in dirs))
            warnings.append(
                f"⚠ {slug} : slug ambigu — {len(dirs)} dossiers candidats "
                f"({names}) ; l'opération pourra demander laquelle utiliser")

    # Arêtes non orientées DE LA BULLE : restreintes aux membres effectifs du
    # groupe — une paire étrangère du parc (aucun bout dans la bulle) ou un
    # lien vers un slug fantôme (exclu des membres) ne doit jamais finir comme
    # « lien du groupe » dans le manifeste. Dédupliquées, triées ;
    # deps/dependents du root inchangés (vue d'ensemble, warnings à l'appui).
    member_set = set(members)
    undirected = sorted({(min(e.source, e.target), max(e.source, e.target))
                         for e in edges
                         if e.source in member_set and e.target in member_set})
    direct_deps = sorted({e.target for e in edges if e.source == root})
    dependents = sorted({e.source for e in edges if e.target == root})

    return GroupPlan(
        root=root,
        members=members,
        edges=undirected,
        direct_deps=direct_deps,
        dependents=dependents,
        warnings=warnings,
    )

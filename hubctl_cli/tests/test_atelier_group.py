# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du montage groupé de l'atelier (Task 4, M2b — plan 2026-12-01).

Contrats testés (spec §2, ordre pinné GROUPE → ÉTAT → CAPACITÉ → CONFIRM →
MONTAGE → ÉCHEC → MANIFEST) :
- ``_resolve_atelier_target`` : dossier exact prioritaire, sinon slug
  (APP_SLUG du .env) ; ambigu/inconnu → None avec message ;
- ``_ws_group_capacity_check`` : >= N ports API (10000-10499) + >= N ports FE
  (5200-5699) + >= N subnets libres (10.210.0/24 ×64) ; docker inconnu → refus ;
- ``_atelier_group_mount`` : rc 0 ok (monté, rien à faire, refus utilisateur
  « n » ou dry-run) / 1 échec (rollback des seuls dossiers montés par CETTE
  opération, ordre inverse) / 2 refusé (slug ambigu/inconnu, capacité,
  confirm hors TTY sans ``oui``) ; Ctrl-C en milieu de série → même rollback +
  bilan disque + KeyboardInterrupt réémise ; manifeste écrit UNIQUEMENT sur
  succès complet (jamais en dry-run) ; ateliers préexistants réutilisés,
  JAMAIS touchés ; entrée résolue comme ``_resolve_atelier_target``
  (dossier-exact prioritaire) ;
- ``action_atelier(--solo)`` : ancien chemin mono-app conservé.

Aucun docker réel : ``_create_workshop``/``_remove_workshop`` sont mockés
(l'orchestration est testée, pas leurs internes), pattern
``test_workshop_purge.py``.
"""
import builtins
import sys
from unittest import mock
from unittest.mock import patch

import pytest

from hubctl_cli import actions as actions_mod
from hubctl_cli import ws_groups


def _con():
    return mock.MagicMock()


def _make_app(apps, folder, *, slug=None, ws=False, depends=()):
    """Mini-app APPS/<folder> : Makefile + compose + .env (+ depends.yaml, + ws)."""
    d = apps / folder
    d.mkdir(parents=True, exist_ok=True)
    (d / "Makefile").write_text("test:\n\techo ok\n", encoding="utf-8")
    (d / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    env = "API_PORT=9000\nFRONTEND_PORT=4200\n"
    if slug:
        env += f"APP_SLUG={slug}\n"
    (d / ".env").write_text(env, encoding="utf-8")
    if depends:
        (d / "depends.yaml").write_text(
            "depends_on:\n" + "".join(f"  - slug: {s}\n" for s in depends),
            encoding="utf-8")
    if ws:
        (d / ".workshop.env").write_text(
            "APP_SLUG=x-ws\nAPI_PORT=10000\nFRONTEND_PORT=5200\n"
            "FRONTEND_HTTPS_PORT=5201\nWS_REF=main\nWS_COMMIT=abc\n"
            "HTTPS_ENABLED=true\nAPP_SUBNET=10.210.0.0/24\n", encoding="utf-8")
    return d


def _patch_runtime(monkeypatch, apps):
    """Patche l'état runtime : APPS_DIR tmp, docker simulé, ports vides."""
    monkeypatch.setattr(actions_mod.hub_state, "APPS_DIR", apps)
    monkeypatch.setattr(actions_mod.hub_state, "check_docker", lambda: True)
    monkeypatch.setattr(actions_mod, "_ws_used_ports", lambda: set())
    monkeypatch.setattr(actions_mod, "_ws_session_ports", set())
    monkeypatch.setattr(actions_mod, "_ws_used_subnets", lambda: set())
    monkeypatch.setattr(actions_mod, "_ws_purge_registry",
                        lambda slug, console=None: (True, "ok"))
    monkeypatch.setattr(actions_mod, "_ws_container_ids", lambda slug: [])


@pytest.fixture()
def bubble_apps(tmp_path, monkeypatch):
    """Parc minimal : app-cpta → app-exemple → app-dep (dossier app-dep-v3).

    Bulle de app-exemple = {app-cpta, app-exemple, app-dep-v3}.
    """
    apps = tmp_path / "APPS"
    apps.mkdir()
    _make_app(apps, "app-exemple", depends=["app-dep"])
    _make_app(apps, "app-dep-v3", slug="app-dep")
    _make_app(apps, "app-cpta", depends=["app-exemple"])
    _patch_runtime(monkeypatch, apps)
    with patch.object(actions_mod.utils, "run_shell", return_value=0):
        yield apps


# ── _resolve_atelier_target ──────────────────────────────────────────────────


def test_resolve_atelier_target_folder_and_slug(bubble_apps):
    """Dossier exact prioritaire ; slug APP_SLUG → dossier ; inconnu → None."""
    assert actions_mod._resolve_atelier_target("app-dep") == "app-dep-v3"
    assert actions_mod._resolve_atelier_target("app-exemple") == "app-exemple"
    assert actions_mod._resolve_atelier_target("chose-inconnue") is None


# ── _ws_group_capacity_check + refus de capacité au montage ─────────────────


def test_capacity_check_refuses(bubble_apps, monkeypatch):
    """490 ports API occupés → 10 libres : 10 ok, 11 refusé ; docker inconnu
    → refus ; montée au niveau montage : API saturée → rc 2 avant tout montage."""
    con = _con()
    monkeypatch.setattr(actions_mod, "_ws_used_ports",
                        lambda: set(range(10000, 10490)))  # 490/500 API pris
    monkeypatch.setattr(actions_mod, "_ws_used_subnets", lambda: set())
    assert actions_mod._ws_group_capacity_check(con, 10) is True
    assert actions_mod._ws_group_capacity_check(con, 11) is False

    # docker inconnu (None) → refus systématique, même à 1 app
    monkeypatch.setattr(actions_mod, "_ws_used_subnets", lambda: None)
    assert actions_mod._ws_group_capacity_check(con, 1) is False

    # Au niveau montage : 0 port API libre → rc 2, _create_workshop jamais appelé
    monkeypatch.setattr(actions_mod, "_ws_used_ports",
                        lambda: set(range(10000, 10500)))
    monkeypatch.setattr(actions_mod, "_ws_used_subnets", lambda: set())
    created = []
    monkeypatch.setattr(actions_mod, "_create_workshop",
                        lambda c, slug, dry_run=False: created.append(slug) or True)
    rc = actions_mod._atelier_group_mount(con, "app-exemple")
    assert rc == 2
    assert created == []


# ── _atelier_group_mount ─────────────────────────────────────────────────────


def test_group_mount_refuses_ambiguous_slug(bubble_apps, monkeypatch):
    """Slug porté par 2 dossiers → rc 2, jamais « premier trié »."""
    _make_app(bubble_apps, "jumeau-a", slug="app-ged")
    _make_app(bubble_apps, "jumeau-b", slug="app-ged")
    created = []
    monkeypatch.setattr(actions_mod, "_create_workshop",
                        lambda c, slug, dry_run=False: created.append(slug) or True)
    rc = actions_mod._atelier_group_mount(_con(), "app-ged")
    assert rc == 2
    assert created == []


def test_group_mount_noninteractive_refused(bubble_apps, monkeypatch):
    """stdin non-TTY sans ``oui`` → rc 2, rien de monté, aucun manifeste."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    created = []
    monkeypatch.setattr(actions_mod, "_create_workshop",
                        lambda c, slug, dry_run=False: created.append(slug) or True)
    rc = actions_mod._atelier_group_mount(_con(), "app-exemple", oui=False)
    assert rc == 2
    assert created == []
    assert not ws_groups.manifest_path().exists()


def test_group_mount_writes_manifest_and_reuses(tmp_path, monkeypatch):
    """Membre avec .workshop.env → réutilisé (JAMAIS touché), une seule création
    pour l'autre ; manifeste : mounted/reused/edges triés."""
    apps = tmp_path / "APPS"
    apps.mkdir()
    _make_app(apps, "app-exemple", depends=["app-dep"])
    _make_app(apps, "app-dep-v3", slug="app-dep", ws=True)
    _patch_runtime(monkeypatch, apps)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda *a: "o")
    created = []
    monkeypatch.setattr(actions_mod, "_create_workshop",
                        lambda c, slug, dry_run=False: created.append(slug) or True)

    rc = actions_mod._atelier_group_mount(_con(), "app-exemple")
    assert rc == 0
    assert created == ["app-exemple"]  # une seule création : app-dep réutilisé

    rec = ws_groups.get_group("app-exemple")
    assert rec is not None
    assert rec.root == "app-exemple"
    assert rec.mounted == ["app-exemple"]
    assert rec.reused == ["app-dep-v3"]
    assert rec.edges == [["app-dep", "app-exemple"]]
    assert rec.created_at  # ISO UTC tracé


def test_group_mount_rollback_on_partial_failure(bubble_apps, monkeypatch):
    """2e _create_workshop en échec → rollback du 1er monté uniquement (ordre
    inverse), rc 1, aucun manifeste écrit."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda *a: "o")
    created, removed = [], []

    def fake_create(c, slug, dry_run=False):
        created.append(slug)
        return slug != "app-dep-v3"  # app-cpta ok (1er trié), app-dep-v3 échoue (2e)

    monkeypatch.setattr(actions_mod, "_create_workshop", fake_create)
    monkeypatch.setattr(actions_mod, "_remove_workshop",
                        lambda c, slug, dry_run=False: removed.append(slug) or True)

    rc = actions_mod._atelier_group_mount(_con(), "app-exemple")
    assert rc == 1
    assert created == ["app-cpta", "app-dep-v3"]  # ordre trié, arrêt au 1er échec
    assert removed == ["app-cpta"]            # rollback du seul monté par CETTE opération
    assert not ws_groups.manifest_path().exists()  # aucun manifeste sur échec


def test_group_mount_keyboard_interrupt_rolls_back_and_bilans(bubble_apps, monkeypatch):
    """Ctrl-C en milieu de série (2e création) → même contrat que l'échec :
    rollback best-effort du 1er monté (ordre inverse), AUCUN manifeste, PLUS
    le bilan disque (vérité `.workshop.env` + rappel --close-all), puis KI
    RÉEMISE (le CLI gère déjà KeyboardInterrupt)."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda *a: "o")
    # app-dep-v3 préexistant → réutilisé et présent au bilan (vérité disque)
    (bubble_apps / "app-dep-v3" / ".workshop.env").write_text(
        "APP_SLUG=x-ws\nAPI_PORT=10000\nFRONTEND_PORT=5200\n", encoding="utf-8")
    created, removed = [], []
    outcomes = iter([True, KeyboardInterrupt()])

    def fake_create(c, slug, dry_run=False):
        created.append(slug)
        outcome = next(outcomes)
        if outcome is True:
            return True
        raise outcome  # KeyboardInterrupt (BaseException) réémise

    monkeypatch.setattr(actions_mod, "_create_workshop", fake_create)
    monkeypatch.setattr(actions_mod, "_remove_workshop",
                        lambda c, slug, dry_run=False: removed.append(slug) or True)

    con = _con()
    with pytest.raises(KeyboardInterrupt):
        actions_mod._atelier_group_mount(con, "app-exemple")
    assert created == ["app-cpta", "app-exemple"]   # arrêt net à la 2e création
    assert removed == ["app-cpta"]             # rollback du seul monté par CETTE opération
    assert not ws_groups.manifest_path().exists()  # aucun manifeste sur interruption
    printed = [str(c.args[0]) for c in con.print.call_args_list if c.args]
    assert any("Bilan disque" in p for p in printed)          # bilan affiché
    assert any("app-dep-v3" in p for p in printed)        # vérité disque (réutilisée)
    assert any("--close-all" in p for p in printed)           # mention récupération


def test_group_mount_folder_exact_wins_over_foreign_slug(bubble_apps, monkeypatch):
    """Priorité dossier-exact (même logique que _resolve_atelier_target) : un
    dossier APPS/app-dep exact gagne même si « app-dep » est AUSSI le slug
    d'une autre app (app-dep-v3) — pas de refus « ambigu » à tort. Contacts
    directs du slug app-dep : app-exemple (consommateur) uniquement."""
    _make_app(bubble_apps, "app-dep", slug="app-dep")  # dossier exact = slug d'une autre app
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda *a: "o")
    created = []
    monkeypatch.setattr(actions_mod, "_create_workshop",
                        lambda c, slug, dry_run=False: created.append(slug) or True)
    rc = actions_mod._atelier_group_mount(_con(), "app-dep")
    assert rc == 0
    assert "app-dep-v3" not in created  # jamais résolu par le slug jumeau
    assert "app-cpta" not in created  # consommateur d'app-exemple : hors bulle directe
    rec = ws_groups.get_group("app-dep")
    assert rec is not None and rec.root == "app-dep"
    assert sorted(created) == ["app-dep", "app-exemple"]


def test_group_mount_user_refusal_returns_zero(bubble_apps, monkeypatch):
    """Confirmation refusée (réponse « n ») → rc 0, _create_workshop jamais
    appelé, aucun manifeste (comportement historique, T4 carry)."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda *a: "n")
    created = []
    monkeypatch.setattr(actions_mod, "_create_workshop",
                        lambda c, slug, dry_run=False: created.append(slug) or True)
    rc = actions_mod._atelier_group_mount(_con(), "app-exemple")
    assert rc == 0
    assert created == []
    assert not ws_groups.manifest_path().exists()


def test_dry_run_mounts_nothing(bubble_apps, monkeypatch):
    """dry_run : plan affiché, rc 0, chaque appel de création en simulation
    (dry_run=True propagé), aucun rollback, aucun write disque (manifeste absent)."""
    created, removed = [], []

    def fake_create(c, slug, dry_run=False):
        created.append((slug, dry_run))
        return True

    def fake_remove(c, slug, dry_run=False):
        removed.append((slug, dry_run))
        return True

    monkeypatch.setattr(actions_mod, "_create_workshop", fake_create)
    monkeypatch.setattr(actions_mod, "_remove_workshop", fake_remove)
    rc = actions_mod._atelier_group_mount(_con(), "app-exemple", dry_run=True)
    assert rc == 0
    assert created and all(dry for _, dry in created)  # simulation seule
    assert removed == []
    assert not ws_groups.manifest_path().exists()


# ── action_atelier : --solo = ancien comportement ────────────────────────────


def test_solo_bypasses_group(bubble_apps, monkeypatch):
    """solo=True → _create_workshop direct sur la racine seule, pas de bulle,
    pas de manifeste."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    created = []
    monkeypatch.setattr(actions_mod, "_create_workshop",
                        lambda c, slug, dry_run=False: created.append(slug) or True)
    actions_mod.action_atelier(_con(), "app-exemple", solo=True)
    assert created == ["app-exemple"]  # ni app-cpta ni app-dep-v3
    assert not ws_groups.manifest_path().exists()


# ── Propagation du rc de refus jusqu'à l'exit process (fix revue round 1) ────


def test_action_atelier_group_path_returns_refusal_rc(bubble_apps, monkeypatch):
    """action_atelier, chemin création-groupe : retourne le rc du montage —
    hors-TTY sans oui → 2 (script/CI doit pouvoir distinguer un refus)."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    rc = actions_mod.action_atelier(_con(), "app-exemple")
    assert rc == 2


def test_action_atelier_group_path_returns_capacity_rc(bubble_apps, monkeypatch):
    """Refus de capacité → rc 2 remonté par action_atelier ; succès → 0."""
    monkeypatch.setattr(actions_mod, "_ws_used_ports",
                        lambda: set(range(10000, 10500)))  # 0 port API libre
    rc = actions_mod.action_atelier(_con(), "app-exemple")
    assert rc == 2

    # Succès complet (oui=True, création simulée) → rc 0
    monkeypatch.setattr(actions_mod, "_ws_used_ports", lambda: set())
    monkeypatch.setattr(actions_mod, "_create_workshop",
                        lambda c, slug, dry_run=False: True)
    rc = actions_mod.action_atelier(_con(), "app-exemple", oui=True)
    assert rc == 0


def test_dispatch_atelier_propagates_group_refusal_rc(monkeypatch):
    """Le dispatch `atelier` remonte le rc d'action_atelier tel quel (2 = refus
    montage groupe) ; None (chemins menu/--maj/--prod/--solo) → 0."""
    import hubctl_cli.__main__ as m
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "dev")
    monkeypatch.setattr(m, "action_atelier", lambda **kwargs: 2)
    assert m.main(["atelier", "shop"]) == 2


def test_dispatch_atelier_none_rc_stays_zero(monkeypatch):
    """action_atelier retournant None (menu, --maj, --prod, --solo) → exit 0,
    comportement historique inchangé."""
    import hubctl_cli.__main__ as m
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "dev")
    monkeypatch.setattr(m, "action_atelier", lambda **kwargs: None)
    assert m.main(["atelier", "shop"]) == 0


# ── _after_remove_bookkeeping (consommé par Task 5) ──────────────────────────


def test_after_remove_bookkeeping_root_closes_group(bubble_apps, monkeypatch):
    """Racine d'un groupe → _close_group (Task 5) appelée sur le dossier."""
    ws_groups.add_or_replace(ws_groups.GroupRecord(
        root="app-exemple", created_at="2026-12-01T00:00:00+00:00",
        mounted=["app-exemple"], reused=[], edges=[]))
    closed = []
    monkeypatch.setattr(actions_mod, "_close_group",
                        lambda c, folder, dry_run=False, oui=False:
                        closed.append(folder) or 0,
                        raising=False)  # défini par Task 5
    detached = ws_groups.detach_app  # espion : ne doit PAS être appelé (racine)
    monkeypatch.setattr(ws_groups, "detach_app",
                        lambda folder: detached(folder) or
                        (_ for _ in ()).throw(AssertionError("racine → pas de detach")))
    actions_mod._after_remove_bookkeeping(_con(), "app-exemple")
    assert closed == ["app-exemple"]


def test_after_remove_bookkeeping_satellite_detaches(bubble_apps, monkeypatch):
    """Satellite → detach_app le sort du manifeste, pas de fermeture de groupe."""
    ws_groups.add_or_replace(ws_groups.GroupRecord(
        root="app-exemple", created_at="2026-12-01T00:00:00+00:00",
        mounted=["app-cpta"], reused=["app-dep-v3"], edges=[]))
    monkeypatch.setattr(actions_mod, "_close_group",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("satellite → pas de fermeture de groupe")),
                        raising=False)
    actions_mod._after_remove_bookkeeping(_con(), "app-cpta")
    rec = ws_groups.get_group("app-exemple")
    assert rec is not None
    assert rec.mounted == []
    assert rec.reused == ["app-dep-v3"]

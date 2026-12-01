# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de la fermeture groupée de l'atelier (Task 5, M3 — plan 2026-12-01).

Contrats testés (spec §4, pinnés) :
- ``_close_group`` : récap AVANT fermeture (à fermer = ``mounted`` ayant encore
  ``.workshop.env`` ; ``reused`` → conservées, warning « laissées ouvertes ») ;
  idempotent (sans ``.workshop.env`` → skip) ; rc 0 fermé/rien/refus
  utilisateur / dry-run, 1 échec partiel (manifeste mis à jour : les fermées
  sortent du record, les autres y restent), 2 refusé hors TTY sans ``oui`` ;
  fermeture = ``_remove_workshop`` par app (SEUL lieu légitime du ``down -v``) ;
- ``_after_remove_bookkeeping`` : racine d'un groupe → fermeture du groupe ET
  detach des AUTRES groupes (warning) ; satellite → detach seul, jamais de
  fermeture ;
- menu choix 3 d'un satellite → detach seul ;
- ``--close-all`` : comportement inchangé + ``ws_groups.clear_all()`` (jamais
  en dry-run).

Aucun docker réel : ``_remove_workshop`` est mocké (pattern
``test_atelier_group.py`` / ``test_workshop_purge.py``).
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


def _make_app(apps, folder, *, slug=None, ws=False):
    """Mini-app APPS/<folder> : Makefile + compose + .env (+ .workshop.env)."""
    d = apps / folder
    d.mkdir(parents=True, exist_ok=True)
    (d / "Makefile").write_text("test:\n\techo ok\n", encoding="utf-8")
    (d / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    env = "API_PORT=9000\nFRONTEND_PORT=4200\n"
    if slug:
        env += f"APP_SLUG={slug}\n"
    (d / ".env").write_text(env, encoding="utf-8")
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


def _record(root, mounted=(), reused=()):
    return ws_groups.GroupRecord(root=root, created_at="2026-12-01T00:00:00+00:00",
                                 mounted=sorted(mounted), reused=sorted(reused),
                                 edges=[])


@pytest.fixture()
def group_apps(tmp_path, monkeypatch):
    """Parc minimal : shop-a + sat-b + sat-c, tous avec atelier actif."""
    apps = tmp_path / "APPS"
    apps.mkdir()
    _make_app(apps, "shop-a", ws=True)
    _make_app(apps, "sat-b", ws=True)
    _make_app(apps, "sat-c", ws=True)
    _patch_runtime(monkeypatch, apps)
    with patch.object(actions_mod.utils, "run_shell", return_value=0):
        yield apps


# ── _close_group ─────────────────────────────────────────────────────────────


def test_close_root_closes_mounted_keeps_reused(group_apps, monkeypatch):
    """Fermeture de la racine : les ``mounted`` sont fermés, le manifeste est
    nettoyé, les ``reused`` restent en atelier (jamais touchées)."""
    ws_groups.add_or_replace(_record("shop-a", mounted=["shop-a", "sat-b"],
                                     reused=["sat-c"]))
    removed = []
    monkeypatch.setattr(actions_mod, "_remove_workshop",
                        lambda c, slug, dry_run=False: removed.append(slug) or True)
    rc = actions_mod._close_group(_con(), "shop-a", oui=True)
    assert rc == 0
    assert sorted(removed) == ["sat-b", "shop-a"]
    assert ws_groups.get_group("shop-a") is None        # manifeste nettoyé
    assert actions_mod._ws_exists("sat-c")              # réutilisée intacte


def test_close_group_noninteractive_refused(group_apps, monkeypatch):
    """Hors TTY sans ``oui`` → rc 2, rien fermé, manifeste intact."""
    ws_groups.add_or_replace(_record("shop-a", mounted=["shop-a", "sat-b"],
                                     reused=["sat-c"]))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    removed = []
    monkeypatch.setattr(actions_mod, "_remove_workshop",
                        lambda c, slug, dry_run=False: removed.append(slug) or True)
    rc = actions_mod._close_group(_con(), "shop-a")
    assert rc == 2
    assert removed == []
    rec = ws_groups.get_group("shop-a")
    assert rec is not None
    assert rec.mounted == ["sat-b", "shop-a"]           # manifeste intact
    assert rec.reused == ["sat-c"]


def test_close_idempotent_after_manual_satellite_removal(group_apps, monkeypatch):
    """Satellite déjà fermé à la main (sans .workshop.env) → skip, rc 0 ;
    le record est retiré une fois tout fermé ; rappeler est un no-op."""
    ws_groups.add_or_replace(_record("shop-a", mounted=["shop-a", "sat-b"]))
    (group_apps / "sat-b" / ".workshop.env").unlink()   # fermé hors hubctl
    removed = []
    monkeypatch.setattr(actions_mod, "_remove_workshop",
                        lambda c, slug, dry_run=False: removed.append(slug) or True)
    rc = actions_mod._close_group(_con(), "shop-a", oui=True)
    assert rc == 0
    assert removed == ["shop-a"]                        # sat-b skip (idempotent)
    assert ws_groups.get_group("shop-a") is None
    # 2e passe : plus de record → rien à faire, toujours rc 0
    rc2 = actions_mod._close_group(_con(), "shop-a", oui=True)
    assert rc2 == 0
    assert removed == ["shop-a"]


def test_partial_failure_updates_manifest(group_apps, monkeypatch):
    """2 ``mounted`` (ordre trié : sat-b puis shop-a), le 2e échoue → le 1er
    (fermé) sort du record, le record est conservé avec le restant, rc 1,
    boucle continuée."""
    ws_groups.add_or_replace(_record("shop-a", mounted=["shop-a", "sat-b"]))
    removed = []

    def fake_remove(c, slug, dry_run=False):
        removed.append(slug)
        return slug != "shop-a"                         # 2e de la liste triée

    monkeypatch.setattr(actions_mod, "_remove_workshop", fake_remove)
    rc = actions_mod._close_group(_con(), "shop-a", oui=True)
    assert rc == 1
    assert removed == ["sat-b", "shop-a"]               # échec ≠ interruption
    rec = ws_groups.get_group("shop-a")
    assert rec is not None                              # record conservé
    assert rec.mounted == ["shop-a"]                    # le fermé est sorti
    assert rec.reused == []


def test_root_also_satellite_in_other_group(group_apps, monkeypatch):
    """Racine de B ET satellite de A : la fermeture de B s'exécute ET la
    racine sort du groupe A (warning « retiré du groupe »)."""
    ws_groups.add_or_replace(_record("shop-a", mounted=["shop-a", "sat-b"]))
    ws_groups.add_or_replace(_record("shop-root", mounted=["shop-root"],
                                     reused=["shop-a"]))
    # La racine vient d'être supprimée (choix 3 / --prod) → son atelier est parti.
    (group_apps / "shop-a" / ".workshop.env").unlink()
    removed = []
    monkeypatch.setattr(actions_mod, "_remove_workshop",
                        lambda c, slug, dry_run=False: removed.append(slug) or True)
    con = _con()
    actions_mod._after_remove_bookkeeping(con, "shop-a", oui=True)
    assert ws_groups.get_group("shop-a") is None        # groupe B fermé
    a = ws_groups.get_group("shop-root")
    assert a is not None
    assert a.reused == []                               # sortie du groupe A
    assert a.mounted == ["shop-root"]
    printed = " ".join(str(c.args[0]) for c in con.print.call_args_list if c.args)
    assert "retiré du groupe atelier « shop-root »" in printed


def test_satellite_removal_detaches_only(group_apps, monkeypatch):
    """Menu choix 3 sur un SATELLITE → detach seul, jamais de fermeture
    de groupe : le groupe de la racine reste intact."""
    ws_groups.add_or_replace(_record("shop-root", mounted=["shop-root", "sat-b"]))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(builtins, "input", lambda *a: "3")
    monkeypatch.setattr(actions_mod, "_remove_workshop",
                        lambda c, slug, dry_run=False: True)
    # Espion : la fermeture groupée ne doit PAS être invoquée (satellite).
    monkeypatch.setattr(actions_mod, "_close_group",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("satellite → pas de fermeture de groupe")))
    actions_mod.action_atelier(_con(), "sat-b")
    rec = ws_groups.get_group("shop-root")
    assert rec is not None                              # groupe non refermé
    assert rec.mounted == ["shop-root"]                 # sat-b sortie seule
    assert rec.reused == []


def test_close_dry_run_is_read_only(group_apps, monkeypatch):
    """dry-run : plan affiché, rien fermé, manifeste intact, rc 0 — chaque
    suppression appelée en simulation (dry_run=True propagé)."""
    ws_groups.add_or_replace(_record("shop-a", mounted=["shop-a", "sat-b"],
                                     reused=["sat-c"]))
    calls = []

    def fake_remove(c, slug, dry_run=False):
        calls.append((slug, dry_run))
        return True

    monkeypatch.setattr(actions_mod, "_remove_workshop", fake_remove)
    rc = actions_mod._close_group(_con(), "shop-a", dry_run=True)
    assert rc == 0
    assert calls and all(dry for _, dry in calls)      # simulation seule
    rec = ws_groups.get_group("shop-a")                # manifeste intact
    assert rec is not None
    assert rec.mounted == ["sat-b", "shop-a"]
    assert rec.reused == ["sat-c"]


def test_close_all_clears_manifest(group_apps, monkeypatch):
    """--close-all : tout fermé → manifeste vidé (clear_all) ; en dry-run le
    manifeste reste intact."""
    ws_groups.add_or_replace(_record("shop-a", mounted=["shop-a", "sat-b"]))
    apps = [actions_mod.hub_state.AppInfo(name=n, path=group_apps / n,
                                          version="1.0.0", git_dirty=False,
                                          size_bytes=0)
            for n in ("sat-b", "shop-a")]
    monkeypatch.setattr(actions_mod.hub_state, "get_workshop_apps", lambda: apps)
    monkeypatch.setattr(actions_mod, "_ws_read_env", lambda slug: {})
    removed = []
    monkeypatch.setattr(actions_mod, "_remove_workshop",
                        lambda c, slug, dry_run=False: removed.append(slug) or True)
    rc = actions_mod.action_atelier_close_all(_con(), oui=True)
    assert rc == 0
    assert sorted(removed) == ["sat-b", "shop-a"]
    assert not ws_groups.manifest_path().exists()       # clear_all

    # dry-run : rien de supprimé réellement, manifeste conservé
    ws_groups.add_or_replace(_record("shop-a", mounted=["shop-a", "sat-b"]))
    rc = actions_mod.action_atelier_close_all(_con(), oui=True, dry_run=True)
    assert rc == 0
    assert ws_groups.get_group("shop-a") is not None

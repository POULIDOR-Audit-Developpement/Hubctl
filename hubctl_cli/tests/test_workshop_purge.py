# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du « cycle atelier sans fantôme » : purge registre Hub + anti-zombie.

Design : docs/superpowers/specs/2026-11-28-workshop-registry-purge-design.md
(table de verdicts §0). Incident déclencheur : un atelier zombie d'une app du
parc → 3 270 × HTTP 401 ``POST /api/apps/register`` (fantôme au registre,
recréation sans credentials M2M → réinscription refusée en boucle).

Contrat :
- purge registre : FAIL-HARD à la création (hubctl refuse de créer un
  atelier sans registre propre), best-effort (WARNING) à la suppression —
  la purge ne fait JAMAIS échouer une suppression ;
- anti-zombie : ``.workshop.env`` n'est unlinké que si plus AUCUN conteneur
  du projet compose (détection par LABEL ``com.docker.compose.project``,
  jamais ``--filter name=`` : match sous-chaîne, faux positifs) ;
- ship : échec explicite si le cleanup atelier échoue (déploiement ✓ ≠
  cleanup ✗ — jamais de « ✓ Atelier supprimé » trompeur).
"""
from unittest import mock
from unittest.mock import patch

import pytest

from hubctl_cli import actions as actions_mod
from hubctl_cli.actions import _ws_purge_registry


# ── C1 : helper de purge registre (_ws_purge_registry) ──


class TestWsPurgeRegistry:
    """Pur appel ``_hub_api`` + mapping verdicts (design §0) — aucune levée.

    Verdicts : 200 → (True, "ok") ; 0 → "injoignable" ; 403 → "403-whitelist"
    (garde IP ``require_direct_entry``) ; 404 → "404-hub-ancien" (endpoint
    absent) ; tout autre code → "http-<code>".
    """

    def test_purge_200_returns_ok(self, monkeypatch):
        calls = []

        def fake_hub_api(method, path, *, token=None, body=None, timeout=30):
            calls.append((method, path, timeout))
            return 200, {"deleted": True}

        monkeypatch.setattr(actions_mod, "_hub_api", fake_hub_api)
        assert _ws_purge_registry("wstest-ws") == (True, "ok")
        assert calls == [("DELETE", "/api/apps/workshop-registry/wstest-ws", 10)]

    def test_purge_0_injoignable(self, monkeypatch):
        monkeypatch.setattr(actions_mod, "_hub_api", lambda *a, **k: (0, None))
        assert _ws_purge_registry("wstest-ws") == (False, "injoignable")

    def test_purge_403_whitelist(self, monkeypatch):
        monkeypatch.setattr(
            actions_mod, "_hub_api", lambda *a, **k: (403, {"detail": "réseau Docker uniquement"}))
        assert _ws_purge_registry("wstest-ws") == (False, "403-whitelist")

    def test_purge_404_hub_ancien(self, monkeypatch):
        monkeypatch.setattr(
            actions_mod, "_hub_api", lambda *a, **k: (404, {"detail": "Not Found"}))
        assert _ws_purge_registry("wstest-ws") == (False, "404-hub-ancien")

    def test_purge_500_verdict_http(self, monkeypatch):
        monkeypatch.setattr(
            actions_mod, "_hub_api", lambda *a, **k: (500, "Internal Server Error"))
        assert _ws_purge_registry("wstest-ws") == (False, "http-500")

    def test_purge_autre_code_genere_verdict_http(self, monkeypatch):
        # Ni 0 ni 403 ni 404 : verdict générique http-<code> (ex. 502 d'un proxy)
        monkeypatch.setattr(actions_mod, "_hub_api", lambda *a, **k: (502, None))
        assert _ws_purge_registry("wstest-ws") == (False, "http-502")


# ── Patterns partagés (git RÉEL en tmp_path, docker SIMULÉ — cf.
#    test_workshop_e2e.py : rev-parse vérifiable, aucun conteneur lancé) ──

import subprocess as _subprocess_module
from pathlib import Path


def _git(app: Path, *args: str) -> _subprocess_module.CompletedProcess:
    return _subprocess_module.run(["git", "-C", str(app), *args],
                                  capture_output=True, text=True, timeout=15)


@pytest.fixture()
def git_app(tmp_path):
    """Mini-repo git APPS/wstest cloné depuis un bare origin (1 commit)."""
    apps = tmp_path / "APPS"
    app = apps / "wstest"
    app.mkdir(parents=True)
    (app / "docker-compose.yml").write_text("services: {}\n")
    (app / ".env").write_text("API_PORT=9000\nFRONTEND_PORT=4200\n")
    _git(app, "init", "-q", "-b", "main")
    _git(app, "config", "user.email", "test@example.com")
    _git(app, "config", "user.name", "test")
    (app / "f.txt").write_text("v1\n")
    _git(app, "add", "-A")
    _git(app, "commit", "-qm", "v1")
    origin = apps / "origin.git"
    _subprocess_module.run(["git", "clone", "-q", "--bare", str(app), str(origin)],
                           capture_output=True, timeout=15)
    _git(app, "remote", "add", "origin", str(origin))
    _git(app, "fetch", "-q", "origin")
    _git(app, "branch", "--set-upstream-to=origin/main", "main")
    return app


def _ws_setup(git_app: Path, monkeypatch):
    """Prépare .workshop.env + patche hub_state.APPS_DIR vers le tmp_path."""
    (git_app / ".workshop.env").write_text(
        "APP_SLUG=wstest-ws\nAPI_PORT=10000\nFRONTEND_PORT=5200\n"
        "FRONTEND_HTTPS_PORT=5201\nWS_REF=main\nWS_COMMIT="
        + _git(git_app, "rev-parse", "HEAD").stdout.strip() + "\n"
    )
    monkeypatch.setattr(actions_mod.hub_state, "APPS_DIR", git_app.parent)
    monkeypatch.setattr(actions_mod.hub_state, "check_docker", lambda: True)


# ── C2 : _remove_workshop — anti-zombie + purge registre best-effort ──

from hubctl_cli.actions import _remove_workshop


class TestRemoveWorkshopPurge:
    """Suppression d'atelier : purge registre (best-effort, JAMAIS bloquante).

    Ordre : down -v → garde anti-zombie → unlink .workshop.env → purge fiche
    Hub. Un verdict de purge non-200 dégrade en WARNING avec les deux remèdes
    (purge auto à la prochaine création / suppression via UI Hub) mais la
    suppression locale reste un succès (l'atelier est déjà détruit).
    """

    def test_remove_purges_registry_on_success(self, git_app, monkeypatch):
        _ws_setup(git_app, monkeypatch)
        purge_calls = []
        monkeypatch.setattr(
            actions_mod, "_ws_purge_registry",
            lambda ws, console=None: purge_calls.append(ws) or (True, "ok"))
        monkeypatch.setattr(actions_mod, "_ws_container_ids", lambda ws: [])
        with patch.object(actions_mod.utils, "run_shell", return_value=0) as rs:
            assert _remove_workshop(None, "wstest") is True
        # purge appelée avec le ws_slug du projet compose
        assert purge_calls == ["wstest-ws"]
        # unlink fait : plus de .workshop.env
        assert not (git_app / ".workshop.env").exists()
        # le down -v est bien passé avant
        downs = [c.args[0] for c in rs.call_args_list
                 if c.args and c.args[0][:2] == ["docker", "compose"] and "down" in c.args[0]]
        assert downs and all("-v" in d for d in downs)

    def test_remove_warns_but_succeeds_when_hub_unreachable(self, git_app, monkeypatch):
        from rich.console import Console
        _ws_setup(git_app, monkeypatch)
        monkeypatch.setattr(
            actions_mod, "_ws_purge_registry",
            lambda ws, console=None: (False, "injoignable"))
        monkeypatch.setattr(actions_mod, "_ws_container_ids", lambda ws: [])
        con = Console(record=True, width=140)
        with patch.object(actions_mod.utils, "run_shell", return_value=0):
            assert _remove_workshop(con, "wstest") is True
        # WARNING avec le remède « prochaine création » (design §0)
        assert "prochaine création" in con.export_text()
        # unlink fait malgré tout : la purge ne fait JAMAIS échouer
        assert not (git_app / ".workshop.env").exists()

    def test_remove_refuses_unlink_when_containers_remain(self, git_app, monkeypatch):
        """Anti-zombie : conteneurs subsistants après down -v + stop → PAS
        d'unlink (le marqueur reste la vérité : l'atelier reste gérable),
        purge jamais appelée, retour False."""
        _ws_setup(git_app, monkeypatch)
        purge_calls = []
        monkeypatch.setattr(
            actions_mod, "_ws_purge_registry",
            lambda ws, console=None: purge_calls.append(ws) or (True, "ok"))
        monkeypatch.setattr(actions_mod, "_ws_container_ids", lambda ws: ["abc123"])
        with patch.object(actions_mod.utils, "run_shell", return_value=0) as rs:
            assert _remove_workshop(None, "wstest") is False
        # unlink NON exécuté
        assert (git_app / ".workshop.env").exists()
        # tentative de stop UNIQUEMENT (pas d'unlink → pas de purge)
        stops = [c.args[0] for c in rs.call_args_list
                 if c.args and c.args[0][:2] == ["docker", "stop"]]
        assert stops == [["docker", "stop", "abc123"]]
        assert purge_calls == []

    def test_remove_zombie_filter_uses_compose_label(self, git_app, monkeypatch):
        """Détection zombie par LABEL compose — JAMAIS ``--filter name=``
        (match sous-chaîne : un projet frère contenant le slug en sous-chaîne
        bloquerait la suppression à tort)."""
        _ws_setup(git_app, monkeypatch)
        monkeypatch.setattr(
            actions_mod, "_ws_purge_registry", lambda ws, console=None: (True, "ok"))
        cmds = []

        def fake_run(cmd, *a, **k):
            cmds.append(list(cmd))
            return mock.Mock(returncode=0, stdout="")

        monkeypatch.setattr(actions_mod.subprocess, "run", fake_run)
        with patch.object(actions_mod.utils, "run_shell", return_value=0):
            assert _remove_workshop(None, "wstest") is True
        detections = [c for c in cmds if c[:2] == ["docker", "ps"]]
        assert detections, "aucune détection de conteneurs restants"
        for c in detections:
            assert "label=com.docker.compose.project=wstest-ws" in c
            assert "-a" in c  # y compris les conteneurs arrêtés
            assert not ("--filter" in c and any(x.startswith("name=") for x in c)), c


# ── C3 : _create_workshop — purge fail-hard du fantôme en tête ──

from hubctl_cli.actions import _create_workshop


_real_subprocess_run = _subprocess_module.run

_real_run_shell = actions_mod.utils.run_shell


def _docker_ok(cmd, **kwargs):
    """run_shell side-effect : docker simulé OK, git réellement exécuté."""
    if cmd[:1] == ["docker"]:
        return 0
    return _real_run_shell(cmd, **kwargs)


def _sub_docker_ok(cmd, *args, **kwargs):
    """subprocess.run side-effect : docker simulé (aucun volume réel), git réel."""
    if cmd[:1] == ["docker"]:
        return mock.Mock(returncode=0)
    return _real_subprocess_run(cmd, *args, **kwargs)


class TestCreateWorkshopPurgeFailHard:
    """Création d'atelier : purge idempotente du fantôme registre AVANT
    l'allocation/up, verdicts fail-hard (design §0) — créer un atelier sans
    registre propre reproduirait l'incident 401 (réinscription en boucle).
    """

    def _setup_create(self, git_app, monkeypatch):
        monkeypatch.setattr(actions_mod.hub_state, "APPS_DIR", git_app.parent)
        monkeypatch.setattr(actions_mod.hub_state, "check_docker", lambda: True)

    def test_create_failhard_when_purge_injoignable(self, git_app, monkeypatch):
        self._setup_create(git_app, monkeypatch)
        monkeypatch.setattr(actions_mod, "_hub_api", lambda *a, **k: (0, None))
        # downstream patché : en état rouge (purge absente) le chemin « succès »
        # reste rapide et hermétique ; en état vert ce code est inatteint.
        with patch.object(actions_mod.utils, "run_shell", return_value=0) as rs, \
             patch.object(actions_mod, "_find_free_port", side_effect=[10000, 5200]) as fp, \
             patch.object(actions_mod, "_find_free_subnet", return_value="10.210.0.0/24"), \
             patch.object(actions_mod, "_ws_used_subnets", return_value=set()), \
             patch.object(actions_mod, "_health_check", return_value=True), \
             patch.object(actions_mod.subprocess, "run", side_effect=_sub_docker_ok):
            assert _create_workshop(None, "wstest") is False
        # AUCUN run_shell (compose/volume) après le refus : rien n'a démarré
        rs.assert_not_called()
        # l'allocation n'a pas non plus eu lieu (refus avant tout effet de bord)
        fp.assert_not_called()
        assert not (git_app / ".workshop.env").exists()

    def test_create_failhard_403_message_whitelist(self, git_app, monkeypatch):
        """403 = garde IP : le message doit nommer APP_WHITELIST_NETWORKS."""
        from rich.console import Console
        self._setup_create(git_app, monkeypatch)
        monkeypatch.setattr(
            actions_mod, "_hub_api", lambda *a, **k: (403, {"detail": "réseau Docker uniquement"}))
        con = Console(record=True, width=140)
        with patch.object(actions_mod.utils, "run_shell", return_value=0) as rs, \
             patch.object(actions_mod, "_health_check", return_value=True), \
             patch.object(actions_mod.subprocess, "run", side_effect=_sub_docker_ok):
            assert _create_workshop(con, "wstest") is False
        assert "APP_WHITELIST_NETWORKS" in con.export_text()
        rs.assert_not_called()

    def test_create_failhard_404_message_hub_ancien(self, git_app, monkeypatch):
        """404 = Hub sans l'endpoint (version skew) : refus + « mettre à jour »."""
        from rich.console import Console
        self._setup_create(git_app, monkeypatch)
        monkeypatch.setattr(
            actions_mod, "_hub_api", lambda *a, **k: (404, {"detail": "Not Found"}))
        con = Console(record=True, width=140)
        with patch.object(actions_mod.utils, "run_shell", return_value=0) as rs, \
             patch.object(actions_mod, "_health_check", return_value=True), \
             patch.object(actions_mod.subprocess, "run", side_effect=_sub_docker_ok):
            assert _create_workshop(con, "wstest") is False
        text = con.export_text()
        assert "mettre à jour" in text and "HUB_base" in text
        rs.assert_not_called()

    def test_create_ok_with_ghost_purged(self, git_app, monkeypatch):
        """Fantôme purgé (200 deleted=true) → la création continue, log
        « purge fantôme » affiché."""
        from rich.console import Console
        self._setup_create(git_app, monkeypatch)
        monkeypatch.setattr(
            actions_mod, "_hub_api", lambda *a, **k: (200, {"deleted": True}))
        con = Console(record=True, width=140)
        with patch.object(actions_mod, "_find_free_port", side_effect=[10000, 5200]), \
             patch.object(actions_mod, "_find_free_subnet", return_value="10.210.0.0/24"), \
             patch.object(actions_mod, "_ws_used_subnets", return_value=set()), \
             patch.object(actions_mod.utils, "run_shell", return_value=0), \
             patch.object(actions_mod, "_health_check", return_value=True), \
             patch.object(actions_mod.subprocess, "run", side_effect=_sub_docker_ok):
            assert _create_workshop(con, "wstest") is True
        assert "purge fantôme" in con.export_text()
        assert (git_app / ".workshop.env").exists()

    def test_create_dry_run_ne_purge_pas(self, git_app, monkeypatch):
        """--dry-run : aucun effet de bord — la purge (DELETE réel) est skipée."""
        self._setup_create(git_app, monkeypatch)
        purge_calls = []
        monkeypatch.setattr(
            actions_mod, "_ws_purge_registry",
            lambda ws, console=None: purge_calls.append(ws) or (True, "ok"))
        with patch.object(actions_mod.utils, "run_shell", return_value=0), \
             patch.object(actions_mod, "_find_free_port", side_effect=[10000, 5200]), \
             patch.object(actions_mod, "_find_free_subnet", return_value="10.210.0.0/24"), \
             patch.object(actions_mod, "_ws_used_subnets", return_value=set()):
            assert _create_workshop(None, "wstest", dry_run=True) is True
        assert purge_calls == []


# ── C4 : _ship_workshop — échec explicite si cleanup atelier échoué ──

from hubctl_cli.actions import _ship_workshop


class TestShipCleanupFailure:
    """Déploiement prod réussi ≠ cleanup atelier réussi : jamais un
    « ✓ Atelier supprimé » trompeur (anti-goal « suppression silencieusement
    partielle »). ``--close-all`` compte déjà les False — inchangé.
    """

    def test_ship_fails_explicitly_when_remove_fails(self, git_app, monkeypatch):
        from rich.console import Console
        _ws_setup(git_app, monkeypatch)
        con = Console(record=True, width=140)
        with patch.object(actions_mod.utils, "run_shell", side_effect=_docker_ok), \
             patch.object(actions_mod, "app_make", return_value=0), \
             patch.object(actions_mod, "_health_check", return_value=True), \
             patch.object(actions_mod, "_remove_workshop", return_value=False) as rw:
            assert _ship_workshop(con, "wstest") is False
        rw.assert_called_once()
        text = con.export_text()
        assert "déployée" in text  # bilan : prod déployée ✓
        assert "suppression d'atelier incomplète" in text
        assert "atelier conservé pour diagnostic" in text
        # jamais le succès trompeur
        assert "✓ Atelier « wstest-ws » supprimé" not in text
        # le marqueur reste la vérité (remove a refusé l'unlink)
        assert (git_app / ".workshop.env").exists()

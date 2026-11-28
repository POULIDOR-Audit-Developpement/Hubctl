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

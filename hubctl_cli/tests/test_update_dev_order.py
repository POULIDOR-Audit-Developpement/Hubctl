# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests Task 4 (plan unification updates) : ordre all et mode explicite.

- `update all` : le Hub est bloquant — s'il échoue (moteur, livraison 1),
  les apps ne sont jamais soumises (elles dépendent du Hub pour le M2M).
- La mise à jour passe entièrement par le moteur depuis la livraison 2 :
  plus aucun chemin in-process, ni pour le Hub ni pour les apps.
"""
import pytest
from rich.console import Console

from hubctl_cli import actions

HUB_SHA = "b" * 40


@pytest.fixture(autouse=True)
def _no_real_engine(monkeypatch):
    """Aucun test de ce fichier ne parle à un démon réel, à Docker ni au parc
    vivant : la découverte du démon et l'exécuteur du moteur lèvent (le parc
    de développement peut avoir un démon vivant — jamais touché)."""
    from hubctl_cli import engine_client, engine_proc

    def fail(*_a, **_k):
        raise AssertionError("rien de réel dans les tests — substituez un espion")

    monkeypatch.setattr(engine_client, "connect", fail)
    monkeypatch.setattr(engine_proc, "run", fail)
    monkeypatch.setattr(engine_proc, "probe_json", fail)


def test_no_real_engine_guard_is_active(monkeypatch, tmp_path):
    """La garde autouse de ce fichier est en place : sans substitution, un
    appel réel à la découverte du démon ou à l'exécuteur du moteur lève —
    jamais le démon vivant du parc de développement (jeton lisible sur
    disque), jamais Docker.

    Le test reste inoffensif si la garde manquait : la découverte s'arrête
    avant toute sonde (``resolve_base_url`` ne renvoie aucun candidat) et la
    commande est ``true``."""
    from hubctl_cli import engine_client, engine_proc

    monkeypatch.setattr(engine_client, "resolve_base_url", lambda **_kw: None)
    with pytest.raises(AssertionError, match="rien de réel"):
        engine_client.connect()
    with pytest.raises(AssertionError, match="rien de réel"):
        engine_proc.run(["true"], log_path=tmp_path / "run.log")


def test_update_all_hub_failure_blocks_apps(monkeypatch):
    """`update all` : hub en échec (moteur, tâche 15) → les apps ne sont
    jamais soumises au moteur (elles dépendent du Hub pour le M2M)."""
    submitted: list[str] = []

    def fake_engine(console, *, dry_run=False, yes=False, **kw):
        return 1  # la mise à jour du hub échoue côté moteur

    monkeypatch.setattr(actions, "action_update_hub_via_engine", fake_engine)
    # les apps gérées du scan d'adoption (le joker « * » / « all »)
    monkeypatch.setattr(actions, "managed_app_slugs", lambda: ["a", "b"])
    monkeypatch.setattr(actions, "disk_guard", lambda con=None: True)
    monkeypatch.setattr(actions, "_ensure_jwt_keys", lambda *a, **k: None)

    def spy_app(con, slug, **kw):
        submitted.append(slug)
        return 0
    monkeypatch.setattr(actions, "action_update_app_via_engine", spy_app)

    rc = actions.action_update(console=Console(), targets=["*"])
    assert rc == 1
    assert submitted == [], "les apps ne doivent pas être mises à jour"


def test_update_mode_defaults_to_prod_without_explicit_flags(monkeypatch):
    """I4 : sans --dev/--prod/HUBCTL_MODE, update est PROD — jamais
    l'auto-détection atelier (un .workshop.env ne doit pas basculer le hub)."""
    from hubctl_cli import __main__ as m

    args = m.build_parser().parse_args(["update", "hub"])
    monkeypatch.delenv("HUBCTL_MODE", raising=False)
    assert m._update_mode(args) == "prod"

    monkeypatch.setenv("HUBCTL_MODE", "dev")
    assert m._update_mode(args) == "dev"
    monkeypatch.delenv("HUBCTL_MODE", raising=False)

    args_dev = m.build_parser().parse_args(["--dev", "update", "hub"])
    assert m._update_mode(args_dev) == "dev"
    args_prod = m.build_parser().parse_args(["--prod", "update", "hub"])
    assert m._update_mode(args_prod) == "prod"

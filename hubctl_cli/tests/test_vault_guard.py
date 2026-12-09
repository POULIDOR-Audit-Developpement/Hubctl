# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""La garde « aucun coffre réel » de la suite (``conftest.py``).

Sur un checkout de développement, ``hubctl_cli/vault/`` contient le VRAI
``parc.vault.enc``, sa clé ``parc.vault.key`` et ``pra_location.json``. Un
code de production qui lit ``hub_state.vault_path()`` depuis un test y
trouverait un coffre DÉVERROUILLABLE : la sauvegarde écrirait le vrai coffre,
puis le répliquerait vers l'emplacement PRA. La garde autouse renvoie donc le
dossier du coffre sous la racine temporaire de pytest, sauf pour les tests
marqués ``real_vault_path`` (la résolution réelle, ``test_vault_path``).
"""
import pytest

from hubctl_cli import hub_state, pra_config

# La résolution RÉELLE, saisie à l'import (avant toute fixture) : c'est elle
# que la garde remplace — et que le marqueur conserve.
_REAL_VAULT_DIR = hub_state.vault_dir
_REAL_VAULT_PATH = hub_state.vault_path


def test_no_real_vault_guard_is_active(tmp_path_factory):
    """Hors marqueur, le dossier du coffre que voient les tests vit sous la
    racine temporaire de pytest et AUCUN coffre n'y existe : ni déverrouillable,
    ni écrivable, et aucune config PRA n'y est lue."""
    base = tmp_path_factory.getbasetemp().resolve()
    coffre = hub_state.vault_dir()
    assert coffre.is_relative_to(base)
    assert hub_state.vault_path() == coffre / "parc.vault.enc"
    assert not hub_state.vault_path().exists()
    assert pra_config.load_config() is None
    assert hub_state.vault_dir is not _REAL_VAULT_DIR


def test_no_real_vault_guard_keeps_vault_path_deriving_from_vault_dir(tmp_path, monkeypatch):
    """Seule ``vault_dir`` est remplacée : ``vault_path`` reste celle du
    paquet et en dérive. Un test qui repoint ``vault_dir`` vers son coffre
    (celui de ``test_pra_replicate``) retrouve les DEUX chemins cohérents —
    remplacer aussi ``vault_path`` désolidarisait le coffre de la
    réplication PRA, qui lit ``vault_path`` et sa config dans ``vault_dir``."""
    monkeypatch.setattr(hub_state, "vault_dir", lambda *a, **k: tmp_path / "vault")
    assert hub_state.vault_path() == tmp_path / "vault" / "parc.vault.enc"
    assert pra_config.config_path() == tmp_path / "vault" / "pra_location.json"


@pytest.mark.real_vault_path
def test_marker_real_vault_path_keeps_the_real_resolution():
    """Le marqueur retire la garde pour le test : les fonctions de résolution
    du paquet s'appliquent, telles quelles."""
    assert hub_state.vault_dir is _REAL_VAULT_DIR
    assert hub_state.vault_path is _REAL_VAULT_PATH

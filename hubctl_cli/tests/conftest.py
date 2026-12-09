# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Gardes communes à la suite de ``hubctl_cli/tests``.

**Aucun test n'atteint jamais le coffre réel du poste.** Sur un checkout de
développement, ``hubctl_cli/vault/`` contient le VRAI ``parc.vault.enc``, sa
clé ``parc.vault.key`` et ``pra_location.json`` : un code de production qui
lit ``hub_state.vault_path()`` depuis un test y trouverait un coffre
DÉVERROUILLABLE — une sauvegarde écrirait le vrai coffre, puis le
répliquerait vers l'emplacement PRA (``pra_config`` lit sa config dans le
même dossier). Depuis la livraison 3 (tâche 1), le JOB d'installation
synchronise le coffre : tout test qui mène une installation à son verdict
passe par là.

La garde que les tests du coffre posaient chacun (``vault_dir`` hermétique :
``test_atelier_serve``, ``test_pra_replicate``, ``test_pra_config``…) est
donc ici un réflexe par défaut : ``hub_state.vault_dir`` désigne un dossier
sous la racine temporaire de pytest, où aucun coffre n'existe. Seule cette
fonction est remplacée — ``hub_state.vault_path`` reste celle du paquet et en
dérive, comme en production ; un test qui repoint ``vault_dir`` (ou
``vault_path``) vers le sien garde donc la cohérence des deux. Un test qui a
besoin d'un coffre en crée un réel sous ``tmp_path``.

Marqueur :attr:`REAL_VAULT_MARKER` (``real_vault_path``) : le test éprouve la
résolution RÉELLE du chemin du coffre (``test_vault_path``) — la garde ne
s'applique pas à lui.
"""
import pytest

from hubctl_cli import hub_state

REAL_VAULT_MARKER = "real_vault_path"


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        f"{REAL_VAULT_MARKER} : le test éprouve la résolution RÉELLE du chemin "
        "du coffre — la garde « aucun coffre réel » ne s'applique pas à lui.")


@pytest.fixture(autouse=True)
def _no_real_vault(request, monkeypatch, tmp_path_factory):
    """Le dossier du coffre que voient les tests vit sous la racine temporaire
    de pytest, et aucun coffre n'y existe — jamais celui du poste, jamais sa
    config PRA."""
    if request.node.get_closest_marker(REAL_VAULT_MARKER) is not None:
        return None
    coffre = tmp_path_factory.mktemp("coffre-absent")
    monkeypatch.setattr(hub_state, "vault_dir", lambda *a, **k: coffre)
    return coffre

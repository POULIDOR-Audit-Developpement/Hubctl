# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de la commande ``hubctl uninstall`` (plan uninstall-clean, Task 2).

Contrats verrouillés : subparser + drapeaux (``--yes``/``--units``/
``--state``/``--shell``/``--force``), ``--dry-run`` GLOBALE (même convention
argparse que ``test_dry_run_global_option_contract`` : avant le subcommand,
rien exécuté), exit codes (1 = refus garde conteneurs, 0 = hôte propre /
« rien à faire »).

Hôte factice via environnement (``HOME``, ``HUBCTL_UNITS_DIR``,
``HUBCTL_STATE_DIR`` — jamais le vrai home) ; la sonde docker est
monkeypatchée (lecture seule, déterministe — le Hub de la machine de dev
ne doit jamais influencer un test).
"""

import pytest
from rich.console import Console

from hubctl_cli import actions, uninstall
from hubctl_cli.tests.test_uninstall import BASHRC_COMPLET


def _isolate_host(tmp_path, monkeypatch) -> tuple:
    """Hôte factice isolé par env : home/units/state en tmp, sonde docker
    → False (hôte sans conteneur hub-). → (home, units_dir, state_dir)."""
    home = tmp_path / "home"
    home.mkdir()
    units_dir = tmp_path / "units"
    units_dir.mkdir()
    state_dir = tmp_path / "hubctl-state"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HUBCTL_UNITS_DIR", str(units_dir))
    monkeypatch.setenv("HUBCTL_STATE_DIR", str(state_dir))
    monkeypatch.setattr(uninstall, "_docker_ps_running", lambda: False)
    return home, units_dir, state_dir


# ── Contrat argparse ─────────────────────────────────────────────────────────


def test_uninstall_dispatch_exists(capsys):
    """Le subparser ``uninstall`` existe avec ses drapeaux, et
    ``action_uninstall`` est branchée côté actions."""
    from hubctl_cli.__main__ import build_parser

    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["uninstall", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--yes", "--units", "--state", "--shell", "--force"):
        assert flag in out, f"drapeau manquant : {flag}"

    # aucun drapeau de niveau → les 3 niveaux (défauts False)
    args = build_parser().parse_args(["uninstall"])
    assert args.uninstall_yes is False
    assert args.uninstall_force is False
    assert args.uninstall_units is False
    assert args.uninstall_state is False
    assert args.uninstall_shell is False

    assert callable(actions.action_uninstall)


def test_uninstall_dry_run_global_contract(tmp_path, monkeypatch):
    """``--dry-run`` est une option GLOBALE : elle PRÉCÈDE le subcommand
    « uninstall » ; l'ordre inverse est refusé (SystemExit 2).
    Comportement : hôte sale + dry-run → RIEN n'est exécuté."""
    from hubctl_cli.__main__ import build_parser

    args = build_parser().parse_args(["--dry-run", "uninstall"])
    assert args.global_dry_run is True
    assert args.command == "uninstall"

    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["uninstall", "--dry-run"])
    assert exc.value.code == 2  # usage + « unrecognized arguments »

    # comportement : un hôte sale reste intégralement intact après un dry-run
    home, units_dir, state_dir = _isolate_host(tmp_path, monkeypatch)
    unit = units_dir / "hubctl-atelier.service"
    unit.write_text("[Unit]\n", encoding="utf-8")
    state_dir.mkdir()
    (state_dir / "update_state.json").write_text("{}\n", encoding="utf-8")
    (home / ".bashrc").write_text(BASHRC_COMPLET, encoding="utf-8")
    pdir = home / ".config" / "poulidor"
    pdir.mkdir(parents=True)
    (pdir / "parc.sh").write_text("# marker\n", encoding="utf-8")

    rc = actions.action_uninstall(console=Console(width=200), parc_root=tmp_path,
                                  dry_run=True)
    assert rc == 0
    assert unit.exists(), "--dry-run ne supprime pas les unités"
    assert (state_dir / "update_state.json").exists(), \
        "--dry-run ne supprime pas l'état"
    assert (home / ".bashrc").read_text(encoding="utf-8") == BASHRC_COMPLET, \
        "--dry-run ne touche pas le bashrc"
    assert (pdir / "parc.sh").exists(), "--dry-run ne supprime pas le marker"


# ── Exit codes ───────────────────────────────────────────────────────────────


def test_uninstall_exit_1_on_refusal(tmp_path, monkeypatch):
    """Garde levée (conteneurs Hub actifs) → exit 1, et rien n'est touché :
    aucune unité supprimée. (Le pinning « la garde refuse AVANT toute
    confirmation » est verrouillé au niveau moteur par
    ``test_yes_skips_confirm_but_not_guards``.)"""
    home, units_dir, _state_dir = _isolate_host(tmp_path, monkeypatch)
    monkeypatch.setattr(uninstall, "_docker_ps_running", lambda: True)
    unit = units_dir / "hubctl-atelier.service"
    unit.write_text("[Unit]\n", encoding="utf-8")

    rc = actions.action_uninstall(console=Console(width=200), parc_root=tmp_path)
    assert rc == 1
    assert unit.exists(), "refus → aucune unité supprimée"


def test_uninstall_exit_0_clean_host(tmp_path, monkeypatch, capsys):
    """Hôte déjà propre (aucune unité, état absent, pas de marker) → exit 0
    et rapport « rien à faire », sans aucune confirmation."""
    _home, _units_dir, _state_dir = _isolate_host(tmp_path, monkeypatch)
    (tmp_path / "home" / ".bashrc").write_text("echo perso\n", encoding="utf-8")

    rc = actions.action_uninstall(console=Console(width=200), parc_root=tmp_path)
    assert rc == 0
    out = capsys.readouterr().out
    assert "rien à faire" in out

def test_action_uninstall_cancelled_rc_1(monkeypatch, capsys):
    """Review #1 : « annulé » n'est pas un succès — rc 1 (aligné sur app remove)."""
    fake = {"shell": {"applied": False, "cancelled": True,
                      "detail": "annulé — marker shell conservé", "cmds": []}}
    monkeypatch.setattr(uninstall, "run_uninstall", lambda *a, **k: fake)
    rc = actions.action_uninstall(console=None, assume_yes=False)
    assert rc == 1


def test_action_uninstall_failed_flag_rc_1(monkeypatch):
    """Review #2 : le rc doit lire le flag structuré « failed », pas un
    préfixe de wording (« échec … »)."""
    fake = {"units": {"applied": False, "failed": True,
                      "detail": "systemctl indisponible", "cmds": [["sudo", "systemctl", "daemon-reload"]]}}
    monkeypatch.setattr(uninstall, "run_uninstall", lambda *a, **k: fake)
    rc = actions.action_uninstall(console=None, assume_yes=True)
    assert rc == 1

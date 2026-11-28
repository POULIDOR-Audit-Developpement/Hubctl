# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests du moteur de désinstallation ``uninstall`` (plan uninstall-clean, T1).

Contrats verrouillés (Review Focus) :

- **jamais** les périmètres volumes/DB docker : aucune commande ``docker``,
  ``down``, ``volume``, ``daemon.json`` dans les cmds générées
  (``_assert_no_forbidden_cmds`` sur chaque capture) ;
- **refus** si conteneurs Hub actifs (sonde ``docker ps`` capturée → True)
  sans ``--force`` ; avec ``--force`` → appliqué ;
- **bashrc chirurgical** : seules les lignes contenant ``poulidor/parc.sh``
  ET leur ligne commentaire ``# POULIDOR — sourcing portable`` sont retirées ;
- **idempotence** : 2e run → ``applied`` False + « rien à faire ».

Aucun mock sur les chemins critiques : l'exécutant est injecté
(``run_cmds``) et capture les commandes — rien n'est exécuté pour de vrai,
la sonde docker est capturée par le même contrat d'injection.
"""

from pathlib import Path

import pytest

from hubctl_cli import uninstall

# Le bashrc tel que le pose ``actions._install_shell_marker`` : 6 lignes
# dont les 2 lignes du marker (commentaire + sourcing).
BASHRC_COMPLET = (
    "# ~/.bashrc perso\n"
    "export EDITOR=vim\n"
    "# POULIDOR — sourcing portable (auto-installé par hubctl init)\n"
    "[ -f ~/.config/poulidor/parc.sh ] && source ~/.config/poulidor/parc.sh\n"
    "alias ll='ls -la'\n"
    "# fin du bashrc\n"
)
# Après retrait chirurgical : exactement les 4 lignes non-marker.
BASHRC_NETTOYE = (
    "# ~/.bashrc perso\n"
    "export EDITOR=vim\n"
    "alias ll='ls -la'\n"
    "# fin du bashrc\n"
)


# ── Helpers (exécutant injecté + hôte factice) ───────────────────────────────


def _fake_executor(containers_running: bool = False):
    """Exécutant injecté : capture les commandes d'action ; la sonde
    ``docker ps`` (lecture seule) n'est JAMAIS exécutée — elle répond
    ``containers_running``. Simule l'effet de ``sudo rm`` (les unités
    disparaissent vraiment, comme chez systemd) pour l'idempotence."""
    captured: list[list[str]] = []
    probes: list[list[str]] = []

    def fake(cmds: list[list[str]]) -> bool:
        if cmds == [uninstall._DOCKER_PS_PROBE]:
            probes.append(cmds[0])
            return bool(containers_running)
        for cmd in cmds:
            if cmd[:2] == ["sudo", "rm"]:
                Path(cmd[2]).unlink(missing_ok=True)
        captured.extend(cmds)
        return True

    return fake, captured, probes


def _assert_no_forbidden_cmds(captured: list[list[str]]) -> None:
    """Review Focus : JAMAIS les périmètres volumes/DB/daemon.json — aucune
    commande de ces périmètres dans les actions générées."""
    for cmd in captured:
        joined = " ".join(cmd)
        assert "docker" not in joined, f"docker ne doit jamais apparaître : {joined}"
        tokens = joined.split()
        for interdit in ("down", "volume", "daemon.json", "-v", "volumes"):
            assert interdit not in tokens, f"périmètre interdit dans : {joined}"


def _make_dirty_host(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Hôte factice sale : 2 unités hubctl + état à 2 fichiers + bashrc à 6
    lignes avec marker + ``~/.config/poulidor/parc.sh``. → (units, state, home)."""
    units_dir = tmp_path / "units"
    units_dir.mkdir(parents=True)
    (units_dir / "hubctl-atelier.service").write_text("[Unit]\n", encoding="utf-8")
    (units_dir / "hubctl-repair.timer").write_text("[Unit]\n", encoding="utf-8")

    state_dir = tmp_path / "hubctl-state"
    (state_dir / "repair").mkdir(parents=True)
    (state_dir / "update_state.json").write_text("{}\n", encoding="utf-8")
    (state_dir / "repair" / "state.json").write_text("{}\n", encoding="utf-8")

    home = tmp_path / "home"
    home.mkdir(parents=True)
    (home / ".bashrc").write_text(BASHRC_COMPLET, encoding="utf-8")
    pdir = home / ".config" / "poulidor"
    pdir.mkdir(parents=True)
    (pdir / "parc.sh").write_text("# marker\n", encoding="utf-8")
    return units_dir, state_dir, home


# ── Inventaire ───────────────────────────────────────────────────────────────


def test_inventory_empty_host(tmp_path):
    """Hôte vierge : rien détecté → tout False / liste vide ; la sonde docker
    ps est bien la commande exacte du contrat (lecture seule, capturée)."""
    units_dir = tmp_path / "units"
    units_dir.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("echo perso\n", encoding="utf-8")
    fake, _captured, probes = _fake_executor(containers_running=False)

    inv = uninstall.inventory(units_dir=units_dir, state_dir=tmp_path / "absent",
                              home=home, run_cmds=fake)

    assert inv == {"units": [], "state_dir_exists": False, "state_files": 0,
                   "bashrc_marker": False, "poulidor_dir": False,
                   "hub_containers_running": False}
    assert probes == [uninstall._DOCKER_PS_PROBE], \
        "la sonde de garde est exactement docker ps --filter name=hub- --filter status=running"
    assert uninstall._DOCKER_PS_PROBE == ["docker", "ps", "--filter", "name=hub-",
                                          "--filter", "status=running"]


def test_inventory_detects_units_state_marker(tmp_path):
    """Unités (les 4 constantes + glob runner), état, marker bashrc et
    répertoire poulidor sont tous détectés sur un hôte factice."""
    units_dir, state_dir, home = _make_dirty_host(tmp_path)
    (units_dir / "actions.runner.monapp.service").write_text("[Unit]\n", encoding="utf-8")
    fake, _captured, _probes = _fake_executor()

    inv = uninstall.inventory(units_dir=units_dir, state_dir=state_dir,
                              home=home, run_cmds=fake)

    assert set(inv["units"]) == {"hubctl-atelier.service", "hubctl-repair.timer",
                                 "actions.runner.monapp.service"}
    assert inv["state_dir_exists"] is True
    assert inv["state_files"] == 2
    assert inv["bashrc_marker"] is True
    assert inv["poulidor_dir"] is True
    assert inv["hub_containers_running"] is False


# ── Garde conteneurs Hub actifs ──────────────────────────────────────────────


def test_refused_when_hub_containers_running(tmp_path):
    """Review Focus 1 : conteneurs Hub actifs → REFUS sans ``--force``
    (aucune commande d'action émise) ; avec ``--force`` → appliqué."""
    units_dir, state_dir, home = _make_dirty_host(tmp_path)
    fake, captured, _probes = _fake_executor(containers_running=True)

    refused = uninstall.run_uninstall(tmp_path / "parc", levels=["units", "state", "shell"],
                                      units_dir=units_dir, state_dir=state_dir,
                                      home=home, run_cmds=fake,
                                      confirm=lambda msg: True)
    assert "conteneurs" in refused["refused"]
    assert not any(level in refused for level in ("units", "state", "shell")), \
        "un refus n'applique aucun niveau"
    assert captured == [], "un refus n'émet aucune commande d'action"

    # --force → la désinstallation est appliquée (même hôte refait propre)
    units_dir2, state_dir2, home2 = _make_dirty_host(tmp_path / "force")
    fake2, captured2, _probes2 = _fake_executor(containers_running=True)
    applied = uninstall.run_uninstall(tmp_path / "parc", levels=["units", "state", "shell"],
                                      force=True, units_dir=units_dir2,
                                      state_dir=state_dir2, home=home2,
                                      run_cmds=fake2, confirm=lambda msg: True)
    assert "refused" not in applied
    assert applied["units"]["applied"] is True
    assert applied["state"]["applied"] is True
    assert not state_dir2.exists(), "l'état hubctl est supprimé avec --force"
    assert applied["shell"]["applied"] is True
    assert (home2 / ".bashrc").read_text(encoding="utf-8") == BASHRC_NETTOYE
    assert not (home2 / ".config" / "poulidor").exists()
    _assert_no_forbidden_cmds(captured2)


# ── Niveau units ─────────────────────────────────────────────────────────────


def test_units_level_generates_disable_and_rm(tmp_path):
    """disable --now + rm par unité présente, puis un seul daemon-reload —
    chaque commande sous sudo, capturées, jamais de périmètre interdit."""
    units_dir = tmp_path / "units"
    units_dir.mkdir()
    (units_dir / "hubctl-update.service").write_text("[Unit]\n", encoding="utf-8")
    (units_dir / "hubctl-atelier.service").write_text("[Unit]\n", encoding="utf-8")
    fake, captured, _probes = _fake_executor()

    result = uninstall.run_uninstall(tmp_path / "parc", levels=["units"],
                                     units_dir=units_dir, state_dir=tmp_path / "absent",
                                     home=tmp_path / "home", run_cmds=fake,
                                     confirm=lambda msg: True)

    assert result["units"]["applied"] is True
    u1 = str(units_dir / "hubctl-atelier.service")
    u2 = str(units_dir / "hubctl-update.service")
    assert captured == [
        ["sudo", "systemctl", "disable", "--now", u1],
        ["sudo", "rm", u1],
        ["sudo", "systemctl", "disable", "--now", u2],
        ["sudo", "rm", u2],
        ["sudo", "systemctl", "daemon-reload"],
    ]
    assert all(cmd[0] == "sudo" for cmd in captured)
    _assert_no_forbidden_cmds(captured)


# ── Niveau state ─────────────────────────────────────────────────────────────


def test_state_level_purges_config_dir(tmp_path):
    """L'état ``~/.config/hubctl`` (fictif, tmp) est effacé récursivement —
    opération python directe, aucune commande shell."""
    state_dir = tmp_path / "hubctl-state"
    (state_dir / "repair").mkdir(parents=True)
    (state_dir / "update_state.json").write_text("{}\n", encoding="utf-8")
    (state_dir / "repair" / "state.json").write_text("{}\n", encoding="utf-8")
    fake, captured, _probes = _fake_executor()

    result = uninstall.run_uninstall(tmp_path / "parc", levels=["state"],
                                     units_dir=tmp_path / "absent", state_dir=state_dir,
                                     home=tmp_path / "home", run_cmds=fake,
                                     confirm=lambda msg: True)

    assert result["state"]["applied"] is True
    assert result["state"]["cmds"] == []
    assert not state_dir.exists()
    assert captured == []


# ── Niveau shell ─────────────────────────────────────────────────────────────


def test_shell_level_removes_only_marker_lines(tmp_path):
    """Review Focus 4 : bashrc chirurgical — 6 lignes dont 2 marker → les 4
    autres restent à l'identique ; parc.sh supprimé, dir retiré (vide)."""
    home = tmp_path / "home"
    home.mkdir()
    bashrc = home / ".bashrc"
    bashrc.write_text(BASHRC_COMPLET, encoding="utf-8")
    pdir = home / ".config" / "poulidor"
    pdir.mkdir(parents=True)
    (pdir / "parc.sh").write_text("# marker\n", encoding="utf-8")
    fake, captured, _probes = _fake_executor()

    result = uninstall.run_uninstall(tmp_path / "parc", levels=["shell"],
                                     units_dir=tmp_path / "absent",
                                     state_dir=tmp_path / "absent",
                                     home=home, run_cmds=fake,
                                     confirm=lambda msg: True)

    assert result["shell"]["applied"] is True
    assert bashrc.read_text(encoding="utf-8") == BASHRC_NETTOYE, \
        "seules les 2 lignes du marker sont retirées, le reste est intact"
    assert (pdir / "parc.sh").exists() is False
    assert not pdir.exists(), "le répertoire du marker, vidé, est retiré"
    assert captured == []


# ── --yes ne court-circuite pas les gardes ───────────────────────────────────


def test_yes_skips_confirm_but_not_guards(tmp_path):
    """Review Focus 3 : ``assume_yes`` court-circuite la confirmation mais
    PAS la garde conteneurs — refus même avec --yes."""
    units_dir, state_dir, home = _make_dirty_host(tmp_path)
    fake, captured, _probes = _fake_executor(containers_running=True)

    def confirm_boom(msg: str) -> bool:
        raise AssertionError("la confirmation ne doit même pas être demandée "
                             "(la garde refuse avant)")

    refused = uninstall.run_uninstall(tmp_path / "parc", levels=["units", "state", "shell"],
                                      assume_yes=True, units_dir=units_dir,
                                      state_dir=state_dir, home=home,
                                      run_cmds=fake, confirm=confirm_boom)
    assert "conteneurs" in refused["refused"]
    assert captured == []


# ── Idempotence ──────────────────────────────────────────────────────────────


def test_idempotent_second_run(tmp_path):
    """Review Focus 5 : re-run sur un hôte déjà nettoyé → applied False +
    « rien à faire » sur chaque niveau, sans erreur ni confirmation."""
    units_dir, state_dir, home = _make_dirty_host(tmp_path)
    fake1, captured1, _p1 = _fake_executor()
    first = uninstall.run_uninstall(tmp_path / "parc", levels=["units", "state", "shell"],
                                    assume_yes=True, units_dir=units_dir,
                                    state_dir=state_dir, home=home,
                                    run_cmds=fake1)
    assert all(first[level]["applied"] is True for level in ("units", "state", "shell"))

    fake2, captured2, _p2 = _fake_executor()

    def confirm_boom(msg: str) -> bool:
        raise AssertionError("rien à faire → aucune confirmation demandée")

    second = uninstall.run_uninstall(tmp_path / "parc", levels=["units", "state", "shell"],
                                     units_dir=units_dir, state_dir=state_dir,
                                     home=home, run_cmds=fake2, confirm=confirm_boom)
    for level in ("units", "state", "shell"):
        assert second[level]["applied"] is False, f"{level} : 2e run n'applique rien"
        assert "rien à faire" in second[level]["detail"], \
            f"{level} : le rapport dit « rien à faire »"
        assert second[level]["cmds"] == [], f"{level} : aucune commande au 2e run"
    assert captured2 == []

def test_run_uninstall_reports_cancelled_flag(tmp_path, monkeypatch):
    """Review #1 : une confirmation refusée/EOF doit être structurée
    (« cancelled ») — pas seulement un détail textuel (rc mapping CLI)."""
    seen = {}

    def fake_run_cmds(cmds):
        seen["cmds"] = cmds
        return True

    home = tmp_path / "home"
    home.mkdir(parents=True)
    (home / ".bashrc").write_text("# POULIDOR — sourcing portable (auto-installé par hubctl init)\n[ -f ~/.config/poulidor/parc.sh ] && source ~/.config/poulidor/parc.sh\n", encoding="utf-8")
    result = uninstall.run_uninstall(home.parent, levels=["shell"], assume_yes=False,
                           force=True,  # garde conteneurs hors périmètre de ce test (Hub réel en marche)
                           home=home, units_dir=tmp_path / "units",
                           state_dir=tmp_path / "state",
                           run_cmds=fake_run_cmds,
                           confirm=lambda msg: False)
    assert result["shell"].get("cancelled") is True
    assert result["shell"].get("failed") is not True


def test_run_uninstall_reports_failed_flag(tmp_path):
    """Review #2 : un échec d'exécutant doit porter le flag structuré
    « failed » — le rc du CLI ne peut pas dépendre d'un wording."""
    home = tmp_path / "home"
    home.mkdir(parents=True)
    (home / ".bashrc").write_text(
        "# POULIDOR — sourcing portable (auto-installé par hubctl init)\n"
        "[ -f ~/.config/poulidor/parc.sh ] && source ~/.config/poulidor/parc.sh\n",
        encoding="utf-8")
    units_dir = tmp_path / "units"
    units_dir.mkdir()
    (units_dir / "hubctl-atelier.service").write_text("[Unit]\n", encoding="utf-8")
    result = uninstall.run_uninstall(home.parent, levels=["units"], assume_yes=True,
                           force=True,
                           home=home, units_dir=units_dir,
                           state_dir=tmp_path / "state",
                           run_cmds=lambda cmds: False)
    assert result["units"].get("failed") is True
    assert result["units"].get("applied") is not True

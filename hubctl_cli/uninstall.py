# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Désinstallation de la dette système hubctl (plan uninstall-clean, Task 1).

``hubctl uninstall`` retire ce que l'installation a posé SUR L'HÔTE — et
rien d'autre : les unités systemd (``hubctl-atelier/update/repair`` + timer
+ runners CI opt-in), l'état ``~/.config/hubctl/`` et le marker shell
(``~/.bashrc`` + ``~/.config/poulidor/parc.sh``). Les périmètres
volumes/DB docker et ``/etc/docker/daemon.json`` ne sont JAMAIS touchés :
aucune commande de ces périmètres n'est générée (verrouillé par tests).

Flux de :func:`run_uninstall` : inventaire → garde conteneurs Hub actifs
(refus sans ``--force`` — jamais de désinstallation à chaud) → par niveau
demandé : inventaire ciblé → confirmation injectable (sauf ``assume_yes``,
qui ne court-circuite JAMAIS la garde) → génération des commandes →
exécution via l'exécutant injecté → rapport ``{"applied", "detail",
"cmds"}`` par niveau.

Contrat d'injection (les commandes sudo ne sont jamais exécutées
silencieusement, motif ``actions._ensure_unit``) :

- ``run_cmds(cmds: list[list[str]]) -> bool`` : exécute les commandes
  d'action (défaut : ``utils.run_shell``, échec → rapport « à relancer à
  la main »). La sonde de garde ``docker ps`` passe par le même exécutant
  quand il est fourni : le booléen retourné vaut alors « conteneurs
  hub- actifs détectés » ; sans exécutant, la sonde réelle capture la
  sortie (lecture seule, jamais mutante).
- ``confirm(msg) -> bool`` : confirmation par niveau (défaut : prompt).

Surchargeables en tests : ``units_dir`` (CLI : ``HUBCTL_UNITS_DIR``,
défaut ``/etc/systemd/system``), ``state_dir`` (``HUBCTL_STATE_DIR``,
motif ``repair_engine._state_dir``), ``home`` (tmp).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

# Chaîne de détection du marker bashrc — EXACTEMENT celle de
# ``actions._install_shell_marker`` (une même chaîne, détectée puis retirée).
MARKER_CHAIN = "poulidor/parc.sh"
# La ligne commentaire que _install_shell_marker pose juste avant le
# sourcing : retirée CHIRURGICALEMENT avec la ligne de sourcing, jamais seule.
_MARKER_COMMENT = "# POULIDOR — sourcing portable"

# Sonde de garde, lecture seule (Review Focus 1) : conteneurs Hub actifs →
# désinstallation refusée sans --force. Liste EXACTE, verrouillée par tests.
_DOCKER_PS_PROBE = ["docker", "ps", "--filter", "name=hub-",
                    "--filter", "status=running"]

_LEVELS = ("units", "state", "shell")


# ── Résolutions de chemins (surchargeables en tests) ─────────────────────────


def _units_dir(units_dir: Path | str | None) -> Path:
    """Répertoire des unités systemd : paramètre, sinon ``HUBCTL_UNITS_DIR``,
    sinon ``/etc/systemd/system``."""
    if units_dir is not None:
        return Path(units_dir)
    return Path(os.environ.get("HUBCTL_UNITS_DIR") or "/etc/systemd/system")


def _state_dir(state_dir: Path | str | None) -> Path:
    """Racine d'état hubctl : paramètre, sinon ``HUBCTL_STATE_DIR``, sinon
    ``~/.config/hubctl`` (même motif que ``repair_engine._state_dir``)."""
    if state_dir is not None:
        return Path(state_dir)
    return Path(os.environ.get("HUBCTL_STATE_DIR")
                or Path.home() / ".config" / "hubctl")


def _home(home: Path | str | None) -> Path:
    return Path(home) if home is not None else Path.home()


def _unit_names() -> list[str]:
    """Les unités posées par hubctl : basenames des 4 constantes
    ``_ATELIER_UNIT/_UPDATE_UNIT/_REPAIR_UNIT/_REPAIR_TIMER`` d'actions.py
    (source de vérité unique ; import paresseux — actions.py importe ce
    module pour ``action_uninstall``, tout import mutuel est évité)."""
    from hubctl_cli.actions import (
        _ATELIER_UNIT, _REPAIR_TIMER, _REPAIR_UNIT, _UPDATE_UNIT,
    )
    return [Path(unit).name
            for unit in (_ATELIER_UNIT, _UPDATE_UNIT, _REPAIR_UNIT, _REPAIR_TIMER)]


def _units_present(units_dir: Path | str | None) -> list[Path]:
    """Unités réellement présentes : les 4 constantes (dans leur ordre de
    déclaration) + les runners CI opt-in (``actions.runner.*.service``) +
    les restes de re-rendus ``hubctl-*.bak-*`` (U4 : une sauvegarde de
    re-rendu à moitié faite reste une unité installée — détectée puis
    retirée par le niveau units, jamais oubliée)."""
    udir = _units_dir(units_dir)
    present = [udir / name for name in _unit_names() if (udir / name).is_file()]
    present += sorted(udir.glob("actions.runner.*.service"))
    present += sorted(udir.glob("hubctl-*.bak-*"))
    return present


# ── Sonde de garde (lecture seule) ───────────────────────────────────────────


def _docker_ps_running() -> bool:
    """Sonde réelle : ``docker ps`` filtré, sortie non vide = conteneurs
    hub- actifs. Docker absent/cassé → False (la garde ne bloque pas un
    hôte sans docker — il n'a rien à désinstaller à chaud)."""
    try:
        proc = subprocess.run(_DOCKER_PS_PROBE, capture_output=True,
                              text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(proc.stdout.strip())


def _hub_containers_running(run_cmds=None) -> bool:
    """Garde : True si des conteneurs ``hub-*`` tournent. Avec un exécutant
    injecté, la sonde lui est soumise (booléen = « conteneurs détectés ») —
    en tests, rien de réel n'est exécuté."""
    if run_cmds is not None:
        return bool(run_cmds([_DOCKER_PS_PROBE]))
    return _docker_ps_running()


# ── Inventaire ───────────────────────────────────────────────────────────────


def inventory(*, units_dir: Path | str | None = None,
              state_dir: Path | str | None = None,
              home: Path | str | None = None,
              parc_root: Path | str | None = None,
              run_cmds=None) -> dict:
    """Ce que l'installation a posé sur l'hôte : ``units`` (présentes parmi
    les 4 constantes + glob runner), ``state_dir_exists``, ``state_files``,
    ``bashrc_marker`` (chaîne ``poulidor/parc.sh``), ``poulidor_dir``,
    ``hub_containers_running``. ``parc_root`` est réservé : AUCUNE
    détection du côté docker compose — ce périmètre n'est jamais touché.

    ``run_cmds`` (même contrat que :func:`run_uninstall`) rend la sonde
    docker capturable en tests — jamais exécutée pour de vrai.
    """
    del parc_root  # réservé : jamais de périmètre volumes/DB ici
    udir = _units_dir(units_dir)
    units = [path.name for path in _units_present(udir)]

    sd = _state_dir(state_dir)
    state_files = (sum(1 for p in sd.rglob("*") if p.is_file())
                   if sd.is_dir() else 0)

    bashrc = _home(home) / ".bashrc"
    try:
        bashrc_marker = MARKER_CHAIN in bashrc.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        bashrc_marker = False

    return {
        "units": units,
        "state_dir_exists": sd.is_dir(),
        "state_files": state_files,
        "bashrc_marker": bashrc_marker,
        "poulidor_dir": (_home(home) / ".config" / "poulidor").is_dir(),
        "hub_containers_running": _hub_containers_running(run_cmds),
    }


# Alias du scanner d'inventaire : le paramètre ``inventory`` de
# ``run_uninstall`` (U2 — inventaire précalculé réutilisé) masque sinon le
# nom de la fonction dans son corps.
_scan_inventory = inventory


# ── Retrait chirurgical du marker bashrc ─────────────────────────────────────


def _strip_marker_lines(text: str) -> tuple[str, int]:
    """Retire les lignes contenant ``poulidor/parc.sh`` ET la ligne
    commentaire ``# POULIDOR — sourcing portable`` qui les précède — le
    reste du bashrc est rendu à l'identique. Retour ``(texte, nb_retirées)``.

    U1 : la ligne VIDE collée au-dessus du bloc (séparation souvent posée
    par l'installation) part avec le bloc — pas de ligne vide orpheline
    laissée derrière le retrait chirurgical.
    """
    lines = text.splitlines()
    drop: set[int] = set()
    for i, line in enumerate(lines):
        if MARKER_CHAIN in line:
            drop.add(i)
            block_start = i
            if i > 0 and lines[i - 1].lstrip().startswith(_MARKER_COMMENT):
                drop.add(i - 1)
                block_start = i - 1
            if block_start > 0 and lines[block_start - 1].strip() == "":
                drop.add(block_start - 1)
    if not drop:
        return text, 0
    kept = [line for i, line in enumerate(lines) if i not in drop]
    return ("\n".join(kept) + "\n") if kept else "", len(drop)


# ── Défauts d'exécution (motif _ensure_unit : jamais silencieux) ─────────────


def _default_run_cmds(cmds: list[list[str]]) -> bool:
    """Exécutant réel : ``utils.run_shell`` commande par commande ; le
    premier échec court-circuite (le rapport dira « à relancer à la
    main »)."""
    from hubctl_cli import utils

    for cmd in cmds:
        if utils.run_shell(cmd) != 0:
            return False
    return True


def _default_confirm(msg: str) -> bool:
    """Confirmation par défaut : prompt input (o/y = oui, tout le reste
    annule le niveau ; EOF annule)."""
    try:
        answer = input(f"{msg} [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes", "o", "oui")


# ── Niveaux ──────────────────────────────────────────────────────────────────


def _run_units_level(*, units_dir, dry_run, assume_yes, executor, confirm) -> dict:
    """Unités systemd : ``disable --now`` + ``rm`` par unité présente puis
    un seul ``daemon-reload`` — commandes sudo générées ici, exécutées par
    l'exécutant injecté (défaut utils.run_shell)."""
    present = _units_present(units_dir)
    if not present:
        return {"applied": False,
                "detail": "aucune unité hubctl — rien à faire", "cmds": []}

    cmds: list[list[str]] = []
    for unit in present:
        cmds.append(["sudo", "systemctl", "disable", "--now", str(unit)])
        cmds.append(["sudo", "rm", str(unit)])
    cmds.append(["sudo", "systemctl", "daemon-reload"])

    if dry_run:
        return {"applied": False,
                "detail": f"dry-run : {len(cmds)} commande(s) générées, "
                          "rien exécuté", "cmds": cmds}
    if not assume_yes and not confirm(
            f"Supprimer {len(present)} unité(s) systemd hubctl "
            f"({', '.join(u.name for u in present)}) ?"):
        return {"applied": False, "cancelled": True,
                "detail": "annulé — unités conservées",
                "cmds": cmds}
    if not executor(cmds):
        return {"applied": False, "failed": True,
                "detail": "échec systemctl/rm — commandes à relancer à la "
                          "main : " + " ; ".join(" ".join(c) for c in cmds),
                "cmds": cmds}
    return {"applied": True,
            "detail": f"{len(present)} unité(s) désactivée(s) et supprimée(s)",
            "cmds": cmds}


def _run_state_level(*, state_dir, dry_run, assume_yes, confirm) -> dict:
    """État ``~/.config/hubctl`` : suppression récursive python (pas une
    commande shell — fichiers de l'utilisateur, pas de sudo nécessaire).

    U3 : garde en TÊTE de niveau — un ``state_dir`` pathologique (résolu
    = ``/``, = ``$HOME`` ou = cwd) est refusé AVANT tout ``rmtree`` :
    ``{"applied": False, "failed": True}``, aucune destruction (défense en
    profondeur contre un ``HUBCTL_STATE_DIR`` mal réglé)."""
    sd = _state_dir(state_dir)
    resolved = sd.resolve()
    interdits = (Path("/").resolve(), Path.home().resolve(),
                 Path.cwd().resolve())
    if resolved in interdits:
        return {"applied": False, "failed": True,
                "detail": f"chemin refusé : {sd} est un chemin pathologique "
                          "(/, $HOME ou cwd) — destruction récursive "
                          "interdite",
                "cmds": []}
    if not sd.is_dir():
        return {"applied": False,
                "detail": "état ~/.config/hubctl absent — rien à faire",
                "cmds": []}
    n = sum(1 for p in sd.rglob("*") if p.is_file())
    if dry_run:
        return {"applied": False,
                "detail": f"dry-run : {sd} ({n} fichier(s)) serait supprimé",
                "cmds": []}
    if not assume_yes and not confirm(
            f"Supprimer l'état hubctl ({sd}, {n} fichier(s)) ?"):
        return {"applied": False, "cancelled": True,
                "detail": "annulé — état conservé", "cmds": []}
    try:
        shutil.rmtree(sd)
    except OSError as exc:
        return {"applied": False,
                "detail": f"échec de la suppression de {sd} : {exc}", "cmds": []}
    return {"applied": True,
            "detail": f"état hubctl supprimé ({sd}, {n} fichier(s))", "cmds": []}


def _run_shell_level(*, home, dry_run, assume_yes, confirm) -> dict:
    """Marker shell : lignes bashrc du marker (chirurgicales) +
    ``~/.config/poulidor/parc.sh`` ; le répertoire ``poulidor`` vidé est
    retiré, tout autre fichier le conserve."""
    hm = _home(home)
    bashrc = hm / ".bashrc"
    pdir = hm / ".config" / "poulidor"
    marker_file = pdir / "parc.sh"
    try:
        bashrc_text = bashrc.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        bashrc_text = ""
    has_lines = MARKER_CHAIN in bashrc_text
    has_marker = marker_file.is_file()
    if not has_lines and not has_marker:
        return {"applied": False,
                "detail": "marker shell absent — rien à faire", "cmds": []}

    if dry_run:
        return {"applied": False,
                "detail": "dry-run : ligne(s) ~/.bashrc et "
                          "~/.config/poulidor/parc.sh seraient retirés",
                "cmds": []}
    if not assume_yes and not confirm(
            "Retirer le marker shell (ligne(s) de ~/.bashrc et "
            "~/.config/poulidor/parc.sh) ?"):
        return {"applied": False, "cancelled": True,
                "detail": "annulé — marker shell conservé",
                "cmds": []}

    parts: list[str] = []
    if has_lines:
        cleaned, dropped = _strip_marker_lines(bashrc_text)
        if dropped:
            try:
                bashrc.write_text(cleaned, encoding="utf-8")
            except OSError as exc:
                return {"applied": False, "failed": True,
                        "detail": f"échec d'écriture de {bashrc} : {exc}",
                        "cmds": []}
            parts.append(f"{dropped} ligne(s) retirée(s) de ~/.bashrc")
    if has_marker:
        try:
            marker_file.unlink()
        except OSError as exc:
            return {"applied": False, "failed": True,
                    "detail": f"échec de la suppression de {marker_file} : {exc}",
                    "cmds": []}
        parts.append("~/.config/poulidor/parc.sh supprimé")
        try:
            next(pdir.iterdir())
        except StopIteration:
            try:
                pdir.rmdir()
                parts.append("répertoire ~/.config/poulidor retiré (vide)")
            except OSError:
                pass
        except OSError:
            pass  # un autre fichier y reste : le répertoire est conservé
    return {"applied": True, "detail": " ; ".join(parts), "cmds": []}


# ── Orchestration ────────────────────────────────────────────────────────────


def run_uninstall(parc_root: Path, *, levels: list[str] | None = None,
                  assume_yes: bool = False, force: bool = False,
                  dry_run: bool = False,
                  units_dir: Path | str | None = None,
                  state_dir: Path | str | None = None,
                  home: Path | str | None = None,
                  run_cmds=None, confirm=None,
                  inventory: dict | None = None) -> dict:
    """Désinstallation par niveaux confirmés : ``levels ⊆ {units, state,
    shell}`` (défaut : les 3). Retour ``{niveau: {"applied", "detail",
    "cmds"}}`` + ``{"inventory": …}`` ; en cas de garde levée :
    ``{"refused": raison, "inventory": …}`` — aucun niveau appliqué.

    - garde (Review Focus 1) : conteneurs Hub actifs → refus, SAUF
      ``force=True`` ; ``assume_yes`` ne court-circuite JAMAIS cette garde ;
    - ``dry_run`` : commandes générées et rapportées, rien n'est exécuté ni
      confirmé ;
    - ``run_cmds``/``confirm`` injectables (défauts : utils.run_shell avec
      rappel « à relancer à la main », prompt input) ;
    - ``inventory`` (U2) : inventaire précalculé (shape de
      :func:`inventory`, ex. celui que ``action_uninstall`` vient d'afficher)
      → réutilisé TEL QUEL : le garde lit ``hub_containers_running`` et
      AUCUNE nouvelle sonde ``docker ps`` n'est émise (sonde unique).
    """
    levels = list(levels) if levels is not None else list(_LEVELS)
    invalid = [level for level in levels if level not in _LEVELS]
    if invalid:
        raise ValueError(f"niveaux inconnus : {invalid} — attendus parmi "
                         f"{list(_LEVELS)}")
    executor = run_cmds if run_cmds is not None else _default_run_cmds
    confirm_fn = confirm if confirm is not None else _default_confirm

    inv = (inventory if inventory is not None
           else _scan_inventory(units_dir=units_dir, state_dir=state_dir,
                                home=home, parc_root=parc_root,
                                run_cmds=run_cmds))
    if inv["hub_containers_running"] and not force:
        return {"refused": "des conteneurs Hub (hub-*) sont actifs — "
                           "désinstallation refusée à chaud : arrête le Hub "
                           "d'abord (docker compose down, JAMAIS « down -v ») "
                           "ou relance avec --force",
                "inventory": inv}

    report: dict = {"inventory": inv}
    for level in levels:
        if level == "units":
            report["units"] = _run_units_level(
                units_dir=units_dir, dry_run=dry_run, assume_yes=assume_yes,
                executor=executor, confirm=confirm_fn)
        elif level == "state":
            report["state"] = _run_state_level(
                state_dir=state_dir, dry_run=dry_run, assume_yes=assume_yes,
                confirm=confirm_fn)
        else:
            report["shell"] = _run_shell_level(
                home=home, dry_run=dry_run, assume_yes=assume_yes,
                confirm=confirm_fn)
    return report

# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Moteur d'auto-réparation du parc (plan auto-repair phase 1).

`hubctl doctor` diagnostique (``Finding{check, ok, detail, remedy, info}``)
mais laisse l'exécution des remèdes à l'humain. Ce module branche le cycle
de réparation :

- **catégorisation** (:func:`categorize`) : chaque finding du doctor devient
  ``auto_safe`` (action structurée appliquée sans humain), ``needs_approval``
  (escalade, validation humaine) ou ``manual`` (notification sans analyse) ;
- **exécution** (:func:`run_repair`) : lock fichier non bloquant, détection
  d'un job update en cours, actions auto-safe à préconditions re-vérifiées,
  état disque atomique + journal JSONL.

Contrat de sécurité (spec §décisions) :
- les actions sont **structurées** (``kind`` + paramètres) — jamais une
  chaîne de commande reçue de l'extérieur ; ``apply_finding_action`` ne
  connaît que les actions de SA propre liste (``state.json``), référencées
  par identifiant stable ``check:detail[:64]`` ;
- jamais auto-safe : divergence (HEAD pas ancêtre d'origin/main), checkout
  sale (modifications suivies), untracked en collision, ``.workshop.env``
  présent (atelier actif), job update en cours, méta/HUB_base en HEAD
  attaché (checkout de développement) — et ``reset --hard`` n'existe nulle
  part dans repair ;
- méta/submodules auto-safe UNIQUEMENT si ``_detached_head() is True``
  (l'état d'un déploiement) — l'indétermination n'est jamais lue comme un
  déploiement.

Les primitives git viennent de ``park_checks`` (``_run`` non-interactif,
``_dirty_tracked``, ``_detached_head``, ``list_merged_local_branches``) —
aucune logique git recopiée.
"""

from __future__ import annotations

import fcntl
import json
import os
from datetime import datetime
from pathlib import Path

from hubctl_cli import park_checks
from hubctl_cli.park_checks import (
    Finding,
    _detached_head,
    _dirty_tracked,
    list_merged_local_branches,
)
from hubctl_cli.update_serve import read_job_state

# Les SEULES actions que le moteur sait exécuter — whitelist fermée : toute
# autre valeur de ``kind`` est refusée (apply_finding_action inclus).
AUTO_SAFE_KINDS = (
    "pull_ff_only",
    "delete_merged_branches",
    "submodule_align",
    "checkout_main_meta",
)

# Garde d'obsolescence d'un état ``running`` (même valeur que
# ``update_serve._JOB_STALE_AFTER`` = timeout job + marge) : un cycle dont
# ``started_at`` date de plus que ça ne peut plus être vivant.
_CYCLE_STALE_AFTER: float = 3900.0


def _now_iso() -> str:
    """Horodatage ISO8601 local, même format que ``update_serve._now_iso``."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _state_dir(state_dir: Path | str | None) -> Path:
    """Racine d'état hubctl — ``HUBCTL_STATE_DIR`` (motif park_checks) ou
    ``~/.config/hubctl``, surchargeable par paramètre (tests, daemon)."""
    if state_dir is not None:
        return Path(state_dir)
    return Path(os.environ.get("HUBCTL_STATE_DIR")
                or Path.home() / ".config" / "hubctl")


# ── Catégorisation (Task 1) ──────────────────────────────────────────────────


def _finding_id(finding: Finding) -> str:
    """Identifiant stable d'un finding : ``check:detail[:64]`` — la clé des
    actions structurées (state.json, journal, POST /repair/apply)."""
    return f"{finding.check}:{finding.detail[:64]}"


def _finding_dict(finding: Finding) -> dict:
    """Finding sérialisable (état disque, pending, remaining)."""
    return {"id": _finding_id(finding), "check": finding.check,
            "detail": finding.detail, "remedy": finding.remedy,
            "info": finding.info}


def _app_slug(check: str) -> str | None:
    """Slug d'app d'un finding ``app.<slug>``, ``None`` sinon."""
    prefix = "app."
    return check[len(prefix):] if check.startswith(prefix) else None


def _categorize_app(finding: Finding, parc_root: Path) -> tuple[str, dict | None]:
    """Un finding ``app.<slug>`` — les garde-fous sont RE-TESTÉS sur le
    dépôt réel (le finding peut dater de quelques instants) : premier match.

    - dépôt absent (posé par copie) → manual ;
    - fetch origin en échec (remote cassé/mal configuré) → needs_approval ;
    - checkout sale (modifications suivies) → needs_approval ;
    - ``.workshop.env`` présent (atelier actif) → needs_approval ;
    - en retard, propre et fast-forward → auto_safe ``pull_ff_only`` ;
    - divergent (HEAD pas ancêtre d'origin/main) → needs_approval ;
    - tout le reste → manual.
    """
    slug = _app_slug(finding.check)
    app_path = parc_root / "APPS" / (slug or "")
    entry = _finding_dict(finding)

    if not (app_path / ".git").exists():
        return "manual", entry
    if finding.detail.startswith("fetch origin impossible"):
        return "needs_approval", entry
    if _dirty_tracked(app_path):
        return "needs_approval", entry
    if (app_path / ".workshop.env").is_file():
        return "needs_approval", entry

    local = park_checks._git_out("git", "rev-parse", "HEAD", cwd=app_path)
    remote = park_checks._git_out("git", "rev-parse", "origin/main", cwd=app_path)
    if local is not None and remote is not None and local != remote:
        rc, _, _ = park_checks._run("git", "merge-base", "--is-ancestor",
                                    "HEAD", "origin/main", cwd=app_path)
        if rc == 0:
            return "auto_safe", {"id": _finding_id(finding),
                                 "kind": "pull_ff_only", "app": slug}
        return "needs_approval", entry
    return "manual", entry


def _categorize_one(finding: Finding, parc_root: Path) -> tuple[str, dict | None]:
    """Règles de catégorisation — premier match (spec §décision 3).

    Retourne ``(catégorie, action_ou_entrée)`` : une **action structurée**
    ``{"id", "kind", "app"?}`` pour auto_safe, un dict ``{"id", "check",
    "detail", "remedy", "info"}`` pour needs_approval/manual.
    """
    parc_root = Path(parc_root)

    # Un constat sain (ok=True non-info) n'est pas un remède : compteur `ok`.
    if finding.ok and not finding.info:
        return "ok", None

    slug = _app_slug(finding.check)
    if slug is not None:
        return _categorize_app(finding, parc_root)

    entry = _finding_dict(finding)
    check = finding.check
    hub = parc_root / "HUB_base"

    if check == "hub_base.fetch":
        return "needs_approval", entry
    if check == "hub_base.branches":
        # branches MERGÉES seulement (re-listées à l'exécution, `git branch -d`)
        return "auto_safe", {"id": _finding_id(finding),
                             "kind": "delete_merged_branches"}
    if check in ("meta.gitlink_clean", "hub_base.pointer", "hub_base.present"):
        # réalignement submodule : UNIQUEMENT sur un déploiement (HEAD
        # détaché) — un checkout de dev n'est jamais débranché tout seul.
        if _detached_head(hub) is True:
            return "auto_safe", {"id": _finding_id(finding),
                                 "kind": "submodule_align"}
        return "needs_approval", entry
    if check == "meta.branch":
        # `checkout main` sur le méta : sûr sur un déploiement (HEAD
        # détaché), jamais sur un checkout de développement.
        if _detached_head(parc_root) is True:
            return "auto_safe", {"id": _finding_id(finding),
                                 "kind": "checkout_main_meta"}
        return "needs_approval", entry
    if check == "hub_base.aligned_origin" and not finding.info:
        # dev en retard/divergent — le remède (pull, voire reset --hard)
        # reste une décision humaine.
        return "needs_approval", entry
    if check == "hub_base.env_applied":
        return "needs_approval", entry
    if check == "toolchain.compose":
        return "manual", entry
    # catch-all (spec : « manual — tout le reste ») : constats d'information
    # du déploiement (aligned_origin, fetch) et checks sans remède connu.
    return "manual", entry


def categorize(findings: list[Finding], parc_root: Path) -> dict:
    """Plan de réparation : chaque finding du doctor → auto_safe /
    needs_approval / manual ; les constats sains (ok=True non-info) sont
    comptés dans ``ok``.

    Retourne ``RepairPlan`` : ``{"auto_safe": [Action], "needs_approval":
    [dict], "manual": [dict], "ok": int}`` où ``Action = {"id": str, "kind":
    pull_ff_only|delete_merged_branches|submodule_align|checkout_main_meta,
    "app"?: str}`` et l'id stable d'un finding = ``f"{check}:{detail[:64]}"``.
    """
    parc_root = Path(parc_root)
    plan: dict = {"auto_safe": [], "needs_approval": [], "manual": [], "ok": 0}
    for finding in findings:
        category, payload = _categorize_one(finding, parc_root)
        if category == "ok":
            plan["ok"] += 1
        elif payload is not None:
            plan[category].append(payload)
    return plan

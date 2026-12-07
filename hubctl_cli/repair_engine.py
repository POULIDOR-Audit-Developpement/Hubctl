# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Moteur d'auto-réparation du parc (plan auto-repair phase 1).

`hubctl doctor` diagnostique (``Finding{check, ok, detail, remedy, info}``)
mais laisse l'exécution des remèdes à l'humain. Ce module branche le cycle
de réparation :

- **catégorisation** (:func:`categorize`) : chaque finding du doctor devient
  ``auto_safe`` (action structurée appliquée sans humain), ``needs_approval``
  (escalade, validation humaine) ou ``manual`` (notification sans analyse) ;
- **exécution** (:func:`run_repair`) : lock fichier non bloquant, REFUS du
  cycle si un job du moteur est actif (journal disque, exécutant vivant —
  bonus ruling 07/12), actions auto-safe à préconditions re-vérifiées,
  état disque atomique + journal JSONL.

Contrat de sécurité (spec §décisions) :
- les actions sont **structurées** (``kind`` + paramètres) — jamais une
  chaîne de commande reçue de l'extérieur ; ``apply_finding_action`` ne
  connaît que les actions de SA propre liste (``state.json``), référencées
  par identifiant stable ``check:detail[:64]`` ;
- jamais auto-safe : divergence (HEAD pas ancêtre d'origin/main), checkout
  sale (modifications suivies), untracked en collision, ``.workshop.env``
  présent (atelier actif), job du moteur actif (refus du cycle), méta/
  HUB_base en HEAD attaché (checkout de développement) — et ``reset
  --hard`` n'existe nulle part dans repair ;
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

from hubctl_cli import engine_journal, park_checks
from hubctl_cli.park_checks import (
    Finding,
    _detached_head,
    _dirty_tracked,
    list_merged_local_branches,
)

# Les SEULES actions que le moteur sait exécuter — whitelist fermée : toute
# autre valeur de ``kind`` est refusée (apply_finding_action inclus).
AUTO_SAFE_KINDS = (
    "pull_ff_only",
    "delete_merged_branches",
    "submodule_align",
    "checkout_main_meta",
)

# Garde d'obsolescence d'un état ``running`` de cycle : 3900 s (l'ancien
# timeout job + marge). Le couplage avec ``update_serve._JOB_STALE_AFTER``
# a disparu avec le cycle legacy de mise à jour (tâche 14 — les jobs
# relèvent désormais du moteur et de sa reprise ``recover_jobs``) ; la
# valeur reste inchangée pour les cycles repair (one-shot du timer et
# cycles du daemon écrivent le même état).
_CYCLE_STALE_AFTER: float = 3900.0

# Rotation du journal (R5) : au-delà de cette taille, ``history.jsonl`` est
# renommé ``history.jsonl.1`` avant le prochain append — le journal repart
# propre, l'historique est conservé (jamais tronqué).
_HISTORY_ROTATE_BYTES: int = 1_000_000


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
    - en retard, propre et fast-forward sur ``main`` → auto_safe
      ``pull_ff_only`` ; sur une AUTRE branche courante → needs_approval
      (« réalignement manuel » — R2 : jamais de fast-forward silencieux
      d'une branche épinglée) ;
    - divergent (HEAD pas ancêtre d'origin/main) → needs_approval ;
    - tout le reste → manual.
    """
    slug = _app_slug(finding.check)
    app_path = parc_root / "APPS" / (slug or "")
    entry = _finding_dict(finding)

    if not (app_path / ".git").exists():
        return "manual", entry
    # R1 : le wording du fetch KO est LA constante partagée de park_checks
    # (lue par attribut : monkeypatcher la constante change aussi la
    # catégorisation — le producteur et le consommateur ne peuvent plus
    # diverger).
    if finding.detail.startswith(park_checks._DETAIL_FETCH_KO):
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
            # R2 : un fast-forward silencieux ne s'applique qu'à ``main`` —
            # une app épinglée sur une autre branche (même ancêtre
            # d'origin/main) est réalignée par un humain, jamais à 04:30.
            branch = park_checks._current_branch(app_path)
            if branch is not None and branch != "main":
                return "needs_approval", {**entry,
                                          "detail": (f"{entry['detail']} — "
                                                     f"branche courante non "
                                                     f"main ({branch}) : "
                                                     "réalignement manuel")}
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


# ── État disque (Task 2) ─────────────────────────────────────────────────────


def _write_state(state_file: Path, payload: dict) -> None:
    """État → JSON atomique (``.tmp`` + ``os.replace``, pattern
    ``update_serve._write_state``) : un lecteur concurrent ne lit jamais un
    état à moitié écrit, et un process tué en pleine écriture laisse au
    pire un ``.tmp`` orphelin — pas un état corrompu."""
    state_file = Path(state_file)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_file.with_name(state_file.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, state_file)


def _append_history(repair_dir: Path, line: dict) -> None:
    """Une ligne JSONL de plus dans ``history.jsonl`` (append) — le journal
    ne se réécrit jamais : traçabilité complète des actions et cycles.

    Rotation (R5) : si le fichier dépasse ``_HISTORY_ROTATE_BYTES`` (1 Mo),
    il est renommé ``history.jsonl.1`` (``os.replace`` — atomique, même
    motif que l'état) AVANT l'append : le journal actif repart propre et
    l'historique est conservé intact, jamais tronqué."""
    repair_dir = Path(repair_dir)
    repair_dir.mkdir(parents=True, exist_ok=True)
    history = repair_dir / "history.jsonl"
    try:
        oversized = history.stat().st_size > _HISTORY_ROTATE_BYTES
    except OSError:
        oversized = False  # absent/illisible : pas de rotation à faire
    if oversized:
        os.replace(history, history.with_suffix(".jsonl.1"))
    with history.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")


def _parse_started_at(raw) -> datetime | None:
    """ISO8601 → datetime aware (tz locale assumée si absente). Toute
    valeur absente/illisible → ``None`` : la garde d'obsolescence est alors
    désactivée — parse tolérant, jamais d'exception (pattern
    ``update_serve._parse_started_at``)."""
    try:
        dt = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    return dt.astimezone() if dt.tzinfo is None else dt


def read_repair_state(state_dir: Path | str | None = None) -> dict:
    """Dernier cycle de réparation lu depuis ``repair/state.json`` (contrat
    consommé par ``/repair/status`` et ``/repair/apply``).

    Source de vérité = le fichier, jamais la mémoire : le one-shot du timer
    ET les cycles du daemon écrivent le même état. Jamais d'exception :
    fichier absent ou JSON corrompu → ``{"state": "idle"}``. Garde
    d'obsolescence identique à ``update_serve.read_job_state`` : un
    ``running`` dont ``started_at`` date de plus de ``_CYCLE_STALE_AFTER``
    ne peut plus être un cycle vivant → réécrit en ``failed`` (« cycle
    obsolet ») pour que tous les lecteurs voient l'échec, pas un running
    fantôme ; échec d'écriture (OSError) → la transformation est quand même
    retournée (lecture pure en secours)."""
    path = _state_dir(state_dir) / "repair" / "state.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"state": "idle"}
    if not isinstance(data, dict):
        return {"state": "idle"}
    if data.get("cycle_state") == "running":
        started = _parse_started_at(data.get("started_at"))
        if started is not None:
            age = (datetime.now().astimezone() - started).total_seconds()
            if age > _CYCLE_STALE_AFTER:
                data = {**data, "cycle_state": "failed",
                        "detail": "cycle obsolet (service hote redemarre "
                                  "pendant le cycle ?)"}
                try:
                    _write_state(path, data)
                except OSError:
                    pass  # lecture pure en secours
    return data


def _acquire_lock(repair_dir: Path):
    """Verrou d'exclusion repair↔repair : ``flock`` NON bloquant sur
    ``repair/lock``. Retourne le handle à libérer (``_release_lock``), ou
    ``None`` si le lock est occupé — l'appelant sort proprement (« occupé »),
    sans retry (spec §décision 6)."""
    repair_dir = Path(repair_dir)
    repair_dir.mkdir(parents=True, exist_ok=True)
    fh = open(repair_dir / "lock", "w", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def _release_lock(fh) -> None:
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    fh.close()


def _apps_of(parc_root: Path, apps: list[str] | None) -> list[str]:
    """Apps du parc : la liste fournie, sinon les clones détectés sous
    ``<parc>/APPS`` (même motif que ``action_doctor``)."""
    if apps is not None:
        return list(apps)
    apps_dir = Path(parc_root) / "APPS"
    if not apps_dir.is_dir():
        return []
    return sorted(p.name for p in apps_dir.iterdir()
                  if p.is_dir() and (p / ".git").exists())


# ── Exécution structurée (Task 2) ────────────────────────────────────────────


def _result(action: dict, status: str, reason: str | None = None) -> dict:
    """Résultat normalisé d'une action : ``applied``/``deferred``/``failed``
    + raison lisible (journalisée et affichée)."""
    return {"id": action.get("id"), "kind": action.get("kind"),
            "app": action.get("app"), "status": status, "reason": reason}


def _first_error_line(stderr: str) -> str:
    return next((line for line in (stderr or "").splitlines() if line.strip()),
                "erreur git")


def _exec_pull_ff_only(action: dict, parc_root: Path) -> dict:
    """Pull fast-forward d'une app — préconditions RE-VÉRIFIÉES à
    l'exécution (l'état peut avoir changé depuis la catégorisation) :
    atelier actif → différé, checkout sale → différé, divergence → différé ;
    ``merge --ff-only`` ne réécrit jamais l'historique (pas de reset)."""
    slug = action.get("app")
    app_path = parc_root / "APPS" / (slug or "")
    if not (app_path / ".git").exists():
        return _result(action, "failed", "dépôt git absent")
    if (app_path / ".workshop.env").is_file():
        return _result(action, "deferred",
                       "atelier actif (.workshop.env présent) — pull reporté")
    dirty = _dirty_tracked(app_path)
    if dirty:
        return _result(action, "deferred", "checkout sale : "
                       + ", ".join(line.split()[-1] for line in dirty[:5]))
    frc, _, ferr = park_checks._run("git", "fetch", "--prune", "origin",
                                    cwd=app_path)
    if frc != 0:
        return _result(action, "failed",
                       "fetch origin impossible : " + _first_error_line(ferr))
    local = park_checks._git_out("git", "rev-parse", "HEAD", cwd=app_path)
    remote = park_checks._git_out("git", "rev-parse", "origin/main", cwd=app_path)
    if local is None or remote is None:
        return _result(action, "failed", "branche main ou origin/main introuvable")
    if local == remote:
        return _result(action, "applied", "déjà à jour (idempotent)")
    rc, _, _ = park_checks._run("git", "merge-base", "--is-ancestor", "HEAD",
                                "origin/main", cwd=app_path)
    if rc != 0:
        return _result(action, "deferred",
                       "HEAD divergent d'origin/main — décision humaine requise")
    rc, _, err = park_checks._run("git", "merge", "--ff-only", "origin/main",
                                  cwd=app_path)
    if rc != 0:
        # ex. untracked en collision : échec PROPRE, rien n'est écrasé
        return _result(action, "failed", _first_error_line(err))
    return _result(action, "applied",
                   f"{slug} aligné sur origin/main (fast-forward)")


def _exec_delete_merged_branches(action: dict, parc_root: Path) -> dict:
    """Suppression des branches locales mergées d'HUB_base — re-listées à
    l'exécution via ``list_merged_local_branches``, puis ``git branch -d``
    (jamais ``-D`` : git refuse lui-même une branche non mergée)."""
    hub = parc_root / "HUB_base"
    if not ((hub / ".git").exists() or (hub / ".git").is_file()):
        return _result(action, "failed", "HUB_base absent")
    merged = list_merged_local_branches(hub)
    deleted, refused = [], []
    for name in merged:
        rc, _, err = park_checks._run("git", "branch", "-d", name, cwd=hub)
        if rc == 0:
            deleted.append(name)
        else:
            refused.append(f"{name} : {_first_error_line(err)}")
    detail = f"{len(deleted)} branche(s) mergée(s) supprimée(s)"
    if deleted:
        detail += f" : {', '.join(deleted[:5])}"
    if refused:
        return _result(action, "failed", detail + " ; refusées : "
                       + "; ".join(refused[:3]))
    return _result(action, "applied", detail)


def _exec_submodule_align(action: dict, parc_root: Path) -> dict:
    """Réalignement d'HUB_base sur le pointeur du méta (``submodule
    update``) — UNIQUEMENT sur un déploiement (HEAD détaché) : un checkout
    de développement n'est jamais débranché tout seul (spec §décision 3)."""
    hub = parc_root / "HUB_base"
    detached = _detached_head(hub)
    if detached is not True:  # False (dev) comme None (illisible) → différé
        reason = ("état git illisible" if detached is None else
                  "HEAD attaché (checkout de développement) — jamais "
                  "réaligné tout seul")
        return _result(action, "deferred", reason)
    rc, _, err = park_checks._run("git", "submodule", "update", "--init",
                                  "HUB_base", cwd=parc_root)
    if rc != 0:
        return _result(action, "failed", _first_error_line(err))
    return _result(action, "applied", "HUB_base réaligné sur le pointeur du méta")


def _exec_checkout_main_meta(action: dict, parc_root: Path) -> dict:
    """Remise du méta sur ``main`` — UNIQUEMENT quand le méta est en HEAD
    détaché (déploiement) : sur un checkout de développement, ``checkout
    main`` débrancherait silencieusement le worktree."""
    detached = _detached_head(parc_root)
    if detached is not True:
        reason = ("état git illisible" if detached is None else
                  "HEAD attaché (checkout de développement) — jamais "
                  "débranché tout seul")
        return _result(action, "deferred", reason)
    rc, _, err = park_checks._run("git", "checkout", "main", cwd=parc_root)
    if rc != 0:
        return _result(action, "failed", _first_error_line(err))
    return _result(action, "applied", "méta replacé sur main")


_EXECUTORS = {
    "pull_ff_only": _exec_pull_ff_only,
    "delete_merged_branches": _exec_delete_merged_branches,
    "submodule_align": _exec_submodule_align,
    "checkout_main_meta": _exec_checkout_main_meta,
}


def _execute_action(action: dict, parc_root: Path) -> dict:
    """Exécute UNE action structurée — whitelist fermée (``AUTO_SAFE_KINDS``)
    : une action dont le ``kind`` est inconnu est refusée, jamais exécutée."""
    executor = _EXECUTORS.get(action.get("kind"))
    if executor is None:
        return _result(action, "failed",
                       f"action hors whitelist (kind={action.get('kind')!r} inconnu)")
    return executor(action, Path(parc_root))


def apply_auto_safe(plan: dict, parc_root: Path, *,
                    state_dir: Path | str | None) -> list[dict]:
    """Applique les actions auto_safe d'un plan, chacune avec ses
    préconditions re-vérifiées ; journalise chaque action au fil de l'eau
    (une ligne ``history.jsonl`` par action — la trace survit même à un
    crash du cycle). Retourne un résultat par action."""
    parc_root = Path(parc_root)
    rdir = _state_dir(state_dir) / "repair"
    results = []
    for action in plan.get("auto_safe", []):
        result = _execute_action(action, parc_root)
        results.append(result)
        _append_history(rdir, {"at": _now_iso(), "type": "action", **result})
    return results


def apply_finding_action(finding_id: str, parc_root: Path, *,
                         state_dir: Path | str | None = None) -> dict:
    """Applique UN remède référencé par l'id stable de SA propre liste
    (``plan.auto_safe`` du dernier cycle dans ``state.json``) — jamais une
    commande reçue du réseau (whitelist, spec §contrat de sécurité).

    id inconnu, id déjà appliqué, cycle en cours ou lock occupé →
    ``{"applied": False, "reason": ...}`` sans exécution."""
    parc_root = Path(parc_root)
    sdir = _state_dir(state_dir)
    state = read_repair_state(sdir)
    if state.get("state") == "idle":
        return {"applied": False,
                "reason": "aucun cycle de réparation connu (état disque absent)"}
    if state.get("cycle_state") == "running":
        return {"applied": False, "reason": "un cycle de réparation est en cours"}
    plan = state.get("plan") or {}
    action = next((a for a in plan.get("auto_safe", [])
                   if isinstance(a, dict) and a.get("id") == finding_id), None)
    if action is None:
        return {"applied": False,
                "reason": "identifiant inconnu : seules les actions auto-safe "
                          "du dernier cycle sont applicables"}
    if finding_id in (state.get("applied_ids") or []):
        return {"applied": False, "reason": "déjà appliqué"}

    rdir = sdir / "repair"
    fh = _acquire_lock(rdir)
    if fh is None:
        return {"applied": False, "reason": "réparation en cours (lock occupé)"}
    try:
        result = _execute_action(action, parc_root)
        applied = result["status"] == "applied"
        _append_history(rdir, {"at": _now_iso(), "type": "action",
                               "via": "apply", **result})
        updated = {**state,
                   "applied_ids": list(state.get("applied_ids") or [])
                   + ([finding_id] if applied else []),
                   "results": list(state.get("results") or []) + [result]}
        try:
            _write_state(rdir / "state.json", updated)
        except OSError:
            pass  # l'action est journalisée ; l'état reste lisible
        return {"applied": applied, "result": result}
    finally:
        _release_lock(fh)


def run_repair(parc_root: Path, *, assume_yes: bool = True,
               state_dir: Path | str | None = None,
               apps: list[str] | None = None,
               dry_run: bool = False) -> dict:
    """Un cycle de réparation complet : lock → garde d'activité du moteur
    (job actif → cycle REFUSÉ) → cycle ``running`` → catégorisation →
    exécution auto-safe → état disque atomique + journal → lock libéré
    (``try/finally``).

    Retourne le résumé : ``{"state": success|failed|refused|busy|dry-run,
    "counters": {applied, deferred, failed, pending, manual, ok},
    "results", "pending", "applied_ids", "plan", "remaining"}`` — les
    findings restants sont re-collectés après le cycle. ``refused`` porte
    ``reason`` : un job du moteur est actif (bonus ruling 07/12 — le one-shot
    n'est JAMAIS parallèle à une mise à jour).

    ``dry_run=True`` (--dry-run global) : lecture seule — aucun lock, aucune
    écriture disque, tout auto_safe est différé avec la raison « dry-run ».
    """
    parc_root = Path(parc_root)
    sdir = _state_dir(state_dir)
    apps = _apps_of(parc_root, apps)

    if dry_run:
        findings = park_checks.run_checks(parc_root, apps)
        plan = categorize(findings, parc_root)
        results = [dict(action, status="deferred",
                        reason="dry-run (--dry-run : rien n'est appliqué)")
                   for action in plan["auto_safe"]]
        pending = list(plan["needs_approval"])
        counters = {"applied": 0, "deferred": len(results), "failed": 0,
                    "pending": len(pending), "manual": len(plan["manual"]),
                    "ok": plan["ok"]}
        return {"state": "dry-run", "generated_at": _now_iso(),
                "plan": plan, "results": results, "pending": pending,
                "manual": list(plan["manual"]), "applied_ids": [],
                "counters": counters,
                "remaining": [_finding_dict(f) for f in findings if not f.ok]}

    rdir = sdir / "repair"
    fh = _acquire_lock(rdir)
    if fh is None:
        return {"state": "busy"}  # échec propre « occupé », pas de retry
    try:
        # Garde one-shot (bonus, ruling coordonnateur 07/12) : un cycle
        # n'est JAMAIS parallèle à un job du moteur. La vivacité se lit
        # dans le JOURNAL sur disque (état actif + runner.pid vivant,
        # ``engine_journal.has_active_job``) — l'ancienne lecture passive
        # de ``update_state.json`` est morte avec l'ancien flux. Cycle
        # REFUSÉ : état disque explicite, message clair, code non nul
        # côté CLI (`action_repair`).
        if engine_journal.has_active_job(engine_journal.journal_root(sdir)):
            reason = ("un job de mise à jour est en cours (exécutant "
                      "vivant) — cycle de réparation refusé")
            refused = {"generated_at": _now_iso(), "cycle_state": "refused",
                       "reason": reason}
            _write_state(rdir / "state.json", refused)
            _append_history(rdir, {"at": refused["generated_at"],
                                   "type": "cycle", "cycle_state": "refused",
                                   "reason": reason})
            return {"state": "refused", **refused}

        started = _now_iso()
        _write_state(rdir / "state.json",
                     {"cycle_state": "running", "started_at": started,
                      "generated_at": started,
                      "parc_root": str(parc_root)})

        findings = park_checks.run_checks(parc_root, apps)
        plan = categorize(findings, parc_root)

        results = apply_auto_safe(plan, parc_root, state_dir=sdir)
        remaining = [_finding_dict(f) for f in
                     park_checks.run_checks(parc_root, apps)]

        # Un auto_safe en échec (ex. untracked en collision) bascule en
        # needs-approval : l'état reste cohérent avec le terrain (revue 5).
        flipped = [{"id": r["id"],
                    "check": (f"app.{r['app']}" if r.get("app")
                              else r["kind"]),
                    "detail": ("réparation automatique en échec : "
                               f"{r.get('reason')}"),
                    "remedy": None, "info": False}
                   for r in results if r["status"] == "failed"]
        pending = list(plan["needs_approval"]) + flipped
        applied_ids = [r["id"] for r in results if r["status"] == "applied"]
        counters = {"applied": len(applied_ids),
                    "deferred": sum(1 for r in results
                                    if r["status"] == "deferred"),
                    "failed": len(flipped), "pending": len(pending),
                    "manual": len(plan["manual"]), "ok": plan["ok"]}
        final = {"generated_at": _now_iso(), "started_at": started,
                 "cycle_state": "success", "assume_yes": bool(assume_yes),
                 "parc_root": str(parc_root), "plan": plan,
                 "results": results, "pending": pending,
                 "applied_ids": applied_ids, "counters": counters,
                 "remaining": remaining}
        _write_state(rdir / "state.json", final)
        _append_history(rdir, {"at": _now_iso(), "type": "cycle",
                               "cycle_state": "success",
                               "counters": counters})
        return {"state": "success", **final}
    except Exception as exc:  # noqa: BLE001 — le cycle rapporte son échec
            failed = {"generated_at": _now_iso(), "cycle_state": "failed",
                      "error": f"{type(exc).__name__}: {exc}"}
            try:
                _write_state(rdir / "state.json", failed)
                _append_history(rdir, {"at": _now_iso(), "type": "cycle",
                                       "cycle_state": "failed",
                                       "error": failed["error"]})
            except OSError:
                pass  # l'état disque reste la meilleure tentative
            return {"state": "failed", **failed}
    finally:
        _release_lock(fh)

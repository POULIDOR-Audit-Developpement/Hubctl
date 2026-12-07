# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Transaction du Hub — préparation et plan (tâche 8 du plan « refonte du
système de mise à jour », spéc §7-1).

``prepare`` écrit ``plan.json`` et fige tout ce que la bascule devra
exécuter, SANS rien toucher de vivant :

1. pré-checks du parc (``park_checks.run_update_prechecks``) et garde
   disque (< 5 % libre → refus fermé) ;
2. source : fetch HTTPS sur URL explicite (``load_source_config`` puis
   ``resolve_source_url``), PAT jamais en ``argv`` (spéc §10) ;
3. cible : SHA figé du méta sur ``main``, sous-modules fetchés puis
   contrôlés (le gitlink doit exister dans l'historique fetché) ;
4. espace de travail : méta complet + sous-modules materialisés par
   worktrees détachés sous ``work/<job-id>/`` ;
5. ``.env`` final calculé UNE fois (fusion ``.env.example`` + valeurs
   déjà fournies), écrit 0600 dans l'espace de travail — la bascule ne
   repasse jamais par ``sync-env`` ;
6. étapes hôte (``install.sh --check``) — non vide →
   ``blocked_host_step``, AVANT toute autre mutation ;
7. build ``docker compose -p <projet> build`` dans l'espace de travail,
   puis vérification locale des tags d'images attendus (la bascule ne
   build pas, spéc §7) ;
8. plan figé → ``awaiting_approval`` (ou fin ``dry_run``).

Aucun import différé dans les modules du moteur (spéc §7) : la bascule
remplace les fichiers du parc sous les pieds du job.
"""

import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from hubctl_cli import engine_env, engine_git, engine_host, engine_journal
from hubctl_cli import engine_proc, env_manager, hub_state, park_checks

META_BRANCH = "main"
SUBMODULE_BRANCH = "main"
MIN_PERCENT_FREE = 5.0
_IMAGE_INSPECT_TIMEOUT = 60.0


class TxError(Exception):
    """Échec de transaction porteur de sa catégorie : ``reason`` ∈
    {values, dump, prechecks, disk, source, build, image_missing, …},
    ``detail`` lisible et ``remedy`` éventuel."""

    def __init__(self, reason: str, detail: str = "",
                 remedy: str | None = None) -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail
        self.remedy = remedy


@dataclass(frozen=True)
class HubTx:
    """Contexte d'une transaction du Hub : parc, état moteur, job, exécuteurs
    injectés (``run``, ``probe``, ``host_check``) et budgets par étape."""

    parc_root: Path
    state_root: Path
    job: dict
    run: Callable[..., engine_proc.CmdResult]
    probe: Callable[..., object]
    host_check: Callable[..., list]
    budgets: engine_proc.Budgets
    sleep: Callable[[float], object] = time.sleep
    dry_run: bool = False

    @property
    def journal_root(self) -> Path:
        return engine_journal.journal_root(self.state_root)

    @property
    def job_dir(self) -> Path:
        return engine_journal.job_dir(self.journal_root, str(self.job["id"]))

    @property
    def work_dir(self) -> Path:
        return engine_journal.work_root(self.state_root) / str(self.job["id"])

    @property
    def hub_dir(self) -> Path:
        return self.parc_root / "HUB_base"

    @property
    def meta_dir(self) -> Path:
        return self.parc_root

    @property
    def project(self) -> str:
        return self.hub_dir.name.lower()

    def log(self, step: str) -> Path:
        return self.job_dir / "logs" / f"{step}.log"


# ── Petits utilitaires partagés par toutes les étapes ────────────────────────


def _save(tx: HubTx, state: str, **fields) -> dict:
    """Change l'état sur disque et synchronise le job de la transaction."""
    updated = engine_journal.set_state(tx.journal_root, str(tx.job["id"]),
                                       state, **fields)
    tx.job.clear()
    tx.job.update(updated)
    return updated


def _verdict(reason: str, detail: str, *, from_version: str | None = None,
             to_version: str | None = None,
             remedy: str | None = None) -> dict:
    return {"reason": reason, "from_version": from_version,
            "to_version": to_version, "detail": detail, "remedy": remedy}


def _fail(tx: HubTx, error: TxError, *, from_version: str | None = None,
          to_version: str | None = None) -> None:
    """Termine le job en ``failed`` avec la catégorie et le remède de l'erreur."""
    _save(tx, "failed",
          verdict=_verdict(error.reason, error.detail,
                           from_version=from_version, to_version=to_version,
                           remedy=error.remedy),
          error=error.detail or error.reason)


def _read_or_empty(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _live_version(tx: HubTx) -> str | None:
    return _read_or_empty(tx.hub_dir / "VERSION").strip() or None


def _write_plan(tx: HubTx, plan: dict) -> None:
    engine_journal.write_json_atomic(tx.job_dir / "plan.json", plan)


def _release_workspace(tx: HubTx,
                       worktree_items: list[tuple[Path, str, Path]]) -> None:
    """Libère les worktrees et supprime l'espace de travail (fin de job)."""
    if worktree_items:
        engine_git.release_worktrees(tx.run, worktree_items,
                                     log_path=tx.log("workspace"))
    shutil.rmtree(tx.work_dir, ignore_errors=True)


# ── Lecture du compose et des images ─────────────────────────────────────────


def build_services(compose_text: str) -> list[str]:
    """Services qui portent un bloc ``build:``, dans l'ordre du fichier.

    Lecture stdlib, sans YAML : clés de service à deux espaces sous
    ``services:``, blocs ``build:`` à quatre (convention du parc).
    """
    services: list[str] = []
    in_services = False
    current: str | None = None
    for raw in compose_text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_services = stripped == "services:"
            current = None
            continue
        if not in_services:
            continue
        key = stripped.split("#", 1)[0].strip()
        if indent == 2 and key.endswith(":"):
            current = key[:-1].strip()
            continue
        if current is not None and key == "build:" and current not in services:
            services.append(current)
    return services


def image_name(project: str, service: str, tag: str = "latest") -> str:
    """Nom d'image attendu par le ``up -d`` vivant : les composes du parc ne
    déclarent pas d'``image:`` → ``<projet>-<service>:<tag>`` (spéc §7)."""
    return f"{project}-{service}:{tag}"


def db_target(tx: HubTx) -> tuple[str, str, str]:
    """(conteneur, utilisateur, base) lus dans le ``.env`` vivant : le
    conteneur du Hub est ``hub-db``, ``POSTGRES_USER`` (défaut ``hubadmin``)
    et ``POSTGRES_DB`` (défaut ``hub_auth``)."""
    values = env_manager.read_env(tx.hub_dir / ".env")
    return ("hub-db",
            values.get("POSTGRES_USER") or "hubadmin",
            values.get("POSTGRES_DB") or "hub_auth")


# ── Étapes internes de la préparation ────────────────────────────────────────


def _resolve_submodules(tx: HubTx, target_sha: str, pat: str | None,
                        fetch_log: Path) -> tuple[str | None, str, list[tuple[str, str]]]:
    """Fetch de chaque sous-module du ``.gitmodules`` cible (branche
    ``main`` par défaut) puis contrôle du gitlink : ``(to_version, chemin
    HUB_base, [(chemin, sha figé), …])``. ``TxError("source")`` sinon."""
    modules = engine_git.gitmodules_at(tx.run, tx.meta_dir, target_sha,
                                       log_path=fetch_log)
    links = engine_git.gitlink_shas(tx.run, tx.meta_dir, target_sha,
                                    log_path=fetch_log)
    resolved: list[tuple[str, str]] = []
    hub_rel: str | None = None
    to_version: str | None = None
    for name, info in modules.items():
        path = info.get("path") or name
        live = tx.parc_root / path
        if not (live / ".git").exists():
            raise TxError("source", f"sous-module {path} absent du parc vivant",
                          remedy=f"git -C {tx.parc_root} submodule update --init --recursive")
        url = engine_git.effective_submodule_url(tx.run, tx.meta_dir, name,
                                                 info.get("url") or "",
                                                 log_path=fetch_log)
        engine_git.fetch_ref(tx.run, live, url, SUBMODULE_BRANCH, pat=pat,
                             log_path=fetch_log, timeout=tx.budgets.fetch)
        link_sha = links.get(path)
        if link_sha is None:
            raise TxError("source",
                          f"le méta cible ne fige pas le sous-module {path}",
                          remedy="vérifier la branche suivie du méta")
        if not engine_git.has_commit(tx.run, live, link_sha, log_path=fetch_log):
            raise TxError(
                "source",
                f"le commit figé du sous-module {path} ({link_sha[:7]}) est "
                "introuvable dans la branche suivie de la source",
                remedy="vérifier la source : le pointeur du méta doit exister côté source")
        resolved.append((path, link_sha))
        if name == "HUB_base":
            hub_rel = path
            to_version = engine_git.target_version(tx.run, live, link_sha,
                                                   log_path=fetch_log)
    if hub_rel is None:
        raise TxError("source", "le méta cible ne déclare pas de sous-module HUB_base",
                      remedy="vérifier la branche suivie du méta")
    return to_version, hub_rel, resolved


def _prepare_env(tx: HubTx, target_hub: Path) -> dict:
    """Calcule le ``.env`` final UNE fois : fusion de l'``.env.example`` de
    la cible dans l'``.env`` vivant, puis valeurs déjà fournies
    (``job["request"]["values"]``). Écrit 0600 dans l'espace de travail et
    retourne ``{"added", "removed", "missing_required"}`` pour le plan."""
    example_text = _read_or_empty(target_hub / ".env.example")
    compose_texts = [_read_or_empty(path)
                     for path in sorted(target_hub.glob("docker-compose*.yml"))]
    required = engine_env.required_vars(*compose_texts)
    merge = engine_env.merge_env(example_text,
                                 _read_or_empty(tx.hub_dir / ".env"), required)
    values = dict((tx.job.get("request") or {}).get("values") or {})
    final_text = engine_env.apply_values(merge.text, values)
    missing = sorted(key for key in required
                     if not engine_env.parse_env(final_text).get(key, "").strip())
    env_path = target_hub / ".env"
    env_path.write_text(final_text, encoding="utf-8")
    os.chmod(env_path, 0o600)
    return {"added": merge.added, "removed": merge.removed,
            "missing_required": missing}


def _build(tx: HubTx, target_hub: Path) -> None:
    """Build des images dans l'espace de travail, par ``docker compose -p
    <projet> build`` direct — jamais ``make build``, qui relancerait
    ``sync-env`` (spéc §7)."""
    result = tx.run(["docker", "compose", "-p", tx.project, "build"],
                    cwd=target_hub, log_path=tx.log("build"),
                    timeout=tx.budgets.build)
    if result.returncode != 0:
        raise TxError("build",
                      f"docker compose -p {tx.project} build a échoué "
                      f"(code {result.returncode})",
                      remedy="voir logs/build.log dans le dossier du job")


def _verify_images(tx: HubTx, images_expected: list[str]) -> None:
    """Contrôle local des tags d'images attendus par le ``up -d`` vivant —
    « la bascule ne build pas » est une garantie vérifiée (spéc §7)."""
    missing: list[str] = []
    for name in images_expected:
        result = tx.run(["docker", "image", "inspect", name],
                        log_path=tx.log("images"),
                        timeout=_IMAGE_INSPECT_TIMEOUT)
        if result.returncode != 0:
            missing.append(name)
    if missing:
        raise TxError("image_missing",
                      "images attendues par la bascule introuvables : "
                      + ", ".join(missing),
                      remedy="relancer la préparation : le build doit précéder "
                             "la vérification des images")


def _finish_already_up_to_date(tx: HubTx, source_url: str, target_sha: str,
                               from_version: str | None) -> dict:
    """Court-circuit « déjà à jour » (spéc §7, idempotence) : job
    ``succeeded``, aucun espace de travail, aucune image."""
    plan = {
        "kind": tx.job.get("kind"),
        "subject": tx.job.get("subject"),
        "from_version": from_version,
        "to_version": from_version,
        "target_sha": target_sha,
        "source_url": source_url,
        "env": {"added": [], "removed": [], "missing_required": []},
        "host_steps": [],
        "already_up_to_date": True,
        "images_expected": [],
        "project": tx.project,
    }
    _write_plan(tx, plan)
    _save(tx, "succeeded", plan=plan,
          versions={"from": from_version, "to": from_version},
          verdict=_verdict("already_up_to_date", "le parc est déjà à la cible",
                           from_version=from_version, to_version=from_version))
    return plan


# ── La préparation ───────────────────────────────────────────────────────────


def prepare(tx: HubTx) -> dict | None:
    """Prépare la mise à jour du Hub et retourne le plan (``None`` en cas
    d'échec). États de sortie : ``awaiting_approval``, ``blocked_host_step``,
    ``succeeded`` (``already_up_to_date`` ou ``dry_run``) ou ``failed``
    (verdict ``prechecks``/``disk``/``source``/``build``/``image_missing``).
    Rien de vivant n'est touché."""
    from_version: str | None = _live_version(tx)
    to_version: str | None = None
    worktree_items: list[tuple[Path, str, Path]] = []
    _save(tx, "preparing", step="prechecks")
    try:
        problems = [finding for finding
                    in park_checks.run_update_prechecks(tx.parc_root)
                    if not finding.ok]
        if problems:
            raise TxError(
                "prechecks",
                " ; ".join(f"{f.check} : {f.detail}" for f in problems),
                remedy=" ; ".join(f.remedy for f in problems if f.remedy) or None)
        usage = hub_state.get_disk_usage()
        if usage.percent_free < MIN_PERCENT_FREE:
            raise TxError(
                "disk",
                f"disque presque plein : {usage.percent_free} % libre "
                f"(garde : {MIN_PERCENT_FREE:g} % minimum)",
                remedy="libérer de l'espace disque avant de relancer la mise à jour")

        _save(tx, "preparing", step="fetch")
        config = engine_git.load_source_config(tx.state_root)
        source_url = engine_git.resolve_source_url(tx.meta_dir, config.url)
        fetch_log = tx.log("fetch")
        target_sha = engine_git.fetch_ref(tx.run, tx.meta_dir, source_url,
                                          META_BRANCH, pat=config.pat,
                                          log_path=fetch_log,
                                          timeout=tx.budgets.fetch)
        if target_sha == engine_git.head_sha(tx.run, tx.meta_dir,
                                             log_path=fetch_log):
            return _finish_already_up_to_date(tx, source_url, target_sha,
                                              from_version)
        to_version, hub_rel, submodules = _resolve_submodules(
            tx, target_sha, config.pat, fetch_log)

        _save(tx, "preparing", step="workspace")
        tx.work_dir.parent.mkdir(parents=True, exist_ok=True)
        worktree_items = [(tx.meta_dir, target_sha, tx.work_dir)]
        worktree_items += [(tx.parc_root / path, sha, tx.work_dir / path)
                           for path, sha in submodules]
        engine_git.materialize(tx.run, worktree_items,
                               log_path=tx.log("workspace"))
        target_hub = tx.work_dir / hub_rel

        _save(tx, "preparing", step="env")
        env_info = _prepare_env(tx, target_hub)

        _save(tx, "preparing", step="host_steps")
        found_steps = list(tx.host_check(tx.run, tx.parc_root,
                                         log_path=tx.log("host_steps"),
                                         timeout=tx.budgets.host_check))
        compose_text = _read_or_empty(target_hub / "docker-compose.yml")
        plan = {
            "kind": tx.job.get("kind"),
            "subject": tx.job.get("subject"),
            "from_version": from_version,
            "to_version": to_version,
            "target_sha": target_sha,
            "source_url": source_url,
            "env": env_info,
            "host_steps": found_steps,
            "already_up_to_date": False,
            "images_expected": [image_name(tx.project, service)
                                for service in build_services(compose_text)],
            "project": tx.project,
        }
        if found_steps:
            # arrêt AVANT toute mutation : pas de build, pas d'image
            plan["remedy"] = engine_host.HOST_STEP_REMEDY
            _write_plan(tx, plan)
            _save(tx, "blocked_host_step", plan=plan,
                  versions={"from": from_version, "to": to_version},
                  verdict=_verdict(
                      "host_steps",
                      "étapes hôte requises : "
                      + "; ".join(str(step.get("detail") or step.get("id") or "?")
                                  for step in found_steps),
                      from_version=from_version, to_version=to_version,
                      remedy=engine_host.HOST_STEP_REMEDY))
            return plan

        _save(tx, "preparing", step="build")
        _build(tx, target_hub)
        _save(tx, "preparing", step="images")
        _verify_images(tx, plan["images_expected"])

        _write_plan(tx, plan)
        if tx.dry_run:
            _release_workspace(tx, worktree_items)
            _save(tx, "succeeded", plan=plan,
                  versions={"from": from_version, "to": to_version},
                  verdict=_verdict("dry_run",
                                   "simulation : aucun changement appliqué",
                                   from_version=from_version,
                                   to_version=to_version))
            return plan
        _save(tx, "awaiting_approval", plan=plan,
              versions={"from": from_version, "to": to_version})
        return plan
    except TxError as error:
        _fail(tx, error, from_version=from_version, to_version=to_version)
        _release_workspace(tx, worktree_items)
        return None
    except engine_git.SourceError as error:
        _fail(tx, TxError("source", str(error)),
              from_version=from_version, to_version=to_version)
        _release_workspace(tx, worktree_items)
        return None

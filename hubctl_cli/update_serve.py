# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""`hubctl update serve` — statut + job de mise à jour du parc.

Brique hôte du feature « Centre de mises à jour » : état git par composant
(méta + submodules déclarés dans ``.gitmodules``), consommé par la route
GET /update/status, et exécution du job ``hubctl update hub``, consommé
par POST /update/run + GET /update/job (Task 3 — shapes JSON = contrat,
spec §5.1/§5.2).

Contraintes (spec §5.1) :
- stdlib uniquement : réutilise ``park_checks._run`` (git non-interactif
  ``GIT_TERMINAL_PROMPT=0``, timeout HUBCTL_GIT_TIMEOUT) et
  ``park_checks._submodule_paths`` par import — aucune dépendance nouvelle,
  aucune logique git recopiée ;
- un composant en échec ne fait JAMAIS échouer la collecte globale : son
  entrée porte ``error`` et les champs calculables sur les refs locales ;
- cache mémoire TTL ``_STATUS_TTL`` (60 s) : le rafraîchissement UI est
  gratuit ; ``force=True`` (équivalent ``?refresh=1``) contourne le cache.

Shape (contrat) :
- :func:`collect_update_status` → ``{"service": "ok", "checked_at":
  <ISO8601>, "meta": <component>, "components": {rel_path: <component>}}`` ;
- ``<component>`` = ``{"name", "path", "version", "version_target",
  "branch", "commits_behind", "dirty", "drifted", "deployment",
  "update_available", "error"}`` ;
  ``version`` = ``VERSION`` local (à défaut champ ``version`` du
  ``package.json`` pour les composants JS, sinon ``None``) ;
  ``version_target`` = ``git show origin/main:<fichier>`` (lisible sans
  toucher à l'arbre local, ``None`` si absent) ;
  ``drifted`` = rel_paths des submodules dont le HEAD local ≠ gitlink
  enregistré par le méta (calculé pour l'entrée méta, ``[]`` pour un
  submodule) ; ``drifted`` est figé à ``[]`` quand le méta est en
  déploiement (HEAD détaché) ;
  ``deployment`` = True uniquement si le HEAD du dépôt est DÉTACHÉ
  (``park_checks._detached_head``) — l'état que pose ``git clone`` +
  ``submodule update`` sur tout déploiement ; False pour un checkout de
  développement (HEAD branché), méta inclus ;
  ``update_available`` du méta = ``commits_behind > 0 or drifted`` —
  une mise à jour réalignera les pointeurs (spec §5.1) ; pour un
  submodule, ``commits_behind > 0`` seul ; dans les DEUX cas, un
  composant ``deployment`` (HEAD détaché) ne peut pas « tirer »
  origin/main (la mise à jour passe par le méta) → ``False`` même en
  retard : le retard reste MESURÉ dans ``commits_behind``, mais ne se
  traduit plus en faux « à mettre à jour » permanent (retour VM 26/11).

File de jobs du moteur (tâche 13, spec §6/§8 — détail dans engine_journal
et engine_tx) :
- l'état des jobs vit SUR DISQUE, dans ``~/.config/hubctl/journal/<id>/``
  (``job.json`` atomique + ``events.jsonl`` append-only) — la source de
  vérité survit aux redémarrages du service comme du Hub ; le démon ne
  pilote JAMAIS l'état d'un job : chaque job tourne dans un
  SOUS-PROCESSUS neuf (``<parc>/hubctl engine run <id>``, lancé par
  ``engine_spawn``, retour sans timeout global — les budgets vivent dans
  le job) qui écrit son verdict au journal ;
- :func:`create_job` (POST /jobs) : file série globale — 409 tant qu'un
  exécutant vit, demandes d'attente dépassées du même sujet annulées ;
  jobs ``hub`` et ``app`` (Livraison 2, tâche 10) : la demande d'une
  transaction d'app (``mode``, ``identity``, ``values``) voyage dans
  ``request``, sous la garde secrets récursive du journal ;
- :func:`recover_jobs` : reprise après coupure au démarrage et à chaque
  balayage (60 s) — bascule attestée → retour arrière, sinon
  ``interrupted`` ; attentes expirées (24 h) → ``cancelled`` ;
- :func:`start_workers` : balayage + ouvrier unique (le plus ancien job
  exécutable, lancé puis attendu, jamais de timeout global) ;
- listes (livraison 3, tâche 2) : ``GET /jobs?compact=1`` (vues sans
  ``log_tail`` : le miroir du Hub relit la liste toutes les 2 s) et
  ``?active=1`` (jobs non terminaux seuls : le garde-fou atelier y lit ceux
  qui vivent sur une app) — combinables.

Interface legacy (tâche 14) : POST /update/run et GET /update/job
gardent forme et codes pour HUB_base — :func:`legacy_run` crée un job
auto-approuvé (``(202, {"job": ...})`` ou ``(409, {"detail": "update
deja en cours", ...})``), :func:`legacy_job_view` traduit le dernier job
``hub`` du journal en ``success``/``failed``/``running``/``idle`` avec
``started_at``/``finished_at``/``exit_code``/``log_path``/``tail``.

Serveur HTTP (contrat, spec §4.1) :
- mêmes mécaniques que ``atelier_serve`` (ThreadingHTTPServer stdlib,
  auth header ``X-Atelier-Token`` comparé en constant-time, token par
  défaut ``~/.config/hubctl/atelier_token`` lu au démarrage) ;
  ``/health`` SANS auth (liveness, ne divulgue rien) ;
- GET /update/status → :func:`collect_update_status` (``?refresh=1`` →
  ``force=True``), GET /update/job → :func:`read_job_state` (proxifié
  tel quel par le Hub), POST /update/run → :func:`start_update` (body
  JSON optionnel ``{"dry_run": bool}``, défaut False ; 202/409
  passthrough du couple ``(code, payload)``) ;
- GET /stats → :func:`hubctl_cli.stats.get_stats` (métriques hôte pour
  le cockpit de l'admin Hub : uptime, CPU, RAM, disque, charge — même
  auth token que les routes /update, PAS publique) ;
- Endpoints ``/repair/*`` (auto-réparation phase 1, plan Task 4) :
  GET /repair/status (état du dernier cycle relu du DISQUE — 404
  ``{"state": "idle"}`` si jamais de cycle), POST /repair/run (cycle
  asynchrone sur le worker unique, 409 si job update ou cycle repair
  en cours — frais), POST /repair/apply (applique UN remède référencé
  par l'identifiant de SA propre liste dans ``repair/state.json`` —
  whitelist structurée du moteur, JAMAIS une commande reçue du réseau).
  Même auth X-Atelier-Token que /update ; l'état vit dans le state_dir
  canonique de ``repair_engine`` (partagé avec le one-shot du timer) ;
- réglage « Source » (livraison 3, tâche 2) : ``GET /source`` rend
  ``{"url": str, "pat_set": bool}``, ``PUT /source`` (corps
  ``{"url"?, "pat"?}``) fait écrire le réglage sur l'hôte par le démon — le
  Hub ne peut pas y écrire : le PAT n'y transite que par le corps de la
  requête et le fichier ``update_source.pat`` (0600, atomique,
  :func:`engine_git.save_source_config`), jamais dans une réponse, un
  message d'erreur ou une ligne de journal ;
- le handler ne lève JAMAIS : chaque route répond un JSON (400 body
  invalide, 404 route inconnue, 405 méthode interdite, 500 générique en
  dernier recours — même convention atelier_serve).
"""
from __future__ import annotations

import contextlib
import copy
import hmac
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from hubctl_cli import engine_git, engine_host, engine_journal, engine_tx
from hubctl_cli import engine_identity, engine_proc
from hubctl_cli import hub_state
from hubctl_cli import __version__ as _HUBCTL_VERSION
from hubctl_cli import park_checks, stats
from hubctl_cli.engine_git import code_fingerprint

logger = logging.getLogger(__name__)

# Durée de vie (secondes) du cache statut : le front rafraîchit souvent,
# un seul cycle de fetch par minute suffit (spec §5.1).
_STATUS_TTL: float = 60.0
_STATUS_CACHE: dict | None = None
_STATUS_TS: float = 0.0

# Dernières lignes du log embarquées dans l'état final : le front affiche
# le verdict sans re-télécharger tout le log (spec §5.2).
_TAIL_LINES: int = 50

# GET /jobs rend les `_JOBS_LIST_LIMIT` plus récents. Avec `active=1`, le
# filtre porte sur TOUT le journal et la limite s'applique après : un job en
# attente (approbation, étape hôte, reprise) peut dater de plus de 50 jobs
# tout en vivant sur son app — le garde-fou atelier doit le voir.
_JOBS_LIST_LIMIT: int = 50
_JOBS_UNLIMITED: int = 1 << 30

# Réglage « Source » : un seul réglage à la fois (le serveur est threadé).
_SOURCE_LOCK = threading.Lock()

# ── File de jobs du moteur (tâche 13, spec §6 et §8) ────────────────────────

# Balayage de reprise : au démarrage puis toutes les 60 s (spec §8) — un
# reboot ou un kill du démon converge, les jobs actifs sans exécutant sont
# rattachés (retour arrière si la bascule avait commencé, sinon `interrupted`).
_ENGINE_SCAN_INTERVAL: float = 60.0

# Veille de l'ouvrier quand la file est vide : aucun timeout GLOBAL jamais
# posé sur un job — les budgets par étape vivent DANS le job (Budgets).
_WORKER_IDLE_POLL: float = 2.0

# Une demande d'attente (approbation, étape hôte, reprise) expire après
# 24 h : espace de travail purgé, job `cancelled` (spec §7-2, §8).
_JOB_EXPIRE_AFTER: float = 24 * 3600.0

# États qu'un nouveau job peut annuler (demandes d'attente dépassées du
# même sujet, sans exécutant vivant) — les états actifs relèvent de la
# reprise (`recover_jobs`), jamais d'un simple renouvellement.
_STALE_WAITING_STATES = frozenset(
    {"queued", "awaiting_approval", "blocked_host_step", "interrupted"})

# États qu'un exécutant peut reprendre immédiatement (`RUNNABLE_STATES`) :
# `queued` ; `awaiting_approval` approuvé (ou auto) ; `blocked_host_step`
# avec `recheck` ; `interrupted` avec `resume` ; `rolling_back` (posé par
# la reprise). Le filtre exact est `_is_runnable` (conditions sur request).
RUNNABLE_STATES = frozenset(
    {"queued", "awaiting_approval", "blocked_host_step", "interrupted",
     "rolling_back"})

# Transitions d'attente : pour chaque drapeau de reprise, l'état EXACT où il
# a un sens et le nom de l'action dans le refus. Ailleurs, il ne serait
# consommé qu'à la prochaine interruption du job (le job le consomme UNE
# fois, en reprenant) : un double clic dans la fenêtre de consommation en
# posait un périmé — la route n'accepte le clic que dans cet état (409 sinon).
_WAITING_STATES = {"resume": ("interrupted", "reprise"),
                   "recheck": ("blocked_host_step", "recontrôle")}

# Refus d'un sujet de job d'app à la soumission (démon) : validation
# minimale, la vraie validation de l'identité vit dans le job.
_APP_SUBJECT_ERROR = (
    "subject invalide : un job d'app exige un subject non vide, différent "
    'de "hub" et sans séparateur de chemin')

# Refus d'un sujet de retour manuel (livraison 4) : même forme que les apps,
# « hub » compris — le sujet du retour est celui du job d'origine à défaire.
_ROLLBACK_SUBJECT_ERROR = (
    "subject invalide : un retour manuel exige un subject non vide et sans "
    "séparateur de chemin")

# Modes de transaction d'app lus par POST /jobs (défaut `update`).
_APP_MODES = ("update", "install")

# Recette atelier_serve (vault/backup) : worker UNIQUE + verrou du CYCLE
# REPAIR (les jobs de mise à jour relèvent de la file du moteur, tâche 13).
# Le bool mémoire sert uniquement au refus 409 concurrent du cycle repair
# — la source de vérité de l'état est le fichier sur disque.
_EXECUTOR = ThreadPoolExecutor(max_workers=1)
_REPAIR_LOCK = threading.Lock()
# Dossier d'état de réparation → instant de démarrage du cycle que le worker
# exécute encore. Par dossier (pas un booléen global) : deux serveurs dans un
# même processus — cas des suites de tests — ne se bloquent pas mutuellement ;
# en production il n'y a qu'un dossier.
_REPAIR_RUNNING: dict[str, datetime] = {}


def _parse_iso(value) -> datetime | None:
    """ISO8601 → datetime conscient (tz locale si absent) ; valeur absente ou
    illisible → ``None``. Jamais d'exception."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed.astimezone() if parsed.tzinfo is None else parsed


def _read_version(repo: Path, ref: str = "HEAD") -> str | None:
    """Version d'un composant : ``VERSION`` brut, sinon ``package.json``,
    sinon ``None``.

    ``ref="HEAD"`` lit l'arbre local ; toute autre ref (``origin/main``)
    passe par ``git show ref:<fichier>`` — sans toucher à l'arbre local.
    """
    for name in ("VERSION", "package.json"):
        if ref == "HEAD":
            path = repo / name
            if not path.is_file():
                continue
            try:
                raw = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
        else:
            rc, raw, _err = park_checks._run("git", "show", f"{ref}:{name}",
                                             cwd=repo)
            if rc != 0:
                continue
        if name == "package.json":
            try:
                version = json.loads(raw).get("version")
            except (json.JSONDecodeError, AttributeError):
                continue
            if isinstance(version, str) and version:
                return version
            continue
        raw = raw.strip()
        if raw:
            return raw
    return None


def _meta_drift(parc_root: Path) -> list[str]:
    """Submodules dont le HEAD local ≠ gitlink enregistré par le méta.

    Comparaison purement locale (``git ls-tree HEAD <path>`` côté méta vs
    ``git rev-parse HEAD`` côté submodule, même lecture que
    ``park_checks.check_hub_base``) : un submodule en avance locale ou
    posé sur un autre commit rend le gitlink méta obsolète — une mise à
    jour du méta réalignera le pointeur (spec §5.1). Ne lève jamais ;
    submodule non initialisé ou comparaison illisible → ignoré.
    """
    drifted: list[str] = []
    for rel in sorted(park_checks._submodule_paths(parc_root)):
        sub = parc_root / rel
        if not (sub / ".git").exists() and not (sub / ".git").is_file():
            continue  # jamais initialisé : pas de HEAD local à comparer
        rc, out, _ = park_checks._run("git", "ls-tree", "HEAD", rel,
                                      cwd=parc_root)
        parts = out.split() if rc == 0 else []
        recorded = parts[2] if len(parts) > 2 else None
        if recorded is None:
            continue
        rc, local, _ = park_checks._run("git", "rev-parse", "HEAD", cwd=sub)
        if rc == 0 and local.strip() and local.strip() != recorded:
            drifted.append(rel)
    return drifted


def _component_status(parc_root: Path, rel: str) -> dict:
    """Statut git d'un composant (``rel="."`` → méta). Ne lève jamais.

    Échecs isolés dans ``error`` : fetch impossible → on continue sur les
    refs locales (le fetch précédent, jamais de diagnostic destructeur) ;
    sous-repo non initialisé → ``error="not initialized"``. Pour le méta,
    ``drifted`` liste les submodules désalignés (``_meta_drift``) et
    alimente ``update_available``. ``deployment`` (HEAD détaché — l'état
    posé par ``git clone`` + ``submodule update``) sérialisé pour TOUS les
    composants : un déploiement ne « tire » jamais origin/main, donc son
    ``update_available`` reste False même en retard (statut honnête, le
    retard reste visible dans ``commits_behind``) ; un HEAD branché
    (checkout de développement) garde la logique habituelle.
    """
    repo = parc_root if rel == "." else parc_root / rel
    entry: dict = {
        "name": parc_root.name if rel == "." else Path(rel).name,
        "path": rel,
        "version": None,
        "version_target": None,
        "branch": None,
        "commits_behind": 0,
        "dirty": False,
        "drifted": [],
        "deployment": False,
        "update_available": False,
        "error": None,
    }
    if not (repo / ".git").exists() and not (repo / ".git").is_file():
        entry["error"] = "not initialized"
        return entry

    frc, _fout, ferr = park_checks._run("git", "fetch", "--prune", "origin",
                                        cwd=repo)
    if frc != 0:
        # détail stderr tronqué : le front affiche la cause sans ouvrir le log
        entry["error"] = f"fetch failed: {ferr.strip()[:120]}"

    rc, out, _ = park_checks._run("git", "rev-parse", "--abbrev-ref", "HEAD",
                                  cwd=repo)
    if rc == 0 and out and out != "HEAD":
        entry["branch"] = out  # HEAD détaché → None (convention park_checks)

    rc, out, _ = park_checks._run("git", "rev-list", "--count",
                                  "HEAD..origin/main", cwd=repo)
    if rc == 0 and out.isdigit():
        entry["commits_behind"] = int(out)
    else:
        # refs absentes (jamais fetché, repo vide) → 0 + error
        entry["error"] = entry["error"] or "origin/main introuvable"

    # « sale » = fichiers SUIVIS modifiés seulement (_dirty_tracked) : le
    # non-suivi (artefacts runtime : secrets, uploads…) ne rend plus l'arbre
    # « sale » — même définition que les pré-checks de ``update hub``
    # (Bug 1 volet dirty-check). Échec git → [] → False (comme avant).
    entry["dirty"] = bool(park_checks._dirty_tracked(repo))

    entry["version"] = _read_version(repo)
    entry["version_target"] = _read_version(repo, "origin/main")
    # Statut honnête en déploiement (retour VM 26/11) : un déploiement est
    # en HEAD DÉTACHÉ sur le gitlink (posé par `git clone` + `submodule
    # update`) — `update hub` réaligne le pointeur via le méta, il ne
    # « tire » jamais origin/main du submodule. Annoncer le retard
    # ``commits_behind`` comme une mise à jour disponible y était un faux
    # positif PERMANENT. ``deployment`` est True UNIQUEMENT si HEAD est
    # détaché ; le méta d'un déploiement reste branché → False → logique
    # méta inchangée. Indétermination git (None) jamais lue comme
    # déploiement (convention ``_detached_head``) : lecture stricte du
    # checkout de développement.
    deployment = park_checks._detached_head(repo) is True
    entry["deployment"] = deployment
    if deployment:
        entry["update_available"] = False
    elif rel == ".":
        # spec §5.1 : le méta est aussi « à mettre à jour » quand un gitlink
        # ne pointe plus le HEAD local d'un submodule (drift) — une mise à
        # jour réalignera les pointeurs. Entrées submodules : commits_behind
        # seul (elles ne portent pas de pointeurs).
        entry["drifted"] = _meta_drift(parc_root)
        entry["update_available"] = (entry["commits_behind"] > 0
                                     or bool(entry["drifted"]))
    else:
        entry["update_available"] = entry["commits_behind"] > 0
    return entry


def collect_update_status(parc_root: Path, *, force: bool = False) -> dict:
    """Statut complet du parc (méta + submodules initialisés), cache TTL.

    Cache mémoire MONO-PARC (contrat) : le serveur hôte n'observe qu'UN
    seul parc — le cache n'est PAS indexé par parc_root ; appeler avec un
    parc différent suppose ``force=True`` ou un cache vierge (tests).
    ``force=True`` ignore le cache et refait le cycle fetch (route
    ``?refresh=1``). Au hit, une copie profonde est renvoyée : le
    consommateur (sérialiseur HTTP) ne peut pas muter le cache interne.
    Les submodules déclarés mais jamais initialisés (répertoire absent)
    sont exclus de ``components``.

    Le cycle fetch d'un cache miss est PARALLÉLISÉ : méta + submodules
    sont sondés en même temps dans un ``ThreadPoolExecutor`` (workers
    bornés — chaque tâche étant un ``git fetch`` réseau ~1,7 s, la
    collecte d'un parc complet reste proche du coût d'UN dépôt). La
    logique par dépôt reste exactement ``_component_status`` (jamais de
    levée, contrats d'erreur inchangés) ; les résultats sont regroupés
    dans le même ordre qu'avant et le cache n'est écrit qu'après
    résolution complète.
    """
    global _STATUS_CACHE, _STATUS_TS
    parc_root = Path(parc_root)
    now = time.monotonic()
    if not force and _STATUS_CACHE is not None and (now - _STATUS_TS) < _STATUS_TTL:
        return copy.deepcopy(_STATUS_CACHE)

    rels = [rel for rel in sorted(park_checks._submodule_paths(parc_root))
            if (parc_root / rel).is_dir()]
    tasks: list[str] = [".", *rels]  # "." = méta, en tête — même shape qu'avant
    with ThreadPoolExecutor(max_workers=min(32, len(tasks))) as pool:
        collected = list(pool.map(lambda rel: _component_status(parc_root, rel),
                                  tasks))
    meta = collected[0]
    components: dict[str, dict] = dict(zip(rels, collected[1:]))

    status = {
        "service": "ok",
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "meta": meta,
        "components": components,
    }
    _STATUS_CACHE = status
    _STATUS_TS = now
    return status


def collect_app_update_status(parc_root: Path, slug: str) -> tuple[int, dict]:
    """Statut de mise à jour d'UNE app gérée : la cible est la VERSION de
    ``origin/main`` du dépôt ``APPS/<folder>`` — ce que le moteur applique
    réellement (plan 3.127.2), pas un tag GitHub. L'app est résolue par
    ``engine_identity.resolve_app_identity`` (lecture du ``.env`` de
    ``APPS/``, le dossier qui déclare ``APP_SLUG=<slug>``), puis le statut
    git du dossier est collecté par ``_component_status`` (jamais de
    levée) et enrichi de ``slug`` et ``checked_at``.

    Retour ``(code, payload)`` — JAMAIS de levée (convention du handler) :
    - slug non simple (vide, ``/`` ou ``\\`` — même garde que
      ``create_job``) → 400 ``{"error": "invalid_slug"}`` ;
    - ``IdentityError`` de raison ``not_found`` (aucun dossier de
      ``APPS/`` ne déclare ce slug : app non clonée sur l'hôte)
      → 404 ``{"error": "not_found"}`` — le Hub dégrade proprement
      (fallback GitHub, démon ancien compris) ;
    - toute autre ``IdentityError`` (``slug_mismatch``,
      ``duplicate-slug``…) → 400 ``{"error": <raison>, "detail":
      <lisible>}`` ;
    - sinon 200, entry ``_component_status`` + ``slug`` + ``checked_at``.

    Fetch ciblé à CHAQUE appel (~1,7 s, assumé) : PAS de cache
    module-level (la source de cache est le front) et JAMAIS d'écriture
    dans ``_STATUS_CACHE`` — ce cache est MONO-PARC par contrat
    (``collect_update_status``), un statut ciblé n'y a pas sa place.
    """
    if (not isinstance(slug, str) or not slug
            or "/" in slug or "\\" in slug):
        return 400, {"error": "invalid_slug",
                     "detail": "slug absent, vide ou avec séparateur de chemin"}
    try:
        identity = engine_identity.resolve_app_identity(
            engine_proc.run, parc_root, slug)
    except engine_identity.IdentityError as error:
        if error.reason == "not_found":
            return 404, {"error": "not_found"}
        return 400, {"error": str(error.reason or "identity"),
                     "detail": error.detail}
    entry = _component_status(parc_root, f"APPS/{identity.folder}")
    entry["slug"] = slug
    entry["checked_at"] = datetime.now().astimezone().isoformat(
        timespec="seconds")
    return 200, entry


# ── Interface legacy (adaptateurs du moteur, tâche 14) ──────────────────────
# ``update_state.json`` n'est plus écrit : l'état des jobs vit dans le
# journal du moteur (``~/.config/hubctl/journal/<id>/``). La lecture et
# les routes /update/* traduisent le dernier job ``hub`` du journal dans
# la forme historique — forme et codes inchangés pour HUB_base.


def _now_iso() -> str:
    """Horodatage ISO8601 local, même format que ``checked_at`` (Task 1)."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _write_state(state_file: Path, payload: dict) -> None:
    """État du job → JSON atomique (``.tmp`` + ``os.replace``) : un
    lecteur concurrent (GET /update/job) ne lit jamais un état à moitié
    écrit, et un service tué en pleine écriture laisse au pire un
    ``.tmp`` orphelin — pas un état corrompu."""
    state_file = Path(state_file)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_file.with_name(state_file.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, state_file)


def read_job_state(state_file: Path) -> dict:
    """Contenu brut de ``update_state.json`` (lecture legacy, consommée
    par ``repair_engine`` pour sa détection passive).

    La garde d'obsolescence de l'ancien cycle est RETIRÉE (tâche 14) :
    la reprise du moteur (``recover_jobs``, démarrage + balayage 60 s)
    remplace le déchiffrement d'un ``running`` fantôme — plus aucun
    ``running`` n'est écrit dans ce fichier. Jamais d'exception :
    fichier absent ou JSON corrompu → ``{"state": "idle"}``."""
    try:
        data = json.loads(Path(state_file).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {"state": "idle"}
    return data if isinstance(data, dict) else {"state": "idle"}


def _log_tail(log_path: Path, lines: int = _TAIL_LINES) -> list[str]:
    """Les ``lines`` dernières lignes du log (verdict dans l'état final,
    spec §5.2). Jamais d'exception : log absent/illisible → ``[]`` ;
    sortie binaire éventuelle décodée avec ``errors="replace"``."""
    try:
        raw = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return raw.splitlines()[-lines:]


# États du moteur vus ``running`` par l'interface legacy : en file, en
# préparation, en course ou en retour arrière — une mise à jour est
# « en cours » tant que le job n'est pas terminal.
_LEGACY_RUNNING_STATES = frozenset(
    {"queued", "preparing", "running", "rolling_back"})


def _last_hub_job(journal_root: Path) -> dict | None:
    """Le dernier job ``hub`` du journal (le plus récent d'abord) — les
    jobs d'autres ``kind`` (livraisons suivantes) sont ignorés."""
    for job in engine_journal.list_jobs(Path(journal_root), limit=200):
        if job.get("kind") == "hub":
            return job
    return None


def legacy_job_view(journal_root: Path) -> dict:
    """Traduction du dernier job ``hub`` du journal dans la forme legacy
    (contrat GET /update/job, spec §5.2) :
    ``{"state": "idle"|"running"|"success"|"failed", "started_at",
    "finished_at", "exit_code", "log_path", "tail"}``.

    ``queued``/``preparing``/``running``/``rolling_back`` → ``running`` ;
    ``succeeded`` → ``success`` (``exit_code`` 0) ; tout autre état —
    y compris ``blocked_host_step``, ``interrupted``, ``awaiting_approval``,
    ``rolled_back`` — → ``failed`` (``exit_code`` 1) avec dans ``tail``
    la cause et la consigne (l'admin sait quoi faire sans ouvrir le job).
    Aucun job → ``{"state": "idle"}``. ``started_at``/``finished_at``
    viennent de ``created_at``/``updated_at`` du job ; ``log_path`` pointe
    le journal de l'étape courante (à défaut ``runner.log``)."""
    root = Path(journal_root)
    job = _last_hub_job(root)
    if job is None:
        return {"state": "idle"}
    state = str(job.get("state") or "")
    step = str(job.get("step") or "") or "runner"
    log_path = (engine_journal.job_dir(root, str(job.get("id"))) / "logs"
                / f"{step}.log")
    verdict = job.get("verdict") or {}
    tail = _log_tail(log_path)
    if state == "succeeded":
        legacy_state, exit_code = "success", 0
    elif state in _LEGACY_RUNNING_STATES:
        legacy_state, exit_code = "running", None
    else:
        legacy_state, exit_code = "failed", 1
        cause = verdict.get("detail") or job.get("error") or state
        remedy = (engine_host.HOST_STEP_REMEDY if state == "blocked_host_step"
                  else verdict.get("remedy"))
        tail = tail + [f"cause : {cause}"]
        if remedy:
            tail = tail + [f"remède : {remedy}"]
    return {"state": legacy_state, "started_at": job.get("created_at"),
            "finished_at": job.get("updated_at"), "exit_code": exit_code,
            "log_path": str(log_path), "tail": tail}


def legacy_run(journal_root: Path, *,
               dry_run: bool = False) -> tuple[int, dict]:
    """POST /update/run → ``(code, payload)`` — adaptateur du moteur
    (tâche 14), forme et codes INCHANGÉS pour HUB_base.

    Crée un job ``hub`` AUTO-APPROUVÉ (``auto_approve=True`` — le
    ``confirm()`` du navigateur tient lieu d'approbation, limite assumée
    de cette livraison) que l'ouvrier du démon lance dans un
    sous-processus neuf. ``(202, {"job": legacy_job_view(...)})`` ; tant
    qu'un job ``hub`` n'est PAS terminal — en file, en course, en attente
    d'un clic — ``(409, {"detail": "update deja en cours", "job":
    legacy_job_view(...)})`` sans rien soumettre. L'appelant HTTP
    n'attend jamais la course (suivi par GET /update/job)."""
    root = Path(journal_root)
    last = _last_hub_job(root)
    if last is not None and not engine_journal.is_terminal(
            str(last.get("state") or "")):
        return (409, {"detail": "update deja en cours",
                      "job": legacy_job_view(root)})
    code, _payload = create_job(root, kind="hub", subject="hub",
                                dry_run=dry_run, auto_approve=True)
    if code != 202:  # un exécutant vient de surgir entre-temps (ouvrier)
        return (409, {"detail": "update deja en cours",
                      "job": legacy_job_view(root)})
    return 202, {"job": legacy_job_view(root)}


# ── File de jobs du moteur (tâche 13, spec §6 et §8) ────────────────────────
#
# Le démon devient mince : HTTP + dispatch uniquement. Chaque job vit sur
# disque (engine_journal) et tourne dans un SOUS-PROCESSUS neuf
# (`hubctl engine run <id>`, lancé par `engine_spawn`) : le code du job
# suit toujours le disque après une bascule. L'ouvrier unique ne pose
# AUCUN timeout global — le job applique ses propres budgets et le
# passage de témoin est déclenché par le JOB, jamais par le démon.


def runner_alive(journal_root: Path, job_id: str) -> bool:
    """Vrai si l'exécutant noté pour ce job (``runner.pid``) vit encore.
    DÉLÉGUÉ à ``engine_journal.runner_alive`` (bonus ruling 07/12) : le
    démon et le garde one-shot de réparation partagent UNE seule logique de
    vivacité, factorisée dans le journal (source de vérité disque, spec §8).
    """
    return engine_journal.runner_alive(journal_root, job_id)


def record_runner(journal_root: Path, job_id: str, pid: int) -> None:
    """Note le pid de l'exécutant du job (``runner.pid``). L'ÉTAT du job
    reste piloté par le job lui-même (sous-processus, verdict écrit au
    journal) — ce fichier ne sert qu'à la reprise et aux refus 409."""
    path = (Path(engine_journal.job_dir(journal_root, job_id))
            / engine_journal.RUNNER_PID_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{int(pid)}\n", encoding="utf-8")


def _default_spawn(job_id: str, *, parc_root: Path,
                   state_root: Path) -> subprocess.Popen:
    """Lance ``<parc>/hubctl engine run <job-id>`` dans sa propre session,
    retour immédiat, AUCUN timeout global (le job applique ses budgets).
    L'environnement du démon est transmis complet (+ ``HUBCTL_STATE_DIR``
    si posé — il y est déjà) avec ``HUBCTL_ENGINE_PARENT_PID`` et
    ``HUBCTL_ENGINE_FINGERPRINT`` : le passage de témoin (engine.handover,
    spec §19) est déclenché PAR LE JOB quand le code a changé sous les
    pieds du démon. stdout+stderr → ``journal/<id>/logs/runner.log``."""
    log_path = (engine_journal.job_dir(engine_journal.journal_root(state_root),
                                       job_id) / "logs" / "runner.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["HUBCTL_ENGINE_PARENT_PID"] = str(os.getpid())
    env["HUBCTL_ENGINE_FINGERPRINT"] = code_fingerprint(
        Path(__file__).resolve().parent)
    with open(log_path, "ab") as log:
        return subprocess.Popen(
            [str(Path(parc_root) / "hubctl"), "engine", "run", job_id],
            stdin=subprocess.DEVNULL, stdout=log,
            stderr=subprocess.STDOUT, start_new_session=True, env=env)


def _active_runner_job(journal_root: Path) -> dict | None:
    """Le job non terminal dont l'exécutant est vivant, s'il existe (le
    plus récent d'abord) — source de vérité = le disque, jamais la
    mémoire : le statut survit aux redémarrages du démon (spec §8)."""
    root = Path(journal_root)
    for job in engine_journal.list_jobs(root, limit=200):
        if engine_journal.is_terminal(str(job.get("state") or "")):
            continue
        if runner_alive(root, str(job.get("id") or "")):
            return job
    return None


def _is_runnable(job: dict) -> bool:
    """Filtre ``RUNNABLE_STATES`` : l'état seul ne suffit pas, la demande
    du job porte le drapeau qui autorise la reprise de la course."""
    state = str(job.get("state") or "")
    if state == "rolling_back":
        return True  # posé par la reprise : la suite est mécanique
    if state == "queued":
        return True
    if state not in RUNNABLE_STATES:
        return False
    request = dict(job.get("request") or {})
    if state == "awaiting_approval":
        return bool(request.get("approved") or request.get("auto_approve"))
    if state == "blocked_host_step":
        return bool(request.get("recheck"))
    return bool(request.get("resume"))  # interrupted


def create_job(journal_root: Path, *, kind: str, subject: str,
               dry_run: bool = False, auto_approve: bool = False,
               request: dict | None = None) -> tuple[int, dict]:
    """Soumission d'un job → ``(code, payload)`` (routes POST /jobs).

    - ``kind`` ∈ ``{"hub", "app", "rollback"}``, autre nature → ``(400,
      {"erreur": "non géré par cette livraison"})`` ; un job ``hub`` exige
      ``subject == "hub"`` (même 400 sinon) ; un job ``app`` exige un
      ``subject`` non vide, différent de ``"hub"`` et sans séparateur de
      chemin (il sert de nom au dossier du job) → ``(400, {"erreur":
      "subject invalide…"})`` — validation MINIMALE : la vraie validation
      de l'identité d'une app vit dans le job ;
    - ``request`` (demande de transaction d'app : ``mode``, ``identity``,
      ``values``… ; d'un retour manuel : ``restore_of``) est fusionné avec
      les drapeaux, qui sont rangés AU PREMIER NIVEAU de la demande et font
      foi sur toute clé homonyme — c'est là que les lisent ``_is_runnable``
      (``RUNNABLE_STATES``) et ``execute`` ;
    - une demande qui transporterait un secret (garde récursive du journal,
      :func:`engine_journal._refuse_secrets`) → ``(400, {"erreur": …})``,
      refus AVANT toute écriture ;
    - un exécutant vivant → ``(409, {"detail": "un job est déjà en
      cours", "job": <vue>})`` — file série globale ;
    - un cycle de réparation ``running`` FRAIS sur le disque (one-shot
      04:30 du timer) → ``(409, {"detail": "cycle de réparation en
      cours", "repair": <état>})`` (revue I5) : même lecture disque que
      ``start_repair`` (``read_repair_state`` et sa garde
      d'obsolescence) — jamais de fetch/checkout concurrents avec le
      moteur ; la racine d'état est le parent du ``journal_root`` ;
    - un retour manuel (``kind="rollback"``, livraison 4) est gardé AVANT
      toute écriture (cf. :func:`_refuse_rollback_request`) : ``restore_of``
      absent → 400 ; ``dry_run``/``auto_approve`` → 400 (ni simulation ni
      approbation sur un retour manuel) ; job d'origine inconnu ou sans
      point de restauration conservé → 409 ; un job ACTIF du sujet → 409
      (garde de file, validation L4 : la fenêtre « runner mort » est close
      avant le balayage ``recover_jobs``). Accepté, le job porte en plus
      l'identité de l'app d'origine dans sa demande (le payload doit tout
      porter, spec §7-0) ;
    - sinon, toute demande d'attente dépassée du même sujet (``queued``,
      ``awaiting_approval``, ``blocked_host_step``, ``interrupted``) est
      ``cancelled`` et son espace de travail supprimé ;
    - le job est créé (``queued``) ; le payload du job doit tout porter
      (spec §7-0) ; retour ``(202, {"job": job_view(...)})`` immédiat :
      c'est l'ouvrier qui lance l'exécutant.
    """
    if kind not in ("hub", "app", "rollback"):
        return 400, {"erreur": "non géré par cette livraison"}
    if kind == "hub":
        if subject != "hub":
            return 400, {"erreur": "non géré par cette livraison"}
    elif kind == "rollback":
        # le sujet sert de nom de dossier au journal : même forme que les
        # apps, « hub » compris (le retour du Hub est un sujet comme les
        # autres — la mécanique à rejouer est celle du job d'origine)
        if (not isinstance(subject, str) or not subject
                or "/" in subject or "\\" in subject):
            return 400, {"erreur": _ROLLBACK_SUBJECT_ERROR}
    elif (not isinstance(subject, str) or not subject or subject == "hub"
          or "/" in subject or "\\" in subject):
        return 400, {"erreur": _APP_SUBJECT_ERROR}
    request = {**dict(request or {}),
               "dry_run": bool(dry_run), "auto_approve": bool(auto_approve)}
    try:
        engine_journal._refuse_secrets(request)
    except ValueError as error:  # même garde que le journal, en 400 propre
        return 400, {"erreur": str(error)}
    root = Path(journal_root)
    busy = _active_runner_job(root)
    if busy is not None:
        return (409, {"detail": "un job est déjà en cours",
                      "job": job_view(busy, journal_root=root)})
    repair_state = _repair_engine().read_repair_state(root.parent)
    if repair_state.get("cycle_state") == "running":
        return (409, {"detail": "cycle de réparation en cours",
                      "repair": repair_state})
    if kind == "rollback":
        refusal = _refuse_rollback_request(root, str(subject), request)
        if refusal is not None:
            return refusal
        # le payload du job doit tout porter (spec §7-0) : l'identité de
        # l'app d'origine voyage dans la demande — la mécanique d'une app
        # lit ``tx.app_dir``/``tx.project`` dessus, à chaque étape et à
        # chaque reprise (le disque est la source de vérité). Le retour
        # d'un Hub ne porte pas d'identité : rien n'est inventé.
        try:
            origin = engine_journal.read_job(
                root, str(request.get("restore_of") or ""))
        except (engine_journal.JobNotFoundError, ValueError):
            origin = {}
        identity = dict((origin.get("request") or {}).get("identity") or {})
        if identity:
            request["identity"] = identity
    work_root = root.parent / "work"
    for stale in engine_journal.list_jobs(root, limit=200):
        if (str(stale.get("subject") or "") == subject
                and str(stale.get("state") or "") in _STALE_WAITING_STATES):
            stale_id = str(stale.get("id") or "")
            _undo_prepare_tags(root, stale_id)
            engine_journal.set_state(root, stale_id, "cancelled",
                                     error="remplacé par une nouvelle demande")
            shutil.rmtree(work_root / stale_id, ignore_errors=True)
    job = engine_journal.create_job(
        root, kind=kind, subject=subject, request=request)
    return 202, {"job": job_view(job, journal_root=root)}


def _refuse_rollback_request(root: Path, subject: str,
                             request: dict) -> tuple[int, dict] | None:
    """Gardes d'un retour manuel (``kind="rollback"``, livraison 4), lus
    AVANT toute écriture — ``(code, payload)`` pour refuser, ``None`` pour
    passer :

    - ``dry_run`` et ``auto_approve`` : un retour manuel n'a NI simulation
      NI approbation à obtenir → 400 (revue finale) — un drapeau accepté
      puis ignoré ferait croire à une restauration simulée ;
    - ``request.restore_of`` : l'identifiant du job d'origine — absent ou
      vide → ``(400, {"erreur": …})`` ; job inconnu du journal → 409 ;
      job connu mais d'un AUTRE sujet que ``subject`` → 400 (revue finale,
      T1-2 : la garde de file ne se contourne pas en nommant un sujet sans
      job actif — la restauration d'un sujet ne part que du job de CE
      sujet) ;
    - l'origine est une MISE À JOUR (``kind`` ``hub``/``app``) : sinon 409
      (revue finale, Minor 2 — un retour échoué garde sa copie, le
      « rollback du rollback » n'a pas de sens à soumettre) ;
    - le point de restauration de l'origine doit être conservé
      (``restore/manifest.json`` lisible) : c'est LUI que le job copiera —
      sinon 409 (une mise à jour réussie du sujet a pu le purger) ;
    - aucun job ACTIF (``ACTIVE_STATES``) du sujet : même avec un exécutant
      déjà mort, le sujet n'est pas dans un état où le défaire a un sens —
      409 (garde de file, validation L4 : la fenêtre « runner mort » est
      close avant le balayage ``recover_jobs``)."""
    flags = ", ".join(name for name in ("dry_run", "auto_approve")
                      if bool(request.get(name)))
    if flags:
        return (400, {"erreur": f"un retour manuel n'a ni simulation ni "
                                f"approbation à obtenir : {flags} refusé(s) "
                                "sur kind=rollback"})
    origin_id = str(request.get("restore_of") or "")
    if not origin_id:
        return (400, {"erreur": 'body JSON invalide : {"restore_of": '
                                '"<id du job d\'origine>"} attendu'})
    try:
        origin = engine_journal.read_job(root, origin_id)
    except ValueError:
        return (400, {"erreur": "restore_of invalide : identifiant de job "
                                "attendu"})
    except engine_journal.JobNotFoundError:
        return (409, {"detail": f"le job d'origine {origin_id} est inconnu "
                                "du journal"})
    if str(origin.get("subject") or "") != subject:
        return (400, {"erreur": f"le sujet {subject!r} ne correspond pas au "
                                f"job d'origine {origin_id} "
                                f"({origin.get('subject')!r})"})
    if str(origin.get("kind") or "") not in ("hub", "app"):
        # revue finale, Minor 2 : un retour ÉCHOUÉ garde sa copie — le
        # « rollback du rollback » serait soumissible et conclurait côté
        # Hub un rollback_failed au remède mensonger ; l'origine d'un
        # retour manuel est TOUJOURS une mise à jour
        return (409, {"detail": f"le job d'origine {origin_id} n'est pas "
                                f"une mise à jour (kind="
                                f"{origin.get('kind')!r}) : rien à défaire"})
    if not (engine_journal.job_dir(root, origin_id) / "restore"
            / "manifest.json").is_file():
        return (409, {"detail": f"le job d'origine {origin_id} n'a pas de "
                                "point de restauration conservé"})
    for job in engine_journal.list_jobs(root, limit=200):
        if (str(job.get("subject") or "") == subject
                and str(job.get("state") or "")
                in engine_journal.ACTIVE_STATES):
            return (409, {"detail": f"un job est en cours sur {subject} : "
                                    "retour manuel refusé",
                          "job": job_view(job, journal_root=root)})
    return None


def _app_request(body: dict) -> tuple[dict | None, str | None]:
    """Champs de transaction d'app du body de POST /jobs → ``(request,
    None)``, ou ``(None, erreur)`` quand l'enveloppe est mal formée.

    - ``mode`` : ``"update"`` (défaut, posé explicitement dans la demande)
      ou ``"install"`` ; toute autre valeur, absente du domaine ou d'un
      autre type → erreur ;
    - ``identity`` : objet, repris tel quel ;
    - ``values`` : objet de chaînes, repris tel quel.

    Absents, ``identity`` et ``values`` ne sont pas inventés ; présents et
    d'un autre type que leur contrat (``null`` compris) → erreur. Aucune
    transformation : la garde secrets du journal s'applique à la soumission
    (:func:`create_job`) et la vraie validation de l'identité vit dans le
    job. Retourne le message d'erreur seul — la route le pose en
    ``{"erreur": …}`` avec un 400."""
    mode = body.get("mode", "update")
    if not isinstance(mode, str) or mode not in _APP_MODES:
        return None, ('body JSON invalide : {"mode": "update"|"install"} '
                      "attendu")
    request: dict = {"mode": mode}
    if "identity" in body:
        identity = body["identity"]
        if not isinstance(identity, dict):
            return None, 'body JSON invalide : {"identity": {...}} attendu'
        request["identity"] = identity
    if "values" in body:
        values = body["values"]
        if not isinstance(values, dict) or not all(
                isinstance(value, str) for value in values.values()):
            return None, ('body JSON invalide : {"values": {"CLÉ": "valeur", '
                          "...}} attendu")
        request["values"] = values
    return request, None


def job_view(job: dict, *, journal_root: Path,
             tail_lines: int = _TAIL_LINES, compact: bool = False) -> dict:
    """Le job plus ``log_tail`` (fin du journal de l'étape courante) et
    ``remedy`` (``HOST_STEP_REMEDY`` si ``blocked_host_step``, sinon le
    remède du verdict) — tout ce que l'UI affiche sans relire le disque.

    ``compact`` (livraison 3, tâche 2) : sans ``log_tail`` — le miroir du Hub
    relit la liste toutes les 2 s, elle ne relit plus 50 journaux par appel."""
    view = dict(job)
    if not compact:
        step = str(job.get("step") or "") or "runner"
        log_path = (engine_journal.job_dir(Path(journal_root),
                                           str(job.get("id"))) / "logs"
                    / f"{step}.log")
        view["log_tail"] = _log_tail(log_path, tail_lines)
    if str(job.get("state") or "") == "blocked_host_step":
        view["remedy"] = engine_host.HOST_STEP_REMEDY
    else:
        view["remedy"] = (job.get("verdict") or {}).get("remedy")
    return view


def list_job_views(journal_root: Path, *, compact: bool = False,
                   active: bool = False) -> list[dict]:
    """Les vues de ``GET /jobs``, du plus récent au plus ancien :
    ``compact`` sans ``log_tail`` ; ``active`` les jobs NON terminaux seuls
    (``queued``, ``preparing``, ``awaiting_approval``, ``blocked_host_step``,
    ``running``, ``rolling_back``, ``interrupted`` — un état inconnu compte
    pour actif : le garde-fou atelier refuse plutôt qu'il ne laisse passer)."""
    root = Path(journal_root)
    jobs = engine_journal.list_jobs(
        root, limit=_JOBS_UNLIMITED if active else _JOBS_LIST_LIMIT)
    if active:
        jobs = [job for job in jobs
                if not engine_journal.is_terminal(str(job.get("state") or ""))]
    return [job_view(job, journal_root=root, compact=compact)
            for job in jobs[:_JOBS_LIST_LIMIT]]


def source_view(journal_root: Path) -> dict:
    """``GET /source`` : l'état du réglage, JAMAIS le jeton —
    ``{"url": str, "pat_set": bool}``. ``url`` vide : aucun réglage
    (défaut, l'origin du méta vivant en HTTPS) ; sinon l'URL normalisée qui
    sert au fetch. ``journal_root`` : le réglage vit dans sa racine (l'état
    du moteur), comme le lit ``_undo_prepare_tags``."""
    config = engine_git.load_source_config(Path(journal_root).parent)
    return {"url": config.url or "", "pat_set": config.pat is not None}


def put_source(journal_root: Path, body: dict) -> tuple[int, dict]:
    """``PUT /source`` → ``(code, payload)`` (livraison 3, tâche 2) : le
    réglage de la source écrit sur l'hôte, et la vue en retour.

    ``body`` : ``{"url"?: str, "pat"?: str}`` — absent ou ``null``, un champ
    reste tel quel ; ``pat=""`` retire le PAT (dépôt public). La validation
    (URL HTTPS sans identifiants, PAT qui n'est pas une URL) est celle de
    :func:`engine_git.save_source_config`, AVANT toute écriture :
    ``(400, {"erreur": …})`` — dont le message ne recopie jamais la valeur,
    elle peut porter un jeton. Un corps d'un autre type → 400 ; une écriture
    impossible → 500, de la cause système ou du seul nom de l'erreur (jamais
    un message, qui peut porter un chemin). Le changement est journalisé
    SANS la valeur du PAT. Ne lève jamais."""
    url, pat = body.get("url"), body.get("pat")
    for name, value in (("url", url), ("pat", pat)):
        if value is not None and not isinstance(value, str):
            return 400, {"erreur": 'body JSON invalide : {"url": str, "pat": str} '
                                   f'attendu (champ "{name}")'}
    with _SOURCE_LOCK:
        try:
            engine_git.save_source_config(Path(journal_root).parent, url=url, pat=pat)
        except ValueError as error:
            return 400, {"erreur": str(error)}
        except OSError as error:
            reason = error.strerror or type(error).__name__
            logger.error("source des mises à jour : écriture impossible (%s)", reason)
            return 500, {"erreur": "écriture du réglage de la source impossible "
                                   f"({reason})"}
        except Exception as error:  # filet : jamais de levée, jamais le message
            logger.error("source des mises à jour : erreur interne (%s)",
                         type(error).__name__)
            return 500, {"erreur": f"réglage de la source impossible "
                                   f"({type(error).__name__})"}
        view = source_view(journal_root)
    if url is not None or pat is not None:
        logger.info("source des mises à jour réglée : url=%s ; PAT %s",
                    view["url"] or "(défaut : origin du méta vivant)",
                    "inchangé" if pat is None
                    else ("posé" if view["pat_set"] else "retiré"))
    return 200, view


def _parse_utc(raw) -> datetime | None:
    """ISO8601 → datetime aware (UTC assumé si la tz est absente)."""
    try:
        stamp = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=timezone.utc)


def recover_jobs(journal_root: Path) -> list[str]:
    """Reprise après coupure (spec §8) : au démarrage du démon et à chaque
    balayage (60 s), rattache les jobs du journal.

    - état ACTIF (``preparing``/``running``/``rolling_back``) dont
      l'exécutant est mort ou inconnu → ``decide_recovery`` : bascule
      attestée (événement ``switch_started``) ou retour arrière en cours
      → ``rolling_back`` (le composant est dans un état inconnu — jamais
      à moitié basculé), sinon ``interrupted`` ; la cause est notée dans
      ``error`` et sert de cause au retour arrière repris ;
    - attente (``awaiting_approval``/``blocked_host_step``/``interrupted``)
      de plus de 24 h → ``cancelled``, espace de travail supprimé ;
    - un exécutant VIVANT n'est jamais touché (le job se termine
      lui-même, même si le démon a été tué sous lui).

    Retourne les identifiants effectivement traités. Ne lève jamais sur
    un job illisible (entrée ignorée).
    """
    root = Path(journal_root)
    handled: list[str] = []
    if not root.is_dir():
        return handled
    work_root = root.parent / "work"
    now = datetime.now(timezone.utc)
    for job in engine_journal.list_jobs(root, limit=200):
        job_id = str(job.get("id") or "")
        state = str(job.get("state") or "")
        if not job_id:
            continue
        if state in engine_journal.ACTIVE_STATES:
            if runner_alive(root, job_id):
                continue
            decision = engine_tx.decide_recovery(
                job, engine_journal.read_events(root, job_id))
            if decision == "rollback":
                cause = ("reprise après coupure : la bascule avait commencé "
                         "(attestée par le journal) — retour arrière"
                         if state != "rolling_back"
                         else "reprise après coupure : retour arrière interrompu")
                engine_journal.set_state(root, job_id, "rolling_back",
                                         error=cause)
            else:
                engine_journal.set_state(
                    root, job_id, "interrupted",
                    error="reprise après coupure : job interrompu avant la "
                          "bascule — en attente d'une reprise d'un clic")
            handled.append(job_id)
        elif state in ("awaiting_approval", "blocked_host_step", "interrupted"):
            updated = _parse_utc(job.get("updated_at"))
            if updated is None:
                continue
            if (now - updated).total_seconds() > _JOB_EXPIRE_AFTER:
                _undo_prepare_tags(root, job_id)
                engine_journal.set_state(root, job_id, "cancelled",
                                         error="expiré après 24 h d'attente")
                shutil.rmtree(work_root / job_id, ignore_errors=True)
                handled.append(job_id)
    return handled


def _undo_prepare_tags(journal_root: Path, job_id: str) -> None:
    """Job annulé ou expiré SANS avoir été appliqué : sa préparation a pu
    poser des étiquettes de retour arrière — et ``:latest`` désigner un build
    non approuvé. Le démon les défait (au mieux : jamais une annulation en
    échec pour une étiquette). Un job qui a atteint son point de restauration
    n'est pas touché (:func:`engine_tx.undo_rollback_tags`)."""
    try:
        pat = engine_git.load_source_config(Path(journal_root).parent).pat
        engine_tx.undo_rollback_tags(Path(journal_root), job_id,
                                     secrets=(pat,) if pat else ())
    except Exception:
        pass


def _next_runnable_job(journal_root: Path) -> dict | None:
    """Le plus ancien job exécutable sans exécutant vivant (file série)."""
    root = Path(journal_root)
    jobs = engine_journal.list_jobs(root, limit=200)  # plus récent d'abord
    for job in reversed(jobs):                        # → le plus ancien d'abord
        if _is_runnable(job) and not runner_alive(
                root, str(job.get("id") or "")):
            return job
    return None


def _run_engine_job(server, job_id: str) -> None:
    """Lance l'exécutant du job et l'attend — AUCUN timeout : le job
    applique ses propres budgets et écrit son verdict au journal. Un
    lancement impossible (binaire absent…) marque le job ``failed`` :
    jamais une boucle de relance à vide, jamais un job fantôme."""
    try:
        runner = server.engine_spawn(job_id)
        record_runner(server.journal_root, job_id, runner.pid)
        runner.wait()
    except Exception as error:
        with contextlib.suppress(Exception):
            engine_journal.set_state(server.journal_root, job_id, "failed",
                                     error=f"lancement du job impossible : {error}")


def _worker_loop(server, stop: threading.Event) -> None:
    """Ouvrier unique : prend le plus ancien job exécutable, le lance par
    ``server.engine_spawn``, l'attend, balaye (reprise) — en boucle."""
    while not stop.is_set():
        job = _next_runnable_job(server.journal_root)
        if job is None:
            stop.wait(_WORKER_IDLE_POLL)
            continue
        _run_engine_job(server, str(job["id"]))
        with contextlib.suppress(Exception):
            recover_jobs(server.journal_root)


def _scan_loop(server, stop: threading.Event) -> None:
    """Balayage de reprise toutes les 60 s (spec §8) — jamais bloquant."""
    while not stop.wait(_ENGINE_SCAN_INTERVAL):
        with contextlib.suppress(Exception):
            recover_jobs(server.journal_root)


def start_workers(server) -> threading.Event:
    """Démarre le balayage de reprise + l'ouvrier unique du serveur.
    Retourne l'événement d'arrêt (posé par ``serve()`` et les tests)."""
    stop = threading.Event()
    server._engine_stop = stop
    threading.Thread(target=_scan_loop, args=(server, stop), daemon=True,
                     name="hubctl-engine-scan").start()
    threading.Thread(target=_worker_loop, args=(server, stop), daemon=True,
                     name="hubctl-engine-worker").start()
    return stop


# ── Cycle de réparation (endpoints /repair/*, plan auto-repair Task 4) ──────


def _repair_engine():
    """Le module ``repair_engine``, importé tardivement.

    Import TARDIF volontaire : ``repair_engine`` importe ``read_job_state``
    de CE module — un import en tête de fichier créerait un cycle
    d'import (update_serve → repair_engine → update_serve encore en cours
    d'initialisation). Les endpoints /repair/* consomment les interfaces
    réelles du moteur (``read_repair_state`` / ``run_repair`` /
    ``apply_finding_action`` + state_dir canonique ``_state_dir``) :
    aucune logique d'état ni d'exécution repair n'est recopiée ici.
    """
    from hubctl_cli import repair_engine

    return repair_engine


def _merge_repair_log(repair_state_dir: Path, log_path: Path,
                      seen_generated_at: str | None) -> bool:
    """Fusionne ``log_path`` + ``tail`` dans l'état disque du dernier cycle
    (``repair/state.json``) — retourne ``True`` si la fusion a été écrite.

    Garde anti-écrasement (R4a) : l'état n'est fusionné que si
    ``cycle_state`` est final (``success``/``failed``) ET que
    ``generated_at`` sur disque est TOUJOURS celui vu par ce job
    (``seen_generated_at``, l'horodatage du cycle que le worker vient de
    faire tourner). Un état plus frais écrit entre-temps — typiquement le
    one-shot du timer qui a posé SON cycle pendant le job daemon — n'est
    JAMAIS écrasé par un merge obsolète : le worker renonce simplement à
    poser ses champs de log (le statut continue de refléter l'autre cycle).
    ``seen_generated_at=None`` (état illisible au départ du job) : garde
    désactivée, comportement historique. Échec d'écriture (OSError) →
    ``False`` : l'état écrit par le moteur reste la source de vérité.
    """
    engine = _repair_engine()
    state = engine.read_repair_state(Path(repair_state_dir))
    if state.get("cycle_state") not in ("success", "failed"):
        return False
    if (seen_generated_at is not None
            and state.get("generated_at") != seen_generated_at):
        return False  # état disque plus frais : pas de clobber
    try:
        _write_state(Path(repair_state_dir) / "repair" / "state.json",
                     {**state, "log_path": str(log_path),
                      "tail": _log_tail(log_path)})
    except OSError:
        return False
    return True


def _run_repair_job(parc_root: Path, repair_state_dir: Path,
                    log_path: Path, started: datetime) -> None:
    """Thread worker (:func:`start_repair`) : exécute UN cycle
    ``repair_engine.run_repair`` (``assume_yes=True`` — un daemon ne
    demande jamais confirmation) et finalise le journal de job.

    Le moteur écrit LUI-MÊME l'état disque ``repair/state.json``
    (``cycle_state`` running → success/failed, écriture atomique) : le
    worker n'y touche qu'en SURCOUCHE — ``log_path`` + ``tail`` (les
    ``_TAIL_LINES`` dernières lignes, même convention que le job update),
    fusionnés via :func:`_merge_repair_log` SEULEMENT si l'état disque est
    toujours celui de ce cycle (garde R4a : pas d'écrasement d'un état
    plus frais). ``busy`` (lock occupé par le one-shot du timer) → RIEN
    écrit : l'état disque appartient à l'autre processus, le statut
    continue de refléter SON cycle.
    stdout+stderr du cycle → ``log_path`` (en-tête + verdict posés par le
    worker). Toute sortie de job — même en erreur — relâche
    ``_REPAIR_RUNNING`` : pas de 409 fantôme après un crash.
    """
    global _REPAIR_RUNNING
    engine = _repair_engine()
    try:
        try:
            with Path(log_path).open("w", encoding="utf-8") as log:
                log.write(f"## cycle repair (daemon) — parc : {parc_root}\n")
                log.flush()
                # worker unique _EXECUTOR : pas d'autre job concurrent à
                # ce redirect (threads HTTP → lignes d'accès éventuelles
                # dans le log, sans autre effet)
                with contextlib.redirect_stdout(log), \
                        contextlib.redirect_stderr(log):
                    summary = engine.run_repair(
                        Path(parc_root), assume_yes=True,
                        state_dir=Path(repair_state_dir))
                log.write(f"## verdict : {summary.get('state')}\n")
            if summary.get("state") in ("success", "failed"):
                _merge_repair_log(Path(repair_state_dir), log_path,
                                  summary.get("generated_at"))
        except OSError:
            pass  # log inexorable : l'état écrit par le moteur reste la
                  # source de vérité (le cycle a tourné avant toute écriture)
    finally:
        with _REPAIR_LOCK:
            # Seul le cycle porté par CE worker libère sa place : un cycle
            # accepté pendant sa fin de course (verdict déjà écrit) garde la sienne.
            key = str(Path(repair_state_dir))
            if _REPAIR_RUNNING.get(key) == started:
                _REPAIR_RUNNING.pop(key, None)


def start_repair(*, parc_root: Path, repair_state_dir: Path,
                 log_dir: Path,
                 journal_root: Path | None = None) -> tuple[int, dict]:
    """POST /repair/run → ``(code, payload)`` (plan Task 4, spec
    §décisions 2 et 6).

    Refus ``(409, {...})`` SANS soumettre de second cycle :
    - un job du MOTEUR avec exécutant vivant (``journal_root``, file de
      jobs du moteur — tâche 13/14) : un cycle n'est JAMAIS parallèle à
      une mise à jour ;
    - cycle repair déjà en cours (``cycle_state`` ``running`` frais —
      garde d'obsolescence dans ``read_repair_state``) : ex. le one-shot
      du timer est en train de tourner ;
    - worker repair occupé sans état disque explicite (fenêtre de
      course) : refus générique.

    Sinon : job soumis au worker unique ``_EXECUTOR`` (le lock fichier du
    moteur reste l'arbitre inter-processus), retour immédiat
    ``(202, {"job": {"state": "running", "started_at", "log_path"}})`` —
    l'appelant HTTP n'attend jamais le cycle (suivi par GET
    /repair/status, état écrit par le moteur).
    """
    global _REPAIR_RUNNING
    engine = _repair_engine()
    with _REPAIR_LOCK:
        if journal_root is not None:
            busy = _active_runner_job(Path(journal_root))
            if busy is not None:
                return (409, {"detail": "un job est déjà en cours",
                              "job": job_view(busy, journal_root=journal_root)})
        repair_state = engine.read_repair_state(repair_state_dir)
        if repair_state.get("cycle_state") == "running":
            return 409, {"detail": "cycle de reparation deja en cours",
                         "repair": repair_state}
        key = str(Path(repair_state_dir))
        worker_started = _REPAIR_RUNNING.get(key)
        if worker_started is not None:
            # Worker encore engagé sur CE dossier. Occupation réelle seulement
            # s'il n'a pas encore posé de verdict : un état disque « verdict »
            # postérieur à son démarrage signifie que SON cycle est fini (il ne
            # lui reste que la fusion du journal) et un nouveau cycle est
            # accepté. Flake constaté le 07/12 (trois suites complètes) : le
            # second POST arrivait entre l'écriture du verdict et la levée de
            # la garde et recevait un 409 injustifié. Marge d'une seconde : les
            # horodatages du moteur sont à la seconde près.
            verdict_at = _parse_iso(repair_state.get("generated_at"))
            floor = worker_started.replace(microsecond=0) - timedelta(seconds=1)
            if (repair_state.get("cycle_state") not in ("success", "failed")
                    or verdict_at is None or verdict_at < floor):
                return 409, {"detail": "un job update ou repair est deja en cours"}
        started = datetime.now().astimezone()
        _REPAIR_RUNNING[key] = started
    try:
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"repair-{datetime.now():%Y%m%d-%H%M%S}.log"
        job = {"state": "running", "started_at": _now_iso(),
               "log_path": str(log_path)}
    except Exception:
        with _REPAIR_LOCK:
            if _REPAIR_RUNNING.get(key) == started:
                _REPAIR_RUNNING.pop(key, None)
        raise
    _EXECUTOR.submit(_run_repair_job, Path(parc_root),
                     Path(repair_state_dir), log_path, started)
    return 202, {"job": job}


# ── Serveur HTTP (Task 3, spec §4.1) ────────────────────────────────────────

DEFAULT_TOKEN_FILE = Path.home() / ".config" / "hubctl" / "atelier_token"

_ROUTES_DOC = ("GET /health · GET /stats · GET /update/status · "
               "GET /update/app-status?slug=<slug> · "
               "POST /update/run · GET /update/job · GET /repair/status · "
               "POST /repair/run · POST /repair/apply · "
               "GET/PUT /source · "
               "POST/GET /jobs · GET /jobs/<id> · GET /jobs/<id>/events · "
               "GET /jobs/<id>/log · POST /jobs/<id>/(approve|recheck|"
               "resume|cancel)")


def _read_token(token_file: Path) -> bytes:
    """Lit le token d'auth (sans la nouvelle ligne finale). Refuse un fichier vide."""
    raw = Path(token_file).expanduser().read_text(encoding="utf-8")
    token = raw.strip()
    if not token:
        raise ValueError("fichier token vide")
    return token.encode("utf-8")


def build_server(port: int, token_file: Path, host: str = "127.0.0.1", *,
                 parc_root: Path, state_file: Path, log_dir: Path,
                 repair_state_dir: Path | None = None,
                 state_root: Path | None = None,
                 engine_spawn=None) -> ThreadingHTTPServer:
    """Construit le serveur (bind host:port, token lu au démarrage).

    host : défaut 127.0.0.1 (recette atelier_serve). La passerelle docker0
    (ip -4 addr show docker0 — PAS toujours 172.17.0.1 : les pools
    personnalisés du daemon peuvent la déplacer, ex. 10.200.0.1) rend le
    serveur joignable des conteneurs via host.docker.internal sans être
    visible du LAN.

    ``repair_state_dir`` : racine d'état des cycles de réparation (lu par
    GET /repair/status et POST /repair/apply) — défaut : le parent du
    ``state_file`` update, c'est-à-dire la même racine que ``serve()``
    (state_dir canonique du moteur, ``repair_engine._state_dir``).

    ``state_root`` : racine de l'état du moteur de jobs (journal
    ``<root>/journal`` et espaces de travail ``<root>/work``) — défaut :
    ``engine_journal.state_root()`` (``HUBCTL_STATE_DIR`` ou
    ``~/.config/hubctl``). ``state_file`` et ``log_dir`` restent acceptés
    par les appelants existants mais ne portent plus l'état des jobs :
    la source de vérité est le journal sur disque.

    ``engine_spawn`` : lanceur d'exécutant ``Callable[[str],
    subprocess.Popen]`` — défaut : ``_default_spawn`` (sous-processus
    ``hubctl engine run <id>``). Les tests injectent un faux qui pose
    l'état terminal ; le démon ne pilote JAMAIS l'état d'un job.

    port=0 → port libre choisi par l'OS (utile aux tests) : le port réel
    se lit sur server_address après construction.
    """
    token = _read_token(token_file)
    server = ThreadingHTTPServer((host, port), UpdateHandler)
    server.update_token = token
    server.parc_root = Path(parc_root)
    server.state_file = Path(state_file)
    server.log_dir = Path(log_dir)
    server.repair_state_dir = (Path(repair_state_dir)
                               if repair_state_dir is not None
                               else Path(state_file).parent)
    server.state_root = (Path(state_root) if state_root is not None
                         else engine_journal.state_root())
    server.journal_root = engine_journal.journal_root(server.state_root)
    server.work_root = engine_journal.work_root(server.state_root)
    if engine_spawn is not None:
        server.engine_spawn = engine_spawn
    else:
        parc = server.parc_root
        base = server.state_root
        server.engine_spawn = (
            lambda job_id: _default_spawn(str(job_id), parc_root=parc,
                                          state_root=base))
    return server


class UpdateHandler(BaseHTTPRequestHandler):
    """Handlers JSON des routes (contrat §4.1 + /stats + /repair/* + /jobs* +
    /source).
    Auth X-Atelier-Token (sauf /health). Ne lève JAMAIS : chaque route
    répond un JSON — 400 body invalide, 404 route inconnue, 405 méthode
    interdite, 500 générique en dernier recours (même convention
    atelier_serve)."""

    server_version = "hubctl-update/0.1"

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        """401 si header absent, 403 si token invalide (comparaison constant-time)."""
        provided = self.headers.get("X-Atelier-Token")
        if not provided:
            self._send_json(401, {"erreur": "header X-Atelier-Token manquant"})
            return False
        expected = getattr(self.server, "update_token", b"")
        if not hmac.compare_digest(provided.encode("utf-8", "replace"), expected):
            self._send_json(403, {"erreur": "token invalide"})
            return False
        return True

    def _route(self) -> str:
        return urlsplit(self.path).path

    @staticmethod
    def _flag(query: dict, name: str) -> bool:
        """``?<name>=1`` → vrai ; absent, vide ou toute autre valeur → faux."""
        return query.get(name, [""])[0] == "1"

    def _refresh(self) -> bool:
        """``?refresh=1`` → ``force=True`` : contourne le cache TTL du
        statut (spec §5.1, bouton « Vérifier maintenant » du front)."""
        return parse_qs(urlsplit(self.path).query).get("refresh", [""])[0] == "1"

    def _read_dry_run(self) -> bool | None:
        """Body JSON optionnel de POST /update/run : ``{"dry_run": bool}``
        (défaut False). Body absent/vide → False ; JSON illisible ou non
        objet → ``None`` (l'appelant répond 400)."""
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return False
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(body, dict):
            return None
        return bool(body.get("dry_run", False))

    def _read_finding_id(self) -> str | None:
        """Body JSON de POST /repair/apply : ``{"finding_id": str}``. Body
        absent, JSON illisible, non-objet, ou ``finding_id`` absent/vide/
        non-chaîne → ``None`` (l'appelant répond 400). Aucune AUTRE clé
        n'est lue : le daemon ne reçoit jamais de commande du réseau —
        l'exécution reste côté whitelist structurée du moteur (spec
        §anti-goals)."""
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return None
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(body, dict):
            return None
        finding_id = body.get("finding_id")
        if not isinstance(finding_id, str) or not finding_id.strip():
            return None
        return finding_id

    def _read_json_object(self) -> dict | None:
        """Body JSON obligatoirement objet (routes /jobs) : ``{}`` si le
        body est absent ou vide, ``None`` si JSON illisible ou non-objet
        (l'appelant répond 400)."""
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return body if isinstance(body, dict) else None

    # ── Routes /jobs (moteur de jobs, tâche 13) ──────────────────────────

    def _jobs_get(self, route: str) -> None:
        """GET /jobs[?compact=1&active=1], /jobs/<id>,
        /jobs/<id>/events?after=<seq>,
        /jobs/<id>/log?step=<étape>&offset=<n> — lecture pure du journal
        sur disque (source de vérité, spec §8), jamais la mémoire."""
        parts = [part for part in route.split("/") if part]
        journal = self.server.journal_root
        if len(parts) == 1:
            # ?compact=1 : sans log_tail ; ?active=1 : non terminaux seuls
            # (livraison 3, tâche 2 — combinables)
            query = parse_qs(urlsplit(self.path).query)
            jobs = list_job_views(journal,
                                  compact=self._flag(query, "compact"),
                                  active=self._flag(query, "active"))
            return self._send_json(200, {"jobs": jobs})
        try:
            job = engine_journal.read_job(journal, parts[1])
        except (engine_journal.JobNotFoundError, ValueError):
            return self._send_json(404, {"erreur": "job inconnu"})
        if len(parts) == 2:
            return self._send_json(200, job_view(job, journal_root=journal))
        action = parts[2]
        if action == "events":
            raw_after = parse_qs(urlsplit(self.path).query).get("after", ["0"])[0]
            try:
                after = int(raw_after)
            except ValueError:
                after = 0
            events = engine_journal.read_events(journal, parts[1], after=after)
            return self._send_json(200, {"events": events})
        if action == "log":
            return self._job_log(parts[1], job)
        if action in ("approve", "recheck", "resume", "cancel"):
            return self._send_json(405, {"erreur": "méthode interdite : POST requis"})
        return self._send_json(404, {"erreur": "route inconnue"})

    def _job_log(self, job_id: str, job: dict) -> None:
        """Journal d'une étape, par lignes : ``step`` (défaut : l'étape
        courante du job), ``offset`` = lignes déjà lues (suivi incrémental
        de l'UI). Journal absent → 404 JSON (jamais d'exception)."""
        query = parse_qs(urlsplit(self.path).query)
        step = str(query.get("step", [job.get("step") or "runner"])[0])
        try:
            offset = int(query.get("offset", ["0"])[0])
        except ValueError:
            offset = 0
        offset = max(0, offset)
        path = (engine_journal.job_dir(self.server.journal_root, job_id)
                / "logs" / f"{step}.log")
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return self._send_json(404, {"erreur": "journal absent"})
        lines = raw.splitlines()
        return self._send_json(200, {"step": step, "offset": offset,
                                     "next_offset": len(lines),
                                     "lines": lines[offset:]})

    def _jobs_post(self, route: str) -> None:
        """POST /jobs (soumission) et /jobs/<id>/{approve,recheck,resume,
        cancel} (transitions d'attente) — même auth que /update/*.

        ``resume`` n'est accepté que sur un job ``interrupted``, ``recheck``
        que sur un job ``blocked_host_step`` : ailleurs 409 (le détail dit
        l'état courant et l'état attendu), rien n'est écrit — posé hors de
        son état d'attente, le drapeau resterait sans consommateur jusqu'à la
        prochaine interruption du job.

        Soumission d'un job d'app : le body porte en plus ``mode``,
        ``identity`` et ``values`` (:func:`_app_request`), repris tels quels
        dans la demande du job. Un retour manuel (livraison 4) porte
        ``restore_of`` — la seule référence du job d'origine à défaire : ses
        gardes (job connu, point conservé, sujet sans job actif) vivent dans
        :func:`create_job`, AVANT toute écriture. Un job ``hub`` ne lit
        ni les uns ni les autres — sa demande reste exactement celle de la
        livraison 1 (les drapeaux seuls)."""
        parts = [part for part in route.split("/") if part]
        journal = self.server.journal_root
        if len(parts) == 1:
            body = self._read_json_object()
            if body is None:
                return self._send_json(
                    400, {"erreur": "body JSON invalide : objet attendu"})
            kind = str(body.get("kind") or "")
            request: dict | None = None
            if kind == "app":
                request, erreur = _app_request(body)
                if erreur is not None:
                    return self._send_json(400, {"erreur": erreur})
            elif kind == "rollback":
                request = {"restore_of": body.get("restore_of")}
            code, payload = create_job(
                journal,
                kind=kind,
                subject=str(body.get("subject") or ""),
                dry_run=bool(body.get("dry_run", False)),
                auto_approve=bool(body.get("auto_approve", False)),
                request=request)
            return self._send_json(code, payload)
        action = parts[2] if len(parts) > 2 else ""
        if action not in ("approve", "recheck", "resume", "cancel"):
            if action in ("events", "log") or len(parts) == 2:
                return self._send_json(405, {"erreur": "méthode interdite : GET requis"})
            return self._send_json(404, {"erreur": "route inconnue"})
        try:
            job = engine_journal.read_job(journal, parts[1])
        except (engine_journal.JobNotFoundError, ValueError):
            return self._send_json(404, {"erreur": "job inconnu"})
        job_id = str(job["id"])
        if action == "cancel":
            # jamais l'arrêt d'un exécutant vivant : le job seul décide
            if str(job.get("state")) in ("running", "rolling_back"):
                return self._send_json(409, {"detail": "job en cours : annulation impossible"})
            _undo_prepare_tags(journal, job_id)
            updated = engine_journal.set_state(journal, job_id, "cancelled",
                                               error="annulé")
            shutil.rmtree(self.server.work_root / job_id, ignore_errors=True)
            return self._send_json(200, job_view(updated, journal_root=journal))
        if action in _WAITING_STATES:
            # le clic n'a de sens que dans l'état d'attente de son drapeau :
            # posé ailleurs, celui-ci resterait sans consommateur jusqu'à la
            # prochaine interruption du job
            expected, label = _WAITING_STATES[action]
            state = str(job.get("state"))
            if state != expected:
                return self._send_json(
                    409, {"detail": f"job en {state} : {label} impossible — "
                                    f"le job doit être en {expected}"})
        body = self._read_json_object() or {}
        request = dict(job.get("request") or {})
        if action == "approve":
            values = body.get("values")
            if not isinstance(values, dict):
                return self._send_json(
                    400, {"erreur": "body JSON invalide : "
                                    "{\"values\": {...}} attendu"})
            # revue I4 : jamais de secret dans les valeurs d'approbation —
            # même garde que create_job (_refuse_secrets), refus AVANT
            # toute écriture (job.json ne transporte ni clé
            # pat/password/passwd/token/secret(s) non vide, ni valeur à
            # forme de jeton — GitHub, ou URL avec identifiants)
            try:
                engine_journal._refuse_secrets(
                    {str(key): value for key, value in values.items()})
            except ValueError as error:
                return self._send_json(400, {"erreur": str(error)})
            merged = {str(k): str(v) for k, v in
                      dict(request.get("values") or {}).items()}
            merged.update({str(k): str(v) for k, v in values.items()})
            request["values"] = merged
            request["approved"] = True
        elif action == "recheck":
            request["recheck"] = True
        else:  # resume
            request["resume"] = True
        # l'état NE CHANGE PAS ici : le job (exécutant) pilote les
        # transitions — seuls les drapeaux de sa demande sont posés, le
        # rendant exécutable pour l'ouvrier (_is_runnable)
        updated = engine_journal.set_state(journal, job_id,
                                           str(job.get("state")),
                                           request=request)
        if action == "approve" and request.get("values"):
            # revue I4 : job.json porte request.values en clair → 0600.
            # La vue (job_view) continue d'exposer request.values : le
            # fichier n'est lisible que par le moteur, et aucun secret n'y
            # entre (refus ci-dessus, cohérent avec create_job).
            os.chmod(engine_journal.job_dir(journal, job_id)
                     / engine_journal.JOB_FILE, 0o600)
        return self._send_json(200, job_view(updated, journal_root=journal))

    def do_GET(self) -> None:  # noqa: N802 (API http.server)
        try:
            route = self._route()
            if route == "/health":
                # Liveness publique : ne divulgue rien d'ouvrable sans le
                # token (version du code, activité de la file) — évite
                # d'imposer le token aux healthchecks/monitoring.
                return self._send_json(
                    200, {"service": "update-agent", "ok": True,
                          "engine": _HUBCTL_VERSION,
                          "job_active": _active_runner_job(
                              self.server.journal_root) is not None})
            if not self._authorized():
                return
            if route == "/stats":
                # Métriques hôte (cockpit admin Hub) : même protection
                # token que /update/status — PAS publique (hardware info).
                return self._send_json(
                    200, stats.get_stats(parc_root=self.server.parc_root))
            if route == "/update/status":
                status = collect_update_status(self.server.parc_root,
                                               force=self._refresh())
                return self._send_json(200, status)
            if route == "/update/app-status":
                # Cible d'UNE app gérée (plan 3.127.2) : fetch ciblé du
                # dépôt APPS/<folder> — 404/400 moteur sont des payloads
                # (collect_app_update_status ne lève jamais) que le Hub
                # dégrade proprement ; slug absent/vide → 400 via la
                # même garde que create_job.
                slug = parse_qs(urlsplit(self.path).query).get(
                    "slug", [""])[0]
                code, payload = collect_app_update_status(
                    self.server.parc_root, slug)
                return self._send_json(code, payload)
            if route == "/update/job":
                # Interface legacy (tâche 14) : traduction du dernier job
                # ``hub`` du journal — idle sans job (contrat §5.2).
                return self._send_json(
                    200, legacy_job_view(self.server.journal_root))
            if route == "/source":
                # L'état du réglage, jamais le jeton (livraison 3, tâche 2).
                return self._send_json(200, source_view(self.server.journal_root))
            if route == "/jobs" or route.startswith("/jobs/"):
                return self._jobs_get(route)
            if route == "/repair/status":
                # Dernier cycle de réparation, relu du DISQUE via le
                # state_dir canonique du moteur — le one-shot du timer et
                # les cycles du daemon écrivent le même état : le statut
                # fonctionne même si le daemon n'a jamais exécuté de cycle
                # (spec §décision 2). Jamais de cycle → 404 {"state":
                # "idle"} (la sonde HUB_base y lit « fonctionnalité
                # absente », spec §cross-repo).
                state = _repair_engine().read_repair_state(
                    self.server.repair_state_dir)
                if state == {"state": "idle"}:
                    return self._send_json(404, state)
                return self._send_json(200, state)
            if route in ("/update/run", "/repair/run", "/repair/apply"):
                return self._send_json(405, {"erreur": "méthode interdite : POST requis"})
            if route == "/jobs" or route.startswith("/jobs/"):
                return self._send_json(405, {"erreur": "méthode interdite : POST requis"})
            return self._send_json(404, {"erreur": "route inconnue"})
        except Exception as e:  # réponse JSON propre plutôt que connexion coupée
            return self._send_json(500, {"erreur": str(e)})

    def do_POST(self) -> None:  # noqa: N802 (API http.server)
        try:
            route = self._route()
            if route == "/health":
                return self._send_json(405, {"erreur": "méthode interdite : GET requis"})
            if not self._authorized():
                return
            if route == "/jobs" or route.startswith("/jobs/"):
                return self._jobs_post(route)
            if route == "/update/run":
                dry_run = self._read_dry_run()
                if dry_run is None:
                    return self._send_json(
                        400, {"erreur": "body JSON invalide : "
                                        "objet {\"dry_run\": bool} attendu"})
                # Adaptateur du moteur (tâche 14) : job auto-approuvé dans
                # la file — forme et codes inchangés pour HUB_base.
                code, payload = legacy_run(self.server.journal_root,
                                           dry_run=dry_run)
                return self._send_json(code, payload)
            if route == "/repair/run":
                code, payload = start_repair(
                    parc_root=self.server.parc_root,
                    repair_state_dir=self.server.repair_state_dir,
                    log_dir=self.server.log_dir,
                    journal_root=self.server.journal_root)
                return self._send_json(code, payload)
            if route == "/repair/apply":
                # UN remède par identifiant de SA propre liste (state.json
                # relu du disque, whitelist interne du moteur) : le body ne
                # transporte JAMAIS une commande — toute clé autre que
                # « finding_id » est ignorée, l'exécution reste côté
                # actions structurées du moteur (spec §anti-goals).
                # R7 (documenté, non changé) : l'application est SYNCHRONE
                # dans le thread HTTP — un remède lent bloque la réponse
                # (clic humain) ; côté Hub (Plan 2), prévoir un timeout
                # généreux sur ce POST.
                finding_id = self._read_finding_id()
                if finding_id is None:
                    return self._send_json(
                        400, {"erreur": "body JSON invalide : "
                                        "{\"finding_id\": str} attendu"})
                result = _repair_engine().apply_finding_action(
                    finding_id, self.server.parc_root,
                    state_dir=self.server.repair_state_dir)
                return self._send_json(200, result)
            if route == "/source":
                return self._send_json(405, {"erreur": "méthode interdite : PUT requis"})
            if route in ("/update/app-status", "/update/status", "/update/job", "/stats",
                         "/repair/status"):
                return self._send_json(405, {"erreur": "méthode interdite : GET requis"})
            if route == "/jobs" or route.startswith("/jobs/"):
                return self._send_json(405, {"erreur": "méthode interdite : GET requis"})
            return self._send_json(404, {"erreur": "route inconnue"})
        except Exception as e:
            return self._send_json(500, {"erreur": str(e)})

    def do_PUT(self) -> None:  # noqa: N802 (API http.server)
        """``PUT /source`` — seule route en PUT (livraison 3, tâche 2). Sur
        toute autre route connue : 405 ; inconnue : 404. Ne lève jamais."""
        try:
            route = self._route()
            if route == "/health":
                return self._send_json(405, {"erreur": "méthode interdite : GET requis"})
            if not self._authorized():
                return
            if route == "/source":
                body = self._read_json_object()
                if body is None:
                    return self._send_json(
                        400, {"erreur": "body JSON invalide : objet "
                                        "{\"url\": str, \"pat\": str} attendu"})
                code, payload = put_source(self.server.journal_root, body)
                return self._send_json(code, payload)
            if route == "/jobs" or route.startswith("/jobs/"):
                return self._send_json(
                    405, {"erreur": "méthode interdite : GET ou POST requis"})
            if route in ("/update/app-status", "/update/status", "/update/job", "/stats",
                         "/repair/status"):
                return self._send_json(405, {"erreur": "méthode interdite : GET requis"})
            if route in ("/update/run", "/repair/run", "/repair/apply"):
                return self._send_json(405, {"erreur": "méthode interdite : POST requis"})
            return self._send_json(404, {"erreur": "route inconnue"})
        except Exception as e:  # réponse JSON propre plutôt que connexion coupée
            return self._send_json(500, {"erreur": str(e)})


def serve(port: int = 8778, token_file: Path | None = None,
          host: str = "127.0.0.1") -> int:
    """`hubctl update --serve` — bloque jusqu'à Ctrl-C.

    Défauts déduits (spec §4.1) : parc = ``PARC_ROOT`` (détection
    manifest.json de ``hub_state``, même lecture que le reste du CLI),
    logs ``~/.config/hubctl/update_logs/``, token
    ``~/.config/hubctl/atelier_token``. État du moteur de jobs :
    ``journal.state_root()`` (``HUBCTL_STATE_DIR`` ou ``~/.config/hubctl``,
    journal ``<racine>/journal``, espaces de travail ``<racine>/work``).
    Au démarrage : reprise des jobs coupés (``recover_jobs``) puis les
    threads moteur (balayage 60 s + ouvrier unique) ; ``update_state.json``
    n'est plus écrit (interface legacy : lecture du journal).

    État repair : le state_dir canonique du moteur
    (``repair_engine._state_dir(None)`` — ``HUBCTL_STATE_DIR`` ou
    ``~/.config/hubctl``), réutilisé, jamais recopié.

    Retour : 0 après arrêt (Ctrl-C), 2 si le token est indisponible/invalide.
    """
    # Nos messages de journal (réglage de la source…) sur stderr, que systemd
    # relit ; sans configuration, un INFO Python ne va nulle part.
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s : %(message)s")
    tf = Path(token_file).expanduser() if token_file else DEFAULT_TOKEN_FILE
    config_dir = Path.home() / ".config" / "hubctl"
    try:
        server = build_server(port, tf, host=host,
                              parc_root=hub_state.PARC_ROOT,
                              state_file=config_dir / "update_state.json",
                              log_dir=config_dir / "update_logs",
                              repair_state_dir=_repair_engine()._state_dir(None))
    except FileNotFoundError:
        print(f"❌ Fichier token introuvable : {tf}")
        print(f"   Créez-le (ex : openssl rand -hex 32 > {tf}) — le Hub "
              "l'envoie ensuite comme header X-Atelier-Token.")
        return 2
    except ValueError as e:
        print(f"❌ Token update invalide ({tf}) : {e}")
        return 2
    host, bound = server.server_address[:2]
    print(f"✓ Serveur update : http://{host}:{bound}  (token : {tf})")
    print(f"  Routes : {_ROUTES_DOC}")
    print("  Ctrl-C pour arrêter.")
    try:
        # Reprise après coupure (spec §8) : rattache les jobs actifs sans
        # exécutant (retour arrière si la bascule avait commencé), purgé
        # les attentes expirées — puis les threads moteur (balayage 60 s +
        # ouvrier unique qui lance chaque job dans un sous-processus neuf,
        # SANS aucun timeout global : les budgets vivent dans le job).
        recovered = recover_jobs(server.journal_root)
        if recovered:
            print(f"  Reprise : {len(recovered)} job(s) rattaché(s) au "
                  f"redémarrage ({', '.join(recovered)}).")
    except Exception as e:
        print(f"  ⚠ reprise des jobs impossible au démarrage : {e}")
    stop = start_workers(server)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nArrêt du serveur update.")
    finally:
        stop.set()
        server.server_close()
    return 0

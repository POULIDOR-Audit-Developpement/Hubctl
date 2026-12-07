# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Journal durable des jobs du moteur — état sur disque, événements
append-only, purge (Livraison 1, tâche 2).

La source de vérité est le disque de l'hôte, jamais la base du Hub
(spec §8) : `~/.config/hubctl/journal/<job-id>/` avec `job.json` (écriture
atomique) et `events.jsonl` (append-only, flush + fsync). Le journal ne
contient jamais de secret : une demande de création qui transporte une clé
pat/password/token/secret non vide est refusée (rédaction à la source).
"""

import json
import os
import secrets
import shutil
from datetime import datetime, timezone
from pathlib import Path

STATE_DIR_ENV = "HUBCTL_STATE_DIR"
EVENTS_FILE = "events.jsonl"
JOB_FILE = "job.json"
RUNNER_PID_FILE = "runner.pid"

TERMINAL_STATES = frozenset(
    {"succeeded", "failed", "rolled_back", "rollback_failed", "cancelled"}
)
ACTIVE_STATES = frozenset({"preparing", "running", "rolling_back"})
_SECRET_KEYS = frozenset({"pat", "password", "token", "secret"})


class JobNotFoundError(Exception):
    """Le job demandé n'existe pas dans le journal."""


def _default_state_root() -> Path:
    """Racine d'état effective : HUBCTL_STATE_DIR, sinon ~/.config/hubctl."""
    env_dir = os.environ.get(STATE_DIR_ENV)
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".config" / "hubctl"


def state_root() -> Path:
    """Racine de l'état du moteur (HUBCTL_STATE_DIR ou ~/.config/hubctl)."""
    return _default_state_root()


def journal_root(state_root: Path | None = None) -> Path:
    """Dossier des journaux de jobs, sous la racine d'état donnée ou par défaut."""
    base = Path(state_root) if state_root is not None else _default_state_root()
    return base / "journal"


def work_root(state_root: Path | None = None) -> Path:
    """Dossier des espaces de travail, sous la racine d'état donnée ou par défaut."""
    base = Path(state_root) if state_root is not None else _default_state_root()
    return base / "work"


def is_terminal(state: str) -> bool:
    """Vrai si l'état est terminal (le job ne reprend jamais)."""
    return state in TERMINAL_STATES


def pid_alive(pid: int) -> bool:
    """Vrai si le pid signale encore vivant (kill 0). Un pid existant mais
    non signalable (PermissionError) EST vivant. NB : la réutilisation d'un
    pid par l'OS peut faire vivant un exécutant mort — borne connue, même
    ordre de grandeur que l'ancien flag mémoire du démon, sans son oubli au
    redémarrage."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # le processus existe : l'agent n'a juste pas le droit de le signaler
    return True


def runner_alive(journal_root: Path, job_id: str) -> bool:
    """Vrai si l'exécutant noté pour ce job (``runner.pid``) vit encore.
    Fichier absent ou pid illisible → False (aucun exécutant connu).

    Logique UNIQUE (bonus ruling 07/12) : le démon (``update_serve``) et le
    garde one-shot de réparation lisent la même vivacité — la factorisation
    vit ici car ce module ne dépend de rien d'autre du paquet."""
    path = job_dir(journal_root, job_id) / RUNNER_PID_FILE
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    return pid_alive(pid)


def has_active_job(journal_root: Path) -> bool:
    """Vrai si un job ACTIF (``ACTIVE_STATES`` : preparing/running/
    rolling_back) a un exécutant vivant (``runner.pid``) — le seul garde
    one-shot de réparation (bonus ruling 07/12) : un cycle n'est JAMAIS
    parallèle à un job du moteur. Source de vérité = le disque, jamais la
    mémoire ; les états d'attente (queued, awaiting_approval…) n'y comptent
    pas : rien ne tourne."""
    root = Path(journal_root)
    if not root.is_dir():
        return False
    for job in list_jobs(root, limit=200):
        if str(job.get("state") or "") not in ACTIVE_STATES:
            continue
        if runner_alive(root, str(job.get("id") or "")):
            return True
    return False


def new_job_id(kind: str, subject: str, *, now: datetime | None = None) -> str:
    """Identifiant `YYYYMMDD-HHMMSS-<kind>-<subject>-<4 hex>`."""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{kind}-{subject}-{secrets.token_hex(2)}"


def job_dir(journal_root: Path, job_id: str) -> Path:
    """Dossier d'un job ; refuse les identifiants ambigus (traversée de chemin)."""
    if not job_id or "/" in job_id or "\\" in job_id or job_id in {".", ".."}:
        raise ValueError(f"identifiant de job invalide : {job_id!r}")
    return Path(journal_root) / job_id


def write_json_atomic(path: Path, payload: dict) -> None:
    """Écrit payload en JSON, atomiquement (temporaire + fsync + os.replace)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _now_iso() -> str:
    """Horodatage ISO 8601 en UTC."""
    return datetime.now(timezone.utc).isoformat()


def _refuse_secrets(request: dict) -> None:
    """Refuse une demande qui transporterait un secret non vide (le PAT ne
    vit qu'en ~/.config/hubctl/update_source.pat, jamais dans job.json)."""
    for key, value in request.items():
        if str(key).lower() in _SECRET_KEYS and value:
            raise ValueError(
                f"la demande de job contient un secret dans la clé {key!r} ; "
                "le jeton ne vit qu'en ~/.config/hubctl (0600)"
            )


def create_job(journal_root: Path, *, kind: str, subject: str, request: dict) -> dict:
    """Crée le job sur disque : job.json initial (state queued) et événement
    `job_created` (seq 1). Retourne le job tel qu'écrit."""
    _refuse_secrets(request)
    now = _now_iso()
    job_id = new_job_id(kind, subject)
    directory = job_dir(journal_root, job_id)
    directory.mkdir(parents=True, exist_ok=True)
    job = {
        "id": job_id,
        "kind": kind,
        "subject": subject,
        "state": "queued",
        "created_at": now,
        "updated_at": now,
        "step": None,
        "request": request,
        "plan": None,
        "verdict": None,
        "error": None,
        "switch_started": False,
        "versions": None,
        "restore_point": None,
        "timings": {},
    }
    write_json_atomic(directory / JOB_FILE, job)
    append_event(journal_root, job_id, "job_created")
    return job


def read_job(journal_root: Path, job_id: str) -> dict:
    """Lit job.json ; JobNotFoundError si le job n'existe pas."""
    path = job_dir(journal_root, job_id) / JOB_FILE
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError as error:
        raise JobNotFoundError(f"job inconnu : {job_id}") from error


def set_state(journal_root: Path, job_id: str, state: str, **fields) -> dict:
    """Change l'état, applique des champs supplémentaires et journalise
    l'événement `state_changed`. Retourne le job mis à jour."""
    job = read_job(journal_root, job_id)
    job["state"] = state
    job["updated_at"] = _now_iso()
    for key, value in fields.items():
        job[key] = value
    write_json_atomic(job_dir(journal_root, job_id) / JOB_FILE, job)
    append_event(journal_root, job_id, "state_changed",
                 step=job.get("step"), state=state)
    return job


def append_event(journal_root: Path, job_id: str, type: str, *,
                 step: str | None = None, **data) -> dict:
    """Ajoute un événement {ts, seq, type, step, …data} dans events.jsonl
    (append-only, flush + fsync) et retourne l'événement écrit."""
    event = {"ts": _now_iso(), "seq": _next_seq(journal_root, job_id),
             "type": type, "step": step, **data}
    path = job_dir(journal_root, job_id) / EVENTS_FILE
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return event


def read_events(journal_root: Path, job_id: str, *, after: int = 0) -> list[dict]:
    """Lit les événements de seq > after ; une ligne tronquée ou illisible
    est ignorée, jamais d'exception (le journal reste lisible après un crash)."""
    path = job_dir(journal_root, job_id) / EVENTS_FILE
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except (FileNotFoundError, NotADirectoryError):
        return []
    events = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("seq", 0) > after:
            events.append(event)
    return events


def _next_seq(journal_root: Path, job_id: str) -> int:
    """Prochain numéro de séquence (dernier événement lisible + 1)."""
    events = read_events(journal_root, job_id)
    return events[-1]["seq"] + 1 if events else 1


def _load_all(journal_root: Path) -> list[dict]:
    """Tous les jobs lisibles, le plus récent d'abord."""
    root = Path(journal_root)
    if not root.is_dir():
        return []
    jobs = []
    for entry in root.iterdir():
        try:
            with open(entry / JOB_FILE, encoding="utf-8") as handle:
                jobs.append(json.load(handle))
        except (FileNotFoundError, NotADirectoryError, ValueError, OSError):
            continue
    jobs.sort(key=lambda job: (str(job.get("updated_at") or ""),
                               str(job.get("created_at") or ""),
                               str(job.get("id") or "")), reverse=True)
    return jobs


def list_jobs(journal_root: Path, *, limit: int = 50) -> list[dict]:
    """Les derniers jobs, le plus récent d'abord."""
    return _load_all(journal_root)[:max(0, limit)]


def purge_jobs(journal_root: Path, *, keep: int = 20,
               max_bytes: int = 200 * 1024 * 1024) -> list[str]:
    """Purge les plus anciens jobs **terminaux** : au-delà des `keep` derniers,
    puis jusqu'à tenir sous `max_bytes`. Un job non terminal n'est jamais
    supprimé. Retourne les identifiants supprimés, du plus ancien au plus récent."""
    root = Path(journal_root)
    jobs = _load_all(root)  # plus récent d'abord
    removed: list[str] = []

    # Phase 1 : au-delà des keep derniers jobs, les terminaux partent.
    for job in jobs[max(0, keep):]:
        if is_terminal(str(job.get("state") or "")) and _remove_job_dir(root, job):
            removed.append(str(job.get("id")))

    # Phase 2 : tant que le total dépasse max_bytes, les plus anciens terminaux partent.
    survivors = [job for job in jobs if str(job.get("id")) not in set(removed)]
    while survivors and _total_bytes(root) > max_bytes:
        victim = next((job for job in reversed(survivors)
                       if is_terminal(str(job.get("state") or ""))), None)
        if victim is None or not _remove_job_dir(root, victim):
            break  # plus rien de supprimable : le garde s'arrête
        removed.append(str(victim.get("id")))
        survivors.remove(victim)
    return removed


def _remove_job_dir(root: Path, job: dict) -> bool:
    """Supprime le dossier d'un job ; False s'il n'existe déjà plus."""
    try:
        shutil.rmtree(root / str(job.get("id")))
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def _total_bytes(root: Path) -> int:
    """Taille totale du journal, en octets."""
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            try:
                total += os.stat(os.path.join(dirpath, name)).st_size
            except OSError:
                continue
    return total

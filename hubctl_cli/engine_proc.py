# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Exécuteur du moteur — commandes par groupe de processus, rédaction des
secrets, porte de santé et budgets par étape (Livraison 1, tâche 1).

Toute commande du moteur passe par `run` : le processus est lancé dans son
propre groupe (session) pour qu'un dépassement de budget tue la descendance
entière, et chaque ligne écrite dans le journal passe par `redact` pour
qu'aucun secret n'y aboutisse (spec §7, §17). Aucun import différé : la
bascule remplace les fichiers du parc sous les pieds du job (spec §7).
"""

import json
import os
import signal
import subprocess
import tempfile
import time
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

_REDACTED = "***"
_PROBE_INTERVAL = 5.0
_HEALTHY_STATUSES = frozenset({"healthy", "ok"})

_BUDGET_KEYS: Mapping[str, str] = {
    "fetch": "HUBCTL_ENGINE_BUDGET_FETCH",
    "build": "HUBCTL_ENGINE_BUDGET_BUILD",
    "up": "HUBCTL_ENGINE_BUDGET_UP",
    "health": "HUBCTL_ENGINE_BUDGET_HEALTH",
    "dump": "HUBCTL_ENGINE_BUDGET_DUMP",
    "host_check": "HUBCTL_ENGINE_BUDGET_HOST_CHECK",
}


@dataclass(frozen=True)
class CmdResult:
    """Résultat d'une commande : returncode vaut None quand le groupe a été tué.

    ``stdout`` n'est peuplé que si ``run(capture=True)`` : sortie combinée
    décodée telle que produite par la commande (en mémoire, jamais re-journalisée)
    — consommé par ``engine_git.git_out`` (intégration tâches 1×3, ruling 07/12).
    """

    returncode: int | None
    timed_out: bool = False
    duration: float = 0.0
    stdout: str = ""


@dataclass(frozen=True)
class HealthResult:
    """Issue d'une porte de santé, avec la version lue si elle était lisible."""

    ok: bool
    detail: str
    version: str | None = None


@dataclass(frozen=True)
class Budgets:
    """Budgets par étape, en secondes (variables HUBCTL_ENGINE_BUDGET_*)."""

    fetch: float = 600.0
    build: float = 2700.0
    up: float = 300.0
    health: float = 300.0
    dump: float = 600.0
    host_check: float = 60.0

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Budgets":
        """Lit les budgets dans l'environnement ; clé absente ou fausse → défaut."""
        source = os.environ if environ is None else environ
        values: dict[str, float] = {}
        for field, key in _BUDGET_KEYS.items():
            raw = source.get(key)
            if raw is None:
                continue
            try:
                values[field] = float(raw)
            except ValueError:
                continue
        return cls(**values)


def redact(text: str, secrets: Iterable[str]) -> str:
    """Remplace chaque occurrence d'un secret par *** (les plus longs d'abord)."""
    ordered = sorted({secret for secret in secrets if secret}, key=len, reverse=True)
    for secret in ordered:
        text = text.replace(secret, _REDACTED)
    return text


def run(cmd: list[str], *, log_path: Path, cwd: Path | None = None,
        env: dict[str, str] | None = None, timeout: float = 600.0,
        stdin_path: Path | None = None, secrets: tuple[str, ...] = (),
        stdout_path: Path | None = None, capture: bool = False) -> CmdResult:
    """Exécute cmd dans son propre groupe de processus et journalise la sortie.

    stdout (ou les octets bruts de stdout_path) et stderr sont capturés ; le
    journal ne reçoit que des lignes passées par `redact`. Au-delà du budget
    `timeout`, tout le groupe reçoit SIGKILL : CmdResult porte alors
    timed_out=True et returncode=None. Binaire absent → 127.
    """
    start = time.monotonic()
    log_path = Path(log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stdin_handle = open(stdin_path, "rb") if stdin_path is not None else None
    stderr_handle = tempfile.TemporaryFile()
    stdout_handle = open(stdout_path, "wb") if stdout_path is not None \
        else tempfile.TemporaryFile()
    try:
        try:
            process = subprocess.Popen(
                cmd,
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                stdin=stdin_handle if stdin_handle is not None else subprocess.DEVNULL,
                stdout=stdout_handle,
                stderr=stderr_handle,
                start_new_session=True,
            )
        except FileNotFoundError:
            return CmdResult(returncode=127, timed_out=False,
                             duration=time.monotonic() - start)
        except PermissionError:
            return CmdResult(returncode=126, timed_out=False,
                             duration=time.monotonic() - start)
        timed_out = False
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_group(process)
        stdout_bytes = b"" if stdout_path is not None else _drain(stdout_handle)
        _write_log(log_path, stdout_bytes, _drain(stderr_handle), secrets)
        captured = ""
        if capture:
            raw = stdout_bytes if stdout_path is None \
                else Path(stdout_path).read_bytes()
            captured = raw.decode("utf-8", errors="replace")
        return CmdResult(
            returncode=None if timed_out else process.returncode,
            timed_out=timed_out,
            duration=time.monotonic() - start,
            stdout=captured,
        )
    finally:
        for handle in (stdin_handle, stdout_handle, stderr_handle):
            if handle is not None:
                handle.close()


def probe_json(url: str, *, timeout: float = 5.0) -> dict | None:
    """Interroge une URL JSON et renvoie le dict décodé, ou None (jamais d'exception)."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            body = response.read()
        data = json.loads(body.decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def health_gate(url: str, *, expected_version: str | None = None,
                max_wait: float = 300.0, stable_count: int = 3,
                stable_window: float = 30.0, probe: Callable[..., object] = probe_json,
                sleep: Callable[[float], object] = time.sleep,
                clock: Callable[[], float] = time.monotonic) -> HealthResult:
    """Porte de santé : stable_count sondes saines consécutives sous max_wait.

    Une sonde est saine quand `status` ∈ {healthy, ok} et, si
    `expected_version` est donné, que la version annoncée est exacte (spec
    §7-5). Une sonde non saine remet le compteur à zéro ; au plafond, la
    porte échoue avec le dernier détail (mismatch de version : les deux
    numéros sont cités).
    """
    start = clock()
    consecutive = 0
    window_start: float | None = None
    last_detail = "aucune réponse du service"
    while clock() - start < max_wait:
        body = probe(url)
        healthy, version, detail = _assess_probe(body, expected_version)
        if healthy:
            now = clock()
            if consecutive == 0 or window_start is None:
                window_start = now
            consecutive += 1
            if consecutive >= stable_count:
                return HealthResult(
                    ok=True,
                    detail=f"{consecutive} sondes saines consécutives",
                    version=version,
                )
            if window_start is not None and now - window_start > stable_window:
                consecutive = 0
                window_start = None
        else:
            consecutive = 0
            window_start = None
            if detail:
                last_detail = detail
        sleep(_PROBE_INTERVAL)
    return HealthResult(ok=False,
                        detail=f"porte de santé non passée après {max_wait:.0f} s : {last_detail}",
                        version=None)


def _assess_probe(body: object, expected_version: str | None) -> tuple[bool, str | None, str]:
    """(saine, version lue, détail d'échec) pour une réponse de sonde."""
    if not isinstance(body, dict):
        return False, None, "réponse illisible ou absente"
    version_raw = body.get("version")
    version = str(version_raw) if version_raw is not None else None
    status = body.get("status")
    if status not in _HEALTHY_STATUSES:
        return False, version, f"status={status!r}"
    if expected_version is not None and version != expected_version:
        return False, version, f"version lue {version} ≠ version attendue {expected_version}"
    return True, version, ""


def _kill_group(process: subprocess.Popen) -> None:
    """Tue tout le groupe de processus du fils (SIGKILL), puis l'attend."""
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        process.wait()
    except OSError:
        pass


def _drain(handle) -> bytes:
    """Relit tout ce qu'un fichier capturé contient."""
    handle.seek(0)
    return handle.read()


def _write_log(log_path: Path, stdout_bytes: bytes, stderr_bytes: bytes,
               secrets: tuple[str, ...]) -> None:
    """Écrit la sortie dans le journal, chaque ligne passée par redact."""
    with open(log_path, "a", encoding="utf-8", errors="replace") as log:
        for chunk in (stdout_bytes, stderr_bytes):
            text = chunk.decode("utf-8", errors="replace")
            for line in text.splitlines():
                log.write(redact(line, secrets) + "\n")

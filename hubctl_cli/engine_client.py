# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Client HTTP du moteur de jobs — `hubctl update hub` devient client
(tâche 15 du plan « refonte du système de mise à jour », spec §6, §10, §19).

La CLI ne met JAMAIS le Hub à jour elle-même : elle soumet un job au démon
(``hubctl update --serve``, :8778), affiche le plan, approuve après
confirmation, suit les événements du journal et traduit l'état terminal en
code de retour. Moteur injoignable → message d'état avec la consigne, jamais
d'exécution locale parallèle (un seul chemin de code, spec §6).

Pendant la transition (ancien démon encore en service, nouveau code déjà sur
disque), le client reconnaît l'ancien démon à son ``/health`` — sans clé
``engine`` — et refuse poliment avec la consigne
``sudo systemctl restart hubctl-update`` : jamais de boucle (spec §6, §19).

Source et PAT (spec §10) : ``hubctl update --set-source <url>
[--set-source-pat-stdin]`` écrit ``update_source.json`` et
``update_source.pat`` (0600) sous la racine d'état ; ``--show-source`` les
affiche SANS jamais révéler le PAT — il ne va dans aucun journal ni argv.

stdlib uniquement, aucun import différé : la bascule remplace les fichiers
du parc sous les pieds du job, le code du client ne mélange jamais deux
versions.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path

from hubctl_cli import engine_git, engine_host, engine_journal
from hubctl_cli import engine_proc
from hubctl_cli.update_serve import DEFAULT_TOKEN_FILE

ENGINE_URL_ENV = "HUBCTL_ENGINE_URL"
DEFAULT_PORT = 8778
LOCAL_CANDIDATE = f"http://127.0.0.1:{DEFAULT_PORT}"
STATUS_REMEDY = "sudo systemctl status hubctl-update"
RESTART_REMEDY = "sudo systemctl restart hubctl-update"
HOST_STEP_REMEDY = engine_host.HOST_STEP_REMEDY  # unique consigne (spec §9)

# Veille entre deux sondes du suivi d'événements — seulement quand un
# sondage n'a rien rapporté de nouveau (le journal avance → pas de veille).
_POLL_INTERVAL = 1.0
# Délai pendant lequel une coupure du démon est tolérée EN COURS DE SUIVI avant
# de déclarer la perte : le passage de témoin (job qui change le code du moteur)
# redémarre le démon en ~5 s (systemd RestartSec) ; 30 s couvre aussi une
# machine lente. Une coupure plus longue reste une perte (code 4).
_LOST_GRACE = 30.0

_CONFIRM_WORDS = frozenset({"", "o", "oui", "y", "yes"})


class EngineUnreachable(Exception):
    """Aucun démon joignable (127.0.0.1:8778 ni passerelle docker0)."""


class LegacyDaemonError(Exception):
    """L'ancien démon répond sur /health sans clé `engine` (transition)."""


class EngineError(Exception):
    """Réponse HTTP hors 200/202/409 : porte ``status`` et ``body``."""

    def __init__(self, status: int, body: object) -> None:
        super().__init__(f"HTTP {status} : {body}")
        self.status = status
        self.body = body


# ── Découverte du démon ──────────────────────────────────────────────────────


def _docker_gateway(run: Callable[..., engine_proc.CmdResult]) -> str | None:
    """Passerelle docker0 via ``docker network inspect bridge`` — lancée par
    le ``run`` injecté (jamais en direct dans les tests) ; PAS toujours
    172.17.0.1 (les pools du daemon peuvent la déplacer). Toute erreur →
    None : le candidat est simplement absent."""
    cmd = ["docker", "network", "inspect", "bridge",
           "--format", "{{(index .IPAM.Config 0).Gateway}}"]
    log_path = engine_journal.state_root() / "logs" / "client-probe.log"
    try:
        result = run(cmd, log_path=log_path, capture=True, timeout=10.0)
    except Exception:
        return None
    if getattr(result, "returncode", 1) != 0:
        return None
    lines = (getattr(result, "stdout", "") or "").split()
    return lines[0].strip() if lines else None


def resolve_base_url(*, environ: Mapping[str, str] | None = None,
                     probe: Callable[..., object] = engine_proc.probe_json,
                     run: Callable[..., engine_proc.CmdResult] = engine_proc.run,
                     ) -> str | None:
    """URL de base du démon : ``HUBCTL_ENGINE_URL`` si posée (prise telle
    quelle), sinon le premier de ``http://127.0.0.1:8778`` puis
    ``http://<passerelle docker0>:8778`` dont ``/health`` répond. ``None``
    si aucun — l'appelant affiche le remède, jamais d'exécution locale."""
    source = os.environ if environ is None else environ
    explicit = source.get(ENGINE_URL_ENV)
    if explicit:
        return explicit
    candidates = [LOCAL_CANDIDATE]
    gateway = _docker_gateway(run)
    if gateway:
        candidates.append(f"http://{gateway}:{DEFAULT_PORT}")
    for base in candidates:
        if probe(f"{base}/health") is not None:
            return base
    return None


def read_token(token_file: Path | None = None) -> str:
    """Jeton d'auth du démon (même fichier que ``update --serve``). Vide →
    ValueError, absent → FileNotFoundError : l'appelant affiche le remède."""
    path = Path(token_file) if token_file is not None else DEFAULT_TOKEN_FILE
    token = path.expanduser().read_text(encoding="utf-8").strip()
    if not token:
        raise ValueError(f"fichier token vide : {path}")
    return token


# ── Le client ────────────────────────────────────────────────────────────────


class EngineClient:
    """Client HTTP des routes /jobs (tâche 13). Les méthodes d'action
    retournent ``(status, payload)`` pour 200/202/409 (codes que l'appelant
    tranche) ; tout autre statut lève :class:`EngineError`."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str,
                 payload: dict | None = None) -> tuple[int, object]:
        url = f"{self.base_url}{path}"
        data = None
        headers = {"X-Atelier-Token": self.token}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = response.status
                body = response.read()
        except urllib.error.HTTPError as error:  # le démon répond toujours JSON
            status = error.code
            body = error.read()
        except (OSError, ValueError) as error:
            raise EngineUnreachable(f"démon injoignable sur {url} : {error}") from error
        try:
            decoded = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError:
            decoded = {}
        return status, decoded

    def health(self) -> dict:
        """Liveness du démon ; lève :class:`LegacyDaemonError` si le /health
        n'annonce pas la clé ``engine`` (ancien démon encore en service)."""
        status, body = self._request("GET", "/health")
        if status != 200 or not isinstance(body, dict):
            raise EngineError(status, body)
        if not body.get("engine"):
            raise LegacyDaemonError(
                "l'ancien démon update-agent est encore en service : le "
                "moteur exige une relecture de son code — "
                + RESTART_REMEDY)
        return body

    def _action_result(self, status: int, body: object) -> tuple[int, dict]:
        if status in (200, 202, 409):
            return status, body if isinstance(body, dict) else {}
        raise EngineError(status, body)

    def create_job(self, kind: str, subject: str, *, dry_run: bool = False,
                   auto_approve: bool = False) -> tuple[int, dict]:
        status, body = self._request("POST", "/jobs", payload={
            "kind": kind, "subject": subject,
            "dry_run": dry_run, "auto_approve": auto_approve})
        return self._action_result(status, body)

    def get_job(self, job_id: str) -> dict:
        status, body = self._request("GET", f"/jobs/{job_id}")
        if status != 200 or not isinstance(body, dict):
            raise EngineError(status, body)
        return body

    def events(self, job_id: str, *, after: int = 0) -> list[dict]:
        status, body = self._request(
            "GET", f"/jobs/{job_id}/events?after={int(after)}")
        if status != 200 or not isinstance(body, dict):
            raise EngineError(status, body)
        events = body.get("events")
        if not isinstance(events, list):
            return []
        return [event for event in events if isinstance(event, dict)]

    def approve(self, job_id: str, values: dict[str, str]) -> tuple[int, dict]:
        status, body = self._request("POST", f"/jobs/{job_id}/approve",
                                     payload={"values": dict(values)})
        return self._action_result(status, body)

    def recheck(self, job_id: str) -> tuple[int, dict]:
        status, body = self._request("POST", f"/jobs/{job_id}/recheck",
                                     payload={})
        return self._action_result(status, body)

    def cancel(self, job_id: str) -> tuple[int, dict]:
        status, body = self._request("POST", f"/jobs/{job_id}/cancel",
                                     payload={})
        return self._action_result(status, body)


def connect() -> EngineClient:
    """Découvre le démon, authentifie, vérifie que c'est BIEN le moteur :
    :class:`EngineUnreachable` (aucun démon) ou :class:`LegacyDaemonError`
    (ancien démon, transition — consigne ``RESTART_REMEDY``)."""
    base = resolve_base_url()
    if base is None:
        raise EngineUnreachable(
            "aucun démon du moteur joignable (127.0.0.1:8778 ni passerelle "
            "docker0)")
    client = EngineClient(base, read_token())
    client.health()
    return client


# ── L'action `update hub` ────────────────────────────────────────────────────


def _show_plan(con, plan: dict) -> None:
    """Le plan tel que l'admin le juge : versions de → à, clés ``.env``
    ajoutées ou retirées, étapes hôte (les valeurs manquantes sont demandées
    à l'approbation, jamais affichées comme si elles existaient)."""
    con.print(f"plan : {plan.get('from_version') or '?'} → "
              f"{plan.get('to_version') or '?'}")
    env = plan.get("env") or {}
    for key in env.get("added") or []:
        con.print(f"  .env ajouté : {key}")
    for key in env.get("removed") or []:
        con.print(f"  .env retiré : {key}")
    for step in plan.get("host_steps") or []:
        con.print(f"  étape hôte : {step.get('id')} — {step.get('detail')}")


def _show_host_step_block(con, plan: dict) -> None:
    """L'unique consigne du parc pour une étape hôte (spec §9) : la liste
    puis ``sudo ./install.sh`` — jamais un second « sudo » à côté."""
    con.print("étapes hôte requises avant la mise à jour :")
    for step in plan.get("host_steps") or []:
        con.print(f"  · {step.get('id')} — {step.get('detail')}")
    con.print(f"consigne unique : {HOST_STEP_REMEDY}")
    con.print("relancez ensuite la mise à jour — le job reprendra par un recheck.")


def action_update_hub_via_engine(console, *, dry_run: bool = False,
                                 yes: bool = False,
                                 client: "EngineClient | None" = None,
                                 isatty: Callable[[], bool] | None = None) -> int:
    """``hubctl update hub`` — le client du moteur (contrat tâche 15).

    Soumet un job (``auto_approve = dry_run``), affiche le plan à
    l'approbation, demande les valeurs manquantes une à une si terminal
    (échec avec message sinon), confirme ``[O/n]`` au terminal (``--yes``
    requis sinon, sortie 2), approuve puis suit les événements jusqu'à
    l'état terminal. Étapes hôte → liste + ``sudo ./install.sh``, sortie 1
    sans rien approuver. Retour : 0 ``succeeded``, 3 ``rolled_back``, 1
    sinon ; démon injoignable ou ancien démon → message + consigne, 4.
    """
    con = console
    interactive = (isatty if isatty is not None else sys.stdin.isatty)()
    if client is None:
        try:
            client = connect()
        except EngineUnreachable as error:
            con.print(f"✗ {error}")
            if STATUS_REMEDY not in str(error):
                con.print(f"  consigne : {STATUS_REMEDY}")
            return 4
        except LegacyDaemonError as error:
            # le message de l'ancien démon porte déjà la consigne de
            # transition (contrat de EngineClient.health) ; on ne la double
            # que si elle manque.
            con.print(f"✗ {error}")
            if RESTART_REMEDY not in str(error):
                con.print(f"  consigne : {RESTART_REMEDY}")
            return 4
    try:
        code, payload = client.create_job("hub", "hub", dry_run=dry_run,
                                          auto_approve=dry_run)
    except EngineUnreachable as error:
        con.print(f"✗ {error}")
        return 4
    except EngineError as error:
        con.print(f"✗ soumission refusée par le démon : {error}")
        return 1
    if code == 409:
        job = (payload.get("job") or {}) if isinstance(payload, dict) else {}
        con.print("✗ un job est déjà en cours : "
                  f"{job.get('id') or '?'} ({job.get('state') or '?'}) — "
                  "attendez sa fin avant d'en soumettre un autre.")
        return 1
    job_id = str((payload.get("job") or {}).get("id") or "")
    con.print(f"job soumis : {job_id}" + (" (dry-run : rien ne sera touché)"
                                         if dry_run else ""))

    seen_seq = 0
    last_state: str | None = None
    approved = False
    lost_since: float | None = None
    try:
        while True:
            try:
                current = client.get_job(job_id)
                events = client.events(job_id, after=seen_seq)
                lost_since = None
            except EngineUnreachable:
                # Passage de témoin : un job qui change le code du moteur
                # arrête son démon père une fois le verdict écrit ; systemd le
                # relance en ~5 s. Une coupure courte n'est pas une perte.
                now = time.monotonic()
                if lost_since is None:
                    lost_since = now
                    con.print("  · démon injoignable (rechargement du moteur en"
                              f" cours ?) — nouvelles tentatives pendant "
                              f"{int(_LOST_GRACE)} s")
                elif now - lost_since >= _LOST_GRACE:
                    raise
                time.sleep(_POLL_INTERVAL)
                continue
            state = str(current.get("state") or "")
            for event in events:
                seen_seq = max(seen_seq, int(event.get("seq") or 0))
                if event.get("type") == "state_changed":
                    con.print(f"  · état : {event.get('state')}"
                              f" (étape : {event.get('step') or '—'})")
            if state != last_state:
                last_state = state
                if state == "blocked_host_step":
                    _show_host_step_block(con, current.get("plan") or {})
                    return 1
                if state == "awaiting_approval" and not approved:
                    request = dict(current.get("request") or {})
                    if not request.get("auto_approve"):
                        _show_plan(con, current.get("plan") or {})
                        values = _collect_missing_values(con, current, interactive)
                        if values is None:
                            return 2
                        decline = _confirm_decline(con, yes, interactive)
                        if decline is not None:
                            if decline == 1:  # refus explicite : le job est annulé
                                client.cancel(job_id)
                                con.print("annulé — rien n'a été modifié.")
                            return decline
                        client.approve(job_id, values)
                        approved = True
                        continue
            if engine_journal.is_terminal(state):
                break
            if not events:
                time.sleep(_POLL_INTERVAL)
    except EngineUnreachable as error:
        con.print(f"✗ démon perdu en cours de suivi : {error}")
        con.print(f"  consigne : {STATUS_REMEDY}")
        return 4
    except EngineError as error:
        con.print(f"✗ erreur du moteur pendant le job : {error}")
        return 1

    verdict = dict(current.get("verdict") or {})
    detail = verdict.get("detail") or current.get("error")
    if detail:
        con.print(f"verdict : {state} — {detail}")
    if state == "succeeded":
        return 0
    if state == "rolled_back":
        return 3
    return 1


def _collect_missing_values(con, job: dict, interactive: bool) -> dict | None:
    """Les variables obligatoires manquantes du plan : demandées une à une
    si terminal, sinon échec avec message (``None`` → sortie 2)."""
    plan = dict(job.get("plan") or {})
    missing = list((plan.get("env") or {}).get("missing_required") or [])
    if not missing:
        return {}
    if not interactive:
        con.print("✗ valeurs obligatoires manquantes : " + ", ".join(missing))
        con.print("  relancez la commande dans un terminal interactif pour "
                  "les saisir (elles ne passent jamais par un journal).")
        return None
    values: dict[str, str] = {}
    for name in missing:
        values[name] = input(f"{name} : ")
    return values


def _confirm_decline(con, yes: bool, interactive: bool) -> int | None:
    """Confirmation ``[O/n]`` au terminal ; ``--yes`` requis sinon.

    Retour : ``None`` si l'approbation est confirmée, ``2`` avec message
    quand aucun terminal interactif ne permet de confirmer et que ``--yes``
    n'est pas posé (rien n'est approuvé, rien n'est annulé — le job attendra
    son expiration ou la prochaine soumission), ``1`` en cas de refus
    explicite de l'admin."""
    if yes:
        return None
    if not interactive:
        con.print("✗ confirmation requise : relancez avec --yes "
                  "(aucun terminal interactif détecté).")
        return 2
    answer = input("Appliquer cette mise à jour ? [O/n] ").strip().lower()
    if answer in _CONFIRM_WORDS:
        return None
    return 1


# ── Source des mises à jour (spec §10) ───────────────────────────────────────


def action_update_source(console, *, url: str | None = None,
                         pat_stdin: bool = False, show: bool = False) -> int:
    """``hubctl update --set-source <url> [--set-source-pat-stdin]`` et
    ``--show-source`` : la source vit sous la racine d'état
    (``update_source.json``, ``update_source.pat`` 0600). Le PAT arrive par
    stdin, ne va JAMAIS dans un journal ni en argv, n'est JAMAIS affiché."""
    con = console
    root = engine_journal.state_root()
    if show:
        config = engine_git.load_source_config(root)
        con.print("source des mises à jour : "
                  + (config.url or "défaut (origin du méta vivant, en HTTPS)"))
        con.print("PAT : enregistré (update_source.pat, 0600)"
                  if config.pat else "PAT : aucun (usage anonyme — dépôt public)")
        return 0
    wrote = False
    if url:
        path = root / "update_source.json"
        engine_journal.write_json_atomic(path, {"url": url})
        con.print(f"✓ source enregistrée : {url} ({path})")
        wrote = True
    if pat_stdin:
        pat = sys.stdin.readline().strip()
        if not pat:
            con.print("✗ aucun PAT reçu sur stdin — rien n'a été écrit.")
            return 1
        path = root / "update_source.pat"
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(descriptor, (pat + "\n").encode("utf-8"))
        finally:
            os.close(descriptor)
        os.chmod(path, 0o600)  # un fichier préexistant garde son mode strict
        con.print(f"✓ PAT enregistré ({path}, mode 0600).")
        wrote = True
    if not wrote:
        con.print("✗ rien à faire : --set-source <url>, --set-source-pat-stdin "
                  "ou --show-source.")
        return 2
    return 0

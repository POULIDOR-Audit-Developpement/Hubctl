# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Client HTTP du moteur de jobs — `hubctl update hub` et `hubctl update app`
deviennent clients (tâche 15 du plan « refonte du système de mise à jour »,
spec §6, §10, §19 ; tâche 12 de sa livraison 2 pour les apps).

La CLI ne met JAMAIS le Hub ni une app à jour elle-même : elle soumet un job
au démon (``hubctl update --serve``, :8778), affiche le plan, approuve après
confirmation, suit les événements du journal et traduit l'état terminal en
code de retour. Moteur injoignable → message d'état avec la consigne, jamais
d'exécution locale parallèle (un seul chemin de code, spec §6).
:func:`submit_and_follow` est ce chemin unique ; le Hub et les apps n'en
diffèrent que par la demande du job et le formateur du plan.

Un secret ne voyage jamais dans une demande de job : le démon répond 400.
Pour un job d'app, la CLI l'annonce avant de solliciter le moteur et donne
la consigne utile — la valeur vit dans le ``.env`` de l'app.

Pendant la transition (ancien démon encore en service, nouveau code déjà sur
disque), le client reconnaît l'ancien démon à son ``/health`` — sans clé
``engine`` — et refuse poliment avec la consigne
``sudo systemctl restart hubctl-update`` : jamais de boucle (spec §6, §19).

Source et PAT (spec §10) : ``hubctl update --set-source <url>
[--set-source-pat-stdin]`` écrit ``update_source.json`` et
``update_source.pat`` (0600) sous la racine d'état — en déléguant à
:func:`engine_git.save_source_config`, les contrôles du démon (livraison 3,
revue F1 : la CLI n'est pas un second écrivain) ; ``--show-source`` les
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
                     probe: Callable[..., object] | None = None,
                     run: Callable[..., engine_proc.CmdResult] | None = None,
                     ) -> str | None:
    """URL de base du démon : ``HUBCTL_ENGINE_URL`` si posée (prise telle
    quelle), sinon le premier de ``http://127.0.0.1:8778`` puis
    ``http://<passerelle docker0>:8778`` dont ``/health`` répond. ``None``
    si aucun — l'appelant affiche le remède, jamais d'exécution locale.

    ``run`` et ``probe`` valent ``None`` : l'exécuteur et la sonde du moteur,
    lus À L'APPEL — jamais capturés à la définition, pour qu'un test puisse
    les substituer (aucun test ne touche Docker ni un démon réel)."""
    runner = engine_proc.run if run is None else run
    prober = engine_proc.probe_json if probe is None else probe
    source = os.environ if environ is None else environ
    explicit = source.get(ENGINE_URL_ENV)
    if explicit:
        return explicit
    candidates = [LOCAL_CANDIDATE]
    gateway = _docker_gateway(runner)
    if gateway:
        candidates.append(f"http://{gateway}:{DEFAULT_PORT}")
    for base in candidates:
        if prober(f"{base}/health") is not None:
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
                   auto_approve: bool = False,
                   request: dict | None = None) -> tuple[int, dict]:
        """Soumission d'un job (POST /jobs) → ``(202, {job})`` ou ``(409, …)``.

        ``request`` est la demande d'une transaction d'app (``mode``,
        ``identity``, ``values``…) : ses clés partent AU PREMIER NIVEAU du
        corps, là où la route les lit — jamais imbriquées. ``kind``,
        ``subject`` et les drapeaux font foi sur toute clé homonyme (même
        règle que le démon). Sans ``request`` — le job ``hub`` — le corps est
        exactement celui de la livraison 1."""
        payload = {**dict(request or {}), "kind": kind, "subject": subject,
                   "dry_run": dry_run, "auto_approve": auto_approve}
        status, body = self._request("POST", "/jobs", payload=payload)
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

    def list_jobs(self, *, active: bool | None = None) -> list[dict]:
        """Les derniers jobs du journal (livraison 5, tâche 5), du plus
        récent au plus ancien — vue COMPACTE (``GET /jobs?compact=1`` : sans
        ``log_tail``, le client n'a pas à payer 50 journaux par lecture ;
        limite serveur 50 jobs). ``active=True`` : non terminaux seuls
        (``&active=1``, combinable au compact). Un corps sans liste (démon
        inattendu) rend une liste vide : l'appelant tranche sur une liste."""
        query = "compact=1"
        if active:
            query += "&active=1"
        status, body = self._request("GET", f"/jobs?{query}")
        if status != 200 or not isinstance(body, dict):
            raise EngineError(status, body)
        jobs = body.get("jobs")
        if not isinstance(jobs, list):
            return []
        return [job for job in jobs if isinstance(job, dict)]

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


# ── Origine d'un retour manuel (livraison 5, tâche 5) ────────────────────────


def find_last_rollback_origin(jobs: list[dict], subject: str) -> dict | None:
    """Le job d'origine d'un retour manuel de ``subject``, ou ``None``.

    Réplique exacte du ruling du centre (miroir Hub, ``_rollback_open``) :
    parmi les jobs de CE sujet (la liste de :meth:`EngineClient.list_jobs`,
    du plus récent au plus ancien), le DERNIER job TERMINAL fait foi —
    rollback possible seulement s'il est ``succeeded`` ∧ ``kind`` ``app``/
    ``hub`` ∧ ``restore_point`` conservé. Un ``kind=rollback`` plus vieux
    dans l'historique n'est jamais une origine ; un retour réussi étant
    alors le dernier terminal, il FERME le sujet jusqu'à la prochaine mise
    à jour réussie (ruling L4-2 : un rollback ne s'annule pas, le point
    d'origine reste conservé mais ne se soumet plus). La garde DISQUE du
    démon (``restore/manifest.json``) reste la foi au moment de la
    soumission : un point purgé entre la lecture et la soumission est un
    refus 409 du moteur, restitué tel quel."""
    for job in jobs:                       # plus récent d'abord
        if str(job.get("subject") or "") != subject:
            continue
        if not engine_journal.is_terminal(str(job.get("state") or "")):
            continue                       # un job actif ne fait pas foi
        if (str(job.get("state") or "") == "succeeded"
                and str(job.get("kind") or "") in ("app", "hub")
                and str(job.get("restore_point") or "").strip()):
            return job
        return None                        # dernier terminal : non éligible
    return None


# ── Suivi d'un job : `update hub` et `update app` ───────────────────────────


def render_hub_plan(plan: dict) -> str:
    """Le plan du Hub tel que l'admin le juge : versions de → à, clés
    ``.env`` ajoutées ou retirées, étapes hôte (les valeurs manquantes sont
    demandées à l'approbation, jamais affichées comme si elles existaient).
    Formateur pur : le texte, une ligne par élément."""
    lines = [f"plan : {plan.get('from_version') or '?'} → "
             f"{plan.get('to_version') or '?'}"]
    env = plan.get("env") or {}
    lines += [f"  .env ajouté : {key}" for key in env.get("added") or []]
    lines += [f"  .env retiré : {key}" for key in env.get("removed") or []]
    lines += [f"  étape hôte : {step.get('id')} — {step.get('detail')}"
              for step in plan.get("host_steps") or []]
    return "\n".join(lines)


def _print_plan(con, plan: dict,
                render_plan: Callable[[dict], str] | None) -> None:
    """Le plan du job, formaté par le formateur de sa transaction (Hub par
    défaut) et imprimé ligne à ligne."""
    for line in (render_plan or render_hub_plan)(plan).split("\n"):
        con.print(line)


def _show_host_step_block(con, plan: dict) -> None:
    """L'unique consigne du parc pour une étape hôte (spec §9) : la liste
    puis ``sudo ./install.sh`` — jamais un second « sudo » à côté."""
    con.print("étapes hôte requises avant la mise à jour :")
    for step in plan.get("host_steps") or []:
        con.print(f"  · {step.get('id')} — {step.get('detail')}")
    con.print(f"consigne unique : {HOST_STEP_REMEDY}")
    con.print("relancez ensuite la mise à jour — le job reprendra par un recheck.")


# ── Secrets d'app : jamais dans une demande de job ───────────────────────────
# Le démon répond 400 à toute clé ou valeur secrète d'une demande (garde du
# journal, à la soumission comme à l'approbation). Pour un job d'app, la CLI
# anticipe ce refus et donne la consigne utile : la valeur vit dans le .env
# de l'app. Même prédicat que le démon — la CLI et lui ne divergent jamais.


def _app_folder(request: dict | None) -> str:
    """Dossier réel de l'app ciblée (``request.identity.folder``), ``""``
    sinon — lu à la soumission pour nommer son ``.env`` dans les consignes."""
    identity = (request or {}).get("identity")
    return str(identity.get("folder") or "") if isinstance(identity, dict) else ""


def _missing_values(job: dict) -> list[str]:
    """Noms des variables obligatoires manquantes du plan du job."""
    plan = job.get("plan") or {}
    return list((plan.get("env") or {}).get("missing_required") or [])


def _secret_named(names: list[str]) -> list[str]:
    """Les noms qui portent un mot de secret — le prédicat même de la garde
    du démon (``engine_journal._is_secret_key`` : ``SMTP_PASSWORD`` oui,
    ``SMTP_HOST`` non)."""
    return [name for name in names if engine_journal._is_secret_key(name)]


def _env_remedy(folder: str) -> str:
    """La consigne d'un secret d'app : sa valeur vit dans le ``.env`` de
    l'app, jamais dans une demande de job."""
    where = f" (APPS/{folder}/.env)" if folder else ""
    return (f"écrivez sa valeur dans le .env de l'app{where}, "
            "puis relancez la mise à jour")


def _refusal_message(error: EngineError) -> str:
    """Un refus du démon en clair : la clé ``erreur`` de son corps JSON —
    jamais le corps brut. Le remède générique du démon (le jeton du parc ne
    vit qu'en ~/.config/hubctl) est retiré : il ne convient pas à un secret
    d'app, dont la consigne est :func:`_env_remedy`."""
    body = error.body
    message = (str(body["erreur"]) if isinstance(body, dict) and body.get("erreur")
               else str(error))
    return message.replace(f" ; {engine_journal._REMEDY}", "")


def _is_secret_refusal(message: str) -> bool:
    """Vrai si le refus du démon porte sur un secret (garde du journal)."""
    return "secret" in message.lower()


def _show_engine_error(con, error: EngineError, lead: str, *, app: bool,
                       folder: str = "") -> None:
    """Un refus ou une erreur du démon. Job d'app : le message du démon en
    clair et, pour un secret, la consigne du ``.env`` ; le Hub garde le
    message de la livraison 1 à l'octet près."""
    message = _refusal_message(error) if app else str(error)
    con.print(f"✗ {lead} : {message}")
    if app and _is_secret_refusal(message):
        con.print(f"  consigne : {_env_remedy(folder)}")


def _show_secret_named(con, blocked: list[str], missing: list[str],
                       folder: str) -> None:
    """Valeurs obligatoires manquantes à nom de secret : jamais demandées au
    terminal ni soumises — le démon les refuserait. Rien n'est approuvé."""
    con.print("✗ valeurs obligatoires manquantes à nom de secret : "
              + ", ".join(blocked))
    con.print("  un secret ne passe jamais dans une demande de job : le moteur "
              "le refuse, à la soumission comme à l'approbation.")
    others = [name for name in missing if name not in blocked]
    if others:
        con.print("  autres valeurs obligatoires manquantes, demandées au "
                  "terminal à la relance : " + ", ".join(others))
    con.print(f"  consigne : {_env_remedy(folder)}")


def submit_and_follow(console, client: "EngineClient | None", *, kind: str,
                      subject: str, request: dict | None,
                      dry_run: bool, yes: bool,
                      isatty: Callable[[], bool] | None = None,
                      render_plan: Callable[[dict], str] | None = None,
                      on_verdict: Callable[[dict], None] | None = None,
                      success_states: frozenset[str] = frozenset(
                          {"succeeded"})
                      ) -> int:
    """Soumet un job au moteur et le suit jusqu'à son verdict — l'UNIQUE
    chemin du client (contrat tâche 15, étendu aux apps en livraison 2).

    ``kind``/``subject`` nomment le job ; ``request`` est la demande de la
    transaction (``None`` pour le Hub : corps de soumission inchangé ;
    ``mode``, ``identity``, ``values`` d'une app sinon, au premier niveau du
    corps) ; ``render_plan`` formate le plan du job à l'approbation (le plan
    Hub par défaut) ; ``client`` vaut ``None`` : le démon est découvert et
    authentifié ici.

    ``on_verdict`` (livraison 3, tâche 1) : appelé avec le VERDICT du job
    quand le suivi atteint un état terminal — ``{}`` s'il n'en a pas — avant
    le retour, et une seule fois. Il ne change pas le contrat de retour : le
    code seul dit l'issue, le verdict dit ce que le job a fait (une
    installation y range son certificat et son coffre). Rien n'est remis
    sans état terminal : démon injoignable, soumission refusée, plan refusé.

    ``success_states`` (livraison 5, tâche 5) : les états VAINQUEURS, ceux
    qui rendent 0 — ``{"succeeded"}`` par défaut (mises à jour, comportement
    inchangé) ; le retour manuel passe ``{"rolled_back"}``, seul état où
    « défaire » a réussi. Hors vainqueur, la lecture reste celle des mises à
    jour : un ``rolled_back`` (retour arrière automatique) rend 3, tout
    autre état terminal 1.

    Soumet un job (``auto_approve = dry_run``), affiche le plan à
    l'approbation, demande les valeurs manquantes une à une si terminal
    (échec avec message sinon), confirme ``[O/n]`` au terminal (``--yes``
    requis sinon, sortie 2), approuve puis suit les événements jusqu'à
    l'état terminal. Étapes hôte → liste + ``sudo ./install.sh``, sortie 1
    sans rien approuver. Retour : 0 si l'état terminal est dans
    ``success_states``, 3 ``rolled_back`` (hors vainqueurs), 1 sinon ;
    démon injoignable ou ancien démon → message + consigne, 4.
    """
    con = console
    interactive = (isatty if isatty is not None else sys.stdin.isatty)()
    # Le Hub garde le comportement de la livraison 1 à l'octet près ; les
    # consignes propres aux secrets d'app ne s'appliquent qu'aux jobs d'app.
    app = kind != "hub"
    folder = _app_folder(request) if app else ""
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
    # Sans demande, le mot-clé n'est pas passé à create_job : le corps de
    # soumission du Hub (et ses clients) reste celui de la livraison 1.
    extra = {"request": request} if request else {}
    try:
        code, payload = client.create_job(kind, subject, dry_run=dry_run,
                                          auto_approve=dry_run, **extra)
    except EngineUnreachable as error:
        con.print(f"✗ {error}")
        return 4
    except EngineError as error:
        _show_engine_error(con, error, "soumission refusée par le démon",
                           app=app, folder=folder)
        return 1
    if code == 409:
        job = (payload.get("job") or {}) if isinstance(payload, dict) else {}
        if not job and isinstance(payload, dict):
            # 409 NON-busy : le démon a refusé pour une raison propre
            # (origine inconnue, point purgé, cycle de réparation…) — son
            # ``detail`` (ou ``erreur``) fait foi ; le message générique
            # reste réservé à la garde de file (payload avec ``job``).
            reason = str(payload.get("detail")
                         or payload.get("erreur") or "").strip()
            if reason:
                con.print(f"✗ {reason}")
                return 1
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
                    job_request = dict(current.get("request") or {})
                    if not job_request.get("auto_approve"):
                        _print_plan(con, current.get("plan") or {}, render_plan)
                        if app:
                            missing = _missing_values(current)
                            blocked = _secret_named(missing)
                            if blocked:
                                _show_secret_named(con, blocked, missing, folder)
                                return 2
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
        _show_engine_error(con, error, "erreur du moteur pendant le job",
                           app=app, folder=folder)
        return 1

    final = current.get("verdict")
    verdict = dict(final) if isinstance(final, dict) else {}
    detail = verdict.get("detail") or current.get("error")
    if detail:
        con.print(f"verdict : {state} — {detail}")
    if on_verdict is not None:
        on_verdict(verdict)
    if state in success_states:
        return 0
    if state == "rolled_back":
        return 3
    return 1


def action_update_hub_via_engine(console, *, dry_run: bool = False,
                                  yes: bool = False,
                                  client: "EngineClient | None" = None,
                                  isatty: Callable[[], bool] | None = None) -> int:
    """``hubctl update hub`` — le client du moteur (contrat tâche 15).

    Enveloppe de :func:`submit_and_follow` pour le job du Hub : sans demande
    (``request=None`` — corps de soumission et suivi inchangés depuis la
    livraison 1), plan formaté par :func:`render_hub_plan`."""
    return submit_and_follow(console, client, kind="hub", subject="hub",
                             request=None, dry_run=dry_run, yes=yes,
                             isatty=isatty, render_plan=render_hub_plan)


def _collect_missing_values(con, job: dict, interactive: bool) -> dict | None:
    """Les variables obligatoires manquantes du plan : demandées une à une
    si terminal, sinon échec avec message (``None`` → sortie 2)."""
    missing = _missing_values(job)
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
    stdin, ne va JAMAIS dans un journal ni en argv, n'est JAMAIS affiché.

    L'écriture est déléguée à :func:`engine_git.save_source_config` — les
    mêmes contrôles que ``PUT /source`` du démon (livraison 3, revue F1 :
    la CLI n'est plus un second écrivain sans validation) ; URL et PAT sont
    contrôlés AVANT toute écriture, le stdin est lu AVANT la délégation."""
    con = console
    root = engine_journal.state_root()
    if show:
        config = engine_git.load_source_config(root)
        con.print("source des mises à jour : "
                  + (config.url or "défaut (origin du méta vivant, en HTTPS)"))
        con.print("PAT : enregistré (update_source.pat, 0600)"
                  if config.pat else "PAT : aucun (usage anonyme — dépôt public)")
        return 0
    pat: str | None = None
    if pat_stdin:
        pat = sys.stdin.readline().strip()
        if not pat:
            con.print("✗ aucun PAT reçu sur stdin — rien n'a été écrit.")
            return 1
    if url is None and pat is None:
        con.print("✗ rien à faire : --set-source <url>, --set-source-pat-stdin "
                  "ou --show-source.")
        return 2
    try:
        engine_git.save_source_config(root, url=url, pat=pat)
    except ValueError as error:
        # Le message de save_source_config ne recopie jamais la valeur —
        # elle peut porter un jeton : affiché tel quel, sans l'URL fautive.
        con.print(f"✗ {error}")
        return 1
    except OSError as error:
        reason = error.strerror or type(error).__name__
        con.print(f"✗ écriture du réglage de la source impossible ({reason}).")
        return 1
    if url is not None:
        # Valeur validée avant l'écriture : une URL HTTPS nue, sûre à montrer.
        con.print(f"✓ source enregistrée : {url} "
                  f"({root / engine_git.SOURCE_URL_FILE})")
    if pat is not None:
        con.print(f"✓ PAT enregistré ({root / engine_git.SOURCE_PAT_FILE}, "
                  "mode 0600).")
    return 0

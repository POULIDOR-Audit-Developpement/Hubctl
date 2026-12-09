# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""`hubctl app install <url-git>` — une commande, l'app tourne, PAR le moteur.

Isolation : tout se passe sous tmp_path. Trois objets injectés journalisent
leurs appels dans une liste d'événements commune (`b.events`) — c'est elle qui
verrouille les ORDRES (fiche du Hub approuvée AVANT la soumission, dépendances
d'abord et chacune par son propre job) :

- le faux Hub (`actions._hub_api`) : login, registre, approbation, allocation
  des ports, CA ;
- l'espion du moteur (`_SpyClient`, client donné à `action_app_install`) : la
  demande de chaque job, son verdict ; il joue la bascule du moteur sur disque
  (clone devenu `APPS/<slug>` et son `.env`) ;
- `actions.utils.run_shell` : l'APERÇU de la source (clone superficiel dont la
  CLI lit `depends.yaml` avant de soumettre) et, au rattrapage d'une app déjà
  installée, les relances du certificat.

Plus aucun docker, make build/up ni git d'installation côté CLI : ce travail
vit dans le moteur (tâches 6 à 9) — le certificat de la CA du Hub et le coffre
avec, depuis la livraison 3 (tâche 1) : le JOB les prend en charge, son verdict
le dit, la CLI l'affiche. La garde autouse `_no_real_engine` interdit
le vrai démon du parc de développement ; le coffre réel n'est jamais atteint.

Valeurs d'exemple uniquement (RFC 5737, slugs génériques) : aucune valeur du parc.
"""
import datetime
import io
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import NameOID
from rich.console import Console

from hubctl_cli import actions, env_manager, engine_git, hub_state, socle
from hubctl_cli import engine_client, engine_journal as jrn, engine_proc

HOST = "192.0.2.10"
GOOD_PW = "admin-test"        # mot de passe admin courant du faux Hub
STALE_PW = "admin-perime"     # celui du .env du Hub, périmé (changé à la 1ʳᵉ connexion)
WRONG_PW = "admin-faux"       # valeur d'environnement erronée
TOKEN = "jeton-admin-test"
# La finalisation d'un job d'installation réussi, telle que le moteur la rend
# (livraison 3, tâche 1) : certificat de la CA du Hub en service, coffre
# synchronisé, aucun avertissement.
_FINALIZE_OK = {"cert": "ok", "coffre": "synced"}
# Ce que le moteur exige d'une source installable (engine_tx._INSTALL_REQUIRED_FILES).
TEMPLATE_FILES = ("docker-compose.yml", "Makefile", ".env.example", "VERSION")


def _u(slug):
    return f"git@github.com:exemple/{slug}.git"


# ── Garde : rien de réel dans ces tests ──────────────────────────────────────
# Le parc de développement porte un vrai démon `hubctl-update` (jeton lisible
# sur disque) et la vraie racine du parc. `app install` devient cliente du
# moteur : sans cette garde, un test qui oublierait son espion lui parlerait.


@pytest.fixture(autouse=True)
def _no_real_engine(monkeypatch):
    """Aucun test de ce fichier ne parle à un démon réel ni à Docker : la
    découverte du démon (``connect()``) et l'exécuteur du moteur
    (``engine_proc.run``) lèvent, sauf si le test leur substitue un client
    espion (:class:`_SpyClient`, posé par défaut par le banc :class:`_Bench`).
    Le parc de développement peut avoir un démon vivant — jamais touché."""
    def forbidden(what):
        def fail(*_a, **_k):
            raise AssertionError(f"{what} : rien de réel dans les tests "
                                 "— substituez un espion (_SpyClient)")
        return fail
    monkeypatch.setattr(engine_client, "connect", forbidden("connect()"))
    monkeypatch.setattr(engine_proc, "run", forbidden("engine_proc.run"))
    monkeypatch.setattr(engine_proc, "probe_json", forbidden("engine_proc.probe_json"))


def test_no_real_engine_guard_is_active(monkeypatch, tmp_path):
    """La garde autouse de ce fichier est en place : sans substitution, un
    appel réel à la découverte du démon ou à l'exécuteur du moteur lève —
    jamais le démon vivant du parc de développement (jeton lisible sur
    disque), jamais Docker.

    Le test reste inoffensif si la garde manquait : la découverte s'arrête
    avant toute sonde (``resolve_base_url`` ne renvoie aucun candidat) et la
    commande est ``true``."""
    monkeypatch.setattr(engine_client, "resolve_base_url", lambda **_kw: None)
    with pytest.raises(AssertionError, match="rien de réel"):
        engine_client.connect()
    with pytest.raises(AssertionError, match="rien de réel"):
        engine_proc.run(["true"], log_path=tmp_path / "run.log")


# ── Mini-PKI réelle (Ed25519 : instantané) ───────────────────────────────────


class _Pki:
    """CA du Hub, un cert serveur signé par elle, un cert auto-signé, un cert
    signé par une autre CA."""

    def __init__(self):
        self.ca_key = ed25519.Ed25519PrivateKey.generate()
        self.ca_name = self._name("Hub Example CA")
        self.ca_pem = self._pem(self._signed(self.ca_name, self.ca_name, self.ca_key, self.ca_key, ca=True))
        self.hub_signed = self._issue("app-exemple", self.ca_key, self.ca_name)
        own = ed25519.Ed25519PrivateKey.generate()
        me = self._name("localhost")
        self.self_signed = self._pem(self._signed(me, me, own, own))
        self.other_ca = self._issue("app-exemple", ed25519.Ed25519PrivateKey.generate(),
                                    self._name("Autre CA"))

    @staticmethod
    def _name(cn):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    def _signed(self, subject, issuer, subject_key, issuer_key, *, ca=False):
        now = datetime.datetime.now(datetime.timezone.utc)
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
                   .public_key(subject_key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - datetime.timedelta(days=1))
                   .not_valid_after(now + datetime.timedelta(days=365)))
        if ca:
            builder = builder.add_extension(x509.BasicConstraints(ca=True, path_length=None),
                                            critical=True)
        return builder.sign(issuer_key, None)

    def _issue(self, cn, issuer_key, issuer_name):
        key = ed25519.Ed25519PrivateKey.generate()
        return self._pem(self._signed(self._name(cn), issuer_name, key, issuer_key))

    @staticmethod
    def _pem(cert):
        return cert.public_bytes(serialization.Encoding.PEM).decode()


# ── Dépôts simulés ───────────────────────────────────────────────────────────


def _compose(env_lines=(), services=("api", "frontend")):
    parts = ["services:\n"]
    for svc in services:
        parts.append(f"  {svc}:\n    image: ${{APP_SLUG:-x}}-{svc}\n")
        if svc == "api" and env_lines:
            parts.append("    environment:\n" + "".join(f"      {line}\n" for line in env_lines))
    return "".join(parts)


MAKEFILE_FULL = """\
.PHONY: sync-env build up restart-api restart-frontend
sync-env:
	@true
build: sync-env
	@true
up: sync-env
	@true
restart-api:
	@true
restart-frontend:
	@true
"""
MAKEFILE_NO_RESTART = MAKEFILE_FULL.replace("restart-api:\n\t@true\n", "").replace(
    "restart-frontend:\n\t@true\n", "")
MAKEFILE_MINIMAL = "build:\n\t@true\nup:\n\t@true\n"


def _env_example(name="Mon application", extra=()):
    return "".join([
        "APP_SLUG=mon-app\n", f"APP_NAME={name}\n",
        "API_PORT=9000\n", "FRONTEND_PORT=4200\n", "FRONTEND_HTTPS_PORT=4201\n",
        "HTTPS_ENABLED=true\n", f"HUB_HOST={HOST}\n", "HUB_API_PORT=8000\n",
        "POSTGRES_PASSWORD=placeholder-pw\n", *extra,
    ])


class _Repo:
    """Ce que `git clone` matérialise (squelette du template POULIDOR)."""

    def __init__(self, url, *, name="Mon application", depends=(), depends_raw=None,
                 env_lines=(), env_example=None, makefile=MAKEFILE_FULL,
                 services=("api", "frontend"), https=True, cert_sync_ok=True,
                 clone_fails=False, files=TEMPLATE_FILES):
        self.url = url
        self.depends = list(depends)          # [(slug, note)]
        self.depends_raw = depends_raw        # contenu brut (YAML cassé)
        self.env_lines = list(env_lines)
        self.env_example = _env_example(name) if env_example is None else env_example
        self.makefile = makefile
        self.services = tuple(services)
        self.https = https
        self.cert_sync_ok = cert_sync_ok
        self.clone_fails = clone_fails
        self.files = tuple(files)

    def materialize(self, dest: Path):
        dest.mkdir(parents=True)
        for name in self.files:
            (dest / name).write_text("")
        if "docker-compose.yml" in self.files:
            (dest / "docker-compose.yml").write_text(_compose(self.env_lines, self.services))
        if "Makefile" in self.files:
            (dest / "Makefile").write_text(self.makefile)
        if ".env.example" in self.files:
            (dest / ".env.example").write_text(self.env_example)
        if self.depends_raw is not None:
            (dest / "depends.yaml").write_text(self.depends_raw)
        elif self.depends:
            (dest / "depends.yaml").write_text(
                yaml.dump({"depends_on": [{"slug": s, "note": n} for s, n in self.depends]}))


class _Shell:
    """Stub de `utils.run_shell`. L'APERÇU de la source (clone superficiel dont
    la CLI lit `depends.yaml` avant de soumettre) matérialise le dépôt HORS du
    parc ; `make restart-*` et `docker compose restart` (rattrapage d'une app
    déjà installée : certificat de la CA du Hub) sont journalisés (cible,
    budget) avec leur effet
    attendu (cert du Hub au redémarrage de l'api). Le clone d'installation, le
    `.env`, le build, le `up` et la porte de santé vivent dans le moteur :
    c'est `_SpyClient` qui les joue."""

    def __init__(self, bench):
        self.b = bench
        self.repos: dict[str, _Repo] = {}
        self.installed: dict[str, _Repo] = {}
        self.make: list[tuple[str, str, object]] = []        # (slug, cible, budget)
        self.compose: list[tuple[str, str, object]] = []     # (service, cwd, budget)
        self.clones: list[list[str]] = []                    # commandes `git clone` (aperçus)

    def add(self, slug, url=None, **kw) -> _Repo:
        repo = _Repo(url or _u(slug), **kw)
        self.repos[repo.url] = repo
        return repo

    def repo_for(self, url) -> _Repo | None:
        """Dépôt simulé d'une URL git, quelle qu'en soit la forme (SSH ou HTTPS)."""
        wanted = engine_git.normalize_git_url(url)
        return next((r for r in self.repos.values()
                     if engine_git.normalize_git_url(r.url) == wanted), None)

    def __call__(self, cmd, **kwargs):
        cmd = list(cmd)
        if cmd[:2] == ["git", "clone"]:
            url, dest = cmd[-2], Path(cmd[-1])
            self.clones.append(cmd)
            self.b.events.append(f"peek:{dest.name}")
            repo = self.repo_for(url)
            if repo is None or repo.clone_fails:
                return 128
            repo.materialize(dest)
            return 0
        if cmd[0] == "make":
            slug, target = Path(cmd[2]).name, cmd[-1]
            self.make.append((slug, target, kwargs.get("timeout")))
            self.b.events.append(f"make:{slug}:{target}")
            return self._effect(self.installed.get(slug), Path(cmd[2]), target)
        if cmd[:3] == ["docker", "compose", "restart"]:
            cwd = kwargs.get("cwd")
            self.compose.append((cmd[3], str(cwd), kwargs.get("timeout")))
            self.b.events.append(f"compose-restart:{Path(cwd).name}:{cmd[3]}")
            return self._effect(self.installed.get(Path(cwd).name), Path(cwd), f"restart-{cmd[3]}")
        return 0

    def _effect(self, repo, dest, target):
        if repo is None:
            return 0
        if target == "restart-api" and repo.cert_sync_ok:    # cert_sync au démarrage du socle
            self._write_cert(dest, self.b.pki.hub_signed)
        return 0

    @staticmethod
    def _write_cert(dest, pem):
        (dest / "ssl").mkdir(parents=True, exist_ok=True)
        (dest / "ssl" / "server.crt").write_text(pem)

    def targets(self, slug):
        return [(t, budget) for s, t, budget in self.make if s == slug]


# ── Moteur espion ────────────────────────────────────────────────────────────


class _SpyClient:
    """Client du moteur espion : le contrat des routes /jobs, tel que
    `engine_client.submit_and_follow` le consomme.

    `create_job` enregistre la demande dans `sent` (ce que POST /jobs reçoit :
    kind, subject, drapeaux, request) et journalise `job:<slug>` dans `events`
    du banc — l'ordre avec les appels Hub s'y vérifie. La VRAIE garde secrets du
    démon y est appliquée (`engine_journal._refuse_secrets`) : un secret dans
    une demande est refusé (EngineError 400), comme en vrai. `approve` joue le
    verdict selon `outcomes` ({slug: état terminal}, `succeeded` par défaut) :
    un succès est la bascule du moteur — le clone devient `APPS/<slug>` avec le
    `.env` né de l'exemple et des valeurs de la requête, certificat auto-signé
    au `up` — ; un échec est `_install_undo`, rien ne reste en vivant.

    Le verdict d'un succès porte la finalisation du JOB (livraison 3, tâche 1)
    — `finalize` (`cert`, `coffre`) et ses avertissements —, tels que donnés à
    la construction (`finalize=None` : un verdict SANS finalisation, celui
    d'un démon ancien) ; le certificat n'est `ok` que pour une app HTTPS.
    """

    def __init__(self, bench, sent=None, *, outcomes=None, unreachable=False,
                 finalize=_FINALIZE_OK, finalize_warnings=None):
        self.b = bench
        self.sent = sent if sent is not None else []
        self.jobs: dict[str, dict] = {}
        self.outcomes = dict(outcomes or {})
        self.unreachable = unreachable
        self.approvals: list[tuple[str, dict]] = []
        self.finalize = None if finalize is None else dict(finalize)
        self.finalize_warnings = list(finalize_warnings or [])

    def create_job(self, kind, subject, *, dry_run=False, auto_approve=False,
                   request=None):
        if self.unreachable:
            raise engine_client.EngineUnreachable("démon injoignable (espion)")
        body = {"kind": kind, "subject": subject, "dry_run": dry_run,
                "auto_approve": auto_approve, "request": request}
        try:
            jrn._refuse_secrets(body)
        except ValueError as error:
            raise engine_client.EngineError(400, {"erreur": str(error)}) from None
        self.sent.append(body)
        self.b.events.append(f"job:{subject}")
        job_id = f"20261207-120000-app-{subject}-{len(self.jobs):04x}"
        self.jobs[job_id] = {"id": job_id, "state": "awaiting_approval", "seq": 0,
                             "subject": subject, "body": body,
                             "request": {"auto_approve": auto_approve},
                             "plan": {}, "verdict": None}
        return 202, {"job": {"id": job_id, "state": "queued"}}

    def approve(self, job_id, values):
        job = self.jobs[job_id]
        self.approvals.append((job["subject"], dict(values)))
        state = self.outcomes.get(job["subject"], "succeeded")
        job["state"] = state
        if state != "succeeded":
            job["verdict"] = {"reason": "build", "detail": "échec du build (espion)"}
        else:
            self._switch(job)
            job["verdict"] = {"reason": "installed", "detail": "installée"}
            if self.finalize is not None:       # la finalisation du job
                repo = self.b.shell.installed.get(job["subject"])
                https = repo.https if repo is not None else True
                job["verdict"]["finalize"] = {
                    **self.finalize,
                    "cert": self.finalize["cert"] if https else "unknown"}
                job["verdict"]["warnings"] = list(self.finalize_warnings)
        self.b.events.append(f"verdict:{job['subject']}:{state}")
        return 200, {"job": job}

    def _switch(self, job):
        """La bascule du moteur (tâche 9) : le clone du work space devient
        `APPS/<dossier>` avec son `.env` final ; jamais `make` ni `sync-env`."""
        request = job["body"]["request"] or {}
        dest = self.b.app_dir(job["subject"])
        repo = self.b.shell.repo_for(request["identity"]["remote_url"])
        repo.materialize(dest)
        self.b.shell.installed[job["subject"]] = repo
        env = dict(env_manager.read_env(dest / ".env.example"))
        env.update(request.get("values") or {})
        env.setdefault("HTTPS_ENABLED", "true")
        (dest / ".env").write_text("".join(f"{k}={v}\n" for k, v in env.items()))
        if repo.https and env["HTTPS_ENABLED"].strip().lower() not in ("false", "0"):
            _Shell._write_cert(dest, self.b.pki.self_signed)   # scripts/generate-ssl.sh

    def get_job(self, job_id):
        return dict(self.jobs[job_id])

    def events(self, job_id, *, after=0):
        job = self.jobs[job_id]
        job["seq"] += 1
        return [{"seq": job["seq"], "type": "state_changed",
                 "state": job["state"], "step": "switch"}]

    def cancel(self, job_id):
        self.jobs[job_id]["state"] = "cancelled"
        return 200, {"job": self.jobs[job_id]}

    def subjects(self):
        """Slugs des jobs soumis, dans l'ordre."""
        return [demand["subject"] for demand in self.sent]


def _spy_client(b, sent, **kw) -> _SpyClient:
    """Espion du moteur journalisant ses demandes dans `sent`."""
    return _SpyClient(b, sent=sent, **kw)


# ── Hub simulé ───────────────────────────────────────────────────────────────


class _Hub:
    """Hub en mémoire derrière `actions._hub_api` : login, registre, approbation, CA."""

    def __init__(self, bench, admin_pw=GOOD_PW):
        self.b = bench
        self.admin_pw = admin_pw
        self.apps: dict[str, dict] = {}
        self.calls: list[tuple[str, str, object, object]] = []   # (méthode, chemin, corps, jeton)
        self.create_status = 201
        self.login_status: int | None = None   # force le statut du login (403 : compte désactivé)
        self.expires_at = "2999-01-01T00:00:00Z"
        self.down = False
        self.ports: dict[str, dict] = {}       # allocations (slug → ports, sous-réseau)
        self.allocate_status = 200             # force le refus de l'allocation (409 : pool saturé)
        self.no_subnet = False                 # Hub ancien : aucun sous-réseau attribué

    def __call__(self, method, path, *, token=None, body=None, timeout=30):
        self.calls.append((method, path, body, token))
        self.b.events.append(f"http:{method} {path}")
        if self.down:
            return 0, None
        if method == "POST" and path == "/api/auth/login":
            if self.login_status is not None:
                return self.login_status, {"detail": "Compte désactivé"}
            if body == {"username": "admin", "password": self.admin_pw}:
                return 200, {"access_token": TOKEN, "expires_at": self.expires_at}
            return 401, {"detail": "Identifiants incorrects"}
        if method == "GET" and path == "/api/pki/ca.crt":      # endpoint public
            return 200, self.b.pki.ca_pem
        if method == "POST" and path == "/api/apps/allocate-ports":
            # Réseaux Docker / whitelist du LAN seulement, sans jeton ; idempotent
            # par (slug, host) : la même app retrouve ses ports.
            if self.allocate_status != 200:
                return self.allocate_status, {"detail": "Pool de ports saturé"}
            slug = body["slug"]
            reused = slug in self.ports
            if not reused:
                n = len(self.ports)
                self.ports[slug] = {
                    "api_port": 9101 + n, "frontend_port": 4201 + n,
                    "frontend_https_port": 4202 + n,
                    "subnet": None if self.no_subnet else f"10.42.{100 + n}.0/24"}
            return 200, {**self.ports[slug], "host": body.get("host"), "reused": reused}
        if token != TOKEN:
            return 401, {"detail": "Non autorisé"}
        if method == "GET" and path == "/api/apps/":
            return 200, list(self.apps.values())
        if method == "POST" and path == "/api/apps/":
            if body["slug"] in self.apps:
                return 400, {"detail": "Ce slug existe déjà"}
            if self.create_status != 201:
                return self.create_status, {"detail": "Dépôt non certifié app Hub"}
            entry = {**body, "approval_status": "approved", "is_active": True,
                     "api_url": f"http://{HOST}:{body.get('api_port')}",
                     "frontend_url": f"https://{HOST}:{body.get('frontend_https_port')}",
                     "callback_url": f"https://{HOST}:{body.get('frontend_https_port')}/callback"}
            self.apps[entry["slug"]] = entry
            return 201, {"application": entry}
        if method == "POST" and path.endswith("/approve"):
            entry = self.apps.get(path.split("/")[3])
            if entry is None:
                return 404, {"detail": "Application non trouvée"}
            if entry["approval_status"] != "pending":
                return 400, {"detail": "n'est pas en attente d'approbation"}
            entry["approval_status"], entry["is_active"] = "approved", True
            return 200, {"message": "ok"}
        return 404, {"detail": "Introuvable"}

    def paths(self):
        return [f"{m} {p}" for m, p, _body, _t in self.calls]

    def bodies(self, path, method=None):
        return [body for m, p, body, _t in self.calls if p == path and method in (None, m)]


# ── Banc de test ─────────────────────────────────────────────────────────────


class _Bench:
    def __init__(self, monkeypatch, tmp_path):
        self.pki = _Pki()
        self.events: list[str] = []
        self.apps_dir = tmp_path / "APPS"
        self.hub_dir = tmp_path / "HUB_base"
        for d in (self.apps_dir, self.hub_dir):
            d.mkdir()
        self.set_hub_env()
        self.docker_ok = True
        self.apps_writable = True
        self.health_calls: list[tuple[str, object]] = []
        self.coffre: list[str] = []
        self.allocates: list[tuple[str, str, str, str]] = []   # (hôte Hub, port, slug, IP hôte)
        self.shell = _Shell(self)
        self.hub = _Hub(self)
        self.spy = _SpyClient(self)        # moteur : un job réussi par défaut
        self.peek = tmp_path / "peek"      # aperçus de source : jamais le parc, jamais /tmp
        self.con = Console(file=io.StringIO(), record=True, width=400, force_terminal=False)
        monkeypatch.delenv("HUBCTL_ADMIN_PASSWORD", raising=False)
        self.real_hub_api = actions._hub_api
        self.real_writable = actions._apps_dir_writable
        self.real_wait_cert = actions._wait_hub_signed_cert

        # ── Aucune écriture hors tmp_path, aucun coffre réel, aucun docker/make réel ──
        monkeypatch.setattr(hub_state, "PARC_ROOT", tmp_path)
        monkeypatch.setattr(hub_state, "HUB_DIR", self.hub_dir)
        monkeypatch.setattr(hub_state, "APPS_DIR", self.apps_dir)
        for name in ("vault_path", "backups_dir", "recovery_dir"):
            monkeypatch.setattr(hub_state, name, lambda *a, _n=name, **k: tmp_path / _n)
        monkeypatch.setattr(actions, "_get_vault", self._never)
        monkeypatch.setattr(actions, "_sync_app_coffre", self._coffre)
        monkeypatch.setattr(actions, "disk_guard", lambda *a, **kw: True)
        monkeypatch.setattr(actions, "_apps_dir_writable", lambda: self.apps_writable)
        monkeypatch.setattr(hub_state, "check_docker", lambda: self.docker_ok)
        # Aperçu de source et allocation des ports : rien de réel (ni git hors
        # du stub, ni `ss`, ni IP de la machine, ni requête au Hub).
        monkeypatch.setattr(actions, "_peek_root", lambda: self.peek)
        monkeypatch.setattr(actions, "_detect_host_ip", lambda: HOST)
        monkeypatch.setattr(actions, "_find_free_port", self._free_port)
        monkeypatch.setattr(actions, "_allocate_ports_http", self._allocate)
        monkeypatch.setattr(engine_client, "_POLL_INTERVAL", 0)
        monkeypatch.setattr(actions, "_hub_api", self.hub)
        monkeypatch.setattr(actions.utils, "run_shell", self.shell)
        monkeypatch.setattr(actions, "_health_check", self._health)
        self.socle_build = mock.Mock()        # jamais appelé par `app install` : le socle est au moteur
        monkeypatch.setattr(socle, "socle_build", self.socle_build)
        monkeypatch.setattr(actions, "_wait_hub_signed_cert",
                            lambda cert, ca_pem, timeout=60: actions._cert_signed_by_hub(
                                Path(cert).read_bytes(), ca_pem) == "hub")

    @staticmethod
    def _never(*a, **k):
        raise AssertionError("le coffre réel ne doit jamais être atteint par `app install`")

    def _coffre(self, con, name, **kw):
        self.coffre.append(name)
        self.events.append(f"coffre:{name}")

    def _health(self, target, console=None, timeout=60, port_override=None):
        self.health_calls.append((target, timeout))
        self.events.append(f"health:{target}")
        return self.health_result(target)

    def health_result(self, target):
        return True

    @staticmethod
    def _free_port(start, end, used=None):
        """Repli local : le premier port libre de la plage (aucun `ss` réel)."""
        used = used or set()
        return next((port for port in range(start, end + 1) if port not in used), None)

    def _allocate(self, hub_host, hub_api_port, slug, host_ip):
        """`POST /api/apps/allocate-ports` joué par le faux Hub (journalisé
        avec les autres appels Hub) ; None quand le Hub est injoignable ou refuse."""
        self.allocates.append((hub_host, hub_api_port, slug, host_ip))
        status, data = self.hub("POST", "/api/apps/allocate-ports",
                                body={"slug": slug, "host": host_ip})
        return data if status == 200 else None

    def set_hub_env(self, **kw):
        env = {"HUB_HOST": HOST, "HUB_API_PORT": "8000", "ADMIN_USERNAME": "admin", **kw}
        (self.hub_dir / ".env").write_text("".join(f"{k}={v}\n" for k, v in env.items()))

    def out(self):
        # clear=False : sortie cumulée (un 2ᵉ appel ne vide pas le journal).
        return self.con.export_text(clear=False)

    def install(self, targets, **kw):
        if isinstance(targets, str):
            targets = [targets]
        kw.setdefault("yes", True)
        # Toujours un espion du moteur (jamais `client=None` → jamais connect()).
        kw["client"] = kw.pop("client", self.spy)
        return actions.action_app_install(self.con, list(targets), **kw)

    def app_dir(self, slug):
        return self.apps_dir / slug

    def app_env(self, slug):
        return env_manager.read_env(self.app_dir(slug) / ".env")


@pytest.fixture
def b(monkeypatch, tmp_path):
    return _Bench(monkeypatch, tmp_path)


@pytest.fixture
def admin_pw(b, monkeypatch):
    """Mot de passe admin fourni par l'environnement (source n°1)."""
    monkeypatch.setenv("HUBCTL_ADMIN_PASSWORD", GOOD_PW)


def _present(b, slug="app-exemple", *, cert=None, makefile=MAKEFILE_FULL,
             services=("api", "frontend")):
    """App déjà installée : dossier APPS/<slug> complet."""
    d = b.app_dir(slug)
    d.mkdir()
    (d / "Makefile").write_text(makefile)
    (d / "docker-compose.yml").write_text(_compose(services=services))
    (d / ".env").write_text(
        f"APP_SLUG={slug}\nAPP_NAME={slug}\nAPI_PORT=9000\nFRONTEND_PORT=4200\n"
        f"FRONTEND_HTTPS_PORT=4201\nHTTPS_ENABLED=true\nHUB_HOST={HOST}\n")
    b.shell.installed[slug] = b.shell.add(slug)
    if cert:
        _Shell._write_cert(d, cert)
    return d


# ══ (0) Délégation au moteur : ops Hub avant, job, puis AFFICHAGE ═════════
# Tâche 13 de la livraison 2 : la CLI ne déploie plus elle-même — et tâche 1 de
# la livraison 3 : elle ne fait plus le post-verdict non plus (certificat de la
# CA du Hub, coffre). `_install_hub_ops` (login admin, ports, fiche approuvée)
# est le point de couture testable ; le client du moteur est un espion. Plus
# de `before_up` : la fiche existe et est approuvée AVANT la soumission.


def test_install_submits_engine_job_with_hub_ops_first(b, monkeypatch):
    """(brief) Les ops Hub précèdent la soumission d'UN job `app` en mode
    `install`, porteur des valeurs non secrètes qu'elles retournent."""
    sent, ops_calls = [], []
    monkeypatch.setattr(actions, "_install_hub_ops",
                        lambda run, slug, parsed: ops_calls.append(slug) or {"APP_SLUG": slug, "API_PORT": "9101"})
    b.shell.add("monapp", url="https://github.com/org/monapp.git")
    rc = b.install(["https://github.com/org/monapp.git"], client=_spy_client(b, sent))
    assert rc == 0
    assert ops_calls == ["monapp"]                          # fiche créée et approuvée AVANT le job
    assert sent[0]["request"]["mode"] == "install"
    assert sent[0]["request"]["values"]["API_PORT"] == "9101"
    assert "POSTGRES_PASSWORD" not in sent[0]["request"]["values"]     # secret jamais dans la requête


def test_install_post_verdict_runs_cert_and_coffre(b, admin_pw):
    """(brief) Après le verdict RÉUSSI : plus rien côté CLI — ni relance pour
    le certificat de la CA du Hub, ni coffre. C'est le JOB qui les a pris en
    charge (relance de l'api puis du frontend, coffre) et son verdict le dit ;
    la CLI se contente de l'afficher."""
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    assert b.shell.make == [] and b.shell.compose == []      # aucune relance
    assert b.coffre == []                                     # aucun coffre
    assert b.health_calls == [("hub", 30)]                    # le précheck du Hub seul
    assert not any("ca.crt" in path for path in b.hub.paths())   # plus de CA à la CLI
    out = b.out()
    assert "CA du Hub" in out and "sauvegardés dans le coffre" in out


def test_install_no_longer_restarts_after_verdict(b, admin_pw, monkeypatch):
    """(brief, livraison 3) Les deux fonctions de la CLI qui assuraient le
    post-verdict ne sont plus appelées par `action_app_install` : espions
    jamais déclenchés — le job fait, la CLI affiche son verdict."""
    restarts, coffres = [], []
    monkeypatch.setattr(actions, "_restart_for_hub_cert",
                        lambda *a, **k: restarts.append(a) or ("", True))
    monkeypatch.setattr(actions, "_sync_app_coffre",
                        lambda *a, **k: coffres.append(a))
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    assert restarts == [] and coffres == []
    assert "CA du Hub" in b.out()            # lu dans le verdict, pas constaté


def test_install_shows_the_finalize_of_the_verdict(b, admin_pw):
    """Le verdict du job dit ce que sa finalisation a fait : l'état du
    certificat (colonne « Certificat »), le coffre, et ses avertissements —
    affichés tels quels ; l'app est en service (rc 0)."""
    spy = _SpyClient(b, finalize={"cert": "self_signed", "coffre": "failed"},
                     finalize_warnings=[
                         "ssl/server.crt toujours absent 10 s après la relance de l'api",
                         "la sauvegarde du coffre a échoué (OSError) — hubctl vault backup"])
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple"), client=spy) == 0
    out = b.out()
    assert "auto-signé" in out
    assert "⚠ ssl/server.crt toujours absent" in out
    assert "⚠ la sauvegarde du coffre a échoué" in out
    assert "✓ Certificat signé" not in out and "sauvegardés dans le coffre" not in out
    assert "1/1 app(s) en service" in out


def test_install_shows_a_neutral_verdict_without_warning(b, admin_pw):
    """Certificat inconnu (app HTTP, ou non émis) et coffre passé (absent ou
    verrouillé) : « — » dans la colonne, une INFORMATION pour le coffre —
    jamais un avertissement sans objet."""
    spy = _SpyClient(b, finalize={"cert": "unknown", "coffre": "skipped"})
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple"), client=spy) == 0
    out = b.out()
    assert "ℹ" in out and "Coffre non synchronisé" in out
    assert "⚠" not in out and "CA du Hub" not in out and "auto-signé" not in out


def test_install_tolerates_a_verdict_without_finalize(b, admin_pw):
    """Transition : un démon ancien rend un verdict sans `finalize` — la CLI
    n'échoue pas (« — » dans la colonne), et n'affiche rien qu'elle ne sait."""
    spy = _SpyClient(b, finalize=None)
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple"), client=spy) == 0
    out = b.out()
    assert "✓ installée" in out and "1/1 app(s) en service" in out
    assert "✓ Certificat" not in out and "coffre" not in out


def test_install_keeps_the_app_in_service_on_an_engine_warning(b, admin_pw):
    """Le moteur n'annule jamais une installation parce que sa finalisation a
    échoué : une api qui ne répond plus après SA relance est un avertissement
    du verdict — la CLI l'affiche, et l'app compte en service (rc 0)."""
    spy = _SpyClient(b, finalize={"cert": "unknown", "coffre": "skipped"},
                     finalize_warnings=[
                         "l'api ne répond plus après sa relance pour le certificat "
                         "de la CA du Hub — voir logs/install_finalize.log"])
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple"), client=spy) == 0
    out = b.out()
    assert "⚠ l'api ne répond plus après sa relance" in out
    assert "1/1 app(s) en service" in out


def test_install_hub_sheet_approved_before_submission(b, admin_pw):
    """(règle 6) La fiche existe et est APPROUVÉE au registre du Hub avant la
    soumission du job : login → allocation des ports → fiche créée approuvée
    → job. Fin de l'orchestration retardée (`before_up`) : plus aucun appel au
    Hub entre la soumission et le verdict."""
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    ev = b.events
    assert ev.index("http:POST /api/auth/login") < ev.index("http:POST /api/apps/allocate-ports")
    assert ev.index("http:POST /api/apps/allocate-ports") < ev.index("http:POST /api/apps/")
    assert ev.index("http:POST /api/apps/") < ev.index("job:app-exemple")
    assert b.hub.apps["app-exemple"]["approval_status"] == "approved"
    job, verdict = ev.index("job:app-exemple"), ev.index("verdict:app-exemple:succeeded")
    assert not any(e.startswith("http:") for e in ev[job:verdict])


def test_install_hub_failure_refuses_submission(b, monkeypatch):
    """(brief) Les ops Hub échouent : AUCUN job n'est soumis — jamais une
    installation sans fiche ni ports alloués ; la fiche, elle, n'existe pas."""
    def _boom(run, slug, parsed): raise RuntimeError("hub injoignable")
    monkeypatch.setattr(actions, "_install_hub_ops", _boom)
    sent = []
    b.shell.add("monapp", url="https://github.com/org/monapp.git")
    rc = b.install(["https://github.com/org/monapp.git"], client=_spy_client(b, sent))
    assert rc == 1 and sent == []                          # pas de job si la fiche n'existe pas
    assert not b.app_dir("monapp").exists()
    assert "hub injoignable" in b.out()


def _reg(b, slug):
    """Inscrit une app au registre du faux Hub, avec son URL git."""
    b.hub.apps[slug] = {"slug": slug, "approval_status": "approved", "is_active": True,
                        "git_repo_url": _u(slug)}


def _dep(b, slug, **kw):
    """Dépendance connue du registre du Hub (git_repo_url) et clonable."""
    _reg(b, slug)
    return b.shell.add(slug, **kw)


def test_install_deps_install_recursively_as_jobs(b, admin_pw):
    """(brief) Chaque dépendance de `depends.yaml` s'installe par son PROPRE
    job, en séquence : le verdict d'une dépendance tombe avant la soumission
    du job de l'app qui l'exige (le moteur n'accepte qu'un job à la fois), et
    récursivement (l'app dépend de B, qui dépend de A). Une seule fois chacune."""
    _dep(b, "dep-a")
    _dep(b, "dep-b", depends=[("dep-a", "référentiel")])
    b.shell.add("app-exemple", depends=[("dep-a", ""), ("dep-b", "compta")])
    assert b.install(_u("app-exemple")) == 0
    assert b.spy.subjects() == ["dep-a", "dep-b", "app-exemple"]
    ev = b.events
    assert (ev.index("verdict:dep-a:succeeded") < ev.index("job:dep-b")
            < ev.index("verdict:dep-b:succeeded") < ev.index("job:app-exemple"))
    assert b.coffre == []                      # le coffre est l'affaire du job
    # chaque job porte l'identité de SA source et ses propres valeurs
    requests = {d["subject"]: d["request"] for d in b.spy.sent}
    assert requests["dep-a"]["identity"]["remote_url"] == "https://github.com/exemple/dep-a.git"
    assert requests["dep-a"]["values"]["APP_SLUG"] == "dep-a"
    assert requests["app-exemple"]["values"]["APP_SLUG"] == "app-exemple"
    assert requests["dep-a"]["values"]["API_PORT"] != requests["app-exemple"]["values"]["API_PORT"]


def test_install_confirm_without_tty_requires_yes(b):
    """(brief) Sans terminal (aucun `confirm`) et sans --yes : la confirmation
    est impossible — code 2, RIEN de soumis, aucune fiche créée (la CLI refuse
    avant même de solliciter le moteur)."""
    b.shell.add("app-exemple")
    rc = b.install(_u("app-exemple"), yes=False)
    assert rc == 2
    assert b.spy.sent == [] and b.hub.calls == [] and not b.app_dir("app-exemple").exists()
    out = b.out()
    assert "--yes" in out and "annulée" in out


# Clés de la requête d'installation que le moteur attend (le dict de
# `_install_hub_ops`, cf. INSTALL_VALUES de test_engine_tx_install) : jamais un
# secret, toujours `API_PORT` et `APP_SLUG`.
INSTALL_VALUE_KEYS = {"APP_SLUG", "APP_NAME", "API_PORT", "FRONTEND_PORT",
                      "FRONTEND_HTTPS_PORT", "APP_SUBNET", "HUB_HOST", "HUB_URL",
                      "HOST_IP", "HUB_API_PORT", "HOST_UID"}


def test_install_request_has_no_secret_and_carries_the_slug(b, admin_pw):
    """(règle 6) La requête soumise ne porte AUCUN secret — l'espion y applique
    la VRAIE garde du démon (`engine_journal._refuse_secrets`) : un secret vaut
    un refus 400, l'installation échoue. `values.APP_SLUG` vaut le slug (le
    moteur refuse toute divergence avec l'identité), `API_PORT` est toujours
    là, et l'identité est celle que le moteur attend."""
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    (demand,) = b.spy.sent
    assert (demand["kind"], demand["subject"], demand["auto_approve"]) == (
        "app", "app-exemple", False)
    request = demand["request"]
    assert request["mode"] == "install"
    values = request["values"]
    assert values["APP_SLUG"] == "app-exemple" and values["API_PORT"]
    assert set(values) == INSTALL_VALUE_KEYS                 # aucune clé secrète, rien d'autre
    assert request["identity"] == {
        "folder": "app-exemple", "compose_project": "app-exemple",
        "remote_url": "https://github.com/exemple/app-exemple.git",
        "app_slug": "app-exemple", "path": str(b.apps_dir / "app-exemple")}


def test_install_request_couvre_les_variantes_declarees_par_l_exemple(b, admin_pw):
    """Les apps héritées déclarent des variantes historiques des clés
    (`APP_PORT`, `APP_PORT_API`, `APP_HOST`, `SERVER_IP`) : l'ancien `.env` de
    la CLI les remplaçait, le moteur ne connaît que les clés canoniques. Elles
    partent dans la requête — UNIQUEMENT quand l'exemple de l'app les déclare :
    le moteur ajoute au `.env` toute clé reçue, une variante non déclarée ne
    doit pas naître."""
    b.shell.add("app-exemple", env_example=_env_example(
        extra=["APP_PORT=1\n", "APP_PORT_API=2\n", "APP_HOST=ailleurs\n", "SERVER_IP=ailleurs\n"]))
    b.shell.add("app-b")
    assert b.install([_u("app-exemple"), _u("app-b")]) == 0
    heritee, canonique = (demand["request"]["values"] for demand in b.spy.sent)
    assert heritee["APP_PORT"] == heritee["APP_PORT_API"] == heritee["API_PORT"] == "9101"
    assert heritee["APP_HOST"] == heritee["SERVER_IP"] == heritee["HOST_IP"] == HOST
    assert set(canonique) == INSTALL_VALUE_KEYS, "aucune variante pour une app qui ne les déclare pas"
    env = b.app_env("app-exemple")
    assert env["APP_PORT"] == "9101" and env["SERVER_IP"] == HOST
    assert "APP_HOST" not in b.app_env("app-b")


def test_install_job_failure_runs_neither_cert_nor_coffre(b, admin_pw):
    """(règle 6) Job en échec — le moteur a défait son installation, rien n'est
    en vivant : ni la CA du Hub, ni la relance pour le certificat, ni le coffre
    (il n'y a plus rien à sécuriser). La fiche, elle, a bien été créée avant."""
    spy = _SpyClient(b, outcomes={"app-exemple": "failed"})
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple"), client=spy) == 1
    assert spy.subjects() == ["app-exemple"]
    assert b.hub.apps["app-exemple"]["approval_status"] == "approved"
    assert b.coffre == [] and b.shell.make == [] and b.shell.compose == []
    assert not any("ca.crt" in path for path in b.hub.paths())
    assert not b.app_dir("app-exemple").exists()
    out = b.out()
    assert "échec du job" in out and "installée" not in out.replace("n'est pas installée", "")


def test_install_engine_unreachable_returns_4_and_stops(b, admin_pw):
    """Moteur injoignable : code 4 (consigne affichée par le suivi du job) ; les
    cibles suivantes ne sont pas tentées — leurs fiches seraient créées, et
    leurs jobs refusés, pour rien. La dépendance d'une app n'échappe pas à la
    règle : l'app qui l'exige n'est pas soumise non plus."""
    b.shell.add("app-a")
    b.shell.add("app-b")
    spy = _SpyClient(b, unreachable=True)
    assert b.install([_u("app-a"), _u("app-b")], client=spy) == 4
    assert spy.sent == []
    assert set(b.hub.apps) == {"app-a"}                 # la fiche d'app-b n'est pas créée
    assert not b.app_dir("app-a").exists() and not b.app_dir("app-b").exists()
    out = b.out()
    assert "injoignable" in out and "non tentée" in out and "app-b" in out


class _SansDossier(_SpyClient):
    """Verdict « réussi » sans rien en vivant (moteur et CLI ne voient pas le
    même parc)."""

    def _switch(self, job):
        pass


def test_install_job_reussi_sans_dossier_n_est_pas_en_service(b, admin_pw):
    """Un verdict réussi sans `APPS/<slug>` : l'app n'est PAS déclarée en
    service (rc 1), ni relance ni coffre — l'écart est nommé."""
    spy = _SansDossier(b)
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple"), client=spy) == 1
    assert spy.subjects() == ["app-exemple"]
    out = b.out()
    assert "absent" in out and "0/1 app(s) en service" in out
    assert b.coffre == [] and b.shell.make == []


def test_install_app_http_affiche_son_url(b, admin_pw):
    """Une app qui sert en HTTP n'a pas de certificat à recharger : le JOB ne
    relance rien pour elle — et la CLI toujours rien. L'URL affichée est celle
    du `.env` installé par le moteur."""
    b.shell.add("app-exemple", https=False,
                env_example=_env_example().replace("HTTPS_ENABLED=true", "HTTPS_ENABLED=false"))
    assert b.install(_u("app-exemple")) == 0
    assert b.shell.make == [] and b.shell.compose == [] and b.coffre == []
    assert "CA du Hub" not in b.out()
    front = b.hub.ports["app-exemple"]["frontend_port"]
    assert f"http://{HOST}:{front}" in b.out()


def test_install_ne_lance_ni_build_ni_up_ni_socle_cote_cli(b, admin_pw):
    """(règle 4) Le déploiement est le travail du moteur : la CLI ne lance
    ni `make build/up/sync-env`, ni `docker compose up`, ni build du socle,
    ni relance pour le certificat, et n'écrit pas le `.env` (il naît dans le
    job). Côté CLI, il n'y a que l'aperçu de la source."""
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    assert b.socle_build.assert_not_called() is None   # le socle est garanti par le moteur
    assert b.shell.make == [] and b.shell.compose == []
    (peek,) = b.shell.clones
    assert peek[:8] == ["git", "clone", "--depth", "1", "--branch", "main", "--", _u("app-exemple")]
    assert not peek[8].startswith(str(b.apps_dir))          # aperçu hors du parc
    assert not any(b.peek.iterdir())                       # … et toujours retiré
    assert b.app_env("app-exemple")                        # le .env est celui du job
    out = b.out()
    assert "make sync-env" not in out and "make build" not in out


def test_source_peek_clone_reel_profond_et_retire(tmp_path, monkeypatch):
    """L'aperçu est un VRAI `git clone --depth 1 --branch main` — vérifié avec le
    git de la machine sur un dépôt LOCAL (`file://` : aucun réseau, aucun
    démon). depends.yaml et .env.example y sont lus, hors du parc ; le dossier
    est retiré en sortie de bloc, clone en échec compris."""
    depot = tmp_path / "depot"
    depot.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(depot), "-c", "user.name=test",
                        "-c", "user.email=test@example.com", *args],
                       check=True, capture_output=True)
    (depot / "depends.yaml").write_text("depends_on: []\n")
    (depot / ".env.example").write_text("HTTPS_ENABLED=false\n")
    git("init", "-b", "main")
    git("add", "-A")
    git("commit", "-m", "initiale")
    peek_root = tmp_path / "peek"
    monkeypatch.setattr(actions, "_peek_root", lambda: peek_root)
    con = Console(file=io.StringIO(), width=200, record=True)

    with actions._source_peek(con, "app-exemple", f"file://{depot}") as source:
        assert source is not None and source.parent.parent == peek_root
        assert actions._read_depends(source) == []
        assert env_manager.read_env(source / ".env.example") == {"HTTPS_ENABLED": "false"}
        shallow = subprocess.run(["git", "-C", str(source), "rev-parse", "--is-shallow-repository"],
                                 check=True, capture_output=True, text=True).stdout.strip()
        assert shallow == "true"
    assert not any(peek_root.iterdir()), "l'aperçu est retiré en sortie de bloc"

    with actions._source_peek(con, "absente", f"file://{tmp_path / 'ailleurs'}") as source:
        assert source is None, "source illisible : rien n'est soumis"
    assert not any(peek_root.iterdir())
    assert "Échec du clone" in con.export_text()


# ══ (a) Dépendances ══════════════════════════════════════════════════════════
# `depends.yaml` est lu sur un APERÇU de la source (clone superficiel hors du
# parc) : chaque dépendance absente s'installe d'abord, par son propre job.


def test_dependances_installees_d_abord_dans_l_ordre_une_fois_chacune(b, admin_pw):
    """La source de l'app est lue d'abord (depends.yaml) ; chaque dépendance
    absente s'installe AVANT elle par son propre job, dans l'ordre déclaré — le
    verdict de l'une avant la soumission de la suivante —, une seule fois même
    quand deux apps de la commande la partagent."""
    _dep(b, "dep-a")
    _dep(b, "dep-b", depends=[("dep-a", "référentiel")])
    b.shell.add("app-exemple", depends=[("dep-a", "référentiel"), ("dep-b", "compta")])
    b.shell.add("app-b", depends=[("dep-a", "référentiel")])

    assert b.install([_u("app-exemple"), _u("app-b")]) == 0

    assert b.spy.subjects() == ["dep-a", "dep-b", "app-exemple", "app-b"]
    ev = b.events
    assert ev.index("peek:app-exemple") < ev.index("job:dep-a")
    assert ev.count("job:dep-a") == 1 and ev.count("peek:dep-b") == 1
    assert (ev.index("verdict:dep-a:succeeded") < ev.index("job:dep-b")
            < ev.index("verdict:dep-b:succeeded") < ev.index("job:app-exemple"))
    for slug in ("dep-a", "dep-b", "app-exemple", "app-b"):
        assert b.app_env(slug), f"{slug} doit avoir un .env"
    assert b.coffre == []                      # le coffre est l'affaire du job


def test_cycle_de_dependances_erreur_claire(b, admin_pw):
    """A → B → A : erreur explicite, rien n'est soumis ni créé au Hub (le
    registre a seulement été lu pour résoudre B), rc 1."""
    b.shell.add("app-a", depends=[("app-b", "")])
    b.shell.add("app-b", depends=[("app-a", "")])
    _reg(b, "app-b")                      # résolue par le registre : le cycle est bien atteint
    rc = b.install(_u("app-a"))
    assert rc == 1
    assert "cycle de dépendances : app-a → app-b → app-a" in b.out()
    assert b.spy.sent == [] and "POST /api/apps/" not in b.hub.paths()
    assert not b.app_dir("app-a").exists() and not b.app_dir("app-b").exists()


def test_auto_dependance_est_un_cycle(b):
    b.shell.add("app-a", depends=[("app-a", "moi-même")])
    rc = b.install(_u("app-a"))
    assert rc == 1
    assert "cycle de dépendances : app-a → app-a" in b.out()
    assert b.spy.sent == []


def test_no_deps_ignore_les_dependances_avec_avertissement(b):
    b.shell.add("dep-a")
    b.shell.add("app-exemple", depends=[("dep-a", "référentiel")])
    rc = b.install(_u("app-exemple"), no_deps=True)
    assert rc == 0
    assert b.spy.subjects() == ["app-exemple"]
    assert "peek:dep-a" not in b.events
    out = b.out()
    assert "--no-deps" in out and "dep-a" in out


def test_dependance_introuvable_app_autonome_avec_avertissement(b):
    """Dépendance absente du registre : l'app s'installe SEULE (décision du
    27/11/2026 — la mise en place d'un Hub ne requiert pas les apps
    dépendantes), avec un avertissement explicite ; l'app suivante continue."""
    b.shell.add("app-exemple", depends=[("dep-x", "intégrations SI")])
    b.shell.add("app-b")
    rc = b.install([_u("app-exemple"), _u("app-b")])
    assert rc == 0
    out = b.out()
    assert "Dépendance « dep-x » absente du parc" in out
    assert "s'installe seule" in out
    assert b.spy.subjects() == ["app-exemple", "app-b"]
    assert b.app_dir("app-exemple").exists() and b.app_env("app-exemple")


def test_dependance_introuvable_sans_jeton_admin_n_interroge_pas_le_registre(b):
    """Sans mot de passe admin (pas de TTY), la source « registre » est
    simplement indisponible : le registre n'est pas interrogé, avertissement,
    app autonome."""
    b.shell.add("app-exemple", depends=[("dep-x", "")])
    rc = b.install(_u("app-exemple"))
    assert rc == 0
    assert "GET /api/apps/" not in b.hub.paths(), "sans jeton admin, le registre n'est pas interrogé"
    assert "Dépendance « dep-x » absente du parc" in b.out()
    assert b.spy.subjects() == ["app-exemple"]


def test_dependance_resolue_via_le_registre_hub(b, admin_pw):
    """(b) absente du parc → GET /api/apps/ (champ git_repo_url), jeton admin."""
    _dep(b, "dep-reg")
    b.shell.add("app-exemple", depends=[("dep-reg", "")])
    rc = b.install(_u("app-exemple"))
    assert rc == 0
    assert b.hub.paths()[0] == "POST /api/auth/login"
    assert "GET /api/apps/" in b.hub.paths()
    assert b.spy.subjects() == ["dep-reg", "app-exemple"]
    assert b.app_env("dep-reg")


def test_dependance_deja_installee_est_ignoree(b):
    """Présente = APPS/<slug>, ou un dossier dont le .env déclare APP_SLUG=<slug>
    (précédent pra_restore._resolve_app_dir : le dossier diverge souvent du slug)."""
    for folder, env in (("dep-a", "APP_SLUG=dep-a\n"), ("Dep_B", "APP_SLUG=dep-b\n")):
        d = b.app_dir(folder)
        d.mkdir()
        (d / "Makefile").write_text("up:\n\t@true\n")
        (d / ".env").write_text(env)
    b.shell.add("dep-a")
    b.shell.add("dep-b")
    b.shell.add("app-exemple", depends=[("dep-a", ""), ("dep-b", "")])
    rc = b.install(_u("app-exemple"))
    assert rc == 0
    assert [e for e in b.events if e.startswith("peek:")] == ["peek:app-exemple"]
    assert b.spy.subjects() == ["app-exemple"]
    assert "déjà installée" in b.out()


def test_dependance_en_echec_fait_echouer_ses_dependants(b, admin_pw):
    """Le job de la dépendance échoue (le moteur défait son installation) : les
    apps qui en dépendent ne sont pas soumises ; son autre dépendant échoue tout
    de suite, sans la retenter."""
    _dep(b, "dep-a")
    b.shell.add("app-exemple", depends=[("dep-a", "")])
    b.shell.add("app-b", depends=[("dep-a", "")])
    spy = _SpyClient(b, outcomes={"dep-a": "failed"})
    rc = b.install([_u("app-exemple"), _u("app-b")], client=spy)
    assert rc == 1
    assert spy.subjects() == ["dep-a"]                    # tentée une seule fois
    assert not any(b.app_dir(s).exists() for s in ("dep-a", "app-exemple", "app-b"))
    out = b.out()
    assert "dépendance « dep-a » non installée" in out
    assert "Dépendance « dep-a » en échec plus tôt" in out


def test_depends_yaml_illisible_avertit_et_poursuit(b, admin_pw):
    """Tolérance du gabarit : YAML cassé → avertissement, app traitée comme autonome."""
    b.shell.add("app-exemple", depends_raw="depends_on: [slug: unclosed")
    rc = b.install(_u("app-exemple"))
    assert rc == 0
    assert b.spy.subjects() == ["app-exemple"]
    assert "depends.yaml" in b.out()


# ══ (c) Secrets par défaut : le prédicat partagé ═════════════════════════════
# La neutralisation des secrets par défaut vit dans le moteur
# (`engine_env.render_app_env`, test_engine_env et test_engine_tx_install) ; la
# CLI n'en garde que le prédicat de `app_secrets` (toujours utilisé par
# `_neutralize_default_secrets`, cf. test_app_secrets).


@pytest.mark.parametrize("name,default", [
    ("SECRET_KEY", "changeme-please"), ("ADMIN_PASSWORD", "admin123"),
    ("JWT_SECRET", "changeit"), ("DB_PASSWORD", "password"), ("API_TOKEN", "ChangeMe123!"),
    ("POSTGRES_PASSWORD", "app_password_secure_123"), ("CLIENT_SECRET", "valeur-insecure"),
    ("SIGNING_KEY", "mon-token-example"), ("DB_PASS", "1234"), ("ENCRYPTION_KEY", "0000"),
    ("SECRET", "secret"), ("DASHBOARD_PASSWORD", "a-changer"),
])
def test_is_placeholder_secret_oui(name, default):
    assert actions._is_placeholder_secret(name, default) is True


@pytest.mark.parametrize("name,default", [
    ("DATABASE_URL", "postgresql://app_user:app_password_secure_123@postgres:5432/app_db"),
    ("AUTH_MODE", "password"), ("LOG_LEVEL", "secret"), ("POSTGRES_USER", "app_user"),
    ("ADMIN_USERNAME", "admin"), ("PUBLIC_KEY", "changeme"), ("SECRET_NAME", "secret"),
    ("PASSWORD_HASH_ITERATIONS", "10000"), ("PASSWORD_RESET_URL", "changeit"),
    ("SECRET_KEY", ""), ("API_TOKEN", "9f3kq2"), ("APP_SECRET", "mz4tx8"),   # défauts réels
    ("FRONTEND_HTTPS_PORT", "4241"), ("EXCEL_PATH", "DATA/example.xls"),
    ("API_TOKEN", "https://auth.example.com/token"), ("DB_PASSWORD", "user:password@db"),
    ("SECRET_KEYS", "mot1,mot2"), ("JWT_SECRET", "{\"k\": \"password\"}"),
])
def test_is_placeholder_secret_non(name, default):
    assert actions._is_placeholder_secret(name, default) is False


# ══ (d) Pré-création approuvée ═════════════════════════════════════════════
# Le socle (images de base, contexte de build) est garanti par le moteur dans
# son work space : rien de tout cela côté CLI (cf. test_actions,
# test_legacy_install_helpers_are_gone).


def test_precreation_login_puis_post_apps_payload_exact(b):
    """(e) `POST /api/auth/login`, puis l'allocation des ports, puis
    `POST /api/apps/` — payload de l'UI (AppCreateSimplified : le Hub construit
    api_url/frontend_url/callback_url depuis les PORTS) : les ports alloués par
    le Hub, et tout cela AVANT la soumission du job (plus de `before_up`)."""
    b.set_hub_env(ADMIN_PASSWORD=GOOD_PW)
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0

    paths = b.hub.paths()
    assert paths[0] == "POST /api/auth/login"
    assert (paths.index("POST /api/auth/login") < paths.index("POST /api/apps/allocate-ports")
            < paths.index("GET /api/apps/") < paths.index("POST /api/apps/"))
    assert b.hub.bodies("/api/auth/login") == [{"username": "admin", "password": GOOD_PW}]
    assert b.hub.bodies("/api/apps/allocate-ports") == [{"slug": "app-exemple", "host": HOST}]
    assert b.allocates == [(HOST, "8000", "app-exemple", HOST)]   # par l'hôte du Hub, pas localhost
    assert b.hub.bodies("/api/apps/", method="POST") == [{
        "name": "app-exemple", "slug": "app-exemple", "requires_auth": True,
        "api_port": 9101, "frontend_port": 4201, "frontend_https_port": 4202,
        "create_service_account": False, "is_shared_service": False}]
    tokens = {p: t for _m, p, _body, t in b.hub.calls}
    assert tokens["/api/apps/"] == TOKEN and tokens["/api/auth/login"] is None
    assert tokens["/api/apps/allocate-ports"] is None       # réseaux Docker / whitelist : sans jeton

    ev = b.events
    assert (ev.index("http:POST /api/apps/") < ev.index("job:app-exemple")
            < ev.index("verdict:app-exemple:succeeded"))
    assert "approuvée" in b.out()


def test_install_ports_repli_local_si_le_hub_n_alloue_pas(b):
    """Le Hub n'alloue rien (injoignable, pool saturé) : repli local inchangé —
    premiers ports libres des plages de ``HUB_base/.env``, hors ceux des apps
    déjà installées, sans sous-réseau ; l'installation continue."""
    _present(b, "app-b")                                  # API_PORT=9000, FRONTEND_PORT=4200 : pris
    b.hub.allocate_status = 409
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    values = b.spy.sent[0]["request"]["values"]
    assert (values["API_PORT"], values["FRONTEND_PORT"],
            values["FRONTEND_HTTPS_PORT"]) == ("9001", "4201", "4202")
    assert "APP_SUBNET" not in values
    assert values["HUB_HOST"] == HOST and values["HUB_URL"] == f"http://{HOST}:8000"


def test_app_deja_au_registre_n_est_pas_recree(b, admin_pw):
    b.hub.apps["app-exemple"] = {"slug": "app-exemple", "approval_status": "approved",
                                 "is_active": True, "git_repo_url": None}
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    assert "POST /api/apps/" not in b.hub.paths(), "simple saut, jamais de mise à jour"
    assert "approuvée" in b.out()


def test_app_pending_au_registre_est_approuvee_pas_recree(b, admin_pw):
    b.hub.apps["app-exemple"] = {"slug": "app-exemple", "approval_status": "pending",
                                 "is_active": False, "git_repo_url": None}
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    assert "POST /api/apps/" not in b.hub.paths()
    assert "POST /api/apps/app-exemple/approve" in b.hub.paths()
    assert b.hub.bodies("/api/apps/app-exemple/approve") == [{"approve": True}]


def test_app_rejetee_par_un_admin_n_est_pas_approuvee(b, admin_pw):
    b.hub.apps["app-exemple"] = {"slug": "app-exemple", "approval_status": "rejected",
                                 "is_active": False, "git_repo_url": None}
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    assert not any(p.endswith("/approve") for p in b.hub.paths())
    assert "rejetée" in b.out()


def test_precreation_refusee_422_rest_en_attente(b, admin_pw):
    b.hub.create_status = 422
    b.shell.add("app-exemple")
    rc = b.install(_u("app-exemple"))
    assert rc == 0, "l'app répond : l'approbation manuelle reste possible"
    out = b.out()
    assert "422" in out and "en attente" in out.lower()


def test_payload_app_http_sans_https(b, admin_pw):
    """Une app qui déclare `HTTPS_ENABLED=false` dans son `.env.example` : sa
    fiche ne porte pas de port HTTPS (le Hub construit son frontend_url en
    http) — lu sur l'aperçu de la source, le `.env` n'existant pas encore."""
    b.shell.add("app-exemple", https=False,
                env_example=_env_example().replace("HTTPS_ENABLED=true", "HTTPS_ENABLED=false"))
    assert b.install(_u("app-exemple")) == 0
    assert "frontend_https_port" not in b.hub.bodies("/api/apps/", method="POST")[0]
    front = b.hub.ports["app-exemple"]["frontend_port"]
    assert f"http://{HOST}:{front}" in b.out()


@pytest.mark.parametrize("env,attendu", [
    ({"APP_NAME": "Application exemple", "API_PORT": "9000", "FRONTEND_PORT": "4200",
      "FRONTEND_HTTPS_PORT": "4201", "HTTPS_ENABLED": "true"},
     {"name": "Application exemple", "slug": "app-exemple", "requires_auth": True,
      "api_port": 9000, "frontend_port": 4200, "frontend_https_port": 4201,
      "create_service_account": False, "is_shared_service": False}),
    ({"API_PORT": "9000", "HTTPS_ENABLED": "false", "FRONTEND_PORT": "4200"},
     {"name": "App Exemple", "slug": "app-exemple", "requires_auth": True,
      "api_port": 9000, "frontend_port": 4200,
      "create_service_account": False, "is_shared_service": False}),
    ({}, {"name": "App Exemple", "slug": "app-exemple", "requires_auth": True,
          "create_service_account": False, "is_shared_service": False}),
])
def test_precreate_payload(env, attendu):
    assert actions._precreate_payload("app-exemple", env) == attendu


# ══ (f) Mot de passe admin ═══════════════════════════════════════════════════


def test_sans_mdp_admin_ni_tty_reste_en_attente_rc0(b):
    """(f) ni HUBCTL_ADMIN_PASSWORD, ni ADMIN_PASSWORD utilisable (changé à la
    première connexion), ni TTY : l'installation N'EST PAS bloquée."""
    b.set_hub_env(ADMIN_PASSWORD=STALE_PW)
    b.shell.add("app-exemple")
    rc = b.install(_u("app-exemple"))          # prompt_password=None ⇒ pas de TTY
    assert rc == 0
    assert b.spy.subjects() == ["app-exemple"]           # l'installation n'est pas bloquée
    out = b.out()
    assert "en attente" in out.lower()
    assert "En attente" in out and "approuve" in out
    assert "HUBCTL_ADMIN_PASSWORD" in out
    assert "POST /api/apps/" not in b.hub.paths()
    assert STALE_PW not in out and TOKEN not in out


def test_aucun_mdp_ni_jeton_dans_la_sortie(b, admin_pw):
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    out = b.out()
    assert GOOD_PW not in out and TOKEN not in out
    assert "Identifiants" not in out, "le corps d'erreur du login n'est pas recopié"


def test_mdp_admin_du_env_du_hub_puis_pas_de_prompt(b):
    b.set_hub_env(ADMIN_PASSWORD=GOOD_PW)
    b.shell.add("app-exemple")
    prompt = mock.Mock(return_value="ne-doit-pas-servir")
    assert b.install(_u("app-exemple"), prompt_password=prompt) == 0
    assert b.hub.bodies("/api/auth/login") == [{"username": "admin", "password": GOOD_PW}]
    prompt.assert_not_called()


def test_mdp_admin_env_faux_puis_celui_du_env_du_hub(b, monkeypatch):
    """Chaîne de résolution stricte : un HUBCTL_ADMIN_PASSWORD erroné ne masque
    pas un ADMIN_PASSWORD du .env encore valide (Hub neuf) — pas de prompt."""
    monkeypatch.setenv("HUBCTL_ADMIN_PASSWORD", WRONG_PW)
    b.set_hub_env(ADMIN_PASSWORD=GOOD_PW)
    prompt = mock.Mock(return_value=GOOD_PW)
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple"), prompt_password=prompt) == 0
    assert [body["password"] for body in b.hub.bodies("/api/auth/login")] == [WRONG_PW, GOOD_PW]
    prompt.assert_not_called()
    assert "approuvée" in b.out()


def test_mdp_admin_identique_dans_env_et_env_pas_de_double_tentative(b, monkeypatch):
    monkeypatch.setenv("HUBCTL_ADMIN_PASSWORD", STALE_PW)
    b.set_hub_env(ADMIN_PASSWORD=STALE_PW)
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    assert len(b.hub.bodies("/api/auth/login")) == 1, "même valeur : une seule tentative"


def test_mdp_admin_variable_d_environnement_prioritaire(b, admin_pw):
    b.set_hub_env(ADMIN_PASSWORD=STALE_PW)
    b.shell.add("app-exemple")
    prompt = mock.Mock(return_value=GOOD_PW)
    assert b.install(_u("app-exemple"), prompt_password=prompt) == 0
    assert b.hub.bodies("/api/auth/login") == [{"username": "admin", "password": GOOD_PW}]
    prompt.assert_not_called()


def test_mdp_admin_perime_bascule_sur_le_prompt_masque(b):
    b.set_hub_env(ADMIN_PASSWORD=STALE_PW)
    b.shell.add("app-exemple")
    saisies = iter(["saisie-fausse-1", GOOD_PW])
    assert b.install(_u("app-exemple"), prompt_password=lambda: next(saisies)) == 0
    mdp = [body["password"] for body in b.hub.bodies("/api/auth/login")]
    assert mdp == [STALE_PW, "saisie-fausse-1", GOOD_PW]
    out = b.out()
    assert "approuvée" in out and "saisie-fausse-1" not in out


def test_mdp_admin_prompt_vide_reste_en_attente(b):
    b.shell.add("app-exemple")
    rc = b.install(_u("app-exemple"), prompt_password=lambda: "")
    assert rc == 0
    assert b.hub.bodies("/api/auth/login") == []
    assert "en attente" in b.out().lower()


def test_mdp_admin_trois_essais_prompt_puis_renoncement(b):
    """3 saisies au plus : on reste sous la limite anti-bruteforce du Hub (5/min)."""
    b.set_hub_env(ADMIN_PASSWORD=STALE_PW)
    b.shell.add("app-exemple")
    saisies = iter(["a", "b", "c", "d"])
    rc = b.install(_u("app-exemple"), prompt_password=lambda: next(saisies))
    assert rc == 0
    assert len(b.hub.bodies("/api/auth/login")) == 4
    assert "en attente" in b.out().lower()


def test_mdp_admin_prompt_interrompu_reste_en_attente(b):
    def interrompu():
        raise EOFError()
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple"), prompt_password=interrompu) == 0
    assert b.hub.bodies("/api/auth/login") == []


def test_une_seule_connexion_admin_pour_toute_la_commande(b, admin_pw):
    b.shell.add("dep-a")
    b.shell.add("app-exemple", depends=[("dep-a", "")])
    b.shell.add("app-b")
    assert b.install([_u("app-exemple"), _u("app-b")]) == 0
    assert b.hub.paths().count("POST /api/auth/login") == 1


def test_compte_admin_desactive_pas_de_second_essai_ni_prompt(b):
    """HTTP 403 n'est pas un mot de passe périmé : inutile d'insister."""
    b.set_hub_env(ADMIN_PASSWORD=STALE_PW)
    prompt = mock.Mock(return_value=GOOD_PW)
    b.shell.add("app-exemple")
    b.hub.login_status = 403
    assert b.install(_u("app-exemple"), prompt_password=prompt) == 0
    assert len(b.hub.bodies("/api/auth/login")) == 1
    prompt.assert_not_called()
    assert "403" in b.out() and "en attente" in b.out().lower()


def test_jeton_admin_expire_en_cours_de_commande_une_reconnexion(b, monkeypatch):
    """Build très long : le jeton (8 h au Hub) peut expirer avant la pré-création
    — on se reconnecte, mots de passe non interactifs en tête."""
    monkeypatch.setenv("HUBCTL_ADMIN_PASSWORD", GOOD_PW)
    b.hub.expires_at = "2000-01-01T00:00:00Z"
    session = actions._HubAdminSession(b.con)
    assert session.token() == TOKEN
    assert session.token() == TOKEN
    assert len(b.hub.bodies("/api/auth/login")) == 2
    assert "admin-test" not in b.out()


def test_hub_injoignable_pour_le_login_n_bloque_pas(b, admin_pw):
    b.hub.down = True
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    assert "en attente" in b.out().lower()


# ══ (g) App déjà installée ═══════════════════════════════════════════════════


def test_app_deja_installee_est_sautee(b, admin_pw):
    """(g) APPS/<slug> existe → « déjà installée — ./hubctl update <slug> », rc 0."""
    _present(b)
    rc = b.install(_u("app-exemple"))
    assert rc == 0
    out = b.out()
    assert "déjà installée" in out and "./hubctl update app-exemple" in out
    assert b.shell.make == [] and b.shell.clones == [] and b.spy.sent == []


def test_deja_installee_rattrape_l_approbation(b, admin_pw):
    """« … ou relance avec HUBCTL_ADMIN_PASSWORD » doit être vrai : une app
    installée mais encore en attente au registre est approuvée, puis son cert
    est resynchronisé (api relancé avant le frontend). Jamais de création."""
    _present(b, cert=b.pki.self_signed)
    b.hub.apps["app-exemple"] = {"slug": "app-exemple", "approval_status": "pending",
                                 "is_active": False, "git_repo_url": None}
    rc = b.install(_u("app-exemple"))
    assert rc == 0
    assert b.hub.paths() == ["POST /api/auth/login", "GET /api/apps/",
                             "POST /api/apps/app-exemple/approve", "GET /api/pki/ca.crt"]
    ev = b.events
    assert (ev.index("http:GET /api/pki/ca.crt") < ev.index("make:app-exemple:restart-api")
            < ev.index("make:app-exemple:restart-frontend"))
    assert b.shell.targets("app-exemple") == [("restart-api", 120), ("restart-frontend", 120)]
    out = b.out()
    assert "approuvée" in out and "CA du Hub" in out


def test_deja_installee_rejetee_n_est_pas_approuvee(b, admin_pw):
    _present(b)
    b.hub.apps["app-exemple"] = {"slug": "app-exemple", "approval_status": "rejected",
                                 "is_active": False, "git_repo_url": None}
    rc = b.install(_u("app-exemple"))
    assert rc == 0
    assert b.hub.paths() == ["POST /api/auth/login", "GET /api/apps/"]
    assert "rejetée" in b.out() and b.shell.make == []


def test_deja_installee_deja_approuvee_n_est_jamais_relancee(b, admin_pw):
    """Ré-exécuter la commande sur un parc déjà en place ne doit PAS redémarrer
    des apps de production : seule une approbation qui vient d'avoir lieu
    justifie la relance (certificat)."""
    _present(b, cert=b.pki.self_signed)
    b.hub.apps["app-exemple"] = {"slug": "app-exemple", "approval_status": "approved",
                                 "is_active": True, "git_repo_url": None}
    rc = b.install(_u("app-exemple"))
    assert rc == 0
    # Lecture seule : login, registre, puis la CA pour étiqueter le certificat en place.
    assert b.hub.paths() == ["POST /api/auth/login", "GET /api/apps/", "GET /api/pki/ca.crt"]
    assert b.shell.make == [] and b.shell.compose == []
    out = b.out()
    assert "déjà installée" in out and "approuvée" in out and "auto-signé" in out


def test_deja_installee_rattrapage_api_ko_apres_relance_echec(b, admin_pw):
    _present(b, cert=b.pki.self_signed)
    b.hub.apps["app-exemple"] = {"slug": "app-exemple", "approval_status": "pending",
                                 "is_active": False, "git_repo_url": None}
    b.health_result = lambda target: target != "app-exemple"
    assert b.install(_u("app-exemple")) == 1


def test_deja_installee_sans_jeton_n_interroge_pas_le_hub_ni_ne_prompte(b):
    _present(b)
    prompt = mock.Mock(return_value=GOOD_PW)
    rc = b.install(_u("app-exemple"), prompt_password=prompt)
    assert rc == 0
    assert b.hub.calls == []
    prompt.assert_not_called()                # jamais de prompt pour une app déjà installée
    assert "déjà installée" in b.out()


# ══ Certificat signé par la CA du Hub — rattrapage d'une app déjà installée ══
# Le seul chemin CLI qui relance encore l'api puis le frontend : une app
# installée dont la fiche vient d'être approuvée (relance de `hubctl app
# install`, message « ou relancez avec HUBCTL_ADMIN_PASSWORD »). À
# l'installation proprement dite, c'est le JOB (livraison 3, tâche 1) : sa
# relance, son attente du certificat, son coffre.


def _pending(b, **kw):
    """App déjà installée (certificat auto-signé) et encore « en attente » au
    registre : la relance de `app install` l'approuve, puis resynchronise son
    certificat."""
    _present(b, cert=b.pki.self_signed, **kw)
    b.hub.apps["app-exemple"] = {"slug": "app-exemple", "approval_status": "pending",
                                 "is_active": False, "git_repo_url": None}


def test_certificat_api_relance_avant_le_frontend_via_targets_makefile(b, admin_pw):
    """Rattrapage : l'approbation d'abord, puis l'api est relancée (cert_sync
    au démarrage), sa santé est attendue, puis le frontend (nginx charge les
    certs) — jamais l'inverse."""
    _pending(b)
    assert b.install(_u("app-exemple")) == 0
    ev = b.events
    approve = ev.index("http:POST /api/apps/app-exemple/approve")
    relance = ev.index("make:app-exemple:restart-api")
    assert approve < relance
    assert relance < ev.index("health:app-exemple", relance) < ev.index("make:app-exemple:restart-frontend")
    assert b.health_calls == [("hub", 30), ("app-exemple", 120)]   # précheck du Hub, puis après la relance
    assert b.shell.compose == []
    assert "CA du Hub" in b.out()


def test_certificat_relance_via_docker_compose_si_pas_de_targets(b, admin_pw):
    _pending(b, makefile=MAKEFILE_NO_RESTART)
    assert b.install(_u("app-exemple")) == 0
    assert b.shell.compose == [("api", str(b.app_dir("app-exemple")), 120),
                               ("frontend", str(b.app_dir("app-exemple")), 120)]
    assert not any(t.startswith("restart") for _s, t, _b in b.shell.make)
    assert "CA du Hub" in b.out()


def test_certificat_relance_impossible_info_auto_signe(b, admin_pw):
    """Ni cible `restart-*` au Makefile, ni service `api` au compose (app d'un
    autre gabarit) : message d'information, certificat auto-signé en service."""
    _pending(b, makefile=MAKEFILE_MINIMAL, services=("backend", "web"))
    assert b.install(_u("app-exemple")) == 0
    assert not any("restart" in e for e in b.events)
    out = b.out()
    assert "auto-signé" in out and "CA du Hub" not in out


def test_certificat_reste_auto_signe_si_cert_sync_echoue(b, admin_pw):
    _pending(b)
    b.shell.installed["app-exemple"].cert_sync_ok = False
    assert b.install(_u("app-exemple")) == 0
    assert "make:app-exemple:restart-api" in b.events
    assert "auto-signé" in b.out() and "CA du Hub" not in b.out()


def test_api_ne_repond_plus_apres_relance_echec(b, admin_pw):
    """Rattrapage : l'api ne répond plus après la relance pour le certificat —
    l'app n'est pas déclarée en service (rc 1), l'opérateur doit agir."""
    _pending(b)
    controles = []

    def health(target):
        controles.append(target)
        return target != "app-exemple"          # le Hub est sain ; l'app ne l'est plus après sa relance

    b.health_result = health
    assert b.install(_u("app-exemple")) == 1
    assert controles == ["hub", "app-exemple"]
    assert b.coffre == [] and "l'api ne répond plus" in b.out()


def test_cert_signed_by_hub(b):
    f = actions._cert_signed_by_hub
    assert f(b.pki.hub_signed.encode(), b.pki.ca_pem) == "hub"
    assert f(b.pki.self_signed.encode(), b.pki.ca_pem) == "self"
    assert f(b.pki.other_ca.encode(), b.pki.ca_pem) == "other"
    assert f(b.pki.hub_signed.encode(), None) == "other", "sans la CA : signé, mais non vérifié"
    assert f(b"pas un certificat", b.pki.ca_pem) == ""
    assert f(b.pki.hub_signed.encode(), "pas une CA") == "other"


class _Horloge:
    """time simulé pour la boucle d'attente du certificat."""

    def __init__(self, monkeypatch, on_sleep=None):
        self.t = 0.0
        self._on_sleep = on_sleep
        horloge = self

        class FakeTime:
            @staticmethod
            def monotonic():
                return horloge.t

            @staticmethod
            def sleep(s):
                horloge.t += s
                if horloge._on_sleep:
                    horloge._on_sleep(horloge.t)

        monkeypatch.setattr(actions, "time", FakeTime)


def test_wait_hub_signed_cert_attend_la_reecriture(b, monkeypatch):
    """cert_sync tourne au démarrage de l'api : on attend que ssl/server.crt
    soit signé par la CA du Hub avant de relancer le frontend."""
    cert = b.app_dir("app-exemple") / "ssl" / "server.crt"
    _Shell._write_cert(cert.parent.parent, b.pki.self_signed)
    _Horloge(monkeypatch, on_sleep=lambda t: cert.write_text(b.pki.hub_signed) if t >= 4 else None)
    assert b.real_wait_cert(cert, b.pki.ca_pem, timeout=60) is True


def test_wait_hub_signed_cert_renonce_au_budget(b, monkeypatch):
    cert = b.app_dir("app-exemple") / "ssl" / "server.crt"
    _Shell._write_cert(cert.parent.parent, b.pki.self_signed)
    horloge = _Horloge(monkeypatch)
    assert b.real_wait_cert(cert, b.pki.ca_pem, timeout=60) is False
    assert 60 <= horloge.t < 70


def test_wait_hub_signed_cert_refuse_une_autre_ca(b, monkeypatch):
    cert = b.app_dir("app-exemple") / "ssl" / "server.crt"
    _Shell._write_cert(cert.parent.parent, b.pki.other_ca)
    horloge = _Horloge(monkeypatch)
    assert b.real_wait_cert(cert, b.pki.ca_pem, timeout=20) is False
    assert horloge.t >= 20


def test_wait_hub_signed_cert_sans_fichier(b, monkeypatch):
    _Horloge(monkeypatch)
    assert b.real_wait_cert(b.apps_dir / "ssl" / "server.crt", None, timeout=10) is False


# ══ Résumé, prérequis, dry-run, confirmation ═════════════════════════════════


def test_resume_final(b, admin_pw):
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    out = b.out()
    assert "app-exemple" in out
    front = b.hub.ports["app-exemple"]["frontend_port"]
    assert f"https://{HOST}:{front + 1}" in out                # le .env installé par le moteur
    assert "approuvée" in out and "CA du Hub" in out
    assert f"http://{HOST}:8000/api/pki/ca.crt" in out


def test_precheck_hub_arrete(b):
    b.health_result = lambda target: False
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 1
    assert b.health_calls == [("hub", 30)]
    assert b.shell.make == [] and not any(e.startswith("peek:") for e in b.events)
    assert b.spy.sent == [] and b.hub.calls == []
    assert "hubctl start" in b.out()


def test_precheck_docker_injoignable(b):
    b.docker_ok = False
    assert b.install(_u("app-exemple")) == 1
    assert "Docker" in b.out() and b.shell.make == []
    assert b.spy.sent == [] and b.hub.calls == []


def test_precheck_apps_non_inscriptible(b):
    b.apps_writable = False
    assert b.install(_u("app-exemple")) == 1
    assert "inscriptible" in b.out() and not any(e.startswith("peek:") for e in b.events)
    assert b.spy.sent == []


def test_apps_dir_absent_est_cree(b):
    b.apps_dir.rmdir()
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple")) == 0
    assert b.app_dir("app-exemple").is_dir()


@pytest.mark.skipif(os.geteuid() == 0, reason="root écrit partout : os.access toujours vrai")
def test_apps_dir_writable_vrai_fichier(b):
    assert b.real_writable() is True
    b.apps_dir.rmdir()
    assert b.real_writable() is True, "APPS/ absent : c'est le parent qui doit l'être"
    assert not b.apps_dir.exists(), "le contrôle ne crée rien"
    b.apps_dir.mkdir(mode=0o500)
    try:
        assert b.real_writable() is False
    finally:
        os.chmod(b.apps_dir, 0o700)


def _tty(monkeypatch, answers="o"):
    """Terminal interactif pour la confirmation DU MOTEUR (`input`, posée quand
    stdin est un TTY) ; retourne la liste des prompts posés."""
    prompts = []

    def answer(prompt=""):
        prompts.append(prompt)
        return answers
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", answer)
    return prompts


def test_dry_run_ne_clone_rien(b):
    b.health_result = lambda target: pytest.fail("dry-run : pas de précheck réel")
    b.shell.add("app-exemple")
    assert b.install(_u("app-exemple"), dry_run=True) == 0
    assert (b.shell.make == [] and b.shell.clones == [] and b.hub.calls == []
            and b.spy.sent == [] and not b.app_dir("app-exemple").exists())
    out = b.out()
    assert "(dry-run)" in out and "serait installée" in out and "seraient en service" in out
    assert "✓ installée" not in out and "app(s) en service" not in out, "un dry-run ne met rien en service"


def test_confirmation_par_defaut_annulation(b, admin_pw):
    """Refus explicite au plan de la CLI : code 2, aucune dépendance soumise,
    aucune fiche créée."""
    _dep(b, "dep-a")
    b.shell.add("app-exemple", depends=[("dep-a", "")])
    vues = []

    def confirm(message):
        vues.append(message)
        return False

    rc = b.install(_u("app-exemple"), yes=False, confirm=confirm)
    assert rc == 2
    assert len(vues) == 1 and "app-exemple" in vues[0] and "dep-a" in vues[0]
    # le registre a été lu pour dresser le plan ; rien de plus
    assert b.spy.sent == [] and "POST /api/apps/" not in b.hub.paths()
    assert not b.app_dir("app-exemple").exists() and not b.app_dir("dep-a").exists()
    assert "annulée" in b.out()


def test_confirmation_acceptee_installe(b, monkeypatch):
    """Plan de la CLI accepté : le job part ; son plan, à lui, a sa propre
    confirmation au moteur (une seule, pour l'app demandée)."""
    b.shell.add("app-exemple")
    prompts = _tty(monkeypatch)
    rc = b.install(_u("app-exemple"), yes=False, confirm=lambda message: True)
    assert rc == 0 and b.spy.subjects() == ["app-exemple"]
    assert len(prompts) == 1 and "Appliquer cette mise à jour" in prompts[0]


def test_confirmation_du_plan_moteur_refusee_annule_le_job(b, admin_pw, monkeypatch):
    """Le plan du job, lui, est refusé au moteur : le job est annulé (rien n'a
    été modifié), l'app n'est pas installée, ni certificat ni coffre."""
    b.shell.add("app-exemple")
    _tty(monkeypatch, answers="n")
    rc = b.install(_u("app-exemple"), yes=False, confirm=lambda message: True)
    assert rc == 1
    assert [job["state"] for job in b.spy.jobs.values()] == ["cancelled"]
    assert b.coffre == [] and b.shell.make == [] and not b.app_dir("app-exemple").exists()
    assert "annulé — rien n'a été modifié" in b.out()


def test_dependances_couvertes_par_la_confirmation_du_plan(b, admin_pw, monkeypatch):
    """« Une dépendance est couverte par le plan confirmé de l'app qui l'exige » :
    son job montre son plan sans redemander — une seule confirmation au moteur,
    celle du job de l'app demandée."""
    _dep(b, "dep-a")
    b.shell.add("app-exemple", depends=[("dep-a", "")])
    prompts = _tty(monkeypatch)
    vues = []

    def confirm(message):
        vues.append(message)
        return True

    rc = b.install(_u("app-exemple"), yes=False, confirm=confirm)
    assert rc == 0 and b.spy.subjects() == ["dep-a", "app-exemple"]
    assert len(vues) == 1 and "dep-a" in vues[0]
    assert len(prompts) == 1, "la dépendance ne redemande pas confirmation au moteur"


def test_yes_et_sans_tty_pas_de_confirmation(b):
    b.shell.add("app-exemple")
    confirm = mock.Mock(return_value=False)
    assert b.install(_u("app-exemple"), confirm=confirm) == 0
    confirm.assert_not_called()


# ══ Cibles, slugs, échecs ════════════════════════════════════════════════════


def test_url_et_slug_invalides_erreurs_claires(b):
    assert b.install(["pas-une-url"]) == 1
    assert "URL git invalide" in b.out()
    assert b.install(["git@github.com:exemple/Mon.App.git"]) == 1
    out = b.out()
    assert "Slug invalide" in out and "tirets" in out and "mon.app" in out
    assert b.install([]) == 1
    assert b.shell.make == [] and b.spy.sent == []


def test_clone_impossible_rc1(b, admin_pw):
    """Source illisible : rien n'est soumis, aucune fiche créée, rc 1."""
    b.shell.add("app-exemple", clone_fails=True)
    assert b.install(_u("app-exemple")) == 1
    out = b.out()
    assert "échec du clone" in out.lower() and b.shell.make == []
    assert b.spy.sent == [] and "POST /api/apps/" not in b.hub.paths()
    assert not b.app_dir("app-exemple").exists() and not any(b.peek.iterdir())


def test_app_absente_du_depot_git(b):
    assert b.install(_u("inconnue")) == 1
    assert "clone" in b.out().lower() and b.spy.sent == []


def test_structure_non_template_supprime_le_clone(b, admin_pw):
    """Gabarit non conforme : refusé sur l'aperçu de la source, AVANT toute
    fiche au Hub et tout job ; rien ne reste, ni dans le parc ni hors de lui."""
    b.shell.add("legacy", files=("README.md",))
    assert b.install(_u("legacy")) == 1
    assert "template" in b.out().lower()
    assert b.spy.sent == [] and b.hub.calls == []
    assert not b.app_dir("legacy").exists() and not any(b.peek.iterdir())


def test_install_source_sans_version_refusee_avant_le_hub(b, admin_pw):
    """Le moteur exige VERSION dans la source (avec le compose, le Makefile et
    .env.example) : un dépôt qui n'en a pas est refusé par la CLI sur l'aperçu,
    AVANT toute fiche au Hub et tout job — jamais une fiche approuvée orpheline
    pour une source que le moteur refuserait."""
    b.shell.add("sans-version", files=("docker-compose.yml", "Makefile", ".env.example"))
    assert b.install(_u("sans-version")) == 1
    out = b.out()
    assert "VERSION" in out and "template" in out.lower()
    assert b.spy.sent == [] and b.hub.calls == []
    assert not b.app_dir("sans-version").exists()


def test_install_targets_et_slug():
    assert actions._install_targets([_u("APP_EXEMPLE"), _u("Mon-App")]) == [
        (_u("APP_EXEMPLE"), "app-exemple"), (_u("Mon-App"), "mon-app")]
    with pytest.raises(ValueError, match="invalide"):
        actions._install_targets(["git@github.com:exemple/x.git", ""])
    with pytest.raises(ValueError, match="Slug invalide dérivé"):
        actions._install_targets(["git@github.com:exemple/A.git"])      # 1 caractère


def test_read_depends(b):
    d = b.app_dir("x")
    d.mkdir()
    assert actions._read_depends(d) == [], "pas de depends.yaml = app autonome"
    (d / "depends.yaml").write_text(
        "depends_on:\n  - slug: dep-a\n    note: « référentiel »\n  - slug: dep-b\n")
    assert actions._read_depends(d) == [("dep-a", "« référentiel »"), ("dep-b", "")]
    (d / "depends.yaml").write_text("- une liste\n")
    assert actions._read_depends(d) == []


def test_makefile_has_target_et_compose_services(b):
    d = b.app_dir("x")
    d.mkdir()
    (d / "Makefile").write_text(MAKEFILE_FULL)
    (d / "docker-compose.yml").write_text(_compose(services=("api", "frontend", "db")))
    assert actions._makefile_has_target(d, "restart-api") is True
    assert actions._makefile_has_target(d, "restart-api-x") is False
    assert actions._makefile_has_target(d, "sync-env") is True
    assert actions._compose_services(d) == {"api", "frontend", "db"}
    (d / "docker-compose.yml").write_text("services: [unclosed")
    assert actions._compose_services(d) == set()


# ══ _hub_api : vrai HTTP sur boucle locale (le reste de la suite le simule) ═══


class _Echo(BaseHTTPRequestHandler):
    """Mini serveur : jeton attendu, JSON et texte brut, redirection 307."""

    def _send(self, payload, status=200, ctype="application/json"):
        body = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/pki/ca.crt":
            self._send("-----BEGIN CERTIFICATE-----\nEXEMPLE\n-----END CERTIFICATE-----\n",
                       ctype="text/plain")
        elif self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._send({"detail": "jeton manquant"}, 401)
        else:
            self._send([{"slug": "app-exemple", "git_repo_url": _u("app-exemple")}])

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"null")
        if self.path == "/api/apps":                 # sans le slash final
            self.send_response(307)
            self.send_header("Location", "/api/apps/")
            self.end_headers()
        elif self.path == "/api/auth/login":         # donne le jeton : n'en exige pas
            if body.get("password") == GOOD_PW:
                self._send({"access_token": TOKEN, "expires_at": "2999-01-01T00:00:00+00:00"})
            else:
                self._send({"detail": "Identifiants incorrects"}, 401)
        elif self.headers.get("Authorization") != f"Bearer {TOKEN}":
            self._send({"detail": "jeton manquant"}, 401)
        elif self.path == "/api/apps/":
            self._send({"application": {**body, "approval_status": "approved"}}, 201)
        else:
            self._send({"detail": "Introuvable"}, 404)

    def log_message(self, *a):
        pass


@pytest.fixture
def reel(b, monkeypatch):
    """Restaure le vrai `_hub_api` contre un serveur HTTP local."""
    monkeypatch.setattr(actions, "_hub_api", b.real_hub_api)
    srv = HTTPServer(("127.0.0.1", 0), _Echo)
    b.set_hub_env(HUB_API_PORT=str(srv.server_address[1]))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    t.join(timeout=5)


def test_hub_api_get_avec_jeton(reel):
    status, apps = actions._hub_api("GET", "/api/apps/", token=TOKEN)
    assert status == 200 and apps[0]["slug"] == "app-exemple"


def test_hub_api_sans_jeton_401_et_corps(reel):
    assert actions._hub_api("GET", "/api/apps/") == (401, {"detail": "jeton manquant"})


def test_hub_api_corps_texte_brut(reel):
    status, pem = actions._hub_api("GET", "/api/pki/ca.crt")
    assert status == 200 and pem.startswith("-----BEGIN CERTIFICATE-----")


def test_hub_admin_login(reel):
    status, token, expires = actions._hub_admin_login("admin", GOOD_PW)
    assert status == 200 and token == TOKEN and expires > 2 ** 33
    assert actions._hub_admin_login("admin", "erreur")[:2] == (401, None)


def test_hub_api_hub_injoignable(b, reel):
    b.set_hub_env(HUB_API_PORT="1")           # rien n'écoute : connexion refusée
    assert actions._hub_api("GET", "/api/apps/", token=TOKEN) == (0, None)


def test_hub_api_post_apps_201(reel):
    status, data = actions._hub_api("POST", "/api/apps/", token=TOKEN,
                                    body={"slug": "app-exemple", "name": "App exemple"})
    assert status == 201 and data["application"]["approval_status"] == "approved"


def test_hub_api_post_chemin_exact_sans_slash_307(reel):
    """Le POST ne suit pas les redirections : le chemin doit être exact
    (`/api/apps/`, slash final) — sinon 307, jamais 201."""
    status, _ = actions._hub_api("POST", "/api/apps", token=TOKEN, body={})
    assert status == 307


# ── depends.yaml vide et bien formé : pas d'avertissement (verdict VM 26/11) ──
# Le gabarit livre `depends_on: []` : toute app issue du gabarit affichait
# « ⚠ depends.yaml … illisible ou sans dépendance déclarée ».

def _plan_output(tmp_path, depends_text):
    import io
    from hubctl_cli.actions import _InstallResult, _InstallRun, _install_plan
    from rich.console import Console

    (tmp_path / "depends.yaml").write_text(depends_text, encoding="utf-8")
    out = io.StringIO()
    run = _InstallRun(Console(file=out, width=120), no_deps=False, yes=True, dry_run=False)
    res = _InstallResult(slug="app-a", url="git@x:app-a.git")
    plan = _install_plan(run, res, tmp_path)
    return plan, out.getvalue()


def test_depends_yaml_empty_from_template_is_silent(tmp_path):
    plan, output = _plan_output(tmp_path, "depends_on: []\n")
    assert plan == []
    assert "depends.yaml" not in output, "depends_on: [] (gabarit) ne doit produire aucun avertissement"


def test_depends_yaml_without_depends_on_key_is_silent(tmp_path):
    plan, output = _plan_output(tmp_path, "# dépendances inter-apps\n")
    assert plan == []
    assert "depends.yaml" not in output


def test_depends_yaml_unreadable_warns(tmp_path):
    plan, output = _plan_output(tmp_path, "depends_on: [42, {pas: une dependance\n  {{{\n")
    assert plan == []
    assert "depends.yaml" in output and "illisible" in output


# ── Coffre pas encore créé (installation fraîche) : information, pas avertissement ──
# Verdict VM du 26/11/2026 : le premier `app install` d'un déploiement neuf
# affichait « ⚠ Coffre verrouillé — secrets non sauvegardés. Sync manuelle via le
# menu Coffre. » — il n'y a simplement pas encore de coffre (créé à la première
# ouverture interactive du menu Coffre).

def _coffre_output(monkeypatch, tmp_path, *, coffre_existe):
    import io
    from types import SimpleNamespace
    from hubctl_cli import actions, hub_state
    from rich.console import Console

    coffre = tmp_path / "vault" / "parc.vault.enc"
    coffre.parent.mkdir(parents=True, exist_ok=True)
    if coffre_existe:
        coffre.write_bytes(b"coffre")
    monkeypatch.setattr(hub_state, "vault_path", lambda *a, **k: coffre)
    monkeypatch.setattr(actions, "_get_vault", lambda: SimpleNamespace(is_locked=True))
    out = io.StringIO()
    actions._sync_app_coffre(Console(file=out, width=120), "app-a")
    return out.getvalue()


def test_sync_coffre_without_any_vault_is_an_information(monkeypatch, tmp_path):
    text = _coffre_output(monkeypatch, tmp_path, coffre_existe=False)
    assert "⚠" not in text, "sans coffre, pas d'avertissement"
    assert "Pas de coffre" in text and "app-a" in text and "Coffre" in text


def test_sync_coffre_locked_existing_vault_keeps_its_warning(monkeypatch, tmp_path):
    """Un coffre EXISTANT mais verrouillé : le rappel reste (il y a quelque chose à sync)."""
    text = _coffre_output(monkeypatch, tmp_path, coffre_existe=True)
    assert "⚠ Coffre verrouillé" in text

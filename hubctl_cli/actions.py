# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

from __future__ import annotations
import contextlib
import datetime
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from hubctl_cli import hub_state, utils, env_manager
from hubctl_cli import dependencies, ws_groups
from hubctl_cli import repair_engine
from hubctl_cli import app_secrets
from hubctl_cli import engine_env
from hubctl_cli import engine_git
from hubctl_cli import engine_identity as ident
from hubctl_cli import engine_proc
from hubctl_cli import install_finalize
from hubctl_cli.docker_pools import docker0_gateway, network_prune
from hubctl_cli import park_checks
from hubctl_cli.engine_client import (
    EngineClient,
    action_update_hub_via_engine,
    action_update_source,
    submit_and_follow,
)
from hubctl_cli import engine_client

import string as _string_module

def _detect_host_ip() -> str:
    """Détecte l'IP hôte qui sera utilisée dans le .env (HUB_HOST)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(2)
        s.connect(("1.1.1.1", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def _lan_cidr_from_ip(ip: str) -> str | None:
    """Déduit le CIDR /24 du subnet LAN de l'IP hôte détectée.

    Retourne None si l'IP est loopback/IPv6/invalide (aucun LAN exploitable
    → l'appelant conserve la whitelist legacy).
    """
    import ipaddress as _ipaddress
    try:
        addr = _ipaddress.ip_address(ip)
    except ValueError:
        return None
    if addr.is_loopback or addr.version != 4:
        return None
    return str(_ipaddress.ip_network(f"{ip}/24", strict=False))


def _generate_dotenv(console, *, force: bool = False, dry_run: bool = False) -> dict | None:
    """Génère HUB_base/.env avec des secrets aléatoires.

    Retourne un dict avec admin_username, admin_password, host_ip,
    ou None si le .env existe déjà et que l'utilisateur refuse de l'écraser.

    NB : `action_bootstrap` ne l'appelle jamais avec un .env existant sans
    `--force` — c'est le chemin « reprise » (cf. `_existing_dotenv_credentials`)
    — la garde ci-dessous ne reste qu'un filet pour un appel direct.
    """
    import secrets as _secrets
    env_path = hub_state.HUB_DIR / ".env"

    # ── Vérifier si .env existe déjà ──
    if env_path.exists() and not force:
        import sys as _sys
        if not (_sys.stdin.isatty() and _sys.stdout.isatty()):
            console.print(
                "[red]✗ .env existe déjà et mode non interactif — "
                "utilisez --force pour écraser.[/red]"
            )
            return None
        # Prompt interactif
        console.print("[yellow]⚠ .env existe déjà.[/yellow]")
        try:
            answer = input("   Écraser le .env existant ? (o/N) : ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            console.print("[dim]Abandon.[/dim]")
            return None
        if answer not in ("o", "oui", "y", "yes"):
            console.print("[dim].env conservé.[/dim]")
            return None

    if dry_run:
        pwd = "DRY_RUN_PWD_" + _secrets.token_hex(8)
    else:
        alphabet = _string_module.ascii_letters + _string_module.digits
        pwd = "".join(_secrets.choice(alphabet) for _ in range(16))

    import socket as _socket
    host_ip = _detect_host_ip()
    # Port API du template : une seule source pour HUB_API_PORT et OIDC_ISSUER
    hub_api_port = "8000"

    # APP_WHITELIST_NETWORKS : inclure le subnet LAN réel de l'hôte (le /24
    # de l'IP détectée) pour que allocate-ports / l'auto-enregistrement des
    # apps fonctionnent dès l'installation, quel que soit le réseau du
    # serveur. Fallback legacy si aucun réseau exploitable (IP loopback).
    _lan_cidr = _lan_cidr_from_ip(host_ip)
    app_whitelist = f"10.42.0.0/16,{_lan_cidr}" if _lan_cidr else "10.42.0.0/16,192.168.1.0/24"
    # Générer la Fernet key pour le chiffrement des secrets
    from cryptography.fernet import Fernet as _Fernet
    fernet_key = _Fernet.generate_key().decode() if not dry_run else "DRY_RUN_FERNET_KEY"

    # HOST_UID : uid de l'utilisateur qui exécute hubctl (pour les volumes montés)
    host_uid = str(os.getuid()) if not dry_run else "1000"

    # HOST_DOCKER_GID : gid du groupe docker sur l'hôte (pour le mount du socket
    # docker sur hub-api). Détecté via getent ; fallback 128 (Linux Mint default)
    # si le groupe docker n'existe pas encore (sera créé par install.sh plus tard).
    if not dry_run:
        try:
            _getent = subprocess.run(
                ["getent", "group", "docker"],
                capture_output=True, text=True, check=True,
            )
            host_docker_gid = _getent.stdout.split(":")[2]
        except (subprocess.CalledProcessError, IndexError, FileNotFoundError):
            host_docker_gid = "128"
    else:
        host_docker_gid = "128"

    # SA interne : secret pour le Service Account hub-internal (M2M HUB→lui-même)
    sa_secret = _secrets.token_urlsafe(32) if not dry_run else "DRY_RUN_SA_SECRET"

    lines = f"""# Hub POULIDOR — généré automatiquement par hubctl init
# {__import__('datetime').datetime.now().isoformat()}

# PostgreSQL
POSTGRES_USER=hubadmin
POSTGRES_PASSWORD={pwd}
POSTGRES_DB=hub_auth

# Hub API
DATABASE_URL=postgresql+asyncpg://hubadmin:{pwd}@db:5432/hub_auth
JWT_ALGORITHM=RS256
APP_ENV=production
# 8h (LAN) — revenir à 30 si exposition externe
ACCESS_TOKEN_EXPIRE_MINUTES=480

# Admin par défaut
ADMIN_USERNAME=admin
ADMIN_PASSWORD={pwd}
ADMIN_EMAIL=admin@local.lan

# Ports
HUB_API_PORT={hub_api_port}
HUB_HOST={host_ip}
HUB_FRONTEND_PORT=80
HUB_HTTPS_PORT=443

# Clés JWT
AUTO_GENERATE_KEYS=true

# Chiffrement secrets
SECRETS_ENCRYPTION_KEY={fernet_key}
ALLOW_PLAINTEXT_SECRETS=false
SKIP_PASSWORD_CHECK=false

# Docker
DOCKER_SYNC_INTERVAL=300
DOCKER_SCAN_ENABLED=false
HOST_UID={host_uid}
HOST_DOCKER_GID={host_docker_gid}

# Audit
AUDIT_SSE_COOLDOWN=5.0
AUDIT_RETENTION_DAYS=90
ERROR_RETENTION_DAYS=30
LOG_PURGE_INTERVAL_HOURS=24

# CORS
ALLOWED_ORIGINS=https://hub.local,https://{host_ip}
ALLOWED_ORIGIN_REGEX=

# Whitelist réseaux
APP_WHITELIST_NETWORKS={app_whitelist}

# PKI / HTTPS
HUB_HTTPS_ENABLED=true
PKI_CA_COMMON_NAME=Hub Local CA
PKI_CA_ORGANIZATION=Hub Internal
PKI_CA_VALIDITY_YEARS=10
PKI_CERT_DOMAINS=localhost,hub.local,hub-frontend
PKI_CERT_IPS=
PKI_CERT_VALIDITY_DAYS=365
PKI_KEY_SIZE=4096

# Ports apps
APP_PORT_API_START=9000
APP_PORT_API_END=9499
APP_PORT_FRONTEND_START=4200
APP_PORT_FRONTEND_END=4699
PORT_SCAN_DOCKER_ENABLED=true

# Divers
FORCE_REPLACE_APP=false
LEGACY_COMPAT_ENABLED=false

# OIDC Provider (bridge OIDC pour apps externes)
OIDC_ENABLED=true
OIDC_ISSUER=http://{host_ip}:{hub_api_port}
OIDC_EMAIL_TEMPLATE={{username}}@hub.internal
OIDC_CODE_TTL_SECONDS=30
OIDC_ID_TOKEN_TTL_MINUTES=10
OIDC_ACCESS_TOKEN_TTL_MINUTES=15
OIDC_REFRESH_TOKEN_DAYS=30
OIDC_BACKCHANNEL_LOGOUT_ENABLED=true
OIDC_SLO_ENABLED=false
OIDC_SLO_IFRAME_TIMEOUT_MS=1500

# Service Account interne du HUB (M2M)
HUB_INTERNAL_SA_CLIENT_ID=hub-internal
HUB_INTERNAL_SA_CLIENT_SECRET={sa_secret}
"""

    if not dry_run:
        env_path.parent.mkdir(parents=True, exist_ok=True)
        env_path.write_text(lines)
        env_path.chmod(0o600)

    return {
        "admin_username": "admin",
        "admin_password": pwd,
        "host_ip": host_ip,
    }


def _cleanup_existing_hub_containers(console=None, *, dry_run: bool = False) -> None:
    """Arrête et supprime les conteneurs Hub existants avant un démarrage propre.

    D'abord ``docker compose down`` (gracieux, préserve les volumes), puis
    ``docker rm -f`` pour les orphelins issus d'un autre projet compose qui
    partagent les mêmes noms (hub-db, hub-api, hub-frontend).
    """
    con = console or _console
    ensure_hub_env(con, dry_run=dry_run)
    if dry_run:
        con.print("[dim](dry-run) docker compose down + cleanup orphelins[/dim]")
        return

    compose_file = hub_state.HUB_DIR / "docker-compose.yml"

    # 1. docker compose down (gracieux, préserve les volumes)
    con.print("[dim]Nettoyage des conteneurs existants...[/dim]")
    try:
        subprocess.run(
            ["docker", "compose", "-f", str(compose_file), "down"],
            capture_output=True, text=True, timeout=30,
            cwd=str(hub_state.HUB_DIR),
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass  # Non bloquant — on essaie le rm -f ci-dessous

    # 2. Force-remove des conteneurs orphelins par nom
    for name in ("hub-db", "hub-api", "hub-frontend"):
        try:
            r = subprocess.run(
                ["docker", "inspect", name],
                capture_output=True, text=True, timeout=5,
            )
            if r.returncode == 0:
                con.print(f"[dim]Suppression du conteneur orphelin : {name}[/dim]")
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=10)
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass


def _read_hub_env_value(key: str, default: str = "") -> str:
    """Lit une valeur depuis HUB_base/.env (parsing simple KEY=VALUE)."""
    env_path = hub_state.HUB_DIR / ".env"
    try:
        for line in env_path.read_text().splitlines():
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return default


_PG_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _build_alter_user_sql(pg_user: str, pg_password: str) -> str:
    """Construit l'instruction `ALTER USER ... PASSWORD '...'` de façon sûre.

    Le mot de passe vient du `.env` (éditable à la main) : il peut contenir une
    apostrophe, ce qui ouvrait une injection SQL (l'ancienne interpolation
    `f"...'{pg_password}'"` cassait le bootstrap silencieusement, voire exécutait
    du SQL involontaire). On valide l'identifiant `pg_user` et on double les
    quotes du password (échappement SQL standard pour les string literals).
    """
    if not _PG_IDENT_RE.match(pg_user or ""):
        raise ValueError(f"POSTGRES_USER invalide (identifiant attendu): {pg_user!r}")
    escaped = (pg_password or "").replace("'", "''")
    return f"ALTER USER {pg_user} WITH PASSWORD '{escaped}';"


def _sync_db_password_if_needed(console=None, *, dry_run: bool = False) -> None:
    """Synchronise le mot de passe PostgreSQL du volume avec le .env actuel.

    PostgreSQL n'honore ``POSTGRES_PASSWORD`` que lors de la première
    initialisation du volume. Si le .env a été régénéré (``--force``) avec un
    nouveau mot de passe alors que le volume existe déjà, le hub-api obtiendra
    une ``InvalidPasswordError``. Cette fonction détecte ce cas et resync le
    mot de passe via ``ALTER USER`` (non-destructif — préserve les données).

    Skip si le volume n'existe pas (fresh install) ou si le conteneur DB
    est introuvable.
    """
    con = console or _console
    ensure_hub_env(con, dry_run=dry_run)
    if dry_run:
        con.print("[dim](dry-run) Sync mot de passe DB si volume existant[/dim]")
        return

    compose_file = hub_state.HUB_DIR / "docker-compose.yml"

    # 1. Vérifier si le volume PostgreSQL existe déjà
    vol_check = subprocess.run(
        ["docker", "volume", "ls", "--format", "{{.Name}}"],
        capture_output=True, text=True, timeout=10,
    )
    existing_volumes = vol_check.stdout.strip().splitlines() if vol_check.stdout.strip() else []
    pg_volume_name = "hub_base_postgres_data"
    if pg_volume_name not in existing_volumes:
        return  # Volume inexistant → fresh install, rien à sync

    # 2. Démarrer le DB seul (si pas déjà running)
    con.print("[dim]Volume DB existant détecté — sync du mot de passe...[/dim]")
    try:
        subprocess.run(
            ["docker", "compose", "-f", str(compose_file), "up", "-d", "db"],
            capture_output=True, text=True, timeout=60,
            cwd=str(hub_state.HUB_DIR),
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        con.print("[yellow]⚠ Impossible de démarrer le DB pour la sync. Le volume pourrait avoir un mot de passe périmé.[/yellow]")
        return

    # 3. Attendre que le DB soit sain (max 60s)
    for _ in range(30):
        health = subprocess.run(
            ["docker", "inspect", "--format", "{{.State.Health.Status}}", "hub-db"],
            capture_output=True, text=True, timeout=5,
        )
        if "healthy" in health.stdout:
            break
        time.sleep(2)
    else:
        con.print("[yellow]⚠ DB non sain après 60s — sync du mot de passe annulée.[/yellow]")
        return

    # 4. Lire le mot de passe + user du .env et sync via ALTER USER
    pg_password = _read_hub_env_value("POSTGRES_PASSWORD")
    pg_user = _read_hub_env_value("POSTGRES_USER", "hubadmin")
    pg_db = _read_hub_env_value("POSTGRES_DB", "hub_auth")
    if not pg_password:
        con.print("[yellow]⚠ POSTGRES_PASSWORD introuvable dans le .env — sync annulée.[/yellow]")
        return

    # Connexion en tant que superuser POSTGRES_USER via trust auth locale.
    # Dans l'image Docker postgres, POSTGRES_USER crée le superuser (pas 'postgres').
    # Les connexions socket locales utilisent 'trust' (pas de mot de passe requis).
    # Le mot de passe contient des caractères spéciaux → on passe via stdin psql,
    # ET on échappe les quotes pour éviter toute injection SQL (cf. _build_alter_user_sql).
    try:
        alter_sql = _build_alter_user_sql(pg_user, pg_password)
    except ValueError as e:
        con.print(f"[yellow]⚠ {e} — sync du mot de passe annulée.[/yellow]")
        return
    result = subprocess.run(
        ["docker", "exec", "-i", "hub-db", "psql", "-U", pg_user, "-d", pg_db],
        input=alter_sql, capture_output=True, text=True, timeout=15,
    )
    if result.returncode == 0:
        con.print("[green]✓ Mot de passe PostgreSQL synchronisé avec le .env[/green]")
    else:
        con.print(f"[yellow]⚠ Sync mot de passe DB échoué : {result.stderr.strip()[:200]}[/yellow]")
        con.print("[yellow]  Si le hub-api échoue avec InvalidPasswordError, supprimez le volume :[/yellow]")
        con.print(f"[yellow]  docker volume rm {pg_volume_name}[/yellow]")


def _install_shell_marker(console) -> None:
    """Installe un marker shell portable pour le sourcing de .secrets.

    Rend le sourcing indépendant du chemin absolu du parc (qui peut varier
    d'une machine à l'autre). Stratégie :

    1. Écrit ``~/.config/poulidor/parc.sh`` contenant ``source <PARC_ROOT>/.secrets``
       (chemin absolu découvert via ``hub_state.PARC_ROOT``, robuste aux symlinks).
    2. Ajoute idempotemment une ligne à ``~/.bashrc`` qui source ce marker s'il existe.

    Le fichier ``~/.config/poulidor/parc.sh`` est réécrit à chaque ``hubctl init``
    (gère le cas où le parc a déménagé). La ligne dans ``~/.bashrc`` n'est ajoutée
    qu'une seule fois (idempotente sur la chaîne ``poulidor/parc.sh``).
    """
    con = console or _console
    import os as _os
    from pathlib import Path as _Path

    parc_root = str(hub_state.PARC_ROOT.resolve())
    config_dir = _Path(_os.path.expanduser("~/.config/poulidor"))
    try:
        config_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        con.print(f"[yellow]⚠ Impossible de créer {config_dir} : {e}[/yellow]")
        return

    marker = config_dir / "parc.sh"
    marker_content = (
        "# Auto-généré par hubctl init — ne pas éditer manuellement\n"
        f"# Source les secrets API IA + credentials MCP hub pour le parc POULIDOR\n"
        f'# situé à : {parc_root}\n'
        f'[ -f "{parc_root}/.secrets" ] && set -a && . "{parc_root}/.secrets" && set +a\n'
    )
    try:
        marker.write_text(marker_content)
        marker.chmod(0o600)
    except OSError as e:
        con.print(f"[yellow]⚠ Impossible d'écrire {marker} : {e}[/yellow]")
        return

    # Idempotemment ajouter la ligne à ~/.bashrc
    bashrc = _Path(_os.path.expanduser("~/.bashrc"))
    try:
        bashrc.touch(exist_ok=True)
        bashrc_content = bashrc.read_text()
    except OSError as e:
        con.print(f"[yellow]⚠ Impossible de lire {bashrc} : {e}[/yellow]")
        return

    if "poulidor/parc.sh" in bashrc_content:
        con.print("[green]✓ ~/.bashrc source déjà ~/.config/poulidor/parc.sh[/green]")
        return

    marker_line = (
        "\n# POULIDOR — sourcing portable (auto-installé par hubctl init)\n"
        "[ -f ~/.config/poulidor/parc.sh ] && source ~/.config/poulidor/parc.sh\n"
    )
    try:
        with bashrc.open("a") as f:
            if bashrc_content and not bashrc_content.endswith("\n"):
                f.write("\n")
            f.write(marker_line)
        con.print("[green]✓ Ligne de sourcing ajoutée à ~/.bashrc (ré-ouvre ton shell ou : source ~/.bashrc)[/green]")
    except OSError as e:
        con.print(f"[yellow]⚠ Impossible d'écrire dans {bashrc} : {e}[/yellow]")


_ATELIER_UNIT = Path("/etc/systemd/system/hubctl-atelier.service")
_UPDATE_UNIT = Path("/etc/systemd/system/hubctl-update.service")
_REPAIR_UNIT = Path("/etc/systemd/system/hubctl-repair.service")
_REPAIR_TIMER = Path("/etc/systemd/system/hubctl-repair.timer")
# Gabarits (placeholders @REAL_USER@/@PARC_ROOT@) et fichiers RENDUS
# persistants (substitution faite à l'installation, cf. _render_unit) — le
# rendu vit dans le dépôt (gitigné) pour que les commandes de repli manuel
# référencent un chemin qui existe toujours.
_PACKAGING_DIR = Path(__file__).resolve().parent.parent / "packaging"
_ATELIER_UNIT_GABARIT = _PACKAGING_DIR / "hubctl-atelier.service"
_ATELIER_UNIT_RENDERED = _PACKAGING_DIR / ".rendered" / "hubctl-atelier.service"
_UPDATE_UNIT_GABARIT = _PACKAGING_DIR / "hubctl-update.service"
_UPDATE_UNIT_RENDERED = _PACKAGING_DIR / ".rendered" / "hubctl-update.service"
_REPAIR_UNIT_GABARIT = _PACKAGING_DIR / "hubctl-repair.service"
_REPAIR_UNIT_RENDERED = _PACKAGING_DIR / ".rendered" / "hubctl-repair.service"
_REPAIR_TIMER_GABARIT = _PACKAGING_DIR / "hubctl-repair.timer"
_REPAIR_TIMER_RENDERED = _PACKAGING_DIR / ".rendered" / "hubctl-repair.timer"


def _atelier_user() -> str:
    """Utilisateur sous lequel le service tournera (= celui du token hôte)."""
    import getpass
    return getpass.getuser()


def _repair_oncalendar() -> str:
    """Horaire du cycle nocturne : surcharge .env parc REPAIR_TIMER_ONELINER,
    défaut 04:30 (spec auto-réparation, décision 4)."""
    return _read_hub_env_value("REPAIR_TIMER_ONELINER", "*-*-* 04:30:00") or "*-*-* 04:30:00"


def _render_unit(con, gabarit: Path, rendered: Path) -> Path | None:
    """Rend une unit (atelier, update, repair) : substitue @REAL_USER@/
    @PARC_ROOT@/@DOCKER_GATEWAY@/@REPAIR_ONCALENDAR@ dans le gabarit.

    Le gabarit ne porte aucun utilisateur, chemin ni IP en dur (hôtes
    variés) ; la substitution se fait à l'installation et écrit un fichier
    rendu persistant (packaging/.rendered/, gitigné). Le bind des serveurs
    hôte (ports 8777/8778) est la passerelle docker0 réelle
    (`docker_pools.docker0_gateway`) — PAS 172.17.0.1 codé en dur : les
    pools personnalisés (F14) peuvent déplacer docker0, et un bind sur une
    IP absente rend le service injoignable depuis les conteneurs. Retourne
    le chemin rendu, None si KO (l'appelant replie sur le gabarit brut —
    jamais fatal).
    """
    try:
        text = gabarit.read_text(encoding="utf-8")
        text = (text.replace("@REAL_USER@", _atelier_user())
                    .replace("@PARC_ROOT@", str(hub_state.PARC_ROOT.resolve()))
                    .replace("@DOCKER_GATEWAY@", docker0_gateway(con))
                    .replace("@REPAIR_ONCALENDAR@", _repair_oncalendar()))
        rendered.parent.mkdir(parents=True, exist_ok=True)
        rendered.write_text(text, encoding="utf-8")
        return rendered
    except Exception as e:
        con.print(f"[yellow]⚠ Rendu de l'unit impossible ({e}) — gabarit "
                  f"brut en repli (placeholders non substitués)[/yellow]")
        return None


def _system_step_fallback(con, label: str, cmds: list[list[str]]) -> None:
    """Pas de TTY (ou échec sudo) : rappel des commandes — sauf dans le flux de l'installeur.

    ``install.sh`` lance ``hubctl init`` sans TTY puis installe lui-même, en
    root, les deux unités (phase 3c) ; il signale sa présence par
    ``HUBCTL_INSTALLER=1``. Sans cela, l'init réclamait une action manuelle
    pour une étape faite juste après (constat VM 26/11/2026).
    """
    if os.environ.get("HUBCTL_INSTALLER") == "1":
        con.print(f"[dim]Service {label} : installé par l'installeur (install.sh) juste après.[/dim]")
        return
    con.print(f"[yellow]⚠ Service {label} : commandes à lancer à la main :[/yellow]")
    for cmd in cmds:
        con.print(f"[yellow]  {' '.join(cmd)}[/yellow]")


def _ensure_unit(con, nom: str, *, gabarit: Path, rendu: Path, unite: Path,
                 dry_run: bool = False) -> None:
    """Rend l'unit systemd du service hôte ``nom`` et la (re)pose.

    Une montée de version de hubctl peut changer le gabarit : l'unit déjà
    posée est RE-POSÉE dès que le rendu diffère de l'unit installée (verdict
    utilisateur du 27/11/2026 — l'unit périmée survivait à ``update hub`` et
    au relancement d'``install.sh``).

    - unit absente            → posée, puis ``enable --now`` ;
    - identique et active     → rien ;
    - identique mais inactive → ``enable --now`` ;
    - différente et active    → posée + ``daemon-reload`` + ``restart`` ;
    - différente et inactive  → posée + ``daemon-reload`` + ``enable --now``.

    Jamais fatal : sans TTY (ou échec sudo), le rappel des commandes reste
    affiché — l'init ne doit pas casser à cause de cette étape.
    """
    import sys as _sys
    source: Path = gabarit
    if not dry_run:
        source = _render_unit(con, gabarit, rendu) or gabarit
        print(f'DEBUG ensure_unit: source={source} existe={source.exists()}')
        # Le repli (gabarit brut) contient des placeholders : ne JAMAIS poser
        # une unit cassée — rappel manuel à la place (jamais fatal).
        import re as _re
        try:
            contenu_source = source.read_text(encoding="utf-8")
        except OSError:
            contenu_source = ""
        if _re.search(r"@\w+@", contenu_source):
            con.print(f"[yellow]⚠ Rendu de l'unit {nom} incomplet (placeholders non "
                      "substitués) — commandes à lancer à la main :[/yellow]")
            cmds = [["sudo", "cp", str(source), str(unite)],
                    ["sudo", "systemctl", "daemon-reload"],
                    ["sudo", "systemctl", "enable", "--now", f"hubctl-{nom}"]]
            _system_step_fallback(con, nom, cmds)
            return
    if unite.exists():
        try:
            st = subprocess.run(["systemctl", "is-active", f"hubctl-{nom}"],
                                capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            st = None
        actif = st is not None and st.returncode == 0 and st.stdout.strip() == "active"
        identique = False
        try:
            identique = source.read_text(encoding="utf-8") == unite.read_text(encoding="utf-8")
        except OSError:
            pass
        if actif and identique:
            con.print(f"[green]✓ Service {nom} déjà à jour et actif[/green]")
            return
        cmds = [["sudo", "cp", str(source), str(unite)],
                ["sudo", "systemctl", "daemon-reload"]]
        if actif:
            cmds.append(["sudo", "systemctl", "restart", f"hubctl-{nom}"])
            verbe = "mis à jour et redémarré"
        else:
            cmds.append(["sudo", "systemctl", "enable", "--now", f"hubctl-{nom}"])
            verbe = "posé et activé"
    else:
        cmds = [["sudo", "cp", str(source), str(unite)],
                ["sudo", "systemctl", "daemon-reload"],
                ["sudo", "systemctl", "enable", "--now", f"hubctl-{nom}"]]
        verbe = "installé et activé"

    # ── Exécution (TTY requis pour le prompt sudo) ou rappel manuel ──
    try:
        if dry_run or _sys.stdin.isatty():
            failed = False
            for cmd in cmds:
                if utils.run_shell(cmd, dry_run=dry_run, console=con) != 0:
                    failed = True
                    break
            if not failed:
                if dry_run:
                    con.print(f"[dim](dry-run) service {nom} {verbe}[/dim]")
                else:
                    con.print(f"[green]✓ Service {nom} {verbe}[/green]")
                return
    except Exception as e:
        con.print(f"[yellow]⚠ Service {nom} (étape système) : {e}[/yellow]")

    _system_step_fallback(con, nom, cmds)


def _ensure_atelier_service(console, dry_run: bool = False) -> None:
    """Étape `hubctl init` : service hôte hubctl-atelier (« ensure » idempotent).

    1. Token hôte ~/.config/hubctl/atelier_token — généré (secrets.token_hex,
       chmod 600) s'il est absent ou vide, JAMAIS écrasé sinon ;
    2. Copié vers HUB_base/secrets/atelier_token (créé seulement s'il manque) ;
    3. Unit systemd packaging/hubctl-atelier.service RENDUE (substitution
       @REAL_USER@/@PARC_ROOT@ → packaging/.rendered/) puis installée (sudo)
       si absente, service activé (`enable --now`) si inactif, rien si actif.

    N'échoue JAMAIS : sans TTY (prompt sudo impossible) ou en cas d'échec
    sudo, les commandes sont rappelées à la main — l'init ne doit pas casser
    à cause de cette étape.
    """
    con = console or _console
    import secrets as _secrets
    import sys as _sys
    # Import tardif : atelier_serve importe actions (routes du serveur) →
    # circularité si importé au niveau module.
    from hubctl_cli import atelier_serve

    # ── 1. Token hôte (chemin défini par atelier_serve.DEFAULT_TOKEN_FILE) ──
    token_file = atelier_serve.DEFAULT_TOKEN_FILE
    token: str | None = None
    try:
        if token_file.exists() and token_file.stat().st_size > 0:
            token = token_file.read_text(encoding="utf-8")
            con.print(f"[green]✓ Token atelier déjà présent : {token_file}[/green]")
        elif not dry_run:
            token = _secrets.token_hex(32)
            try:
                if token_file.exists() and token_file.stat().st_size == 0:
                    token_file.unlink()  # vide = inutilisable → recréation
                token_file.parent.mkdir(parents=True, exist_ok=True)
                # os.open O_EXCL + 0o600 : créé d'emblée owner-only, pas de
                # fenêtre umask (write_text+chmod laisserait un 644 lue).
                fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(token)
            except FileExistsError:
                # Course (autre process vient de créer le token) : on ne
                # touche JAMAIS à l'existant, on adopte le sien.
                token = token_file.read_text(encoding="utf-8")
            con.print(f"[green]✓ Token atelier généré : {token_file}[/green]")
        else:
            con.print(f"[dim](dry-run) génération du token {token_file}[/dim]")
    except OSError as e:
        token = None  # écriture KO : ne PAS copier un token absent de l'hôte
        con.print(f"[yellow]⚠ Token atelier ({token_file}) : {e}[/yellow]")

    # ── 2. Token Hub (HUB_base/secrets/atelier_token) : copie si absent ──
    hub_token = hub_state.HUB_DIR / "secrets" / "atelier_token"
    try:
        if dry_run:
            con.print(f"[dim](dry-run) copie du token vers {hub_token} (si absent)[/dim]")
        elif token is None:
            pass  # token hôte absent/illisible : rien à copier
        elif hub_token.exists():
            con.print(f"[green]✓ Token Hub déjà présent : {hub_token}[/green]")
        else:
            hub_token.parent.mkdir(parents=True, exist_ok=True)
            hub_token.write_text(token, encoding="utf-8")
            hub_token.chmod(0o600)
            con.print(f"[green]✓ Token copié vers {hub_token}[/green]")
    except OSError as e:
        con.print(f"[yellow]⚠ Token Hub ({hub_token}) : {e}[/yellow]")

    # ── 2b. Dossier du coffre : il doit exister AVANT le service ──
    # L'unit est en ProtectSystem=strict avec ReadWritePaths sur ce dossier
    # (runtime, hors git, créé au premier lancement interactif de ./hubctl) :
    # absent, systemd refusait le montage (226/NAMESPACE) et le service bouclait
    # sur tout déploiement neuf (constat VM 26/11/2026).
    coffre: Path | None = None
    try:
        coffre = hub_state.vault_dir()
        coffre.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as e:
        con.print(f"[yellow]⚠ Coffre ({coffre}) : {e}[/yellow]")

    _ensure_unit(con, "atelier",
                 gabarit=_ATELIER_UNIT_GABARIT,
                 rendu=_ATELIER_UNIT_RENDERED,
                 unite=_ATELIER_UNIT,
                 dry_run=dry_run)


def _ensure_update_service(console, dry_run: bool = False) -> None:
    """Étape `hubctl init` : service hôte hubctl-update (« ensure » idempotent).

    Agent de mise a jour « Centre de mises à jour » (spec §4.1) : PAS de
    token dédié — il réutilise ~/.config/hubctl/atelier_token (déjà assuré
    par _ensure_atelier_service ci-dessus). Il ne reste donc que l'unit
    systemd packaging/hubctl-update.service RENDUE (substitution
    @REAL_USER@/@PARC_ROOT@ → packaging/.rendered/) puis installée (sudo)
    si absente, service activé (`enable --now`) si inactif, rien si actif.

    N'échoue JAMAIS : même contrat que l'atelier (sans TTY ou en cas d'échec
    sudo, les commandes sont rappelées à la main — l'init ne doit pas casser
    à cause de cette étape).
    """
    _ensure_unit(console, "update",
                 gabarit=_UPDATE_UNIT_GABARIT,
                 rendu=_UPDATE_UNIT_RENDERED,
                 unite=_UPDATE_UNIT,
                 dry_run=dry_run)


def _ensure_repair_service(console, dry_run: bool = False) -> None:
    """Auto-réparation du parc : unit one-shot hubctl-repair.service.

    Déclenchée par hubctl-repair.timer (et par l'agent update via
    « POST /repair/run »). Même contrat « jamais fatal » que l'atelier et
    l'update : sans TTY ou en cas d'échec sudo, les commandes sont rappelées
    à la main.
    """
    _ensure_unit(console, "repair",
                 gabarit=_REPAIR_UNIT_GABARIT,
                 rendu=_REPAIR_UNIT_RENDERED,
                 unite=_REPAIR_UNIT,
                 dry_run=dry_run)


def _ensure_repair_timer(console, dry_run: bool = False) -> None:
    """Planification 04:30 de l'auto-réparation (hubctl-repair.timer)."""
    _ensure_unit(console, "repair.timer",
                 gabarit=_REPAIR_TIMER_GABARIT,
                 rendu=_REPAIR_TIMER_RENDERED,
                 unite=_REPAIR_TIMER,
                 dry_run=dry_run)


def _summary_urls(host_ip: str) -> list[tuple[str, str]]:
    """Lignes d'accès du résumé post-init, avec les ports réels du .env."""
    front = _read_hub_env_value("HUB_FRONTEND_PORT", "80")
    https = _read_hub_env_value("HUB_HTTPS_PORT", "443")
    api = _read_hub_env_value("HUB_API_PORT", "8000")
    https_url = f"https://{host_ip}" if https == "443" else f"https://{host_ip}:{https}"
    http_url = f"http://{host_ip}" if front == "80" else f"http://{host_ip}:{front}"
    return [("Hub (HTTPS)", https_url), ("Hub (HTTP)", http_url),
            ("API", f"http://{host_ip}:{api}")]


def _existing_dotenv_credentials() -> dict:
    """Identité lue dans le .env EXISTANT (reprise d'init) — rien n'est réécrit.

    Le résumé final doit refléter la configuration réellement en service :
    login admin et hôte lus dans le fichier, pas les valeurs qu'aurait
    produites une génération. Repli sur les défauts du générateur (« admin »,
    IP détectée) si la clé est absente ou vide.
    """
    return {
        "admin_username": _read_hub_env_value("ADMIN_USERNAME") or "admin",
        "host_ip": _read_hub_env_value("HUB_HOST") or _detect_host_ip(),
    }


def _warn_force_regeneration(console=None, *, dry_run: bool = False) -> None:
    """Avertissement explicite avant la régénération forcée du .env (`--force`).

    Dit vrai, d'après ce que fait réellement le code — rien de plus :
    - `_generate_dotenv` RÉÉCRIT le fichier de zéro : les personnalisations
      du .env sont perdues, et ces valeurs reçoivent un nouveau tirage
      aléatoire — mots de passe PostgreSQL/admin, clé Fernet
      (SECRETS_ENCRYPTION_KEY), secret du Service Account interne ;
    - la clé Fernet changée rend illisibles les secrets déjà chiffrés en base
      sous l'ancienne clé ;
    - l'init ne touche ni aux clés JWT (`_ensure_jwt_keys` ne fait rien si
      les fichiers existent), ni au token atelier (jamais écrasé), ni aux
      volumes Docker (le nettoyage ne supprime que des conteneurs).
    """
    con = console or _console
    verbe = "serait régénéré" if dry_run else "va être régénéré"
    con.print(
        f"[bold red]⚠ --force : le .env existant {verbe} de zéro — "
        "ses personnalisations sont perdues.[/bold red]"
    )
    con.print(
        "   [red]Nouvelles valeurs aléatoires :[/red] mots de passe PostgreSQL "
        "et admin, clé Fernet (SECRETS_ENCRYPTION_KEY — les secrets déjà "
        "chiffrés avec l'ancienne clé deviennent illisibles), secret du "
        "Service Account interne."
    )
    con.print(
        "   [green]Conservés :[/green] clés JWT (HUB_base/secrets/*.pem), "
        "token atelier, volumes Docker."
    )
    if dry_run:
        con.print("   [dim](dry-run : rien n'est écrit)[/dim]")


def action_bootstrap(console, *, force: bool = False, dry_run: bool = False) -> int:
    """Bootstrap complet du Hub : .env → clés JWT → build+up → health → résumé.

    Point d'entrée de `hubctl init`. Trois chemins :

    - **installation complète** : le `.env` n'existe pas. Génération (secrets
      aléatoires), nettoyage des conteneurs, sync du mot de passe DB.
    - **régénération** (`--force`) : le `.env` existant est réécrit, après un
      avertissement explicite ; même suite que l'installation complète.
    - **reprise** : le `.env` existe et pas de `--force`. Rien n'est régénéré
      ni demandé (aucun prompt, même avec TTY) : le `.env` existant sert tel
      quel (octets inchangés), les conteneurs ne sont pas nettoyés et le mot
      de passe DB n'est pas re-synchronisé — on remonte la pile (`up-prod`),
      on attend le health check et on rejoue les étapes idempotentes. C'est
      ce chemin qui rend vraie la guidance « Relancez ./hubctl init » après
      un timeout de build, et `install.sh` relançable Hub arrêté.

    Retourne 0 si succès, 1 si échec.
    """
    con = console or _console
    # ── 1. Vérifier Docker ──
    if hub_state.check_docker() is False:
        con.print("[red]✗ Docker injoignable. Vérifiez que le daemon tourne.[/red]")
        return 1

    # ── 2. Le .env : reprise (existant, sans --force) ou génération ──
    env_path = hub_state.HUB_DIR / ".env"
    resume = env_path.exists() and not force
    if resume:
        credentials = _existing_dotenv_credentials()
        con.print(
            "[cyan]↻ .env existant (sans --force) → reprise de l'installation : "
            "configuration conservée, aucun secret régénéré, aucun prompt.[/cyan]"
        )
    else:
        if force and env_path.exists():
            _warn_force_regeneration(con, dry_run=dry_run)
        credentials = _generate_dotenv(con, force=force, dry_run=dry_run)
        if credentials is None:
            con.print("[red]✗ Impossible de générer le .env. Abandon.[/red]")
            return 1

    # ── 3. Générer les clés JWT (ensure : rien fait si elles existent) ──
    _ensure_jwt_keys(con, dry_run=dry_run)

    # Nettoyage des conteneurs + sync du mot de passe DB : installation
    # complète et régénération seulement. En reprise le .env est inchangé →
    # son mot de passe correspond déjà au volume (pas de sync), et la pile en
    # place n'a pas à être démontée pour être remontée à l'identique (pas de
    # nettoyage) : `up-prod` la fait converger.
    if not resume:
        # ── 4. Nettoyer les anciens conteneurs ──
        _cleanup_existing_hub_containers(con, dry_run=dry_run)

        # ── 4b. Sync mot de passe DB si le volume existe (évite InvalidPasswordError) ──
        _sync_db_password_if_needed(con, dry_run=dry_run)

    # ── 5. Build & démarrage ──
    if dry_run:
        con.print("[dim](dry-run) make -C HUB_base up-prod[/dim]")
    else:
        con.print("[bold]🔨 Build & démarrage du Hub...[/bold]")
        rc = hub_make("up-prod", dry_run=False, console=con)
        if rc != 0:
            if rc == 124:
                # Timeout du budget build : le travail (build d'images du
                # premier boot) continue orphelin côté Docker — pile saine
                # observée en E2E derrière. Guidance actionable, pas une
                # simple ligne d'échec.
                con.print(
                    "[yellow]⏳ Build/démarrage toujours en cours après le budget imparti "
                    f"({_build_timeout()}s) — le travail continue en arrière-plan.[/yellow]"
                )
                con.print(
                    "   [dim]Relancez [bold]./hubctl init[/bold] sans --force : "
                    "il converge (le .env existant est conservé, l'init "
                    "reprend).[/dim]"
                )
                con.print(
                    "   [dim]Ou suivez [bold]docker compose logs -f[/bold] "
                    "dans HUB_base.[/dim]"
                )
            else:
                con.print("[red]✗ Échec du build/démarrage du Hub.[/red]")
            return 1

    # ── 6. Health check ──
    if dry_run:
        con.print("[dim](dry-run) Attente health check...[/dim]")
    else:
        con.print("[bold]💚 Attente du health check...[/bold]")
        ok = _health_check("hub", console=con, timeout=_health_timeout())
        if not ok:
            con.print("[red]✗ Le Hub ne répond pas après démarrage. Vérifiez `docker compose logs`.[/red]")
            return 1

    # ── 6b. Installer le marker shell portable (sourcing .secrets) ──
    if not dry_run:
        _install_shell_marker(con)

    # ── 6c. Services hôtes hubctl-atelier + hubctl-update + repair (ensure) ──
    _ensure_atelier_service(con, dry_run=dry_run)
    _ensure_update_service(con, dry_run=dry_run)
    _ensure_repair_service(con, dry_run=dry_run)
    _ensure_repair_timer(con, dry_run=dry_run)

    # ── 7. Résumé ──
    admin_username = credentials["admin_username"]
    host_ip = credentials["host_ip"]

    con.print("")
    con.print("[green bold]✅ Hub POULIDOR opérationnel ![/green bold]")
    if resume:
        con.print(
            "[cyan]↻ Reprise : configuration existante conservée — "
            "le .env n'a pas été régénéré.[/cyan]"
        )
    con.print("")
    t = Table(title="Accès")
    t.add_column("Service", style="bold cyan")
    t.add_column("URL")
    for label, url in _summary_urls(host_ip):
        t.add_row(label, url)
    con.print(t)
    con.print("")
    con.print(f"[bold]Login :[/bold] {admin_username}")
    con.print(f"[bold]Mot de passe :[/bold] [dim]stocké dans {hub_state.HUB_DIR / '.env'} et dans le coffre[/dim]")
    con.print("")
    con.print("[dim yellow]⚠ Changez le mot de passe admin dès la première connexion.[/dim yellow]")

    return 0


_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_console = Console()


def repo_name_from_url(url: str) -> str | None:
    """Déduit le nom du dépôt depuis une URL git (ssh ou https)."""
    u = (url or "").strip().rstrip("/")
    if u.endswith(".git"):
        u = u[:-4]
    if not u:
        return None
    name = re.split(r"[/:]", u)[-1]
    if not name or name.startswith(".") or not _REPO_NAME_RE.match(name):
        return None
    return name


def _peek_root() -> Path:
    """Dossier parent des aperçus de source (clone superficiel jetable de
    `app install`) : le dossier temporaire du système — jamais le parc,
    jamais APPS/."""
    return Path(tempfile.gettempdir())


@contextlib.contextmanager
def _source_peek(con, slug: str, url: str):
    """Aperçu jetable de la source d'une app à installer.
    ``with _source_peek(…) as source`` donne le dossier d'un clone
    superficiel (``--depth 1``) de la branche ``main`` — celle que le moteur
    installera —, ou ``None`` si la source est illisible (clone en échec) ; le
    dossier est toujours retiré en sortie de bloc.

    Le clone d'INSTALLATION vit dans le moteur (``engine_git.clone_repo``) :
    la CLI n'a besoin, AVANT de soumettre, que de fichiers de la source —
    ``depends.yaml`` (dépendances à installer d'abord, chacune par son propre
    job) et ``.env.example`` (HTTPS de l'app, pour sa fiche au Hub). Rien de
    ce que la CLI lit ne devient l'app vivante. La source est lue avec les
    moyens de l'opérateur (clé SSH, assistant d'identifiants), comme le clone
    d'installation d'autrefois ; le moteur, lui, clone en HTTPS avec le PAT
    du fichier hôte.
    """
    root_dir = _peek_root()
    root_dir.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=f"hubctl-peek-{slug}-", dir=root_dir))
    dest = root / slug
    con.print(f"[cyan]→ Lecture de la source {escape(url)} (branche main : dépendances, HTTPS)…[/cyan]")
    rc = utils.run_shell(["git", "clone", "--depth", "1", "--branch", "main", "--",
                          url, str(dest)], dry_run=False, console=con)
    try:
        if rc != 0:
            con.print(f"[red]✗ Échec du clone : {escape(url)} — rien n'est soumis.[/red]")
            yield None
        else:
            yield dest
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _validate_app_structure(console, dest, *, dry_run: bool = False) -> bool:
    """Vérifie la structure template POULIDOR. Supprime dest si invalide.

    Les mêmes fichiers requis que le moteur pour une installation
    (``engine_tx._INSTALL_REQUIRED_FILES``) : le contrôle porte sur l'aperçu de
    la source, AVANT la fiche au Hub et la soumission — une source que le
    moteur refuserait ne laisse jamais de fiche orpheline."""
    con = console or _console
    required = ["docker-compose.yml", "Makefile", ".env.example", "VERSION"]
    missing = [f for f in required if not (dest / f).exists()]
    if missing:
        con.print(f"[red]✗ Cette app ne suit pas le template POULIDOR.[/red]")
        con.print(f"[red]  Fichiers manquants : {', '.join(missing)}[/red]")
        if not dry_run:
            shutil.rmtree(dest, ignore_errors=True)
            con.print("[dim]Dossier cloné supprimé.[/dim]")
        return False
    con.print("[green]✓ Structure template valide[/green]")
    return True


def _read_hub_env_value_at(env_path: Path, key: str, default: str = "") -> str:
    """Lit une valeur KEY=VALUE depuis un fichier .env dont le chemin est explicite."""
    try:
        for line in env_path.read_text().splitlines():
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return default


def _find_free_port(start: int, end: int, used: set[int] | None = None) -> int | None:
    """Trouve le premier port libre dans [start, end] via ss."""
    used = used or set()
    # Ports déjà occupés sur le système
    try:
        result = subprocess.run(
            ["ss", "-tlnH"], capture_output=True, text=True, timeout=5,
        )
        system_used: set[int] = set()
        for line in result.stdout.splitlines():
            # Format réel ss : LISTEN 0 128 *:9000 *:*
            parts = line.split()
            for p in parts:
                if p.startswith("*:") or p.startswith("0.0.0.0:") or p.startswith("127.0.0.1:") or p.startswith("[::]:"):
                    try:
                        port = int(p.rsplit(":", 1)[1])
                        system_used.add(port)
                    except (ValueError, IndexError):
                        pass
            # Format simplifié (mocks / sortie brute) : une ligne = un port
            stripped = line.strip()
            if stripped.isdigit():
                try:
                    port = int(stripped)
                    if 1 <= port <= 65535:
                        system_used.add(port)
                except ValueError:
                    pass
        used |= system_used
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass

    for port in range(start, end + 1):
        if port not in used:
            return port
    return None


def _allocate_ports_http(hub_host: str, hub_api_port: str, slug: str, host_ip: str) -> dict | None:
    """Allocation officielle des ports d'une app par le Hub
    (`POST /api/apps/allocate-ports`, corps `{slug, host}`) : ports préservés
    par slug+host — registre partagé, aucune collision entre instances — et
    sous-réseau (`subnet`) que les docker-compose récents exigent
    (interpolation `APP_SUBNET`). ``None`` si le Hub est injoignable ou refuse.

    Par l'HÔTE du Hub (`HUB_HOST`), pas `localhost` : la route n'accepte que
    les réseaux Docker et la whitelist (le LAN de l'hôte) — et pas de jeton.
    """
    import json as _json
    import urllib.request as _ur

    payload = _json.dumps({"slug": slug, "host": host_ip}).encode()
    req = _ur.Request(
        f"http://{hub_host}:{hub_api_port}/api/apps/allocate-ports",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with _ur.urlopen(req, timeout=10) as resp:
        return _json.loads(resp.read())


def _allocate_app_ports(slug: str) -> dict:
    """Ports et sous-réseau d'une app à installer : allocation officielle du
    Hub (:func:`_allocate_ports_http`), sinon les premiers ports libres des
    plages de ``HUB_base/.env`` — repli local inchangé : silencieux quand le
    Hub est injoignable. Retourne ``{api_port, frontend_port, app_subnet,
    hub_host, hub_api_port, host_ip}``.

    Lève ``RuntimeError`` si la plage locale est épuisée (aucun port à
    proposer) et ``ValueError`` si une plage de ``.env`` est illisible.
    """
    # Lire les plages de ports depuis HUB_base/.env
    api_start = int(_read_hub_env_value("APP_PORT_API_START", "9000"))
    api_end = int(_read_hub_env_value("APP_PORT_API_END", "9499"))
    fe_start = int(_read_hub_env_value("APP_PORT_FRONTEND_START", "4200"))
    fe_end = int(_read_hub_env_value("APP_PORT_FRONTEND_END", "4699"))

    # Ports déjà utilisés par les apps existantes
    used_ports: set[int] = set()
    try:
        for app in hub_state.get_active_apps():
            app_env = hub_state.active_apps_dir() / app.name / ".env"
            if app_env.exists():
                for key in ("APP_PORT", "APP_PORT_API", "FRONTEND_PORT", "API_PORT"):
                    val = _read_hub_env_value_at(app_env, key)
                    if val:
                        try:
                            used_ports.add(int(val))
                        except ValueError:
                            pass
    except Exception:
        pass

    api_port = _find_free_port(api_start, api_end, used_ports)
    if api_port is None:
        raise RuntimeError(f"Aucun port API libre dans la plage {api_start}-{api_end}")
    used_ports.add(api_port)

    frontend_port = _find_free_port(fe_start, fe_end, used_ports)
    if frontend_port is None:
        raise RuntimeError(f"Aucun port frontend libre dans la plage {fe_start}-{fe_end}")

    hub_host = _read_hub_env_value("HUB_HOST", "localhost")
    hub_api_port = _read_hub_env_value("HUB_API_PORT", "8000")
    host_ip = _detect_host_ip()

    # Allocation officielle auprès du Hub : ports préservés par slug+host
    # (registre partagé — évite les collisions entre instances) et
    # APP_SUBNET requis par les docker-compose récents. Fallback silencieux
    # sur les ports locaux si le Hub est injoignable.
    app_subnet = None
    try:
        alloc = _allocate_ports_http(hub_host, hub_api_port, slug, host_ip)
    except Exception:
        alloc = None                  # Hub injoignable : fallback local
    if isinstance(alloc, dict):
        if alloc.get("api_port"):
            api_port = int(alloc["api_port"])
        if alloc.get("frontend_port"):
            frontend_port = int(alloc["frontend_port"])
        app_subnet = alloc.get("subnet") or None

    return {
        "api_port": api_port,
        "frontend_port": frontend_port,
        "app_subnet": app_subnet,
        "hub_host": hub_host,
        "hub_api_port": hub_api_port,
        "host_ip": host_ip,
    }


def _show_and_confirm_config(console, config, dest) -> bool:
    """Affiche un tableau Rich et demande validation."""
    con = console or _console
    t = Table(title="Nouvelle application détectée")
    t.add_column("Paramètre", style="bold cyan")
    t.add_column("Valeur")
    t.add_row("Slug", config["slug"])
    t.add_row("Destination", str(dest))
    t.add_row("Port API", str(config["api_port"]))
    t.add_row("Port Frontend", str(config["frontend_port"]))
    if config.get("app_subnet"):
        t.add_row("Subnet", config["app_subnet"])
    t.add_row("Hub", config["hub_url"])
    con.print(t)
    con.print("[dim]Secrets générés : mot de passe DB + clé Fernet (stockés dans .env + coffre)[/dim]")
    con.print()
    try:
        answer = input("  Valider et démarrer ? [O/n] : ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in ("", "o", "oui", "y", "yes")


# ── Budgets du premier démarrage (E2E VM 26/11) ──
# Cibles make du Hub qui incluent un build d'images (compose up -d construit
# ce qui manque au premier boot) : budget généreux au lieu du défaut 120 s.
# Surcharge : HUBCTL_BUILD_TIMEOUT (secondes).
_BUILD_TARGETS = {"up-prod", "up", "build", "rebuild"}


def _build_timeout() -> int:
    try:
        return int(os.environ.get("HUBCTL_BUILD_TIMEOUT", "1800"))
    except ValueError:
        return 1800


def _health_timeout() -> int:
    try:
        return int(os.environ.get("HUBCTL_HEALTH_TIMEOUT", "600"))
    except ValueError:
        return 600


def hub_make(target: str, *, dry_run: bool, console=None, timeout: int | None = None) -> int:
    # Budgets du premier démarrage (E2E VM 26/11) : le 1ᵉʳ `make up-prod`
    # inclut le BUILD des images (compose up -d sur machine vierge), largement
    # > 120 s sur VM 2 vCPU — l'ancien défaut tuait le build à 120 s et
    # affichait une erreur fantôme (pile saine derrière). Précédent interne :
    # le flux update s'autorise ~1 h. Surcharge : HUBCTL_BUILD_TIMEOUT.
    if timeout is None and target in _BUILD_TARGETS:
        timeout = _build_timeout()
    kwargs = {"timeout": timeout} if timeout is not None else {}
    return utils.run_shell(
        ["make", "-C", str(hub_state.HUB_DIR), target],
        dry_run=dry_run, console=console, **kwargs,
    )


def app_make(app_name: str, target: str, *, dry_run: bool, console=None, timeout: int = 120, apps_dir: str | None = None) -> int:
    base = Path(apps_dir) if apps_dir else hub_state.active_apps_dir()
    # Sortie Docker silencieuse : tout `make` d'app lancé PAR hubctl
    # (install/update/convergence des 38 apps) passe COMPOSE_PROGRESS=quiet —
    # le pull/build/up verbeux de compose polluait le terminal et les logs.
    # C'est compose qui lit la variable : aucun Makefile à modifier. Un
    # `make` lancé à la main dans le terminal reste verbeux (aucun env).
    return utils.run_shell(
        ["make", "-C", str(base / app_name), target],
        dry_run=dry_run, console=console, timeout=timeout,
        env={**os.environ, "COMPOSE_PROGRESS": "quiet"},
    )


def _get_vault():
    """Récupère le coffre du parc (lazy import pour éviter les dépendances circulaires)."""
    from hubctl_cli.coffre import Vault
    vault_path = hub_state.vault_path()
    return Vault(vault_path)


def _sync_app_coffre(console, name, *, dry_run: bool = False) -> None:
    """Pousse le .env de l'app vers le coffre chiffré. Non-bloquant.

    Plus d'appelant dans `app install` depuis la livraison 3 (tâche 1) : le
    JOB d'installation synchronise le coffre lui-même
    (`install_finalize.sync_vault`), la CLI ne fait plus rien après le
    verdict. Conservée le temps des retraits de l'ancien chemin."""
    con = console or _console
    if dry_run:
        con.print(f"[dim](dry-run) Sync coffre : {name}[/dim]")
        return
    # Pas encore de coffre (installation fraîche : il se crée à la première
    # ouverture interactive du menu Coffre) — information, pas avertissement.
    # L'avertissement ne garde de sens que pour un coffre EXISTANT verrouillé.
    if not hub_state.vault_path().exists():
        con.print(f"[cyan]ℹ Pas de coffre encore — les secrets de {name} restent dans son "
                  ".env ; créez-le dans ./hubctl → Coffre pour les y sauvegarder.[/cyan]")
        return
    try:
        from hubctl_cli.vault_manager import VaultManager
        vault = _get_vault()
        # Le vault peut être verrouillé — on ne force pas le déverrouillage
        if vault.is_locked:
            con.print(f"[yellow]⚠ Coffre verrouillé — secrets de {name} non sauvegardés. Sync manuelle via le menu Coffre.[/yellow]")
            return
        mgr = VaultManager(vault)
        mgr.backup_all()
        con.print(f"[green]✓ Secrets de {name} sauvegardés dans le coffre[/green]")
    except Exception as e:
        con.print(f"[yellow]⚠ Sync coffre échoué ({e}) — l'app est démarrée, le coffre peut être sync plus tard.[/yellow]")


def action_app_remove(console, name: str, *, yes: bool = False, dry_run: bool = False,
                      confirm=None) -> int:
    """`hubctl app remove <slug>` — supprime physiquement une app du parc.

    Plan : compose down -v (conteneurs + volumes), backup tar.gz du dossier
    dans le dossier backups du parc (best-effort), puis suppression du dossier.
    Confirmation interactive [O/n] via `confirm` (callable fourni par l'entrée
    interactive de __main__) ; sans --yes ni `confirm` (script, cron, pipe) :
    refus clair, RIEN n'est exécuté. `dry_run` affiche le plan sans exécuter.

    Retourne 0 si l'app est supprimée (ou plan simulé), 1 sinon (app inconnue,
    confirmation non obtenue, confirmation impossible en non-interactif).
    """
    con = console or _console
    app_dir = hub_state.APPS_DIR / name
    compose_file = app_dir / "docker-compose.yml"

    if not app_dir.exists():
        con.print(f"[red]✗ App « {escape(name)} » introuvable dans {hub_state.APPS_DIR} — "
                  "rien à supprimer.[/red]")
        return 1

    con.print(f"[bold]→ Suppression de « {escape(name)} »…[/bold]")
    con.print("[dim]  1. docker compose down -v (conteneurs + volumes)[/dim]")
    con.print("[dim]  2. backup tar.gz du dossier dans backups/[/dim]")
    con.print(f"[dim]  3. suppression du dossier {escape(app_dir.name)}[/dim]")
    if dry_run:
        con.print("[dim](dry-run) rien n'a été exécuté — l'app est intacte.[/dim]")
        return 0

    if not yes:
        if confirm is None:
            con.print("[red]✗ Confirmation impossible (terminal non interactif) : "
                      "relancez avec --yes pour supprimer sans confirmation.[/red]")
            return 1
        if not confirm(f"Supprimer définitivement « {name} » (backup conservé) ? [O/n]"):
            con.print("[dim]Suppression annulée — rien n'a été modifié.[/dim]")
            return 1

    # 1. compose down -v (stop conteneurs + volumes)
    if compose_file.exists():
        utils.run_shell(["docker", "compose", "-f", str(compose_file), "down", "-v"],
                        cwd=str(app_dir), dry_run=False, console=con, timeout=60)

    # 2. backup tar.gz best-effort puis rm -rf
    backups = hub_state.backups_dir()
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    archive = backups / f"{name}-{stamp}.tar.gz"
    con.print(f"[dim]→ Backup {archive.name}[/dim]")
    try:
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(str(app_dir), arcname=app_dir.name)
        if archive.exists():
            os.chmod(archive, 0o600)
    except (OSError, tarfile.TarError):
        con.print(f"[yellow]⚠ Backup échoué, suppression quand même.[/yellow]")

    con.print(f"[dim]→ rm -rf {app_dir.name}[/dim]")
    shutil.rmtree(str(app_dir), ignore_errors=True)

    con.print(f"[green]✓ « {escape(name)} » supprimée[/green]")
    return 0


def _hub_precheck(con) -> bool:
    """Le Hub doit être sain avant de déployer une app (précheck d'
    `app install` ; skippé en dry-run)."""
    con.print("[cyan]♢ Précheck : le hub doit être sain…[/cyan]")
    if not _health_check("hub", console=con, timeout=30):
        con.print("[red]✗ Hub non disponible. Lancez `hubctl start` d'abord.[/red]")
        return False
    return True


# ═════════════════════════════════════════════════════════════════════════════
# `hubctl app install <url-git>` — une commande, l'app tourne
# ═════════════════════════════════════════════════════════════════════════════
#
# Installation d'une app neuve VRAIMENT en service, PAR le moteur de jobs
# (tâche 13, livraison 2) : la CLI lit la source (aperçu jetable : dépendances
# d'abord, chacune par son propre job), fait les ops Hub en un point (ports,
# fiche APPROUVÉE au registre — l'auto-enregistrement la ferait naître « en
# attente »), soumet UN job `app` en mode `install` (clone, .env aux secrets
# générés, build, démarrage, porte de santé, puis — depuis la livraison 3,
# tâche 1 — le post-verdict : certificat signé par la CA du Hub, coffre ; le
# travail du moteur, un seul chemin) et affiche le verdict. La CLI ne relance
# plus rien et ne touche plus au coffre après le verdict.
#
# Contrat de sortie : 0 si toutes les apps demandées sont en service, 1 si un
# échec (job ou Hub), 2 sur un refus de confirmation, 4 moteur injoignable.


INSTALL_RESTART_TIMEOUT = 120      # relance api / frontend (certificat)
INSTALL_RESTART_HEALTH_TIMEOUT = 120
INSTALL_CERT_WAIT_TIMEOUT = 60     # cert_sync au démarrage de l'api

# Règle de slug du registre Hub (AppCreateSimplified.slug / admin-app-form.js).
_INSTALL_SLUG_RE = re.compile(r"^[a-z0-9-]{2,50}$")


def _install_url(arg: str) -> str:
    """URL git validée (au moins un hôte et un chemin)."""
    url = (arg or "").strip()
    if not url or ("/" not in url and ":" not in url):
        raise ValueError(f"URL git invalide : {arg}")
    return url


def _install_slug(url: str) -> str:
    """Slug d'une app à installer : nom du dépôt git (minuscules, tirets),
    validé par la règle du registre Hub. Lève ValueError avec un
    message-action."""
    name = repo_name_from_url(url)
    if not name:
        raise ValueError(f"URL git invalide : {url}")
    slug = name.lower().replace("_", "-")
    if not _INSTALL_SLUG_RE.match(slug):
        raise ValueError(
            f"Slug invalide dérivé de {url} : « {slug} » — 2 à 50 caractères, "
            "minuscules, chiffres ou tirets uniquement")
    return slug


def _install_targets(args: list[str]) -> list[tuple[str, str]]:
    """Arguments de la commande → [(url, slug), ...].

    Accepte des URL git. Lève ValueError (message affichable) sur tout
    problème.
    """
    if not args:
        raise ValueError("Aucune cible : hubctl app install <url-git> [url-git…]")
    return [(u, _install_slug(u)) for u in (_install_url(a) for a in args)]


def _apps_dir_writable() -> bool:
    """APPS/ inscriptible — ou créable (parent inscriptible : sur un clone
    frais, Git ne suit pas les dossiers vides). Contrôle pur : ne crée rien."""
    apps = hub_state.APPS_DIR
    try:
        if apps.exists():
            return os.access(apps, os.W_OK | os.X_OK)
        return os.access(apps.parent, os.W_OK | os.X_OK)
    except OSError:
        return False


def _install_precheck(con, *, dry_run: bool = False) -> bool:
    """Prérequis d'un déploiement d'app : Hub sain (précheck, skippé en
    dry-run), Docker joignable, APPS/ inscriptible."""
    if dry_run:
        con.print("[dim](dry-run) Précheck : Hub sain, Docker joignable, APPS/ inscriptible[/dim]")
        return True
    if not _hub_precheck(con):
        return False
    if hub_state.check_docker() is False:
        con.print("[red]✗ Docker injoignable. Vérifiez que le daemon tourne.[/red]")
        return False
    # Toolchain docker : plancher compose des builds d'apps fines (cadrage
    # docker 29, option A1). Avertissement NON bloquant avant le clone —
    # l'installation elle-même peut réussir, c'est le `make build` qui gate
    # ensuite sur un combo compose < 5.7.0 + buildx ≥ 0.37.2. L'info
    # préventive (compose < 5.7.0 seul) reste un constat neutre ℹ — contrat
    # Finding.info (« ne compte jamais comme un problème »), cohérent avec
    # le rendu doctor ; son remède est déjà dans son detail.
    for f in park_checks.check_toolchain():
        if f.info:
            con.print(f"[cyan]ℹ {f.detail}[/cyan]")
        else:
            con.print(f"[yellow]⚠ {f.detail}[/yellow]"
                      + (f" — remède : {f.remedy}" if f.remedy else ""))
    if not _apps_dir_writable():
        con.print(f"[red]✗ {hub_state.APPS_DIR} n'est pas inscriptible — lancez hubctl avec "
                  "l'utilisateur du parc (cf. install.sh).[/red]")
        return False
    try:
        hub_state.APPS_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        con.print(f"[red]✗ Impossible de créer {hub_state.APPS_DIR} : {escape(str(e))}[/red]")
        return False
    return True


def _installed_app_dir(slug: str) -> Path | None:
    """Dossier d'une app déjà installée : APPS/<slug>, sinon un dossier dont le
    .env déclare APP_SLUG=<slug> — le nom du dossier diverge souvent du slug du
    registre (même résolution que pra_restore.rebuild_app). None si absente."""
    from hubctl_cli.pra_restore import _resolve_app_dir
    return _resolve_app_dir(slug)


def _read_depends(dest: Path) -> list[tuple[str, str]]:
    """Dépendances déclarées par l'app : depends.yaml → depends_on: [{slug, note}].

    Tolérance du gabarit (skill app-dependencies) : fichier absent, YAML cassé
    ou forme inattendue → [] (app autonome), jamais un échec d'installation.
    """
    f = dest / "depends.yaml"
    if not f.exists():
        return []
    import yaml
    try:
        data = yaml.safe_load(f.read_text(errors="replace")) or {}
    except (yaml.YAMLError, OSError, UnicodeError):
        return []
    items = data.get("depends_on") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    deps: list[tuple[str, str]] = []
    for item in items:
        if isinstance(item, str):
            deps.append((item.strip(), ""))
        elif isinstance(item, dict) and isinstance(item.get("slug"), str):
            note = item.get("note")
            deps.append((item["slug"].strip(), note.strip() if isinstance(note, str) else ""))
    return deps


# ── API du Hub depuis l'hôte ─────────────────────────────────────────────────


# L'API du Hub est joignable en local (localhost:<HUB_API_PORT>) : un HTTP_PROXY
# configuré sur le serveur ne doit pas détourner un login admin vers un proxy.
_HUB_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _hub_api(method: str, path: str, *, token: str | None = None,
             body: dict | None = None, timeout: int = 30) -> tuple[int, Any]:
    """Appel HTTP à l'API du Hub. Retourne (statut, corps JSON — ou texte brut —
    ; 0 et None si le Hub est injoignable). Ne lève jamais : l'appelant décide.

    Les chemins sont EXACTS (`/api/apps/`, slash final) : un POST ne suit pas
    une redirection 307. Le corps n'est jamais journalisé (login = mot de passe).
    """
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    base = f"http://localhost:{_read_hub_env_value('HUB_API_PORT', '8000') or '8000'}"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with _HUB_OPENER.open(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status = e.code
        try:
            raw = e.read()
        except Exception:          # corps déjà consommé ou connexion coupée
            raw = b""
    except (OSError, ValueError):  # URLError hérite d'OSError ; ValueError : URL
        return 0, None
    text = raw.decode("utf-8", "replace")
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


def _ws_purge_registry(ws_slug: str, console=None) -> tuple[bool, str]:
    """Purge la fiche Hub d'un atelier ({slug}-ws) via l'endpoint interne
    ``DELETE /api/apps/workshop-registry/{ws_slug}`` (réseau Docker uniquement,
    même modèle de sécurité que ``/register`` — pas de bearer).

    Retourne ``(True, "ok")`` si 200 ; ``(False, verdict)`` sinon, verdict ∈
    ``{"injoignable", "403-whitelist", "404-hub-ancien", "http-<code>"}``
    (table de verdicts §0 du design 2026-11-28). Ne lève jamais : l'appelant
    décide — fail-hard à la création, WARNING best-effort à la suppression.

    ``console`` (optionnel) : log du résultat 200 (« purge fantôme: oui/non »
    selon ``deleted`` — le corps de réponse n'est visible que dans ce helper).
    Les verdicts non-200 ne sont PAS journalisés ici : chaque appelant a son
    propre message (erreur fail-hard à la création, WARNING avec remèdes à la
    suppression).
    """
    status, data = _hub_api("DELETE", f"/api/apps/workshop-registry/{ws_slug}",
                            timeout=10)
    if status == 200:
        deleted = bool(data.get("deleted")) if isinstance(data, dict) else False
        if console is not None:
            if deleted:
                console.print(f"[green]✓ purge fantôme: oui — fiche « {ws_slug} » "
                              "purgée du registre Hub.[/green]")
            else:
                console.print(f"[dim]purge fantôme: non — aucune fiche « {ws_slug} » "
                              "au registre Hub.[/dim]")
        return True, "ok"
    if status == 0:
        return False, "injoignable"
    if status == 403:
        return False, "403-whitelist"
    if status == 404:
        return False, "404-hub-ancien"
    return False, f"http-{status}"


def _hub_admin_login(username: str, password: str) -> tuple[int, str | None, float]:
    """POST /api/auth/login → (statut, jeton d'accès, expiration en secondes epoch).

    Statut 0 = Hub injoignable ; jeton None si refusé. Le mot de passe ne
    transite que dans le corps de la requête — jamais en ligne de commande,
    jamais journalisé.
    """
    status, data = _hub_api("POST", "/api/auth/login", timeout=15,
                            body={"username": username, "password": password})
    token = data.get("access_token") if status == 200 and isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        return status, None, 0.0
    expires = time.time() + 3600
    try:
        expires = datetime.datetime.fromisoformat(
            str(data.get("expires_at")).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        pass
    return status, token, expires


class _HubAdminSession:
    """Jeton admin du Hub pour la durée d'une commande — en mémoire seulement.

    Ordre de résolution du mot de passe (jamais mémorisé, écrit ni journalisé) :
    HUBCTL_ADMIN_PASSWORD → ADMIN_PASSWORD de HUB_base/.env → prompt masqué
    fourni par l'appelant (getpass en CLI, widget dans le TUI ; absent sans
    terminal interactif). `ADMIN_PASSWORD` du .env est PÉRIMÉ dès que l'admin a
    changé son mot de passe (forcé à la première connexion).

    Sans jeton, rien n'est bloqué : l'app s'auto-enregistre « en attente ».
    Une seule connexion réussie par commande (jeton réutilisé), et une seule
    séquence de prompt. Au plus 2 mots de passe non interactifs + 3 saisies =
    5 tentatives : la limite anti-bruteforce du Hub (5/min par IP).
    """

    PROMPT_ATTEMPTS = 3

    def __init__(self, console, *, prompt_password=None):
        self._con = console
        self._prompt = prompt_password
        self._token: str | None = None
        self._expires = 0.0
        self._tried_configured = False   # mots de passe non interactifs déjà essayés
        self._denied = False             # on n'insiste plus (prompt échoué ou 429)

    def token(self, *, allow_prompt: bool = True) -> str | None:
        """Jeton admin, ou None si indisponible. `allow_prompt=False` : jamais de
        saisie (apps déjà installées : un prompt y serait une surprise)."""
        if self._token:
            if time.time() < self._expires - 60:
                return self._token
            # Expiré en cours de commande (build très long) : on recommence,
            # mots de passe non interactifs compris.
            self._token = None
            self._tried_configured = False
            self._denied = False
        if self._denied:
            return None
        if not self._tried_configured:
            self._tried_configured = True
            if self._login_configured():
                return self._token
            if self._denied:                # 403 / 429 : insister ne servirait à rien
                return None
        if not allow_prompt or self._prompt is None:
            return None
        self._denied = True              # quoi qu'il arrive ensuite : pas de re-prompt
        return self._login_prompt()

    @property
    def username(self) -> str:
        return _read_hub_env_value("ADMIN_USERNAME") or "admin"

    def _accept(self, token: str, expires: float, source: str) -> bool:
        self._token, self._expires = token, expires
        self._con.print(f"[green]✓ Jeton admin du Hub obtenu ({escape(source)})[/green]")
        return True

    def _refused(self, status: int, source: str | None) -> None:
        if status == 429:
            self._con.print("[yellow]⚠ Trop de tentatives de connexion au Hub (HTTP 429) — "
                            "réessayez dans une minute.[/yellow]")
            self._denied = True
        elif status == 0:
            self._con.print("[yellow]⚠ Hub injoignable — login admin impossible.[/yellow]")
        elif status == 403:
            self._con.print("[yellow]⚠ Compte admin refusé par le Hub (HTTP 403 — désactivé ?) — "
                            "approbation impossible.[/yellow]")
            self._denied = True
        elif source:
            self._con.print(f"[dim]Mot de passe admin de {escape(source)} refusé (HTTP {status}) "
                            "— il est changé à la première connexion.[/dim]")
        else:
            self._con.print(f"[yellow]Mot de passe admin incorrect (HTTP {status}).[/yellow]")

    def _login_configured(self) -> bool:
        """Mots de passe non interactifs, dans l'ordre : HUBCTL_ADMIN_PASSWORD,
        puis ADMIN_PASSWORD du .env du Hub — tenté aussi quand le premier est
        refusé (sur un Hub neuf, celui du .env est encore valide)."""
        env_pw = os.environ.get("HUBCTL_ADMIN_PASSWORD")
        file_pw = _read_hub_env_value("ADMIN_PASSWORD")
        candidates = []
        if env_pw:
            candidates.append(("HUBCTL_ADMIN_PASSWORD", env_pw))
        if file_pw and file_pw != env_pw:
            candidates.append(("ADMIN_PASSWORD de HUB_base/.env", file_pw))
        for source, pw in candidates:
            if not pw:
                continue
            status, token, expires = _hub_admin_login(self.username, pw)
            if token:
                return self._accept(token, expires, source)
            self._refused(status, source)
        return False

    def _login_prompt(self) -> str | None:
        for _ in range(self.PROMPT_ATTEMPTS):
            try:
                pw = self._prompt()
            except EOFError:
                return None              # entrée fermée (Ctrl-D) : on renonce, sans bloquer
            if not pw:
                self._con.print("[dim]Pas de mot de passe admin saisi — l'app restera "
                                "« en attente d'approbation ».[/dim]")
                return None
            status, token, expires = _hub_admin_login(self.username, pw)
            if token:
                return self._accept(token, expires, "saisie")
            self._refused(status, None)
            if status in (403, 429):        # compte refusé ou limite atteinte : on s'arrête
                return None
        return None


def _hub_list_apps(token: str) -> list[dict] | None:
    """Registre du Hub (GET /api/apps/) ; None si illisible."""
    status, apps = _hub_api("GET", "/api/apps/", token=token)
    if status != 200 or not isinstance(apps, list):
        return None
    return [a for a in apps if isinstance(a, dict)]


def _hub_detail(data: Any) -> str:
    """Motif d'erreur du Hub, raccourci et sans balisage (jamais un secret)."""
    detail = data.get("detail") if isinstance(data, dict) else data
    if isinstance(detail, (dict, list)):
        detail = detail.get("message") if isinstance(detail, dict) else json.dumps(detail)
    text = str(detail or "").strip().replace("\n", " ")
    return escape(text[:200])


def _hub_ensure_approved(con, session: _HubAdminSession, slug: str, *,
                         payload: dict | None) -> tuple[str, bool]:
    """Garantit au registre du Hub une entrée APPROUVÉE pour `slug`.

    - absente   → `POST /api/apps/` (payload de l'UI) : une app pré-créée par un
                  admin naît `approved` — l'auto-enregistrement la fait naître
                  `pending`, avec approbation manuelle ;
    - pending   → `POST /api/apps/{slug}/approve` ;
    - approuvée → rien (jamais de mise à jour destructive) ;
    - rejetée par un admin → rien : sa décision prime.

    `payload=None` : jamais de création (app déjà installée, rattrapage seul).
    Retourne (état affichable — « approuvée », « en attente », « rejetée » ou
    « absente » —, approuvée_maintenant) : le second vaut True seulement si CET
    appel a créé ou approuvé l'entrée — seule une approbation réelle justifie
    de relancer l'app (certificat). Ne lève jamais : sans jeton, l'app restera
    « en attente ».
    """
    token = session.token()
    if not token:
        con.print("[yellow]⚠ Pas de jeton admin du Hub — l'app s'auto-enregistrera "
                  "« en attente d'approbation ».[/yellow]")
        return "en attente", False
    apps = _hub_list_apps(token)
    if apps is None:
        con.print("[yellow]⚠ Registre du Hub illisible — « " + escape(slug) + " » n'est ni "
                  "pré-créée ni approuvée : elle restera « en attente d'approbation ».[/yellow]")
        return "en attente", False
    entry = next((a for a in apps if a.get("slug") == slug), None)
    if entry is None and payload is None:
        con.print(f"[dim]• « {escape(slug)} » absente du registre du Hub (jamais démarrée ?)[/dim]")
        return "absente", False
    if entry is None:
        status, data = _hub_api("POST", "/api/apps/", token=token, body=payload)
        if status == 201:
            con.print(f"[green]✓ « {escape(slug)} » pré-créée approuvée au registre du Hub "
                      "(POST /api/apps/)[/green]")
            return "approuvée", True
        if status == 400:
            # « Ce slug existe déjà » : l'app vient de s'auto-enregistrer — on relit.
            entry = next((a for a in _hub_list_apps(token) or [] if a.get("slug") == slug), None)
        if entry is None:
            detail = _hub_detail(data)
            con.print(f"[yellow]⚠ Pré-création de « {escape(slug)} » refusée par le Hub "
                      f"(HTTP {status}){' : ' + detail if detail else ''} — "
                      "l'app s'auto-enregistrera « en attente d'approbation ».[/yellow]")
            return "en attente", False
    state = entry.get("approval_status")
    if state == "approved":
        con.print(f"[cyan]↻ « {escape(slug)} » déjà approuvée au registre du Hub — pas de création.[/cyan]")
        return "approuvée", False
    if state == "pending":
        status, _data = _hub_api("POST", f"/api/apps/{slug}/approve", token=token,
                                 body={"approve": True})
        if status == 200:
            con.print(f"[green]✓ « {escape(slug)} » approuvée au registre du Hub "
                      "(elle était en attente d'approbation).[/green]")
            return "approuvée", True
        con.print(f"[yellow]⚠ Approbation de « {escape(slug)} » refusée par le Hub (HTTP {status}) "
                  "— approuve-la dans le Hub (badge « En attente »).[/yellow]")
        return "en attente", False
    if state == "rejected":
        con.print(f"[yellow]⚠ « {escape(slug)} » a été rejetée par un administrateur du Hub — "
                  "hubctl ne modifie pas cette décision.[/yellow]")
        return "rejetée", False
    return "en attente", False


def _int_or_none(value: str | None) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _env_flag(value: str | None, default: bool) -> bool:
    if value is None or not str(value).strip():
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _app_display_name(slug: str, env: dict[str, str]) -> str:
    """Nom affiché : APP_NAME du .env de l'app (celui qu'elle déclarera elle-même
    en s'enregistrant), sinon le slug en titre. Bornes du schéma Hub : 2..100."""
    name = (env.get("APP_NAME") or "").strip().strip("\"'")
    if 2 <= len(name) <= 100:
        return name
    return slug.replace("-", " ").title()


def _precreate_payload(slug: str, env: dict[str, str]) -> dict:
    """Payload de création de l'UI (admin-app-form.js, mode création) pour
    `POST /api/apps/` — schéma `AppCreateSimplified` : la route N'accepte pas
    api_url / frontend_url / callback_url (champs supplémentaires ignorés) mais
    des PORTS, à partir desquels le Hub construit lui-même
    api_url = http://<host>:<api_port>, frontend_url = https://<host>:<https_port>
    et callback_url = <frontend_url>/callback. Les ports sont lus dans le .env
    de l'app APRÈS sync-env (allocation, HTTPS = FRONTEND_PORT + 1).
    """
    payload: dict[str, Any] = {
        "name": _app_display_name(slug, env),
        "slug": slug,
        "requires_auth": True,
        "create_service_account": False,   # l'app crée son compte M2M en s'auto-enregistrant
        "is_shared_service": False,        # l'app déclare IS_SHARED à son auto-enregistrement
    }
    api_port = _int_or_none(env.get("API_PORT"))
    frontend_port = _int_or_none(env.get("FRONTEND_PORT"))
    https = _env_flag(env.get("HTTPS_ENABLED"), True)
    https_port = _int_or_none(env.get("FRONTEND_HTTPS_PORT"))
    if https and https_port is None and frontend_port is not None:
        https_port = frontend_port + 1    # convention du template
    if api_port is not None:
        payload["api_port"] = api_port
    if frontend_port is not None:
        payload["frontend_port"] = frontend_port
    if https and https_port is not None:
        payload["frontend_https_port"] = https_port
    return payload


def _app_url(env: dict[str, str]) -> str:
    """URL publique de l'app affichée dans le résumé (host du Hub)."""
    host = _read_hub_env_value("HUB_HOST") or _detect_host_ip()
    https = (env.get("FRONTEND_HTTPS_PORT") or "").strip()
    front = (env.get("FRONTEND_PORT") or "").strip()
    if _env_flag(env.get("HTTPS_ENABLED"), True) and https.isdigit():
        return f"https://{host}:{https}"
    return f"http://{host}:{front}" if front.isdigit() else ""


# ── Secrets par défaut neutralisés ────────────────────────────────────────────
#
# Règle de sélection et génération : `app_secrets` (partagé avec le moteur de
# mise à jour). Ici, seule la partie CLI : fichiers et console.


def _is_placeholder_secret(name: str, default: str) -> bool:
    """True s'il faut neutraliser `${name:-default}` : le nom désigne un secret ET
    le défaut ressemble à un placeholder (changeme, admin123, password, secret,
    changeit…). Conservateur par construction : un faux négatif laisse un défaut
    faible (visible), un faux positif casserait l'app (DSN, mode d'auth…).
    """
    return app_secrets.is_placeholder_secret(name, default)


def _random_secret(name: str) -> str:
    """Valeur secrète aléatoire pour `name` : clé Fernet valide pour les clés de
    chiffrement (format que l'app valide — cf. SECRETS_ENCRYPTION_KEY), sinon 32
    caractères alphanumériques (aucun caractère spécial : sûr dans un .env, une
    URL, un shell)."""
    return app_secrets.random_secret(name)


def _neutralize_default_secrets(con, dest: Path) -> list[str]:
    """Neutralise les secrets par défaut du docker-compose.yml de l'app.

    Toute variable `${VAR:-défaut}` dont le nom désigne un secret et dont le
    défaut ressemble à un placeholder reçoit une valeur aléatoire dans le .env —
    avant `make build`, donc avant que le conteneur ne le voie. Une clé déjà
    renseignée avec autre chose que ce défaut n'est JAMAIS écrasée ; si elle
    porte encore le défaut (recopié de .env.example), elle est neutralisée
    aussi. Annonce les clés par leur nom, jamais leur valeur.

    Le déploiement d'une app passant par le moteur, la neutralisation d'une
    installation vit dans ``engine_env.render_app_env`` ; cette fonction n'a
    plus d'appelant dans le déploiement (conservée : ``test_app_secrets``).
    """
    compose, env_path = dest / "docker-compose.yml", dest / ".env"
    if not compose.exists() or not env_path.exists():
        return []
    try:
        content = compose.read_text(errors="replace")
    except OSError:
        return []
    updates = app_secrets.neutralization_updates(content, env_manager.read_env(env_path))
    if updates:
        env_manager.write_env(env_path, updates)
        con.print("[green]✓ Secrets par défaut neutralisés dans le .env : "
                  + escape(", ".join(updates)) + "[/green]")
    return list(updates)


# ── Makefile / compose de l'app ──────────────────────────────────────────────


def _makefile_has_target(dest: Path, target: str) -> bool:
    try:
        makefile = (dest / "Makefile").read_text(errors="replace")
    except OSError:
        return False
    return re.search(rf"^{re.escape(target)}\s*:", makefile, re.MULTILINE) is not None


def _compose_services(dest: Path) -> set[str]:
    """Services du docker-compose.yml de l'app (ensemble vide si illisible)."""
    import yaml
    try:
        data = yaml.safe_load((dest / "docker-compose.yml").read_text(errors="replace")) or {}
    except (yaml.YAMLError, OSError, UnicodeError):
        return set()
    services = data.get("services") if isinstance(data, dict) else None
    return set(services) if isinstance(services, dict) else set()


# ── Certificat signé par la CA du Hub ─────────────────────────────────────────


_CERT_LABELS = {"hub": "CA du Hub", "self": "auto-signé", "other": "CA non vérifiée", "": "—"}


def _cert_signed_by_hub(cert_pem: bytes, ca_pem: str | None) -> str:
    """'hub' si le certificat est signé par la CA du Hub (signature vérifiée),
    'self' s'il est auto-signé, 'other' signé par ailleurs, '' s'il est illisible.
    Sans CA de référence : 'other' dès que l'émetteur diffère du sujet.

    Implémentation unique, partagée avec le moteur du job d'installation
    (`install_finalize.cert_trust`, qui vérifie le certificat des apps contre
    la CA du parc)."""
    return install_finalize.cert_trust(cert_pem, ca_pem)


def _cert_state(cert_path: Path, ca_pem: str | None) -> str:
    try:
        return _cert_signed_by_hub(cert_path.read_bytes(), ca_pem)
    except OSError:
        return ""


def _wait_hub_signed_cert(cert_path: Path, ca_pem: str | None, *,
                          timeout: int = INSTALL_CERT_WAIT_TIMEOUT) -> bool:
    """Attend que cert_sync (au démarrage de l'api) ait réécrit ssl/server.crt
    avec un certificat signé par la CA du Hub. Sans CA de référence, l'attente
    est épuisée (on ne sait pas reconnaître le certificat du Hub)."""
    deadline = time.monotonic() + timeout
    while True:
        if ca_pem and _cert_state(cert_path, ca_pem) == "hub":
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)


def _fetch_hub_ca_pem() -> str | None:
    """CA racine du Hub (GET /api/pki/ca.crt, endpoint public) — None si
    indisponible (PKI non initialisée, Hub injoignable)."""
    status, pem = _hub_api("GET", "/api/pki/ca.crt", timeout=15)
    if status != 200 or not isinstance(pem, str) or "-----BEGIN CERTIFICATE-----" not in pem:
        return None
    return pem


def _restart_for_hub_cert(con, slug: str, dest: Path, *, dry_run: bool = False,
                          ca_pem: str | None = None) -> tuple[str, bool]:
    """Relance `api` PUIS `frontend` pour déclencher cert_sync au démarrage (le
    socle réécrit ssl/ avec le certificat émis par la PKI du Hub ; nginx ne peut
    pas être rechargé depuis l'api, il charge les certs à son démarrage).

    Relance : targets `restart-api` / `restart-frontend` du Makefile de l'app si
    elles existent, sinon `docker compose restart <service>` depuis APPS/<slug>,
    sinon rien (certificat auto-signé en service, signalé).

    Retourne (état du certificat, api répond après sa relance).
    """
    con = con or _console
    cert = dest / "ssl" / "server.crt"
    if dry_run:
        con.print(f"[dim](dry-run) relance de `api` puis `frontend` (certificat de la CA du Hub)[/dim]")
        return "", True

    def restart(service: str, target: str) -> bool:
        if _makefile_has_target(dest, target):
            rc = utils.run_shell(["make", "-C", str(dest), target], dry_run=False, console=con,
                                 timeout=INSTALL_RESTART_TIMEOUT)
        elif service in _compose_services(dest):
            rc = utils.run_shell(["docker", "compose", "restart", service], cwd=str(dest),
                                 dry_run=False, console=con, timeout=INSTALL_RESTART_TIMEOUT)
        else:
            return False
        return rc == 0

    con.print("[cyan]🔐 Certificat du Hub : relance de l'api (cert_sync au démarrage) "
              "puis du frontend (nginx charge les certs)…[/cyan]")
    if not restart("api", "restart-api"):
        con.print("[yellow]⚠ Impossible de relancer l'api (cible `restart-api` et service compose "
                  "`api` absents, ou commande en échec) — certificat auto-signé en service ; "
                  "cert_sync le remplacera au prochain démarrage de l'api.[/yellow]")
        return _CERT_LABELS[_cert_state(cert, ca_pem)], True
    api_ok = _health_check(
        dest.name, console=con, timeout=INSTALL_RESTART_HEALTH_TIMEOUT,
        port_override=env_manager.read_env(dest / ".env").get("API_PORT") or None)
    if api_ok:
        _wait_hub_signed_cert(cert, ca_pem)
    if not restart("frontend", "restart-frontend"):
        con.print("[yellow]⚠ Impossible de relancer le frontend — nginx chargera le certificat "
                  "du Hub à son prochain redémarrage.[/yellow]")
    state = _cert_state(cert, ca_pem)
    if state == "hub":
        con.print("[green]✓ Certificat signé par la CA du Hub en service (ssl/server.crt), "
                  "nginx rechargé.[/green]")
    else:
        con.print(f"[yellow]⚠ Le certificat en service n'est pas (encore) celui du Hub "
                  f"({_CERT_LABELS[state] if state else 'indéterminé'}) — cert_sync le renouvellera "
                  "automatiquement (toutes les 6 h), ou `docker compose restart api frontend`.[/yellow]")
    return _CERT_LABELS[state], api_ok


# ── Déroulé de la commande ───────────────────────────────────────────────────


@dataclass
class _InstallResult:
    slug: str
    url: str
    is_dependency: bool = False
    ok: bool = False          # l'app est en service (ou : déjà installée)
    state: str = ""           # état au registre du Hub : approuvée / en attente / rejetée…
    cert: str = ""            # CA du Hub / auto-signé / …
    detail: str = ""          # installée / déjà installée / raison de l'échec
    app_url: str = ""
    exit_code: int = 1        # code de la commande si l'app n'est pas en service : 1, 2 ou 4

    @property
    def code(self) -> int:
        """Code de retour de cette app : 0 si elle est en service, sinon
        1 (échec), 2 (refus de confirmation) ou 4 (moteur injoignable)."""
        return 0 if self.ok else self.exit_code


class _InstallRun:
    """État d'une commande `app install`, partagé par toutes ses apps."""

    def __init__(self, console, *, no_deps: bool, yes: bool, dry_run: bool,
                 prompt_password=None, confirm=None):
        self.con = console or _console
        self.no_deps = no_deps
        self.yes = yes
        self.dry_run = dry_run
        self.confirm = confirm
        self.admin = _HubAdminSession(self.con, prompt_password=prompt_password)
        self.stack: list[str] = []                  # slugs en cours d'installation (cycle)
        self.failed: set[str] = set()               # slugs en échec plus tôt dans cette commande
        self.done: dict[str, _InstallResult] = {}   # installées avec succès dans cette commande
        self.results: list[_InstallResult] = []     # une ligne de résumé par app, dans l'ordre
        self.examples: dict[str, dict[str, str]] = {}   # .env.example de chaque source aperçue
        self.states: dict[str, str] = {}            # état de la fiche au Hub, par slug (_install_hub_ops)
        self.halted: tuple[str, int] | None = None   # (raison, code) : plus aucune cible n'est tentée
        self._ca_pem: str | None = None

    def ca_pem(self) -> str | None:
        """CA racine du Hub, lue une fois par commande (jamais en dry-run)."""
        if self._ca_pem is None and not self.dry_run:
            self._ca_pem = _fetch_hub_ca_pem()
        return self._ca_pem

    def record(self, res: _InstallResult) -> None:
        if all(r is not res for r in self.results):
            self.results.append(res)


def _install_fail(con, res: _InstallResult, detail: str) -> None:
    res.detail = detail
    con.print(f"[red]✗ {escape(detail)}.[/red]")


def _depends_clean_empty(f: Path) -> bool:
    """depends.yaml bien formé et sans dépendance déclarée (``depends_on: []``
    ou clé absente). Faux dès que le YAML est cassé ou de forme inattendue."""
    import yaml
    try:
        data = yaml.safe_load(f.read_text(errors="replace")) or {}
    except (yaml.YAMLError, OSError, UnicodeError):
        return False
    if not isinstance(data, dict):
        return False
    items = data.get("depends_on")
    return items is None or items == []


def _resolve_dependency_url(run: _InstallRun, dep_slug: str) -> str | None:
    """URL git d'une dépendance absente du parc : le registre du Hub
    (git_repo_url, jeton admin) — unique lieu de résolution (décision
    utilisateur du 27/11/2026)."""
    token = run.admin.token()
    if not token:
        return None
    for app in _hub_list_apps(token) or []:
        repo = app.get("git_repo_url")
        if app.get("slug") == dep_slug and isinstance(repo, str) and repo.strip():
            run.con.print(f"[dim]• dépendance « {dep_slug} » résolue par le registre du Hub[/dim]")
            return repo.strip()
    return None


def _install_plan(run: _InstallRun, res: _InstallResult, dest: Path) -> list[tuple[str, str, str]] | None:
    """Dépendances à installer AVANT l'app : [(slug, url, note)]. None si la
    résolution échoue (cycle ou dépendance déjà en échec) : `res.detail` est
    alors renseigné et l'erreur affichée. Une dépendance déclarée mais absente
    du registre du Hub n'empêche pas l'installation : l'app part en autonome
    avec un avertissement (décision utilisateur du 27/11/2026)."""
    con = run.con
    slug = res.slug
    deps = _read_depends(dest)
    if not deps:
        f = dest / "depends.yaml"
        # Le gabarit livre `depends_on: []` : vide et bien formé, c'est le cas
        # normal d'une app autonome — pas d'avertissement (verdict VM 26/11).
        # Seul un fichier ILLISIBLE (YAML cassé, forme inattendue) est signalé.
        if f.exists() and not _depends_clean_empty(f):
            con.print(f"[yellow]⚠ depends.yaml de « {slug} » illisible — app traitée "
                      "comme autonome.[/yellow]")
        return []
    if run.no_deps:
        con.print(f"[yellow]⚠ --no-deps : {len(deps)} dépendance(s) ignorée(s) : "
                  + escape(", ".join(d[0] for d in deps))
                  + " — l'app peut ne pas fonctionner sans elles.[/yellow]")
        return []
    plan: list[tuple[str, str, str]] = []
    for dep_slug, note in deps:
        if dep_slug == slug or dep_slug in run.stack:
            _install_fail(con, res, "cycle de dépendances : " + " → ".join(run.stack + [dep_slug]))
            return None
        if dep_slug in run.failed:
            # Avant le test de présence : un dossier laissé par un build en échec
            # n'est pas une dépendance installée.
            _install_fail(con, res, f"Dépendance « {dep_slug} » en échec plus tôt dans cette "
                          f"commande — installe-la d'abord (./hubctl update {dep_slug})")
            return None
        if dep_slug in run.done or _installed_app_dir(dep_slug) is not None:
            con.print(f"[dim]• dépendance « {dep_slug} » déjà installée[/dim]")
            continue
        url = _resolve_dependency_url(run, dep_slug)
        if not url:
            # Absente du registre : l'app s'installe seule (décision utilisateur
            # du 27/11/2026 — la mise en place d'un Hub ne requiert pas les apps
            # dépendantes). Ses intégrations M2M s'activeront quand elle
            # rejoindra le parc.
            con.print(f"[yellow]⚠ Dépendance « {dep_slug} » absente du parc — « {slug} » "
                      "s'installe seule ; ses intégrations s'activeront quand elle "
                      "rejoindra le parc (./hubctl app install <url-git-de-la-dépendance>).[/yellow]")
            continue
        plan.append((dep_slug, url, note))
    return plan


def _install_confirm(run: _InstallRun, res: _InstallResult, plan) -> bool:
    """Confirmation (terminal interactif, sans --yes) du plan d'installation :
    l'app et les dépendances qu'elle va embarquer — avant TOUTE soumission ; le
    plan de chaque job a sa propre confirmation au moteur. Sans terminal
    (aucun `confirm`) et sans --yes : refus (code 2), rien n'est soumis —
    jamais une installation lancée sans que personne l'ait voulue."""
    if run.yes:
        return True
    con = run.con
    if run.confirm is None:
        con.print("[red]✗ Confirmation impossible (terminal non interactif) : relancez avec "
                  "--yes pour installer sans confirmation.[/red]")
        return False
    con.print(f"Plan d'installation de « {escape(res.slug)} » :")
    con.print(f"  • {escape(res.slug)}  ({escape(res.url)})")
    for dep_slug, url, _note in plan:
        con.print(f"  • {escape(dep_slug)}  ({escape(url)})  — dépendance")
    if plan:
        con.print("  (et leurs propres dépendances)")
    prompt = f"Installer « {res.slug} »"
    if plan:
        prompt += f" et {len(plan)} dépendance(s) : {', '.join(d[0] for d in plan)}"
    prompt += " ? [O/n]"
    try:
        accepted = bool(run.confirm(prompt))
    except EOFError:
        accepted = False
    if not accepted:
        con.print(f"[yellow]⏹ Installation de « {escape(res.slug)} » annulée.[/yellow]")
    return accepted


# Variantes historiques des clés du `.env`, déclarées par des apps héritées
# (anciens gabarits) : `API_PORT` et `HOST_IP` sont les clés canoniques.
_INSTALL_KEY_VARIANTS = engine_env.KEY_VARIANTS


def _install_values(slug: str, alloc: dict, example: dict[str, str]) -> dict:
    """Valeurs NON secrètes de la requête d'installation d'une app — les clés
    que le moteur écrit dans le ``.env`` (il génère lui-même
    ``POSTGRES_PASSWORD`` et ``SECRETS_ENCRYPTION_KEY`` : aucun secret ne part
    jamais dans une demande de job, le démon le refuserait).
    ``APP_SLUG`` vaut toujours le slug : le moteur refuse une valeur
    divergente de l'identité. ``APP_SUBNET`` seulement quand le Hub en a
    attribué un (une valeur vide écraserait celle de l'exemple).

    ``example`` : clés du ``.env.example`` de la source. Les variantes
    historiques (:data:`_INSTALL_KEY_VARIANTS`) que des apps héritées déclarent
    partent avec la valeur de leur clé canonique — l'ancien ``.env`` de la CLI
    les remplaçait —, et SEULEMENT quand l'exemple les porte : le moteur ajoute
    au ``.env`` toute clé reçue, l'ancienne CLI ne remplaçait que les lignes
    existantes.
    """
    host, port = alloc["hub_host"], alloc["hub_api_port"]
    frontend = alloc["frontend_port"]
    values = {
        "APP_SLUG": slug,
        "APP_NAME": slug,
        "API_PORT": str(alloc["api_port"]),
        "FRONTEND_PORT": str(frontend),
        "FRONTEND_HTTPS_PORT": str(frontend + 1),       # convention du template
        "HUB_HOST": host,
        "HUB_URL": f"http://{host}:{port}",
        "HOST_IP": alloc["host_ip"],
        "HUB_API_PORT": port,
        "HOST_UID": str(os.getuid()),
    }
    if alloc.get("app_subnet"):
        values["APP_SUBNET"] = alloc["app_subnet"]
    for variant, canonical in _INSTALL_KEY_VARIANTS.items():
        if variant in example:
            values[variant] = values[canonical]
    return values


def _install_sheet_payload(slug: str, values: dict, example: dict[str, str] | None) -> dict:
    """Payload de création de la fiche (:func:`_precreate_payload`) depuis les
    valeurs de la requête du job : mêmes lectures que sur l'ancien ``.env``
    après ``sync-env`` (nom, ports, port HTTPS), et ``HTTPS_ENABLED`` de
    l'exemple de la source — la seule clé de l'app que le Hub doit connaître
    avant que le moteur ait généré le ``.env``."""
    env = dict(values)
    https = (example or {}).get("HTTPS_ENABLED")
    if https is not None:
        env["HTTPS_ENABLED"] = https
    return _precreate_payload(slug, env)


def _install_hub_ops(run: _InstallRun, slug: str, parsed_url) -> dict:
    """Ops Hub de l'installation d'UNE app — l'unique point d'appel au Hub
    AVANT la soumission du job (tâche 13, livraison 2) : login admin,
    allocation des ports, fiche pré-créée et APPROUVÉE au registre. La fiche
    existe et est approuvée quand le job part : fin de l'orchestration
    retardée (le ``before_up`` entre build et ``up``) — le moteur, lui,
    n'appelle jamais le Hub.

    Retourne les valeurs NON secrètes de la requête du job
    (:func:`_install_values`). L'état de la fiche (« approuvée », « en
    attente », « rejetée ») est mémorisé dans ``run.states[slug]`` : sans
    jeton admin, rien n'est bloqué, l'app s'auto-enregistre « en attente ».

    ``parsed_url`` : URL git validée de la source (trace). Lève si aucun port
    n'est proposable : sans ``API_PORT``, le moteur ne pourrait pas sonder
    l'app — rien n'est soumis, et la fiche n'est pas créée.
    """
    con = run.con
    # Jeton admin résolu MAINTENANT que l'opérateur vient de confirmer : la
    # soumission suit immédiatement — une saisie de mot de passe à cet instant
    # surprendrait un opérateur parti. Sans mot de passe disponible : rien
    # n'est affiché ici, la pré-création préviendra.
    run.admin.token()
    con.print(f"[cyan]♢ « {escape(slug)} » : ops Hub (ports, fiche approuvée) pour "
              f"{escape(str(parsed_url))}…[/cyan]")
    values = _install_values(slug, _allocate_app_ports(slug), run.examples.get(slug) or {})
    # Fiche au registre : créée APPROUVÉE (l'auto-enregistrement la ferait
    # naître « en attente d'approbation »), ou approuvée si elle y est déjà en
    # attente. Jamais de création ni d'approbation sans jeton admin.
    run.states[slug], _approved_now = _hub_ensure_approved(
        con, run.admin, slug,
        payload=_install_sheet_payload(slug, values, run.examples.get(slug)))
    return values


def _install_request(slug: str, url: str, values: dict) -> dict:
    """La demande du job ``app`` d'installation : ``mode=install``, l'identité
    CONSTRUITE par la CLI (dossier neuf = slug, projet compose = slug en
    minuscules, source en HTTPS — décision du 07/12 : le moteur ne la résout
    pas, il en contrôle la forme) et les valeurs non secrètes des ops Hub."""
    return {"mode": "install",
            "identity": {"folder": slug, "compose_project": slug.lower(),
                         "remote_url": engine_git.normalize_git_url(url),
                         "app_slug": slug, "path": str(hub_state.APPS_DIR / slug)},
            "values": dict(values)}


def _job_failure(rc: int) -> tuple[str, int]:
    """(détail, code) d'un job qui n'a pas mis l'app en service — le suivi du
    job a déjà imprimé le verdict ou le refus du moteur : 4 moteur
    injoignable, 2 job non approuvé (confirmation, valeurs manquantes), 1
    échec (``rolled_back`` compris : une installation n'a pas de retour
    arrière, le moteur défait ce qu'il a créé)."""
    if rc == 4:
        return "moteur injoignable — rien n'a été installé", 4
    if rc == 2:
        return "job non approuvé — voir le message du moteur ci-dessus", 2
    return "échec du job — voir le verdict du moteur ci-dessus", 1


# États du certificat rendus par le JOB d'installation (``verdict.finalize.cert``)
# et leur libellé au résumé — mêmes mots que le constat local d'une app déjà
# installée ; ``unknown`` (app HTTP, certificat non émis) : « — ».
_FINALIZE_CERT_LABELS = {"ok": "CA du Hub", "self_signed": "auto-signé"}


def _install_show_finalize(con, res: _InstallResult, verdict: dict) -> None:
    """Affiche ce que le JOB a fait après la porte de santé (livraison 3,
    tâche 1 : relance de l'api puis du frontend pour le certificat de la CA du
    Hub, synchronisation du coffre), lu dans SON verdict — la CLI ne fait plus
    rien elle-même. Les avertissements du verdict sont affichés tels quels :
    l'app est installée, ce sont des points d'attention, pas des échecs. Un
    verdict sans ``finalize`` (démon ancien, transition) n'affiche rien que la
    CLI ne sache."""
    finalize = _section(verdict, "finalize")
    cert, coffre = str(finalize.get("cert") or ""), str(finalize.get("coffre") or "")
    res.cert = _FINALIZE_CERT_LABELS.get(cert, "")
    if cert == "ok":
        con.print("[green]✓ Certificat signé par la CA du Hub en service (ssl/server.crt), "
                  "nginx rechargé.[/green]")
    for item in _items(verdict, "warnings"):
        con.print(f"[yellow]⚠ {escape(_text_of(item, 'detail', 'message'))}[/yellow]")
    if coffre == "synced":
        con.print(f"[green]✓ Secrets de {escape(res.slug)} sauvegardés dans le coffre[/green]")
    elif coffre == "skipped":
        con.print(f"[cyan]ℹ Coffre non synchronisé (absent ou verrouillé) — créez-le ou "
                  f"déverrouillez-le dans ./hubctl → Coffre pour y sauvegarder les secrets "
                  f"de {escape(res.slug)}.[/cyan]")


def _install_after_verdict(run: _InstallRun, res: _InstallResult, dest: Path,
                           verdict: dict) -> None:
    """Étape de la CLI APRÈS le verdict réussi d'un job d'installation (le
    moteur a déplacé le clone dans `APPS/<slug>`, démarré l'app ET —
    livraison 3, tâche 1 — finalisé : certificat de la CA du Hub, coffre) :
    l'URL de l'app, et l'affichage de cette finalisation LUE dans le verdict.
    La CLI ne relance plus rien et ne touche plus au coffre : un seul chemin,
    le job. Lève si le dossier de l'app manque (moteur et CLI ne voient pas le
    même parc) : l'app n'est pas déclarée en service.
    """
    con = run.con
    if not dest.is_dir():
        raise RuntimeError(f"job réussi mais {dest} est absent")
    env = env_manager.read_env(dest / ".env")
    res.app_url = _app_url(env)
    res.ok, res.detail = True, "installée"
    _install_show_finalize(con, res, verdict)


def _install_present(run: _InstallRun, res: _InstallResult, dest: Path) -> _InstallResult:
    """L'app est déjà dans APPS/ : « déjà installée — ./hubctl update <slug> ».

    Rattrapage best-effort, SANS jamais de prompt (une saisie pour une app déjà
    installée serait une surprise) : une entrée encore « en attente » au registre
    est approuvée — c'est ce que promet le message final « ou relance avec
    HUBCTL_ADMIN_PASSWORD » — puis son certificat resynchronisé. Jamais de création.
    """
    con = run.con
    res.ok, res.detail = True, "déjà installée"
    con.print(f"[cyan]↻ « {escape(res.slug)} » déjà installée — ./hubctl update {escape(dest.name)}[/cyan]")
    res.app_url = _app_url(env_manager.read_env(dest / ".env"))
    if run.dry_run:
        return res
    cert = dest / "ssl" / "server.crt"
    if run.admin.token(allow_prompt=False):
        res.state, approved_now = _hub_ensure_approved(con, run.admin, res.slug, payload=None)
        # Une relance n'a de sens que si l'approbation vient d'avoir lieu : une
        # app approuvée et installée ne doit jamais être redémarrée pour rien.
        if approved_now and cert.exists():
            res.cert, api_ok = _restart_for_hub_cert(con, res.slug, dest, ca_pem=run.ca_pem())
            if not api_ok:
                res.ok, res.detail = False, ("l'api ne répond plus après la relance pour le "
                                             "certificat du Hub")
                return res
    if not res.cert and cert.exists():
        res.cert = _CERT_LABELS[_cert_state(cert, run.ca_pem())]
    return res


def _install_one(run: _InstallRun, url: str, slug: str, *, is_dependency: bool = False,
                 client: EngineClient | None = None) -> _InstallResult:
    """Installe UNE app PAR le moteur. Ne lève jamais.

    - déjà présente dans APPS/ → saut (rattrapage d'approbation seul), rc ok ;
    - source illisible (clone, gabarit non conforme), cycle, annulation,
      dépendance en échec → rien n'est soumis, l'app n'est PAS installée (le
      parc est intact : l'aperçu de la source vit hors du parc) ;
    - sinon : dépendances d'abord (chacune par son propre job), ops Hub, UN
      job ``app`` en mode ``install`` suivi jusqu'à son verdict — post-verdict
      compris (certificat de la CA du Hub, coffre : le travail du job depuis
      la livraison 3) ; la CLI affiche ce verdict. Un échec du job ne
      finalise rien : le moteur a défait l'installation.
    """
    con = run.con
    if slug in run.done:                      # déjà installée pendant cette commande
        return run.done[slug]
    res = _InstallResult(slug=slug, url=url, is_dependency=is_dependency)
    present = _installed_app_dir(slug)
    if present is not None:
        return _install_present(run, res, present)
    if run.dry_run:
        con.print(f"[dim](dry-run) ops Hub → job du moteur (clone → .env → build → up → "
                  "santé → certificat → coffre)[/dim]")
        res.ok, res.detail = True, "(simulé) serait installée"
        return res
    if run.halted:
        res.detail, res.exit_code = f"non tentée — {run.halted[0]}", run.halted[1]
        _install_fail(con, res, res.detail)
        return res
    if slug in run.failed:
        _install_fail(con, res, f"« {slug} » déjà en échec plus tôt dans cette commande")
        return res

    run.stack.append(slug)
    try:
        if not disk_guard(con):
            res.detail = "espace disque insuffisant"
            return res
        with _source_peek(con, slug, url) as source:
            if source is None:
                res.detail = "échec du clone"
                return res
            if not _validate_app_structure(con, source):
                res.detail = "structure template invalide"   # aperçu déjà retiré par la validation
                return res
            run.examples[slug] = env_manager.read_env(source / ".env.example")
            plan = _install_plan(run, res, source)
        # Une dépendance est couverte par le plan confirmé de l'app qui l'exige.
        confirmed = plan is not None and (is_dependency or _install_confirm(run, res, plan))
        if not confirmed:
            res.detail = res.detail or "installation annulée"
            res.exit_code = 1 if plan is None else 2
            con.print(f"[dim]Rien n'a été soumis — « {slug} » n'est pas installée.[/dim]")
            return res
        for dep_slug, dep_url, _note in plan:
            con.print()
            con.print(f"[bold cyan]▸ dépendance « {dep_slug} »[/bold cyan]")
            dep = _install_one(run, dep_url, dep_slug, is_dependency=True, client=client)
            run.record(dep)
            if not dep.ok:
                res.detail = f"dépendance « {dep_slug} » non installée ({dep.detail})"
                con.print(f"[red]✗ « {slug} » n'est pas installée : {escape(res.detail)}.[/red]")
                return res
        con.print(f"[bold]→ « {slug} » : ops Hub, puis job du moteur…[/bold]")
        values = _install_hub_ops(run, slug, url)
        res.state = run.states.get(slug, "")
        verdict: dict = {}          # ce que le job a fait, rendu par son verdict
        # Une dépendance est couverte par le plan confirmé de l'app qui l'exige
        # (ou par --yes) : son job montre son plan au moteur sans redemander.
        rc = submit_and_follow(
            con, client, kind="app", subject=slug,
            request=_install_request(slug, url, values), dry_run=False,
            yes=run.yes or is_dependency, render_plan=render_app_plan,
            on_verdict=verdict.update)
        if rc == 0:
            _install_after_verdict(run, res, hub_state.APPS_DIR / slug, verdict)
        else:
            res.detail, res.exit_code = _job_failure(rc)
            con.print(f"[red]✗ « {escape(slug)} » n'est pas installée : {escape(res.detail)}.[/red]")
            if res.exit_code in (2, 4):
                # sans moteur, ou avec un job resté en attente d'approbation
                # (le suivant serait refusé) : plus aucune cible n'est tentée
                run.halted = (res.detail, res.exit_code)
    except Exception as e:
        res.ok, res.detail = False, f"erreur : {e}"
        return res
    finally:
        run.stack.pop()
        if not res.ok:
            run.failed.add(slug)
    if res.ok:
        run.done[slug] = res
    return res


def _install_report(run: _InstallRun) -> None:
    """Résumé final : app, résultat, état au Hub, certificat, URL — puis le rappel
    de la CA racine du Hub et la conduite à tenir pour les apps en attente."""
    con = run.con
    con.print()
    table = Table(title="Installation d'applications — "
                  + ("simulation (dry-run)" if run.dry_run else "résultat"))
    table.add_column("App", style="bold")
    table.add_column("Résultat", style="bold")
    table.add_column("État au Hub")
    table.add_column("Certificat")
    table.add_column("URL")
    pending, echecs = [], []
    for r in run.results:
        if r.detail == "déjà installée":
            resultat = "[cyan]↻ déjà installée[/cyan]"
        elif run.dry_run:
            resultat = "[dim](dry-run) serait installée[/dim]"
        elif r.ok:
            resultat = "[green]✓ installée[/green]"
        elif r.detail == "installation annulée":
            resultat = "[yellow]— annulée[/yellow]"
        elif r.code == 2:
            resultat = "[yellow]— non approuvée[/yellow]"
        else:
            resultat = "[red]✗ échec[/red]"
            echecs.append(r)
        if r.state == "en attente":
            pending.append(r.slug)
        label = r.slug + (" (dépendance)" if r.is_dependency else "")
        table.add_row(escape(label), resultat, escape(r.state or "—"),
                      escape(r.cert or "—"), escape(r.app_url or "—"))
    con.print(table)
    for r in echecs:
        con.print(f"  [red]✗ {escape(r.slug)}[/red] — {escape(r.detail)}")
    if any(r.ok and r.app_url for r in run.results):
        host = _read_hub_env_value("HUB_HOST") or _detect_host_ip()
        api_port = _read_hub_env_value("HUB_API_PORT", "8000") or "8000"
        con.print(f"[bold]Certificat racine du Hub[/bold] (à installer sur les postes pour "
                  f"supprimer les avertissements navigateur) : http://{host}:{api_port}/api/pki/ca.crt")
    if pending:
        con.print()
        con.print(f"[yellow]⏳ En attente d'approbation : {escape(', '.join(pending))} — "
                  "approuve-la dans le Hub (badge « En attente »), ou relance avec "
                  "HUBCTL_ADMIN_PASSWORD.[/yellow]")
    en_service = sum(1 for r in run.results if r.ok)
    if run.dry_run:
        con.print(f"[dim](dry-run) rien n'a été exécuté — {en_service}/{len(run.results)} "
                  "app(s) seraient en service[/dim]")
    else:
        con.print(f"[bold]{en_service}/{len(run.results)} app(s) en service[/bold]")


def _install_rc(results: list[_InstallResult]) -> int:
    """Code de la commande : 4 si le moteur a été injoignable (rien n'a pu
    être installé tant qu'il l'était), 1 si un échec, 2 s'il ne reste que des
    refus de confirmation, 0 si toutes les apps demandées sont en service."""
    if not results:
        return 1
    for code in (4, 1, 2):
        if any(r.code == code for r in results):
            return code
    return 0


def action_app_install(console, targets, *, no_deps: bool = False, yes: bool = False,
                       dry_run: bool = False, prompt_password=None, confirm=None,
                       client: EngineClient | None = None) -> int:
    """`hubctl app install <url-git>…` — installe des apps du parc, en service,
    PAR le moteur de jobs (tâche 13, livraison 2 ; plus aucun déploiement
    in-process).

    Pour chaque URL git : lecture de la source (dépendances `depends.yaml`,
    installées d'abord — chacune par son propre job), confirmation du plan,
    ops Hub en un point (:func:`_install_hub_ops` : login admin, ports, fiche
    APPROUVÉE au registre — avant la soumission), UN job ``app`` en mode
    ``install`` suivi jusqu'à son verdict (clone, ``.env`` aux secrets générés
    par le moteur, build, démarrage, porte de santé, puis — verdict réussi
    seulement — certificat signé par la CA du Hub et coffre : cette
    finalisation est au job (livraison 3, tâche 1) ; la CLI affiche le
    verdict, elle n'agit plus après lui.

    `prompt_password` : callable de saisie masquée du mot de passe admin (TTY) ;
    `confirm` : callable de confirmation du plan (TTY). Sans mot de passe
    admin disponible (HUBCTL_ADMIN_PASSWORD, puis ADMIN_PASSWORD de
    HUB_base/.env), l'app s'auto-enregistre « en attente d'approbation ».
    `client` : client du moteur (``None`` : découvert et authentifié par
    :func:`engine_client.submit_and_follow`).

    Retourne 0 si toutes les apps demandées sont en service, 1 si au moins un
    échec (job ou Hub), 2 sur un refus de confirmation, 4 si le moteur est
    injoignable.
    """
    con = console or _console
    con.print("[bold cyan]📦 Installation d'application(s)[/bold cyan]")
    try:
        entries = _install_targets(list(targets or []))
    except ValueError as e:
        con.print(f"[red]✗ {escape(str(e))}[/red]")
        return 1
    if not entries:
        con.print("[dim]Aucune app à installer.[/dim]")
        return 0
    if not _install_precheck(con, dry_run=dry_run):
        return 1

    run = _InstallRun(con, no_deps=no_deps, yes=yes, dry_run=dry_run,
                      prompt_password=prompt_password, confirm=confirm)
    for url, slug in entries:
        con.print()
        con.print(f"[bold cyan]▸ {slug}[/bold cyan]")
        run.record(_install_one(run, url, slug, client=client))
    _install_report(run)
    return _install_rc(run.results)


def _ensure_jwt_keys(console=None, *, dry_run: bool = False) -> None:
    secrets_dir = hub_state.HUB_DIR / "secrets"
    priv = secrets_dir / "jwt_private_key.pem"
    pub = secrets_dir / "jwt_public_key.pem"
    if priv.exists() and pub.exists():
        return
    con = console or _console
    secrets_dir.mkdir(parents=True, exist_ok=True)
    con.print("[yellow]🔐 Clés JWT manquantes — génération…[/yellow]")
    if dry_run:
        con.print(f"[dim]$ openssl genrsa -out {priv} 4096 (dry-run)[/dim]")
        con.print(f"[dim]$ openssl rsa -in {priv} -pubout -out {pub} (dry-run)[/dim]")
        return
    rc = utils.run_shell(["openssl", "genrsa", "-out", str(priv), "4096"], console=con)
    if rc != 0:
        con.print("[red]✗ Échec génération clé privée JWT.[/red]")
        return
    rc = utils.run_shell(["openssl", "rsa", "-in", str(priv), "-pubout", "-out", str(pub)], console=con)
    if rc != 0:
        con.print("[red]✗ Échec génération clé publique JWT.[/red]")
        return
    utils.run_shell(["chmod", "600", str(priv)], console=con)
    con.print(f"[green]✓ Clés JWT générées dans {secrets_dir}[/green]")


def disk_guard(console=None) -> bool:
    con = console or _console
    d = hub_state.get_disk_usage()
    gb = d.free / 1024 ** 3
    if d.percent_free < 5:
        con.print(f"[red]⚠ Espace critique : {d.percent_free}% libre ({gb:.1f} Go). Abandon.[/red]")
        return False
    if d.percent_free < 15:
        con.print(f"[yellow]⚠ Espace faible : {d.percent_free}% libre ({gb:.1f} Go).[/yellow]")
    return True


def _git_previous_commit(path: Path, console=None) -> str | None:
    """Return current HEAD hash before update. None if not a git repo."""
    con = console or _console
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
        return None


def _is_healthy_body(text: str | None) -> bool:
    """True si le corps de réponse /api/health indique un statut sain.

    Parse réellement le JSON (et non une sous-chaîne littérale) afin de reconnaître
    `{"status": "healthy"}` (espaces après `:`, format json.dumps par défaut) qui
    échouait avec l'ancien test `'"status":"healthy"' in stdout` → faux négatif
    → rollbacks destructeurs sur une API pourtant saine.

    Les deux formats réels du parc sont acceptés :
    - `"healthy"` : template courant (HUB_base & apps alignées) ;
    - `"ok"` : apps Node d'ancien template (ex. mon-app) — leur
      /api/health répond `{"status":"ok", …}`. Même garde grossière que le
      template courant : la validation métier reste manuelle avant --prod.
    """
    if not text:
        return False
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return False
    return isinstance(data, dict) and data.get("status") in ("healthy", "ok")


def _health_check(target: str, console=None, timeout: int = 60, port_override: str | None = None) -> bool:
    """Wait for hub API to be healthy. Returns True if healthy within timeout.

    `target` : « hub » ou le slug d'une app (port API lu dans son .env).
    """
    con = console or _console
    # « Hub » pour le précheck, le nom de l'app sinon (update, app install).
    label = "Hub" if target == "hub" else f"« {escape(target)} »"
    # Port API : HUB_API_PORT du .env Hub (défaut 8000) pour target "hub",
    # sinon API_PORT de l'app cible.
    if port_override is not None:
        api_port = port_override
    else:
        api_port = "8000"
        try:
            if target == "hub":
                env_path = hub_state.HUB_DIR / ".env"
                if env_path.exists():
                    api_port = env_manager.read_env(env_path).get("HUB_API_PORT", api_port)
            else:
                app_env = hub_state.active_apps_dir() / target / ".env"
                if app_env.exists():
                    api_port = env_manager.read_env(app_env).get("API_PORT", api_port)
        except Exception:
            pass
    health_url = f"http://localhost:{api_port}/api/health"
    start = time.monotonic()
    deadline = start + timeout
    while time.monotonic() < deadline:
        try:
            result = subprocess.run(
                ["curl", "-sk", health_url],
                capture_output=True, text=True, timeout=5,
            )
            if _is_healthy_body(result.stdout):
                con.print(f"[green]✓ {label} healthy après {int(time.monotonic() - start)}s[/green]")
                return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
            # FileNotFoundError = curl absent ; on continue à réessayer jusqu'au timeout.
            pass
        time.sleep(3)
        con.print(f"  ... attente {int(time.monotonic() - start)}s/{timeout}s")
    con.print(f"[yellow]⚠ {label} pas healthy après {timeout}s[/yellow]")
    return False


def _git_head_sha(path: Path) -> str | None:
    """SHA du HEAD d'un dépôt, ou None si indisponible."""
    r = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                       capture_output=True, text=True, timeout=10)
    return r.stdout.strip() if r.returncode == 0 else None


def cleanup_orphan_tests(console=None) -> None:
    """Remove leftover -test docker-compose projects owned by hubctl.

    Ne nettoie QUE les projets {slug}-test où slug est le hub ou une app réelle
    (dans APPS/). Les projets -test étrangers (load-test,
    integration-test, etc.) sont préservés — la règle d'or du parc est
    « jamais docker compose down -v » hors de notre périmètre.
    """
    con = console or _console
    try:
        result = subprocess.run(
            ["docker", "compose", "ls", "--format", "json"],
            capture_output=True, text=True, timeout=10,
        )
        projects = json.loads(result.stdout) if result.stdout.strip() else []

        # Whitelist des projets test légitimes (hubctl-owned)
        valid_test_projects: set[str] = {"hub-test"}
        for lister in (hub_state.get_apps, hub_state.get_workshop_apps):
            try:
                for app in lister():
                    valid_test_projects.add(f"{app.name}-test")
            except Exception:
                pass

        for p in (projects if isinstance(projects, list) else []):
            name = p.get("Name", "")
            if name.endswith("-test") and name in valid_test_projects:
                con.print(f"[dim]Nettoyage instance orpheline : {name}[/dim]")
                subprocess.run(
                    ["docker", "compose", "-p", name, "down", "-v"],
                    capture_output=True, timeout=30,
                )
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError):
        pass


# ── Helpers d'idempotence (éviter de redémarrer/remettre à jour inutilement) ──


def _app_running(app_name: str) -> bool:
    """Vérifie si les conteneurs Docker de l'app tournent déjà."""
    norm = hub_state._norm(app_name)
    containers = hub_state._docker_api_containers()
    if norm in containers:
        state, _ = containers[norm]
        return state == "running"
    return False


def _hub_running() -> bool:
    """Vérifie si les services du Hub tournent déjà."""
    services = hub_state.get_hub_services()
    if not services:
        return False
    return all(s.state == "running" for s in services)


def _start_hub(console, *, dry_run: bool) -> bool:
    if _hub_running():
        console.print("[dim]✓ hub déjà démarré[/dim]")
        return True
    _ensure_jwt_keys(console, dry_run=dry_run)
    ensure_hub_env(console, dry_run=dry_run)
    rc = hub_make("up-prod", dry_run=dry_run, console=console)
    if rc == 0:
        _health_check("hub", console=console, timeout=60)
    return rc == 0


def _start_app(console, app_name: str, *, dry_run: bool, apps_dir: str | None = None) -> bool:
    if _app_running(app_name):
        console.print(f"[dim]✓ {app_name} déjà démarré[/dim]")
        return True
    rc = app_make(app_name, "up", dry_run=dry_run, console=console, apps_dir=apps_dir)
    if rc == 0:
        _health_check(app_name, console=console, timeout=30)
    return rc == 0


def action_start_all(console=None, *, target: str = "all", dry_run: bool = False) -> None:
    """Démarre le Hub et toutes les apps actives en parallèle.

    Args:
        target: ``\"all\"`` ou ``\"prod\"`` → apps de APPS_DIR + Hub.
                ``\"dev\"`` → ateliers (docker compose -p X-ws).
                En mode dev, les ateliers manquants sont automatiquement créés
                (clone DB + 2e instance Compose) avant le démarrage.
    """
    if target not in ("all", "prod", "dev"):
        raise ValueError(f"target doit être 'all', 'prod' ou 'dev' (reçu : {target!r})")

    con = console or _console

    if target == "dev":
        # ── Phase 1 : créer les ateliers manquants (clone DB + compose up) ──
        _ws_session_ports.clear()  # reset allocation pour cette session
        prod_apps = hub_state.get_apps()
        created, skipped, failed = 0, 0, 0
        for app in prod_apps:
            if _ws_exists(app.name):
                skipped += 1
                continue
            con.print(f"\n[bold]── {app.name} ──[/bold]")
            if _create_workshop(con, app.name, dry_run=dry_run):
                created += 1
            else:
                failed += 1
        if created or skipped or failed:
            con.print(f"\n[bold]Ateliers : {created} créé(s), {skipped} déjà présent(s), {failed} échec(s)[/bold]")

        # ── Phase 2 : démarrer les ateliers existants en parallèle ──
        # (ceux qui viennent d'être créés sont déjà démarrés par _create_workshop)
        workshop_slugs = [a.name for a in prod_apps if _ws_exists(a.name)]
        if dry_run and created > 0:
            # En dry-run, .workshop.env n'est pas écrit → _ws_exists retourne False.
            # Les ateliers créés ci-dessus ont déjà affiché leurs commandes "up -d".
            con.print(f"[dim]Phase 2 ignorée (dry-run) : les {created} atelier(s) ci-dessus ont déjà affiché leurs commandes.[/dim]")
            return
        if not workshop_slugs:
            con.print("[dim]Aucun atelier à démarrer.[/dim]")
            return

        from concurrent.futures import ThreadPoolExecutor, as_completed
        tasks: dict = {}
        with ThreadPoolExecutor(max_workers=max(1, len(workshop_slugs))) as pool:
            for app_slug in workshop_slugs:
                ws_slug = _ws_project(app_slug)
                con.print(f"[bold]→ Démarrage de « {ws_slug} »…[/bold]")
                tasks[pool.submit(_start_workshop, con, app_slug, dry_run=dry_run)] = ws_slug

            ok, fail = 0, 0
            for future in as_completed(tasks):
                name = tasks[future]
                try:
                    if future.result():
                        con.print(f"[green]✓ {name} démarré[/green]")
                        ok += 1
                    else:
                        con.print(f"[red]✗ {name} échoué[/red]")
                        fail += 1
                except Exception as e:
                    con.print(f"[red]✗ {name} erreur : {e}[/red]")
                    fail += 1
            con.print(f"[bold]{ok} succès, {fail} échec(s)[/bold]")
        return

    # ── Mode prod/all : démarrage classique ──
    apps = [a.name for a in hub_state.get_apps()]
    apps_dir = str(hub_state.APPS_DIR)

    if not apps:
        con.print("[dim]Aucune app active à démarrer.[/dim]")
        return

    from concurrent.futures import ThreadPoolExecutor, as_completed
    tasks: dict = {}
    with ThreadPoolExecutor(max_workers=max(1, len(apps) + 1)) as pool:
        con.print("[bold]→ Démarrage du Hub…[/bold]")
        tasks[pool.submit(_start_hub, con, dry_run=dry_run)] = "hub"

        for app_name in apps:
            con.print(f"[bold]→ Démarrage de « {app_name} »…[/bold]")
            tasks[pool.submit(_start_app, con, app_name, dry_run=dry_run, apps_dir=apps_dir)] = app_name

        ok, fail = 0, 0
        for future in as_completed(tasks):
            name = tasks[future]
            try:
                if future.result():
                    con.print(f"[green]✓ {name} démarré[/green]")
                    ok += 1
                else:
                    con.print(f"[red]✗ {name} échoué[/red]")
                    fail += 1
            except Exception as e:
                con.print(f"[red]✗ {name} erreur : {e}[/red]")
                fail += 1
        con.print(f"[bold]{ok} succès, {fail} échec(s)[/bold]")


def _stop_app(console, app_name: str, *, dry_run: bool, apps_dir: str | None = None) -> bool:
    if not _app_running(app_name):
        console.print(f"[dim]✓ {app_name} déjà arrêté[/dim]")
        return True
    rc = app_make(app_name, "down", dry_run=dry_run, console=console, apps_dir=apps_dir)
    return rc == 0


def _restart_stamp() -> Path:
    """Timbre posé par un `restart` réussi : la configuration en service est à jour.

    Une modification du `.env` qui ne change rien pour compose (commentaire,
    valeur identique) ne recrée aucun conteneur : sans ce repère, `doctor`
    continuait d'afficher « configuration non appliquée » juste APRÈS un
    restart (verdict VM 26/11/2026). Lu par `park_checks._last_restart_at`.
    """
    base = os.environ.get("HUBCTL_STATE_DIR") or str(Path.home() / ".config" / "hubctl")
    return Path(base) / "last_restart"


def action_restart(console=None, *, dry_run: bool = False) -> int:
    """Recharge la configuration et relance le Hub et les apps actives — par recreate.

    ``compose restart`` (``hub.sh restart``) relance les processus SANS relire
    le ``.env`` ; ``start prod`` est un no-op quand le Hub tourne déjà (et sans
    app dans ``APPS/``). Ici ``compose up -d`` recrée chaque service dont la
    configuration a changé — le Hub, puis les apps actives — les autres restent
    en place. Retourne 0 si le Hub est sain et toutes les apps relancées.
    """
    con = console or _console
    con.print("[bold]🔄 Rechargement de la configuration (recreate)…[/bold]")

    con.print("[bold]→ Hub[/bold]")
    if hub_make("up-prod", dry_run=dry_run, console=con) != 0:
        con.print("[red]✗ Le Hub n'a pas pu être relancé.[/red]")
        return 1
    if dry_run:
        con.print("[dim](dry-run) health check non exécuté[/dim]")
    elif not _health_check("hub", console=con, timeout=_health_timeout()):
        con.print("[red]✗ Le Hub ne répond pas après relance. Vérifiez `docker compose logs`.[/red]")
        return 1
    else:
        try:  # timbre pour doctor : jamais fatal
            stamp = _restart_stamp()
            stamp.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            stamp.touch()
        except OSError as e:
            con.print(f"[dim](timbre de restart non posé : {e})[/dim]")

    apps = [a.name for a in hub_state.get_apps()]
    failed = 0
    for app_name in apps:
        con.print(f"[bold]→ {app_name}[/bold]")
        if app_make(app_name, "up", dry_run=dry_run, console=con) == 0:
            con.print(f"[green]✓ {app_name} relancée[/green]")
        else:
            con.print(f"[red]✗ {app_name} : relance échouée[/red]")
            failed += 1

    if failed:
        con.print(f"[red]✗ {failed} app(s) en échec.[/red]")
        return 1
    con.print(f"[green]✓ Configuration rechargée : Hub + {len(apps)} app(s).[/green]")
    return 0


def action_stop_all(console=None, *, target: str = "all", dry_run: bool = False) -> None:
    """Arrête toutes les apps actives puis le Hub en parallèle.

    Args:
        target: ``\"all\"`` ou ``\"prod\"`` → apps de APPS_DIR puis Hub.
                ``\"dev\"`` → ateliers (docker compose -p X-ws down), sans le Hub.
    """
    if target not in ("all", "prod", "dev"):
        raise ValueError(f"target doit être 'all', 'prod' ou 'dev' (reçu : {target!r})")

    con = console or _console
    from concurrent.futures import ThreadPoolExecutor, as_completed

    if target == "dev":
        # Arrêter les ateliers via docker compose -p X-ws down
        workshop_slugs = [a.name for a in hub_state.get_apps() if _ws_exists(a.name)]
        if not workshop_slugs:
            con.print("[dim]Aucun atelier à arrêter.[/dim]")
            return

        tasks: dict = {}
        with ThreadPoolExecutor(max_workers=max(1, len(workshop_slugs))) as pool:
            for app_slug in workshop_slugs:
                ws_slug = _ws_project(app_slug)
                con.print(f"[bold]→ Arrêt de « {ws_slug} »…[/bold]")
                tasks[pool.submit(_stop_workshop, con, app_slug, dry_run=dry_run)] = ws_slug

            ok, fail = 0, 0
            for future in as_completed(tasks):
                name = tasks[future]
                try:
                    if future.result():
                        con.print(f"[green]✓ {name} arrêté[/green]")
                        ok += 1
                    else:
                        con.print(f"[red]✗ {name} échoué[/red]")
                        fail += 1
                except Exception as e:
                    con.print(f"[red]✗ {name} erreur : {e}[/red]")
                    fail += 1
            con.print(f"[bold]{ok} succès, {fail} échec(s)[/bold]")
        return

    # ── Mode prod/all : arrêt classique ──
    apps = [a.name for a in hub_state.get_apps()]
    apps_dir = str(hub_state.APPS_DIR)

    tasks: dict = {}
    with ThreadPoolExecutor(max_workers=max(1, len(apps) + 1)) as pool:
        for app_name in apps:
            con.print(f"[bold]→ Arrêt de « {app_name} »…[/bold]")
            tasks[pool.submit(_stop_app, con, app_name, dry_run=dry_run, apps_dir=apps_dir)] = app_name

        if not _hub_running():
            con.print("[dim]✓ hub déjà arrêté[/dim]")
        else:
            con.print("[bold]→ Arrêt du Hub…[/bold]")
            f_hub = pool.submit(hub_make, "down", dry_run=dry_run, console=con)
            tasks[f_hub] = "hub"

        ok, fail = 0, 0
        for future in as_completed(tasks):
            name = tasks[future]
            try:
                if name == "hub":
                    future.result()
                    con.print(f"[green]✓ hub arrêté[/green]")
                    ok += 1
                elif future.result():
                    con.print(f"[green]✓ {name} arrêté[/green]")
                    ok += 1
                else:
                    con.print(f"[red]✗ {name} échoué[/red]")
                    fail += 1
            except Exception as e:
                con.print(f"[red]✗ {name} erreur : {e}[/red]")
                fail += 1
        con.print(f"[bold]{ok} succès, {fail} échec(s)[/bold]")

    # F14 : purge des networks Docker orphelins (apps down depuis longtemps)
    # — sinon ils s'accumulent et saturent les pools d'adresses du daemon
    # (« invalid pool request: Pool overlaps » au prochain start d'app).
    if target in ("all", "prod") and network_prune():
        con.print("[dim]✓ réseaux Docker orphelins purgés[/dim]")


def ensure_hub_env(console=None, *, dry_run: bool = False) -> None:
    """Garantit APPS_HOST_PATH dans le .env du Hub (auto-réparation, zéro action).

    APPS_HOST_PATH est requis par le docker-compose.yml du Hub (montage APPS au
    même chemin hôte/conteneur — HUB_base 3.71.1+). Sur les serveurs installés
    avant, la clé est absente (ou vide) du .env : TOUTE interpolation compose
    échoue, y compris `docker compose down`. Appelée avant chaque invocation
    compose du Hub (update/start/cleanup/sync-db/vpn), l'écriture est
    persistante → même un `docker compose` lancé hors hubctl fonctionne ensuite.
    Une valeur existante non vide n'est jamais écrasée.
    """
    con = console or _console
    env_path = hub_state.HUB_DIR / ".env"
    current = env_manager.read_env(env_path).get("APPS_HOST_PATH", "").strip()
    if current:
        return  # déjà défini — valeur custom respectée
    apps_path = str(hub_state.APPS_DIR.resolve())
    if dry_run:
        con.print(f"[dim](dry-run) APPS_HOST_PATH={apps_path} serait ajouté à {env_path}[/dim]")
        return
    env_manager.write_env(env_path, {"APPS_HOST_PATH": apps_path})
    con.print(f"[green]✓ APPS_HOST_PATH ajouté au .env du Hub : {apps_path}[/green]")


# ── Mise à jour d'une app par le moteur (tâche 12, livraison 2) ─────────────


def _section(plan: dict, key: str) -> dict:
    """Section dict d'un plan, ``{}`` si absente ou d'un autre type."""
    value = plan.get(key)
    return value if isinstance(value, dict) else {}


def _items(plan: dict, key: str) -> list:
    """Section liste d'un plan, ``[]`` si absente ou d'un autre type."""
    value = plan.get(key)
    return list(value) if isinstance(value, (list, tuple)) else []


def _text_of(item: object, *keys: str) -> str:
    """Un élément du plan en texte : une chaîne telle quelle, un dict par la
    première de ses ``keys`` non vide, sinon sa forme littérale."""
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        for key in keys:
            if item.get(key):
                return str(item[key])
    return str(item)


def render_app_plan(plan: dict) -> str:
    """Le plan d'une mise à jour d'app tel que l'admin le juge — formateur
    pur (le texte, une ligne par élément), donné à
    :func:`engine_client.submit_and_follow` comme ``render_plan``.

    Versions de → à ; identité résolue par la CLI à la soumission
    (``plan["identity"]`` : dossier réel — signalé quand il diffère du
    slug —, projet compose, source) ; socle (``plan["socle"]`` : pin, résolu
    ou non) ; fusion du ``.env`` (``plan["env"]`` : clés ajoutées, retirées,
    obligatoires manquantes) ; étapes hôte ; et les avertissements que le
    moteur place dans ``plan["warnings"]``, affichés tels quels sous
    « Avertissements » — la CLI ne fait que les afficher. Toute section
    absente du plan est omise : un plan réduit ne lève jamais.
    """
    lines = [f"plan : {plan.get('subject') or '?'} — "
             f"{plan.get('from_version') or '?'} → "
             f"{plan.get('to_version') or '?'}"]
    identity = _section(plan, "identity")
    if identity:
        folder = str(identity.get("folder") or "")
        if folder:
            slug = str(identity.get("app_slug") or plan.get("subject") or "")
            divergent = (f" — le dossier diffère du slug « {slug} »"
                         if slug and folder != slug else "")
            lines.append(f"  dossier : APPS/{folder}{divergent}")
        if identity.get("compose_project"):
            lines.append(f"  projet compose : {identity['compose_project']}")
        if "remote_url" in identity:
            source = identity.get("remote_url")
            lines.append(f"  source : {source}" if source
                         else "  source : aucune (dépôt sans remote)")
    socle = _section(plan, "socle")
    if socle:
        pin = str(socle.get("pin") or "?")
        resolved = socle.get("resolved")
        lines.append(f"  socle : pin {pin}, "
                     + (f"résolu : {resolved}" if resolved else "non résolu"))
    env = _section(plan, "env")
    lines += [f"  .env ajouté : {key}" for key in env.get("added") or []]
    lines += [f"  .env retiré : {key}" for key in env.get("removed") or []]
    lines += [f"  .env obligatoire manquant : {key}"
              for key in env.get("missing_required") or []]
    lines += [f"  étape hôte : {_text_of(step, 'id')} — {_text_of(step, 'detail')}"
              for step in _items(plan, "host_steps")]
    warnings = _items(plan, "warnings")
    if warnings:
        lines.append("Avertissements :")
        lines += [f"  · {_text_of(item, 'detail', 'message')}"
                  for item in warnings]
    return "\n".join(lines)


def resolve_app_update_identity(slug: str) -> ident.AppIdentity:
    """Identité de l'app ``slug`` de CE parc, résolue par la CLI en lecture
    seule (décision du 07/12 : l'appelant résout, le moteur valide) — vrai
    dossier sous ``APPS/``, vrai projet compose, source en HTTPS ; lève
    :class:`ident.IdentityError` (``detail`` lisible, ``remedy``).

    Aucune écriture, aucun journal : ``log_path`` n'est pas donné."""
    return ident.resolve_app_identity(engine_proc.run, hub_state.PARC_ROOT, slug)


def app_update_request(identity: ident.AppIdentity) -> dict:
    """La demande du job ``app`` de mise à jour : ``mode=update`` et
    l'identité résolue — les clés partent au premier niveau du corps de
    POST /jobs, comme la route les lit."""
    return {"mode": "update", "identity": ident.identity_request(identity)}


WORKSHOP_REMEDY = ("fermez l'atelier avant de mettre à jour (hubctl atelier "
                   "--close-all, ou hubctl atelier <slug> --prod pour le "
                   "déployer en prod et le supprimer), puis relancez.")


def _show_identity_error(con, error: ident.IdentityError, slug: str) -> None:
    """Identité non résoluble : le détail lisible et le remède — aucun slug
    ni dossier n'est jamais deviné (spec §16)."""
    con.print(f"[red]✗ app « {escape(slug)} » non identifiée : "
              f"{escape(error.detail or error.reason)}[/red]")
    if error.remedy:
        con.print(f"    [yellow]remède : {escape(error.remedy)}[/yellow]")


def action_update_app_via_engine(console, slug: str, *, dry_run: bool = False,
                                 yes: bool = False, client=None,
                                 isatty=None) -> int:
    """``hubctl update app <slug>`` — mise à jour d'une app PAR le moteur
    (tâche 12, livraison 2 ; plus aucun chemin in-process).

    Résout l'identité de l'app (lecture seule) : une
    :class:`ident.IdentityError` devient un message avec son remède, retour
    1, RIEN de soumis. Un atelier actif (marqueur ``.workshop.env`` dans le
    dossier réel) est refusé AVANT soumission, retour 1, avec son remède.
    Sinon ``submit_and_follow(kind="app", subject=slug, request={"mode":
    "update", "identity": …})`` : plan d'app, confirmation ``[O/n]``,
    suivi du journal, codes 0/1/2/3/4 (voir :func:`submit_and_follow`).
    """
    con = console or _console
    try:
        identity = resolve_app_update_identity(slug)
    except ident.IdentityError as error:
        _show_identity_error(con, error, slug)
        return 1
    if (identity.path / ident.WORKSHOP_MARKER).exists():
        con.print(f"[red]✗ « {escape(slug)} » a un atelier actif "
                  f"({ident.WORKSHOP_MARKER} dans APPS/{escape(identity.folder)}) "
                  "— la mise à jour est refusée avant toute soumission.[/red]")
        con.print(f"    [yellow]remède : {WORKSHOP_REMEDY}[/yellow]")
        return 1
    return submit_and_follow(
        con, client, kind="app", subject=slug,
        request=app_update_request(identity), dry_run=dry_run, yes=yes,
        isatty=isatty, render_plan=render_app_plan)


# ── apps-scan : rapport d'adoption du parc (spec §16) ────────────────────────

# Libellé lisible de chaque raison pour laquelle le moteur ne peut pas gérer
# un dossier d'``APPS/`` (``AppScanEntry.reason`` : constantes de
# engine_identity, ou la raison d'une de ses IdentityError).
_SCAN_REASONS = {
    ident.REASON_NON_APP: "ni docker-compose.yml ni Makefile : pas une app",
    ident.REASON_NO_GIT: "pas de dépôt git (.git absent)",
    ident.REASON_NO_VERSION: "pas de fichier VERSION",
    ident.REASON_NO_MAKEFILE: "pas de Makefile",
    ident.REASON_NO_APP_SLUG: "APP_SLUG absent du .env",
    ident.REASON_DUPLICATE_SLUG: "APP_SLUG déclaré par plusieurs dossiers",
    "invalid_slug": "APP_SLUG n'est pas un simple nom de dossier",
}


def _scan_reason(reason: str | None) -> str:
    """Raison d'un dossier non géré, lisible — le code du scan suit."""
    label = _SCAN_REASONS.get(reason or "", "raison inconnue")
    return f"{label} ({reason or '?'})"


def _n(count: int, singular: str, plural: str) -> str:
    """``3 dossiers``, ``1 gérée``, ``2 gérées`` — compteur accordé."""
    return f"{count} {singular if count <= 1 else plural}"


def scan_park_apps() -> list[ident.AppScanEntry]:
    """Classement des dossiers de ``APPS/`` de CE parc (scan d'adoption) —
    en lecture seule, sans journal : les apps gérées avec leur identité
    résolue, les autres avec la raison de les reprendre à la main."""
    return ident.scan_apps(engine_proc.run, hub_state.PARC_ROOT)


def action_apps_scan(console=None) -> int:
    """``hubctl update apps-scan`` — rapport d'adoption du parc, en lecture
    seule (spec §16) : un dossier d'``APPS/`` par ligne — ``dossier | slug |
    projet compose | remote | atelier | arbre | état`` —, des compteurs, puis
    les apps « à reprendre à la main » avec leur raison.

    Retour toujours 0 : c'est un rapport — une app non gérée n'est pas une
    erreur de la commande, elle demande une correction manuelle.
    """
    con = console or _console
    entries = scan_park_apps()
    table = Table(title="Adoption du parc — APPS/")
    table.add_column("dossier", style="bold")
    table.add_column("slug")
    table.add_column("projet compose")
    # la source se replie, elle n'est jamais tronquée : c'est elle que
    # l'admin compare au dépôt attendu
    table.add_column("remote", overflow="fold")
    table.add_column("atelier")
    table.add_column("arbre")
    table.add_column("état")
    manual: list[str] = []
    workshops = dirty = 0
    for entry in entries:
        identity = entry.identity
        workshops += int(entry.workshop)
        dirty += int(bool(entry.dirty_tracked))
        if entry.managed:
            tree = "modifié" if entry.dirty_tracked else "propre"
            state = "gérée"
        else:
            tree = "—"           # le statut git n'est lu que pour une gérée
            state = "à reprendre à la main"
            manual.append(f"{entry.folder} — {_scan_reason(entry.reason)}")
        table.add_row(
            escape(entry.folder),
            escape(entry.slug or "—"),
            escape(identity.compose_project) if identity else "—",
            escape(identity.remote_url or "aucun") if identity else "—",
            "oui" if entry.workshop else "non",
            tree,
            state,
        )
    if entries:
        con.print(table)
    else:
        con.print("[yellow]Aucun dossier dans APPS/ — parc sans app "
                  "(clone neuf) ou racine du parc sans apps.[/yellow]")
    managed = sum(1 for entry in entries if entry.managed)
    con.print(f"{_n(len(entries), 'dossier', 'dossiers')} : "
              f"{_n(managed, 'gérée', 'gérées')}, "
              f"{len(manual)} à reprendre à la main, "
              f"{workshops} en atelier, "
              f"{dirty} à l'arbre modifié.")
    if manual:
        con.print("[bold]Apps à reprendre à la main (le moteur ne les met "
                  "pas à jour) :[/bold]")
        for line in manual:
            con.print(f"  · {escape(line)}")
    con.print("[dim]hubctl update app <slug> met à jour une app gérée ; "
              "les autres demandent une correction manuelle avant.[/dim]")
    return 0


def managed_app_slugs() -> list[str]:
    """Slugs des apps GÉRÉES du parc, dans l'ordre du scan d'adoption — les
    cibles du joker ``*``/``all`` (lecture seule, aucun journal)."""
    return [entry.identity.slug for entry in scan_park_apps()
            if entry.managed and entry.identity is not None]


def _update_app_slugs(targets: list[str]) -> tuple[bool, list[str]]:
    """``(joker demandé, slugs des apps à mettre à jour)`` : les cibles nommées
    (hors ``hub`` et du joker) dédupliquées, l'ordre conservé, puis — joker
    demandé — les slugs gérés du scan qui ne s'y trouvent pas encore."""
    explicit: list[str] = []
    for target in targets:
        if target not in ("hub", "*", "all") and target not in explicit:
            explicit.append(target)
    wildcard = any(target in ("*", "all") for target in targets)
    if wildcard:
        explicit += [slug for slug in managed_app_slugs() if slug not in explicit]
    return wildcard, explicit


def action_update(console=None, targets: list[str] | None = None, *,
                  dry_run: bool = False, yes: bool = False) -> int:
    """Mise à jour ciblée : hub, une ou plusieurs apps (slug), ou tout (« * »/« all »).

    Un seul chemin de code — le moteur de jobs : le Hub passe par
    `action_update_hub_via_engine` (UNE seule soumission, en premier,
    bloquant : en échec, les apps ne sont pas touchées — elles dépendent du
    Hub pour le M2M) ; toute autre cible est un slug d'app, confié à
    `action_update_app_via_engine` l'une après l'autre (le moteur est
    sériel). « * »/« all » : le Hub puis les apps GÉRÉES du scan d'adoption
    (livraison 2 : plus aucun chemin in-process, plus de pool parallèle).

    Les cibles nommées sont toutes vérifiées AVANT toute soumission (lecture
    seule) : une cible inconnue ne soumet rien, le Hub compris — message avec
    son remède, retour 1. Sans cible, lève ValueError (le CLI affiche l'usage
    sans rien exécuter : hub, app <slug>, apps-scan).

    Retourne le code du moteur pour la cible hub (0/1/2/3/4) et pour une
    app SEULE (même contrat : 3 = retour arrière) ; pour plusieurs apps, le
    nombre d'échecs — ou tel quel un code 2 (confirmation impossible) ou 4
    (moteur injoignable), qui arrêtent la série : leur cause ne s'améliore
    pas pour les apps suivantes.
    """
    con = console or _console
    if not targets:
        raise ValueError(
            'aucune cible fournie — usage : hubctl update hub | app <slug> | '
            'apps-scan | "*" (ou all)')
    wanted = [str(target) for target in targets]
    wildcard, slugs = _update_app_slugs(wanted)
    if wildcard and not slugs:
        con.print("[dim]Aucune app gérée à mettre à jour.[/dim]")

    # Les cibles nommées sont toutes vérifiées AVANT toute soumission (lecture
    # seule) : une faute de frappe ne laisse ni le Hub avancé seul, ni le
    # parc à moitié mis à jour.
    unknown: list[tuple[str, ident.IdentityError]] = []
    for target in dict.fromkeys(wanted):
        if target in ("hub", "*", "all"):
            continue
        try:
            resolve_app_update_identity(target)
        except ident.IdentityError as error:
            unknown.append((target, error))
    if unknown:
        for target, error in unknown:
            _show_identity_error(con, error, target)
        con.print("[red]✗ cible inconnue ou non identifiable : rien n'a été "
                  "soumis.[/red]")
        return 1

    if not disk_guard(con):
        return 1

    _ensure_jwt_keys(console, dry_run=dry_run)

    if "hub" in wanted or wildcard:
        # Le Hub est mis à jour PAR le moteur — la CLI soumet, affiche le
        # plan, approuve sur confirmation et suit le journal. Le joker
        # « * »/« all » le comprend toujours, en premier ; en échec, les
        # apps ne sont pas touchées (elles dépendent du Hub).
        engine_rc = action_update_hub_via_engine(con, dry_run=dry_run, yes=yes)
        if engine_rc != 0:
            if slugs:
                con.print("[red]✗ Hub en échec — apps non mises à jour "
                          "(elles dépendent du Hub).[/red]")
            return engine_rc
        if not slugs:
            return 0

    # Les apps passent par le moteur, l'une après l'autre (file série du
    # moteur : jamais de pool parallèle).
    failures = 0
    for slug in slugs:
        con.print(f"[bold]→ Mise à jour de « {escape(slug)} »…[/bold]")
        rc = action_update_app_via_engine(con, slug, dry_run=dry_run, yes=yes)
        if rc in (2, 4):
            # confirmation impossible ou moteur injoignable : la cause ne
            # s'améliore pas pour les apps suivantes — on s'arrête net.
            return rc
        if len(slugs) == 1:
            # Une cible app SEULE rend le code du moteur, comme ``update hub``
            # (décision du mainteneur, 08/12) : un retour arrière (3) doit se
            # distinguer d'un échec sec (1) pour le script d'un admin.
            return rc
        failures += int(rc != 0)
    return failures


def action_update_all(console=None, *, dry_run: bool = False) -> None:
    """(menu) Met à jour le Hub et toutes les apps actives : git pull + rebuild."""
    action_update(console, ["*"], dry_run=dry_run)


# ── rollback : retour manuel depuis le dernier point conservé (livraison 5) ──

# Le §13 du design, à l'octet près (contrainte globale du plan L5) : le texte
# de pertes accompagne la garde --confirm ET le run confirmé — la commande
# est destructive, l'admin la lit avant chaque soumission. {version} est la
# version cible (le « retour vers », miroir ``_rollback_target``) — le
# centre remplit X pareil (``rollbackConfirmText``, updates-model.js).
_ROLLBACK_LOSS_TEXT = (
    "la base et la configuration reviennent à l'état d'avant la mise à "
    "jour {version} ; ce qui a été écrit depuis est perdu ; "
    "indisponibilité ~1-2 min")
_ROLLBACK_VOLUMES_TEXT = (
    "les volumes (uploads/storage) ne sont pas restaurés.")
_ROLLBACK_NO_ORIGIN_TEXT = (
    "aucun point de restauration conservé pour {subject} — le point est "
    "créé par la prochaine mise à jour réussie et disparaît après un "
    "retour réussi")


def action_rollback(console, *, target: str, confirm: bool, yes: bool = False,
                    client=None, isatty=None) -> int:
    """``hubctl rollback {hub,<slug>} [--confirm] [--yes]`` — retour manuel
    d'un sujet depuis son DERNIER point de restauration conservé (livraison
    5, tâche 5) : la CLI réplique hors du Hub le chemin du centre
    (``POST /jobs kind=rollback`` + ``restore_of``) en lisant le JOURNAL du
    démon (``GET /jobs?compact=1``), jamais la table miroir.

    L'origine est le dernier job terminal du sujet, éligible s'il est une
    mise à jour réussie avec point conservé
    (:func:`engine_client.find_last_rollback_origin`, réplique exacte du
    ruling du centre) ; ``target="hub"`` nomme le sujet « hub » sans
    AUCUNE résolution d'app. Sans origine → refus nominal avec son remède
    (jamais un job qui meurt en 400/409). Sans ``--confirm`` : le texte §13
    (pertes, volumes non restaurés) et la consigne, sortie 2, AUCUN POST —
    pas d'autre prompt (ruling 4). Le résumé origine/cible/point s'affiche
    avant la soumission, ``dry_run``/``auto_approve`` partent toujours
    falsy (le moteur les refuse sur un retour, fix 6129a8b) ; le suivi est
    celui de :func:`submit_and_follow` (un retour n'attend jamais
    d'approbation). Après un verdict ``rolled_back`` : rappel du ruling
    L4-2 — le point d'origine reste conservé, un nouveau retour ne sera
    possible qu'après la prochaine mise à jour réussie.

    Retour : 0 retour réussi, 1 refus (identité, origine, garde de file,
    verdict ``rollback_failed`` — le verdict est affiché par le suivi et
    son remède est rappelé à sa suite), 2 sans ``--confirm``, 4 moteur
    injoignable.
    """
    con = console or _console
    if target == "hub":
        subject = "hub"                    # AUCUNE résolution d'app
    else:
        try:
            identity = resolve_app_update_identity(target)
        except ident.IdentityError as error:
            _show_identity_error(con, error, target)
            return 1
        subject = identity.slug     # le slug résolu (APP_SLUG déclaré)
    if client is None:
        # Même traitement que le début de submit_and_follow (L396-429) :
        # la découverte a lieu AVANT la lecture du journal, les mêmes
        # messages avec leur consigne, sortie 4.
        try:
            client = engine_client.connect()
        except engine_client.EngineUnreachable as error:
            con.print(f"✗ {error}")
            if engine_client.STATUS_REMEDY not in str(error):
                con.print(f"  consigne : {engine_client.STATUS_REMEDY}")
            return 4
        except engine_client.LegacyDaemonError as error:
            con.print(f"✗ {error}")
            if engine_client.RESTART_REMEDY not in str(error):
                con.print(f"  consigne : {engine_client.RESTART_REMEDY}")
            return 4
    try:
        jobs = client.list_jobs()
    except engine_client.EngineUnreachable as error:
        con.print(f"✗ {error}")
        return 4
    except engine_client.EngineError as error:
        con.print(f"✗ lecture du journal du démon impossible : {error}")
        return 1
    origin = engine_client.find_last_rollback_origin(jobs, subject)
    if origin is None:
        no_origin = _ROLLBACK_NO_ORIGIN_TEXT.format(subject=escape(subject))
        con.print(f"[red]✗ {no_origin}[/red]")
        return 1

    origin_id = str(origin.get("id") or "")
    versions = origin.get("versions")
    versions = versions if isinstance(versions, dict) else {}
    verdict = origin.get("verdict")
    verdict = verdict if isinstance(verdict, dict) else {}
    # La version cible du retour — fidèle au MIROIR (``_rollback_target``,
    # updates.py:626-636) : le « from » du champ versions d'abord, sinon le
    # from_version du verdict ; absente → « ? ». Le §13 et la garde
    # (« retour vers ») partagent CE calcul, comme la ligne « cible ».
    target_version = (str(versions.get("from") or "")
                      or str(verdict.get("from_version") or "") or "?")

    loss_lines = [
        _ROLLBACK_LOSS_TEXT.format(version=target_version),
        _ROLLBACK_VOLUMES_TEXT,
    ]
    if not confirm:
        # Garde --confirm (miroir du 409 du Hub, updates.py:706-710) : la
        # cible AVANT les pertes, puis la consigne — AUCUN POST /jobs (le
        # résumé complet — origine, point — n'apparaît qu'après --confirm).
        con.print(f"retour vers : {target_version}")
        for line in loss_lines:
            con.print(line)
        con.print("relancez avec --confirm pour confirmer.")
        return 2

    # Résumé avant soumission (ruling 4 : --confirm fait foi sans prompt
    # en plus, l'admin voit ce qui part et vers quelle version).
    con.print(f"[bold]retour manuel de « {escape(subject)} » :[/bold]")
    con.print(f"  origine : {origin_id} ({origin.get('kind') or '?'}, "
              f"{versions.get('from') or '?'} → {versions.get('to') or '?'}, "
              f"{origin.get('created_at') or '?'})")
    con.print(f"  cible : version d'origine {target_version}")
    con.print(f"  point de restauration : {origin.get('restore_point') or '?'}")
    for line in loss_lines:
        con.print(line)

    verdict_seen: dict = {}
    code = submit_and_follow(
        con, client, kind="rollback", subject=subject,
        request={"restore_of": origin_id},
        dry_run=False, yes=yes, isatty=isatty,
        on_verdict=verdict_seen.update,
        success_states=frozenset({"rolled_back"}))
    if code == 0:
        # Ruling L4-2 : le point d'origine est COPIÉ, jamais déplacé —
        # conservé après le retour, mais un nouveau retour attendra la
        # prochaine mise à jour réussie (elle le purgera).
        con.print("✓ point d'origine conservé — un nouveau retour ne sera "
                  "possible qu'après la prochaine mise à jour réussie.")
    elif verdict_seen.get("remedy"):
        # Le suivi n'imprime que le detail du verdict ; un retour qui a
        # échoué (``rollback_failed``) porte le remède du démon — procédure
        # manuelle, le point de restauration est conservé — imprimé à sa
        # suite, jamais doublon du rappel L4-2 ci-dessus (mutuellement
        # exclusifs : 0 vs ≠ 0).
        con.print(f"  [yellow]remède : "
                  f"{escape(str(verdict_seen['remedy']))}[/yellow]")
    return code


def action_doctor(console=None, *, fix: bool = False, assume_yes: bool = False,
                  parc_root: Path | None = None,
                  apps: list[str] | None = None) -> int:
    """Diagnostic des clones du parc (plan unification updates, Task 2).

    Rapport `problème → remède` sur le méta, HUB_base et les apps demandées
    (défaut : apps actives détectées). ``fix=True`` applique les remèdes sûrs
    via ``park_checks.apply_safe_fixes`` (confirmation interactive sauf
    ``assume_yes``). Retour : 0 = sain (ou réaligné), 1 = problèmes restants.
    """
    con = console or _console
    root = Path(parc_root) if parc_root else hub_state.PARC_ROOT
    if apps is None:
        apps_dir = hub_state.APPS_DIR
        apps = sorted(
            p.name for p in apps_dir.iterdir()
            if p.is_dir() and (p / ".git").exists()
        ) if apps_dir.is_dir() else []

    findings = park_checks.run_checks(root, apps)
    problems = [f for f in findings if not f.ok]

    for f in findings:
        if f.info:
            # constat d'information (park_checks.Finding.info) : ℹ neutre —
            # un vrai constat (« mise à jour disponible »), ni sain ni problème
            mark = "[cyan]ℹ[/cyan]"
        else:
            mark = "[green]✓[/green]" if f.ok else "[red]✗[/red]"
        line = f"{mark} {f.check} — {f.detail}"
        if not f.ok and f.remedy:
            line += f"\n    [yellow]remède : {f.remedy}[/yellow]"
        con.print(line)

    if not problems:
        con.print("[green]✓ parc sain[/green]")
        return 0

    if fix:
        applied = park_checks.apply_safe_fixes(
            problems, root, assume_yes=assume_yes, console=con)
        con.print(f"[bold]{applied} remède(s) appliqué(s)[/bold]")
        remaining = [f for f in park_checks.run_checks(root, apps) if not f.ok]
        if remaining:
            con.print(f"[red]✗ {len(remaining)} problème(s) restant(s)[/red]")
            for f in remaining:
                con.print(f"  [red]✗ {f.check} — {f.detail}[/red]"
                          + (f"\n    [yellow]remède : {f.remedy}[/yellow]"
                             if f.remedy else ""))
            return 1
        con.print("[green]✓ parc sain après correction[/green]")
        return 0

    con.print(f"[red]✗ {len(problems)} problème(s) — lancez `hubctl doctor --fix` "
              "ou appliquez les remèdes ci-dessus[/red]")
    return 1


def action_uninstall(console=None, *, assume_yes: bool = False,
                     force: bool = False, levels: list[str] | None = None,
                     parc_root: Path | None = None,
                     dry_run: bool = False) -> int:
    """Désinstallation de la dette système de l'installation (plan
    uninstall-clean, Task 2) : unités systemd, état ``~/.config/hubctl/``,
    marker shell — par niveaux confirmés, JAMAIS les volumes/DB docker.

    Affiche l'inventaire puis délègue à ``uninstall.run_uninstall`` (garde
    conteneurs Hub actifs → refus sauf ``--force`` ; ``--yes`` court-circuite
    les confirmations mais PAS les gardes ; ``--dry-run`` global : rien
    n'est exécuté). Unités/état surchargeables par ``HUBCTL_UNITS_DIR`` /
    ``HUBCTL_STATE_DIR``. Retour : 0 = fait / rien à faire / dry-run ;
    1 = refus de garde ou échec d'exécution.
    """
    from hubctl_cli import uninstall as uninstall_mod

    con = console or _console
    root = Path(parc_root) if parc_root else hub_state.PARC_ROOT

    inv = uninstall_mod.inventory()
    con.print("[bold]Inventaire de la dette système hubctl :[/bold]")
    con.print(f"  unités systemd : "
              + (", ".join(inv["units"]) if inv["units"] else "aucune"))
    state_txt = ("présent" if inv["state_dir_exists"] else "absent")
    if inv["state_dir_exists"]:
        state_txt += f" ({inv['state_files']} fichier(s))"
    con.print(f"  état ~/.config/hubctl : {state_txt}")
    con.print(f"  marker shell (~/.bashrc) : "
              + ("présent" if inv["bashrc_marker"] else "absent"))
    con.print(f"  ~/.config/poulidor : "
              + ("présent" if inv["poulidor_dir"] else "absent"))
    if dry_run:
        con.print("[yellow]--dry-run : les commandes sont générées mais rien "
                  "n'est exécuté.[/yellow]")

    # U2 (sonde unique) : l'inventaire AFFICHÉ est réutilisé par la garde —
    # run_uninstall ne re-sonde pas ``docker ps`` une deuxième fois.
    result = uninstall_mod.run_uninstall(root, levels=levels,
                                         assume_yes=assume_yes, force=force,
                                         dry_run=dry_run, inventory=inv)
    if "refused" in result:
        con.print(f"[red]✗ Refusé : {result['refused']}[/red]")
        return 1

    failed = False
    cancelled = False
    for level in ("units", "state", "shell"):
        if level not in result:
            continue
        entry = result[level]
        if entry.get("failed"):
            failed = True
            icon = "[red]✗[/red]"
        elif entry.get("cancelled"):
            cancelled = True
            icon = "[yellow]•[/yellow]"
        else:
            icon = "[green]✓[/green]" if entry["applied"] else "[yellow]•[/yellow]"
        con.print(f"{icon} {level} : {entry['detail']}")
        for cmd in entry["cmds"]:
            con.print(f"    [dim]$ {' '.join(cmd)}[/dim]")
    if dry_run:
        con.print("[dim]dry-run terminé — relance sans --dry-run pour "
                  "appliquer.[/dim]")
    return 1 if (failed or cancelled) else 0


def action_repair(console=None, *, assume_yes: bool = False,
                  parc_root: Path | None = None,
                  apps: list[str] | None = None,
                  dry_run: bool = False) -> int:
    """Auto-réparation one-shot du parc (plan auto-repair, Task 3).

    Checks doctor → les remèdes **auto-safe** sont appliqués et journalisés
    par ``repair_engine.run_repair`` (pull fast-forward des apps propres,
    branches mergées d'HUB_base, submodules/méta en déploiement) ; le reste
    est rapporté sans être touché : ``⚠`` pending (needs-approval, remède
    textuel pour un humain) et ``ℹ`` manual/différé. ``--dry-run`` (option
    globale, passée par le dispatch) : tout est différé, rien n'est appliqué,
    l'état disque n'est pas modifié.

    Retour : 0 = sain ou réparé sans pending ; 1 = pending, échec du cycle
    (lock occupé compris) ou cycle REFUSÉ (un job du moteur est actif —
    bonus ruling 07/12). Apps par défaut : clones détectés sous
    ``<parc>/APPS`` (même motif que ``action_doctor``).
    """
    con = console or _console
    root = Path(parc_root) if parc_root else hub_state.PARC_ROOT
    if apps is None:
        apps_dir = root / "APPS"
        apps = sorted(
            p.name for p in apps_dir.iterdir()
            if p.is_dir() and (p / ".git").exists()
        ) if apps_dir.is_dir() else []

    summary = repair_engine.run_repair(root, assume_yes=assume_yes,
                                       apps=apps, dry_run=dry_run)
    state = summary.get("state")

    if state == "busy":
        con.print("[red]✗ une autre réparation est en cours (lock occupé) — "
                  "pas de nouvelle tentative[/red]")
        return 1
    if state == "refused":
        # Bonus ruling 07/12 : un cycle n'est JAMAIS parallèle à un job du
        # moteur — refus explicite, code non nul.
        con.print(f"[red]✗ {summary.get('reason') or 'cycle refusé'}[/red]")
        con.print("[yellow]  relancez `hubctl repair` une fois la mise à "
                  "jour terminée (état du moteur : `hubctl update "
                  "--serve` /journal).[/yellow]")
        return 1
    if state == "failed":
        con.print(f"[red]✗ cycle de réparation en échec : "
                  f"{summary.get('error', 'erreur inconnue')}[/red]")
        return 1

    if dry_run:
        con.print("[bold]--dry-run : rien n'est appliqué, état non modifié[/bold]")

    for r in summary.get("results", []):
        target = r.get("app") or r.get("kind") or "?"
        if r["status"] == "applied":
            con.print(f"[green]✓ {escape(target)} — appliqué : "
                      f"{escape(r.get('reason') or '')}[/green]")
        elif r["status"] == "deferred":
            con.print(f"[cyan]ℹ {escape(target)} — différé : "
                      f"{escape(r.get('reason') or '')}[/cyan]")
        else:
            con.print(f"[red]✗ {escape(target)} — échec : "
                      f"{escape(r.get('reason') or '')}[/red]")

    for p in summary.get("pending", []):
        line = (f"[yellow]⚠ {escape(p['check'])} — "
                f"{escape(p['detail'])}[/yellow]")
        if p.get("remedy"):
            line += (f"\n    [yellow]remède (validation humaine) : "
                     f"{escape(p['remedy'])}[/yellow]")
        con.print(line)

    for m in summary.get("manual", []):
        con.print(f"[cyan]ℹ {escape(m['check'])} — {escape(m['detail'])}[/cyan]")

    counters = summary.get("counters", {})
    con.print(f"[bold]{counters.get('applied', 0)} réparé(s), "
              f"{counters.get('pending', 0)} en attente de validation, "
              f"{counters.get('deferred', 0) + counters.get('manual', 0)} "
              "informatif(s)/différé(s)[/bold]")

    if dry_run:
        con.print("[green]✓ simulation terminée[/green]")
        return 0
    if counters.get("pending"):
        con.print("[yellow]⚠ des remèdes attendent une validation humaine — "
                  "`hubctl doctor` pour le détail, /repair/apply côté Hub "
                  "pour appliquer un remède[/yellow]")
        return 1
    con.print("[green]✓ parc sain ou réparé, rien en attente[/green]")
    return 0


# ── Workshop (ateliers Docker Compose -p) ──
# L'atelier tourne dans APPS/X via un 2e projet docker compose (-p X-ws)
# Docker Compose du même dossier APPS/X/ avec un project name différent
# (-p X-ws) et des variables d'environnement override (APP_SLUG, ports).
# L'existence d'un atelier est matérialisée par un fichier .workshop.env
# dans APPS/X/, qui contient les overrides (slug, ports).

# Plages atelier volontairement écartées de la prod pour éviter tout conflit
# (y compris ports HTTPS = FRONTEND_PORT + 1 qui montent jusque 4700 en prod).
_WS_API_PORT_START = 10000
_WS_API_PORT_END = 10499
_WS_FE_PORT_START = 5200
_WS_FE_PORT_END = 5699

# Pool de subnets atelier (/24) — disjoint des plages prod usuelles (10.42/10.44/10.90…),
# la vérification d'overlap reste le vrai garde-fou.
_WS_SUBNET_BASE = "10.210"      # → 10.210.0.0/24 … 10.210.63.0/24 (_WS_SUBNET_COUNT=64)
_WS_SUBNET_COUNT = 64           # 64 ateliers simultanés max, largement suffisant

# Ports alloués pendant la session courante (pour dry-run où les .workshop.env
# ne sont pas écrits sur disque, il faut tracker en mémoire).
_ws_session_ports: set[int] = set()


def _ws_project(app_slug: str) -> str:
    """Nom du projet Docker Compose pour l'atelier : {slug}-ws.

    Slugifié entièrement (lowercase + underscores→tirets) : les noms de
    projet/volume/conteneur Docker n'acceptent ni majuscules ni underscores
    interdits, et l'APP_SLUG atelier doit rester IDENTIQUE au slug
    enregistré auprès du Hub (qui normalise en tirets) — sinon la
    résolution des rôles utilisateur JWT ne matche plus (app « sans rôle »).
    """
    return f"{app_slug}-ws".lower().replace("_", "-")


def _ws_env_path(app_slug: str) -> Path:
    """Chemin du fichier de config atelier : APPS/X/.workshop.env."""
    return hub_state.APPS_DIR / app_slug / ".workshop.env"


def _ws_exists(app_slug: str) -> bool:
    """True si l'atelier existe (fichier .workshop.env présent)."""
    return _ws_env_path(app_slug).exists()


def _ws_read_env(app_slug: str) -> dict[str, str]:
    """Lit la config atelier depuis .workshop.env. Retourne {} si inexistant."""
    return env_manager.read_env(_ws_env_path(app_slug))


# ── Overrides par app (.workshop.overrides.env, optionnel) ──
# Fichier dotenv committé par l'app : elle y épingle les variables que compose
# interpolerait sinon depuis son .env PROD (ex. ports host métier
# ${PHILIA_NG_PORT:-42690}) — sans ça l'atelier retombe sur les ports prod →
# conflit avec la prod qui tourne → restart loop (bug « Task 0 »).
# MÊME RÈGLE que l'implémentation Hub : parité stricte des deux côtés du
# contrat. hubctl n'écrit JAMAIS ce fichier.
_WS_OVERRIDES_FILENAME = ".workshop.overrides.env"

# Clés réservées au contrat .workshop.env (état interne hubctl, 8 clés) :
# présentes dans les overrides → ignorées + warning, jamais bloquant.
_WS_RESERVED_KEYS = frozenset({
    "APP_SLUG", "API_PORT", "FRONTEND_PORT", "FRONTEND_HTTPS_PORT",
    "HTTPS_ENABLED", "WS_REF", "WS_COMMIT", "APP_SUBNET",
})


def _ws_overrides_path(app_slug: str) -> Path:
    """Chemin du fichier d'overrides par app : APPS/X/.workshop.overrides.env
    (dérivé de _ws_env_path : même répertoire)."""
    return _ws_env_path(app_slug).with_name(_WS_OVERRIDES_FILENAME)


def _ws_override_env(app_slug: str) -> dict[str, str]:
    """Lit les overrides atelier par app (.workshop.overrides.env, optionnel).

    Fichier absent → {} (no-op strict, comportement identique). Clés
    réservées (contrat .workshop.env) ignorées avec warning — hubctl n'écrit
    jamais ces clés dans les overrides. Fichier illisible → warning + ignore.
    """
    path = _ws_overrides_path(app_slug)
    if not path.exists():
        return {}
    try:
        raw = env_manager.read_env(path)
    except OSError as e:
        _console.print(f"[yellow]⚠ {path.name} illisible ({e}) — overrides atelier ignorés.[/yellow]")
        return {}
    overrides: dict[str, str] = {}
    for key, value in raw.items():
        if key in _WS_RESERVED_KEYS:
            _console.print(f"[yellow]⚠ {path.name} : clé réservée « {key} » ignorée "
                           f"(contrat .workshop.env).[/yellow]")
            continue
        overrides[key] = value
    return overrides


def _ws_merge_env(app_slug: str, ws: dict[str, str]) -> dict[str, str]:
    """Env du subprocess docker compose -p X-ws — helper commun à tous les
    appels compose du projet -ws (create/maj/ship/start/stop/remove).

    Précédence (faible → forte) : allowlist docker (_compose_base_env)
    < overrides app (.workshop.overrides.env) < contrat .workshop.env
    (les 8 clés gagnent toujours).
    """
    env = _compose_base_env()
    env.update(_ws_override_env(app_slug))
    env.update(ws)
    return env


# Clés d'environnement transmises aux sous-processus docker compose atelier
# (accès docker + locales). Parité HUB_base 3.47.3 (_COMPOSE_ENV_ALLOWLIST) :
# ne JAMAIS fusionner os.environ entier — certaines clés du hub partagent leur
# nom avec des clés des apps mais avec un AUTRE sens (ex. HUB_HTTPS_ENABLED :
# hub = « le hub sert du HTTPS » ≠ app = « joindre l'API hub en HTTPS »).
# Une clé exportée dans le shell hôte écraserait le .env de l'app via
# l'interpolation ${VAR:-défaut} du compose → app en « Mode dégradé ».
_COMPOSE_ENV_ALLOWLIST = (
    "PATH", "HOME", "TZ", "LANG", "LC_ALL",
    "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_API_VERSION",
    "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH",
)


def _compose_base_env() -> dict[str, str]:
    """Env minimal (allowlist) pour les sous-processus docker compose."""
    return {k: os.environ[k] for k in _COMPOSE_ENV_ALLOWLIST if k in os.environ}


def _ws_compose_env(app_slug: str) -> dict[str, str] | None:
    """Construit l'environnement pour docker compose -p X-ws.

    Allowlist (accès docker) + overrides app + .workshop.env via _ws_merge_env
    (précédence : allowlist < overrides < .workshop.env, la source de vérité).
    Le .env de prod est lu par Docker Compose lui-même. L'environnement du
    shell hôte n'est volontairement PAS transmis
    (cf. _COMPOSE_ENV_ALLOWLIST — incident 2026-09, parité hub-api 3.47.3).
    Retourne None si l'atelier n'existe pas.
    """
    ws = _ws_read_env(app_slug)
    if not ws:
        return None
    return _ws_merge_env(app_slug, ws)


def _ws_compose_files(app_dir, ws_env):
    """Liste des fichiers -f du compose atelier : docker-compose.yml + https.yml
    si HTTPS actif et que le checkout l'embarque (spec 2026-09-19 : atelier = miroir
    prod ; sans l'override, le :80 en 301 rendrait l'atelier inaccessible)."""
    files = [str(app_dir / "docker-compose.yml")]
    enabled = str((ws_env or {}).get("HTTPS_ENABLED", "true")).strip().lower()
    if enabled == "true" and (app_dir / "docker-compose.https.yml").exists():
        files.append(str(app_dir / "docker-compose.https.yml"))
    return files


def _ws_used_ports() -> set[int]:
    """Ports déjà utilisés par les ateliers existants."""
    used: set[int] = set()
    for app in hub_state.get_apps():
        if _ws_exists(app.name):
            ws = _ws_read_env(app.name)
            for key in ("API_PORT", "FRONTEND_PORT", "FRONTEND_HTTPS_PORT"):
                val = ws.get(key)
                if val:
                    try:
                        used.add(int(val))
                    except ValueError:
                        pass
    return used


def _ws_used_subnets() -> set[str] | None:
    """Subnets déjà pris : tous les réseaux docker existants + APP_SUBNET des ateliers.

    Retourne None si l'état docker est inconnu (network ls/inspect en échec,
    timeout, JSON invalide) : l'appelant doit alors REFUSER d'allouer —
    les APP_SUBNET des ateliers seuls ne suffisent pas, allouer à l'aveugle
    produirait un « Pool overlaps » au `up`.
    """
    used: set[str] = set()
    try:
        ids = subprocess.run(["docker", "network", "ls", "-q"],
                             capture_output=True, text=True, timeout=10)
        if ids.returncode != 0:
            return None
        if ids.stdout.strip():
            nets = subprocess.run(
                ["docker", "network", "inspect", *ids.stdout.split()],
                capture_output=True, text=True, timeout=15)
            if nets.returncode != 0:
                return None
            if nets.stdout.strip():
                for net in json.loads(nets.stdout):
                    # Config peut être None (réseaux host/none) : la clé existe
                    # avec la valeur None, le default de .get ne s'applique pas.
                    for cfg in (net.get("IPAM", {}).get("Config") or []):
                        s = cfg.get("Subnet")
                        if s:
                            used.add(s)
    except (subprocess.TimeoutExpired, FileNotFoundError, json.JSONDecodeError, ValueError):
        return None
    for app in hub_state.get_apps():
        if _ws_exists(app.name):
            s = _ws_read_env(app.name).get("APP_SUBNET")
            if s:
                used.add(s)
    return used


def _find_free_subnet(used_cidrs: set[str]) -> str | None:
    """Premier /24 libre du pool atelier (aucun overlap avec les CIDR existants)."""
    taken = []
    for c in used_cidrs:
        c = c.strip()
        if not c:
            continue
        try:
            taken.append(ipaddress.ip_network(c, strict=False))
        except ValueError:
            # CIDR malformé : ignoré individuellement — il ne doit pas masquer
            # les CIDR valides (sinon allocation en overlap possible).
            continue
    for i in range(_WS_SUBNET_COUNT):
        cand = ipaddress.ip_network(f"{_WS_SUBNET_BASE}.{i}.0/24")
        if not any(cand.overlaps(t) for t in taken):
            return str(cand)
    return None


# ── Helpers git du cycle atelier (--maj / --prod) ──
# L'atelier et la prod partagent le working tree APPS/X/ : toute opération git
# est donc tracée (WS_REF/WS_COMMIT dans .workshop.env) et réversible
# (_ws_git_restore), avec exigence d'un working tree propre en pré-check.


def _ws_git_state(app_dir: Path) -> dict:
    """État git de APPS/X pour le cycle atelier.

    Retourne {"ok": bool, "branch": str | None, "head": str | None}.
    ok=False si APPS/X n'est pas un repo git ou n'a pas de remote ``origin``
    (cas dégénéré : --maj/--prod refusés, atelier marqué WS_REF=n/a).
    """
    def _git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(app_dir), *args],
                              capture_output=True, text=True, timeout=15)
    try:
        if _git("rev-parse", "--git-dir").returncode != 0:
            return {"ok": False, "branch": None, "head": None}
        if _git("remote", "get-url", "origin").returncode != 0:
            return {"ok": False, "branch": None, "head": None}
        head = _git("rev-parse", "HEAD").stdout.strip() or None
        branch = _git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or None
        return {"ok": True, "branch": branch, "head": head}
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {"ok": False, "branch": None, "head": None}


# ── Résolution du volume DB (datadir PostgreSQL) ────────────────────────────
# Les composes du parc nomment le volume DB de façons variées (naming compose
# par défaut `<projet>_<clé>`, `name:` explicite, convention historique
# `<slug>-postgres-data`). Pour que le clone DB soit réellement consommé par
# le projet atelier, on résout les noms réels au lieu de les deviner.

# Points de montage reconnus comme datadir PostgreSQL (image officielle ; les
# variants récents incluent la version dans le chemin, ex. /var/lib/postgresql/18).
_PGDATA_MARKERS = ("/var/lib/postgresql",)


def _resolve_compose_db_volume(app_dir: Path, files: list, project: str,
                               env: dict | None) -> str | None:
    """Nom du volume montant le datadir PostgreSQL dans un projet compose résolu.

    Lit `docker compose config --format json` et retourne le premier named
    volume monté sous /var/lib/postgresql : `name` explicite s'il existe,
    sinon le naming compose par défaut `<projet>_<clé>`. None si la résolution
    échoue (l'appelant garde son fallback historique).
    """
    cmd: list[str] = ["docker", "compose", "-p", project]
    for f in files:
        cmd += ["-f", str(f)]
    cmd += ["config", "--format", "json"]
    try:
        st = subprocess.run(cmd, cwd=str(app_dir), env=env,
                            capture_output=True, text=True, timeout=30)
        if st.returncode != 0 or not isinstance(st.stdout, str):
            return None
        cfg = json.loads(st.stdout or "{}")
        for svc in (cfg.get("services") or {}).values():
            for vol in (svc.get("volumes") or []):
                if vol.get("type") == "bind":
                    continue
                target = vol.get("target") or ""
                if not target.startswith(_PGDATA_MARKERS):
                    continue
                key = vol.get("source")
                if not key:
                    continue
                vdef = (cfg.get("volumes") or {}).get(key) or {}
                return vdef.get("name") or f"{project}_{key}"
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError, ValueError):
        return None
    return None


def _resolve_running_db_volume(container_name: str) -> str | None:
    """Nom du volume montant le datadir PostgreSQL d'un conteneur en cours.

    Retourne None si le conteneur est absent ou ne monte pas de datadir
    (l'appelant garde son fallback historique).
    """
    try:
        st = subprocess.run(
            ["docker", "inspect", "-f",
             "{{range .Mounts}}{{.Type}}|{{.Name}}|{{.Destination}}\n{{end}}",
             container_name],
            capture_output=True, text=True, timeout=15)
        if st.returncode != 0 or not isinstance(st.stdout, str):
            return None
        for line in st.stdout.splitlines():
            parts = line.split("|", 2)
            if len(parts) != 3:
                continue
            mtype, name, dest = parts
            if mtype == "volume" and dest.startswith(_PGDATA_MARKERS):
                return name
    except (subprocess.TimeoutExpired, OSError):
        return None
    return None


def _ws_worktree_clean(app_dir: Path) -> bool:
    """True si le working tree est propre ET sans commits locaux non poussés.

    Exigé avant --maj/--prod : l'atelier et la prod partagent APPS/X/,
    un pull/checkout ne doit jamais écraser ou fusionner du travail local.
    ``.workshop.env`` est l'état interne de hubctl (non suivi dans les dépôts
    du parc réel) : il ne rend pas le tree sale.
    """
    try:
        st = subprocess.run(["git", "-C", str(app_dir), "status", "--porcelain"],
                            capture_output=True, text=True, timeout=15)
        dirty = [line for line in st.stdout.splitlines()
                 if line[3:] != ".workshop.env"]
        if st.returncode != 0 or dirty:
            return False
        ahead = subprocess.run(["git", "-C", str(app_dir), "log", "--oneline", "@{u}..HEAD"],
                               capture_output=True, text=True, timeout=15)
        if ahead.returncode != 0:
            # Pas d'upstream tracking → repli sur origin/<branche courante> ;
            # si ce ref n'existe pas non plus, on refuse l'opération
            # (fail-closed : jamais de fail-open, un commit non poussé ne
            # doit pas pouvoir être écrasé par un pull/checkout d'atelier).
            branch = subprocess.run(
                ["git", "-C", str(app_dir), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True, text=True, timeout=15)
            if branch.returncode != 0:
                return False
            ahead = subprocess.run(
                ["git", "-C", str(app_dir), "log", "--oneline",
                 f"origin/{branch.stdout.strip()}..HEAD"],
                capture_output=True, text=True, timeout=15)
            if ahead.returncode != 0:
                return False
        if ahead.stdout.strip():
            return False
        return True
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def _ws_resolve_ref(app_dir: Path, ref: str) -> str | None:
    """Résout un ref demandé en commit sha (après fetch).

    "main" → origin/main uniquement. Autre branche → origin/<branche> puis
    <branche> locale. Un tag est résolu par son nom (auto-follow au fetch).
    """
    candidates = [f"origin/{ref}"] if ref == "main" else [f"origin/{ref}", ref]
    for cand in candidates:
        r = subprocess.run(["git", "-C", str(app_dir), "rev-parse", "--verify", cand],
                           capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            return r.stdout.strip()
    return None


def _ws_git_restore(console, app_dir: Path, prev_branch: str | None,
                    prev_commit: str | None, *, dry_run: bool) -> None:
    """Restaure l'état git d'avant opération (rollback / refus de garde-fou).

    Si une branche était checkoutée, on y revient (le working tree était propre,
    sans commits d'avance : la branche pointe sur prev_commit). Sinon (detached),
    on re-checkout prev_commit.
    """
    con = console or _console
    if not prev_commit:
        return
    target = prev_branch if (prev_branch and prev_branch != "HEAD") else prev_commit
    con.print(f"[bold]→ Rollback git : {target} @ {prev_commit[:8]}[/bold]")
    utils.run_shell(["git", "-C", str(app_dir), "checkout", "--quiet", target],
                    dry_run=dry_run, console=con, timeout=30)
    if prev_branch and prev_branch != "HEAD":
        utils.run_shell(["git", "-C", str(app_dir), "reset", "--hard", prev_commit],
                        dry_run=dry_run, console=con, timeout=30)


def _update_workshop(console, app_slug: str, ref: str = "main", *, dry_run: bool = False) -> bool:
    """Met à jour l'atelier : fetch + checkout du ref + rebuild du projet -ws.

    Le clone de DB rejoue les migrations au boot — chemin réel de montée de
    version testé sans toucher à la prod. Retourne True si l'atelier est à
    jour sur <ref> après l'appel (y compris « déjà à jour »).
    """
    con = console or _console
    ws_slug = _ws_project(app_slug)
    app_dir = hub_state.APPS_DIR / app_slug
    ws_env = _ws_read_env(app_slug)

    # ── Pré-checks ──
    if not ws_env:
        con.print(f"[red]✗ Atelier « {ws_slug} » inexistant — créez-le d'abord : ./hubctl atelier {app_slug}[/red]")
        return False
    if not hub_state.check_docker():
        con.print("[red]✗ Docker inaccessible.[/red]")
        return False
    git_state = _ws_git_state(app_dir)
    if not git_state["ok"]:
        con.print(f"[red]✗ {app_dir} n'est pas un repo git avec remote origin — mise à jour d'atelier impossible.[/red]")
        return False
    if ws_env.get("WS_REF", "n/a") == "n/a":
        con.print("[red]✗ Atelier créé sans support git (WS_REF=n/a) — supprimez et recréez l'atelier.[/red]")
        return False
    if not _ws_worktree_clean(app_dir):
        con.print(f"[red]✗ Working tree de {app_dir} sale (modifications locales ou commits non poussés) — commit/push ou stash avant --maj.[/red]")
        return False

    prev_commit = git_state["head"]
    prev_branch = git_state["branch"]

    try:
        # 1-2. FETCH + résolution du ref demandé
        con.print(f"[bold]→ Récupération du code ({ref})…[/bold]")
        rc = utils.run_shell(["git", "-C", str(app_dir), "fetch", "--quiet", "origin", "--tags"],
                             dry_run=dry_run, console=con, timeout=60)
        if rc != 0:
            con.print("[red]✗ git fetch échoué (remote accessible ?).[/red]")
            return False
        target_commit = _ws_resolve_ref(app_dir, ref) if not dry_run else ws_env.get("WS_COMMIT", "dryrun")
        if not dry_run and target_commit is None:
            con.print(f"[red]✗ Réf « {ref} » introuvable (essayée : origin/{ref}, {ref}).[/red]")
            return False

        # Idempotence : même ref, même commit déjà testé → rien à faire
        if not dry_run and ref == ws_env.get("WS_REF") and target_commit == ws_env.get("WS_COMMIT"):
            con.print(f"[green]✓ Atelier déjà à jour sur {ref} @ {target_commit[:8]}.[/green]")
            return True

        # Aperçu du delta testé
        if prev_commit:
            delta = subprocess.run(
                ["git", "-C", str(app_dir), "log", "--oneline", f"{prev_commit}..{target_commit}"],
                capture_output=True, text=True, timeout=15)
            for line in (delta.stdout.strip().splitlines() if delta.returncode == 0 else [])[:10]:
                con.print(f"[dim]  {line}[/dim]")

        # 3. CHECKOUT du commit cible (detached : on teste un état exact)
        rc = utils.run_shell(["git", "-C", str(app_dir), "checkout", "--quiet", target_commit],
                             dry_run=dry_run, console=con, timeout=30)
        if rc != 0:
            con.print(f"[red]✗ checkout {target_commit[:8]} échoué.[/red]")
            return False

        # 4. BUILD avec APP_VERSION injectée depuis le VERSION du tree
        #    (hubctl bypass make sync-env → sans ça, l'atelier afficherait
        #     la version périmée du .env prod)
        compose_env = _ws_compose_env(app_slug) or _ws_merge_env(app_slug, {})
        version_file = app_dir / "VERSION"
        if version_file.exists():
            compose_env["APP_VERSION"] = version_file.read_text().strip()
        files = _ws_compose_files(app_dir, ws_env)
        con.print(f"[bold]→ Build {ws_slug} sur {ref} @ {target_commit[:8]}…[/bold]")
        rc = utils.run_shell(
            ["docker", "compose", "-p", ws_slug]
            + sum([["-f", f] for f in files], [])
            + ["build"],
            cwd=str(app_dir), dry_run=dry_run, console=con, timeout=600, env=compose_env)
        if rc != 0:
            return _ws_update_rollback(con, app_slug, prev_branch, prev_commit,
                                       reason="Build échoué", dry_run=dry_run)

        # 5. UP (les migrations rejouent sur le volume cloné au boot)
        rc = utils.run_shell(
            ["docker", "compose", "-p", ws_slug]
            + sum([["-f", f] for f in files], [])
            + ["up", "-d"],
            cwd=str(app_dir), dry_run=dry_run, console=con, timeout=60, env=compose_env)
        if rc != 0:
            return _ws_update_rollback(con, app_slug, prev_branch, prev_commit,
                                       reason="up échoué", dry_run=dry_run)

        # 6. HEALTH
        con.print(f"[bold]→ Santé atelier (port {ws_env.get('API_PORT')}, timeout 60s)…[/bold]")
        healthy = True if dry_run else _health_check(
            ws_env.get("APP_SLUG", ws_slug), console=con, timeout=60,
            port_override=ws_env.get("API_PORT"))
        if not healthy:
            return _ws_update_rollback(con, app_slug, prev_branch, prev_commit,
                                       reason="Health échoué", dry_run=dry_run)

        # 7. PERSIST + retour propre sur la branche si ref == main
        if not dry_run:
            env_manager.write_env(_ws_env_path(app_slug),
                                  {"WS_REF": ref, "WS_COMMIT": target_commit})
            if ref == "main":
                utils.run_shell(["git", "-C", str(app_dir), "checkout", "--quiet", "main"],
                                dry_run=False, console=con, timeout=30)
                utils.run_shell(["git", "-C", str(app_dir), "reset", "--hard", target_commit],
                                dry_run=False, console=con, timeout=30)
        prod_version = env_manager.read_env(app_dir / ".env").get("APP_VERSION", "?")
        tested_version = compose_env.get("APP_VERSION", "?")
        con.print(f"[green]✓ Atelier « {ws_slug} » à jour : {ref} @ {target_commit[:8]} — testé {tested_version} (prod : {prod_version})[/green]")
        con.print("[dim]  La DB du clone a rejoué les migrations — validez l'app sur les ports atelier.[/dim]")
        return True
    except KeyboardInterrupt:
        con.print("\n[yellow]⚠ Interrompu — rollback git best-effort.[/yellow]")
        _ws_update_rollback(con, app_slug, prev_branch, prev_commit,
                            reason="Interrompu", dry_run=dry_run)
        return False


def _ws_update_rollback(console, app_slug: str, prev_branch: str | None,
                        prev_commit: str | None, *, reason: str, dry_run: bool) -> bool:
    """Rollback d'un --maj échoué : git restauré + rebuild atelier best-effort."""
    con = console or _console
    app_dir = hub_state.APPS_DIR / app_slug
    con.print(f"[red]✗ {reason}. ROLLBACK git.[/red]")
    _ws_git_restore(con, app_dir, prev_branch, prev_commit, dry_run=dry_run)
    if not dry_run:
        compose_env = _ws_compose_env(app_slug) or _ws_merge_env(app_slug, {})
        ws_env = _ws_read_env(app_slug)
        files = _ws_compose_files(app_dir, ws_env)
        version_file = app_dir / "VERSION"
        if version_file.exists():
            compose_env["APP_VERSION"] = version_file.read_text().strip()
        utils.run_shell(
            ["docker", "compose", "-p", _ws_project(app_slug)]
            + sum([["-f", f] for f in files], [])
            + ["build"],
            cwd=str(app_dir), dry_run=False, console=con, timeout=600, env=compose_env)
        utils.run_shell(
            ["docker", "compose", "-p", _ws_project(app_slug)]
            + sum([["-f", f] for f in files], [])
            + ["up", "-d"],
            cwd=str(app_dir), dry_run=False, console=con, timeout=60, env=compose_env)
    con.print("[yellow]⚠ DB du clone possiblement migrée — pour repartir d'un clone propre : ./hubctl atelier "
              f"{app_slug} (supprimer) puis recréer.[/yellow]")
    return False


def _ship_workshop(console, app_slug: str, *, dry_run: bool = False,
                   oui: bool = False) -> bool:
    """Déploie origin/main en prod après validation atelier, puis supprime l'atelier.

    Garde-fous : l'atelier doit être sain, avoir testé « main », et origin/main
    ne doit pas avoir avancé depuis le test (HEAD == WS_COMMIT après sync).
    En cas d'échec prod : rollback (atelier conservé pour diagnostic).
    """
    con = console or _console
    ws_slug = _ws_project(app_slug)
    app_dir = hub_state.APPS_DIR / app_slug
    ws_env = _ws_read_env(app_slug)

    # ── Pré-checks ──
    if not ws_env:
        con.print(f"[red]✗ Atelier « {ws_slug} » inexistant — créez-le d'abord : ./hubctl atelier {app_slug}[/red]")
        return False
    if not hub_state.check_docker():
        con.print("[red]✗ Docker inaccessible.[/red]")
        return False
    git_state = _ws_git_state(app_dir)
    if not git_state["ok"]:
        con.print(f"[red]✗ {app_dir} n'est pas un repo git avec remote origin — ship impossible.[/red]")
        return False
    ws_ref = ws_env.get("WS_REF", "n/a")
    ws_commit = ws_env.get("WS_COMMIT", "")
    if ws_ref != "main" or not ws_commit:
        con.print(f"[red]✗ L'atelier teste « {ws_ref} » — le ship déploie uniquement origin/main.[/red]")
        con.print(f"[dim]  Mergez vers main (release-on-main : bump + CHANGELOG), puis : "
                  f"./hubctl atelier {app_slug} --maj && ./hubctl atelier {app_slug} --prod[/dim]")
        return False
    if not _ws_worktree_clean(app_dir):
        con.print(f"[red]✗ Working tree de {app_dir} sale — commit/push ou stash avant --prod.[/red]")
        return False
    con.print("[bold]→ Santé atelier avant ship…[/bold]")
    healthy = True if dry_run else _health_check(
        ws_env.get("APP_SLUG", ws_slug), console=con, timeout=30,
        port_override=ws_env.get("API_PORT"))
    if not healthy:
        con.print("[red]✗ L'atelier n'est pas sain — on ne déploie pas. Diagnostiquez puis relancez.[/red]")
        return False

    prev_commit = git_state["head"]
    prev_branch = git_state["branch"]
    prev_version = env_manager.read_env(app_dir / ".env").get("APP_VERSION", "?")

    try:
        # 2. SYNC sur origin/main
        con.print("[bold]→ Synchronisation sur origin/main…[/bold]")
        for git_cmd in (["fetch", "--quiet", "origin"],
                        ["checkout", "--quiet", "main"],
                        ["reset", "--hard", "origin/main"]):
            rc = utils.run_shell(["git", "-C", str(app_dir), *git_cmd],
                                 dry_run=dry_run, console=con, timeout=60)
            if rc != 0:
                con.print(f"[red]✗ git {' '.join(git_cmd)} échoué.[/red]")
                _ws_git_restore(con, app_dir, prev_branch, prev_commit, dry_run=dry_run)
                return False

        # 3. Garde-fou commit : la prod reçoit EXACTEMENT le commit testé
        head = ws_commit if dry_run else _git_previous_commit(app_dir)
        if head != ws_commit:
            con.print(f"[red]✗ main a avancé depuis le test atelier (testé {ws_commit[:8]}, main {str(head)[:8]}).[/red]")
            con.print(f"[dim]  Relancez ./hubctl atelier {app_slug} --maj puis revalidez avant --prod.[/dim]")
            _ws_git_restore(con, app_dir, prev_branch, prev_commit, dry_run=dry_run)
            return False

        # 4-5. BUILD + UP prod (via make : sync-env injecte APP_VERSION)
        con.print(f"[bold]→ Build prod « {app_slug} » (main @ {ws_commit[:8]})…[/bold]")
        rc = app_make(app_slug, "build", dry_run=dry_run, console=con, timeout=600)
        if rc != 0:
            return _ship_rollback(con, app_slug, prev_branch, prev_commit,
                                  reason="Build prod échoué", dry_run=dry_run)
        con.print(f"[bold]→ Démarrage prod « {app_slug} »…[/bold]")
        rc = app_make(app_slug, "up", dry_run=dry_run, console=con, timeout=120)
        if rc != 0:
            return _ship_rollback(con, app_slug, prev_branch, prev_commit,
                                  reason="up prod échoué", dry_run=dry_run)

        # 6. HEALTH prod
        con.print("[bold]→ Santé prod (timeout 60s)…[/bold]")
        healthy = True if dry_run else _health_check(app_slug, console=con, timeout=60)
        if not healthy:
            return _ship_rollback(con, app_slug, prev_branch, prev_commit,
                                  reason="Health prod échoué", dry_run=dry_run)

        # 7. CLEANUP atelier (down -v + garde anti-zombie + purge registre —
        #    seul usage légitime de -v)
        con.print(f"[bold]→ Suppression de l'atelier « {ws_slug} » (ports + disque libérés)…[/bold]")
        removed = _remove_workshop(con, app_slug, dry_run=dry_run)

        # 8. BILAN — déploiement prod réussi ≠ cleanup réussi : jamais un
        #    « ✓ Atelier supprimé » trompeur (anti-goal « suppression
        #    silencieusement partielle », design §5).
        version_file = app_dir / "VERSION"
        new_version = version_file.read_text().strip() if version_file.exists() else "?"
        con.print(f"[green]✓ Prod « {app_slug} » déployée : {prev_version} → {new_version} (main @ {ws_commit[:8]}).[/green]")
        if not removed:
            con.print("[red]✗ suppression d'atelier incomplète — atelier conservé pour "
                      "diagnostic.[/red]")
            con.print("[dim]  Diagnostiquez le blocage (docker ps -a) puis relancez la "
                      "suppression ; `--close-all` compte déjà les échecs.[/dim]")
            return False
        con.print(f"[green]✓ Atelier « {ws_slug} » supprimé.[/green]")
        # Atelier groupé (Task 5) : la racine shipée referme le groupe monté
        # par l'opération (satellites encore actifs), bilan manifeste.
        _after_remove_bookkeeping(con, app_slug, dry_run=dry_run, oui=oui)
        return True
    except KeyboardInterrupt:
        con.print("\n[yellow]⚠ Interrompu — rollback prod best-effort.[/yellow]")
        _ship_rollback(con, app_slug, prev_branch, prev_commit,
                       reason="Interrompu", dry_run=dry_run)
        return False


def _ship_rollback(console, app_slug: str, prev_branch: str | None,
                   prev_commit: str | None, *, reason: str, dry_run: bool) -> bool:
    """Rollback d'un --prod échoué : git restauré + rebuild prod best-effort.

    L'atelier est TOUJOURS conservé (diagnostic / nouvelle tentative).
    """
    con = console or _console
    app_dir = hub_state.APPS_DIR / app_slug
    con.print(f"[red]✗ {reason}. ROLLBACK prod (atelier conservé).[/red]")
    _ws_git_restore(con, app_dir, prev_branch, prev_commit, dry_run=dry_run)
    if not dry_run:
        app_make(app_slug, "build", dry_run=False, console=con, timeout=600)
        app_make(app_slug, "up", dry_run=False, console=con, timeout=120)
        _health_check(app_slug, console=con, timeout=60)
    con.print("[yellow]⚠ Atelier conservé pour diagnostic — retentez --prod ou diagnostiquez dessus.[/yellow]")
    return False


def _create_workshop(console, app_slug: str, *, dry_run: bool = False) -> bool:
    """Crée l'atelier d'une app : clone DB + 2e instance Docker Compose.

    Pas de copytree : on lance ``docker compose -p X-ws`` avec des variables
    d'environnement override depuis le même dossier ``APPS/X/``.
    Retourne True si la création a réussi, False sinon.
    """
    con = console or _console

    app_dir = hub_state.APPS_DIR / app_slug
    compose_file = app_dir / "docker-compose.yml"
    ws_slug = _ws_project(app_slug)

    if not app_dir.exists():
        con.print(f"[red]✗ Source introuvable : {app_dir}[/red]")
        return False
    if not compose_file.exists():
        con.print(f"[red]✗ docker-compose.yml introuvable dans {app_dir}[/red]")
        return False
    if _ws_exists(app_slug):
        con.print(f"[dim]  Atelier « {ws_slug} » déjà existant.[/dim]")
        return False

    git_state = _ws_git_state(app_dir)

    con.print(f"[bold]→ Création de l'atelier « {ws_slug} »…[/bold]")

    # ── Purge idempotente d'un éventuel fantôme registre — FAIL-HARD ──
    # Un atelier recyclé doit TOUJOURS obtenir une inscription fraîche
    # (credentials M2M neufs) : la fiche {slug}-ws au registre est purgée
    # AVANT tout allocation/up. Tout verdict non-ok refuse la création
    # (même philosophie que l'allocation subnet fail-hard) : créer sans
    # registre propre reproduirait l'incident du 28/11/2026 (réinscription
    # 401 en boucle, flood d'audit). Dry-run : aucun effet de bord (pas de
    # DELETE réel), le garde s'appliquera à la création effective.
    if not dry_run:
        purged, verdict = _ws_purge_registry(ws_slug, console=con)
        if not purged:
            if verdict == "403-whitelist":
                con.print(f"[red]✗ Purge du fantôme registre « {ws_slug} » refusée (403) : "
                          "la whitelist Hub (APP_WHITELIST_NETWORKS) ne couvre pas "
                          "l'appel hubctl depuis l'hôte.[/red]")
            elif verdict == "404-hub-ancien":
                con.print(f"[red]✗ Hub trop ancien : endpoint de purge absent, mettre à "
                          "jour HUB_base.[/red]")
            else:
                con.print(f"[red]✗ Hub injoignable — purge du fantôme registre "
                          f"« {ws_slug} » impossible ({verdict}).[/red]")
            con.print("[dim]  Création annulée : un atelier n'est créé que sur un registre "
                      "propre (sinon : inscription fantôme, réinscription 401 en "
                      "boucle).[/dim]")
            return False

    try:
        # 1. Allouer des ports libres pour l'atelier
        prod_env = env_manager.read_env(app_dir / ".env")
        prod_api = int(prod_env.get("API_PORT", "9000"))
        prod_fe = int(prod_env.get("FRONTEND_PORT", "4200"))
        used = _ws_used_ports() | _ws_session_ports | {prod_api, prod_fe}

        ws_api = _find_free_port(_WS_API_PORT_START, _WS_API_PORT_END, used)
        ws_fe = _find_free_port(_WS_FE_PORT_START, _WS_FE_PORT_END, used | ({ws_api} if ws_api else set()))
        if not ws_api or not ws_fe:
            con.print("[red]✗ Plus de ports libres pour l'atelier.[/red]")
            return False

        # Tracker les ports alloués (pour dry-run et allocations consécutives)
        _ws_session_ports.update({ws_api, ws_fe, ws_fe + 1})

        # Subnet dédié GARANTI (fail-hard) : les apps template récent épinglent
        # APP_SUBNET (mandatory) dans docker-compose.yml — sans override,
        # l'atelier réutilise le subnet prod interpolé depuis .env →
        # « Pool overlaps » quand la prod tourne. Politique : un atelier est
        # créé SUR un subnet dédié disjoint du pool 10.210.x, ou n'est pas
        # créé — jamais de repli sur le subnet prod.
        used_subnets = _ws_used_subnets()
        if used_subnets is None:
            con.print("[red]✗ Impossible d'inspecter les réseaux Docker — création annulée "
                      "(on n'alloue jamais un subnet à l'aveugle).[/red]")
            con.print("[dim]  Vérifiez : docker network ls[/dim]")
            return False
        ws_subnet = _find_free_subnet(used_subnets)
        if not ws_subnet:
            con.print("[red]✗ Plus de subnet libre dans le pool atelier "
                      "(10.210.0.0/24 … 10.210.63.0/24) — création annulée.[/red]")
            con.print("[dim]  Un réseau étranger squatte probablement le pool : "
                      "docker network inspect $(docker network ls -q) | grep -B2 10.210[/dim]")
            return False

        ws_config = {
            "APP_SLUG": ws_slug,
            "API_PORT": str(ws_api),
            "FRONTEND_PORT": str(ws_fe),
            "FRONTEND_HTTPS_PORT": str(ws_fe + 1),
            "HTTPS_ENABLED": "true",   # spec 2026-09-19 : atelier = miroir prod
            # Tracing du code testé en atelier (cycle --maj/--prod)
            "WS_REF": git_state["branch"] if git_state["ok"] else "n/a",
            "WS_COMMIT": git_state["head"] if git_state["ok"] else "n/a",
            # Subnet dédié — TOUJOURS écrit (parité voie UI workshop_service)
            "APP_SUBNET": ws_subnet,
        }

        # Warning apps legacy : compose sans épinglage APP_SUBNET → le réseau
        # atelier recevra un subnet dynamique Docker (non contrôlé par le pool).
        if not any(
            "APP_SUBNET" in (Path(f).read_text(encoding="utf-8", errors="replace")
                             if Path(f).exists() else "")
            for f in _ws_compose_files(app_dir, ws_config)
        ):
            con.print("[yellow]⚠ compose sans APP_SUBNET : le réseau atelier recevra un subnet "
                      "dynamique Docker (non contrôlé) — migration template recommandée.[/yellow]")

        # 2. Écrire .workshop.env
        env_path = _ws_env_path(app_slug)
        subnet_info = f", subnet {ws_subnet}"
        con.print(f"[bold]→ Config atelier : ports {ws_api}/{ws_fe}{subnet_info}[/bold]")
        if not dry_run:
            env_manager.write_env(env_path, ws_config)

        # 3. Cloner le volume DB
        # Résolution des volumes RÉELS (les composes du parc nomment le volume
        # DB de façons variées) :
        # - source : datadir PostgreSQL du conteneur prod en cours
        #   (APP_SLUG-postgres) — la prod tourne par définition au moment
        #   d'une création d'atelier ;
        # - cible : datadir PostgreSQL du projet -ws, résolu depuis la config
        #   compose (naming par défaut <projet>_<clé> ou name explicite) →
        #   le `up` montera exactement ce volume et consommera le clone.
        # Fallbacks : convention historique <slug>-postgres-data (comportement
        # antérieur à la résolution).
        files = _ws_compose_files(app_dir, ws_config)
        # Env du subprocess compose : même règle que partout (_ws_merge_env,
        # allowlist < overrides < contrat 8 clés). C'est le create qui produit
        # le conflit de ports métier sinon (l'app bindant ${BIZ_PORT:-prod}
        # interpolé depuis son .env prod). L'environnement du shell hôte n'est
        # volontairement PAS transmis (cf. _COMPOSE_ENV_ALLOWLIST).
        compose_env = _ws_merge_env(app_slug, ws_config)
        version_file = app_dir / "VERSION"
        if version_file.exists():
            # hubctl bypass make sync-env : sans ça, l'atelier afficherait
            # la version périmée du .env prod.
            compose_env["APP_VERSION"] = version_file.read_text().strip()
        prod_slug = (prod_env.get("APP_SLUG") or app_slug).lower()
        src_vol = (_resolve_running_db_volume(f"{prod_slug}-postgres")
                   or f"{prod_slug}-postgres-data")
        dst_vol = (_resolve_compose_db_volume(app_dir, files, ws_slug, compose_env)
                   or f"{ws_slug}-postgres-data")
        con.print(f"[bold]→ Clone DB : {src_vol} → {dst_vol}[/bold]")
        if not dry_run:
            subprocess.run(["docker", "volume", "create", dst_vol],
                           capture_output=True, timeout=10)
            rc = utils.run_shell(
                ["docker", "run", "--rm", "-v", f"{src_vol}:/from:ro",
                 "-v", f"{dst_vol}:/to", "alpine", "cp", "-a", "/from/.", "/to/"],
                dry_run=dry_run, console=con, timeout=60)
            if rc != 0:
                con.print("[yellow]⚠ Clone DB échoué (atelier démarrera avec DB vide).[/yellow]")

        # 4. docker compose -p X-ws build + up
        con.print(f"[bold]→ Build & démarrage de {ws_slug}…[/bold]")
        rc = utils.run_shell(
            ["docker", "compose", "-p", ws_slug]
            + sum([["-f", f] for f in files], [])
            + ["build"],
            cwd=str(app_dir), dry_run=dry_run, console=con, timeout=600, env=compose_env)
        if not dry_run and rc != 0:
            con.print(f"[red]✗ Build échoué. ROLLBACK : suppression .workshop.env + volume.[/red]")
            env_path.unlink(missing_ok=True)
            subprocess.run(["docker", "volume", "rm", dst_vol], capture_output=True, timeout=10)
            return False

        rc = utils.run_shell(
            ["docker", "compose", "-p", ws_slug]
            + sum([["-f", f] for f in files], [])
            + ["up", "-d"],
            cwd=str(app_dir), dry_run=dry_run, console=con, timeout=60, env=compose_env)
        if not dry_run and rc != 0:
            con.print(f"[red]✗ up échoué. ROLLBACK.[/red]")
            env_path.unlink(missing_ok=True)
            subprocess.run(["docker", "volume", "rm", dst_vol], capture_output=True, timeout=10)
            return False

        # 5. Health check
        # Premier boot d'un atelier = initdb (si DB vierge) + migrations + seed :
        # au-delà du timeout court d'un reboot, on accorde 90 s (surchageable).
        health_timeout = int(os.environ.get("WORKSHOP_HEALTH_TIMEOUT_CREATE", "90"))
        con.print(f"[bold]→ Santé atelier (port {ws_api}, timeout {health_timeout}s)…[/bold]")
        healthy = True if dry_run else _health_check(
            ws_slug, console=con, timeout=health_timeout, port_override=str(ws_api))
        if not healthy:
            con.print(f"[red]✗ Health échoué. ROLLBACK : down atelier + suppression config.[/red]")
            if not dry_run:
                utils.run_shell(
                    ["docker", "compose", "-p", ws_slug]
                    + sum([["-f", str(f)] for f in files], [])
                    + ["down"],
                    cwd=str(app_dir), dry_run=False, console=con, timeout=30, env=compose_env)
                env_path.unlink(missing_ok=True)
                subprocess.run(["docker", "volume", "rm", dst_vol], capture_output=True, timeout=10)
            return False

        con.print(f"[green]✓ Atelier « {ws_slug} » créé (ports {ws_api}/{ws_fe}).[/green]")
        return True
    except Exception as e:
        con.print(f"[red]✗ Erreur pendant la création de l'atelier : {e}[/red]")
        if not dry_run:
            _ws_env_path(app_slug).unlink(missing_ok=True)
        return False


def _start_workshop(console, app_slug: str, *, dry_run: bool = False) -> bool:
    """Démarre un atelier existant : docker compose -p X-ws up -d."""
    con = console or _console
    ws_slug = _ws_project(app_slug)

    compose_env = _ws_compose_env(app_slug)
    if compose_env is None:
        con.print(f"[red]✗ Atelier « {ws_slug} » inexistant (.workshop.env manquant).[/red]")
        return False

    app_dir = hub_state.APPS_DIR / app_slug
    ws_config = _ws_read_env(app_slug)
    ws_slug_check = ws_config.get("APP_SLUG", ws_slug)

    if _app_running(ws_slug_check):
        con.print(f"[dim]✓ {ws_slug} déjà démarré[/dim]")
        return True

    rc = utils.run_shell(
        ["docker", "compose", "-p", ws_slug]
        + sum([["-f", f] for f in _ws_compose_files(app_dir, ws_config)], [])
        + ["up", "-d"],
        cwd=str(app_dir), dry_run=dry_run, console=con, timeout=60, env=compose_env)
    if rc == 0 and not dry_run:
        api_port = ws_config.get("API_PORT", "8000")
        _health_check(ws_slug_check, console=con, timeout=30, port_override=api_port)
    return rc == 0


def _stop_workshop(console, app_slug: str, *, dry_run: bool = False) -> bool:
    """Arrête un atelier : docker compose -p X-ws down (sans -v, préserve les volumes)."""
    con = console or _console
    ws_slug = _ws_project(app_slug)

    compose_env = _ws_compose_env(app_slug) or _ws_merge_env(app_slug, {})
    app_dir = hub_state.APPS_DIR / app_slug
    compose_file = app_dir / "docker-compose.yml"

    ws_config = _ws_read_env(app_slug)
    ws_slug_check = ws_config.get("APP_SLUG", ws_slug)
    if not _app_running(ws_slug_check):
        con.print(f"[dim]✓ {ws_slug} déjà arrêté[/dim]")
        return True

    rc = utils.run_shell(
        ["docker", "compose", "-p", ws_slug, "-f", str(compose_file), "down"],
        cwd=str(app_dir), dry_run=dry_run, console=con, timeout=60, env=compose_env)
    return rc == 0


def _ws_container_ids(ws_slug: str) -> list[str] | None:
    """IDs des conteneurs du projet compose ``ws_slug`` (y compris arrêtés).

    Détection par LABEL ``com.docker.compose.project`` — JAMAIS ``--filter
    name=`` : c'est un match sous-chaîne, un projet frère contenant le slug
    en sous-chaîne bloquerait la suppression à tort (faux « zombie »).

    Retourne None si l'état docker est inconnu (docker ps en échec/timeout) :
    l'appelant doit alors refuser l'unlink — même convention prudente que
    ``_ws_used_subnets`` (on ne détruit jamais le marqueur à l'aveugle).
    """
    try:
        r = subprocess.run(
            ["docker", "ps", "-a",
             "--filter", f"label=com.docker.compose.project={ws_slug}",
             "--format", "{{.ID}}"],
            capture_output=True, text=True, timeout=10)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    if r.returncode != 0:
        return None
    return [line.strip() for line in r.stdout.splitlines() if line.strip()]


def _ws_remove_leftover_volumes(ws_slug: str, *, dry_run: bool = False) -> list[str]:
    """Supprime les volumes docker EXTERNES préfixés ``{ws_slug}-`` (best-effort).

    ``down -v`` ne détruit que les volumes déclarés dans le compose : les
    volumes externes créés par hubctl (clone DB ``docker volume create
    {ws_slug}-postgres-data``, cf. ``_create_workshop``) et les volumes nommés
    explicitement subsistent et s'accumulent à chaque cycle atelier. Sélection
    par PRÉFIXE EXACT ``name.startswith(ws_slug + "-")`` — jamais une
    sous-chaîne ni ``--filter name=`` seul (match sous-chaîne : un projet
    frère contenant le slug en sous-chaîne serait détruit à tort, même
    famille de faux positifs que la détection zombie).

    Best-effort : tout échec docker (rc≠0, timeout, docker absent) n'échoue
    JAMAIS — retourne les noms effectivement supprimés. Un ``rm`` en échec
    est signalé en WARNING via ``_console`` (la signature n'expose pas de
    console) mais la boucle se poursuit sur les volumes suivants.

    ``dry_run=True`` : aucun effet de bord, retourne [] (parité dry-run).
    """
    if dry_run:
        return []
    try:
        r = subprocess.run(
            ["docker", "volume", "ls", "--format", "{{.Name}}"],
            capture_output=True, text=True, timeout=10)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return []
    if r.returncode != 0:
        return []
    names = [line.strip() for line in r.stdout.splitlines()
             if line.strip() and line.strip().startswith(ws_slug + "-")]
    removed: list[str] = []
    failed: list[str] = []
    for name in names:
        try:
            rr = subprocess.run(
                ["docker", "volume", "rm", name],
                capture_output=True, text=True, timeout=30)
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            failed.append(name)
            continue
        if rr.returncode == 0:
            removed.append(name)
        else:
            failed.append(name)
    if failed:
        _console.print(
            f"[yellow]⚠ Volumes atelier non supprimés (docker en échec) : "
            f"{', '.join(failed)} — best-effort, la suppression de l'atelier "
            "continue.[/yellow]")
    return removed


def _remove_workshop(console, app_slug: str, *, dry_run: bool = False) -> bool:
    """Supprime un atelier : ``down -v`` + garde anti-zombie + suppression
    ``.workshop.env`` + purge des volumes externes ``{ws_slug}-*`` + purge de
    la fiche Hub (best-effort — design « cycle atelier sans fantôme »
    2026-11-28).

    Garde anti-zombie : l'unlink n'a lieu que si plus AUCUN conteneur du
    projet compose ne subsiste (détection par label compose, cf.
    ``_ws_container_ids``) — après un ``stop`` de rattrapage sinon. Le
    marqueur ``.workshop.env`` reste la vérité : un atelier à moitié détruit
    reste gérable (start/stop/remove), jamais orphelin.

    La purge des volumes externes (clone DB, volumes nommés) et la purge
    registre sont best-effort et ne font JAMAIS échouer la suppression
    (l'atelier est déjà détruit à ce stade) ; la garde anti-zombie, elle,
    peut faire échouer — c'est voulu.
    """
    con = console or _console
    ws_slug = _ws_project(app_slug)

    compose_env = _ws_compose_env(app_slug) or _ws_merge_env(app_slug, {})
    app_dir = hub_state.APPS_DIR / app_slug
    compose_file = app_dir / "docker-compose.yml"

    # Down -v (détruit conteneurs + volumes)
    utils.run_shell(
        ["docker", "compose", "-p", ws_slug, "-f", str(compose_file), "down", "-v"],
        cwd=str(app_dir), dry_run=dry_run, console=con, timeout=60, env=compose_env)

    env_path = _ws_env_path(app_slug)
    con.print(f"[bold]→ Suppression config atelier ({env_path.name})…[/bold]")
    if not dry_run:
        # ── Garde anti-zombie : jamais d'unlink avec un conteneur subsistant ──
        remaining = _ws_container_ids(ws_slug)
        if remaining:
            con.print(f"[yellow]⚠ {len(remaining)} conteneur(s) « {ws_slug} » encore "
                      "présent(s) après down -v — tentative d'arrêt (docker stop)…[/yellow]")
            utils.run_shell(["docker", "stop", *remaining],
                            dry_run=False, console=con, timeout=60)
            remaining = _ws_container_ids(ws_slug)
        if remaining is None:
            con.print(f"[red]✗ État docker inconnu (docker ps en échec) — suppression de "
                      f"« {ws_slug} » annulée (on ne détruit jamais .workshop.env à "
                      "l'aveugle).[/red]")
            return False
        if remaining:
            con.print(f"[red]✗ Suppression incomplète : {len(remaining)} conteneur(s) du "
                      f"projet « {ws_slug} » subsistent après down -v + stop "
                      f"({', '.join(remaining[:5])}).[/red]")
            con.print(f"[dim]  Diagnostiquez : docker ps -a --filter "
                      f"label=com.docker.compose.project={ws_slug}[/dim]")
            con.print("[yellow]⚠ .workshop.env conservé — l'atelier reste gérable ; "
                      "relancez la suppression une fois le blocage levé.[/yellow]")
            return False

        # Atelier intégralement détruit côté docker → unlink du marqueur
        env_path.unlink(missing_ok=True)

        # ── Volumes externes préfixés {ws_slug}- — best-effort, JAMAIS bloquant ──
        # down -v ne détruit que les volumes du compose : le clone DB (volume
        # externe) et les volumes nommés explicitement s'accumuleraient sinon
        # (observé en E2E le 28/11 : volume postgres résiduel après suppression).
        removed_vols = _ws_remove_leftover_volumes(ws_slug)
        if removed_vols:
            con.print(f"🧹 Volumes atelier supprimés : {', '.join(removed_vols)}")

        # ── Purge de la fiche Hub — best-effort, JAMAIS bloquant ──
        # Un verdict non-200 (Hub injoignable / ancien / whitelist IP) laisse
        # un fantôme : purgé automatiquement à la prochaine création de cet
        # atelier (fail-hard y oblige), sinon à supprimer via l'UI Hub.
        ok, verdict = _ws_purge_registry(ws_slug, console=con)
        if not ok:
            con.print(f"[yellow]⚠ Fiche Hub « {ws_slug} » non purgée ({verdict}) — "
                      "elle sera purgée automatiquement à la prochaine création de cet "
                      "atelier ; sinon la supprimer via l'UI Hub.[/yellow]")

    con.print(f"[green]✓ Atelier « {ws_slug} » supprimé.[/green]")
    return True


# ── Atelier groupé (Task 4 / M2b — plan 2026-12-01-workshop-group-auto) ──
# `./hubctl atelier X` monte la bulle complète de X : ses dépendances ET ses
# consommateurs, transitivement (dépendances.py, lecture disque des
# depends.yaml), avec confirmation, garde de capacité AVANT tout montage,
# rollback partiel et manifeste APPS/.workshop-groups.json (ws_groups).
# --solo conserve l'ancien montage mono-app. Ordre pinné (spec §2) :
# GROUPE → ÉTAT → CAPACITÉ → CONFIRM → MONTAGE → ÉCHEC → MANIFEST.


def _resolve_atelier_target(app_input: str) -> str | None:
    """Résout l'entrée ``atelier X`` (nom de dossier OU slug APP_SLUG) en NOM
    DE DOSSIER APPS/.

    Priorité : nom de dossier exact (``APPS/<X>/`` existe) — utile quand le
    nom de dossier ≠ slug ; sinon le slug est résolu via
    ``dependencies.resolve_app_dirs``. Retourne None (avec message) si
    inconnu, et si le slug est ambigu (>1 dossier) — jamais « premier trié ».
    """
    exact = hub_state.APPS_DIR / app_input
    if exact.is_dir():
        return app_input
    dirs = dependencies.resolve_app_dirs(app_input)
    if not dirs:
        _console.print(f"[red]✗ App inconnue : « {app_input} » (ni dossier APPS/, "
                       "ni slug APP_SLUG).[/red]")
        return None
    if len(dirs) > 1:
        names = ", ".join(sorted(d.name for d in dirs))
        _console.print(f"[red]✗ Slug « {app_input} » ambigu : {len(dirs)} dossiers "
                       f"candidats ({names}) — précisez le nom de dossier exact.[/red]")
        return None
    return dirs[0].name


def _ws_free_subnet_count(used_cidrs: set[str]) -> int:
    """Nombre de /24 libres du pool atelier (10.210.0.0/24 ×_WS_SUBNET_COUNT),
    même logique d'overlap que ``_find_free_subnet`` (CIDR malformés ignorés)."""
    taken = []
    for c in used_cidrs:
        c = c.strip()
        if not c:
            continue
        try:
            taken.append(ipaddress.ip_network(c, strict=False))
        except ValueError:
            continue
    free = 0
    for i in range(_WS_SUBNET_COUNT):
        cand = ipaddress.ip_network(f"{_WS_SUBNET_BASE}.{i}.0/24")
        if not any(cand.overlaps(t) for t in taken):
            free += 1
    return free


def _ws_group_capacity_check(console, count: int) -> bool:
    """Capacité atelier pour monter ``count`` apps d'un coup — appelé AVANT
    tout montage (refus explicite > choix silencieux).

    Vrai si >= ``count`` ports API libres (10000-10499), >= ``count`` ports FE
    (5200-5699) et >= ``count`` subnets libres du pool 10.210.0/24 ×64 ; les
    ports utilisés = ``_ws_used_ports() | _ws_session_ports`` (ateliers
    existants + allocations de la session). ``_ws_used_subnets()`` → None
    (état docker inconnu) ⇒ refus : on n'alloue jamais un subnet à l'aveugle.
    Sinon faux + raisons affichées.
    """
    con = console or _console
    if count <= 0:
        return True
    used_ports = _ws_used_ports() | _ws_session_ports
    free_api = sum(1 for p in range(_WS_API_PORT_START, _WS_API_PORT_END + 1)
                   if p not in used_ports)
    free_fe = sum(1 for p in range(_WS_FE_PORT_START, _WS_FE_PORT_END + 1)
                  if p not in used_ports)
    reasons: list[str] = []
    if free_api < count:
        reasons.append(f"ports API libres : {free_api} (< {count} requis, "
                       f"plage {_WS_API_PORT_START}-{_WS_API_PORT_END})")
    if free_fe < count:
        reasons.append(f"ports FE libres : {free_fe} (< {count} requis, "
                       f"plage {_WS_FE_PORT_START}-{_WS_FE_PORT_END})")
    used_subnets = _ws_used_subnets()
    if used_subnets is None:
        reasons.append("état docker inconnu — pool de subnets invérifiable "
                       "(on n'alloue jamais à l'aveugle)")
    else:
        free_subnets = _ws_free_subnet_count(used_subnets)
        if free_subnets < count:
            reasons.append(f"subnets libres : {free_subnets} (< {count} requis, "
                           f"pool {_WS_SUBNET_BASE}.0/24 ×{_WS_SUBNET_COUNT})")
    if reasons:
        con.print(f"[red]✗ Capacité atelier insuffisante pour {count} app(s) — "
                  "montage refusé (avant tout montage) :[/red]")
        for reason in reasons:
            con.print(f"  - {reason}")
        return False
    return True


def _confirm_or_refuse(con, prompt: str, *, oui: bool, refuse_msg: str,
                       cancel_msg: str) -> int | None:
    """Confirmation interactive partagée des flux atelier groupés (montage
    groupe, fermeture de groupe, ``--close-all``) — même pattern partout :
    ``oui`` → confirmé d'office ; hors TTY sans ``oui`` → refus explicite ;
    TTY → prompt ``[o/N]`` (EOF/Ctrl-C ou réponse négative → annulation).

    Retour : None = confirmé → continuer ; 2 = refusé hors TTY ;
    0 = annulé par l'utilisateur. Les libellés restent à l'appelant
    (wording propre à chaque flux), le comportement est unique.
    """
    import sys as _sys
    if oui:
        return None
    if not _sys.stdin.isatty():
        con.print(refuse_msg)
        return 2
    try:
        answer = input(prompt).strip().lower()
    except (EOFError, KeyboardInterrupt):
        con.print("[dim]Annulé.[/dim]")
        return 0
    if answer not in ("o", "oui", "y", "yes"):
        con.print(cancel_msg)
        return 0
    return None


def _rollback_mounted(con, mounted_now: list[str], *, dry_run: bool = False) -> None:
    """Rollback best-effort (ordre inverse) des SEULS ateliers montés par CETTE
    opération — partagé entre le chemin échec et le chemin Ctrl-C. Jamais
    bloquant : un rollback en échec est signalé, la boucle continue."""
    for done in reversed(mounted_now):
        try:
            if _remove_workshop(con, done, dry_run=dry_run):
                continue
            con.print(f"[red]✗ Rollback de « {done} » en échec.[/red]")
        except Exception as e:
            con.print(f"[red]✗ Rollback de « {done} » : {e}[/red]")


def _ws_group_bilan_disque(con, folders: list[str]) -> None:
    """Bilan des `.workshop.env` présents (vérité disque) après une interruption
    (Ctrl-C) en milieu de montage groupe : aucun manifeste n'est écrit dans ce
    cas — la liste réelle des ateliers restants fait foi, avec le rappel de
    récupération ``./hubctl atelier --close-all`` (ne dépend pas du manifeste)."""
    present = sorted(f for f in folders if _ws_exists(f))
    con.print("[bold]Bilan disque — `.workshop.env` présents dans le groupe :[/bold]")
    if present:
        con.print(f"  {len(present)} atelier(s) encore en place : {', '.join(present)}")
    else:
        con.print("  aucun — tous les montages de cette opération ont été annulés.")
    con.print("[dim]  Récupération : ./hubctl atelier --close-all.[/dim]")


def _atelier_group_mount(console, root_folder: str, *, dry_run: bool = False,
                         oui: bool = False) -> int:
    """Monte la bulle atelier complète d'une app : deps + consommateurs
    transitifs (Task 4, spec §2), en réutilisant ``_create_workshop`` /
    ``_remove_workshop`` inchangées.

    Ordre pinné : GROUPE → ÉTAT → CAPACITÉ → CONFIRM → MONTAGE → ÉCHEC →
    MANIFEST. La résolution de l'entrée suit la même priorité que
    ``_resolve_atelier_target`` : dossier APPS/ exact d'abord (même si son nom
    est aussi le slug d'une autre app), sinon résolution par slug. Les membres
    ayant déjà un ``.workshop.env`` sont réutilisés et JAMAIS touchés. Sur le
    premier échec de création comme sur un Ctrl-C en milieu de série :
    rollback (ordre inverse) des SEULS dossiers montés par CETTE opération —
    le Ctrl-C ajoute le bilan disque puis RÉÉMET l'interruption (le CLI gère
    déjà KeyboardInterrupt) ; aucun manifeste n'est écrit dans ces deux cas.

    Retour : 0 = monté (ou rien à faire / refus utilisateur / dry-run),
    1 = échec (rollback partiel effectué), 2 = refusé (slug ambigu/inconnu,
    capacité insuffisante, confirmation hors TTY sans ``oui``).
    """
    con = console or _console

    # ── 1. GROUPE : résolution du dossier racine (dossier exact prioritaire,
    #    même logique/priorité que _resolve_atelier_target) ──
    resolved = _resolve_atelier_target(root_folder)
    if resolved is None:
        return 2  # inconnu ou ambigu : message déjà affiché
    root_folder = resolved
    root_slug = dependencies._app_slug(hub_state.APPS_DIR / root_folder)

    # ── 2. ÉTAT : bulle transitive → à monter / réutilisées ──
    plan = dependencies.resolve_group(root_slug)
    to_mount: list[str] = []
    reused: list[str] = []
    for slug in plan.members:
        if slug == root_slug:
            folder = root_folder  # déjà résolu à l'étape 1 (dossier exact prioritaire)
        else:
            mdirs = dependencies.resolve_app_dirs(slug)
            if len(mdirs) != 1:
                # fantôme (0) ou ambigu (>1) : warning de resolve_group tracé,
                # exclu du montage — jamais « premier trié ».
                con.print(f"[yellow]⚠ {slug} : dossier non résoluble de façon unique "
                          "— exclu du montage.[/yellow]")
                continue
            folder = mdirs[0].name
        if _ws_exists(folder):
            reused.append(folder)  # atelier existant : JAMAIS touché
        else:
            to_mount.append(folder)

    # ── 3. CAPACITÉ : avant TOUT montage ──
    if not _ws_group_capacity_check(con, len(to_mount)):
        return 2

    # ── 4. RÉCAP + CONFIRMATION ──
    direct = [s for s in plan.direct_deps if s != plan.root]
    dependents = [s for s in plan.dependents if s != plan.root]
    con.print(f"[bold]Groupe atelier « {plan.root} » (racine : {root_folder}) :[/bold]")
    con.print(f"  Déps directes : {', '.join(direct) or '—'}")
    con.print(f"  Consommateurs : {', '.join(dependents) or '—'}")
    con.print(f"  À monter ({len(to_mount)}) : {', '.join(to_mount) or '—'}")
    con.print(f"  Déjà en atelier ({len(reused)}) : {', '.join(reused) or '—'} "
              "(réutilisées, jamais touchées)")
    for warning in plan.warnings:
        con.print(f"[yellow]{warning}[/yellow]")
    con.print(f"[dim]  Coût : {len(to_mount)} clones DB, builds jusqu'à 600 s/app.[/dim]")

    if not dry_run:
        verdict = _confirm_or_refuse(
            con, f"Monter le groupe ({len(to_mount)} apps) ? [o/N] : ", oui=oui,
            refuse_msg="[red]✗ Mode non interactif : ajoutez --yes pour confirmer "
                       "le montage du groupe.[/red]",
            cancel_msg="[dim]Annulé — rien de monté.[/dim]")
        if verdict is not None:
            return verdict

    # ── 5. MONTAGE séquentiel + rollback (échec OU Ctrl-C) ──
    mounted_now: list[str] = []
    try:
        for folder in to_mount:
            if _create_workshop(con, folder, dry_run=dry_run):
                mounted_now.append(folder)
                continue
            con.print(f"[red]✗ Échec du montage de « {folder} » — rollback des "
                      f"{len(mounted_now)} atelier(s) monté(s) par cette opération…[/red]")
            _rollback_mounted(con, mounted_now, dry_run=dry_run)
            return 1
    except KeyboardInterrupt:
        # Garde-fou Ctrl-C (spec § garde-fous) : interruption en milieu de
        # série → même contrat que l'échec (rollback best-effort des seuls
        # montés de CETTE opération, ordre inverse) + bilan des `.workshop.env`
        # présents (vérité disque, aucun manifeste écrit ici), puis réémission
        # de l'interruption — le CLI gère déjà KeyboardInterrupt.
        con.print(f"[yellow]⚠ Interruption (Ctrl-C) — rollback des {len(mounted_now)} "
                  "atelier(s) monté(s) par cette opération…[/yellow]")
        _rollback_mounted(con, mounted_now, dry_run=dry_run)
        _ws_group_bilan_disque(con, to_mount + reused)
        raise

    # ── 6. MANIFESTE (succès complet uniquement, jamais en dry-run) ──
    if not dry_run:
        ws_groups.add_or_replace(ws_groups.GroupRecord(
            root=root_folder,
            created_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
            mounted=sorted(mounted_now),
            reused=sorted(reused),
            # Auto-arête dégénérée (depends.yaml qui s'auto-référence) : filtrée.
            edges=[list(e) for e in plan.edges if e[0] != e[1]],
        ))
        con.print(f"[green]✓ Groupe atelier monté : {len(mounted_now)} créé(s), "
                  f"{len(reused)} réutilisé(s) — racine « {root_folder} ».[/green]")
    return 0


def _close_group(console, root_folder: str, *, dry_run: bool = False,
                 oui: bool = False) -> int:
    """Referme le groupe atelier d'une racine (Task 5, M3 — spec §4).

    Récap AVANT fermeture : à fermer = ``mounted`` du record ayant encore un
    ``.workshop.env`` ; les apps ``reused`` (préexistantes au montage) ne sont
    JAMAIS touchées — warning « laissées ouvertes ». Idempotent : une app sans
    ``.workshop.env`` est skip. La fermeture = ``_remove_workshop`` par app
    (SEUL lieu légitime du ``down -v`` — cette fonction n'invoque jamais
    docker elle-même). Un échec n'interrompt pas la boucle : le manifeste est
    mis à jour avec le sous-ensemble restant (les apps réellement fermées
    sortent du record) → rc 1 + bilan explicite ; succès complet → le groupe
    est retiré du manifeste (``ws_groups.remove_group``, jamais de JSON
    direct).

    Retour : 0 = fermé / rien à fermer / refus utilisateur / dry-run ;
    1 = échecs partiels (manifeste à jour) ; 2 = refusé hors TTY sans ``oui``.
    """
    con = console or _console

    rec = ws_groups.get_group(root_folder)
    if rec is None:
        return 0  # pas une racine de groupe : rien à fermer (idempotent)

    # ── RÉCAP (avant toute action) ──
    to_close = [d for d in rec.mounted if _ws_exists(d)]
    left_open = [d for d in rec.reused if _ws_exists(d)]
    already_gone = [d for d in rec.mounted if d not in to_close]
    con.print(f"[bold]Fermeture du groupe atelier « {root_folder} » :[/bold]")
    con.print(f"  À fermer ({len(to_close)}) : {', '.join(to_close) or '—'}")
    if already_gone:
        con.print(f"  Déjà fermées ({len(already_gone)}) : "
                  f"{', '.join(already_gone)} (idempotent — skip)")
    if left_open:
        con.print(f"[yellow]  ⚠ Réutilisées laissées ouvertes ({len(left_open)}) : "
                  f"{', '.join(left_open)} — préexistantes au montage, fermables "
                  "via --close-all.[/yellow]")
    con.print("[dim]  Coût : destruction des DB des clones (down -v) — "
              "la prod reste intacte.[/dim]")

    # ── CONFIRMATION (même pattern que le montage ; dry-run = plan seul) ──
    if not dry_run:
        verdict = _confirm_or_refuse(
            con, f"Fermer le groupe ({len(to_close)} atelier(s)) ? [o/N] : ",
            oui=oui,
            refuse_msg="[red]✗ Mode non interactif : ajoutez --yes pour confirmer "
                       "la fermeture du groupe.[/red]",
            cancel_msg="[dim]Annulé — aucun atelier fermé.[/dim]")
        if verdict is not None:
            return verdict

    # ── FERMETURE séquentielle (échec partiel : on continue) ──
    closed_ok: list[str] = []
    failed: list[str] = []
    for folder in to_close:
        try:
            if _remove_workshop(con, folder, dry_run=dry_run):
                closed_ok.append(folder)
                continue
            con.print(f"[red]✗ « {folder} » : suppression en échec.[/red]")
            failed.append(folder)
        except Exception as e:  # même tolérance que --close-all
            con.print(f"[red]✗ « {folder} » : {e}[/red]")
            failed.append(folder)

    # ── MANIFESTE (jamais modifié en dry-run ; écritures via ws_groups) ──
    if not dry_run:
        if failed:
            rec.mounted = sorted(failed)
            ws_groups.add_or_replace(rec)
            con.print(f"[yellow]⚠ Fermeture partielle du groupe « {root_folder} » : "
                      f"{len(failed)} échec(s) sur {len(to_close)} — "
                      f"{', '.join(sorted(failed))} conservé(s) au manifeste ; "
                      "relancez la fermeture (ou --close-all).[/yellow]")
            return 1
        ws_groups.remove_group(root_folder)
        if to_close:
            con.print(f"[green]✓ Groupe atelier « {root_folder} » fermé : "
                      f"{len(closed_ok)} atelier(s) supprimé(s).[/green]")
        else:
            con.print(f"[green]✓ Groupe atelier « {root_folder} » : rien à fermer "
                      "(déjà fermé) — fiche retirée du manifeste.[/green]")
    return 0


def _after_remove_bookkeeping(console, folder: str, *, dry_run: bool = False,
                              oui: bool = False) -> None:
    """Bilan manifeste après toute suppression mono-app d'atelier (branché
    dans le menu choix 3 et post-``_ship_workshop``).

    - ``folder`` est la racine d'un groupe → fermeture groupée
      (``_close_group`` : les satellites montés par l'opération sont refermés,
      le record est purgé ou réduit aux échecs) ; règle pinnée
      « racine de B + satellite de A » : la racine supprimée sort AUSSI des
      AUTRES groupes (``ws_groups.detach_app``), warning par groupe touché ;
    - sinon (satellite supprimé individuellement) → ``ws_groups.detach_app``
      seul : sort le dossier des groupes du manifeste, JAMAIS de fermeture de
      groupe ; racines touchées annoncées en warning.

    En dry-run : plan affiché, aucun write manifeste. Le rc interne de
    ``_close_group`` n'est pas propagé (chemins menu/--prod → exit 0,
    comportement historique inchangé).
    """
    con = console or _console
    if ws_groups.get_group(folder) is not None:
        _close_group(con, folder, dry_run=dry_run, oui=oui)
        if dry_run:
            return
        # Racine parfois satellite d'un AUTRE groupe : elle doit en sortir
        # (son atelier n'existe plus). Le sien vient d'en faire le bilan —
        # on ne détache que si un autre groupe la mentionne (mounted/reused).
        others = [g.root for g in ws_groups.load_groups()
                  if g.root != folder and folder in (*g.mounted, *g.reused)]
        if not others:
            return
        for root in ws_groups.detach_app(folder):
            if root == folder:
                continue  # fiche stale de son propre groupe (ex. fermeture refusée)
            con.print(f"[yellow]⚠ « {folder} » retiré du groupe atelier « {root} » "
                      "(manifeste mis à jour).[/yellow]")
        return
    if dry_run:
        return
    for root in ws_groups.detach_app(folder):
        con.print(f"[yellow]⚠ « {folder} » retiré du groupe atelier « {root} » "
                  "(manifeste mis à jour).[/yellow]")


def action_atelier(console, app_slug: str, *, dry_run: bool = False,
                   maj: bool = False, prod: bool = False, ref: str | None = None,
                   solo: bool = False, oui: bool = False) -> int | None:
    """Atelier d'une app : créer / mettre à jour (--maj) / déployer en prod (--prod) / supprimer.

    - Atelier inexistant, sans flags → montage groupé (bulle deps + consommateurs,
      Task 4) ; --solo → ancien montage mono-app ; --yes confirme sans prompt
    - --maj [--ref R] → _update_workshop (test d'une montée de version sur le clone)
    - --prod → _ship_workshop (déploie origin/main validé, puis supprime l'atelier)
    - Sinon (interactif, TTY requis) → menu 4 choix

    Retour : le rc du montage groupé (0 ok / 1 échec / 2 refusé) sur le chemin
    création-groupe — pour que script/CI distinguent un refus d'un succès ;
    None sur tous les autres chemins (comportement historique inchangé).
    """
    con = console or _console
    import sys as _sys

    # Task 4 (atelier groupé) : l'entrée peut être un slug (APP_SLUG du .env)
    # autant qu'un nom de dossier — résolue tôt pour que les gardes suivantes
    # (app_dir/compose) portent sur le vrai dossier. --solo et les flags
    # --maj/--prod conservent la sémantique historique dossier-exact.
    if not solo and not maj and not prod:
        resolved = _resolve_atelier_target(app_slug)
        if resolved is None:
            return  # inconnu ou ambigu : message déjà affiché
        app_slug = resolved

    app_dir = hub_state.APPS_DIR / app_slug
    ws_slug = _ws_project(app_slug)

    if not app_dir.exists():
        con.print(f"[red]✗ Source introuvable : {app_dir}[/red]")
        return
    compose_file = app_dir / "docker-compose.yml"
    if not compose_file.exists():
        con.print(f"[red]✗ docker-compose.yml introuvable dans {app_dir}[/red]")
        return

    if ref is not None and not maj:
        con.print("[red]✗ --ref n'est utilisable qu'avec --maj.[/red]")
        return
    if maj and prod:
        con.print("[red]✗ --maj et --prod sont mutuellement exclusifs.[/red]")
        return

    # ── FLAGS (scriptables, non interactifs) ──
    # NB : le refus « atelier inexistant » est logé dans _update_workshop /
    # _ship_workshop eux-mêmes (préchecks Task 2/3) — on route donc vers eux
    # sans vérifier _ws_exists au préalable.
    if maj:
        _update_workshop(con, app_slug, ref or "main", dry_run=dry_run)
        return
    if prod:
        _ship_workshop(con, app_slug, dry_run=dry_run, oui=oui)
        return

    # ── CRÉATION (atelier inexistant) ──
    if solo:
        # Ancien comportement (--solo) : montage mono-app, exactement comme avant.
        if not _ws_exists(app_slug):
            _create_workshop(con, app_slug, dry_run=dry_run)
            return
    elif not _ws_exists(app_slug):
        # Atelier groupé (Task 4) : bulle complète deps + consommateurs.
        # Le rc (0/1/2) est retourné tel quel — un refus ne doit JAMAIS
        # ressembler à un succès pour un script/CI (Global Constraints).
        return _atelier_group_mount(con, app_slug, dry_run=dry_run, oui=oui)

    # ── MENU INTERACTIF (atelier existant) ──
    ws = _ws_read_env(app_slug)
    ws_ref = ws.get("WS_REF", "?")
    ws_commit = (ws.get("WS_COMMIT") or "")[:8] or "?"
    version_file = app_dir / "VERSION"
    version = version_file.read_text().strip() if version_file.exists() else "?"
    con.print(f"[yellow]⚠ Atelier « {ws.get('APP_SLUG', ws_slug)} » actif — "
              f"teste {ws_ref} @ {ws_commit} (code {version})[/yellow]")
    if not ws.get("APP_SUBNET"):
        # Atelier créé avant l'allocation systématique du subnet dédié :
        # son réseau n'est pas garanti disjoint de la prod → inciter à recréer.
        con.print("[yellow]⚠ Atelier sans subnet dédié (APP_SUBNET absent) — recréez-le "
                  "(choix 3 puis création) pour l'isolation réseau garantie.[/yellow]")
    con.print("   1) [bold]mettre à jour[/bold] — fetch + rebuild sur origin/main")
    con.print("   2) [bold]déployer en prod[/bold] — origin/main validé puis suppression de l'atelier")
    con.print("   3) [bold]supprimer[/bold] — down -v + suppression config")
    con.print("   4) [bold]annuler[/bold]")

    if not _sys.stdin.isatty():
        con.print("[dim]Mode non interactif — annulation. (Utilisez --maj / --prod pour scripter.)[/dim]")
        return

    try:
        choice = input("   Choix [1-4] : ").strip()
    except (EOFError, KeyboardInterrupt):
        con.print("[dim]Annulé.[/dim]")
        return

    if choice == "1":
        _update_workshop(con, app_slug, "main", dry_run=dry_run)
    elif choice == "2":
        _ship_workshop(con, app_slug, dry_run=dry_run, oui=oui)
    elif choice == "3":
        # Atelier groupé (Task 5) : après une suppression réussie, bilan
        # manifeste — racine d'un groupe → fermeture groupée ; satellite
        # → detach seul. Échec de suppression → manifeste intact.
        if _remove_workshop(con, app_slug, dry_run=dry_run):
            _after_remove_bookkeeping(con, app_slug, dry_run=dry_run, oui=oui)
    else:
        con.print("[dim]Annulé.[/dim]")


def action_atelier_close_all(console, *, dry_run: bool = False, oui: bool = False) -> int:
    """Ferme TOUS les ateliers actifs (`./hubctl atelier --close-all`).

    Récapitulatif des ateliers détectés (``.workshop.env``), confirmation globale
    unique, puis ``_remove_workshop`` pour chacun (seul lieu légitime du
    ``down -v`` — la prod n'est jamais touchée). Un atelier en échec
    n'interrompt pas les suivants.

    Retour : 0 = fermés (ou rien à faire / annulation), 1 = au moins un échec,
    2 = refusé (non interactif sans --oui).
    """
    con = console or _console

    apps = hub_state.get_workshop_apps()
    if not apps:
        con.print("[green]✓ Aucun atelier actif — base déjà propre.[/green]")
        return 0

    # Récapitulatif avant confirmation
    con.print(f"[bold]{len(apps)} atelier(s) actif(s) :[/bold]")
    for app in apps:
        ws = _ws_read_env(app.name)
        ws_ref = ws.get("WS_REF", "?")
        ws_commit = (ws.get("WS_COMMIT") or "")[:8] or "?"
        con.print(f"  • [bold]{app.name}[/bold] → {_ws_project(app.name)}"
                  f" (teste {ws_ref} @ {ws_commit}, code {app.version})")

    verdict = _confirm_or_refuse(
        con, f"Fermer {len(apps)} atelier(s) ? Les DB des clones seront "
             "détruites (la prod reste intacte) [o/N] : ",
        oui=oui,
        refuse_msg="[red]✗ Mode non interactif : ajoutez --yes pour confirmer "
                   "la fermeture en masse.[/red]",
        cancel_msg="[dim]Annulé — aucun atelier fermé.[/dim]")
    if verdict is not None:
        return verdict

    failures = 0
    for app in apps:
        try:
            if _remove_workshop(con, app.name, dry_run=dry_run):
                continue
            con.print(f"[red]✗ {app.name} : suppression en échec.[/red]")
            failures += 1
        except Exception as e:
            con.print(f"[red]✗ {app.name} : {e}[/red]")
            failures += 1

    if failures:
        con.print(f"[yellow]⚠ {failures} atelier(s) en échec sur {len(apps)} — "
                  "relancez la commande pour les restants.[/yellow]")
        return 1
    con.print(f"[green]✓ {len(apps)} atelier(s) fermé(s) — base propre.[/green]")
    if not dry_run:
        # Atelier groupé (Task 5) : tout est fermé → le manifeste des groupes
        # n'a plus d'objet. En dry-run (et si des ateliers restent ouverts en
        # échec partiel, rc 1), il est conservé.
        ws_groups.clear_all()
    return 0

# ── Task 2: nouvelles actions (start_all, stop_all, update_all, atelier) ──

VPN_VOLUME = "hub_base_vpn-config"
WG_CONTAINER = "hub-wireguard"
WG_SERVICE = "wireguard-server"   # nom du service compose (≠ container_name)
WG_PROFILE = "wireguard"


def _vpn_read_enabled(console=None) -> str | None:
    """Lit vpn_enabled en DB. Retourne 'true'/'false', '' si la ligne est absente, ou None si hub-db injoignable."""
    for _ in range(3):
        try:
            r = subprocess.run(
                ["docker", "exec", "hub-db", "psql", "-U", "hubadmin", "-d", "hub_auth",
                 "-tAc", "SELECT value FROM app_settings WHERE key='vpn_enabled'"],
                capture_output=True, text=True, timeout=10,
            )
            if r.returncode == 0:
                return r.stdout.strip()
        except (subprocess.SubprocessError, FileNotFoundError):
            pass
        time.sleep(2)
    return None


def _vpn_set_enabled(value: bool, console=None) -> bool:
    """UPSERT psql de vpn_enabled. Retourne True si l'écriture a réussi."""
    val = "true" if value else "false"
    sql = (
        "INSERT INTO app_settings (key, value) VALUES ('vpn_enabled', '" + val + "') "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW();"
    )
    try:
        r = subprocess.run(
            ["docker", "exec", "hub-db", "psql", "-U", "hubadmin", "-d", "hub_auth", "-c", sql],
            capture_output=True, text=True, timeout=10,
        )
        return r.returncode == 0
    except (subprocess.SubprocessError, FileNotFoundError):
        return False


def _vpn_conf_exists() -> bool:
    """Vrai si wg0.conf est présent dans le volume vpn-config (via alpine éphémère)."""
    try:
        r = subprocess.run(
            ["docker", "run", "--rm", "-v", f"{VPN_VOLUME}:/vpn:ro",
             "alpine", "sh", "-c", "test -f /vpn/wg_confs/wg0.conf"],
            capture_output=True, timeout=15,
        )
        return r.returncode == 0
    except (subprocess.SubprocessError, FileNotFoundError):
        return False


def _vpn_container_state() -> str:
    """Retourne 'running'/'exited'/'absent'."""
    try:
        r = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}}", WG_CONTAINER],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode != 0:
            return "absent"
        return r.stdout.strip() or "absent"
    except (subprocess.SubprocessError, FileNotFoundError):
        return "absent"


def _vpn_compose_up(*, dry_run: bool, console=None) -> int:
    ensure_hub_env(console, dry_run=dry_run)
    return utils.run_shell(
        ["docker", "compose", "-f", str(hub_state.HUB_DIR / "docker-compose.yml"),
         "--profile", WG_PROFILE, "up", "-d", WG_SERVICE],
        dry_run=dry_run, console=console, timeout=120,
    )


def _vpn_stop(*, dry_run: bool, console=None) -> int:
    return utils.run_shell(
        ["docker", "stop", WG_CONTAINER],
        dry_run=dry_run, console=console, timeout=30,
    )


def _vpn_reconcile(enabled: bool, *, dry_run: bool, console=None) -> None:
    """Démarre (enabled=true) ou arrête (enabled=false) le conteneur WG."""
    con = console or _console
    if enabled:
        conf = _vpn_conf_exists()
        con.print(f"[bold]→ vpn_enabled=true, conf={'présente' if conf else 'ABSENTE'} — démarrage conteneur…[/bold]")
        _vpn_compose_up(dry_run=dry_run, console=con)
        if not conf:
            con.print("[yellow]⚠ Aucune wg0.conf — basculez le toggle VPN OFF→ON "
                      "dans l'UI admin (auto-réparation ≥ 3.62.4).[/yellow]")
    else:
        con.print("[bold]→ vpn_enabled=false — arrêt conteneur…[/bold]")
        _vpn_stop(dry_run=dry_run, console=con)


def action_vpn(console, subcmd: str, *, dry_run: bool = False) -> None:
    """Cycle de vie du conteneur WireGuard : sync | status | on | off."""
    con = console or _console

    if subcmd == "status":
        enabled = _vpn_read_enabled(con)
        state = _vpn_container_state()
        con.print(f"vpn_enabled (DB) : {enabled if enabled is not None else '(DB injoignable)'}")
        con.print(f"conteneur        : {state}")
        if state == "running" and not dry_run:
            try:
                wg = subprocess.run(
                    ["docker", "exec", WG_CONTAINER, "wg", "show", "wg0"],
                    capture_output=True, text=True, timeout=10,
                )
                if wg.stdout.strip():
                    con.print(f"[dim]{wg.stdout.strip()}[/dim]")
            except subprocess.SubprocessError:
                pass
        return

    if subcmd == "sync":
        enabled = _vpn_read_enabled(con)
        if enabled is None:
            con.print("[yellow]⚠ hub-db injoignable — sync abandonné.[/yellow]")
            return
        _vpn_reconcile(enabled == "true", dry_run=dry_run, console=con)
        return

    if subcmd == "on":
        if dry_run:
            con.print("[dim](dry-run) vpn_enabled=true (non écrit en DB)[/dim]")
        else:
            if not _vpn_set_enabled(True, con):
                con.print("[red]✗ Impossible d'écrire vpn_enabled (hub-db injoignable ?).[/red]")
                return
            con.print("[green]✓ vpn_enabled=true[/green]")
        _vpn_reconcile(True, dry_run=dry_run, console=con)
        return

    if subcmd == "off":
        if dry_run:
            con.print("[dim](dry-run) vpn_enabled=false (non écrit en DB)[/dim]")
        else:
            if not _vpn_set_enabled(False, con):
                con.print("[red]✗ Impossible d'écrire vpn_enabled (hub-db injoignable ?).[/red]")
                return
            con.print("[green]✓ vpn_enabled=false[/green]")
        _vpn_reconcile(False, dry_run=dry_run, console=con)
        return

    raise ValueError(f"subcmd inconnu: {subcmd!r} (attendu: sync|status|on|off)")



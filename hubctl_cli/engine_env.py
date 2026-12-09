# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Fusion du ``.env`` et variables obligatoires du moteur de mise à jour
(tâche 4 du plan « refonte du système de mise à jour »).

Spécification §7-1 : le ``.env`` final est calculé **une seule fois** à la
préparation, figé, puis écrit tel quel à la bascule — la bascule ne repasse
jamais par ``sync-env`` (qui réécrirait le pin socle et consulterait le
Hub). Logique de fusion :

- les lignes du fichier actuel sont conservées à l'identique (ordre et
  valeurs) — les valeurs existantes gagnent toujours ;
- les clés de l'exemple absentes de l'actuel sont ajoutées en fin, avec la
  valeur de l'exemple ;
- les clés présentes dans l'actuel mais absentes de l'exemple sont
  signalées (``removed``) mais **restent** — jamais de perte de secret ;
- les variables obligatoires (``${VAR:?…}`` des composes) dont la valeur
  finale est vide sont listées (``missing_required``) et demandées à
  l'approbation — jamais un démarrage qui échoue.

L'installation d'une app (livraison 2, tâche 9) n'a aucun ``.env`` vivant à
fusionner : le sien NAÎT de son ``.env.example`` par
:func:`render_app_env` — valeurs décisionnelles de la requête, secrets
générés une fois, port HTTPS déduit, et les clés que l'hôte sait mieux que
l'appelant (livraison 3, tâche 1 : variantes historiques des clés,
``HOST_UID``).
"""

import os
import re
from dataclasses import dataclass
from urllib.parse import quote

from hubctl_cli import app_secrets


# ``${NOM:?…}`` = variable obligatoire (le démarrage du compose échouerait
# sans elle) ; ``${NOM:-…}`` (valeur par défaut) n'est pas obligatoire.
_REQUIRED_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):\?")


def parse_env(text: str) -> dict[str, str]:
    """Interprète un texte ``KEY=VALUE`` (``.env``) : ``{clé: valeur}``.

    Les commentaires (``#``), lignes vides et lignes sans ``=`` sont
    ignorés ; la clé et la valeur sont dépouillées de leurs espaces
    d'extrémité. La valeur reste verbatim (guillemets compris).
    """
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def required_vars(*compose_texts: str) -> set[str]:
    """Noms utilisés avec ``${NOM:?…}`` dans les textes de compose — les
    variables obligatoires que le démarrage exigerait sinon."""
    found: set[str] = set()
    for text in compose_texts:
        found.update(_REQUIRED_RE.findall(text))
    return found


@dataclass(frozen=True)
class EnvMerge:
    """Résultat d'une fusion ``.env`` : texte final + signalements pour le
    plan affiché à l'approbation (spéc §7-2)."""

    text: str
    added: list[str]
    removed: list[str]
    missing_required: list[str]


def merge_env(example_text: str, current_text: str,
              required: set[str]) -> EnvMerge:
    """Fusionne l'``.env.example`` de la cible dans l'``.env`` actuel.

    Les lignes actuelles sont conservées à l'identique (ordre et valeurs) ;
    les clés de l'exemple absentes sont ajoutées en fin avec la valeur de
    l'exemple ; ``removed`` signale les clés présentes dans l'actuel et
    absentes de l'exemple (elles restent) ; ``missing_required`` liste,
    triées, les clés obligatoires dont la valeur finale est vide.
    """
    example = parse_env(example_text)
    current = parse_env(current_text)
    added = [key for key in example if key not in current]
    removed = [key for key in current if key not in example]
    lines = list(current_text.splitlines())
    if added:
        lines.extend(f"{key}={example[key]}" for key in added)
    text = "\n".join(lines)
    if text:
        text += "\n"
    final = parse_env(text)
    missing_required = sorted(
        key for key in required if not final.get(key, "").strip())
    return EnvMerge(text=text, added=added, removed=removed,
                    missing_required=missing_required)


def apply_values(text: str, values: dict[str, str]) -> str:
    """Écrit chaque valeur dans le texte : la ligne d'une clé existante est
    remplacée sur place, les nouvelles clés sont ajoutées en fin — l'ordre
    et les autres lignes (commentaires compris) sont conservés."""
    remaining = dict(values)
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        key = None
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.partition("=")[0].strip()
        if key is not None and key in remaining:
            lines.append(f"{key}={remaining.pop(key)}")
        else:
            lines.append(line)
    lines.extend(f"{key}={value}" for key, value in remaining.items())
    result = "\n".join(lines)
    return f"{result}\n" if result else ""


# ── Le .env d'une installation (livraison 2, tâche 9) ────────────────────────

# Secrets générés PAR LEUR NOM à l'installation : aucun compose ne les déclare
# en ``${VAR:-défaut}`` (ruling T3) — la lecture du compose ne les attraperait
# pas. C'est ce que le CLI faisait à l'installation, porté dans le moteur
# (``engine_tx._render_install_env``) ; la CLI n'écrit plus de ``.env``.
INSTALL_GENERATED_SECRETS = ("POSTGRES_PASSWORD", "SECRETS_ENCRYPTION_KEY")
# Port HTTPS du frontend : port HTTP + 1 (convention du template, ce que
# ``make sync-env`` écrivait).
_HTTPS_PORT_KEY = "FRONTEND_HTTPS_PORT"
_HTTP_PORT_KEY = "FRONTEND_PORT"

# Variantes historiques des clés du ``.env``, que des apps héritées déclarent
# (anciens gabarits) : {variante: clé canonique}. L'appelant — la CLI comme
# le Hub — ne connaît que les clés canoniques (``API_PORT``, ``HOST_IP``) ;
# l'ancien ``.env`` de la CLI remplaçait ces lignes (livraison 3, tâche 1 :
# le moteur les pose par défaut).
KEY_VARIANTS = {"APP_PORT": "API_PORT", "APP_PORT_API": "API_PORT",
                "APP_HOST": "HOST_IP", "SERVER_IP": "HOST_IP"}
# uid du compte qui fait tourner le moteur (volumes montés) : la CLI
# l'envoyait toujours dans sa requête ; le Hub ne l'envoie pas.
HOST_UID_KEY = "HOST_UID"


def _blank(value: str | None) -> bool:
    """Vrai si la valeur est absente ou ne contient que des espaces."""
    return not str(value or "").strip()


def _unquote(value: str | None) -> str:
    """Valeur dépouillée de ses espaces et de ses guillemets englobants."""
    return str(value or "").strip().strip("\"'")


def _is_placeholder(name: str, value: str | None) -> bool:
    """Vrai si la valeur, pour ce nom, est un placeholder de secret connu du
    parc (``changeme``, ``change``, ``password``… — règle ``app_secrets``)."""
    return app_secrets.is_placeholder_secret(name, _unquote(value))


def render_app_env(example_text: str, values: dict[str, str],
                   compose_text: str) -> str:
    """Le ``.env`` d'une installation, né du ``.env.example`` de la source.

    Rien n'existe en vivant : le texte final est l'exemple, enrichi dans cet
    ordre — les valeurs déjà choisies gagnent toujours :

    1. les valeurs ``values`` de la requête (décisionnel fourni par l'appelant
       : ``APP_SLUG``, ports, ``HUB_HOST``, ``APP_SUBNET``…), puis les clés
       que l'appelant ne fournit pas et que l'hôte sait : chaque variante de
       :data:`KEY_VARIANTS` que l'exemple déclare prend la valeur de sa clé
       canonique (jamais une clé inventée) et ``HOST_UID`` vaut le uid du
       compte du moteur ;
    2. les secrets générés par leur nom (:data:`INSTALL_GENERATED_SECRETS`,
       via :func:`app_secrets.random_secret`) quand ``values`` ne les fournit
       pas — la valeur de l'exemple est publique, elle n'est jamais gardée ;
    3. les variables du compose encore à leur placeholder : celles que
       :func:`app_secrets.secret_values` génère (défaut ``${VAR:-…}`` qui
       ressemble à un placeholder de secret) et dont la valeur courante est
       vide, égale à ce défaut, ou un placeholder elle-même ;
    4. ``FRONTEND_HTTPS_PORT`` = ``FRONTEND_PORT`` + 1 quand il est vide (et
       que le port HTTP est un nombre) ;
    5. ``DATABASE_URL`` reconstruite depuis les réglages base quand
       l'exemple la déclare et que ``values`` ne la fournit pas ;
    6. ``HTTPS_ENABLED=true`` ajouté quand la clé est absente.
    """
    provided = {str(key): str(value or "").strip() for key, value in (values or {}).items()}
    text = apply_values(example_text, dict(values or {}))
    # 1. clés que l'hôte sait : variantes historiques (seulement celles que
    #    l'exemple déclare — le moteur n'invente aucune clé) et HOST_UID
    text = apply_values(text, _host_keys(parse_env(example_text), parse_env(text),
                                         provided))
    # 2. secrets nommés : générés sauf valeur fournie par l'appelant
    text = apply_values(text, {
        name: app_secrets.random_secret(name)
        for name in INSTALL_GENERATED_SECRETS if not provided.get(name)})
    # 3. secrets « placeholder » du compose
    final = parse_env(text)
    generated = app_secrets.secret_values(compose_text)
    text = apply_values(text, {
        name: generated[name]
        for name, default in app_secrets.defaulted_compose_vars(compose_text).items()
        if app_secrets.is_placeholder_secret(name, default)
        and (_blank(final.get(name))
             or _unquote(final.get(name)).lower() == _unquote(default).lower()
             or _is_placeholder(name, final.get(name)))})
    # 4. port HTTPS déduit du port HTTP
    final = parse_env(text)
    if _blank(final.get(_HTTPS_PORT_KEY)) and not _blank(final.get(_HTTP_PORT_KEY)):
        try:
            text = apply_values(text, {_HTTPS_PORT_KEY: str(int(final[_HTTP_PORT_KEY]) + 1)})
        except ValueError:
            pass                                    # port HTTP illisible : rien déduit
    # 5. DATABASE_URL : reconstruite quand l'exemple la déclare et que
    # l'appelant ne la fournit pas (elle porte le mot de passe public de
    # l'exemple) ; jamais inventée pour une app qui ne la déclare pas
    final = parse_env(text)
    if "DATABASE_URL" in parse_env(example_text) and not provided.get("DATABASE_URL"):
        defaults = app_secrets.defaulted_compose_vars(compose_text)
        url = _database_url(final, defaults, current=final.get("DATABASE_URL"))
        if url:
            text = apply_values(text, {"DATABASE_URL": url})
    # 6. HTTPS par défaut : la clé absente est ajoutée, une clé déclarée est
    # respectée (spec 19/09 : une app qui veut du HTTP le déclare)
    if "HTTPS_ENABLED" not in parse_env(text):
        text = apply_values(text, {"HTTPS_ENABLED": "true"})
    return text


def _host_keys(example: dict[str, str], final: dict[str, str],
               provided: dict[str, str]) -> dict[str, str]:
    """Valeurs que l'hôte pose quand ``provided`` ne les donne pas (livraison 3,
    tâche 1) : pour chaque variante de :data:`KEY_VARIANTS` que l'``example``
    déclare, la valeur de sa clé canonique dans l'``.env`` en cours (rien si
    elle est vide) ; et ``HOST_UID`` = uid du compte du moteur. ``{}`` quand
    l'appelant a tout fourni."""
    host: dict[str, str] = {}
    for variant, canonical in KEY_VARIANTS.items():
        if variant not in example or variant in provided:
            continue
        value = final.get(canonical, "").strip()
        if value:
            host[variant] = value
    if HOST_UID_KEY not in provided:
        host[HOST_UID_KEY] = str(os.getuid())
    return host


def _database_url(final: dict[str, str], defaults: dict[str, str], *,
                  current: str | None) -> str | None:
    """``postgresql://<user>:<pwd>@<POSTGRES_HOST>:<port>/<db>`` depuis les
    valeurs du ``.env`` (``final``), leurs défauts dans le compose
    (``defaults``) puis ceux du parc ; ``None`` sans mot de passe ni hôte à
    y mettre — jamais une URL inventée. Le schéma d'une URL de gabarit
    (``current`` non vide) est conservé : il choisit le pilote (asyncpg…)."""
    def value(key: str, fallback: str = "") -> str:
        return (final.get(key) or "").strip() or (defaults.get(key) or "").strip() or fallback

    password = value("POSTGRES_PASSWORD")
    host = value("POSTGRES_HOST")
    if not password or not host:
        return None
    scheme = "postgresql"
    if "://" in (current or ""):
        scheme = str(current).split("://", 1)[0]
    return (f"{scheme}://{quote(value('POSTGRES_USER', 'app_user'), safe='')}:"
            f"{quote(password, safe='')}@{host}:{value('POSTGRES_PORT', '5432')}/"
            f"{value('POSTGRES_DB', 'app_db')}")

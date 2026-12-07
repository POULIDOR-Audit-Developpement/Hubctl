# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Génération et neutralisation des secrets d'une app — partagées CLI/moteur
(tâche 3 du plan « refonte du système de mise à jour — livraison 2 »).

Module autonome (stdlib + ``cryptography``, dépendance existante de hubctl),
importé par le CLI (``actions``) comme par le moteur de mise à jour : une
seule implémentation, aucun import différé.

- ``random_secret(name)`` : valeur secrète aléatoire pour un nom de variable ;
- ``defaulted_compose_vars(compose_text)`` : ``{nom: défaut}`` des
  ``${nom:-défaut}`` d'un texte de compose ;
- ``secret_values(compose_text)`` : valeur à donner à chacune — générée pour
  les secrets « placeholder », défaut conservé tel quel sinon ;
- ``is_secret_name`` / ``is_placeholder_secret`` : la règle de sélection du
  CLI (nom qui désigne un secret ET défaut qui ressemble à un placeholder) ;
- ``neutralization_updates(compose_text, env)`` : cette sélection à l'œuvre
  dans un ``.env`` — une valeur déjà choisie n'est jamais écrasée.
"""

import re
import secrets
import string
from collections.abc import Mapping

from cryptography.fernet import Fernet


# ── Règle de sélection : un défaut de compose est-il un secret « placeholder » ──
#
# Conservée à l'identique de l'ex ``_is_placeholder_secret`` d'actions.

# Le NOM de la variable désigne un secret…
_SECRET_NAME_RE = re.compile(
    r"(?:^|_)(?:SECRET|SECRETS|PASSWORD|PASSWD|PASS|PWD|PASSPHRASE|TOKEN|CREDENTIAL|CREDENTIALS|SALT)(?:$|_)"
    r"|(?:^|_)(?:PRIVATE|SIGNING|ENCRYPTION|ENCRYPT|API|FERNET|MASTER|SESSION|ACCESS|REFRESH|JWT|HMAC)_KEY(?:$|_)")
# … sauf quand un affixant de configuration l'en détourne (AUTH_MODE, *_NAME,
# *_URL, PUBLIC_KEY, PASSWORD_HASH_ITERATIONS…).
_NOT_SECRET_NAME_RE = re.compile(
    r"(?:^|_)(?:PUBLIC|KEYBOARD|PRIMARY|FOREIGN)(?:$|_)"
    r"|_(?:NAMES?|PATHS?|FILES?|URL|URI|DIRS?|ENABLED|ALGORITHMS?|ALGO|MODE|HEADERS?|PROMPT|HINT|"
    r"FIELDS?|IDS?|TTL|TIMEOUT|EXPIR(?:Y|ES|ATION)|ITERATIONS|ROUNDS|LENGTH|SIZE|SOURCE|TYPE|"
    r"FORMAT|ENCODING|PREFIX|SUFFIX|MESSAGE|QUESTION|POLICY|RULES?|MIN|MAX|STRENGTH)(?:$|_)")
# `${VAR:-défaut}` du docker-compose.yml.
_COMPOSE_DEFAULT_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}")
# Un défaut « jeton » : ni URL, ni DSN, ni liste, ni JSON — un simple mot de passe.
_TOKEN_DEFAULT_RE = re.compile(r"^[A-Za-z0-9!@#$%^&*+\-_.~?]{1,48}$")
# Défaut qui RESSEMBLE à un placeholder (insensible à la casse).
_PLACEHOLDER_SUBSTRINGS = (
    "changeme", "changeit", "change_me", "change-it", "admin123", "password", "passwd",
    "passw0rd", "secret", "placeholder", "insecure", "qwerty", "letmein", "hunter2",
    "example", "exemple", "tochange", "votre",
)
_PLACEHOLDER_WORDS = frozenset(
    "change changer achanger replace remplace admin root toor test tests demo dummy "
    "sample todo fixme please default x xx xxx xxxx".split())
# Défaut purement numérique : placeholder seulement pour un nom qui FINIT par un
# mot de secret (DB_PASS, *_KEY) — jamais PASSWORD_HASH_ITERATIONS.
_TRAILING_SECRET_RE = re.compile(r"(?:^|_)(?:PASS|PASSWORD|PASSWD|PWD|SECRET|TOKEN|PASSPHRASE|KEY)$")


def is_secret_name(name: str) -> bool:
    """True si le NOM de la variable désigne un secret (SECRET, PASSWORD, TOKEN,
    *_KEY…) sans affixant de configuration qui l'en détourne (*_URL, *_MODE,
    PUBLIC_*, *_ITERATIONS…)."""
    return bool(_SECRET_NAME_RE.search(name)) and not _NOT_SECRET_NAME_RE.search(name)


def is_placeholder_secret(name: str, default: str) -> bool:
    """True s'il faut neutraliser `${name:-default}` : le nom désigne un secret ET
    le défaut ressemble à un placeholder (changeme, admin123, password, secret,
    changeit…). Conservateur par construction : un faux négatif laisse un défaut
    faible (visible), un faux positif casserait l'app (DSN, mode d'auth…).
    """
    value = (default or "").strip().strip("\"'")
    if not value or not _TOKEN_DEFAULT_RE.match(value):
        return False
    if not is_secret_name(name):
        return False
    lowered = value.lower()
    if any(s in lowered for s in _PLACEHOLDER_SUBSTRINGS):
        return True
    if any(w in _PLACEHOLDER_WORDS for w in re.split(r"[^a-z0-9]+", lowered)):
        return True
    return value.isdigit() and _TRAILING_SECRET_RE.search(name) is not None


# ── Génération ───────────────────────────────────────────────────────────────


def random_secret(name: str) -> str:
    """Valeur secrète aléatoire pour `name` : clé Fernet valide pour les clés de
    chiffrement (format que l'app valide — cf. SECRETS_ENCRYPTION_KEY), sinon 32
    caractères alphanumériques (aucun caractère spécial : sûr dans un .env, une
    URL, un shell)."""
    if "ENCRYPTION_KEY" in name or "FERNET_KEY" in name:
        return Fernet.generate_key().decode()
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(32))


# ── Lecture du compose ───────────────────────────────────────────────────────


def defaulted_compose_vars(compose_text: str) -> dict[str, str]:
    """`{nom: défaut}` des variables utilisées avec `${nom:-défaut}` dans le
    texte de compose, en ordre d'apparition ; à nom égal, la première
    occurrence fait foi. Seule la forme `:-` est lue (ni `${nom}` seul, ni
    `${nom:?obligatoire}`, ni `$nom`)."""
    found: dict[str, str] = {}
    for name, default in _COMPOSE_DEFAULT_RE.findall(compose_text):
        found.setdefault(name, default)
    return found


def secret_values(compose_text: str) -> dict[str, str]:
    """Valeur à donner à chaque variable de `defaulted_compose_vars` : générée
    par `random_secret(nom)` quand un des défauts du compose est un secret
    « placeholder » (`is_placeholder_secret`), le défaut conservé tel quel
    sinon."""
    weak = {name for name, default in _COMPOSE_DEFAULT_RE.findall(compose_text)
            if is_placeholder_secret(name, default)}
    return {name: random_secret(name) if name in weak else default
            for name, default in defaulted_compose_vars(compose_text).items()}


def neutralization_updates(compose_text: str, env: Mapping[str, str]) -> dict[str, str]:
    """Mises à jour du `.env` qui neutralisent les secrets par défaut d'un
    compose — la sélection du CLI : pour chaque `${nom:-défaut}` dont le défaut
    est un placeholder de secret, une valeur aléatoire, sauf si `env` porte déjà
    une valeur choisie (autre chose que ce défaut). `{nom: valeur}` en ordre
    d'apparition ; vide s'il n'y a rien à neutraliser."""
    updates: dict[str, str] = {}
    for name, default in _COMPOSE_DEFAULT_RE.findall(compose_text):
        if name in updates or not is_placeholder_secret(name, default):
            continue
        current = (env.get(name) or "").strip().strip("\"'")
        if current and current.lower() != default.strip().strip("\"'").lower():
            continue                  # valeur choisie : conservée
        updates[name] = random_secret(name)
    return updates

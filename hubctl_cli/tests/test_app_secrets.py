# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de app_secrets — génération de secrets partagée CLI/moteur
(tâche 3 du plan « refonte du système de mise à jour — livraison 2 »).

Contrat :

- ``random_secret`` reproduit exactement l'ex ``_random_secret`` d'actions :
  clé Fernet valide pour les clés de chiffrement, 32 alphanumériques sinon ;
- ``defaulted_compose_vars`` lit les ``${NOM:-défaut}`` d'un texte de compose ;
- ``secret_values`` applique la règle de sélection EXISTANTE du CLI
  (``is_placeholder_secret`` : le nom désigne un secret ET le défaut
  ressemble à un placeholder — jamais un DSN, un mode d'auth, une clé
  publique…) et conserve les autres défauts tels quels ;
- ``actions`` délègue : le CLI et le moteur passent par le même module.
"""
import io

import pytest
from cryptography.fernet import Fernet
from rich.console import Console

from hubctl_cli import actions, env_manager
from hubctl_cli import app_secrets as sec


# ── random_secret ────────────────────────────────────────────────────────────


def test_random_secret_fernet_shape_for_encryption_keys():
    k = sec.random_secret("SECRETS_ENCRYPTION_KEY")
    assert len(k) == 44 and k.endswith("=")


def test_random_secret_fernet_key_is_valid_for_both_name_markers():
    for name in ("SECRETS_ENCRYPTION_KEY", "APP_ENCRYPTION_KEY", "AUTH_FERNET_KEY"):
        key = sec.random_secret(name)
        Fernet(key.encode())                 # lève ValueError si le format est invalide
        assert len(key) == 44 and key.endswith("=")


def test_random_secret_is_32_alphanumerics_otherwise():
    for name in ("DB_PASSWORD", "SECRET_KEY", "API_TOKEN", "KEY"):
        v = sec.random_secret(name)
        assert len(v) == 32 and v.isalnum(), name
    assert sec.random_secret("DB_PASSWORD") != sec.random_secret("DB_PASSWORD")


# ── defaulted_compose_vars ───────────────────────────────────────────────────


def test_defaulted_compose_vars_reads_only_the_defaulted_form():
    compose = (
        "services:\n"
        "  db:\n"
        "    environment:\n"
        "      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-app_password}\n"
        "      TZ: ${TZ:-Europe/Paris}\n"
        "      APP_HOST: ${APP_HOST:-}\n"
        '    ports:\n'
        '      - "${FRONTEND_PORT:-4250}:80"\n'
        "      - POSTGRES_PASSWORD=${POSTGRES_PASSWORD:-app_password}\n"   # doublon
        "      - OBLIGATOIRE=${MUST_BE_SET:?message}\n"
        "      - SANS_DEFAUT=${NO_DEFAULT}\n"
        "      - BRUT=$HOME\n"
    )
    assert sec.defaulted_compose_vars(compose) == {
        "POSTGRES_PASSWORD": "app_password", "TZ": "Europe/Paris",
        "APP_HOST": "", "FRONTEND_PORT": "4250",
    }


def test_defaulted_compose_vars_empty_without_matches():
    assert sec.defaulted_compose_vars("services: {}\n") == {}


# ── secret_values ────────────────────────────────────────────────────────────


def test_secret_values_replaces_only_secretish_defaults():
    v = sec.secret_values("x:\n  - ${POSTGRES_PASSWORD:-change}\n  - ${TZ:-Europe/Paris}\n")
    assert v["POSTGRES_PASSWORD"] != "change" and len(v["POSTGRES_PASSWORD"]) == 32
    assert v["TZ"] == "Europe/Paris"


def test_secret_values_generates_fernet_key_for_encryption_key():
    v = sec.secret_values("a: ${SECRETS_ENCRYPTION_KEY:-changeme}\n")
    Fernet(v["SECRETS_ENCRYPTION_KEY"].encode())
    assert len(v["SECRETS_ENCRYPTION_KEY"]) == 44


def test_secret_values_keeps_non_placeholder_defaults_verbatim():
    """Règle existante du CLI : seul un défaut qui RESSEMBLE à un placeholder
    est neutralisé — un défaut « réel », un DSN, un mode d'auth, une clé
    publique ou un réglage dérivé sont conservés à l'identique."""
    compose = (
        "a: ${API_TOKEN:-9f3kq2}\n"
        "b: ${SECRET_KEY:-}\n"
        "c: ${DATABASE_URL:-postgresql://app_user:app_password_secure_123@postgres:5432/app_db}\n"
        "d: ${AUTH_MODE:-password}\n"
        "e: ${PUBLIC_KEY:-changeme}\n"
        "f: ${PASSWORD_HASH_ITERATIONS:-10000}\n"
        "g: ${KEYCLOAK_URL:-https://auth.example.com}\n"
        "h: ${CORS_ORIGINS:-*}\n"
    )
    assert sec.secret_values(compose) == {
        "API_TOKEN": "9f3kq2", "SECRET_KEY": "", "AUTH_MODE": "password",
        "PUBLIC_KEY": "changeme", "PASSWORD_HASH_ITERATIONS": "10000",
        "DATABASE_URL": "postgresql://app_user:app_password_secure_123@postgres:5432/app_db",
        "KEYCLOAK_URL": "https://auth.example.com", "CORS_ORIGINS": "*",
    }


def test_secret_values_neutralizes_placeholders_hiding_in_longer_defaults():
    """« app_password » contient « password » : neutralisé, comme dans le CLI.
    Un jeton qui ne ressemble pas à un placeholder est conservé."""
    v = sec.secret_values("a: ${POSTGRES_PASSWORD:-app_password}\n"
                          "b: ${STATS_TOKEN:-stats-token}\n")
    assert v["POSTGRES_PASSWORD"] != "app_password" and len(v["POSTGRES_PASSWORD"]) == 32
    assert v["STATS_TOKEN"] == "stats-token"


def test_secret_values_neutralizes_when_any_occurrence_is_a_placeholder():
    """Parité avec la boucle du CLI : un même nom portant deux défauts est
    neutralisé dès qu'une de ses occurrences est un placeholder."""
    v = sec.secret_values("a: ${SECRET_KEY:-}\nb: ${SECRET_KEY:-changeme-please}\n")
    assert v["SECRET_KEY"] not in ("", "changeme-please")
    assert len(v["SECRET_KEY"]) == 32


# ── Règle de sélection (existante, partagée) ─────────────────────────────────


@pytest.mark.parametrize("name", [
    "SECRET_KEY", "ADMIN_PASSWORD", "JWT_SECRET", "API_TOKEN",
    "DB_PASS", "SIGNING_KEY", "ENCRYPTION_KEY", "CLIENT_SECRET",
])
def test_is_secret_name_oui(name):
    assert sec.is_secret_name(name) is True


@pytest.mark.parametrize("name", [
    "PUBLIC_KEY", "KEYCLOAK_URL", "PASSWORD_HASH_ITERATIONS",
    "AUTH_MODE", "APP_KEY", "MONKEY", "TZ",
])
def test_is_secret_name_non(name):
    assert sec.is_secret_name(name) is False


@pytest.mark.parametrize("name,default", [
    ("SECRET_KEY", "changeme-please"), ("POSTGRES_PASSWORD", "app_password"),
    ("DB_PASS", "1234"), ("ENCRYPTION_KEY", "0000"), ("SECRET", "secret"),
])
def test_is_placeholder_secret_oui(name, default):
    assert sec.is_placeholder_secret(name, default) is True


@pytest.mark.parametrize("name,default", [
    ("SECRET_KEY", ""), ("API_TOKEN", "9f3kq2"), ("PUBLIC_KEY", "changeme"),
    ("PASSWORD_HASH_ITERATIONS", "10000"), ("AUTH_MODE", "password"),
    ("DATABASE_URL", "postgresql://app_user:app_password_secure_123@postgres:5432/app_db"),
])
def test_is_placeholder_secret_non(name, default):
    assert sec.is_placeholder_secret(name, default) is False


# ── Sélection du CLI (neutralisation du .env) ────────────────────────────────

_COMPOSE = (
    "services:\n"
    "  api:\n"
    "    environment:\n"
    "      SECRET_KEY: ${SECRET_KEY:-changeme-please}\n"
    "      TZ: ${TZ:-Europe/Paris}\n"
    "      ADMIN_PASSWORD: ${ADMIN_PASSWORD:-admin123}\n"
)


def test_neutralization_updates_generates_placeholders_in_order():
    updates = sec.neutralization_updates(_COMPOSE, {})
    assert list(updates) == ["SECRET_KEY", "ADMIN_PASSWORD"]
    assert updates["SECRET_KEY"] != "changeme-please" and len(updates["SECRET_KEY"]) == 32
    assert updates["ADMIN_PASSWORD"] != "admin123" and len(updates["ADMIN_PASSWORD"]) == 32


def test_neutralization_updates_keeps_a_chosen_value():
    """Une clé déjà renseignée avec autre chose que le défaut n'est jamais
    écrasée ; le défaut lui-même (recopié, cas ou guillemets différents) est
    neutralisé."""
    updates = sec.neutralization_updates(_COMPOSE, {"SECRET_KEY": "choisi"})
    assert list(updates) == ["ADMIN_PASSWORD"]
    updates = sec.neutralization_updates(
        _COMPOSE, {"SECRET_KEY": '"ChangeMe-Please"', "ADMIN_PASSWORD": ""})
    assert list(updates) == ["SECRET_KEY", "ADMIN_PASSWORD"]


# ── Délégation du CLI ────────────────────────────────────────────────────────


def test_actions_wrappers_match_the_shared_module():
    assert len(actions._random_secret("DB_PASSWORD")) == 32
    assert len(actions._random_secret("SECRETS_ENCRYPTION_KEY")) == 44
    assert actions._is_placeholder_secret("SECRET_KEY", "changeme") is True
    assert actions._is_placeholder_secret("PUBLIC_KEY", "changeme") is False


def test_actions_neutralize_uses_the_shared_generator(monkeypatch, tmp_path):
    """Le CLI passe par le module partagé : la génération branchée dans
    app_secrets est celle retrouvée dans le .env écrit par actions."""
    (tmp_path / "docker-compose.yml").write_text(_COMPOSE)
    (tmp_path / ".env").write_text("APP_SLUG=demo\n")
    out = io.StringIO()
    monkeypatch.setattr(sec, "random_secret", lambda name: f"genere-{name}")
    done = actions._neutralize_default_secrets(Console(file=out, width=200), tmp_path)
    assert done == ["SECRET_KEY", "ADMIN_PASSWORD"]
    env = env_manager.read_env(tmp_path / ".env")
    assert env["SECRET_KEY"] == "genere-SECRET_KEY"
    assert env["ADMIN_PASSWORD"] == "genere-ADMIN_PASSWORD"
    assert env["APP_SLUG"] == "demo"
    assert "genere-" not in out.getvalue()      # annoncés par leur nom, jamais leur valeur

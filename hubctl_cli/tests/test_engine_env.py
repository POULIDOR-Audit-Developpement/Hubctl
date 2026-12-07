# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_env — fusion du ``.env`` et variables obligatoires
(tâche 4 du plan « refonte du système de mise à jour », spéc §7-1).

Contrat : le ``.env`` final est calculé **une seule fois** à la préparation
(la bascule ne repasse jamais par ``sync-env``) — les lignes actuelles sont
conservées à l'identique (ordre et valeurs), les nouvelles clés de l'exemple
sont ajoutées en fin, les clés retirées sont signalées mais restent (jamais
de perte de secret), et les variables obligatoires (``${VAR:?…}`` des
composes) dont la valeur finale est vide sont demandées à l'approbation —
jamais un démarrage qui échoue.
"""
from hubctl_cli import engine_env as env


# ── Lecture ──────────────────────────────────────────────────────────────────


def test_parse_env_skips_comments_and_blank_lines():
    parsed = env.parse_env("# commentaire\n\nA=1\nB=deux mots\nC=\nni égal\n")
    assert parsed == {"A": "1", "B": "deux mots", "C": ""}


# ── Variables obligatoires des composes ──────────────────────────────────────


def test_required_vars_regex():
    compose = (
        "services:\n"
        "  db:\n"
        "    - POSTGRES_PASSWORD=${POSTGRES_PASSWORD:?definis le mot de passe}\n"
        "    - X=${OPTIONAL:-defaut}\n"
        "    - Y=${ALSO_REQUIRED:?manquant}\n"
    )
    assert env.required_vars(compose) == {"POSTGRES_PASSWORD", "ALSO_REQUIRED"}
    assert env.required_vars("rien à signaler") == set()


# ── Fusion ───────────────────────────────────────────────────────────────────


def test_merge_preserves_values_and_adds_new_keys():
    m = env.merge_env("A=1\nB=2\nNEW=x\n", "A=9\nB=\nOLD=o\n", set())
    assert m.added == ["NEW"] and m.removed == ["OLD"]
    parsed = env.parse_env(m.text)
    assert parsed == {"A": "9", "B": "", "OLD": "o", "NEW": "x"}


def test_missing_required_counts_keys_absent_from_both_files():
    m = env.merge_env("A=1\n", "A=1\n", {"A", "BRAND_NEW"})
    assert m.missing_required == ["BRAND_NEW"]
    assert env.parse_env(env.apply_values(m.text, {"BRAND_NEW": "v"}))["BRAND_NEW"] == "v"


def test_missing_required_flags_empty_value_even_when_key_present():
    # clé obligatoire présente mais vide dans l'actuel : l'exemple ne la
    # renseigne pas (B=) — elle reste demandée à l'approbation
    m = env.merge_env("A=1\nB=\n", "A=9\nB=\n", {"A", "B"})
    assert m.missing_required == ["B"]
    # une valeur renseignée n'est jamais signalée
    m2 = env.merge_env("A=1\nB=2\n", "A=9\nB=fort\n", {"A", "B"})
    assert m2.missing_required == []


def test_merge_is_idempotent():
    example, current = "A=1\nB=2\n", "A=9\n"
    first = env.merge_env(example, current, set())
    second = env.merge_env(example, first.text, set())
    assert second.text == first.text
    assert second.added == [] and second.removed == []


def test_merge_keeps_current_lines_verbatim():
    current = "# postgre local\nPOSTGRES_PASSWORD=secret\n\nOLD=o\n"
    m = env.merge_env("NEW=x\n", current, set())
    assert m.text.splitlines()[:4] == current.splitlines()
    assert m.text.endswith("NEW=x\n")


# ── Écriture des valeurs fournies à l'approbation ────────────────────────────


def test_apply_values_replaces_then_appends():
    text = "A=1\n# commentaire\nB=2\n"
    out = env.apply_values(text, {"B": "9", "NEW": "x"})
    assert env.parse_env(out) == {"A": "1", "B": "9", "NEW": "x"}
    assert out.splitlines()[0] == "A=1"
    assert "# commentaire" in out

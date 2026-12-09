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

Le ``.env`` d'une installation naît de l'``.env.example``
(:func:`engine_env.render_app_env`) : secrets générés, port HTTPS déduit, et
les clés que l'hôte sait mieux que l'appelant (livraison 3, tâche 1) —
variantes historiques des clés, ``HOST_UID``.
"""
import os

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


# ── Le .env d'une installation (livraison 2, tâche 9) ────────────────────────


def test_render_app_env_generates_secret_placeholders_of_the_compose():
    """Les variables du compose encore à leur placeholder de secret reçoivent
    la valeur que ``app_secrets.secret_values`` génère — déclarée vide par
    l'exemple ou absente de lui (le compose résoudrait son défaut faible) ;
    les défauts NON secrets du compose ne sont jamais recopiés dans le
    ``.env`` (ils restent ceux du compose, et suivent ses évolutions)."""
    compose = ("services:\n"
               "  api:\n"
               "    environment:\n"
               "      - JWT_SECRET=${JWT_SECRET:-changeme}\n"
               "      - API_KEY=${API_KEY:-change}\n"
               "      - TZ=${TZ:-Europe/Paris}\n")
    parsed = env.parse_env(env.render_app_env("APP_SLUG=\nJWT_SECRET=\n",
                                              {"APP_SLUG": "monapp"}, compose))
    assert parsed["JWT_SECRET"] not in ("", "changeme")
    assert len(parsed["JWT_SECRET"]) == 32                    # alphanumérique
    assert parsed["API_KEY"] not in ("", "change")            # absente de l'exemple : ajoutée
    assert len(parsed["API_KEY"]) == 32
    assert "TZ" not in parsed                                 # défaut non secret : jamais recopié
    assert parsed["APP_SLUG"] == "monapp"


def test_render_app_env_keeps_chosen_secrets_and_caller_values():
    """Les valeurs déjà choisies gagnent toujours : un secret fourni par
    l'appelant est gardé (la génération par nom ne s'applique que quand
    ``values`` ne le fournit pas), et une valeur qui n'est pas un placeholder
    n'est jamais écrasée par la lecture du compose."""
    compose = "x:\n  - MAIL_PASSWORD=${MAIL_PASSWORD:-changeme}\n"
    example = "APP_SLUG=\nPOSTGRES_PASSWORD=change\nMAIL_PASSWORD=changeme\n"
    values = {"APP_SLUG": "monapp", "POSTGRES_PASSWORD": "motdepasseadmin",
              "MAIL_PASSWORD": "motdepassechoisi"}
    parsed = env.parse_env(env.render_app_env(example, values, compose))
    assert parsed["POSTGRES_PASSWORD"] == "motdepasseadmin"        # fourni : gardé
    assert parsed["MAIL_PASSWORD"] == "motdepassechoisi"          # choisi : jamais écrasé


def test_render_app_env_placeholder_recopied_from_another_example_is_replaced():
    """L'exemple porte un placeholder de secret différent de celui du compose
    (``change`` contre ``changeme``) : la valeur effective reste un défaut
    public — elle est remplacée par la valeur générée."""
    compose = "x:\n  - SMTP_PASSWORD=${SMTP_PASSWORD:-changeme}\n"
    parsed = env.parse_env(env.render_app_env("SMTP_PASSWORD=change\n", {}, compose))
    assert parsed["SMTP_PASSWORD"] not in ("", "change", "changeme")


def test_render_app_env_builds_database_url_from_postgres_settings():
    """``DATABASE_URL`` déclarée par l'exemple — vide, ou portant le mot de
    passe public de l'exemple — et que ``values`` ne fournit pas : elle est
    reconstruite depuis les réglages base du ``.env``
    (``postgresql://<user>:<pwd>@<POSTGRES_HOST>:<port>/<db>``, mot de passe
    généré) ; le schéma d'un gabarit qui en portait un (pilote asyncpg) est
    conservé. Absente de l'exemple : jamais inventée — le compose garde son
    propre défaut. Réglages absents de l'exemple : défauts du compose, puis
    ceux du parc (``app_user``, ``5432``, ``app_db``)."""
    example = ("APP_SLUG=\nPOSTGRES_HOST=app-postgres\nPOSTGRES_USER=app_user\n"
               "POSTGRES_PASSWORD=change\nPOSTGRES_DB=app_db\nPOSTGRES_PORT=5433\n"
               "DATABASE_URL=\n")
    parsed = env.parse_env(env.render_app_env(example, {"APP_SLUG": "monapp"}, ""))
    assert parsed["DATABASE_URL"] == (
        f"postgresql://app_user:{parsed['POSTGRES_PASSWORD']}@app-postgres:5433/app_db")
    assert parsed["POSTGRES_PASSWORD"] != "change"
    # gabarit portant une URL complète : schéma conservé, mot de passe suivi
    templated = example.replace(
        "DATABASE_URL=\n",
        "DATABASE_URL=postgresql+asyncpg://app_user:exemple@db:5432/app_db\n")
    parsed = env.parse_env(env.render_app_env(templated, {}, ""))
    assert parsed["DATABASE_URL"] == (
        f"postgresql+asyncpg://app_user:{parsed['POSTGRES_PASSWORD']}@app-postgres:5433/app_db")
    # absente de l'exemple : jamais inventée
    parsed = env.parse_env(env.render_app_env("APP_SLUG=\nPOSTGRES_PASSWORD=change\n",
                                              {}, ""))
    assert "DATABASE_URL" not in parsed
    # réglages base absents de l'exemple : défauts du compose, puis du parc
    compose = ("x:\n"
               "  - POSTGRES_HOST=${POSTGRES_HOST:-db}\n"
               "  - POSTGRES_DB=${POSTGRES_DB:-app_db}\n")
    parsed = env.parse_env(env.render_app_env("DATABASE_URL=\n", {}, compose))
    assert parsed["DATABASE_URL"] == (
        f"postgresql://app_user:{parsed['POSTGRES_PASSWORD']}@db:5432/app_db")


def test_render_app_env_enables_https_only_when_the_key_is_absent():
    """HTTPS par défaut (spec 19/09) : ``HTTPS_ENABLED=true`` est AJOUTÉ quand
    l'exemple ne déclare pas la clé ; une clé déclarée est respectée telle
    quelle — ``false`` compris (une app qui veut du HTTP le déclare), vide
    compris (le compose applique son propre défaut)."""
    parsed = env.parse_env(env.render_app_env("APP_SLUG=\n", {"APP_SLUG": "monapp"}, ""))
    assert parsed["HTTPS_ENABLED"] == "true"
    assert env.parse_env(env.render_app_env("APP_SLUG=\nHTTPS_ENABLED=false\n", {}, ""))[
        "HTTPS_ENABLED"] == "false"
    assert env.parse_env(env.render_app_env("APP_SLUG=\nHTTPS_ENABLED=\n", {}, ""))[
        "HTTPS_ENABLED"] == ""


def test_render_app_env_https_port_rules_and_shape():
    """``FRONTEND_HTTPS_PORT`` = ``FRONTEND_PORT`` + 1 seulement quand la clé
    est vide : fournie par l'appelant ou déclarée par l'exemple, elle est
    gardée ; sans port HTTP (absent ou illisible), rien n'est déduit. Les
    lignes de l'exemple (commentaires compris) restent à leur place, les clés
    remplacées le sont sur place, les nouvelles vont en fin de fichier."""
    example = "# ports\nFRONTEND_PORT=4201\nFRONTEND_HTTPS_PORT=\n"
    text = env.render_app_env(example, {}, "")
    assert text.splitlines()[:3] == ["# ports", "FRONTEND_PORT=4201",
                                     "FRONTEND_HTTPS_PORT=4202"]
    assert text.endswith("\n")
    assert env.parse_env(env.render_app_env(example, {"FRONTEND_HTTPS_PORT": "4300"}, ""))[
        "FRONTEND_HTTPS_PORT"] == "4300"                    # fourni : gardé
    declared = "FRONTEND_PORT=4201\nFRONTEND_HTTPS_PORT=4301\n"
    assert env.parse_env(env.render_app_env(declared, {}, ""))[
        "FRONTEND_HTTPS_PORT"] == "4301"                    # déclaré : gardé
    assert "FRONTEND_HTTPS_PORT" not in env.parse_env(
        env.render_app_env("APP_SLUG=\n", {}, ""))          # pas de port HTTP
    assert "FRONTEND_HTTPS_PORT" not in env.parse_env(
        env.render_app_env("FRONTEND_PORT=auto\n", {}, ""))  # port HTTP illisible


# ── Clés que l'hôte sait : variantes historiques et HOST_UID (livraison 3, tâche 1) ──
# Le Hub (ajout depuis le catalogue) n'envoie ni l'une ni l'autre : le moteur
# les fournit — ce que la CLI mettait dans la requête, par défaut côté moteur.


def test_render_app_env_applies_key_variants():
    text = env.render_app_env("APP_SLUG=\nAPI_PORT=\nAPP_PORT=\n", {"APP_SLUG": "a", "API_PORT": "9101"}, "")
    assert env.parse_env(text)["APP_PORT"] == "9101"


def test_render_app_env_defaults_host_uid():
    text = env.render_app_env("APP_SLUG=\nHOST_UID=\n", {"APP_SLUG": "a"}, "")
    assert env.parse_env(text)["HOST_UID"] == str(os.getuid())


def test_render_app_env_key_variants_follow_their_canonical_key():
    """Chaque variante déclarée par l'exemple prend la valeur de sa clé
    canonique — celle des ``values`` sinon celle de l'exemple ; une variante
    que l'exemple ne déclare pas ne naît jamais, une variante fournie par
    l'appelant garde sa valeur, et sans valeur canonique rien n'est posé."""
    example = ("API_PORT=\nAPP_PORT=1\nAPP_PORT_API=2\n"
               "HOST_IP=\nAPP_HOST=ailleurs\nSERVER_IP=ailleurs\n")
    parsed = env.parse_env(env.render_app_env(
        example, {"API_PORT": "9101", "HOST_IP": "192.0.2.10"}, ""))
    assert (parsed["APP_PORT"], parsed["APP_PORT_API"]) == ("9101", "9101")
    assert (parsed["APP_HOST"], parsed["SERVER_IP"]) == ("192.0.2.10", "192.0.2.10")
    # la valeur canonique de l'exemple, sans valeur fournie
    example_port = "API_PORT=9000\nAPP_PORT=1\n"
    assert env.parse_env(env.render_app_env(example_port, {}, ""))["APP_PORT"] == "9000"
    # fournie par l'appelant : gardée telle quelle
    assert env.parse_env(env.render_app_env(
        example_port, {"API_PORT": "9101", "APP_PORT": "7000"}, ""))["APP_PORT"] == "7000"
    # non déclarée par l'exemple : jamais inventée
    assert "APP_PORT" not in env.parse_env(env.render_app_env("API_PORT=\n", {"API_PORT": "9101"}, ""))
    # aucune valeur canonique : la ligne de l'exemple reste
    assert env.parse_env(env.render_app_env("APP_PORT=1\n", {}, ""))["APP_PORT"] == "1"


def test_render_app_env_host_uid_wins_only_when_not_provided():
    """``HOST_UID`` vaut le uid du compte qui fait tourner le moteur — même
    quand l'exemple ne le déclare pas (la CLI l'envoyait toujours dans sa
    requête) ; une valeur fournie par l'appelant gagne toujours."""
    parsed = env.parse_env(env.render_app_env("APP_SLUG=\n", {"APP_SLUG": "a"}, ""))
    assert parsed["HOST_UID"] == str(os.getuid())
    parsed = env.parse_env(env.render_app_env("HOST_UID=1000\n", {"HOST_UID": "1042"}, ""))
    assert parsed["HOST_UID"] == "1042"

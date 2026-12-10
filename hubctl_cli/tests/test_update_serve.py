# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de update_serve — statut (Task 1), état/exécution du job (Task 2),
serveur HTTP + branchage CLI `update --serve` (Task 3).

Chaque scénario monte un « parc » factice dans tmp_path : un méta git avec
VERSION + un submodule HUB_base initialisé depuis un dépôt bare (origin).
Contrat collect_update_status (spec §5.1, consommé par GET /update/status) :
{"service": "ok", "checked_at": <ISO8601>, "meta": <component>,
 "components": {rel_path: <component>}}.
Contrat job legacy (tâche 14 — adaptateurs du moteur) : POST /update/run
crée un job auto-approuvé dans le journal du moteur → (202, {"job":
running}) ou (409, "update deja en cours") ; GET /update/job traduit le
dernier job ``hub`` du journal (success/failed/running/idle) — forme et
codes inchangés pour HUB_base. Le cycle historique
(update_state.json + subprocess direct du démon) est RETIRÉ : l'état
des jobs vit dans ~/.config/hubctl/journal/<id>/ (tests détaillés dans
test_engine_serve.py).
Contrat HTTP (spec §4.1) : GET /health sans auth, GET /update/status
(?refresh=1 → force), GET /update/job, POST /update/run — auth header
X-Atelier-Token (401 absent / 403 invalide), même recette atelier_serve.
Task 4 (auto-repair) : GET /repair/status (état disque du dernier cycle,
404 {"state": "idle"} si jamais de cycle), POST /repair/run (cycle async,
409 si job update ou cycle repair en cours), POST /repair/apply (remède
par identifiant de la whitelist du moteur — jamais une commande).
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from hubctl_cli import engine_journal as jrn
from hubctl_cli import park_checks, repair_engine
from hubctl_cli import update_serve


# ── Helpers (recopiés de test_park_checks.py) ───────────────────────────────


def _git(*args: str, cwd: Path) -> None:
    import subprocess

    subprocess.run(["git", *args], cwd=cwd, check=True,
                   capture_output=True, text=True)


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-b", "main", cwd=path)
    _git("config", "user.email", "test@test.local", cwd=path)
    _git("config", "user.name", "test", cwd=path)
    # les dépôts « origin » de test acceptent les push (worktree mis à jour)
    _git("config", "receive.denyCurrentBranch", "updateInstead", cwd=path)
    return path


def _commit(path: Path, name: str, msg: str) -> None:
    (path / name).write_text(f"{msg}\n")
    _git("add", "-A", cwd=path)
    _git("commit", "-m", msg, cwd=path)


def _init_repo_with_origin(tmp_path: Path, name: str = "repo") -> tuple[Path, Path]:
    """(work, origin) : clone main + bare servant d'origin."""
    work = tmp_path / name
    origin = tmp_path / f"{name}-origin.git"
    origin.mkdir()
    _git("init", "--bare", "-b", "main", cwd=origin)  # origin = dépôt bare
    _init_repo(work)
    _git("remote", "add", "origin", str(origin), cwd=work)
    _commit(work, "VERSION", "1.0.0")
    _git("push", "-u", "origin", "main", cwd=work)
    return work, origin


def _make_parc(tmp_path: Path) -> tuple[Path, Path, Path]:
    """(parc, sub_checkout, sub_origin) : méta VERSION 1.0.0 + submodule
    HUB_base initialisé (cloné depuis un bare), aligné sur origin/main."""
    _sub, sub_origin = _init_repo_with_origin(tmp_path, "sub")
    parc, _parc_origin = _init_repo_with_origin(tmp_path, "parc")
    _git("-c", "protocol.file.allow=always", "submodule", "add",
         str(sub_origin), "HUB_base", cwd=parc)
    _git("config", "protocol.file.allow", "always", cwd=parc)
    _git("commit", "-am", "add submodule", cwd=parc)
    return parc, parc / "HUB_base", sub_origin


def _make_deployment(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Déploiement réel (calque test_park_checks.py) : ``git clone`` du méta
    + ``submodule update --init``.

    Reproduit un clone public frais (VM 26/11) : HUB_base est en HEAD
    DÉTACHÉ sur le gitlink du méta, avec une branche locale ``main`` laissée
    par le clone. C'est l'état « déploiement qui suit les releases du
    méta » — l'opposé du HEAD ATTACHÉ de :func:`_make_parc` (checkout de
    développement). Retourne (méta, HUB_base, hub_origin).
    """
    hub_origin = _init_repo(tmp_path / "origin_hub")
    _commit(hub_origin, "README.md", "hub origin v1")
    _commit(hub_origin, "docker-compose.yml", "hub origin v2")
    meta_origin = _init_repo(tmp_path / "origin_meta")
    _commit(meta_origin, "README.md", "meta origin")
    _git("-c", "protocol.file.allow=always", "submodule", "add",
         str(hub_origin), "HUB_base", cwd=meta_origin)
    _git("commit", "-am", "add submodule", cwd=meta_origin)

    meta = tmp_path / "meta"
    _git("clone", str(meta_origin), str(meta), cwd=tmp_path)
    _git("config", "protocol.file.allow", "always", cwd=meta)
    _git("submodule", "update", "--init", "--recursive", cwd=meta)
    return meta, meta / "HUB_base", hub_origin


@pytest.fixture(autouse=True)
def _reset_update_serve_state():
    """Cache statut + flag repair sont module-level : chaque test repart à froid."""
    update_serve._STATUS_CACHE = None
    update_serve._STATUS_TS = 0.0
    yield
    update_serve._STATUS_CACHE = None
    update_serve._STATUS_TS = 0.0
    update_serve._REPAIR_RUNNING.clear()  # aucun état mémoire résiduel (garde par dossier)


# ── Collecte du statut ──────────────────────────────────────────────────────


def test_status_up_to_date(tmp_path):
    """Parc aligné : méta à jour (behind 0, version locale lue)."""
    parc, _sub, _sub_origin = _make_parc(tmp_path)
    status = update_serve.collect_update_status(parc)
    assert status["service"] == "ok"
    assert status["meta"]["update_available"] is False
    assert status["meta"]["commits_behind"] == 0
    assert status["meta"]["version"] == "1.0.0"
    assert status["meta"]["drifted"] == []
    assert "HUB_base" in status["components"]
    assert status["components"]["HUB_base"]["update_available"] is False


def test_status_behind(tmp_path):
    """Un commit poussé côté origin → update_available + version_target."""
    parc, _sub, sub_origin = _make_parc(tmp_path)
    # clone jetable : pousser VERSION 2.0.0 sur l'origin du submodule
    throwaway = tmp_path / "throwaway"
    _git("clone", str(sub_origin), str(throwaway), cwd=tmp_path)
    _git("config", "user.email", "test@test.local", cwd=throwaway)
    _git("config", "user.name", "test", cwd=throwaway)
    (throwaway / "VERSION").write_text("2.0.0\n")
    _git("add", "-A", cwd=throwaway)
    _git("commit", "-m", "2.0.0", cwd=throwaway)
    _git("push", "origin", "main", cwd=throwaway)

    status = update_serve.collect_update_status(parc)
    comp = status["components"]["HUB_base"]
    assert comp["update_available"] is True
    assert comp["commits_behind"] == 1
    assert comp["version_target"] == "2.0.0"
    # Non-régression (statut honnête) : un checkout de développement est
    # BRANCHÉ → deployment is False, l'update reste annoncée normalement.
    assert comp["deployment"] is False


def test_status_deployment_behind_no_false_positive(tmp_path):
    """Cas 1 — déploiement (HEAD détaché) + origin/main en avance : PAS de
    « mise à jour disponible ».

    Retour VM 26/11 : un déploiement suit les RELEASES du méta (gitlink) —
    `hubctl update hub` réaligne le pointeur, il ne « tire » jamais
    origin/main du submodule. Annoncer ``commits_behind > 0`` comme une
    mise à jour disponible y était un faux positif PERMANENT : le statut
    doit rester honnête (``commits_behind`` reste affiché, mais
    ``update_available`` est False et ``deployment`` True).
    """
    parc, _sub, hub_origin = _make_deployment(tmp_path)
    # origin/main du submodule avance d'un commit (release non encore
    # réalignée côté méta) — l'état qui déclenchait le faux positif
    throwaway = tmp_path / "throwaway"
    _git("clone", str(hub_origin), str(throwaway), cwd=tmp_path)
    _git("config", "user.email", "test@test.local", cwd=throwaway)
    _git("config", "user.name", "test", cwd=throwaway)
    (throwaway / "VERSION").write_text("2.0.0\n")
    _git("add", "-A", cwd=throwaway)
    _git("commit", "-m", "2.0.0", cwd=throwaway)
    _git("push", "origin", "main", cwd=throwaway)

    status = update_serve.collect_update_status(parc)
    comp = status["components"]["HUB_base"]
    assert comp["deployment"] is True          # HEAD détaché (déploiement)
    assert comp["commits_behind"] > 0          # le retard reste MESURÉ
    assert comp["update_available"] is False   # …sans faux « à mettre à jour »


def test_status_deployment_aligned(tmp_path):
    """Cas 2 — déploiement aligné sur son gitlink : statut serein,
    deployment True, aucune mise à jour annoncée."""
    parc, _sub, _hub_origin = _make_deployment(tmp_path)
    status = update_serve.collect_update_status(parc)
    comp = status["components"]["HUB_base"]
    assert comp["deployment"] is True
    assert comp["commits_behind"] == 0
    assert comp["update_available"] is False


def test_meta_drifted_submodule_gitlink(tmp_path):
    """Gitlink méta ≠ HEAD local d'un submodule → drifted + update_available.

    Le submodule avance localement (commit non référencé par le gitlink
    méta) : ``commits_behind`` du méta reste 0 mais une mise à jour
    réalignera les pointeurs → spec §5.1 veut le méta « à mettre à jour ».
    """
    parc, sub, _sub_origin = _make_parc(tmp_path)
    (sub / "VERSION").write_text("1.1.0-local\n")
    _git("add", "-A", cwd=sub)
    _git("commit", "-m", "avance locale", cwd=sub)

    status = update_serve.collect_update_status(parc)
    # le submodule lui-même n'a pas de retard sur son origin…
    assert status["components"]["HUB_base"]["update_available"] is False
    # …mais le gitlink méta ne pointe plus son HEAD local → drift
    assert status["meta"]["drifted"] == ["HUB_base"]
    assert status["meta"]["update_available"] is True
    # Non-régression (statut honnête) : le méta d'un checkout de dev est
    # BRANCHÉ → deployment False, la logique drift/behind reste inchangée.
    assert status["meta"]["deployment"] is False


def test_status_dirty(tmp_path):
    """Fichier non commité dans le méta → dirty is True."""
    parc, _sub, _sub_origin = _make_parc(tmp_path)
    (parc / "VERSION").write_text("modifié localement\n")
    status = update_serve.collect_update_status(parc)
    assert status["meta"]["dirty"] is True


def test_status_dirty_ignores_untracked(tmp_path):
    """Fichier NON SUIVI seul → dirty is False.

    Bug 1 (volet dirty-check) : « sale » = fichiers SUIVIS modifiés,
    même définition que ``park_checks._dirty_tracked`` (pré-checks
    ``update hub``). Un artefact runtime non suivi (ex. ``secrets/``,
    uploads) ne doit pas afficher un arbre « sale » permanent dans
    l'UI Mises à jour avec un remède « committer ou nettoyer »
    inapplicable à un secret.
    """
    parc, _sub, _sub_origin = _make_parc(tmp_path)
    (parc / "secrets").mkdir()
    (parc / "secrets" / "atelier_token").write_text("token\n")
    status = update_serve.collect_update_status(parc)
    assert status["meta"]["dirty"] is False


def test_status_fetch_failure_isolated_per_component(tmp_path):
    """Origin HS (chmod 000) : error sur le composant, statut global intact."""
    parc, _sub, sub_origin = _make_parc(tmp_path)
    try:
        sub_origin.chmod(0o000)
        status = update_serve.collect_update_status(parc)
    finally:
        sub_origin.chmod(0o755)
    comp = status["components"]["HUB_base"]
    assert comp["error"] is not None
    assert comp["error"].startswith("fetch failed")  # prefix + détail stderr
    # refs locales : rien de nouveau connu → pas de « mise à jour » annoncée
    assert comp["update_available"] is False
    assert "meta" in status
    assert status["meta"]["error"] is None


def test_status_version_from_package_json(tmp_path):
    """Composant JS (HUBCSS…) : version lue depuis package.json."""
    parc, _sub, _sub_origin = _make_parc(tmp_path)
    sub = parc / "HUB_base"
    (sub / "VERSION").unlink()
    (sub / "package.json").write_text('{"version": "0.5.0"}\n')
    _git("add", "-A", cwd=sub)
    _git("commit", "-m", "package.json", cwd=sub)

    status = update_serve.collect_update_status(parc)
    assert status["components"]["HUB_base"]["version"] == "0.5.0"


def test_status_cache_ttl(monkeypatch, tmp_path):
    """TTL 60 s : deux appels sans force = un seul cycle de fetch ; force recalcul."""
    parc, _sub, _sub_origin = _make_parc(tmp_path)
    fetches: list[list[str]] = []
    real_run = park_checks._run

    def spy(*args, **kwargs):
        if args[:2] == ("git", "fetch"):
            fetches.append(list(args))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(park_checks, "_run", spy)

    update_serve.collect_update_status(parc)
    first_round = len(fetches)
    assert first_round > 0

    update_serve.collect_update_status(parc)  # cache hit : aucun fetch de plus
    assert len(fetches) == first_round

    update_serve.collect_update_status(parc, force=True)  # force : refetch
    assert len(fetches) > first_round


def test_status_collect_parallel(monkeypatch, tmp_path):
    """Cache miss (force=True) : la collecte des statuts (méta + submodules)
    est PARALLÉLISÉE — chaque ``_component_status`` fait un ``git fetch``
    réseau (~1,7 s × 7 dépôts ≈ 11 s en séquentiel, retour diagnostic).
    La fake ci-dessous trace la concurrence réelle (compteur d'activité
    sous Lock, sleep 0,2 s) : au moins 2 tâches doivent se chevaucher
    (une implémentation séquentielle donne peak = 1) et la durée totale
    doit rester sous la somme des durées individuelles."""
    rels = ["HUB_base", "HUBCSS", "APPS/alpha", "APPS/beta", "DOCS_PORTAIL"]
    for rel in rels:
        (tmp_path / rel).mkdir(parents=True)
    monkeypatch.setattr(update_serve.park_checks, "_submodule_paths",
                        lambda _root: set(rels))

    lock = threading.Lock()
    state = {"active": 0, "peak": 0}

    def fake_status(parc_root: Path, rel: str) -> dict:
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.2)
        with lock:
            state["active"] -= 1
        return {
            "name": parc_root.name if rel == "." else Path(rel).name,
            "path": rel,
            "version": None,
            "version_target": None,
            "branch": None,
            "commits_behind": 0,
            "dirty": False,
            "drifted": [],
            "deployment": False,
            "update_available": False,
            "error": None,
        }

    monkeypatch.setattr(update_serve, "_component_status", fake_status)

    start = time.monotonic()
    status = update_serve.collect_update_status(tmp_path, force=True)
    elapsed = time.monotonic() - start

    # méta + les 5 submodules initialisés (répertoires présents) collectés
    assert status["meta"]["path"] == "."
    assert sorted(status["components"]) == sorted(rels)
    assert state["peak"] >= 2  # concurrence prouvée (séquentiel → 1)
    assert elapsed < 0.2 * (1 + len(rels))  # < somme des durées individuelles


# ── Statut d'UNE app gérée (cible origin/main, plan 3.127.2) ────────────────


def _make_app(tmp_path: Path, parc: Path, slug: str, *,
              declared_slug: str | None = None,
              origin_version: str = "10.0.0",
              local_version: str = "9.9.9") -> Path:
    """App gérée factice sous ``APPS/<slug>`` : repo git avec ``.env``
    (``APP_SLUG=``) + VERSION locale ``9.9.9``, et un origin bare dont
    ``main`` porte VERSION ``10.0.0`` poussée par un clone jetable (même
    recette que ``test_status_behind``). ``declared_slug`` différent de
    ``slug`` fabrique l'anomalie ``slug_mismatch`` (le ``.env`` désigne
    une autre app). Retourne le dossier de l'app."""
    app = parc / "APPS" / slug
    app.mkdir(parents=True)
    _git("init", "-b", "main", cwd=app)
    _git("config", "user.email", "test@test.local", cwd=app)
    _git("config", "user.name", "test", cwd=app)
    origin = tmp_path / f"origin-{slug}.git"
    origin.mkdir()
    _git("init", "--bare", "-b", "main", cwd=origin)
    _git("remote", "add", "origin", str(origin), cwd=app)
    (app / ".env").write_text(f"APP_SLUG={declared_slug or slug}\n",
                              encoding="utf-8")
    (app / "VERSION").write_text(f"{local_version}\n", encoding="utf-8")
    _git("add", "-A", cwd=app)
    _git("commit", "-m", "app locale", cwd=app)
    _git("push", "-u", "origin", "main", cwd=app)
    # origin/main avance d'un commit : la VERSION cible n'est pas tirée
    throwaway = tmp_path / f"throwaway-{slug}"
    _git("clone", str(origin), str(throwaway), cwd=tmp_path)
    _git("config", "user.email", "test@test.local", cwd=throwaway)
    _git("config", "user.name", "test", cwd=throwaway)
    (throwaway / "VERSION").write_text(f"{origin_version}\n", encoding="utf-8")
    _git("add", "-A", cwd=throwaway)
    _git("commit", "-m", origin_version, cwd=throwaway)
    _git("push", "origin", "main", cwd=throwaway)
    return app


def test_app_status_ok(tmp_path):
    """GET /update/app-status : la cible est la VERSION de ``origin/main``
    (ce que le moteur applique réellement), pas un tag GitHub — entry
    ``_component_status`` enrichie de ``slug`` et ``checked_at``, verdict
    git (``update_available``, ``commits_behind``)."""
    parc = tmp_path / "parc"
    parc.mkdir()
    _make_app(tmp_path, parc, "alpha")
    with _running_server(tmp_path, parc=parc) as srv:
        code, payload = _request(srv["port"], "GET",
                                 "/update/app-status?slug=alpha")
    assert code == 200
    assert payload["slug"] == "alpha"
    assert payload["version"] == "9.9.9"
    assert payload["version_target"] == "10.0.0"
    assert payload["update_available"] is True  # origin/main en avance
    assert payload["commits_behind"] >= 1
    assert payload["error"] is None
    datetime.fromisoformat(payload["checked_at"])  # ISO8601 lisible


def test_app_status_not_found(tmp_path):
    """Slug sans dossier dans ``APPS/`` → 404 ``{"error": "not_found"}`` :
    l'app n'est pas clonée sur l'hôte (Review Focus 1) — le Hub dégradera
    proprement, jamais de 500 ni de levée."""
    parc = tmp_path / "parc"
    parc.mkdir()
    with _running_server(tmp_path, parc=parc) as srv:
        code, payload = _request(srv["port"], "GET",
                                 "/update/app-status?slug=ghost")
    assert code == 404
    assert payload == {"error": "not_found"}


def test_app_status_slug_mismatch_400(tmp_path):
    """Dossier ``APPS/<slug>`` déclarant un AUTRE ``APP_SLUG`` → 400 avec
    raison + détail lisible (le moteur ne devine jamais, spec §16)."""
    parc = tmp_path / "parc"
    parc.mkdir()
    _make_app(tmp_path, parc, "app-one", declared_slug="beta")
    with _running_server(tmp_path, parc=parc) as srv:
        code, payload = _request(srv["port"], "GET",
                                 "/update/app-status?slug=app-one")
    assert code == 400
    assert payload["error"] == "slug_mismatch"
    assert "beta" in payload["detail"]


def test_app_status_auth_401(tmp_path):
    """Header ``X-Atelier-Token`` absent → 401 (même garde auth standard
    que /update/status, pattern test_http_auth_401_403)."""
    parc = tmp_path / "parc"
    parc.mkdir()
    _make_app(tmp_path, parc, "alpha")
    with _running_server(tmp_path, parc=parc) as srv:
        code, payload = _request(srv["port"], "GET",
                                 "/update/app-status?slug=alpha", token=None)
    assert code == 401
    assert payload  # erreur JSON propre, pas de connexion coupée


def test_app_status_invalid_slug_400(tmp_path):
    """Slug contenant un séparateur de chemin → 400 ``invalid_slug``
    (même garde que create_job : l'identité ne sort jamais de ``APPS/``)."""
    parc = tmp_path / "parc"
    parc.mkdir()
    with _running_server(tmp_path, parc=parc) as srv:
        code, payload = _request(srv["port"], "GET",
                                 "/update/app-status?slug=../escape")
    assert code == 400
    assert payload["error"] == "invalid_slug"


# ── Interface legacy du job (adaptateurs moteur, tâche 14) ──────────────────
#
# POST /update/run et GET /update/job gardent leur forme ET leurs codes
# pour HUB_base (contrat Task 3), mais passent désormais par le moteur de
# jobs : le POST crée un job auto-approuvé (l'ouvrier du démon le lance
# dans un sous-processus neuf), le GET traduit le dernier job ``hub`` du
# journal dans la forme legacy (success/failed/running/idle).


FAKE_HUBCTL = """#!/usr/bin/env bash
echo "fake update: $*"
echo "$*" >> "${STATE_MARKER}"
exit "${FAKE_EXIT:-0}"
"""


def _fake_parc(tmp_path: Path, script: str = FAKE_HUBCTL) -> tuple[Path, Path]:
    """(parc, marker) : parc factice réduit à un faux binaire ``hubctl``
    exécutable — le parc servi par le serveur (statut, repair). Il note
    ses arguments dans ``$STATE_MARKER`` : les tests observent ce qui a
    réellement tourné côté subprocess."""
    parc = tmp_path / "parc"
    parc.mkdir()
    hubctl = parc / "hubctl"
    hubctl.write_text(script, encoding="utf-8")
    hubctl.chmod(0o755)  # exécutable, comme le vrai point d'entrée CLI
    return parc, tmp_path / "marker"


class _FakeProc:
    """Popen factice pour l'``engine_spawn`` de test : sortie immédiate."""

    def __init__(self, pid: int) -> None:
        self.pid = pid

    def wait(self, timeout=None) -> int:
        return 0


def test_legacy_job_idle_without_job(tmp_path):
    """Aucun job ``hub`` dans le journal → état neutre ``idle`` (contrat
    GET /update/job, proxifié tel quel par le Hub)."""
    assert update_serve.legacy_job_view(tmp_path) == {"state": "idle"}


def test_legacy_job_maps_blocked_host_step_to_failed_with_remedy(tmp_path):
    """Un job bloqué côté hôte (étape ``install.sh --check`` non vide) est
    vu ``failed`` par l'interface legacy, avec la cause et L'unique
    consigne dans ``tail`` — l'admin sait quoi faire sans ouvrir le job."""
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "blocked_host_step",
                  verdict={"reason": "host_steps",
                           "detail": "étape hôte requise",
                           "remedy": "sudo ./install.sh"})
    view = update_serve.legacy_job_view(tmp_path)
    assert view["state"] == "failed" and view["exit_code"] == 1
    assert any("sudo ./install.sh" in line for line in view["tail"])


def test_legacy_job_success_and_failed(tmp_path):
    """``succeeded`` → ``success`` (exit 0) ; tout autre état terminal
    d'échec → ``failed`` (exit 1) avec la cause dans ``tail``. Le dernier
    job ``hub`` du journal fait foi ; ``started_at``/``finished_at``
    viennent de ``created_at``/``updated_at``."""
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    updated = jrn.set_state(tmp_path, job["id"], "succeeded",
                            verdict={"reason": "updated"})
    view = update_serve.legacy_job_view(tmp_path)
    assert view["state"] == "success" and view["exit_code"] == 0
    assert view["started_at"] == job["created_at"]
    assert view["finished_at"] == updated["updated_at"]

    later = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, later["id"], "failed",
                  verdict={"reason": "prechecks", "detail": "pré-checks rouges"},
                  error="pré-checks rouges")
    view = update_serve.legacy_job_view(tmp_path)  # le PLUS RÉCENT fait foi
    assert view["state"] == "failed" and view["exit_code"] == 1
    assert any("pré-checks rouges" in line for line in view["tail"])


def test_legacy_run_returns_202_then_409(tmp_path):
    """POST /update/run : création d'un job auto-approuvé → 202 (l'état
    legacy d'un job en file/course est ``running``) ; tant que ce job n'est
    pas terminal → 409 ``update deja en cours`` (codes ET forme inchangés
    pour HUB_base). Ici sans ouvrier : le job reste en file — l'état
    ``running`` traduit exactement « la mise à jour est lancée »."""
    with _running_server(tmp_path) as srv:
        code, payload = update_serve.legacy_run(srv["journal_root"],
                                                dry_run=False)
        assert code == 202 and payload["job"]["state"] == "running"
        assert update_serve.legacy_run(srv["journal_root"],
                                       dry_run=False)[0] == 409


def test_approve_refuses_secret_values(tmp_path):
    """Revue I4 (a) : POST /jobs/<id>/approve avec une clé
    token/pat/password/secret non vide → 400, cohérent avec
    ``_refuse_secrets`` de ``create_job`` — job.json ne porte JAMAIS un
    secret, rien n'est écrit."""
    with _running_server(tmp_path) as srv:
        job = jrn.create_job(srv["journal_root"], kind="hub", subject="hub",
                             request={})
        for key in ("token", "pat", "password", "secret"):
            code, payload = _request(
                srv["port"], "POST", f"/jobs/{job['id']}/approve",
                body={"values": {key: "valeur-sensible"}})
            assert code == 400, (key, code, payload)
        stored = jrn.read_job(srv["journal_root"], job["id"])
        assert not (stored.get("request") or {}).get("values")


def test_approve_values_written_0600(tmp_path):
    """Revue I4 (b) : POST /jobs/<id>/approve avec des valeurs non sensibles
    → 200 ; ``job.json`` (qui porte ``request.values`` en clair) repassé en
    0600, quelle que soit l'umask."""
    with _running_server(tmp_path) as srv:
        job = jrn.create_job(srv["journal_root"], kind="hub", subject="hub",
                             request={})
        code, payload = _request(
            srv["port"], "POST", f"/jobs/{job['id']}/approve",
            body={"values": {"HUB_API_PORT": "8001"}})
        assert code == 200
        job_path = srv["journal_root"] / job["id"] / "job.json"
        old_umask = os.umask(0o022)
        try:
            code, _payload = _request(
                srv["port"], "POST", f"/jobs/{job['id']}/approve",
                body={"values": {"BRAND_NEW": "x"}})
        finally:
            os.umask(old_umask)
        assert code == 200
        assert os.stat(job_path).st_mode & 0o777 == 0o600


def test_create_job_refused_while_repair_cycle_running(tmp_path):
    """Revue I5 : ``create_job`` (donc aussi POST /update/run via
    ``legacy_run``) refuse (409) quand un cycle de réparation ``running``
    FRAIS est sur le disque (one-shot 04:30 du timer) — même lecture disque
    que ``start_repair`` — jamais de fetch/checkout concurrents avec le
    moteur. Un ``running`` STALE (garde d'obsolescence) ne bloque pas."""
    root = tmp_path / "journal"      # journal_root ; racine d'état = tmp_path
    rdir = tmp_path / "repair"
    rdir.mkdir(parents=True)
    repair_engine._write_state(rdir / "state.json", {
        "cycle_state": "running",
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds")})
    code, payload = update_serve.create_job(root, kind="hub", subject="hub")
    assert code == 409
    assert payload["detail"] == "cycle de réparation en cours"
    assert not root.exists() or not list(root.iterdir())  # aucun job créé
    # cycle STALE : plus un cycle vivant → la création repasse
    stale = (datetime.now().astimezone()
             - timedelta(seconds=repair_engine._CYCLE_STALE_AFTER + 600))
    repair_engine._write_state(rdir / "state.json", {
        "cycle_state": "running",
        "started_at": stale.isoformat(timespec="seconds")})
    code, payload = update_serve.create_job(root, kind="hub", subject="hub")
    assert code == 202
    assert payload["job"]["state"] == "queued"


def test_read_job_state_idle_when_missing(tmp_path):
    """Fichier absent OU JSON corrompu → {"state": "idle"}, jamais
    d'exception (lecture legacy de ``update_state.json`` — consommée par
    ``repair_engine`` ; l'état des jobs vit DÉSORMAIS dans le journal)."""
    assert update_serve.read_job_state(tmp_path / "absent.json") == {
        "state": "idle"}
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{état tronqué", encoding="utf-8")
    assert update_serve.read_job_state(corrupt) == {"state": "idle"}


# ── Serveur HTTP + branchage CLI (Task 3, spec §4.1) ────────────────────────

TEST_TOKEN = "tok-test-123"


@contextmanager
def _running_server(tmp_path: Path, script: str = FAKE_HUBCTL, *,
                    parc: Path | None = None, engine: bool = False):
    """Serveur update_serve sur port 0 (thread daemon, recette tests
    atelier_serve) : yield {port, parc, marker, state_file, log_dir,
    repair_state_dir, journal_root} ; arrêt propre (shutdown +
    server_close) en sortie de contexte.

    ``parc`` permet d'injecter un parc RÉEL (endpoints /repair, qui
    exécutent le moteur sur de vrais repos git) ; sans lui, le parc
    factice à faux binaire ``hubctl`` est construit comme avant.

    ``engine=True`` : ``engine_spawn`` est remplacé par un faux qui pose
    LUI-MÊME le verdict au journal (d'abord ``running``, puis
    ``succeeded`` après une courte course — le démon ne pilote JAMAIS
    l'état d'un job) et l'ouvrier unique du démon est démarré : les jobs
    soumis sont réellement pris dans la file. L'environnement
    ``HUBCTL_STATE_DIR`` est redirigé vers ``tmp_path`` : l'état du
    moteur (journal/work) ne touche jamais le vrai ``~/.config/hubctl``.
    """
    token_file = tmp_path / "atelier_token"
    token_file.write_text(TEST_TOKEN + "\n", encoding="utf-8")
    if parc is None:
        parc, marker = _fake_parc(tmp_path, script=script)
    else:
        marker = tmp_path / "marker"  # pas de faux binaire : non utilisé
    state_file = tmp_path / "update_state.json"
    log_dir = tmp_path / "update_logs"
    repair_state_dir = state_file.parent
    saved_state_dir = os.environ.get("HUBCTL_STATE_DIR")
    os.environ["HUBCTL_STATE_DIR"] = str(tmp_path)
    server = update_serve.build_server(0, token_file, parc_root=parc,
                                       state_file=state_file, log_dir=log_dir)
    # Task 4 : state_dir repair — le parent du state_file update (même
    # valeur : le défaut de serve()).
    server.repair_state_dir = repair_state_dir
    stop = None
    spawned: list[str] = []
    if engine:
        def fake_spawn(job_id: str) -> _FakeProc:
            spawned.append(job_id)
            jrn.set_state(server.journal_root, job_id, "running")
            time.sleep(0.5)  # course observable : le 409 concurrent passe
            jrn.set_state(server.journal_root, job_id, "succeeded",
                          verdict={"reason": "updated"})
            return _FakeProc(pid=os.getpid())

        server.engine_spawn = fake_spawn
        stop = update_serve.start_workers(server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {"port": server.server_address[1], "parc": parc,
               "marker": marker, "state_file": state_file,
               "log_dir": log_dir, "repair_state_dir": repair_state_dir,
               "journal_root": server.journal_root, "spawned": spawned}
    finally:
        if stop is not None:
            stop.set()
        server.shutdown()
        server.server_close()
        if saved_state_dir is None:
            os.environ.pop("HUBCTL_STATE_DIR", None)
        else:
            os.environ["HUBCTL_STATE_DIR"] = saved_state_dir


def _request(port: int, method: str, path: str, *,
             token: str | None = TEST_TOKEN,
             body: dict | None = None) -> tuple[int, dict]:
    """Requête HTTP locale → (code, payload JSON). Les 4xx arrivent comme
    HTTPError (urllib lève) : le handler ne doit jamais couper la
    connexion, on lit le JSON d'erreur tel quel."""
    headers = {}
    if token is not None:
        headers["X-Atelier-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_http_health_no_auth(tmp_path):
    """GET /health SANS header → 200 (liveness publique : rien d'ouvrable
    sans token — version du code, activité de la file ; contrat tâche 13 :
    ``engine`` = version hubctl, ``job_active`` = un exécutant vivant)."""
    with _running_server(tmp_path) as srv:
        code, payload = _request(srv["port"], "GET", "/health", token=None)
    assert code == 200
    assert payload["service"] == "update-agent"
    assert payload["ok"] is True
    assert re.match(r"\d+\.\d+\.\d+", payload["engine"])
    assert payload["job_active"] is False  # aucun job du moteur ici


def test_http_auth_401_403(tmp_path):
    """Auth X-Atelier-Token (copie atelier_serve) : header absent → 401 ;
    token invalide → 403 (comparaison constant-time côté serveur)."""
    with _running_server(tmp_path) as srv:
        code, payload = _request(srv["port"], "GET", "/update/status",
                                 token=None)
        assert code == 401
        assert payload  # erreur JSON propre, pas de connexion coupée
        code, payload = _request(srv["port"], "GET", "/update/status",
                                 token="mauvais-token")
        assert code == 403


def test_http_status_and_job(tmp_path):
    """GET /update/status → contrat Task 1 (service ok + meta) ;
    GET /update/job → état disque, idle sans fichier d'état."""
    with _running_server(tmp_path) as srv:
        code, status = _request(srv["port"], "GET", "/update/status")
        assert code == 200
        assert status["service"] == "ok"
        assert "meta" in status
        code, job = _request(srv["port"], "GET", "/update/job")
        assert code == 200
        assert job == {"state": "idle"}


def test_http_run_job_end_to_end(tmp_path):
    """POST /update/run {dry_run: true} → 202 (legacy ``running``) ; POST
    pendant la course → 409 passthrough (« update deja en cours ») ; GET
    /update/job pollé jusqu'au verdict ``success`` — le FAUX lanceur pose
    le verdict au journal : le démon ne pilote jamais l'état d'un job,
    l'UI legacy le lit sur disque."""
    with _running_server(tmp_path, engine=True) as srv:
        port = srv["port"]
        code, payload = _request(port, "POST", "/update/run",
                                 body={"dry_run": True})
        assert code == 202
        assert payload["job"]["state"] == "running"

        # job pas encore terminal (course du faux lanceur) → refus
        # concurrent, même détail et même forme que l'ancien contrat
        code, payload = _request(port, "POST", "/update/run")
        assert code == 409
        assert payload["detail"] == "update deja en cours"
        assert payload["job"]["state"] == "running"

        deadline = time.monotonic() + 10
        job: dict = {}
        while time.monotonic() < deadline:
            code, job = _request(port, "GET", "/update/job")
            assert code == 200
            if job.get("state") == "success":
                break
            time.sleep(0.05)
        assert job.get("state") == "success"
        assert job["exit_code"] == 0
        assert srv["spawned"]  # l'ouvrier a bien lancé un exécutant


def test_cli_dispatch_serve(monkeypatch, tmp_path):
    """`hubctl update --serve` branche le dispatch CLI vers
    update_serve.serve (port/host/token-file transmis ; défauts
    8778 / 127.0.0.1 / token par défaut)."""
    from hubctl_cli.__main__ import main
    calls: dict = {}

    def fake_serve(*, port, token_file, host):
        calls.update(port=port, token_file=token_file, host=host)
        return 0

    monkeypatch.setattr(update_serve, "serve", fake_serve)

    tf = tmp_path / "tf"
    assert main(["update", "--serve", "--port", "0",
                 "--token-file", str(tf), "--host", "127.0.0.1"]) == 0
    assert calls == {"port": 0, "token_file": tf, "host": "127.0.0.1"}

    calls.clear()
    assert main(["update", "--serve"]) == 0
    assert calls == {"port": 8778, "token_file": None, "host": "127.0.0.1"}


def test_cli_dispatch_serve_rejects_targets(monkeypatch):
    """`update <cible> --serve` refuse (code 2, même ruling que
    `atelier --serve` sans slug d'app) et serve() n'est JAMAIS appelé :
    l'agent gère le parc entier, la cible se passe à POST /update/run."""
    from hubctl_cli.__main__ import main

    def boom(*args, **kwargs):
        raise AssertionError("serve() ne doit pas être appelé avec une cible")

    monkeypatch.setattr(update_serve, "serve", boom)

    assert main(["update", "hub", "--serve"]) == 2
    assert main(["update", "hub", "monapp", "--serve"]) == 2
    assert main(["update", "all", "--serve"]) == 2


def test_dry_run_global_option_contract():
    """Contrat argparse verrouillé (revue finale D1) : ``--dry-run`` est
    une option GLOBALE du parser principal — elle doit PRÉCÉDER le
    subcommand « update ». L'ordre inverse ``update hub --dry-run`` est
    refusé par argparse (SystemExit 2)."""
    from hubctl_cli.__main__ import build_parser

    args = build_parser().parse_args(["--dry-run", "update", "hub"])
    assert args.global_dry_run is True
    assert args.command == "update"

    with pytest.raises(SystemExit) as exc:
        build_parser().parse_args(["update", "hub", "--dry-run"])
    assert exc.value.code == 2  # usage + « unrecognized arguments »


# ── Endpoints /repair/* (Task 4, plan auto-repair) ──────────────────────────


def _add_app(parc: Path, tmp_path: Path,
             slug: str = "monapp") -> tuple[Path, Path]:
    """App clonée d'un origin local sous ``APPS/<slug>`` → (app, origin)
    (motif ``test_repair_engine._add_app`` : dépôts git réels jetables)."""
    origin = _init_repo(tmp_path / f"origin_{slug}")
    _commit(origin, "base.txt", "base")
    app = parc / "APPS" / slug
    app.parent.mkdir(parents=True, exist_ok=True)
    _git("clone", str(origin), str(app), cwd=parc)
    return app, origin


def _rev_parse(repo: Path, ref: str = "HEAD") -> str:
    import subprocess

    out = subprocess.run(["git", "rev-parse", ref], cwd=repo, check=True,
                         capture_output=True, text=True)
    return out.stdout.strip()


def _wait_repair_cycle(port: int, timeout: float = 30.0, *,
                       with_log: bool = False) -> dict:
    """Poll GET /repair/status jusqu'au verdict du cycle (success/failed) —
    le cycle tourne dans le worker du ThreadPoolExecutor, sa fin est
    asynchrone (motif ``_wait_state``). ``with_log`` : attendre AUSSI que le
    worker ait fusionné le journal du verdict dans l'état disque
    (``log_path`` + ``tail``) — il ne le fait qu'APRÈS le verdict : sans
    cette attente, un statut lu dans la fenêtre en était dépourvu
    (``KeyError: 'log_path'``, instable en suite complète). Timeout → échec
    avec le dernier état lu pour le diagnostic."""
    deadline = time.monotonic() + timeout
    state: dict = {}
    while time.monotonic() < deadline:
        code, state = _request(port, "GET", "/repair/status")
        assert code in (200, 404)
        if state.get("cycle_state") in ("success", "failed"):
            if not with_log or state.get("log_path"):
                return state
        time.sleep(0.05)
    pytest.fail(f"cycle repair sans {'verdict ni journal' if with_log else 'verdict'} "
                f"en {timeout} s (dernier: {state})")


def test_repair_status_no_auth_401(tmp_path):
    """GET /repair/status SANS header → 401 ; token invalide → 403 — même
    auth X-Atelier-Token que les routes /update (contrat §4.1), erreur
    JSON propre (pas de connexion coupée)."""
    with _running_server(tmp_path) as srv:
        code, payload = _request(srv["port"], "GET", "/repair/status",
                                 token=None)
        assert code == 401
        assert payload
        code, payload = _request(srv["port"], "GET", "/repair/status",
                                 token="mauvais-token")
        assert code == 403
        # la route existe : le 401/403 n'est pas un 404 « route inconnue »
        # déguisé (appel authentifié → statut ou idle, jamais route inconnue)
        code, payload = _request(srv["port"], "GET", "/repair/status")
        assert payload != {"erreur": "route inconnue"}


def test_repair_status_idle_404_when_never_run(tmp_path):
    """Jamais de cycle (état disque absent) → 404 JSON ``{"state": "idle"}``
    : la sonde HUB_base (spec §cross-repo) y lit « fonctionnalité absente
    ou jamais lancée » → UI masquée, dégradation gracieuse."""
    with _running_server(tmp_path) as srv:
        code, payload = _request(srv["port"], "GET", "/repair/status")
    assert code == 404
    assert payload == {"state": "idle"}


def test_repair_status_reads_state_file(tmp_path):
    """GET /repair/status relit le DISQUE (``<state_dir>/repair/state.json``)
    : un état écrit par le one-shot du timer (le daemon n'a exécuté AUCUN
    cycle) est servi tel quel — statut et /repair/apply fonctionnent même
    sans cycle daemon (spec §décision 2)."""
    with _running_server(tmp_path) as srv:
        rdir = srv["repair_state_dir"] / "repair"
        rdir.mkdir(parents=True, exist_ok=True)
        written = {"cycle_state": "success",
                   "generated_at": "2026-11-28T04:30:00+01:00",
                   "counters": {"applied": 2, "deferred": 1, "failed": 0,
                                "pending": 1, "manual": 0, "ok": 5},
                   "applied_ids": ["app.monapp:en retard d'origin/main"]}
        repair_engine._write_state(rdir / "state.json", written)

        code, payload = _request(srv["port"], "GET", "/repair/status")
    assert code == 200
    assert payload == written


def test_repair_run_202_then_success(tmp_path):
    """POST /repair/run → 202 immédiat (job async sur le worker unique) ;
    le moteur écrit l'état disque ``running`` → ``success`` ; GET
    /repair/status le lit avec ``log_path`` + ``tail`` embarqués (même
    convention que le job update) ; verdict → la garde est levée, un
    second cycle repart."""
    parc, _sub, _sub_origin = _make_parc(tmp_path)  # parc réel, aligné
    with _running_server(tmp_path, parc=parc) as srv:
        port = srv["port"]
        code, payload = _request(port, "POST", "/repair/run")
        assert code == 202
        assert payload["job"]["state"] == "running"

        # le statut embarque le journal du verdict (log_path + tail) : sa
        # lecture attend la fusion faite par le worker APRÈS le verdict
        state = _wait_repair_cycle(port, with_log=True)
        assert state["cycle_state"] == "success"
        assert state["counters"]["applied"] == 0  # parc aligné : rien à faire
        assert state["log_path"] and Path(state["log_path"]).exists()
        assert state["tail"], "tail du log embarquée (convention job update)"

        # verdict posé → un nouveau cycle est accepté (garde levée)
        code, payload = _request(port, "POST", "/repair/run")
        assert code == 202
        assert _wait_repair_cycle(port)["cycle_state"] == "success"


# ── Le statut du cycle attend le journal du verdict (flake des suites complètes) ──
# Constat : le worker ne fusionne le journal du verdict dans l'état disque
# (log_path + tail) qu'APRÈS avoir écrit le verdict ; un statut lu dès le
# verdict en était dépourvu — KeyError: 'log_path' intermittent en suite
# complète, systématique dès que la fusion tarde.


def test_repair_run_202_then_success_survives_a_slow_log_merge(tmp_path, monkeypatch):
    """Le scénario de :func:`test_repair_run_202_then_success` rejoué avec un
    worker qui tarde à fusionner son journal : la lecture du statut doit
    attendre cette fusion (``log_path`` + ``tail`` embarqués) au lieu de
    retourner dès le verdict."""
    real_merge = update_serve._merge_repair_log

    def slow_merge(*args, **kw):
        time.sleep(0.5)             # le worker tarde à fusionner son journal
        return real_merge(*args, **kw)

    monkeypatch.setattr(update_serve, "_merge_repair_log", slow_merge)
    test_repair_run_202_then_success(tmp_path)


def test_repair_run_409_while_update_job_running(tmp_path):
    """POST /repair/run → 409 tant qu'un job du MOTEUR a un exécutant
    vivant (file de jobs, tâche 13 — jamais parallèle à une mise à jour,
    spec §décision 6) ; exécutant terminé → la garde retombe ; cycle
    repair déjà en cours (état disque FRAIS, ex. one-shot du timer) →
    409 ; ``running`` STALE (garde d'obsolescence) → plus « en cours » →
    202."""
    with _running_server(tmp_path) as srv:
        port = srv["port"]
        job = jrn.create_job(srv["journal_root"], kind="hub",
                             subject="hub", request={})
        update_serve.record_runner(srv["journal_root"], job["id"],
                                   pid=os.getpid())

        # job du moteur avec exécutant vivant → refus immédiat du cycle
        code, payload = _request(port, "POST", "/repair/run")
        assert code == 409
        assert payload["detail"] == "un job est déjà en cours"
        assert payload["job"]["id"] == job["id"]

        # exécutant terminé (runner.pid parti) → la garde moteur retombe
        (srv["journal_root"] / job["id"] / "runner.pid").unlink()

        # cycle repair « déjà en cours » : état disque FRAIS écrit par le
        # one-shot du timer (le daemon n'a rien lancé lui-même)
        rdir = srv["repair_state_dir"] / "repair"
        rdir.mkdir(parents=True, exist_ok=True)
        repair_engine._write_state(rdir / "state.json", {
            "cycle_state": "running",
            "started_at": datetime.now().astimezone()
            .isoformat(timespec="seconds")})
        code, payload = _request(port, "POST", "/repair/run")
        assert code == 409
        assert payload["detail"] == "cycle de reparation deja en cours"

        # même état mais STALE → plus un cycle vivant → le run passe
        stale = (datetime.now().astimezone()
                 - timedelta(seconds=repair_engine._CYCLE_STALE_AFTER + 600)
                 ).isoformat(timespec="seconds")
        repair_engine._write_state(rdir / "state.json", {
            "cycle_state": "running", "started_at": stale})
        code, payload = _request(port, "POST", "/repair/run")
        assert code == 202
        assert _wait_repair_cycle(port)["cycle_state"] in ("success", "failed")


def test_repair_apply_unknown_id_refused(tmp_path):
    """POST /repair/apply avec un id inconnu ou une payload-commande →
    200 ``{"applied": False, "reason": ...}`` SANS exécution (whitelist :
    seules les actions auto-safe du dernier cycle sont applicables) ;
    body sans ``finding_id`` lisible → 400."""
    parc, _sub, _sub_origin = _make_parc(tmp_path)
    with _running_server(tmp_path, parc=parc) as srv:
        port = srv["port"]
        # état disque = cycle one-shot réussi (parc aligné : rien à appliquer)
        done = repair_engine.run_repair(parc,
                                        state_dir=srv["repair_state_dir"])
        assert done["state"] == "success"

        # id inconnu → refus
        code, payload = _request(port, "POST", "/repair/apply",
                                 body={"finding_id": "app.introuvable:x"})
        assert code == 200
        assert payload["applied"] is False
        assert "inconnu" in payload["reason"]

        # payload contenant une commande → JAMAIS exécutée : l'id ne
        # référence rien de la liste du moteur, la clé « cmd » est ignorée
        code, payload = _request(port, "POST", "/repair/apply",
                                 body={"finding_id":
                                       "rm -rf / && git push --force",
                                       "cmd": "git reset --hard"})
        assert code == 200
        assert payload["applied"] is False
        assert "inconnu" in payload["reason"]

        # body sans finding_id exploitable → 400
        code, payload = _request(port, "POST", "/repair/apply",
                                 body={"cmd": "git reset --hard"})
        assert code == 400
        assert payload


def test_repair_apply_executes_whitelisted_action(tmp_path, monkeypatch):
    """POST /repair/apply avec l'id d'une action auto-safe connue du
    dernier cycle (différée par l'exécution mockée — état écrit par le
    one-shot) → 200 ``{"applied": True, ...}`` : le pull fast-forward
    s'exécute réellement et l'état disque trace l'application."""
    parc, _sub, _sub_origin = _make_parc(tmp_path)
    app, app_origin = _add_app(parc, tmp_path)
    _commit(app_origin, "release.txt", "v2")  # l'app passe en retard
    with _running_server(tmp_path, parc=parc) as srv:
        # cycle « one-shot » à l'exécution différée (mock) — écrit par le
        # moteur HORS daemon : /repair/apply relit le disque. (Bonus 07/12 :
        # la diférence « update en cours » héritée d'update_state.json est
        # remplacée par le refus du cycle sur job moteur actif.)
        real_execute = repair_engine._execute_action

        def deferred_only(action, parc_root):
            return repair_engine._result(action, "deferred", "test : différé")

        monkeypatch.setattr(repair_engine, "_execute_action", deferred_only)
        deferred = repair_engine.run_repair(parc,
                                            state_dir=srv["repair_state_dir"])
        monkeypatch.setattr(repair_engine, "_execute_action", real_execute)
        assert deferred["state"] == "success"
        assert deferred["counters"]["deferred"] == 1
        (action,) = deferred["results"]
        fid = action["id"]
        assert _rev_parse(app) != _rev_parse(app_origin, "main"), \
            "précondition : le cycle différé n'a rien tiré"

        code, payload = _request(srv["port"], "POST", "/repair/apply",
                                 body={"finding_id": fid})
        assert code == 200
        assert payload["applied"] is True
        assert payload["result"]["status"] == "applied"
        assert _rev_parse(app) == _rev_parse(app_origin, "main"), \
            "le pull fast-forward a réellement été exécuté"

        # l'état disque trace l'application (applied_ids + résultat ajouté)
        code, state = _request(srv["port"], "GET", "/repair/status")
        assert code == 200
        assert fid in state["applied_ids"]
        assert any(r.get("id") == fid and r.get("status") == "applied"
                   for r in state["results"])


# ── Garde du cycle repair : l'état disque fait foi (flake des suites complètes) ──
# Constat 07/12 (trois suites complètes rouges sur le même test, vert isolé) :
# le second POST /repair/run arrivait dans la fenêtre « verdict déjà écrit sur
# disque, worker encore occupé de fusionner son journal » et recevait un 409
# injustifié — le drapeau global était levé pour un cycle déjà terminé.


def test_repair_second_cycle_accepted_while_first_worker_finishes_its_log(
        tmp_path, monkeypatch):
    parc, _sub, _sub_origin = _make_parc(tmp_path)
    merge_started = threading.Event()
    merge_go = threading.Event()
    merges: list = []
    real_merge = update_serve._merge_repair_log

    def slow_merge(repair_state_dir, log_path, generated_at):
        merges.append(generated_at)
        if len(merges) == 1:          # seul le PREMIER cycle est retardé
            merge_started.set()
            assert merge_go.wait(20), "le test n'a pas libéré la fusion"
        return real_merge(repair_state_dir, log_path, generated_at)

    monkeypatch.setattr(update_serve, "_merge_repair_log", slow_merge)
    with _running_server(tmp_path, parc=parc) as srv:
        port = srv["port"]
        code, _payload = _request(port, "POST", "/repair/run")
        assert code == 202
        _wait_repair_cycle(port)                  # verdict « success » sur disque
        assert merge_started.wait(10), "le worker du 1er cycle doit être en fusion"
        # Le worker du premier cycle est TOUJOURS en fin de course : le second
        # cycle n'en est pas moins accepté (le verdict du premier est écrit).
        code, payload = _request(port, "POST", "/repair/run")
        merge_go.set()
        assert code == 202, payload
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and len(merges) < 2:
            time.sleep(0.05)
        assert len(merges) == 2, "le second cycle doit aller jusqu'à son verdict"
        code, state = _request(port, "GET", "/repair/status")
        assert code == 200 and state.get("cycle_state") == "success"


def _join_repair_worker(timeout: float = 30.0) -> None:
    """Attend, délai borné, que le worker de réparation du démon ait fini
    les cycles qu'un test lui a soumis (échec explicite sinon).

    Les cycles tournent sur le worker unique ``update_serve._EXECUTOR`` —
    un thread qui ne meurt jamais de lui-même : il attend du travail. On ne
    le rejoint donc pas par ``Thread.join`` (qui attendrait sa mort), mais
    par une sentinelle soumise DERRIÈRE les cycles déjà en file : elle ne
    passe qu'une fois le worker revenu de ``_run_repair_job``. Sans cette
    attente, les threads relâchés par un ``finally`` débordaient sur le
    fichier de tests suivant et croisaient son mock global de
    ``subprocess.Popen`` (faux échecs de ``test_utils`` et ``test_actions``
    en suite complète)."""
    try:
        update_serve._EXECUTOR.submit(lambda: None).result(timeout=timeout)
    except TimeoutError as error:
        raise AssertionError(
            f"le worker de réparation n'a pas fini ses cycles en {timeout:.0f} s") \
            from error


def test_repair_guard_is_per_state_dir(tmp_path, monkeypatch):
    """Un cycle engagé sur un dossier d'état n'occupe pas les autres (deux
    serveurs dans un même processus — cas des suites de tests ; en production
    il n'y a qu'un dossier). Les threads des deux cycles sont ATTENDUS avant
    de rendre la main : aucun ne déborde sur le test suivant."""
    blocked = threading.Event()
    release = threading.Event()
    real_run = repair_engine.run_repair

    def run_repair(parc_root, assume_yes=False, state_dir=None, **kw):
        if Path(state_dir) == tmp_path / "A":
            blocked.set()
            assert release.wait(20)
        return real_run(parc_root, assume_yes=True, state_dir=state_dir, **kw)

    monkeypatch.setattr(repair_engine, "run_repair", run_repair)
    (tmp_path / "parc").mkdir()
    parc, _sub, _sub_origin = _make_parc(tmp_path / "parc")
    kw = dict(parc_root=parc, log_dir=tmp_path / "logs")
    try:
        assert update_serve.start_repair(repair_state_dir=tmp_path / "A", **kw)[0] == 202
        assert blocked.wait(10)
        code, payload = update_serve.start_repair(repair_state_dir=tmp_path / "B", **kw)
        assert code == 202, payload
    finally:
        release.set()
        # les threads du cycle sont ATTENDUS (délai borné) avant de rendre la
        # main : relâchés sans attendre, ils débordaient sur le fichier de
        # tests suivant et croisaient son mock global de ``subprocess.Popen``
        _join_repair_worker()

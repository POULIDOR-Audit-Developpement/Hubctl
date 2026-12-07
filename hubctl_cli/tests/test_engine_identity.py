# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_identity — résolution de l'identité d'une app, scan
d'adoption du parc et validation côté moteur (tâche 4 du plan « refonte du
système de mise à jour — livraison 2 », spéc §16).

Contrats testés :

- la résolution trouve le VRAI dossier d'une app dont le nom diverge du slug
  (l'ordre du brief : ``APPS/<slug>`` si son ``.env`` déclare le slug, sinon
  scan de ``APPS/``, sinon repli) et le VRAI projet compose — celui du
  conteneur vivant, jamais un projet fantôme déduit du slug ;
- la résolution et le scan n'écrivent rien : ni dans le parc, ni journal
  quand aucun n'est demandé ;
- le scan classe chaque dossier de ``APPS/`` (non-app, non gérée avec sa
  raison, gérée avec son identité) et ne retient que les modifications
  SUIVIES de l'arbre git ;
- la requête d'identité embarquée dans un job porte exactement les cinq clés
  attendues par le moteur ;
- le moteur valide l'identité reçue contre le disque avant toute mutation.

Le parc de test vient de :func:`helpers.make_app_parc` (tâche 2) ; ``docker``
n'est jamais appelé : sa sortie est programmée par ``HybridRunner(stdout=…)``.
"""
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from hubctl_cli import engine_identity as ident
from hubctl_cli import engine_proc as proc
from hubctl_cli.tests import engine_helpers as helpers


# ── Helpers ──────────────────────────────────────────────────────────────────


def _labels(project: str, working_dir: Path) -> str:
    """Labels compose d'un conteneur : le projet et son dossier de lancement."""
    return (f"com.docker.compose.project={project},"
            f"com.docker.compose.project.working_dir={working_dir}")


def _ps(*labels: str) -> str:
    """Sortie de ``docker ps --format '{{json .}}'`` : un objet JSON par
    conteneur, la clé ``Labels`` une chaîne ``cle=valeur,cle=valeur``."""
    return "\n".join(json.dumps({"Names": f"c{index}", "Labels": text})
                     for index, text in enumerate(labels))


def _live_runner(project: str, working_dir: Path) -> helpers.HybridRunner:
    """Exécuteur dont ``docker ps`` montre UN conteneur vivant : celui du
    projet compose ``project``, lancé depuis ``working_dir``."""
    return helpers.HybridRunner(stdout={"docker": _ps(_labels(project, working_dir))})


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True,
                            capture_output=True, text=True)
    return result.stdout


def _tree(root: Path) -> dict[str, tuple[str, int]]:
    """Empreinte d'un arbre : {chemin relatif: (sha256 du contenu, mode)} —
    fichiers et liens symboliques, ``.git`` compris."""
    snapshot: dict[str, tuple[str, int]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            digest = "lien:" + str(path.readlink())
        elif path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            continue
        snapshot[str(path.relative_to(root))] = (digest, path.stat().st_mode)
    return snapshot


# ── Résolution de l'identité ─────────────────────────────────────────────────


def test_identity_resolves_divergent_folder(tmp_path):
    """Dossier à casse mixte, slug en kebab-case, projet compose = le label
    (ni le dossier en minuscules, ni un projet déduit du dossier) : le VRAI
    dossier et le VRAI projet sont résolus."""
    fx = helpers.make_app_parc(tmp_path, folder="Mon_App", slug="mon-app")
    runner = helpers.HybridRunner(stdout={"docker": (
        '[{"Labels":"com.docker.compose.project=mon-app,'
        'com.docker.compose.project.working_dir=' + str(fx.app_dir) + '"}]')})
    identity = ident.resolve_app_identity(runner, fx.parc, "mon-app")
    assert (identity.folder, identity.compose_project, identity.app_slug_env) == \
        ("Mon_App", "mon-app", "mon-app")
    assert identity.compose_project != identity.folder.lower()


def test_identity_compose_project_falls_back_to_folder_lowercase(tmp_path):
    fx = helpers.make_app_parc(tmp_path)                 # aucun conteneur vivant
    identity = ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "monapp")
    assert identity.compose_project == "monapp"


def test_identity_error_when_folder_missing(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    with pytest.raises(ident.IdentityError) as caught:
        ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "absente")
    assert caught.value.reason == "not_found"
    assert caught.value.remedy == "vérifiez APP_SLUG ou lancez hubctl update apps-scan"


def test_identity_refuses_slug_mismatch(tmp_path):
    fx = helpers.make_app_parc(tmp_path, folder="Dossier_App", slug="slug-reel")
    with pytest.raises(ident.IdentityError) as caught:
        ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "Dossier_App")
    assert caught.value.reason == "slug_mismatch"
    assert "slug-reel" in str(caught.value)            # la valeur du .env est citée
    assert caught.value.remedy                         # un remède est toujours proposé


def test_identity_reads_path_remote_and_branch(tmp_path):
    fx = helpers.make_app_parc(tmp_path, folder="Mon_App", slug="mon-app")
    runner = _live_runner("mon_app", fx.app_dir)
    identity = ident.resolve_app_identity(runner, fx.parc, "mon-app")
    assert identity.slug == "mon-app"
    assert identity.path == fx.parc / "APPS" / "Mon_App"
    assert identity.remote_url == str(fx.remote_app)      # origin du clone vivant
    assert identity.branch == "main"
    # toute commande passe par l'exécuteur injecté, jamais en direct
    assert [c for c, _kw in runner.calls if c[0] == "docker"] == \
        [["docker", "ps", "--format", "{{json .}}"]]
    git_calls = [c[1:4] for c, kw in runner.calls
                 if c[0] == "git" and kw.get("cwd") == fx.app_dir]
    assert ["remote", "get-url", "origin"] in git_calls
    assert ["rev-parse", "--abbrev-ref", "HEAD"] in git_calls


def test_identity_compose_project_uses_compose_name_without_live_container(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    compose = fx.app_dir / "docker-compose.yml"
    compose.write_text("name: mon-projet-reel\n" + compose.read_text())
    identity = ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "monapp")
    assert identity.compose_project == "mon-projet-reel"


def test_identity_ignores_nested_compose_name(tmp_path):
    """Le ``name:`` pris en compte est celui de la racine du compose : celui
    du réseau (indenté, présent dans la fixture) n'est jamais un projet."""
    fx = helpers.make_app_parc(tmp_path)
    assert "    name: ${APP_SLUG:-mon-app}-network" in \
        (fx.app_dir / "docker-compose.yml").read_text()
    identity = ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "monapp")
    assert identity.compose_project == "monapp"


def test_identity_live_container_wins_over_compose_name(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    compose = fx.app_dir / "docker-compose.yml"
    compose.write_text("name: declare-dans-le-compose\n" + compose.read_text())
    runner = _live_runner("projet-reel", fx.app_dir)
    identity = ident.resolve_app_identity(runner, fx.parc, "monapp")
    assert identity.compose_project == "projet-reel"


def test_identity_ignores_live_containers_of_other_folders(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    autre = fx.parc / "APPS" / "Autre_App"
    runner = helpers.HybridRunner(stdout={"docker": _ps(
        _labels("autre-app", autre),
        _labels("fantome", fx.app_dir / "sous-dossier"))})
    identity = ident.resolve_app_identity(runner, fx.parc, "monapp")
    assert identity.compose_project == "monapp"          # aucun conteneur À CE dossier


def test_identity_matches_working_dir_of_a_linked_parc_root(tmp_path):
    """Le label ``working_dir`` est le chemin canonique vu par Docker ; le
    parc peut lui être atteint par un lien symbolique."""
    fx = helpers.make_app_parc(tmp_path)
    link = tmp_path / "lien-parc"
    link.symlink_to(fx.parc, target_is_directory=True)
    runner = _live_runner("projet-reel", fx.app_dir)
    identity = ident.resolve_app_identity(runner, link, "monapp")
    assert identity.compose_project == "projet-reel"
    assert identity.path == link / "APPS" / "monapp"     # la forme de l'appelant


def test_identity_parses_a_working_dir_containing_a_comma(tmp_path):
    """Les labels sont séparés par des virgules : un chemin qui en contient
    un ne doit pas être tronqué."""
    fx = helpers.make_app_parc(tmp_path / "doss,ier")
    runner = _live_runner("projet-reel", fx.app_dir)
    identity = ident.resolve_app_identity(runner, fx.parc, "monapp")
    assert identity.compose_project == "projet-reel"


def test_identity_survives_a_failing_docker_ps(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    runner = helpers.HybridRunner(script={
        "docker": lambda cmd, kw: proc.CmdResult(
            returncode=1, stdout="daemon injoignable")})
    identity = ident.resolve_app_identity(runner, fx.parc, "monapp")
    assert identity.compose_project == "monapp"


def test_identity_skips_unreadable_docker_ps_lines(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    runner = helpers.HybridRunner(stdout={"docker": "\n".join([
        "pas du json",
        json.dumps({"Labels": None}),
        json.dumps({"Labels": "com.docker.compose.project=sans-working-dir"}),
        json.dumps({"Labels": _labels("", fx.app_dir)}),
        json.dumps({"Labels": _labels("fantome", fx.app_dir / "sous-dossier")}),
        _ps(_labels("projet-reel", fx.app_dir)),
    ])})
    identity = ident.resolve_app_identity(runner, fx.parc, "monapp")
    assert identity.compose_project == "projet-reel"


def test_identity_tolerates_missing_remote_and_detached_head(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    _git("remote", "remove", "origin", cwd=fx.app_dir)
    _git("checkout", "--detach", cwd=fx.app_dir)
    identity = ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "monapp")
    assert identity.remote_url is None
    assert identity.branch is None


def test_identity_normalizes_ssh_remote_to_https(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    _git("remote", "set-url", "origin",
         "git@example.com:org/monapp.git", cwd=fx.app_dir)
    identity = ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "monapp")
    assert identity.remote_url == "https://example.com/org/monapp.git"


def test_identity_fallback_accepts_a_folder_without_app_slug(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    (fx.app_dir / ".env").unlink()                       # jamais démarrée
    identity = ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "monapp")
    assert (identity.folder, identity.slug, identity.app_slug_env) == \
        ("monapp", "monapp", "")
    (fx.app_dir / ".env").write_text("API_PORT=9101\nAPP_SLUG=\n")   # clé vide
    identity = ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "monapp")
    assert (identity.folder, identity.app_slug_env) == ("monapp", "")


def test_identity_refuses_a_duplicate_slug_even_with_a_direct_folder(tmp_path):
    """Deux dossiers déclarent le même APP_SLUG, dont celui du slug : aucun
    n'est choisi en silence — l'anomalie se corrige, elle ne se tranche pas
    (le moteur ne devine jamais, spéc §16)."""
    fx = helpers.make_app_parc(tmp_path)                 # APPS/monapp, slug monapp
    autre = fx.parc / "APPS" / "AAA_autre"               # trié AVANT monapp
    autre.mkdir()
    (autre / ".env").write_text("APP_SLUG=monapp\n")
    with pytest.raises(ident.IdentityError) as excinfo:
        ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "monapp")
    assert excinfo.value.reason == ident.REASON_DUPLICATE_SLUG
    assert "monapp" in excinfo.value.detail and "AAA_autre" in excinfo.value.detail
    assert "apps-scan" in (excinfo.value.remedy or "")


def test_identity_refuses_a_duplicate_slug(tmp_path):
    """Deux dossiers autres que ``<slug>`` déclarent le même slug : refus,
    jamais « le premier dossier trié »."""
    fx = helpers.make_app_parc(tmp_path, folder="Zeta_App", slug="zeta")
    autre = fx.parc / "APPS" / "Aaa_App"
    autre.mkdir()
    (autre / ".env").write_text("APP_SLUG=zeta\n")
    with pytest.raises(ident.IdentityError) as excinfo:
        ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "zeta")
    assert excinfo.value.reason == ident.REASON_DUPLICATE_SLUG


def test_identity_resolution_writes_nothing(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    runner = _live_runner("projet-reel", fx.app_dir)
    before = _tree(tmp_path)
    ident.resolve_app_identity(runner, fx.parc, "monapp")     # sans journal demandé
    assert _tree(tmp_path) == before


def test_identity_refuses_a_slug_that_escapes_the_apps_dir(tmp_path):
    """Un slug n'est jamais un chemin : l'identité reste sous ``APPS/``."""
    fx = helpers.make_app_parc(tmp_path)
    before = _tree(tmp_path)
    for slug in ("", ".", "..", "../HUBsocle", "sous/dossier"):
        with pytest.raises(ident.IdentityError) as caught:
            ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, slug)
        assert caught.value.reason == "invalid_slug", slug
        assert caught.value.remedy, slug
    assert _tree(tmp_path) == before                      # rien n'est écrit ailleurs


# ── Scan d'adoption ──────────────────────────────────────────────────────────


def test_scan_classes_apps_and_non_apps(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    (fx.parc / "APPS" / "MIGRATION").mkdir()             # pas de compose ni Makefile
    (fx.parc / "APPS" / "atelier").mkdir()
    (fx.parc / "APPS" / "atelier" / ".workshop.env").write_text("X=1\n")
    entries = {e.folder: e for e in ident.scan_apps(helpers.HybridRunner(), fx.parc)}
    assert entries["MIGRATION"].reason == "non-app"
    assert entries["atelier"].workshop is True
    assert entries["monapp"].managed is True


def test_scan_reports_dirty_tracked_only(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    (fx.app_dir / "VERSION").write_text("4.9.0\n")           # suivi, modifié : « M »
    (fx.app_dir / "DATA").mkdir()                            # non suivi : « ?? »
    (fx.app_dir / "DATA" / "export.csv").write_text("x\n")
    runner = helpers.HybridRunner()
    entry = {e.folder: e for e in ident.scan_apps(runner, fx.parc)}["monapp"]
    assert entry.managed is True
    assert entry.dirty_tracked == ["VERSION"]            # un M suivi compte, un ?? non
    # lecture seule : git ne prend aucun verrou optionnel (rafraîchissement d'index)
    status = [kw for c, kw in runner.calls
              if c[0] == "git" and c[1:3] == ["status", "--porcelain"]]
    assert len(status) == 1 and status[0]["env"]["GIT_OPTIONAL_LOCKS"] == "0"
    assert status[0]["cwd"] == fx.app_dir


def test_scan_counts_staged_and_renamed_entries(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    _git("mv", ".gitignore", "ignore.txt", cwd=fx.app_dir)   # suivi, renommé : « R »
    (fx.app_dir / "nouveau.txt").write_text("x\n")
    _git("add", "nouveau.txt", cwd=fx.app_dir)       # suivi, ajouté à l'index : « A »
    entry = {e.folder: e for e in ident.scan_apps(helpers.HybridRunner(), fx.parc)}
    # le .env, devenu non suivi (« ?? ») depuis le renommage du .gitignore, est ignoré
    assert entry["monapp"].dirty_tracked == [".gitignore -> ignore.txt", "nouveau.txt"]


def test_scan_reports_a_precise_reason_for_unmanaged_apps(tmp_path):
    """Une app non gérée (pas de dépôt git, pas de VERSION ou pas de
    Makefile) est classée avec LA raison de son premier manque, dans cet
    ordre — jamais « gérée », jamais une exception."""
    fx = helpers.make_app_parc(tmp_path)
    apps = fx.parc / "APPS"
    compose = (fx.app_dir / "docker-compose.yml").read_text()

    def app(name: str, *, git: bool, version: bool, makefile: bool) -> None:
        folder = apps / name
        folder.mkdir()
        (folder / "docker-compose.yml").write_text(compose)
        if git:
            _git("init", "-q", cwd=folder)
        if version:
            (folder / "VERSION").write_text("1.0.0\n")
        if makefile:
            (folder / "Makefile").write_text("up:\n\t@echo up\n")

    app("par_copie", git=False, version=True, makefile=True)
    app("sans_version", git=True, version=False, makefile=True)
    app("sans_makefile", git=True, version=True, makefile=False)
    entries = {e.folder: e for e in ident.scan_apps(helpers.HybridRunner(), fx.parc)}
    assert (entries["par_copie"].managed, entries["par_copie"].reason) == \
        (False, "no-git")
    assert (entries["sans_version"].managed, entries["sans_version"].reason) == \
        (False, "no-version")
    assert (entries["sans_makefile"].managed, entries["sans_makefile"].reason) == \
        (False, "no-makefile")
    # les non gérées restent décrites, sans identité
    for name in ("par_copie", "sans_version", "sans_makefile"):
        assert entries[name].identity is None and entries[name].dirty_tracked == []


def test_scan_entry_of_a_managed_app_carries_its_identity(tmp_path):
    fx = helpers.make_app_parc(tmp_path, folder="Mon_App", slug="mon-app")
    (fx.app_dir / ".workshop.env").write_text("X=1\n")
    runner = _live_runner("mon_app", fx.app_dir)
    entry, = [e for e in ident.scan_apps(runner, fx.parc) if e.folder == "Mon_App"]
    assert entry.managed is True and entry.reason is None
    assert entry.slug == "mon-app"
    assert entry.identity == ident.AppIdentity(
        slug="mon-app", folder="Mon_App", path=fx.app_dir,
        compose_project="mon_app", remote_url=str(fx.remote_app),
        branch="main", app_slug_env="mon-app")
    # atelier signalé, jamais refusé par le scan (refus = côté moteur, avant mutation)
    assert entry.workshop is True
    # un seul « docker ps » pour tout le scan
    assert [c for c, _kw in runner.calls if c[0] == "docker"] == \
        [["docker", "ps", "--format", "{{json .}}"]]


def test_scan_app_without_app_slug_is_unmanaged(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    (fx.app_dir / ".env").write_text("API_PORT=9101\n")     # pas de APP_SLUG
    entry, = ident.scan_apps(helpers.HybridRunner(), fx.parc)
    assert (entry.managed, entry.slug, entry.identity, entry.reason) == \
        (False, None, None, "no-app-slug")


def test_scan_app_with_a_malformed_app_slug_is_unmanaged(tmp_path):
    """Une identité non résoluble ne lève jamais : l'entrée porte la raison
    de l'erreur d'identité (contrat « IdentityError → managed=False + raison »)."""
    fx = helpers.make_app_parc(tmp_path)
    (fx.app_dir / ".env").write_text("APP_SLUG=../ailleurs\n")
    entry, = ident.scan_apps(helpers.HybridRunner(), fx.parc)
    assert (entry.managed, entry.slug, entry.identity, entry.reason) == \
        (False, "../ailleurs", None, "invalid_slug")


def test_scan_marks_a_duplicate_slug_unmanaged(tmp_path):
    """Deux dossiers qui déclarent le même ``APP_SLUG`` : aucun des deux n'est
    mis à jour automatiquement — l'anomalie est exposée, jamais résolue."""
    fx = helpers.make_app_parc(tmp_path)                  # APPS/monapp : APP_SLUG=monapp
    shutil.copytree(fx.app_dir, fx.parc / "APPS" / "AAA_meme_app")   # trié avant
    entries = {e.folder: e for e in ident.scan_apps(helpers.HybridRunner(), fx.parc)}
    assert set(entries) == {"AAA_meme_app", "monapp"}
    for entry in entries.values():
        assert (entry.managed, entry.identity, entry.reason, entry.slug) == \
            (False, None, "duplicate-slug", "monapp")


def test_scan_is_sorted_and_ignores_plain_files(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    (fx.parc / "APPS" / "README.txt").write_text("pas une app\n")
    (fx.parc / "APPS" / "ZZ_nonapp").mkdir()
    entries = ident.scan_apps(helpers.HybridRunner(), fx.parc)
    assert [e.folder for e in entries] == ["ZZ_nonapp", "monapp"]
    assert [(e.managed, e.reason) for e in entries] == \
        [(False, "non-app"), (True, None)]


def test_scan_without_apps_dir_returns_nothing(tmp_path):
    runner = helpers.HybridRunner()
    assert ident.scan_apps(runner, tmp_path) == []
    assert not (tmp_path / "APPS").exists()              # rien n'est créé
    assert runner.calls == []                            # aucune commande lancée


def test_scan_writes_nothing(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    (fx.app_dir / "VERSION").write_text("4.9.0\n")           # suivi, modifié
    (fx.app_dir / "DATA").mkdir()                            # non suivi
    (fx.parc / "APPS" / "MIGRATION").mkdir()
    before = _tree(tmp_path)
    ident.scan_apps(helpers.HybridRunner(), fx.parc)      # sans journal demandé
    assert _tree(tmp_path) == before


# ── Requête d'identité (ce que la CLI embarque dans un job) ─────────────────


def test_identity_request_shape(tmp_path):
    fx = helpers.make_app_parc(tmp_path, folder="Mon_App", slug="mon-app")
    runner = _live_runner("mon_app", fx.app_dir)
    identity = ident.resolve_app_identity(runner, fx.parc, "mon-app")
    assert ident.identity_request(identity) == {
        "folder": "Mon_App",
        "compose_project": "mon_app",
        "remote_url": str(fx.remote_app),
        "app_slug": "mon-app",
        "path": str(fx.app_dir),
    }
    assert list(ident.identity_request(identity)) == list(ident.REQUEST_KEYS)
    assert list(ident.REQUEST_KEYS) == [
        "folder", "compose_project", "remote_url", "app_slug", "path"]


def test_identity_request_round_trips_with_the_job_fixture(tmp_path):
    """Sans conteneur vivant, la requête produite est celle que la fixture
    des jobs ``app`` (tâches 5 à 13) embarque : même dossier, même projet
    (dossier en minuscules), même source."""
    fx = helpers.make_app_parc(tmp_path, folder="Mon_App", slug="mon-app")
    identity = ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "mon-app")
    assert ident.identity_request(identity) == helpers.identity_request_of(fx)


def test_identity_request_without_remote_keeps_none(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    _git("remote", "remove", "origin", cwd=fx.app_dir)
    identity = ident.resolve_app_identity(helpers.HybridRunner(), fx.parc, "monapp")
    assert ident.identity_request(identity)["remote_url"] is None


# ── Validation côté moteur ──────────────────────────────────────────────────


def test_validate_identity_accepts_the_disk_and_refuses_a_mismatch(tmp_path):
    """Le moteur ne devine jamais : l'identité reçue dans la requête d'un
    job doit coller au disque, sinon refus avec un remède."""
    fx = helpers.make_app_parc(tmp_path, folder="Mon_App", slug="mon-app")
    request = helpers.identity_request_of(fx)
    before = _tree(tmp_path)
    accepted = ident.validate_identity(helpers.HybridRunner(), fx.parc, request)
    assert isinstance(accepted, ident.AppIdentity)
    assert (accepted.slug, accepted.folder, accepted.path, accepted.compose_project) == \
        ("mon-app", "Mon_App", fx.app_dir, "mon_app")
    assert (accepted.remote_url, accepted.branch, accepted.app_slug_env) == \
        (str(fx.remote_app), "main", "mon-app")
    assert _tree(tmp_path) == before                       # lecture seule
    # APP_SLUG du .env ≠ slug de la requête → refus, avec un remède
    forged = {**request, "app_slug": "autre-slug"}
    with pytest.raises(ident.IdentityError) as caught:
        ident.validate_identity(helpers.HybridRunner(), fx.parc, forged)
    assert caught.value.reason == "mismatch"
    assert "autre-slug" in str(caught.value) and caught.value.remedy


def test_validate_identity_refuses_a_missing_folder_and_a_missing_compose(tmp_path):
    fx = helpers.make_app_parc(tmp_path)
    request = helpers.identity_request_of(fx)
    (fx.app_dir / "docker-compose.yml").unlink()
    with pytest.raises(ident.IdentityError) as caught:
        ident.validate_identity(helpers.HybridRunner(), fx.parc, request)
    assert caught.value.reason == "mismatch"
    assert "docker-compose.yml" in str(caught.value) and caught.value.remedy
    with pytest.raises(ident.IdentityError) as caught:
        ident.validate_identity(helpers.HybridRunner(), fx.parc,
                                {**request, "folder": "absente"})
    assert caught.value.reason == "mismatch"
    assert "APPS/absente" in str(caught.value) and caught.value.remedy


def test_validate_identity_recrosses_the_path_of_the_request(tmp_path):
    """Le chemin reçu doit désigner le dossier ``APPS/<folder>`` du parc du
    moteur — jamais un autre dossier (requête d'un autre parc, forgée)."""
    fx = helpers.make_app_parc(tmp_path)
    request = helpers.identity_request_of(fx)
    ailleurs = {**request, "path": str(fx.parc / "APPS" / "ailleurs")}
    with pytest.raises(ident.IdentityError) as caught:
        ident.validate_identity(helpers.HybridRunner(), fx.parc, ailleurs)
    assert caught.value.reason == "mismatch"
    assert caught.value.remedy
    # un parc atteint par un lien symbolique désigne bien le même dossier
    link = tmp_path / "lien-parc"
    link.symlink_to(fx.parc, target_is_directory=True)
    accepted = ident.validate_identity(helpers.HybridRunner(), link, request)
    assert accepted.path == link / "APPS" / "monapp"


def test_validate_identity_never_leaves_the_apps_dir(tmp_path):
    """Un ``folder`` qui désigne un dossier hors de ``APPS/`` est refusé,
    même s'il ressemble parfaitement à l'app (même ``APP_SLUG``, compose
    présent, chemin cohérent) : le moteur n'opère que sous ``APPS/<folder>``."""
    fx = helpers.make_app_parc(tmp_path)
    piege = fx.parc / "piege"                          # hors de APPS/
    piege.mkdir()
    (piege / ".env").write_text("APP_SLUG=monapp\n")
    (piege / "docker-compose.yml").write_text("services: {}\n")
    request = {**helpers.identity_request_of(fx), "folder": "../piege",
               "path": str(piege)}
    with pytest.raises(ident.IdentityError) as caught:
        ident.validate_identity(helpers.HybridRunner(), fx.parc, request)
    assert caught.value.reason == "mismatch"
    assert "../piege" in str(caught.value) and caught.value.remedy


def test_validate_identity_refuses_an_incomplete_request(tmp_path):
    """Clé manquante ou vide : un refus expliqué, jamais une exception
    brute du moteur."""
    fx = helpers.make_app_parc(tmp_path)
    request = helpers.identity_request_of(fx)
    for broken in ({k: v for k, v in request.items() if k != key}
                   for key in ("folder", "app_slug", "compose_project")):
        with pytest.raises(ident.IdentityError) as caught:
            ident.validate_identity(helpers.HybridRunner(), fx.parc, broken)
        assert caught.value.reason == "mismatch", broken
    for broken in ({**request, "folder": ""}, {**request, "app_slug": ""},
                   {**request, "compose_project": ""}, {}, None):
        with pytest.raises(ident.IdentityError) as caught:
            ident.validate_identity(helpers.HybridRunner(), fx.parc, broken)
        assert caught.value.reason == "mismatch"
        assert caught.value.remedy


def test_validate_identity_keeps_a_missing_remote_as_none(tmp_path):
    """Sans remote, la requête porte ``None`` — jamais la chaîne « None » :
    la préparation du job refuse elle-même une source absente (raison
    ``identity``)."""
    fx = helpers.make_app_parc(tmp_path)
    request = helpers.identity_request_of(fx)
    without = {**request, "remote_url": None}
    assert ident.validate_identity(
        helpers.HybridRunner(), fx.parc, without).remote_url is None
    absent = {key: value for key, value in request.items() if key != "remote_url"}
    assert ident.validate_identity(
        helpers.HybridRunner(), fx.parc, absent).remote_url is None


# ── Garde : le module reste sous la garde « aucun import différé » ─────────


def test_identity_module_is_under_the_deferred_import_guard():
    """La garde AST de test_engine.py parcourt ``engine*.py`` : le module
    d'identité en fait partie — jamais d'import dans une fonction (spéc §7)."""
    pkg = Path(ident.__file__).parent
    assert pkg == Path(helpers.engine_proc.__file__).parent
    assert Path(ident.__file__).name in [p.name for p in pkg.glob("engine*.py")]

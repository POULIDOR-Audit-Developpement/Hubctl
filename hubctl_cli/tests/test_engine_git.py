# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_git — source git HTTPS+PAT, cible figée, worktrees
(tâche 3 du plan « refonte du système de mise à jour », spéc §7-1 et §10),
puis fetch d'un SHA explicite, clone et résolution du pin socle (livraison 2),
et le réglage de la source écrit par le démon (livraison 3, tâche 2).

Chaque scénario monte des dépôts git LOCAUX (chemins de fichiers, jamais le
réseau) : un dépôt bare sert d'origine, un clone vivant joue le dépôt du
parc. Contrat central : le PAT ne transite JAMAIS par ``argv`` — il passe
par l'environnement ``GIT_CONFIG_COUNT``/``GIT_CONFIG_KEY_n``/``GIT_CONFIG_VALUE_n``
et disparaît pour un dépôt public (``auth_env(None) == {}``).

Les fonctions du module reçoivent leur exécuteur (``run``) injecté : les
tests utilisent ``real_run``, double local du contrat ``engine_proc.run``
(tâche 1) — cette branche d'isolation précède la fusion de engine_proc.
"""
import base64
import errno
import json
import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from hubctl_cli import engine_git as git
from hubctl_cli.tests import engine_helpers as helpers


# ── Exécuteur réel (contrat engine_proc.run) et helpers git ─────────────────


@dataclass
class _RunResult:
    """Triple minimal lu par engine_git (returncode, stdout, stderr)."""

    returncode: int
    stdout: str
    stderr: str


def real_run(cmd: list[str], *, log_path=None, cwd=None, env=None, timeout=None, **_kw):
    """Double local de ``engine_proc.run`` : exécute et journalise."""
    result = subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout,
                            capture_output=True, text=True)
    if log_path is not None:
        log_path = Path(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"$ {' '.join(cmd)}\n{result.stdout}{result.stderr}")
    return _RunResult(result.returncode, result.stdout, result.stderr)


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True,
                            capture_output=True, text=True)
    return result.stdout


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-b", "main", cwd=path)
    _git("config", "user.email", "test@test.local", cwd=path)
    _git("config", "user.name", "test", cwd=path)
    return path


def _head(repo: Path) -> str:
    return _git("rev-parse", "HEAD", cwd=repo).strip()


def _bare_with_commit(tmp_path: Path, version: str = "3.100.0") -> tuple[Path, Path]:
    """(remote, live) : dépôt bare (branche ``main``, 1 commit VERSION) et
    son clone vivant — l'URL de source est un chemin de fichier."""
    src = _init_repo(tmp_path / "src")
    (src / "VERSION").write_text(f"{version}\n")
    _git("add", "-A", cwd=src)
    _git("commit", "-m", "c1", cwd=src)
    remote = tmp_path / "remote.git"
    _git("clone", "--bare", str(src), str(remote), cwd=tmp_path)
    live = tmp_path / "live"
    _git("clone", str(remote), str(live), cwd=tmp_path)
    return remote, live


def _meta_with_submodule(tmp_path: Path) -> tuple[Path, Path]:
    """(remote_sub, meta) : méta vivant avec ``.gitmodules`` et le gitlink
    HUB_base, posés depuis un dépôt bare local (pattern test_update_serve)."""
    sub_src = _init_repo(tmp_path / "sub_src")
    (sub_src / "VERSION").write_text("1.0.0\n")
    _git("add", "-A", cwd=sub_src)
    _git("commit", "-m", "sub c1", cwd=sub_src)
    remote_sub = tmp_path / "sub.git"
    _git("clone", "--bare", str(sub_src), str(remote_sub), cwd=tmp_path)
    meta = _init_repo(tmp_path / "meta")
    _git("-c", "protocol.file.allow=always", "submodule", "add",
         str(remote_sub), "HUB_base", cwd=meta)
    _git("config", "protocol.file.allow", "always", cwd=meta)
    _git("commit", "-am", "add submodule", cwd=meta)
    return remote_sub, meta


# Branche secondaire des dépôts nus de test (jamais « main »).
_STRAY_BRANCH = "stray"


def _commit_on_stray_branch(remote: Path) -> str:
    """Commit d'un dépôt nu qui n'est PAS sur ``main`` : retourne son SHA, la
    forme d'un gitlink « hors branche suivie » (commit d'une branche
    secondaire, d'une PR mergée…). Deux commits sont posés sur
    ``_STRAY_BRANCH`` et le PREMIER est retourné : il n'est même pas une
    pointe de ref. Le dépôt nu ne sert un SHA hors pointes de refs que s'il y
    est autorisé (``uploadpack.allowAnySHA1InWant``, activé sur GitHub) :
    l'autorisation est posée ici."""
    _git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=remote)
    tree = _git("rev-parse", "main^{tree}", cwd=remote).strip()
    parent = _head(remote)
    shas: list[str] = []
    for message in ("hors main 1", "hors main 2"):
        shas.append(_git("-c", "user.name=test", "-c", "user.email=test@test.local",
                         "commit-tree", tree, "-p", parent, "-m", message,
                         cwd=remote).strip())
        parent = shas[-1]
    _git("update-ref", f"refs/heads/{_STRAY_BRANCH}", shas[-1], cwd=remote)
    return shas[0]


def _socle_repo_with_versions(tmp_path: Path, versions: list[str]) -> tuple[Path, str]:
    """(dépôt, SHA du premier commit) : un commit de release par version sur
    ``main``, ``VERSION`` posée à chaque fois — l'historique d'un socle."""
    assert versions, "au moins une version"
    repo = _init_repo(tmp_path / "socle")
    first = ""
    for version in versions:
        (repo / "VERSION").write_text(f"{version}\n")
        _git("add", "-A", cwd=repo)
        _git("commit", "-m", f"release {version}", cwd=repo)
        first = first or _head(repo)
    return repo, first


# ── Normalisation et source ──────────────────────────────────────────────────


def test_normalize_git_url(tmp_path):
    assert git.normalize_git_url("git@github.com:org/repo.git") == "https://github.com/org/repo.git"
    assert git.normalize_git_url("https://github.com/org/repo.git") == "https://github.com/org/repo.git"
    assert git.normalize_git_url("ssh://git@github.com/org/repo") == "https://github.com/org/repo.git"
    assert git.normalize_git_url("  /chemin/local/depot.git  ") == "/chemin/local/depot.git"


def test_resolve_source_url_prefers_override_and_normalizes(tmp_path):
    _remote, live = _bare_with_commit(tmp_path)
    # le clone vivant pointe déjà le bare en origin ; on le détourne en SSH
    _git("remote", "set-url", "origin", "git@github.com:org/repo.git", cwd=live)
    assert git.resolve_source_url(live, "https://example.com/fork.git") == "https://example.com/fork.git"
    # la surcharge est normalisée elle aussi (spéc §10 : fetch toujours HTTPS)
    assert git.resolve_source_url(live, "git@example.com:fork/repo.git") == "https://example.com/fork/repo.git"
    # sans surcharge : l'origin du clone vivant, normalisé
    assert git.resolve_source_url(live, None) == "https://github.com/org/repo.git"


def test_auth_env_none_is_empty_and_pat_uses_git_config():
    # dépôt public : usage anonyme, rien n'est envoyé
    assert git.auth_env(None) == {}
    assert git.auth_env("") == {}
    env_pat = git.auth_env("ghpXYZ")
    assert env_pat["GIT_CONFIG_COUNT"] == "1"
    assert env_pat["GIT_CONFIG_KEY_0"] == "http.extraheader"
    header = env_pat["GIT_CONFIG_VALUE_0"]
    assert header.startswith("AUTHORIZATION: basic ")
    assert base64.b64decode(header.split()[-1]).decode() == "x-access-token:ghpXYZ"


def test_git_config_env_numbers_each_pair():
    pairs = git.git_config_env([("a.b", "1"), ("c.d", "2")])
    assert pairs == {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "1",
        "GIT_CONFIG_KEY_1": "c.d", "GIT_CONFIG_VALUE_1": "2",
    }


# ── Fetch et cible ───────────────────────────────────────────────────────────


def test_fetch_ref_populates_engine_namespace_and_never_leaks_pat(tmp_path):
    remote, live = _bare_with_commit(tmp_path)          # branche main, 1 commit
    calls = []

    def spy(cmd, **kw):
        calls.append((cmd, kw))
        return real_run(cmd, **kw)

    sha = git.fetch_ref(spy, live, str(remote), "main", pat="ghpXYZ",
                        log_path=tmp_path / "l.log", timeout=60)
    assert sha == _head(remote)
    assert git.git_out(real_run, "rev-parse", "refs/remotes/engine/main", cwd=live,
                       log_path=tmp_path / "l.log") == sha
    assert all("ghpXYZ" not in " ".join(c) for c, _ in calls)          # jamais en argv
    assert any("GIT_CONFIG_VALUE_0" in (kw.get("env") or {}) for _, kw in calls)


def test_fetch_ref_failure_raises_source_error(tmp_path):
    remote, live = _bare_with_commit(tmp_path)
    with pytest.raises(git.SourceError):
        git.fetch_ref(real_run, live, str(remote), "branche-inconnue", pat=None,
                      log_path=tmp_path / "l.log", timeout=60)


def test_target_version(tmp_path):
    remote, _live = _bare_with_commit(tmp_path, version="3.100.0")
    sha = _head(remote)
    # contenu de VERSION au SHA figé (dépouillé)
    assert git.target_version(real_run, remote, sha, log_path=tmp_path / "l.log") == "3.100.0"
    # fichier absent au SHA → None (jamais d'exception)
    src_head = _head(tmp_path / "src")
    (tmp_path / "src" / "VERSION").unlink()
    _git("add", "-A", cwd=tmp_path / "src")
    _git("commit", "-m", "sans version", cwd=tmp_path / "src")
    assert git.target_version(real_run, remote, src_head, log_path=tmp_path / "l.log") == "3.100.0"
    assert git.target_version(real_run, tmp_path / "src", _head(tmp_path / "src"),
                              log_path=tmp_path / "l.log") is None
    # SHA inconnu → None
    assert git.target_version(real_run, remote, "f" * 40, log_path=tmp_path / "l.log") is None


def test_has_commit_current_branch_head_sha(tmp_path):
    remote, live = _bare_with_commit(tmp_path)
    sha = _head(remote)
    git.fetch_ref(real_run, live, str(remote), "main", pat=None,
                  log_path=tmp_path / "l.log", timeout=60)
    assert git.has_commit(real_run, live, sha, log_path=tmp_path / "l.log") is True
    assert git.has_commit(real_run, live, "f" * 40, log_path=tmp_path / "l.log") is False
    assert git.current_branch(real_run, live, log_path=tmp_path / "l.log") == "main"
    assert git.head_sha(real_run, live, log_path=tmp_path / "l.log") == _head(live)
    # HEAD détaché = état normal d'un déploiement → None
    _git("checkout", "--detach", cwd=live)
    assert git.current_branch(real_run, live, log_path=tmp_path / "l.log") is None


# ── SHA explicite, clone, pin socle (livraison 2, tâche 1) ───────────────────
# Un gitlink peut figer un commit qui n'est PAS sur la branche suivie de la
# source ; le socle se checkout au pin `APP_SOCLE_VERSION`, résolu dans
# l'historique ; une installation clone l'app au lieu de la fetcher.


def test_fetch_commit_retrieves_sha_absent_from_branch(tmp_path):
    remote, live = _bare_with_commit(tmp_path)          # main = 1 commit
    stray = _commit_on_stray_branch(remote)             # commit hors main
    log_path = tmp_path / "l.log"
    assert not git.has_commit(real_run, live, stray, log_path=log_path)   # absent du vivant
    refs_before = _git("for-each-ref", cwd=live)
    sha = git.fetch_commit(real_run, live, str(remote), stray, pat=None,
                           log_path=log_path, timeout=60)
    assert sha == stray and git.has_commit(real_run, live, stray, log_path=log_path)
    # le commit est en cache dans le vivant, sans qu'aucune ref ne bouge
    assert _git("for-each-ref", cwd=live) == refs_before


def test_fetch_commit_source_error_on_failure(tmp_path):
    remote, live = _bare_with_commit(tmp_path)
    log_path = tmp_path / "l.log"
    missing = "f" * 40                                  # objet inexistant côté source
    with pytest.raises(git.SourceError):
        git.fetch_commit(real_run, live, str(remote), missing, pat=None,
                         log_path=log_path, timeout=60)
    assert not git.has_commit(real_run, live, missing, log_path=log_path)
    # source injoignable pour un commit que le vivant n'a pas
    stray = _commit_on_stray_branch(remote)
    with pytest.raises(git.SourceError):
        git.fetch_commit(real_run, live, str(tmp_path / "absent.git"), stray,
                         pat=None, log_path=log_path, timeout=60)


def test_fetch_commit_never_passes_pat_in_argv(tmp_path):
    remote, live = _bare_with_commit(tmp_path)
    stray = _commit_on_stray_branch(remote)
    log_path = tmp_path / "l.log"
    calls = []

    def spy(cmd, **kw):
        calls.append((cmd, kw))
        return real_run(cmd, **kw)

    sha = git.fetch_commit(spy, live, str(remote), stray, pat="ghpXYZ",
                           log_path=log_path, timeout=60)
    assert sha == stray
    assert all("ghpXYZ" not in " ".join(c) for c, _ in calls)          # jamais en argv
    assert any("GIT_CONFIG_VALUE_0" in (kw.get("env") or {}) for _, kw in calls)
    assert "ghpXYZ" not in log_path.read_text()                        # jamais dans le journal


def test_fetch_commit_never_recurses_into_submodules(tmp_path):
    """Le constat recette VM vaut pour un SHA brut : git enchaîne le fetch
    « on-demand » des sous-modules dès que le commit apporté fige un gitlink
    inconnu du sous-module vivant. Une origin morte ferait échouer la
    récupération du commit lui-même."""
    fx = helpers.make_hub_parc(tmp_path)
    target_sha = helpers.publish_release(fx, "3.101.0")  # gitlink inconnu du vivant
    dead = str(tmp_path / "mort.git")                    # origin morte du sous-module
    _git("remote", "set-url", "origin", dead, cwd=fx.hub_dir)
    _git("config", "submodule.HUB_base.url", dead, cwd=fx.parc)
    log_path = tmp_path / "l.log"
    assert not git.has_commit(real_run, fx.parc, target_sha, log_path=log_path)
    sha = git.fetch_commit(real_run, fx.parc, str(fx.remote_meta), target_sha,
                           pat=None, log_path=log_path, timeout=60)
    assert sha == target_sha
    assert git.has_commit(real_run, fx.parc, target_sha, log_path=log_path)


def test_clone_repo_then_head(tmp_path):
    remote, _live = _bare_with_commit(tmp_path)
    log_path = tmp_path / "l.log"
    dest = tmp_path / "clone"
    sha = git.clone_repo(real_run, str(remote), dest, pat=None,
                         log_path=log_path, timeout=60)
    assert sha == _head(remote) and (dest / ".git").exists()
    assert (dest / "VERSION").read_text() == "3.100.0\n"
    # la branche suivie est un choix explicite : une branche secondaire aussi
    _commit_on_stray_branch(remote)
    tip = _git("rev-parse", _STRAY_BRANCH, cwd=remote).strip()
    assert git.clone_repo(real_run, str(remote), tmp_path / "clone-stray", pat=None,
                          branch=_STRAY_BRANCH, log_path=log_path, timeout=60) == tip


def test_clone_repo_refuses_existing_dest(tmp_path):
    remote, _live = _bare_with_commit(tmp_path)
    log_path = tmp_path / "l.log"
    # dossier VIDE : git l'accepterait — le moteur refuse et ne lance rien
    dest = tmp_path / "clone"
    dest.mkdir()
    calls = []

    def spy(cmd, **kw):
        calls.append(cmd)
        return real_run(cmd, **kw)

    with pytest.raises(git.SourceError):
        git.clone_repo(spy, str(remote), dest, pat=None,
                       log_path=log_path, timeout=60)
    assert calls == []
    assert dest.is_dir() and list(dest.iterdir()) == []
    # fichier existant : refus, contenu intact
    existing = tmp_path / "existant"
    existing.write_text("intact\n")
    with pytest.raises(git.SourceError):
        git.clone_repo(real_run, str(remote), existing, pat=None,
                       log_path=log_path, timeout=60)
    assert existing.read_text() == "intact\n"


def test_socle_commit_for_version_walks_history(tmp_path):
    socle, _first_sha = _socle_repo_with_versions(tmp_path, ["2.45.1", "2.46.0"])   # 2 commits sur main
    log_path = tmp_path / "l.log"
    assert git.socle_commit_for_version(real_run, socle, "2.45.1",
                                        log_path=log_path) == _first_sha
    assert git.socle_commit_for_version(real_run, socle, "9.9.9",
                                        log_path=log_path) is None
    # la tête se résout aussi ; comparaison exacte, jamais un préfixe
    assert git.socle_commit_for_version(real_run, socle, "2.46.0",
                                        log_path=log_path) == _head(socle)
    assert git.socle_commit_for_version(real_run, socle, "2.45",
                                        log_path=log_path) is None
    # le pin est dépouillé comme le contenu du fichier VERSION
    assert git.socle_commit_for_version(real_run, socle, " 2.45.1\n",
                                        log_path=log_path) == _first_sha
    # la fenêtre borne le parcours : la plus ancienne version en sort
    assert git.socle_commit_for_version(real_run, socle, "2.45.1",
                                        log_path=log_path, max_walk=1) is None


def test_socle_commit_for_version_walks_a_given_ref(tmp_path):
    """Un sous-module du parc n'a pas de branche locale ``main`` sur une
    installation cliente (HEAD détaché) : le parcours suit le ref demandé —
    celui que le moteur vient de fetcher sous ``refs/remotes/engine/``."""
    socle, first_sha = _socle_repo_with_versions(tmp_path, ["2.45.1", "2.46.0"])
    log_path = tmp_path / "l.log"
    _git("update-ref", "refs/remotes/engine/main", _head(socle), cwd=socle)
    _git("branch", "-m", "main", "release", cwd=socle)       # plus de « main » local
    with pytest.raises(git.SourceError):
        git.socle_commit_for_version(real_run, socle, "2.45.1", log_path=log_path)
    assert git.socle_commit_for_version(real_run, socle, "2.45.1",
                                        ref="refs/remotes/engine/main",
                                        log_path=log_path) == first_sha


# ── Sous-modules ─────────────────────────────────────────────────────────────


def test_gitlink_shas_and_gitmodules_at(tmp_path):
    remote_sub, meta = _meta_with_submodule(tmp_path)
    sha = _head(meta)
    modules = git.gitmodules_at(real_run, meta, sha, log_path=tmp_path / "l.log")
    assert set(modules) == {"HUB_base"}
    assert modules["HUB_base"]["path"] == "HUB_base"
    assert modules["HUB_base"]["url"] == str(remote_sub)
    links = git.gitlink_shas(real_run, meta, sha, log_path=tmp_path / "l.log")
    assert links == {"HUB_base": _head(meta / "HUB_base")}


def test_effective_submodule_url_honours_local_override(tmp_path):
    remote_sub, meta = _meta_with_submodule(tmp_path)
    sha = _head(meta)
    base_url = git.gitmodules_at(real_run, meta, sha,
                                 log_path=tmp_path / "l.log")["HUB_base"]["url"]
    # sans surcharge locale : l'URL du .gitmodules de la source
    assert git.effective_submodule_url(real_run, meta, "HUB_base", base_url,
                                       log_path=tmp_path / "l.log") == base_url
    # surcharge locale submodule.HUB_base.url du clone : elle gagne
    fork = tmp_path / "fork.git"
    _git("clone", "--bare", str(remote_sub), str(fork), cwd=tmp_path)
    _git("config", "submodule.HUB_base.url", str(fork), cwd=meta)
    assert git.effective_submodule_url(real_run, meta, "HUB_base", base_url,
                                       log_path=tmp_path / "l.log") == str(fork)


# ── Worktrees détachés ───────────────────────────────────────────────────────


def test_materialize_and_release_worktrees(tmp_path):
    remote, live = _bare_with_commit(tmp_path)
    sha = _head(remote)
    before = (live / "VERSION").read_text()
    dest = tmp_path / "work" / "meta"
    items = [(live, sha, dest)]
    git.materialize(real_run, items, log_path=tmp_path / "l.log")
    # l'arbre cible est materialisé, le dossier vivant n'est pas modifié
    assert (dest / "VERSION").read_text() == before
    assert _head(live) == sha
    assert _git("status", "--porcelain", cwd=live).strip() == ""
    # re-matérialisation : la destination existante est retirée d'abord
    (dest / "VERSION").write_text("sali\n")
    git.materialize(real_run, items, log_path=tmp_path / "l.log")
    assert (dest / "VERSION").read_text() == before
    # libération : la destination est supprimée, le vivant reste sain
    git.release_worktrees(real_run, items, log_path=tmp_path / "l.log")
    assert not dest.exists()
    assert _git("status", "--porcelain", cwd=live).strip() == ""


# ── Empreinte du code et configuration de source ─────────────────────────────


def test_code_fingerprint_changes_when_a_module_changes(tmp_path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "a.py").write_text("x = 1\n")
    fingerprint = git.code_fingerprint(pkg)
    assert len(fingerprint) == 64
    (pkg / "a.py").write_text("x = 2\n")
    assert git.code_fingerprint(pkg) != fingerprint


def test_load_source_config_missing_files_give_empty(tmp_path):
    cfg = git.load_source_config(tmp_path)
    assert cfg.url is None and cfg.pat is None


def test_load_source_config_reads_url_and_pat(tmp_path):
    (tmp_path / "update_source.json").write_text(
        '{"url": "git@github.com:org/repo.git"}\n', encoding="utf-8")
    (tmp_path / "update_source.pat").write_text("ghpXYZ\n", encoding="utf-8")
    cfg = git.load_source_config(tmp_path)
    assert cfg.url == "https://github.com/org/repo.git"
    assert cfg.pat == "ghpXYZ"


# ── Réglage de la source : l'écriture hôte (livraison 3, tâche 2) ─────────────
# Le Hub ne peut pas écrire sur l'hôte : PUT /source fait écrire le réglage au
# démon — update_source.json et update_source.pat (0600, atomique). Le PAT ne
# transite que par le corps de la requête et ce fichier : jamais dans une
# erreur, jamais dans un reste de fichier temporaire.

_PAT = "ghp_" + "x" * 36
_URL = "https://github.com/org/repo.git"
_JSON = "update_source.json"
_PAT_FILE = "update_source.pat"


def test_save_source_config_writes_url_and_pat(tmp_path):
    git.save_source_config(tmp_path, url=_URL, pat=_PAT)
    assert json.loads((tmp_path / _JSON).read_text(encoding="utf-8")) == {"url": _URL}
    assert (tmp_path / _PAT_FILE).read_text(encoding="utf-8") == _PAT
    assert git.load_source_config(tmp_path) == git.SourceConfig(url=_URL, pat=_PAT)


@pytest.mark.parametrize("umask", [0o022, 0o077])
def test_save_source_config_pat_file_is_0600_whatever_the_umask(tmp_path, umask):
    """Le mode est celui de l'écriture, jamais hérité du umask : le démon
    tourne sous UMask=0077, un lancement à la main sous 0022 — même fichier."""
    previous = os.umask(umask)
    try:
        git.save_source_config(tmp_path, url=None, pat=_PAT)
    finally:
        os.umask(previous)
    assert stat.S_IMODE((tmp_path / _PAT_FILE).stat().st_mode) == 0o600


def test_save_source_config_none_leaves_each_file_untouched(tmp_path):
    (tmp_path / _JSON).write_text('{"url": "https://old.example/a.git"}\n', encoding="utf-8")
    (tmp_path / _PAT_FILE).write_text("ancien-jeton\n", encoding="utf-8")
    git.save_source_config(tmp_path, url=None, pat=None)      # rien à changer : rien n'est écrit
    assert (tmp_path / _JSON).read_text(encoding="utf-8") == '{"url": "https://old.example/a.git"}\n'
    assert (tmp_path / _PAT_FILE).read_text(encoding="utf-8") == "ancien-jeton\n"
    git.save_source_config(tmp_path, url=_URL, pat=None)      # l'un sans l'autre
    assert (tmp_path / _PAT_FILE).read_text(encoding="utf-8") == "ancien-jeton\n"
    git.save_source_config(tmp_path, url=None, pat=_PAT)
    assert json.loads((tmp_path / _JSON).read_text(encoding="utf-8")) == {"url": _URL}
    # rien à écrire, rien d'écrit : un état neuf reste neuf
    neuf = tmp_path / "neuf"
    neuf.mkdir()
    git.save_source_config(neuf, url=None, pat=None)
    assert list(neuf.iterdir()) == []


def test_save_source_config_empty_pat_removes_the_file(tmp_path):
    (tmp_path / _PAT_FILE).write_text("ancien-jeton\n", encoding="utf-8")
    git.save_source_config(tmp_path, url=None, pat="")        # « plus de PAT » : dépôt public
    assert not (tmp_path / _PAT_FILE).exists()
    git.save_source_config(tmp_path, url=None, pat="   ")     # vide d'espaces : idem
    git.save_source_config(tmp_path, url=None, pat="")        # déjà absent : pas d'erreur
    assert not (tmp_path / _PAT_FILE).exists()


def test_save_source_config_replaces_the_pat_whole_and_leaves_no_temp_file(tmp_path, monkeypatch):
    """Le PAT est remplacé ENTIER, par ``os.replace`` sur un fichier temporaire
    déjà private — l'ancien reste lisible intact jusqu'au remplacement (jamais
    un PAT tronqué vu d'un job concurrent), aucun reste à côté, et un fichier
    d'abord trop ouvert (posé à la main en 0644) finit en 0600."""
    old = tmp_path / _PAT_FILE
    old.write_text("ancien-jeton\n", encoding="utf-8")
    os.chmod(old, 0o644)
    seen = []
    real_replace = os.replace

    def replace(src, dst):
        seen.append((Path(src).read_text(encoding="utf-8"), Path(dst),
                     Path(dst).read_text(encoding="utf-8"), Path(src).parent == tmp_path,
                     stat.S_IMODE(Path(src).stat().st_mode)))
        return real_replace(src, dst)

    monkeypatch.setattr(git.os, "replace", replace)
    git.save_source_config(tmp_path, url=None, pat=_PAT)
    assert len(seen) == 1
    content, destination, old_content, same_dir, temp_mode = seen[0]
    assert (content, destination, old_content, same_dir, temp_mode) == (
        _PAT, old, "ancien-jeton\n", True, 0o600)
    assert old.read_text(encoding="utf-8") == _PAT
    assert stat.S_IMODE(old.stat().st_mode) == 0o600
    assert sorted(entry.name for entry in tmp_path.iterdir()) == [_PAT_FILE]


def test_save_source_config_failure_writes_nothing_at_all(tmp_path, monkeypatch):
    """L'URL et le PAT se changent ensemble ou pas : un réglage à moitié
    appliqué enverrait un jeton au mauvais hôte. Ici l'écriture du PAT
    échoue (disque plein) alors que l'URL était demandée aussi — ni l'un ni
    l'autre ne bouge, aucun temporaire ne reste."""
    (tmp_path / _JSON).write_text('{"url": "https://old.example/a.git"}\n', encoding="utf-8")
    (tmp_path / _PAT_FILE).write_text("ancien-jeton\n", encoding="utf-8")

    def full(*_a, **_k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(git.tempfile, "mkstemp", full)
    with pytest.raises(OSError):
        git.save_source_config(tmp_path, url=_URL, pat=_PAT)
    assert git.load_source_config(tmp_path) == git.SourceConfig(
        url="https://old.example/a.git", pat="ancien-jeton")
    assert sorted(entry.name for entry in tmp_path.iterdir()) == [_JSON, _PAT_FILE]


@pytest.mark.parametrize("given, attendu", [
    (_URL, _URL),
    ("  git@github.com:org/repo.git ", _URL),                # syntaxe scp : normalisée
    ("ssh://git@github.com/org/repo.git", _URL),
    ("https://github.com/org/repo", "https://github.com/org/repo"),
], ids=["https", "scp", "ssh", "https-sans-git"])
def test_save_source_config_normalizes_the_url(tmp_path, given, attendu):
    git.save_source_config(tmp_path, url=given, pat=None)
    assert json.loads((tmp_path / _JSON).read_text(encoding="utf-8")) == {"url": attendu}


@pytest.mark.parametrize("given", [
    "http://github.com/org/repo.git",                        # jamais de PAT sur du HTTP
    "https://us3r:chut-ne-pas-echo@github.com/org/repo.git",  # identifiants incorporés
    "us3r:chut-ne-pas-echo@github.com:org/repo.git",
    "ssh://us3r:chut-ne-pas-echo@github.com/org/repo.git",
    "https://@github.com/org/repo.git",
    "file:///srv/depot.git", "/chemin/local/depot.git", "git://github.com/org/repo.git",
    "https:///org/repo.git", "pas une url", "", "   ",
    "https://github.com/org/repo git",                       # une espace dedans
    5, ["https://github.com/org/repo.git"],
], ids=["http", "https-userinfo", "scp-userinfo", "ssh-userinfo", "userinfo-vide",
        "file", "chemin", "git", "sans-hôte", "pas-une-url", "vide", "blancs",
        "espace", "nombre", "liste"])
def test_save_source_config_rejects_url_that_is_not_bare_https(tmp_path, given):
    """L'URL doit être HTTPS, sans identifiants : le PAT a son propre
    réglage. Refus AVANT toute écriture — le PAT demandé avec elle n'est pas
    posé non plus — et le refus ne recopie jamais l'URL ni ce qu'elle porte."""
    with pytest.raises(ValueError) as refused:
        git.save_source_config(tmp_path, url=given, pat=_PAT)
    assert "url" in str(refused.value)
    assert "chut-ne-pas-echo" not in str(refused.value)
    assert "us3r" not in str(refused.value)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("given, attendu", [
    (_PAT, _PAT),
    (f"  {_PAT}\n", _PAT),
], ids=["tel quel", "entouré"])
def test_save_source_config_strips_the_pat(tmp_path, given, attendu):
    git.save_source_config(tmp_path, url=None, pat=given)
    assert (tmp_path / _PAT_FILE).read_text(encoding="utf-8") == attendu


@pytest.mark.parametrize("given", [
    "https://us3r:chut-ne-pas-echo@github.com/org/repo.git",   # une URL collée à la place du jeton
    "SSH://us3r:chut-ne-pas-echo@github.com/org/repo.git",     # quelque soit le schéma, la casse
    "deux\nmots", "deux mots",
    5, ["ghp_x"],
], ids=["url-avec-userinfo", "url-userinfo-majuscules", "saut-de-ligne",
        "espace", "nombre", "liste"])
def test_save_source_config_rejects_a_pat_that_is_not_a_bare_token(tmp_path, given):
    with pytest.raises(ValueError) as refused:
        git.save_source_config(tmp_path, url=_URL, pat=given)
    assert "pat" in str(refused.value).lower()
    assert "chut-ne-pas-echo" not in str(refused.value)
    assert list(tmp_path.iterdir()) == []


def test_save_source_config_defaults_to_the_engine_state_root(tmp_path, monkeypatch):
    """Sans racine : celle du moteur (``HUBCTL_STATE_DIR`` ou
    ``~/.config/hubctl``) — la même que ``load_source_config`` relit."""
    monkeypatch.setenv("HUBCTL_STATE_DIR", str(tmp_path))
    git.save_source_config(None, url=_URL, pat=_PAT)
    assert git.load_source_config(None) == git.SourceConfig(url=_URL, pat=_PAT)


# ── Intégration tâche 3 × 1 : git_out sur le VRAI exécuteur ─────────────────


def test_git_out_with_real_runner_captures_stdout(tmp_path):
    """Après fusion des tâches 1 et 3 : ``git_out`` doit lire la sortie via
    ``CmdResult.stdout`` du vrai exécuteur (capture), pas seulement le
    journal rédigé (ruling d'intégration du 07/12/2026)."""
    from hubctl_cli import engine_proc as proc

    repo = tmp_path / "repo"
    repo.mkdir()
    base = ["git", "-C", str(repo)]
    subprocess.run([*base, "init", "-q", "-b", "main"], check=True)
    (repo / "f.txt").write_text("x\n")
    subprocess.run([*base, "add", "."], check=True)
    subprocess.run([*base, "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "integration"], check=True)
    sha = subprocess.run([*base, "rev-parse", "HEAD"],
                         capture_output=True, text=True, check=True).stdout.strip()
    out = git.git_out(proc.run, "rev-parse", "HEAD", cwd=repo,
                      log_path=tmp_path / "l.log")
    assert out == sha


# ── Le fetch du méta ne dépend jamais des origins des sous-modules ───────────
# Constat recette VM 07/12 : `git fetch` du méta enchaîne un fetch récursif
# « on-demand » des sous-modules vers leur origin propre ; une origin morte
# (bundle de labo, dépôt sans droit) fait échouer le fetch du méta lui-même,
# alors que le moteur récupère chaque sous-module via son URL effective et le
# PAT (spec §10). Le moteur désactive donc cette récursion.
def test_fetch_ref_never_recurses_into_submodules(tmp_path):
    remote, live = _bare_with_commit(tmp_path)
    calls = []
    def spy(cmd, **kw):
        calls.append(list(cmd)); return real_run(cmd, **kw)
    git.fetch_ref(spy, live, str(remote), "main", pat=None,
                  log_path=tmp_path / "l.log", timeout=60)
    fetches = [c for c in calls if c[:2] == ["git", "fetch"]]
    assert fetches, "un git fetch est attendu"
    assert all("--recurse-submodules=no" in c for c in fetches), fetches

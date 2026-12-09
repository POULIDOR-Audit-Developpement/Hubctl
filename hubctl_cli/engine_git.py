# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Source git du moteur de mise à jour — HTTPS+PAT, cible figée, worktrees
(tâche 3 du plan « refonte du système de mise à jour »).

Spécification « système de mise à jour » §7-1 et §10 :

- le fetch passe **toujours** par HTTPS sur une URL explicite — l'origin SSH
  d'un clone n'est jamais utilisé pour la mise à jour ;
- le PAT n'apparaît **jamais** dans ``argv`` ni dans une config écrite : il
  transite par l'environnement ``GIT_CONFIG_COUNT``/``GIT_CONFIG_KEY_n``/
  ``GIT_CONFIG_VALUE_n`` (``http.extraheader`` par commande) et n'est pas
  envoyé du tout sur un dépôt public (``auth_env(None) == {}``) ;
- les objets sont fetchés dans les dépôts vivants eux-mêmes, sous l'espace
  de noms ``refs/remotes/engine/`` (ils servent de cache : rien à cloner
  deux fois) ; l'arbre cible est materialisé par des **worktrees détachés**,
  retirés en fin de job — le dossier vivant n'est jamais touché.

Toute commande git passe par l'exécuteur injecté ``run`` (contrat
``engine_proc.run``, tâche 1) avec ``env = {**os.environ, **GIT_ENV,
**auth_env(pat)}`` — jamais de git interactif (``GIT_TERMINAL_PROMPT=0``).

Le réglage de la source (``update_source.json`` et ``update_source.pat`` sous
la racine d'état) se lit par :func:`load_source_config` et s'écrit par
:func:`save_source_config` (livraison 3, tâche 2) : le Hub ne peut pas écrire
sur l'hôte, c'est le démon qui l'écrit pour lui — le PAT n'y transite que par
le corps de la requête et ce fichier 0600.
"""

import base64
import configparser
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from hubctl_cli import engine_journal


class SourceError(Exception):
    """Source git inutilisable (fetch impossible, clone illisible…)."""


# Jamais de git interactif (spéc §10) : pas de prompt terminal, pas d'askpass,
# messages git en anglais (journal stable).
GIT_ENV: dict[str, str] = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "true",
    "LC_ALL": "C",
}

# `git@h:p` (syntaxe scp) et `ssh://[user@]h[:port]/p` → HTTPS.
_SCP_LIKE_RE = re.compile(r"^[^@/]+@([^:/]+):(.+)$")
_SSH_URL_RE = re.compile(r"^ssh://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.+)$")

# Entrées gitlink (sous-module figé) dans `git ls-tree`.
_GITLINK_MODE = "160000"


def _https_url(host: str, path: str) -> str:
    """``https://<host>/<path>.git`` — sans doubler le ``.git`` final."""
    path = path.strip().rstrip("/")
    if not path.endswith(".git"):
        path = f"{path}.git"
    return f"https://{host}/{path}"


def normalize_git_url(url: str) -> str:
    """Normalise une URL git en HTTPS : ``git@h:p`` et ``ssh://git@h/p``
    deviennent ``https://h/p.git`` ; le reste est dépouillé et inchangé."""
    url = url.strip()
    match = _SSH_URL_RE.match(url)
    if match:
        return _https_url(match.group(1), match.group(2))
    match = _SCP_LIKE_RE.match(url)
    if match:
        return _https_url(match.group(1), match.group(2))
    return url


def resolve_source_url(live_repo: Path, override: str | None) -> str:
    """Source des mises à jour : ``override`` si fournie, sinon l'``origin``
    du clone vivant — normalisée en HTTPS (spéc §10 : jamais un downgrade de
    lignée, jamais l'origin SSH).

    Lecture locale de la config du clone, sans PAT ni réseau : la commande ne
    transporte rien de sensible, elle n'a pas besoin de l'exécuteur injecté.
    """
    if override:
        return normalize_git_url(override)
    try:
        result = subprocess.run(
            ["git", "-C", str(live_repo), "remote", "get-url", "origin"],
            capture_output=True, text=True, check=True, env=_git_env())
    except (subprocess.CalledProcessError, OSError) as exc:
        raise SourceError(f"origin du clone illisible : {exc}") from exc
    return normalize_git_url(result.stdout.strip())


def git_config_env(pairs: list[tuple[str, str]]) -> dict[str, str]:
    """Traduit des paires de config git en variables d'environnement
    ``GIT_CONFIG_COUNT`` / ``GIT_CONFIG_KEY_n`` / ``GIT_CONFIG_VALUE_n`` —
    config valable pour une seule commande, jamais écrite sur disque."""
    env = {"GIT_CONFIG_COUNT": str(len(pairs))}
    for index, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def auth_env(pat: str | None) -> dict[str, str]:
    """Environnement d'authentification git pour un PAT : ``{}`` si aucun
    (dépôt public : usage anonyme, rien n'est envoyé). Le PAT n'apparaît
    jamais en clair — en-tête ``AUTHORIZATION: basic <base64 de
    x-access-token:pat>``, passé par ``git_config_env``."""
    if not pat:
        return {}
    raw = f"x-access-token:{pat}".encode("utf-8")
    header = f"AUTHORIZATION: basic {base64.b64encode(raw).decode('ascii')}"
    return git_config_env([("http.extraheader", header)])


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environnement complet d'une commande git : process + ``GIT_ENV`` +
    surcharges (auth)."""
    env = {**os.environ, **GIT_ENV}
    if extra:
        env.update(extra)
    return env


def git_out(run, *args: str, cwd: Path, log_path: Path,
            env: dict | None = None) -> str:
    """Sortie dépouillée d'une commande git en lecture ; ``SourceError`` si
    la commande échoue."""
    result = run(["git", *args], cwd=cwd, log_path=log_path, env=_git_env(env),
                 capture=True)
    if result.returncode != 0:
        raise SourceError(
            f"git {' '.join(args)} a échoué (code {result.returncode})")
    return result.stdout.strip()


def fetch_ref(run, live_repo: Path, url: str, ref: str, *, pat: str | None,
              log_path: Path, timeout: float) -> str:
    """Fetch d'une branche par URL explicite dans l'espace de noms
    ``refs/remotes/engine/`` du dépôt vivant (cache du job) ; retourne le
    SHA fetché, lève ``SourceError`` si la commande échoue.

    Le PAT, s'il existe, transite par l'environnement — jamais en ``argv``
    (le journal de ``run`` recopie la ligne de commande), jamais dans la
    config écrite du clone.
    """
    # --recurse-submodules=no : le fetch du méta (ou d'un composant) ne dépend
    # JAMAIS des origins des sous-modules — git enchaînerait sinon un fetch
    # récursif « on-demand » vers l'origin propre de chacun (constat recette VM
    # 07/12 : origin morte → fetch du méta en échec). Le moteur récupère chaque
    # sous-module lui-même, via son URL effective et le PAT (spec §10).
    cmd = ["git", "fetch", "--no-tags", "--prune", "--recurse-submodules=no", url,
           f"+refs/heads/{ref}:refs/remotes/engine/{ref}"]
    result = run(cmd, cwd=live_repo, log_path=log_path,
                 env=_git_env(auth_env(pat)), timeout=timeout)
    if result.returncode != 0:
        raise SourceError(
            f"fetch de « {ref} » depuis la source a échoué "
            f"(code {result.returncode})")
    return git_out(run, "rev-parse", f"refs/remotes/engine/{ref}",
                   cwd=live_repo, log_path=log_path)


def fetch_commit(run, live_repo: Path, url: str, sha: str, *, pat: str | None,
                 log_path: Path, timeout: float) -> str:
    """Fetch d'un commit par son SHA explicite — un gitlink « hors branche
    suivie » (commit d'une pull request, d'une branche secondaire) que
    ``fetch_ref`` n'a pas apporté (livraison 2, tâche 1). Même URL, même PAT
    que ``fetch_ref`` ; aucune refspec : le commit arrive dans le dépôt
    vivant comme cache du job SANS qu'aucune ref ne bouge. Retourne le SHA,
    lève ``SourceError`` si la commande échoue.

    ``--recurse-submodules=no`` pour la même raison que ``fetch_ref`` : le
    commit apporté peut figer un gitlink inconnu du sous-module vivant, et
    git enchaînerait un fetch « on-demand » vers l'origin propre de celui-ci.
    """
    cmd = ["git", "fetch", "--no-tags", "--recurse-submodules=no", url, sha]
    result = run(cmd, cwd=live_repo, log_path=log_path,
                 env=_git_env(auth_env(pat)), timeout=timeout)
    if result.returncode != 0:
        raise SourceError(
            f"fetch du commit {sha[:7]} depuis la source a échoué "
            f"(code {result.returncode})")
    return sha


def clone_repo(run, url: str, dest: Path, *, pat: str | None,
               branch: str = "main", log_path: Path, timeout: float) -> str:
    """Clone de la branche suivie dans un dossier NEUF (installation d'une
    app, livraison 2) par URL explicite ; retourne le SHA de HEAD.
    ``SourceError`` si ``dest`` existe déjà — même vide : git l'accepterait,
    le moteur ne lance alors RIEN — ou si le clone échoue. L'``origin`` du
    clone est l'URL normale (HTTPS), jamais le PAT."""
    dest = Path(dest)
    if dest.exists() or dest.is_symlink():
        raise SourceError(f"le dossier de destination existe déjà : {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "clone", "--branch", branch, url, str(dest)]
    result = run(cmd, log_path=log_path, env=_git_env(auth_env(pat)),
                 timeout=timeout)
    if result.returncode != 0:
        raise SourceError(
            f"clone de {url} a échoué (code {result.returncode})")
    return git_out(run, "rev-parse", "HEAD", cwd=dest, log_path=log_path)


def has_commit(run, repo: Path, sha: str, *, log_path: Path) -> bool:
    """Vrai si le SHA désigne bien un commit connu du dépôt (gitlink
    résolvable dans l'historique fetché)."""
    result = run(["git", "cat-file", "-e", f"{sha}^{{commit}}"],
                 cwd=repo, log_path=log_path, env=_git_env())
    return result.returncode == 0


def target_version(run, repo: Path, sha: str, *, log_path: Path) -> str | None:
    """Contenu du fichier ``VERSION`` au SHA figé (spéc §10 : la cible
    s'affiche comme version, jamais comme un tag décoratif) ; ``None`` si
    le fichier est absent ou illisible à ce SHA."""
    result = run(["git", "show", f"{sha}:VERSION"],
                 cwd=repo, log_path=log_path, env=_git_env(), capture=True)
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def socle_commit_for_version(run, socle_repo: Path, version: str, *,
                             log_path: Path, max_walk: int = 600,
                             ref: str = "main") -> str | None:
    """Commit du socle dont le fichier ``VERSION`` vaut exactement ``version``
    (comparaison exacte après strip — jamais un préfixe) : l'historique de
    ``ref`` est parcouru du plus récent au plus ancien, au plus
    ``max_walk`` commits ; ``None`` si la version n'est pas dans la fenêtre
    (pin introuvable). Le work space d'une app se checkout ainsi à la
    version de son pin ``APP_SOCLE_VERSION`` (livraison 2).

    ``ref`` vaut ``main`` par défaut ; sur une installation cliente le
    sous-module du parc est en HEAD détaché, sans branche locale — le moteur
    y passe le ref qu'il vient de fetcher (``refs/remotes/engine/main``).
    Un ref absent lève ``SourceError`` (jamais un ``None`` silencieux)."""
    wanted = version.strip()
    if not wanted:
        return None
    listing = git_out(run, "rev-list", "--max-count", str(max_walk), ref,
                      cwd=socle_repo, log_path=log_path)
    for sha in listing.split():
        if target_version(run, socle_repo, sha, log_path=log_path) == wanted:
            return sha
    return None


def _submodule_name(section: str) -> str | None:
    """``[submodule "HUB_base"]`` → ``HUB_base`` ; ``None`` hors submodule."""
    if not section.startswith("submodule"):
        return None
    rest = section[len("submodule"):].strip()
    if rest.startswith('"') and rest.endswith('"') and len(rest) >= 2:
        return rest[1:-1]
    return rest or None


def gitmodules_at(run, live_repo: Path, sha: str,
                  *, log_path: Path) -> dict[str, dict]:
    """Contenu interprété du ``.gitmodules`` au SHA figé :
    ``{nom: {"path": …, "url": …}}`` ; ``{}`` sans fichier (les URLs des
    sous-modules viennent de la source configurée, spéc §10)."""
    result = run(["git", "show", f"{sha}:.gitmodules"],
                 cwd=live_repo, log_path=log_path, env=_git_env(), capture=True)
    if result.returncode != 0:
        return {}
    parser = configparser.ConfigParser()
    parser.read_string(result.stdout)
    modules: dict[str, dict] = {}
    for section in parser.sections():
        name = _submodule_name(section)
        if name is None:
            continue
        modules[name] = {
            "path": parser.get(section, "path", fallback=None),
            "url": parser.get(section, "url", fallback=None),
        }
    return modules


def gitlink_shas(run, live_repo: Path, sha: str,
                 *, log_path: Path) -> dict[str, str]:
    """``{chemin: sha}`` des entrées gitlink (mode 160000) de l'arbre figé
    — les SHA aux lesquels chaque sous-module doit être materialisé."""
    listing = git_out(run, "ls-tree", "-r", sha, cwd=live_repo,
                      log_path=log_path)
    links: dict[str, str] = {}
    for line in listing.splitlines():
        if "\t" not in line:
            continue
        meta, path = line.split("\t", 1)
        parts = meta.split()
        if len(parts) == 3 and parts[0] == _GITLINK_MODE:
            links[path] = parts[2]
    return links


def effective_submodule_url(run, live_repo: Path, name: str,
                            gitmodules_url: str, *, log_path: Path) -> str:
    """URL réellement utilisée pour un sous-module : la surcharge locale
    ``submodule.<nom>.url`` du clone si elle existe, sinon l'URL du
    ``.gitmodules`` de la source — normalisée en HTTPS."""
    result = run(["git", "config", "--get", f"submodule.{name}.url"],
                 cwd=live_repo, log_path=log_path, env=_git_env(), capture=True)
    if result.returncode == 0 and result.stdout.strip():
        return normalize_git_url(result.stdout.strip())
    return normalize_git_url(gitmodules_url)


def _remove_existing(destination: Path) -> None:
    """Retire une destination de worktree existante (fichier, lien ou
    dossier) avant re-matérialisation."""
    try:
        if destination.is_symlink() or destination.is_file():
            destination.unlink()
        elif destination.exists():
            shutil.rmtree(destination)
    except FileNotFoundError:
        pass


def _release_one(run, repo: Path, destination: Path, log_path: Path) -> None:
    """Retire un worktree : ``worktree remove --force`` (supprime aussi
    l'entrée d'administration) puis ``worktree prune`` — jamais une
    exception (best effort)."""
    for cmd in (
        ["git", "-C", str(repo), "worktree", "remove", "--force",
         str(destination)],
        ["git", "-C", str(repo), "worktree", "prune"],
    ):
        try:
            run(cmd, log_path=log_path, env=_git_env())
        except Exception:
            pass
    _remove_existing(destination)


def materialize(run, items: list[tuple[Path, str, Path]], *,
                log_path: Path) -> None:
    """Matérialise les SHA figés par worktrees détachés — un
    ``git -C <dépôt> worktree add --detach <destination> <sha>`` pour chaque
    ``(dépôt, sha, destination)`` ; une destination existante (dossier nu ou
    worktree déjà enregistré) est retirée d'abord. Le dossier vivant n'est
    jamais modifié."""
    for repo, sha, destination in items:
        destination = Path(destination)
        _release_one(run, repo, destination, log_path)
        result = run(["git", "-C", str(repo), "worktree", "add", "--detach",
                      str(destination), sha],
                     log_path=log_path, env=_git_env())
        if result.returncode != 0:
            raise SourceError(
                f"worktree add a échoué pour {destination} "
                f"(code {result.returncode})")


def release_worktrees(run, items, *, log_path: Path) -> None:
    """Libère les worktrees du job : ``worktree remove --force`` puis
    ``worktree prune`` — ne lève jamais (fin de job, best effort)."""
    for repo, _sha, destination in items:
        _release_one(run, repo, Path(destination), log_path)


def current_branch(run, repo: Path, *, log_path: Path) -> str | None:
    """Branche courante du dépôt ; ``None`` si HEAD détaché (état normal
    d'un déploiement, règle du 26/11) ou lecture impossible."""
    result = run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                 cwd=repo, log_path=log_path, env=_git_env(), capture=True)
    if result.returncode != 0:
        return None
    branch = result.stdout.strip()
    return None if branch in ("", "HEAD") else branch


def head_sha(run, repo: Path, *, log_path: Path) -> str:
    """SHA de HEAD du dépôt ; ``SourceError`` si illisible."""
    return git_out(run, "rev-parse", "HEAD", cwd=repo, log_path=log_path)


def code_fingerprint(pkg_dir: Path) -> str:
    """Empreinte sha256 des modules ``*.py`` du dossier, triés — passage de
    témoin démon → sous-processus (tâche 12) : une empreinte différente
    prouve que le code du moteur a changé sous les pieds du démon.

    Portée : les modules du dossier lui-même (``hubctl_cli/*.py``), pas la
    récursion — le venv vit dans ce dossier et ne fait pas partie du code.
    """
    digest = hashlib.sha256()
    root = Path(pkg_dir)
    for path in sorted(p for p in root.glob("*.py") if p.is_file()):
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


@dataclass(frozen=True)
class SourceConfig:
    """Source des mises à jour configurée sur l'hôte (spéc §10) : URL du
    dépôt méta et PAT éventuel — dépôt public : pas de PAT, usage anonyme."""

    url: str | None = None
    pat: str | None = None


SOURCE_URL_FILE = "update_source.json"
SOURCE_PAT_FILE = "update_source.pat"

# Une valeur ayant la forme d'une URL avec identifiants incorporés
# (``https://us3r:jeton@hôte/chemin``) : même forme que la garde du journal
# (`engine_journal._SECRET_SHAPES`), à ceci près qu'un jeton GitHub EST un
# PAT légitime ici — seule la forme « URL avec userinfo » est refusée.
_USERINFO_SHAPE_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^/\s?#@]+@")
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*)://")


def load_source_config(state_root: Path | None = None) -> SourceConfig:
    """Lit ``update_source.json`` (``{"url": …}``) et ``update_source.pat``
    (mode 0600) sous la racine d'état ; fichier absent ou illisible →
    champ ``None`` (dépôt public : usage anonyme, rien n'est envoyé)."""
    root = Path(state_root) if state_root is not None \
        else engine_journal.state_root()
    url = None
    try:
        data = json.loads(
            (root / SOURCE_URL_FILE).read_text(encoding="utf-8"))
        candidate = data.get("url")
        if isinstance(candidate, str) and candidate.strip():
            url = normalize_git_url(candidate)
    except (OSError, ValueError):
        url = None
    pat = None
    try:
        content = (root / SOURCE_PAT_FILE).read_text(encoding="utf-8")
        pat = content.strip() or None
    except OSError:
        pat = None
    return SourceConfig(url=url, pat=pat)


def _checked_url(url: str | None) -> str | None:
    """L'URL de la source validée et normalisée, ou ``None`` (inchangée).

    Acceptées : une URL HTTPS nue, et les syntaxes ``git@hôte:chemin`` /
    ``ssh://git@hôte/chemin`` (normalisées en HTTPS). Refusées (``ValueError``
    — dont le message ne recopie JAMAIS la valeur, elle peut porter un
    jeton) : un identifiant incorporé (``us3r:jeton@hôte``, quelque soit la
    syntaxe), tout ce qui n'est pas HTTPS (un PAT ne voyage jamais sur du
    HTTP), une URL sans hôte ou mal formée. Le PAT a son propre réglage."""
    if url is None:
        return None
    if not isinstance(url, str):
        raise ValueError("l'url de la source doit être une chaîne : une URL "
                         "HTTPS sans identifiants incorporés")
    stripped = url.strip()
    scheme = _SCHEME_RE.match(stripped)
    if scheme:
        # ``ssh://git@hôte/chemin`` : un nom d'utilisateur seul est normal
        # (l'URL normalisée en HTTPS le perd) ; ``us3r:jeton@hôte``, non.
        authority = stripped[scheme.end():].partition("/")[0]
        userinfo, at, _host = authority.partition("@")
        carries_credentials = bool(at) and ":" in userinfo
    else:
        user, at, _rest = stripped.partition("@")
        carries_credentials = bool(at) and ":" in user
    if carries_credentials:
        raise ValueError(
            "l'url de la source contient des identifiants incorporés : donnez "
            "l'URL seule (https://hôte/chemin.git), le PAT se règle à part")
    candidate = normalize_git_url(url)
    parsed = urlsplit(candidate)
    if (parsed.scheme != "https" or not parsed.netloc or "@" in parsed.netloc
            or any(character.isspace() for character in candidate)):
        raise ValueError(
            "l'url de la source doit être une URL HTTPS explicite "
            "(https://hôte/chemin.git) — jamais du HTTP : un PAT n'y voyage "
            "pas ; les syntaxes ssh et scp sont acceptées et normalisées")
    return candidate


def _checked_pat(pat: str | None) -> str | None:
    """``None`` : inchangé ; ``""`` : retiré ; sinon le jeton, dépouillé de
    ses extrémités. ``ValueError`` pour ce qui n'est pas un jeton nu : une
    valeur ayant la forme d'une URL avec identifiants (l'URL collée à la
    place du PAT), un jeton à espaces ou sauts de ligne, un autre type."""
    if pat is None:
        return None
    if not isinstance(pat, str):
        raise ValueError("le PAT de la source doit être une chaîne : le jeton seul")
    value = pat.strip()
    if _USERINFO_SHAPE_RE.search(value):
        raise ValueError(
            "le PAT a la forme d'une URL avec identifiants incorporés : donnez "
            "le jeton seul, l'URL se règle à part")
    if any(character.isspace() for character in value):
        raise ValueError("le PAT de la source doit être un jeton unique, sans "
                         "espace ni saut de ligne")
    return value


def _stage_secret(path: Path, secret: str) -> Path:
    """Écrit ``secret`` dans un fichier temporaire du même dossier, créé 0600
    quels que soient l'umask et le mode d'un éventuel ancien fichier : le PAT
    n'est lisible par d'autres nulle part, pas même un instant. Retourne ce
    temporaire, à poser d'un seul tenant par ``os.replace`` ; en cas d'échec
    il est déjà retiré."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(secret)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)   # mkstemp crée déjà en 0600 : explicite
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    return Path(temporary)


def save_source_config(state_root: Path | None, *, url: str | None,
                       pat: str | None) -> None:
    """Écrit le réglage de la source sous la racine d'état — l'écriture
    symétrique de :func:`load_source_config` (livraison 3, tâche 2 : le démon
    l'écrit pour le Hub, qui ne peut pas écrire sur l'hôte).

    - ``url=None`` : inchangée ; sinon validée (:func:`_checked_url`) et
      écrite dans ``update_source.json`` (``{"url": …}``, l'URL normalisée
      qui servira au fetch) ;
    - ``pat=None`` : inchangé ; ``pat=""`` : ``update_source.pat`` supprimé
      (dépôt public) ; sinon écrit en **0600, atomiquement** (fichier
      temporaire privé puis ``os.replace`` : jamais un PAT tronqué ni lisible
      par d'autres).

    Les deux valeurs sont contrôlées AVANT toute écriture, et le PAT est
    préparé avant que l'URL ne soit posée : un échec d'écriture ne laisse
    jamais un réglage à moitié changé — l'URL d'un dépôt avec le PAT d'un
    autre enverrait le jeton au mauvais hôte. ``ValueError`` sur une valeur
    refusée (le message ne recopie jamais la valeur), ``OSError`` si
    l'écriture échoue — alors rien n'a bougé.
    """
    root = Path(state_root) if state_root is not None \
        else engine_journal.state_root()
    new_url = _checked_url(url)
    new_pat = _checked_pat(pat)
    staged: Path | None = None
    try:
        if new_pat:
            staged = _stage_secret(root / SOURCE_PAT_FILE, new_pat)
        if new_url is not None:
            engine_journal.write_json_atomic(root / SOURCE_URL_FILE,
                                             {"url": new_url})
        if staged is not None:
            os.replace(staged, root / SOURCE_PAT_FILE)
    except BaseException:
        if staged is not None:
            with contextlib.suppress(OSError):
                staged.unlink()
        raise
    if new_pat == "":
        with contextlib.suppress(FileNotFoundError):
            (root / SOURCE_PAT_FILE).unlink()

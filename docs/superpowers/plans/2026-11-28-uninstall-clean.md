# hubctl uninstall (nettoyage dette système) — Plan d'implémentation

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `hubctl uninstall` retire proprement la dette système de l'installation (unités systemd, état `~/.config/hubctl/`, marker shell), par niveaux confirmés, sans jamais toucher volumes/DB/daemon.json.

**Architecture:** Module `uninstall.py` (inventaire → confirmation par niveau → exécution commandes injectables), subparser `uninstall`, garde-fous (conteneurs Hub actifs → refus sauf `--force` ; docker jamais modifié). `install.sh --uninstall` (méta) délègue.

**Tech Stack:** Python stdlib (fcntl inutile ici), pytest tmp dirs + commandes capturées.

**Spec:** design court approuvé en chat (approche A, 28/11/2026) — §cartographie recon `ses_dddc5d2a5ffeqKJKp2h40Ern8l`.

## Global Constraints

- **Jamais** : volumes/DB docker, `docker compose down -v`, `/etc/docker/daemon.json` (warning manuel seulement).
- Refus si conteneurs Hub actifs (`docker ps --filter name=hub- --filter status=running`) sauf `--force`.
- Unit dir surchargeable en tests : `HUBCTL_UNITS_DIR` (défaut `/etc/systemd/system`) ; état via `HUBCTL_STATE_DIR` existant ; home via paramètre (tests tmp).
- Les commandes sudo ne sont **jamais exécutées silencieusement** : injection d'un exécutant (`run_cmds: callable`) — tests capturent ; réel = `utils.run_shell` avec fallback rappel manuel (pattern `_ensure_unit`).
- Chaîne de détection du marker bashrc : `poulidor/parc.sh` (cf. `_install_shell_marker` actions.py:443).
- Unités ciblées : les 4 constantes `_ATELIER_UNIT/_UPDATE_UNIT/_REPAIR_UNIT/_REPAIR_TIMER` + glob `actions.runner.*.service` (runner CI opt-in).
- Suite : `pytest hubctl_cli/tests -q` (vrais tmp dirs, commandes capturées — pas de mock git/systemd sur les chemins critiques).

## Review Focus

1. **Refus si conteneurs Hub actifs** sans `--force` — jamais de désinstallation à chaud. *(T1)*
2. **Volumes/DB/daemon.json jamais touchés** — aucune commande de ces périmètres dans les actions générées. *(T1)*
3. **`--yes` court-circuite les confirmations mais PAS les garde-fous** (conteneurs actifs → refus même avec `--yes`). *(T2)*
4. **Retrait bashrc chirurgical** : seules les 2 lignes du marker (contenant `poulidor/parc.sh` + son commentaire) sont retirées — le reste du bashrc intact. *(T1)*
5. **Idempotence** : relancer uninstall sur un hôte déjà nettoyé → succès sans erreur, rapport « rien à faire ». *(T1)*

---

### Task 1: `uninstall.py` — inventaire + niveaux + exécution

**Files:**
- Create: `hubctl_cli/uninstall.py`
- Test: `hubctl_cli/tests/test_uninstall.py`

**Interfaces:**
- Produces:
  - `inventory(*, units_dir=None, state_dir=None, home=None, parc_root=None) -> dict` clés : `units` (list[str] présentes parmi les 4 + glob runner), `state_dir_exists: bool`, `state_files: int`, `bashrc_marker: bool`, `poulidor_dir: bool`, `hub_containers_running: bool`.
  - `run_uninstall(parc_root, *, levels: list[str], assume_yes=False, force=False, dry_run=False, units_dir=None, state_dir=None, home=None, run_cmds=None, confirm=None) -> dict` — `levels ⊆ {"units","state","shell"}` (défaut les 3) ; retour {level: {"applied": bool, "detail": str, "cmds": list}} + `{"refused": raison?}`.
- `run_cmds(cmds: list[list[str]]) -> bool` injectable (défaut : `utils.run_shell` + fallback rappel) ; `confirm(msg) -> bool` injectable (défaut prompt).

- [ ] **Step 1: Tests RED** (tmp dirs) : `test_inventory_empty_host` (rien → tout False/[]), `test_inventory_detects_units_state_marker` (fake units_dir avec 2 unités + state_dir avec fichiers + fake home bashrc avec marker), `test_refused_when_hub_containers_running` (run_cmds capte `docker ps` → True → refused sans --force, appliqué avec force), `test_units_level_generates_disable_and_rm` (4 commandes : disable --now + rm par unité + daemon-reload, capturées), `test_state_level_purges_config_dir` (tmp state dir effacé), `test_shell_level_removes_only_marker_lines` (bashrc factice 6 lignes dont 2 marker → 4 restent, marker dir supprimé), `test_yes_skips_confirm_but_not_guards` (docker actif + assume_yes → refus), `test_idempotent_second_run` (re-run → applied False, « rien à faire », pas d'erreur).

- [ ] **Step 2: Vérifier RED** — `pytest hubctl_cli/tests/test_uninstall.py -q` → FAIL.

- [ ] **Step 3: Implémenter** — ordre : inventaire → garde conteneurs (refus → return) → par niveau : inventaire ciblé → `confirm` (sauf assume_yes) → génération cmds → `run_cmds` → rapport. Units : `[sudo systemctl disable --now <u>]` + `[sudo rm <u>]` par unité + `[sudo systemctl daemon-reload]` (sudo dans cmds réels ; en tests run_cmds capture). State : `shutil.rmtree(state_dir)` si existe. Shell : filtrer les lignes contenant `poulidor/parc.sh` ET la ligne de commentaire précédente (celle commençant par `# POULIDOR — sourcing portable`), rm `~/.config/poulidor/parc.sh` (dir retiré si vide).

- [ ] **Step 4: GREEN** — `pytest hubctl_cli/tests/test_uninstall.py -q` → PASS.

- [ ] **Step 5: Commit** — `git commit -m "feat(uninstall): moteur inventaire + niveaux units/state/shell"`

### Task 2: CLI `hubctl uninstall`

**Files:**
- Modify: `hubctl_cli/__main__.py` (subparser + dispatch, cloner doctor L78-86/L530-538)
- Modify: `hubctl_cli/actions.py` (`action_uninstall` à côté d'`action_doctor`)
- Test: `hubctl_cli/tests/test_uninstall_cli.py`

**Interfaces:**
- Produces: subparser `uninstall` avec `--yes` (`dest="uninstall_yes"`), `--units`, `--state`, `--shell` (store_true ; aucune → les 3), `--force` ; `action_uninstall(console=None, *, assume_yes=False, force=False, levels=None, parc_root=None) -> int` (0 = fait/rien à faire, 1 = refus/échec).

- [ ] **Step 1: Tests RED** — `test_uninstall_dispatch_exists` (parse `hubctl uninstall --help`), `test_uninstall_dry_run_global_contract` (global avant subcommand, rien exécuté), `test_uninstall_exit_1_on_refusal`, `test_uninstall_exit_0_clean_host`.

- [ ] **Step 2: Vérifier RED** — FAIL.

- [ ] **Step 3: Implémenter** — subparser + dispatch + `action_uninstall` (affichage inventaire rich → `run_uninstall` → rapport).

- [ ] **Step 4: GREEN** — `pytest hubctl_cli/tests/test_uninstall_cli.py hubctl_cli/tests/test_uninstall.py -q` → PASS.

- [ ] **Step 5: Commit** — `git commit -m "feat(uninstall): commande hubctl uninstall"`

### Task 3: `install.sh --uninstall` (méta POULIDOR — commit séparé dans le méta)

**Files:**
- Modify: `install.sh` (méta, racine) + `scripts/lib/install-lib.sh` (`uninstall_host_services` miroir de `install_host_service`)

- [ ] **Step 1: Implémenter** — `--uninstall` : confirmation interactive explicite (« les données du Hub (volumes docker) NE sont PAS supprimées ; export/backup recommandé : `hubctl vault backup_all` ») → `make -C HUB_base down` (jamais -v) → `hubctl uninstall --units --state --shell --yes` → `sudo rm -f /etc/systemd/system/hubctl-*` + `systemctl daemon-reload` → message final listant ce qui reste volontairement (volumes docker, `parc-docker-maintenance.sh` pour le cache/images).
- [ ] **Step 2: Test shell minimal** — `bash -n install.sh` (syntaxe) + grep garde `down -v` absent du chemin uninstall.
- [ ] **Step 3: Commit méta** — `git commit -m "feat(install): --uninstall — retrait propre hubctl (units, état, marker)"` *(branch+release méta à l'intégration)*

### Task 4: Docs + suite verte

**Files:**
- Modify: `hubctl_src/README.md` (ligne `uninstall` dans la table des commandes + avertissement volumes)

- [ ] **Step 1: Suite complète** — `pytest hubctl_cli/tests -q` → PASS.
- [ ] **Step 2: Smoke** — `HUBCTL_STATE_DIR=$(mktemp -d) HUBCTL_UNITS_DIR=$(mktemp -d) HOME=$(mktemp -d) ./hubctl uninstall --yes` sur hôte factice (HOME isolé : le vrai bashrc de l'hôte ne doit jamais être touché par un smoke) → rapport « rien à faire », exit 0.
- [ ] **Step 3: Commit** — `git commit -m "docs(uninstall): commande + garde-fous"`

## Notes d'exécution

- T1+T2 : même worktree hubctl (G1 subagent, TDD). T3 : méta-repo (branch dédiée + release méta à l'intégration). T4 : inline.
- Merge hubctl sous lock + release (VERSION minor ? fix ? — `feat` → minor) ; release méta ensuite.

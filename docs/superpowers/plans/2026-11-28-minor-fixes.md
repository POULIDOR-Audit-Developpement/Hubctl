# Minors reviews (repair + uninstall) — Plan d'implémentation

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Régler les 11 minors code des reviews « auto-repair » et « uninstall » + documenter le 12e (synchrone → Plan 2), sans changer aucun comportement métier.

**Architecture:** Fixes localisés dans `repair_engine.py`, `park_checks.py`, `update_serve.py`, `uninstall.py`, `actions.py` + gabarit `hubctl-repair.service` ; chaque fix pinné par un test. Aucun changement de comportement métier (garde-fous identiques, plus de défense en profondeur).

**Tech Stack:** pytest (tmp dirs, vrais repos), patterns existants.

**Spec:** les reviews de branche (minors numérotés ci-dessous) + Global Constraints des plans précédents.

## Global Constraints

- Aucun changement de comportement métier : les garde-fous (jamais divergent/sale/atelier/dev-checkout, jamais reset, whitelist apply) restent identiques.
- Suite complète verte : `pytest hubctl_cli/tests -q`.
- Commits conventionnels par groupe cohérent ; pas de push.
- Les imports intra-paquet de « privés » (`_JOB_STALE_AFTER`, `_DETAIL_FETCH_KO`) sont acceptés (même paquet).

## Review Focus

1. R2 : une app sur **branche non-main ancêtre d'origin/main** → needs-approval (jamais fast-forward silencieux d'une branche épinglée).
2. R4b : deux `apply_finding_action` concurrents → pas de perte d'entrée `results` (re-vérification `applied_ids` APRÈS lock).
3. U3 : `state_dir` pathologique (`$HOME`, `/`, cwd) → refus propre sans rmtree.
4. U4 : unités `hubctl-*.bak-*` préexistantes → détectées et retirées par le niveau units.
5. U1 : la ligne vide au-dessus du marker bashrc est retirée avec le bloc.

---

### Task 1: Fixes repair_engine + park_checks

**Files:** Modify: `hubctl_cli/park_checks.py`, `hubctl_cli/repair_engine.py`, `hubctl_cli/update_serve.py` ; Test: `hubctl_cli/tests/test_repair_engine.py`, `hubctl_cli/tests/test_park_checks.py`

**Interfaces:**
- Produces: `park_checks._DETAIL_FETCH_KO: str` (constante du wording fetch, utilisée par `check_app_repo` et exportée) ; `repair_engine._current_branch` réutilisé pour le deferral ; rotation `history.jsonl` (taille > 1_000_000 octets → renommé `history.jsonl.1`).

- [ ] **Step 1: Tests RED**
  - R1 : `test_categorize_fetch_ko_uses_shared_constant` — monkeypatch/remplacer la constante change la catégorisation (le test construit un Finding app. avec `detail=_DETAIL_FETCH_KO + " (…)"` → needs_approval) ; et `check_app_repo` produit son detail depuis la constante (inspect/monkeypatch de la constante → le Finding.detail la contient).
  - R2 : `test_categorize_app_branch_not_main_is_needs_approval` — app sur branche `hotfix-ancien` (ancêtre d'origin/main), checkout propre → needs_approval (pas auto_safe) ; et `main` → auto_safe (existant, non régressé).
  - R3 : `test_cycle_stale_constant_imported` — `repair_engine._CYCLE_STALE_AFTER is update_serve._JOB_STALE_AFTER` (ou import explicite de la même source).
  - R5 : `test_history_rotates_when_large` — history.jsonl > 1_000_000 octets factice → après un cycle, fichier renommé `.1` et nouveau fichier démarre propre.
  - R4a : `test_daemon_merge_does_not_clobber_fresher_disk_state` — (si le code du worker est testable : simuler state disque plus frais que le job → le merge n'écrase pas) ; sinon docstring + assertion sur le helper de merge (le plus simple : extraire `_merge_job_state_into_disk(...)` testable).

- [ ] **Step 2: Vérifier RED** — `pytest hubctl_cli/tests/test_repair_engine.py hubctl_cli/tests/test_park_checks.py -q` → les nouveaux FAIL.

- [ ] **Step 3: Implémenter**
  - R1 : constante `_DETAIL_FETCH_KO = "fetch origin impossible"` dans park_checks, utilisée dans `check_app_repo` (L423-429) ; repair_engine (L122) importe la constante au lieu de `detail.startswith("fetch origin impossible")`.
  - R2 : dans la catégorisation des `app.*` fast-forward : si `_current_branch(app_path)` existe et != `"main"` → needs_approval (détail « branche courante non main — réalignement manuel »).
  - R3 : remplacer `_CYCLE_STALE_AFTER = 3900.0` par `from hubctl_cli.update_serve import _JOB_STALE_AFTER as _CYCLE_STALE_AFTER` (attention import tardif si cycle : même technique que `_repair_engine()`).
  - R5 : dans l'écriture du journal : avant append, si `history.jsonl` > 1_000_000 octets → `os.replace(history, history.with_suffix(".jsonl.1"))`.
  - R4a : extraire/tester le merge d'état du worker daemon (update_serve `_run_repair_job` : re-lire `read_repair_state` et ne fusionner que si `generated_at` disque ≤ celui vu au départ du job) — si la structure rend l'extraction lourde : test du garde existant + commentaire, et reporter la mise à jour en ruling au ledger.

- [ ] **Step 4: GREEN** — suites concernées PASS.

- [ ] **Step 5: Commit** — `git commit -m "fix(repair): minors review — constante wording, deferral branche non-main, stale importee, rotation history"`

### Task 2: Fixes uninstall + actions + gabarit

**Files:** Modify: `hubctl_cli/uninstall.py`, `hubctl_cli/actions.py`, `hubctl_cli/__main__.py`, `packaging/hubctl-repair.service` ; Test: `hubctl_cli/tests/test_uninstall.py`, `hubctl_cli/tests/test_packaging_repair.py`

**Interfaces:**
- Produces: `run_uninstall(..., inventory: dict | None = None)` (inventaire précalculé réutilisé, sonde unique) ; garde `rmtree` pathologique ; `_units_present` inclut glob `hubctl-*.bak-*`.

- [ ] **Step 1: Tests RED**
  - U1 : `test_shell_level_also_removes_leading_blank_line` — bashrc factice avec ligne vide au-dessus du bloc marker → bloc retiré y compris la ligne vide, reste intact.
  - U3 : `test_state_dir_pathological_refused` — `state_dir=Path.home()` (ou `/`, cwd) → `{"applied": False, "failed": True, "detail": "chemin refusé"}` sans rmtree (le dir existe encore).
  - U4 : `test_units_present_includes_bak_units` — fake units_dir contenant `hubctl-update.service` ET `hubctl-atelier.service.bak-20260101` → les deux dans l'inventaire/retirés.
  - U2 : `test_inventory_precomputed_single_probe` — `inventory` précalculé passé à `run_uninstall` → `run_cmds` ne contient qu'UNE sonde `docker ps` (et le garde l'utilise).
  - U5 : `test_dispatch_state_flag_maps_to_level` — inspect du dispatch : les 3 flags mappent leurs niveaux individuels (source contient `"units"→`, `"state"`, `"shell"` logique) ; aide `--units` ne duplique plus la règle globale (description courte).

- [ ] **Step 2: Vérifier RED** — FAIL sur les nouveaux.

- [ ] **Step 3: Implémenter**
  - U1 : `_strip_marker_lines` retire aussi une ligne vide immédiatement au-dessus du bloc marker.
  - U3 : garde en tête du niveau state : `resolved = sd.resolve()` ; refus (`failed=True`, « chemin refusé ») si `resolved == Path("/").resolve()` ou `resolved == Path.home().resolve()` ou `resolved == Path.cwd().resolve()`.
  - U4 : `_units_present` ajoute le glob `hubctl-*.bak-*`.
  - U2 : `run_uninstall(..., inventory: dict | None = None)` — si fourni, réutiliser `inventory["hub_containers_running"]` pour le garde (pas de nouvelle sonde) ; `action_uninstall` passe l'inventaire d'affichage.
  - U5 : déplacer la règle globale « sans drapeau : les 3 niveaux » dans la description du subparser `uninstall` (`__main__.py`), aider `--units` brièvement ; test inspect dispatch.
  - R7 (docstring seulement) : endpoint `/repair/apply` dans `update_serve.py` — docstring : « synchrone dans le thread HTTP : un remède lent bloque la réponse (clic humain) ; côté Hub (Plan 2), prévoir un timeout généreux ».
  - R6 : gabarit `hubctl-repair.service` : `After=network-online.target docker.service` + test contract (test_packaging_repair : assert `After=network-online.target docker.service`).

- [ ] **Step 4: GREEN** — `pytest hubctl_cli/tests -q` → PASS (1057+ nouveaux).

- [ ] **Step 5: Commit** — `git commit -m "fix(uninstall+repair): minors review — garde rmtree, .bak scan, sonde unique, bashrc vide, After docker"`

### Task 3: Docs + suite verte

**Files:** Modify: `README.md` (aucun si rien à documenter — skip), suite complète + smoke idempotence uninstall (`HUBCTL_STATE_DIR=… HUBCTL_UNITS_DIR=… HOME=… ./hubctl uninstall --yes` → « rien à faire »).

- [ ] **Step 1: Suite complète** → PASS.
- [ ] **Step 2: Smoke** → idempotent.
- [ ] **Step 3: Commit** — si du code a changé hors commits précédents ; sinon les commits T1/T2 suffisent.

## Notes d'exécution

- T1 et T2 : mêmes suites, fichiers disjoints (repair/park_checks/update_serve vs uninstall/actions/gabarit) → exécution séquentielle sur le même worktree (un seul index git).
- R4a et U2 : si le test révèle un couplage trop lourd, ruling au ledger (fix reporté phase 2) — ne pas forcer une refonte.
- Intégration : release hubctl 0.26.1 (patch) + pointeur méta + re-rendu unités au prochain update (gabarit modifié).

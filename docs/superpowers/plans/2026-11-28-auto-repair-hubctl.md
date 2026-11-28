# Auto-réparation hubctl (Phase 1) — Plan d'implémentation

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `hubctl repair` répare seul les remèdes sûrs du parc (catégorisation doctor → auto-safe / needs-approval / manual), écrit un état disque consultable, expose `/repair/*` sur l'agent update, et tourne chaque nuit via timer systemd.

**Architecture:** Un module `repair_engine.py` (catégorisation + exécution structurée + état/lock), un subparser `repair` one-shot, trois endpoints greffés sur `update_serve.py` (port 8778/token existants), couple systemd `.service` (oneshot) + `.timer` (04:30) rendus par le mécanisme packaging existant. L'exécution passe par des **actions structurées** (kind + paramètres), jamais des chaînes de commande externes.

**Tech Stack:** Python stdlib (http.server, fcntl, ThreadPoolExecutor), pytest (vrais repos git jetables), systemd oneshot+timer.

**Spec:** `docs/superpowers/specs/2026-11-28-auto-repair-design.md` (même worktree)

**Phase 2 (IA Ollama/Granite) : HORS périmètre de ce plan** — plan séparé rédigé après mise en exploitation de la Phase 1.

## Global Constraints

- `Finding` (`park_checks.py:53-75`) : ne pas casser — champs optionnels seulement.
- L'agent **n'exécute jamais une commande reçue du réseau** : `/repair/apply` référence un finding par id de sa propre liste (`state.json`), whitelist d'actions structurées.
- Jamais auto-safe : divergence (pas ancêtre d'origin/main), checkout sale (modifs suivies), untracked en collision, atelier actif sur l'app (`.workshop.env`), update job en cours, **méta/HUB_base sur HEAD attaché (dev)**, reset --hard (nulle part dans repair).
- État : `~/.config/hubctl/repair/state.json` (écriture atomique, pattern `_write_state` update_serve.py:326-336) + `~/.config/hubctl/repair/history.jsonl` (append). Respecter `HUBCTL_STATE_DIR` (motif park_checks.py:603).
- Lock : `fcntl.flock` non bloquant sur `~/.config/hubctl/repair/lock` — occupé → sortie propre (échec « occupé », pas de retry).
- Conventions du repo : pytest direct `pytest hubctl_cli/tests -q` ; vrais dépôts git jetables `tmp_path` (pattern `_init_repo` test_park_checks.py:26-33) ; serveur HTTP réel sur port 0 + urllib (pattern `_running_server`/`_request` test_update_serve.py).
- Commits conventionnels atomiques ; release `release-on-main` au merge (hors plan).

## Review Focus

1. App avec **atelier actif** pendant le cycle → son pull est **reporté en needs-approval**, jamais appliqué à 04:30. *(T2)*
2. Méta/HUB_base en **checkout de dev** (HEAD attaché) → `meta.branch`/`meta.gitlink_clean`/`hub_base.pointer` **jamais auto-safe**. *(T1)*
3. `/repair/apply` avec id inconnu, id déjà appliqué, ou payload contenant une commande → **refus**. *(T4)*
4. Update job en cours (`update_state.json` running, garde obsolescence) → cycle **différé**, jamais parallèle. *(T2/T4)*
5. Untracked en collision pendant un pull auto-safe → échec propre, le finding **bascule en needs-approval**, état cohérent. *(T2)*

---

### Task 1: `repair_engine.py` — catégorisation des findings

**Files:**
- Create: `hubctl_cli/repair_engine.py`
- Test: `hubctl_cli/tests/test_repair_engine.py`

**Interfaces:**
- Produces: `categorize(findings: list[Finding], parc_root: Path) -> RepairPlan` où
  `RepairPlan = {"auto_safe": list[Action], "needs_approval": list[dict], "manual": list[dict], "ok": int}` et
  `Action = {"id": str, "kind": Literal["pull_ff_only","delete_merged_branches","submodule_align","checkout_main_meta"], "app"?: str}` — id stable = `f"{check}:{detail[:64]}"`.
- Consomme: `Finding` (park_checks), `list_merged_local_branches`, `_dirty_tracked`, `_detached_head`, `check_app_repo` (re-test pour dériver retard/divergence).

- [ ] **Step 1: Test RED — table de catégorisation**

Dans `test_repair_engine.py` (helpers `_git`/`_init_repo`/`_commit` copiés du pattern test_park_checks.py:21-36) :

```python
def test_categorize_app_behind_clean_fast_forward_is_auto_safe(): ...
    # app en retard (ancestor d'origin/main), checkout propre → auto_safe kind="pull_ff_only"
def test_categorize_app_divergent_is_needs_approval(): ...
    # local avec commit non poussé (pas ancêtre) → needs_approval
def test_categorize_app_dirty_tracked_is_needs_approval(): ...
def test_categorize_app_with_workshop_env_is_needs_approval(): ...
    # APPS/X/.workshop.env présent → needs_approval (atelier actif)
def test_categorize_meta_branch_attached_head_is_needs_approval(): ...
    # méta en checkout dev (HEAD attaché) → needs_approval
def test_categorize_meta_branch_detached_head_is_auto_safe(): ...
    # déploiement (HEAD détaché) → auto_safe kind="checkout_main_meta"
def test_categorize_hub_base_pointer_detached_only_auto_safe(): ...
def test_categorize_hub_base_branches_always_auto_safe(): ...
    # suppression branches mergées : sûre en dev comme en déploiement
def test_categorize_aligned_origin_dev_is_needs_approval(): ...
    # hub_base.aligned_origin en dev (reset --hard interdit en nocturne)
def test_categorize_env_applied_and_toolchain(): ...
    # env_applied (info) → needs_approval ; toolchain.compose → manual
```

- [ ] **Step 2: Vérifier le RED** — `pytest hubctl_cli/tests/test_repair_engine.py -q` → FAIL (module absent).

- [ ] **Step 3: Implémenter `categorize` dans `repair_engine.py`**

Règles (dans cet ordre, premier match) : app sans `.git` → manual ; `hub_base.fetch` → needs_approval ; `app.*` sale (tracked) → needs_approval ; `app.*` + `.workshop.env` → needs_approval ; `app.*` retard+ancêtre+propre → auto_safe `pull_ff_only` ; `app.*` divergent → needs_approval ; `hub_base.branches` → auto_safe `delete_merged_branches` ; `meta.branch`/`meta.gitlink_clean`/`hub_base.pointer`/`hub_base.present` → auto_safe (`checkout_main_meta`/`submodule_align`) **si `_detached_head` is True**, sinon needs_approval ; `hub_base.aligned_origin` → needs_approval si dev (le déploiement est déjà `_info`, jamais un problème) ; `hub_base.env_applied` (info=True) → needs_approval ; `toolchain.compose` → manual. findings `ok=True` non-info → comptés dans `ok`.

- [ ] **Step 4: GREEN** — `pytest hubctl_cli/tests/test_repair_engine.py -q` → PASS.

- [ ] **Step 5: Commit** — `git add hubctl_cli/repair_engine.py hubctl_cli/tests/test_repair_engine.py && git commit -m "feat(repair): categorisation doctor auto-safe/needs-approval/manual"`

### Task 2: `repair_engine.py` — exécution, lock, état, journal

**Files:**
- Modify: `hubctl_cli/repair_engine.py`
- Test: `hubctl_cli/tests/test_repair_engine.py`

**Interfaces:**
- Produces:
  - `run_repair(parc_root: Path, *, assume_yes: bool = True, state_dir: Path | None = None) -> dict` (résumé : compteurs + findings restants) ;
  - `apply_auto_safe(plan, parc_root, *, state_dir) -> list[dict]` (résultats par action : `applied`/`deferred`/`failed` + raison) ;
  - `read_repair_state(state_dir) -> dict` (jamais d'exception ; garde stale comme `read_job_state` update_serve.py:351-391) ;
  - `apply_finding_action(finding_id: str, parc_root, *, state_dir) -> dict` (whitelist : ne connaît que les actions structurées de `state.json` ; id inconnu/déjà appliqué → `{"applied": False, "reason": ...}`).
- État : `state.json` {`generated_at`, `cycle_state`: running/success/failed, `plan`, `results`, `pending` (needs_approval avec remedy textuel), `applied_ids`}; journal `history.jsonl` (une ligne par action + résumé de cycle).

- [ ] **Step 1: Tests RED** — `test_lock_refuses_second_run` (flock non bloquant : occupé → dict `{"state":"busy"}`), `test_update_job_running_defers_cycle` (`update_state.json` `state=running` frais → tout auto_safe différé, raison « update en cours »), `test_pull_ff_only_executes_and_records` (vrai repo derrière origin, `_init_repo` + `receive.denyCurrentBranch=updateInstead`), `test_pull_untracked_collision_falls_back_to_needs_approval` (untracked même chemin que fichier ajouté côté origin), `test_workshop_env_blocks_pull`, `test_state_and_history_written_atomically`, `test_apply_finding_action_whitelist` (id inconnu / id déjà appliqué / ok), `test_detached_head_submodule_align_runs_attached_defers`.

- [ ] **Step 2: Vérifier le RED** — `pytest hubctl_cli/tests/test_repair_engine.py -q` → FAIL.

- [ ] **Step 3: Implémenter** — ordre dans `run_repair` : acquérir lock → écrire cycle running → détection update en cours (lecture `~/.config/hubctl/update_state.json`, pattern stale de `read_job_state`) → si running : tout différer → sinon `categorize` puis `apply_auto_safe` (préconditions re-vérifiées par action : propre, ancêtre, pas de `.workshop.env`) → écrire `state.json` (atomique) + `history.jsonl` → libérer lock (try/finally).

- [ ] **Step 4: GREEN** — `pytest hubctl_cli/tests/test_repair_engine.py -q` → PASS.

- [ ] **Step 5: Commit** — `git commit -m "feat(repair): execution auto-safe, lock, etat disque et journal"`

### Task 3: CLI `hubctl repair` (one-shot)

**Files:**
- Modify: `hubctl_cli/__main__.py:78-86` (cloner le bloc doctor) et dispatch (~L530-538)
- Modify: `hubctl_cli/actions.py` (ajouter `action_repair` à côté d'`action_doctor` L3567-3622)
- Test: `hubctl_cli/tests/test_repair_cli.py`

**Interfaces:**
- Produces: `action_repair(console=None, *, assume_yes: bool = False, parc_root=None, apps=None) -> int` (0 = sain ou réparé sans pending ; 1 = pending/échec) ; subparser `repair` avec `--yes` (`dest="repair_yes"`) ; `--dry-run` global réutilisé.

- [ ] **Step 1: Test RED** — `test_repair_dry_run_global_contract` (pattern `test_dry_run_global_option_contract` test_update_serve.py:651 : `hubctl --dry-run repair` n'applique rien, state non modifié), `test_repair_exit_0_when_healthy` (parc factice sain → 0), `test_repair_exit_1_with_pending` (app divergente → 1, pending dans state), `test_repair_json_summary_in_state`.

- [ ] **Step 2: Vérifier le RED** — `pytest hubctl_cli/tests/test_repair_cli.py -q` → FAIL.

- [ ] **Step 3: Implémenter** — subparser cloné de doctor (L78-86) ; `action_repair` : apps par défaut depuis `hub_state.APPS_DIR` (motif action_doctor L3580-3584) → `run_repair` → affichage rich `✓/⚠/ℹ` (auto-safe appliqués, pending avec remedy, manual) ; respect `--dry-run` (tout différer avec raison « dry-run ») ; dispatch dans `__main__`.

- [ ] **Step 4: GREEN** — `pytest hubctl_cli/tests/test_repair_cli.py hubctl_cli/tests/test_repair_engine.py -q` → PASS.

- [ ] **Step 5: Commit** — `git commit -m "feat(repair): commande hubctl repair one-shot"`

### Task 4: Endpoints `/repair/*` greffés sur `update_serve.py`

**Files:**
- Modify: `hubctl_cli/update_serve.py` (routes `do_GET`/`do_POST` L583-633 ; état repair via `repair_engine.read_repair_state`)
- Test: `hubctl_cli/tests/test_update_serve.py` (extension)

**Interfaces:**
- Produces (auth X-Atelier-Token, `/health` sans auth inchangé) :
  - `GET /repair/status` → `read_repair_state(...)` (404 JSON `{"state":"idle"}` si jamais de cycle) ;
  - `POST /repair/run` → 409 si `_JOB_RUNNING` **ou** cycle repair en cours (state running frais) **ou** update job running (lecture `update_state.json`) ; sinon job async sur `_EXECUTOR` exécutant `repair_engine.run_repair` (état `repair_state.json` `running`→`success/failed`) → 202 ;
  - `POST /repair/apply` body `{"finding_id": ...}` → délègue à `repair_engine.apply_finding_action` (whitelist) → 200 `{"applied": bool, ...}`.

- [ ] **Step 1: Tests RED** (extension `_running_server`/`_request`, parc factice `_make_parc`) — `test_repair_status_no_auth_401`, `test_repair_status_idle_404_when_never_run`, `test_repair_status_reads_state_file`, `test_repair_run_202_then_success`, `test_repair_run_409_while_update_job_running`, `test_repair_apply_unknown_id_refused`, `test_repair_apply_executes_whitelisted_action`.

- [ ] **Step 2: Vérifier le RED** — `pytest hubctl_cli/tests/test_update_serve.py -q` → FAIL sur les nouveaux.

- [ ] **Step 3: Implémenter** — if/elif dans `do_GET`/`do_POST` (même style que les routes existantes) ; `repair/run` utilise un `ThreadPoolExecutor` séparé ou le même `_EXECUTOR` avec garde `_JOB_RUNNING` (le lock fichier du Task 2 reste l'arbitre inter-processus) ; `repair/apply` relit `state.json` (fonctionne même sans cycle daemon — état écrit par le one-shot).

- [ ] **Step 4: GREEN** — `pytest hubctl_cli/tests/test_update_serve.py hubctl_cli/tests/test_repair_cli.py hubctl_cli/tests/test_repair_engine.py -q` → PASS.

- [ ] **Step 5: Commit** — `git commit -m "feat(repair): endpoints /repair/status|run|apply sur l'agent update"`

### Task 5: Packaging systemd — `hubctl-repair.service` + `hubctl-repair.timer`

**Files:**
- Create: `packaging/hubctl-repair.service`, `packaging/hubctl-repair.timer`
- Modify: `hubctl_cli/actions.py` (ajouter `_ensure_repair_service`/`_ensure_repair_timer` à côté de `_ensure_update_service` L696-714 ; appel re-rendu dans `_update_hub_via_meta` ~L3388-3395)

**Interfaces:**
- Produces: unités rendues dans `packaging/.rendered/` (mécanisme `_render_unit` L479-504 : `@REAL_USER@`, `@PARC_ROOT@`) ; cibles `/etc/systemd/system/hubctl-repair.{service,timer}`.

- [ ] **Step 1: Gabarits** — `.service` : `Type=oneshot`, `ExecStart=@PARC_ROOT@/hubctl repair --yes`, même sandbox que update (`ProtectSystem=strict`, `ReadWritePaths=@PARC_ROOT@ /home/@REAL_USER@/.config/hubctl /home/@REAL_USER@/.docker`), `User=@REAL_USER@`, `WorkingDirectory=@PARC_ROOT@` ; `.timer` : `OnCalendar=*-*-* 04:30:00`, `Persistent=true`, `WantedBy=timers.target`. Aucun assouplissement GPU (l'IA phase 2 est un client HTTP — spec §Phase 2).

- [ ] **Step 2: `_ensure_repair_*`** — cloner `_ensure_update_service` (gabarit+rendu+`_render_unit`) ; brancher l'appel dans le re-rendu du update ; les commandes `systemctl enable --now hubctl-repair.timer` restent affichées à l'humain (même convention que les warning « commandes à lancer à la main »).

- [ ] **Step 3: Test** — contract gabarits : chaque variable `@…@` des gabarits est substituée par `_render_unit` (pattern de test existant s'il y en a un pour update ; sinon `test_packaging_repair_units.py` minimal : lire les gabarits, vérifier clés requises + `Type=oneshot` + `OnCalendar`).

- [ ] **Step 4: GREEN** — `pytest hubctl_cli/tests -q` → PASS (suite complète).

- [ ] **Step 5: Commit** — `git commit -m "feat(repair): units systemd repair.service/timer (04:30) + re-rendu update"`

### Task 6: Suite verte complète + notes d'exploitation

**Files:**
- Modify: `README.md` (section debug/doctor : une ligne `hubctl repair` + timer), `docs/debug-agent.md` si référencé

- [ ] **Step 1: Hygiène** — `git status` propre.
- [ ] **Step 2: Suite complète** — `pytest hubctl_cli/tests -q` → tout PASS.
- [ ] **Step 3: Smoke réel** — `HUBCTL_STATE_DIR=$(mktemp -d) python3 -m hubctl_cli repair --yes` sur une copie du parc factice (ou `--dry-run` sur le vrai parc : rien appliqué, state écrit) — vérifier `repair/state.json` + `history.jsonl` lisibles.
- [ ] **Step 4: Commit** — `git commit -m "docs(repair): exploitation repair + timer"`

## Notes d'exécution

- Tasks 1→2 (même fichier) séquentielles ; 3 et 4 indépendantes entre elles mais dépendent de 1-2 ; 5 dépend de 3 (le binaire `repair --yes` doit exister). Groupe logique naturel : **T1+T2+T3** (moteur+CLI), puis **T4**, puis **T5+T6**.
- Après merge hubctl : rédiger le **Plan 2 — HUB_base** (poller asyncio + probe `/repair/status`, proxy admin `POST /repair/apply`, notifications admins, carte Santé) sur les interfaces réellement livrées.
- Merge sous lock + `release-on-main` (bump + CHANGELOG) ; release méta POULIDOR obligatoire (sous-module) — cf. agent-isolation-git étape 4.

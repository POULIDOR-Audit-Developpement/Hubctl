# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

from unittest import mock

import pytest

from hubctl_cli.__main__ import build_parser
from hubctl_cli import __main__ as m


@pytest.fixture(autouse=True)
def _stop_poll_worker():
    """Hubctl#2 : les tests qui passent par main_loop/menu laissent un poll
    worker daemon — arrêt en teardown pour ne pas polluer la suite
    (subprocess.run globaux des tests suivants)."""
    yield
    from hubctl_cli import menu
    menu.stop_poll_worker()


@pytest.fixture(autouse=True)
def _no_real_engine(monkeypatch):
    """Aucun test de ce fichier ne parle à un démon réel ni à Docker : la
    découverte du démon et l'exécuteur du moteur lèvent (le parc de
    développement peut avoir un démon vivant — jamais touché)."""
    from hubctl_cli import engine_client, engine_proc

    def fail(*_a, **_k):
        raise AssertionError("rien de réel dans les tests — substituez un espion")

    monkeypatch.setattr(engine_client, "connect", fail)
    monkeypatch.setattr(engine_proc, "run", fail)
    monkeypatch.setattr(engine_proc, "probe_json", fail)


def test_no_real_engine_guard_is_active(monkeypatch, tmp_path):
    """La garde autouse de ce fichier est en place : sans substitution, un
    appel réel à la découverte du démon ou à l'exécuteur du moteur lève —
    jamais le démon vivant du parc de développement (jeton lisible sur
    disque), jamais Docker.

    Le test reste inoffensif si la garde manquait : la découverte s'arrête
    avant toute sonde (``resolve_base_url`` ne renvoie aucun candidat) et la
    commande est ``true``."""
    from hubctl_cli import engine_client, engine_proc

    monkeypatch.setattr(engine_client, "resolve_base_url", lambda **_kw: None)
    with pytest.raises(AssertionError, match="rien de réel"):
        engine_client.connect()
    with pytest.raises(AssertionError, match="rien de réel"):
        engine_proc.run(["true"], log_path=tmp_path / "run.log")


def test_parser_flags():
    p = build_parser()
    args = p.parse_args(["--no-anim", "--dry-run"])
    assert args.no_anim is True
    assert args.global_dry_run is True


def test_parser_defaults():
    p = build_parser()
    args = p.parse_args([])
    assert args.no_anim is False
    assert args.global_dry_run is False


class TestAtelierFlags:
    def test_maj(self):
        a = build_parser().parse_args(["atelier", "X", "--maj"])
        assert a.atelier_maj is True and a.atelier_prod is False and a.ref is None

    def test_maj_ref(self):
        a = build_parser().parse_args(["atelier", "X", "--maj", "--ref", "feat/x"])
        assert a.atelier_maj is True and a.ref == "feat/x"

    def test_prod(self):
        a = build_parser().parse_args(["atelier", "X", "--prod"])
        assert a.atelier_prod is True and a.atelier_maj is False

    def test_maj_prod_exclusifs(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["atelier", "X", "--maj", "--prod"])

    def test_prod_global_pas_ecrase(self):
        a = build_parser().parse_args(["--prod", "atelier", "X"])
        assert a.prod is True and a.atelier_prod is False

    def test_close_all(self):
        a = build_parser().parse_args(["atelier", "--close-all"])
        assert a.atelier_close_all is True and a.app is None
        assert a.atelier_yes is False and a.atelier_maj is False and a.atelier_prod is False

    def test_close_all_oui(self):
        a = build_parser().parse_args(["atelier", "--close-all", "--yes"])
        assert a.atelier_close_all is True and a.atelier_yes is True

    def test_close_all_exclusif_avec_maj(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["atelier", "--close-all", "--maj"])

    def test_close_all_exclusif_avec_prod(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["atelier", "--close-all", "--prod"])

    def test_app_optionnel(self):
        a = build_parser().parse_args(["atelier"])
        assert a.app is None and a.atelier_close_all is False


def test_non_interactive_exits_cleanly_without_menu(monkeypatch):
    monkeypatch.setattr(m.hub_state, "check_docker", lambda: False)
    monkeypatch.setattr(m.hub_state, "get_hub_services", lambda: [])
    with mock.patch.object(m, "_interactive", return_value=False), \
         mock.patch.object(m.animation, "preload_with_bar"), \
         mock.patch.object(m.menu, "main_loop") as ml:
        rc = m.main([])
    assert rc == 0
    ml.assert_not_called()


def test_keyboard_interrupt_during_intro_goes_to_menu():
    fake_canvas = mock.Mock()
    fake_canvas.is_too_small = False
    fake_canvas.inner_cols = 100
    fake_canvas.inner_rows = 30
    with mock.patch.object(m, "_interactive", return_value=True), \
         mock.patch.object(m, "Canvas", return_value=fake_canvas), \
         mock.patch.object(m.animation, "preload_with_bar", side_effect=KeyboardInterrupt), \
         mock.patch.object(m, "Vault"), \
         mock.patch.object(m, "VaultManager"), \
         mock.patch.object(m, "_resolve_mode", return_value="prod"), \
         mock.patch.object(m.menu, "_require_vault"), \
         mock.patch.object(m.menu, "main_loop") as ml:
        rc = m.main([])
    assert rc == 0
    ml.assert_called_once()


def test_layout_installed_before_choose_mode():
    fake_canvas = mock.Mock()
    fake_canvas.is_too_small = False
    order = []
    with mock.patch.object(m, "_interactive", return_value=True), \
         mock.patch.object(m, "Canvas", return_value=fake_canvas), \
         mock.patch.object(m.animation, "preload_with_bar", return_value={}), \
         mock.patch.object(m, "Vault"), \
         mock.patch.object(m, "VaultManager"), \
         mock.patch.object(m.menu, "install_layout",
                           side_effect=lambda *a, **k: order.append("layout")), \
          mock.patch.object(m, "_resolve_mode",
                            side_effect=lambda *a, **k: order.append("mode") or "prod"), \
          mock.patch.object(m.menu, "_require_vault"), \
          mock.patch.object(m.menu, "main_loop"):
        rc = m.main(["--no-anim"])
    assert rc == 0
    assert order.index("layout") < order.index("mode")


# ── _require_vault : déverrouillage / création du coffre ──


def test_require_vault_autounlock_with_stored_key(monkeypatch):
    """Clé locale valide → déverrouillage silencieux, aucune saisie."""
    from hubctl_cli import menu
    canvas = mock.Mock()
    vault = mock.Mock()
    vault.path.exists.return_value = True
    vault.unlock_stored.return_value = True
    vault_mgr = mock.Mock(vault=vault)
    vault_mgr.backup_all.return_value = {"env": 1, "files": 1}
    prompted = []
    monkeypatch.setattr(menu.widgets, "password",
                        lambda *a, **k: prompted.append(1) or "pw")
    monkeypatch.setattr(menu, "pause", lambda *a, **kw: None)
    monkeypatch.setattr(menu, "_offer_pra_setup", lambda c: None)
    menu._require_vault(canvas, vault_mgr)
    assert prompted == []  # aucune saisie
    vault_mgr.backup_all.assert_called_once()


def test_require_vault_existing_prompts_and_backs_up(monkeypatch):
    """Pas de clé → saisie manuelle, puis migration (écriture de la clé)."""
    from hubctl_cli import menu
    canvas = mock.Mock()
    vault = mock.Mock()
    vault.path.exists.return_value = True
    vault.unlock_stored.return_value = False
    vault.unlock.return_value = True
    vault_mgr = mock.Mock(vault=vault)
    vault_mgr.backup_all.return_value = {"env": 1, "files": 1}
    monkeypatch.setattr(menu.widgets, "password", lambda *a, **k: "pw")
    monkeypatch.setattr(menu, "pause", lambda c: None)
    monkeypatch.setattr(menu, "_offer_pra_setup", lambda c: None)
    menu._require_vault(canvas, vault_mgr)
    vault.unlock.assert_called_once_with("pw")
    vault.store_passphrase.assert_called_once_with("pw")  # migration
    vault_mgr.backup_all.assert_called_once()


def test_require_vault_create_autogenerates_without_prompt(monkeypatch):
    """Création : passphrase générée + stockée, zéro interaction."""
    from hubctl_cli import menu
    canvas = mock.Mock()
    vault = mock.Mock()
    vault.path.exists.return_value = False
    vault_mgr = mock.Mock(vault=vault)
    vault_mgr.backup_all.return_value = {"env": 0, "files": 0}
    prompted = []
    monkeypatch.setattr(menu.widgets, "password",
                        lambda *a, **k: prompted.append(1) or "x")
    monkeypatch.setattr(menu, "pause", lambda c: None)
    monkeypatch.setattr(menu, "_offer_pra_setup", lambda c: None)
    menu._require_vault(canvas, vault_mgr)
    assert prompted == []
    pw = vault.unlock.call_args[0][0]
    assert len(pw) >= 32  # token_urlsafe(32) ≈ 43 caractères
    vault.store_passphrase.assert_called_once_with(pw)
    vault_mgr.backup_all.assert_called_once()


# ── _unlock_vault_cli (hubctl vault …) ──


def test_unlock_vault_cli_already_unlocked(monkeypatch):
    vault = mock.Mock()
    vault.is_locked = False
    assert m._unlock_vault_cli(vault, mock.Mock()) is True


def test_unlock_vault_cli_stored_key_skips_prompt(monkeypatch):
    vault = mock.Mock()
    vault.is_locked = True
    vault.unlock_stored.return_value = True
    prompted = []
    monkeypatch.setattr("getpass.getpass", lambda *a, **k: prompted.append(1) or "x")
    assert m._unlock_vault_cli(vault, mock.Mock()) is True
    assert prompted == []


def test_unlock_vault_cli_manual_then_migration(monkeypatch):
    vault = mock.Mock()
    vault.is_locked = True
    vault.unlock_stored.return_value = False
    vault.unlock.side_effect = [False, True]
    monkeypatch.setattr("getpass.getpass", lambda *a, **k: "manual")
    console = mock.Mock()
    assert m._unlock_vault_cli(vault, console) is True
    vault.store_passphrase.assert_called_once_with("manual")


def test_unlock_vault_cli_three_failures_returns_false(monkeypatch):
    vault = mock.Mock()
    vault.is_locked = True
    vault.unlock_stored.return_value = False
    vault.unlock.return_value = False
    monkeypatch.setattr("getpass.getpass", lambda *a, **k: "bad")
    console = mock.Mock()
    assert m._unlock_vault_cli(vault, console) is False


# ── Parser: new simplified subcommands ──

def test_parser_start():
    p = build_parser()
    args = p.parse_args(["start"])
    assert args.command == "start"


def test_parser_stop():
    p = build_parser()
    args = p.parse_args(["stop"])
    assert args.command == "stop"


def test_parser_update():
    p = build_parser()
    args = p.parse_args(["update"])
    assert args.command == "update"
    assert args.targets == []


def test_parser_update_targets():
    p = build_parser()
    assert p.parse_args(["update", "hub"]).targets == ["hub"]
    assert p.parse_args(["update", "hub", "app-exemple"]).targets == ["hub", "app-exemple"]
    assert p.parse_args(["update", "*"]).targets == ["*"]
    assert p.parse_args(["update", "all"]).targets == ["all"]


def test_parser_update_client_options():
    """Tâche 15 : `--yes` (approbation non interactive), `--set-source` /
    `--set-source-pat-stdin` / `--show-source` (source et PAT, spec §10)."""
    p = build_parser()
    a = p.parse_args(["update", "hub", "--yes"])
    assert a.update_yes is True and a.targets == ["hub"]
    b = p.parse_args(["update", "--set-source", "https://github.com/o/meta.git",
                      "--set-source-pat-stdin"])
    assert b.update_set_source == "https://github.com/o/meta.git"
    assert b.update_set_source_pat_stdin is True and b.update_show_source is False
    c = p.parse_args(["update", "--show-source"])
    assert c.update_show_source is True and c.update_set_source is None
    d = p.parse_args(["update", "hub"])
    assert d.update_yes is False and d.update_set_source is None


def test_parser_atelier():
    p = build_parser()
    args = p.parse_args(["atelier", "shop"])
    assert args.command == "atelier"
    assert args.app == "shop"


def test_parser_export_flags():
    p = build_parser()
    a = p.parse_args(["export"])
    assert a.command == "export"
    assert a.app is None
    assert a.no_encrypt is False
    b = p.parse_args(["export", "--app", "shop", "--no-encrypt", "--passphrase-stdin"])
    assert b.app == "shop"
    assert b.no_encrypt is True
    assert b.passphrase_stdin is True


def test_parser_restore():
    p = build_parser()
    a = p.parse_args(["restore", "archive.tar.gz"])
    assert a.command == "restore"
    assert a.archive == "archive.tar.gz"
    assert a.passphrase_stdin is False


def test_parser_vpn_rejects_unknown_subcmd(capsys):
    import pytest as _pytest
    p = build_parser()
    with _pytest.raises(SystemExit):
        p.parse_args(["vpn", "bogus"])


def test_parser_mode_flags():
    p = build_parser()
    assert p.parse_args(["--dev", "start"]).dev is True
    assert p.parse_args(["--prod", "start"]).prod is True
    args = p.parse_args(["start"])
    assert args.dev is False
    assert args.prod is False


def test_parser_dev_prod_mutually_exclusive():
    import pytest as _pytest
    p = build_parser()
    with _pytest.raises(SystemExit):
        p.parse_args(["--dev", "--prod", "start"])


def test_resolve_mode_precedence(monkeypatch):
    p = build_parser()
    monkeypatch.setattr(m.hub_state, "auto_detect_mode", lambda: "prod")
    monkeypatch.delenv("HUBCTL_MODE", raising=False)
    assert m._resolve_mode(p.parse_args(["--dev", "start"])) == "dev"
    assert m._resolve_mode(p.parse_args(["--prod", "start"])) == "prod"
    monkeypatch.setenv("HUBCTL_MODE", "dev")
    assert m._resolve_mode(p.parse_args(["start"])) == "dev"
    monkeypatch.delenv("HUBCTL_MODE", raising=False)
    monkeypatch.setattr(m.hub_state, "auto_detect_mode", lambda: "dev")
    assert m._resolve_mode(p.parse_args(["start"])) == "dev"


# ── Dispatch tests ──

def test_dispatch_start_calls_action_start_all(monkeypatch):
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_start_all") as fn:
        rc = m.main(["start"])
    assert rc == 0
    fn.assert_called_once()


def test_dispatch_stop_calls_action_stop_all(monkeypatch):
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_stop_all") as fn:
        rc = m.main(["stop"])
    assert rc == 0
    fn.assert_called_once()


def test_dispatch_update_sans_cible_n_appelle_pas_action(monkeypatch, capsys):
    """`hubctl update` sans cible : usage affiché, rien n'est exécuté, rc != 0."""
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_update") as fn:
        rc = m.main(["update"])
    assert rc == 1
    fn.assert_not_called()
    assert "cible" in capsys.readouterr().out


def test_dispatch_update_avec_cible_appelle_action_update(monkeypatch):
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_update", return_value=0) as fn:
        rc = m.main(["update", "hub", "app-exemple"])
    assert rc == 0
    fn.assert_called_once()
    assert fn.call_args.kwargs.get("targets") == ["hub", "app-exemple"]


def test_dispatch_update_propage_le_nombre_echecs(monkeypatch):
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_update", return_value=2) as fn:
        rc = m.main(["update", "app-exemple"])
    assert rc == 2
    fn.assert_called_once()


# ── Tâche 15 : `update hub` devient client du moteur ─────────────────────────


def test_cli_update_hub_dispatches_to_engine(monkeypatch):
    """`hubctl update hub` passe par `action_update_hub_via_engine` (une
    seule soumission) : ni le chemin d'une app, ni aucun ancien chemin
    in-process."""
    from hubctl_cli import actions

    seen: dict = {}

    def fake_engine(console, *, dry_run=False, yes=False, **kwargs):
        seen["yes"] = yes
        return 0

    monkeypatch.setattr(actions, "action_update_hub_via_engine", fake_engine)
    monkeypatch.setattr(actions, "disk_guard", lambda con=None: True)
    monkeypatch.setattr(actions, "_ensure_jwt_keys", lambda *a, **k: None)

    def forbidden(*_a, **_k):
        raise AssertionError("le hub ne doit passer par aucun chemin d'app")

    monkeypatch.setattr(actions, "action_update_app_via_engine", forbidden)
    assert m.main(["update", "hub"]) == 0
    assert seen == {"yes": False}


def test_cli_update_hub_propage_yes(monkeypatch):
    from hubctl_cli import actions

    seen: dict = {}

    def fake_engine(console, *, dry_run=False, yes=False, **kwargs):
        seen["yes"] = yes
        return 0

    monkeypatch.setattr(actions, "action_update_hub_via_engine", fake_engine)
    monkeypatch.setattr(actions, "disk_guard", lambda con=None: True)
    monkeypatch.setattr(actions, "_ensure_jwt_keys", lambda *a, **k: None)
    assert m.main(["update", "hub", "--yes"]) == 0
    assert seen == {"yes": True}


# ── Tâche 12 (livraison 2) : `update app <slug>` et `update apps-scan` ──────


def test_cli_parser_has_app_and_apps_scan(capsys):
    """Les deux formes de la livraison 2 sont reconnues : ``update app <slug>
    [--yes]`` et ``update apps-scan``. ``--dry-run`` reste une option GLOBALE
    (ruling T17) : refusée sur le sous-parseur ``update``. L'aide de
    ``update`` montre les deux formes."""
    p = build_parser()
    a = p.parse_args(["update", "app", "monapp", "--yes"])
    assert a.command == "update" and a.update_yes is True
    assert list(a.targets) == ["app", "monapp"]
    b = p.parse_args(["update", "apps-scan"])
    assert b.command == "update" and list(b.targets) == ["apps-scan"]
    c = p.parse_args(["--dry-run", "update", "app", "monapp"])
    assert c.global_dry_run is True
    with pytest.raises(SystemExit):
        p.parse_args(["update", "app", "monapp", "--dry-run"])
    with pytest.raises(SystemExit) as excinfo:
        p.parse_args(["update", "--help"])
    assert excinfo.value.code == 0
    help_text = capsys.readouterr().out
    assert "hubctl update app <slug>" in help_text
    assert "hubctl update apps-scan" in help_text


# ── Livraison 5 : `hubctl rollback {hub,<slug>} [--confirm] [--yes]` ─────────


def test_cli_parser_rollback_target_and_flags(capsys):
    """``rollback <cible> [--confirm] [--yes]`` : la cible est positionnelle
    (hub ou slug d'app), les deux drapeaux existent et valent False par
    défaut."""
    p = build_parser()
    a = p.parse_args(["rollback", "monapp", "--confirm", "--yes"])
    assert a.command == "rollback" and a.target == "monapp"
    assert a.rollback_confirm is True and a.rollback_yes is True
    b = p.parse_args(["rollback", "hub"])
    assert b.target == "hub"
    assert b.rollback_confirm is False and b.rollback_yes is False
    with pytest.raises(SystemExit):
        p.parse_args(["rollback"])          # la cible est obligatoire
    capsys.readouterr()


def test_cli_rollback_dispatches_to_action(monkeypatch):
    """La commande rollback appelle ``action_rollback`` avec la cible et les
    drapeaux — aucun autre chemin."""
    seen: dict = {}

    def fake_rollback(console, *, target, confirm, yes, **_kw):
        seen.update(target=target, confirm=confirm, yes=yes)
        return 0

    monkeypatch.setattr(m, "action_rollback", fake_rollback)
    assert m.main(["rollback", "hub", "--confirm", "--yes"]) == 0
    assert seen == {"target": "hub", "confirm": True, "yes": True}

    seen.clear()
    monkeypatch.setattr(m, "action_rollback",
                        lambda console, **kw: seen.update(rc=kw) or 3)
    assert m.main(["rollback", "monapp"]) == 3
    assert seen["rc"] == {"target": "monapp", "confirm": False, "yes": False}


def test_update_without_target_prints_help(monkeypatch, capsys):
    """``hubctl update`` sans cible : l'aide liste les trois formes — ``hub``,
    ``app <slug>``, ``apps-scan`` — ; rien n'est exécuté, rc 1."""
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_update") as fn:
        rc = m.main(["update"])
    assert rc == 1
    fn.assert_not_called()
    out = capsys.readouterr().out
    assert "hubctl update hub" in out
    assert "hubctl update app <slug>" in out
    assert "hubctl update apps-scan" in out


def test_cli_update_app_dispatches_to_engine(monkeypatch):
    """``hubctl update app <slug> --yes`` : UNE cible d'app, confiée à
    ``action_update`` — le moteur ; le Hub n'est jamais sollicité."""
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_update", return_value=0) as fn:
        rc = m.main(["update", "app", "monapp", "--yes"])
    assert rc == 0
    fn.assert_called_once()
    assert fn.call_args.kwargs["targets"] == ["monapp"]
    assert fn.call_args.kwargs["yes"] is True
    assert fn.call_args.kwargs["dry_run"] is False


def test_cli_update_app_propagates_global_dry_run(monkeypatch):
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_update", return_value=0) as fn:
        rc = m.main(["--dry-run", "update", "app", "monapp"])
    assert rc == 0
    assert fn.call_args.kwargs["dry_run"] is True


def test_cli_update_apps_scan_dispatches(monkeypatch):
    """``hubctl update apps-scan`` : le rapport d'adoption (lecture seule) —
    aucune soumission ; le code de retour est celui du rapport."""
    spy = mock.Mock(return_value=0)
    monkeypatch.setattr(m, "action_apps_scan", spy)
    with mock.patch.object(m, "action_update") as update:
        assert m.main(["update", "apps-scan"]) == 0
    update.assert_not_called()
    spy.assert_called_once()
    assert list(spy.call_args.kwargs) == ["console"]


def test_cli_update_malformed_new_forms_are_usage_errors(monkeypatch):
    """``app`` sans slug, ``app`` avec plusieurs slugs, ``apps-scan`` suivi
    d'une cible : erreur d'usage (rc 2) — rien n'est exécuté."""
    for argv in (["update", "app"],
                 ["update", "app", "monapp", "autreapp"],
                 ["update", "apps-scan", "monapp"]):
        with mock.patch.object(m, "action_update") as update, \
                mock.patch.object(m, "action_apps_scan") as scan:
            assert m.main(argv) == 2, argv
        update.assert_not_called()
        scan.assert_not_called()


def test_cli_update_show_source_dispatches(monkeypatch):
    from hubctl_cli import actions

    spy = mock.Mock(return_value=0)
    monkeypatch.setattr(actions, "action_update_source", spy)
    assert m.main(["update", "--show-source"]) == 0
    spy.assert_called_once_with(console=mock.ANY, url=None,
                                pat_stdin=False, show=True)


def test_cli_update_set_source_dispatches(monkeypatch):
    from hubctl_cli import actions

    spy = mock.Mock(return_value=0)
    monkeypatch.setattr(actions, "action_update_source", spy)
    url = "https://github.com/org/meta.git"
    assert m.main(["update", "--set-source", url, "--set-source-pat-stdin"]) == 0
    spy.assert_called_once_with(console=mock.ANY, url=url,
                                pat_stdin=True, show=False)


def test_cli_update_source_flags_refuse_targets(monkeypatch):
    from hubctl_cli import actions

    spy = mock.Mock(return_value=0)
    monkeypatch.setattr(actions, "action_update_source", spy)
    assert m.main(["update", "hub", "--show-source"]) == 2
    spy.assert_not_called()


def test_dispatch_atelier_calls_action_atelier(monkeypatch):
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "dev")
    with mock.patch.object(m, "action_atelier") as fn:
        rc = m.main(["atelier", "shop"])
    assert rc == 0
    fn.assert_called_once()
    assert fn.call_args.kwargs["app_slug"] == "shop"


def test_dispatch_atelier_close_all(monkeypatch):
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "dev")
    with mock.patch.object(m, "action_atelier_close_all", return_value=0) as fn:
        rc = m.main(["atelier", "--close-all"])
    assert rc == 0
    fn.assert_called_once()
    assert fn.call_args.kwargs["oui"] is False
    assert fn.call_args.kwargs["dry_run"] is False


def test_dispatch_atelier_close_all_oui(monkeypatch):
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "dev")
    with mock.patch.object(m, "action_atelier_close_all", return_value=0) as fn:
        rc = m.main(["atelier", "--close-all", "--yes"])
    assert rc == 0
    assert fn.call_args.kwargs["oui"] is True


def test_dispatch_atelier_close_all_refuse_app(monkeypatch):
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "dev")
    with mock.patch.object(m, "action_atelier_close_all") as fn:
        rc = m.main(["atelier", "X", "--close-all"])
    assert rc == 2
    fn.assert_not_called()


def test_dispatch_atelier_sans_app_ni_close_all(monkeypatch):
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "dev")
    with mock.patch.object(m, "action_atelier") as fn:
        rc = m.main(["atelier"])
    assert rc == 2
    fn.assert_not_called()


def test_dispatch_atelier_close_all_retourne_rc_action(monkeypatch):
    """Le rc de --close-all remonte tel quel (1 = échecs partiels)."""
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "dev")
    with mock.patch.object(m, "action_atelier_close_all", return_value=1):
        rc = m.main(["atelier", "--close-all", "--yes"])
    assert rc == 1


def test_cli_dispatch_engine_run(monkeypatch):
    """`hubctl engine run <job-id>` (tâche 12) : sous-commande INTERNE du
    moteur — le démon lance chaque job dans un sous-processus neuf. Le
    dispatch appelle engine.run_job et transmet son code de retour tel
    quel (0 réussi, 3 retour arrière, 1 échec, 2 job inconnu)."""
    from hubctl_cli import engine

    calls = {}

    def fake_run_job(job_id, **kwargs):
        calls["job_id"] = job_id
        return 3

    monkeypatch.setattr(engine, "run_job", fake_run_job)
    assert m.main(["engine", "run", "20261207-101500-hub-hub-7f3a"]) == 3
    assert calls == {"job_id": "20261207-101500-hub-hub-7f3a"}


def test_dispatch_returns_1_on_error(monkeypatch):
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_start_all", side_effect=RuntimeError("boom")):
        rc = m.main(["start"])
    assert rc == 1


def test_dry_run_passed_to_actions(monkeypatch):
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_start_all") as fn:
        rc = m.main(["--dry-run", "start"])
    assert rc == 0
    fn.assert_called_once()
    assert fn.call_args.kwargs["dry_run"] is True




# ── Init subcommand tests ──

def test_parser_parses_init_subcommand():
    parser = build_parser()
    args = parser.parse_args(["init"])
    assert args.command == "init"
    assert args.force == False


def test_parser_parses_init_with_force():
    parser = build_parser()
    args = parser.parse_args(["init", "--force"])
    assert args.command == "init"
    assert args.force == True


def test_init_dispatches_to_action_bootstrap(monkeypatch):
    from hubctl_cli.__main__ import _run
    called = []
    def fake_bootstrap(console, force=False, dry_run=False):
        called.append(("bootstrap", force, dry_run))
        return 0
    monkeypatch.setattr("hubctl_cli.__main__.action_bootstrap", fake_bootstrap)
    args = build_parser().parse_args(["init"])
    result = _run(args)
    assert result == 0
    assert len(called) == 1
    assert called[0][1] == False


def test_init_dispatch_with_force_flag(monkeypatch):
    from hubctl_cli.__main__ import _run
    called = []
    def fake_bootstrap(console, force=False, dry_run=False):
        called.append(("bootstrap", force, dry_run))
        return 0
    monkeypatch.setattr("hubctl_cli.__main__.action_bootstrap", fake_bootstrap)
    args = build_parser().parse_args(["init", "--force"])
    _run(args)
    assert called[0][1] == True


# ── Securite/safety tests ──





def test_bootstrap_does_not_leak_password(monkeypatch, tmp_path):
    import io
    from hubctl_cli import actions, hub_state
    from rich.console import Console

    hub = tmp_path / "HUB_base"
    hub.mkdir(parents=True)
    (hub / "docker-compose.yml").write_text("services:\n  api:\n    image: test\n")
    (hub / "Makefile").write_text("up-prod:\n\techo up\n")
    monkeypatch.setattr(hub_state, "HUB_DIR", hub)
    monkeypatch.setattr(hub_state, "PARC_ROOT", tmp_path)
    monkeypatch.setattr(hub_state, "APPS_DIR", tmp_path / "APPS")
    monkeypatch.setattr(actions.hub_state, "active_apps_dir", lambda: tmp_path / "APPS")
    monkeypatch.setattr(actions, "hub_make", lambda *a, **kw: 0)
    monkeypatch.setattr(actions, "_health_check", lambda *a, **kw: True)
    monkeypatch.setattr(actions, "_sync_db_password_if_needed", lambda *a, **kw: None)
    # Ne pas écrire dans le vrai ~/.bashrc du user qui lance les tests
    monkeypatch.setattr(actions, "_install_shell_marker", lambda *a, **kw: None)
    # Ni toucher au token hôte / aux unités systemd hubctl-atelier et
    # hubctl-update réelles
    monkeypatch.setattr(actions, "_ensure_atelier_service", lambda *a, **kw: None)
    monkeypatch.setattr(actions, "_ensure_update_service", lambda *a, **kw: None)
    # Ne PAS détruire les conteneurs hub-* réels (force-remove par nom dans
    # _cleanup_existing_hub_containers n'est pas isolée du HUB_DIR mocké).
    monkeypatch.setattr(actions, "_cleanup_existing_hub_containers", lambda *a, **kw: None)

    out = io.StringIO()
    console = Console(file=out, width=120)
    rc = actions.action_bootstrap(console, force=True, dry_run=False)
    output = out.getvalue()
    assert rc == 0
    import re
    pwd_pattern = re.compile(r'[A-Za-z0-9!@#$%^&*()+=]{8,}')
    for line in output.splitlines():
        if 'Mot de passe' in line or 'password' in line.lower():
            match = pwd_pattern.search(line)
            if match and len(match.group()) >= 12:
                raise AssertionError(f"potential password leak in bootstrap output: {line}")


def test_restore_command_catches_exception(monkeypatch):
    """restore doit attraper les exceptions prévisibles (archive corrompue, magic
    absent, docker manquant) et retourner 1 avec un message, pas cracher un
    traceback non contrôlé (contrairement à l'ancien code sans try/except)."""

    def _raise(*a, **k):
        raise ValueError("Archive sans magic PARKEV1")
    monkeypatch.setattr(m, "restore_park", _raise)

    args = build_parser().parse_args(["restore", "/tmp/inexistent.tar.gz"])
    rc = m._run(args)
    assert rc == 1


# ── app install : une commande, l'app tourne ──


class TestAppInstallParser:
    def test_urls_et_flags(self):
        a = build_parser().parse_args(
            ["app", "install", "git@x:a.git", "git@x:b.git", "--no-deps", "--yes"])
        assert a.command == "app" and a.app_command == "install"
        assert a.urls == ["git@x:a.git", "git@x:b.git"]
        assert a.no_deps is True and a.install_yes is True

    def test_defauts(self):
        a = build_parser().parse_args(["app", "install", "git@x:a.git"])
        assert a.no_deps is False and a.install_yes is False

    def test_url_obligatoire(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["app", "install"])

    def test_app_sans_sous_commande(self):
        assert build_parser().parse_args(["app"]).app_command is None

    def test_aide_en_francais(self, capsys):
        with pytest.raises(SystemExit) as e:
            build_parser().parse_args(["app", "install", "--help"])
        assert e.value.code == 0
        out = capsys.readouterr().out
        assert "installation" in out.lower()
        assert "dépendances" in out and "--no-deps" in out and "--yes" in out
        assert "registre du Hub" in out and "HUBCTL_ADMIN_PASSWORD" in out
        assert "Code de sortie" in out and "show this help" not in out


def test_app_help_en_francais(capsys):
    with pytest.raises(SystemExit) as e:
        build_parser().parse_args(["app", "--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    assert "hubctl app install <url-git>" in out and "show this help" not in out


def test_app_install_help_decrit_le_flux_reel(capsys):
    """`hubctl app install --help` décrit le flux réel (livraison 2, tâche 13) :
    ops Hub, puis un job du moteur, puis certificat et coffre — plus aucune
    étape `make` de l'ancien déploiement in-process — et les quatre codes de
    sortie."""
    with pytest.raises(SystemExit) as e:
        build_parser().parse_args(["app", "install", "--help"])
    assert e.value.code == 0
    out = capsys.readouterr().out
    for ancien in ("make sync-env", "make build", "make up", "clone dans APPS/"):
        assert ancien not in out, ancien
    for attendu in ("moteur de mise à jour", "ports alloués",
                    "fiche créée et approuvée au registre du Hub",
                    "secrets générés par le moteur, jamais demandés ni affichés",
                    "certificat signé par la CA du Hub", "synchronisation du coffre",
                    "chacun par son propre job",
                    "simulation pure — aucun clone, aucune fiche, aucun job"):
        assert attendu in out, attendu
    assert out[out.index("Code de sortie"):].strip().endswith(
        "0 si toutes les apps demandées répondent ; 1 échec (Hub, job ou dépendance) ; "
        "2 confirmation refusée ; 4 moteur injoignable (ou ancien démon).")


def _install_kwargs(**kw):
    base = {"no_deps": False, "yes": True, "dry_run": False,
            "prompt_password": None, "confirm": None}
    base.update(kw)
    return base


def test_dispatch_app_install_non_interactif_yes_sans_prompt(monkeypatch):
    """Sans TTY : aucune confirmation ni prompt (défaut effectif de --yes)."""
    monkeypatch.setattr(m, "_interactive", lambda: False)
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_app_install", return_value=0) as fn:
        rc = m.main(["app", "install", "git@x:a.git", "git@x:b.git"])
    assert rc == 0
    fn.assert_called_once()
    assert fn.call_args.args[1] == ["git@x:a.git", "git@x:b.git"]
    assert fn.call_args.kwargs == _install_kwargs()


def test_dispatch_app_install_interactif_prompt_et_confirmation(monkeypatch):
    """Avec TTY : confirmation et prompt masqué deviennent possibles."""
    monkeypatch.setattr(m, "_interactive", lambda: True)
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_app_install", return_value=0) as fn:
        rc = m.main(["app", "install", "--no-deps", "git@x:a.git"])
    assert rc == 0
    kwargs = fn.call_args.kwargs
    assert kwargs["yes"] is False and kwargs["no_deps"] is True
    assert callable(kwargs["prompt_password"]) and callable(kwargs["confirm"])


def test_dispatch_app_install_yes_explicite_meme_avec_tty(monkeypatch):
    monkeypatch.setattr(m, "_interactive", lambda: True)
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_app_install", return_value=0) as fn:
        m.main(["app", "install", "--yes", "git@x:a.git"])
    assert fn.call_args.kwargs["yes"] is True


def test_dispatch_app_install_retourne_rc_action(monkeypatch):
    monkeypatch.setattr(m, "_interactive", lambda: False)
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_app_install", return_value=1):
        assert m.main(["app", "install", "git@x:a.git"]) == 1


def test_dispatch_app_install_dry_run_global(monkeypatch):
    monkeypatch.setattr(m, "_interactive", lambda: False)
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_app_install", return_value=0) as fn:
        assert m.main(["--dry-run", "app", "install", "git@x:a.git"]) == 0
    assert fn.call_args.kwargs["dry_run"] is True


def test_dispatch_app_sans_sous_commande_affiche_l_usage(monkeypatch, capsys):
    with mock.patch.object(m, "action_app_install") as fn:
        rc = m.main(["app"])
    assert rc == 2
    fn.assert_not_called()
    out = capsys.readouterr().out
    assert "hubctl app install" in out
    assert "hubctl app remove" in out


def test_dispatch_app_install_interrompu_retourne_130(monkeypatch):
    monkeypatch.setattr(m, "_interactive", lambda: False)
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_app_install", side_effect=KeyboardInterrupt):
        assert m.main(["app", "install", "git@x:a.git"]) == 130


def test_dispatch_app_install_exception_retourne_1(monkeypatch, capsys):
    monkeypatch.setattr(m, "_interactive", lambda: False)
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_app_install", side_effect=RuntimeError("boom")):
        assert m.main(["app", "install", "git@x:a.git"]) == 1
    assert "boom" in capsys.readouterr().out


class TestAppRemoveParser:
    def test_slug_et_flags(self):
        a = build_parser().parse_args(["app", "remove", "mon-app", "--yes"])
        assert a.command == "app" and a.app_command == "remove"
        assert a.slug == "mon-app" and a.remove_yes is True
        assert a.remove_dry_run is False

    def test_defauts(self):
        a = build_parser().parse_args(["app", "remove", "mon-app"])
        assert a.slug == "mon-app" and a.remove_yes is False

    def test_slug_obligatoire(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["app", "remove"])

    def test_aide_en_francais(self, capsys):
        with pytest.raises(SystemExit) as e:
            build_parser().parse_args(["app", "remove", "--help"])
        assert e.value.code == 0
        out = capsys.readouterr().out
        assert "Supprimer" in out and "--yes" in out and "--dry-run" in out
        assert "show this help" not in out


def test_dispatch_app_remove(monkeypatch):
    """`app remove <slug> --yes` → action_app_remove(slug, yes=True)."""
    monkeypatch.setattr(m, "_interactive", lambda: False)
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_app_remove", return_value=0) as fn:
        assert m.main(["app", "remove", "mon-app", "--yes"]) == 0
    fn.assert_called_once()
    assert fn.call_args.args[1] == "mon-app"
    assert fn.call_args.kwargs["yes"] is True


def test_dispatch_app_remove_dry_run(monkeypatch):
    monkeypatch.setattr(m, "_interactive", lambda: False)
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_app_remove", return_value=0) as fn:
        assert m.main(["--dry-run", "app", "remove", "mon-app"]) == 0
    assert fn.call_args.kwargs["dry_run"] is True


def test_dispatch_app_remove_retourne_rc_action(monkeypatch):
    monkeypatch.setattr(m, "_interactive", lambda: False)
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_app_remove", return_value=1):
        assert m.main(["app", "remove", "mon-app"]) == 1


def test_dispatch_app_remove_interrompu_retourne_130(monkeypatch):
    monkeypatch.setattr(m, "_interactive", lambda: False)
    monkeypatch.setattr(m, "_resolve_mode", lambda args: "prod")
    with mock.patch.object(m, "action_app_remove", side_effect=KeyboardInterrupt):
        assert m.main(["app", "remove", "mon-app"]) == 130


# ── `init --help` dit la reprise (verdict VM 26/11 : seule la liste des
#    sous-commandes de `hubctl --help` la mentionnait) ──

def test_init_help_itself_explains_resume(capsys):
    parser = build_parser()
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["init", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "reprend" in out, "`hubctl init --help` doit dire qu'un .env existant est repris sans --force"
    assert "--force" in out and "régénère" in out, "`--force` doit dire qu'il régénère le .env"

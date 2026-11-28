"""Contract tests des unités systemd repair (gabarits packaging/).

Le rendu réel (`_render_unit`) dépend de Docker/docker0 : on teste ici le
CONTRAT STATIQUE des gabarits — placeholders substituables, clés systemd
requises, et cohérence avec `_ensure_repair_service`/`_ensure_repair_timer`
(constantes présentes dans actions.py).
"""

from pathlib import Path

from hubctl_cli import actions

_PACKAGING = Path(actions.__file__).resolve().parent.parent / "packaging"


def _read(name: str) -> str:
    return (_PACKAGING / name).read_text(encoding="utf-8")


def test_repair_service_gabarit_exists_with_placeholders():
    svc = _read("hubctl-repair.service")
    assert "@REAL_USER@" in svc
    assert "@PARC_ROOT@" in svc


def test_repair_service_is_oneshot_running_repair_yes():
    svc = _read("hubctl-repair.service")
    assert "Type=oneshot" in svc
    assert "hubctl repair --yes" in svc


def test_repair_service_sandbox_hardening():
    svc = _read("hubctl-repair.service")
    assert "ProtectSystem=strict" in svc
    assert "NoNewPrivileges=true" in svc
    assert "ReadWritePaths=@PARC_ROOT@" in svc
    assert "/home/@REAL_USER@/.config/hubctl" in svc


def test_repair_service_after_includes_docker():
    """R6 : l'unit repair démarre APRÈS docker.service — le cycle lance des
    commandes git mais le daemon observe l'état docker (et update hub via
    le méta le manipule) : sans l'ordre, un démarrage au boot peut lire un
    docker pas prêt."""
    svc = _read("hubctl-repair.service")
    assert "After=network-online.target docker.service" in svc


def test_repair_timer_daily_0430_persistent():
    timer = _read("hubctl-repair.timer")
    # L'horaire est substitué au rendu depuis le .env parc (REPAIR_TIMER_ONELINER,
    # défaut *-*-* 04:30:00) — le gabarit porte le placeholder (spec décision 4).
    assert "OnCalendar=@REPAIR_ONCALENDAR@" in timer
    assert "Persistent=true" in timer
    assert "hubctl-repair.service" in timer
    assert "WantedBy=timers.target" in timer


def test_repair_oncalendar_default(monkeypatch):
    monkeypatch.setattr(actions, "_read_hub_env_value", lambda k, d="": d)
    assert actions._repair_oncalendar() == "*-*-* 04:30:00"


def test_repair_oncalendar_env_override(monkeypatch):
    def fake_env(key, default=""):
        return "Tue *-*-* 03:00:00" if key == "REPAIR_TIMER_ONELINER" else default
    monkeypatch.setattr(actions, "_read_hub_env_value", fake_env)
    assert actions._repair_oncalendar() == "Tue *-*-* 03:00:00"


def test_render_unit_substitutes_repair_oncalendar(monkeypatch, tmp_path):
    gab = tmp_path / "gabarit.timer"
    gab.write_text("OnCalendar=@REPAIR_ONCALENDAR@\nUser=@REAL_USER@\n", encoding="utf-8")
    ren = tmp_path / "rendu.timer"
    monkeypatch.setattr(actions, "_atelier_user", lambda: "parcuser")
    monkeypatch.setattr(actions, "docker0_gateway", lambda con: "172.17.0.1")
    monkeypatch.setattr(actions, "_read_hub_env_value",
                        lambda k, d="": "Tue *-*-* 03:00:00" if k == "REPAIR_TIMER_ONELINER" else d)
    out = actions._render_unit(None, gab, ren)
    assert out == ren
    texte = ren.read_text(encoding="utf-8")
    assert "OnCalendar=Tue *-*-* 03:00:00" in texte
    assert "@REPAIR_ONCALENDAR@" not in texte


def test_ensure_repair_timer_uses_timer_unit_name(monkeypatch):
    """Critical review #1 : systemctl doit cibler hubctl-repair.timer (pas
    hubctl-repair-timer.service, inexistante)."""
    captured = {}

    def fake_ensure_unit(con, nom, *, gabarit, rendu, unite, dry_run=False):
        captured["nom"] = nom
        captured["unite"] = unite

    monkeypatch.setattr(actions, "_ensure_unit", fake_ensure_unit)
    actions._ensure_repair_timer(console=None)
    assert captured["nom"] == "repair.timer"
    assert captured["unite"] == Path("/etc/systemd/system/hubctl-repair.timer")


def test_actions_constants_wired_for_repair_units():
    assert actions._REPAIR_UNIT == Path("/etc/systemd/system/hubctl-repair.service")
    assert actions._REPAIR_TIMER == Path("/etc/systemd/system/hubctl-repair.timer")
    assert actions._REPAIR_UNIT_GABARIT.name == "hubctl-repair.service"
    assert actions._REPAIR_TIMER_GABARIT.name == "hubctl-repair.timer"
    assert actions._REPAIR_UNIT_RENDERED.parent.name == ".rendered"
    assert actions._REPAIR_TIMER_RENDERED.parent.name == ".rendered"


def test_update_hub_meta_rerenders_repair_units():
    """Le re-rendu au update doit couvrir les unités repair (jamais fatal)."""
    import inspect

    src = inspect.getsource(actions._update_hub_via_meta)
    assert "_ensure_repair_service" in src
    assert "_ensure_repair_timer" in src


def test_action_bootstrap_ensures_repair_units():
    """Une installation fraîche doit poser les units repair (review #3) —
    sinon aucune réparation nocturne avant le premier `update hub`."""
    import inspect

    src = inspect.getsource(actions.action_bootstrap)
    assert "_ensure_repair_service" in src
    assert "_ensure_repair_timer" in src

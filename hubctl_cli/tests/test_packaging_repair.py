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


def test_repair_timer_daily_0430_persistent():
    timer = _read("hubctl-repair.timer")
    assert "OnCalendar=*-*-* 04:30:00" in timer
    assert "Persistent=true" in timer
    assert "hubctl-repair.service" in timer
    assert "WantedBy=timers.target" in timer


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

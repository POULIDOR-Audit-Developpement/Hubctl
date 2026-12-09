# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 POULIDOR Audit & Développement (Valérian Poulidor)

"""Tests de engine_journal — journal durable des jobs sur disque
(Livraison 1, tâche 2 ; garde secrets imbriquée : Livraison 2, tâche 10).
"""
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hubctl_cli import engine_journal as jrn


def test_set_state_and_events_round_trip(tmp_path):
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "preparing", step="fetch")
    job2 = jrn.read_job(tmp_path, job["id"])
    assert job2["state"] == "preparing" and job2["step"] == "fetch"
    assert [e["type"] for e in jrn.read_events(tmp_path, job["id"], after=1)] == ["state_changed"]


def test_create_job_refuses_secrets_in_request(tmp_path):
    with pytest.raises(ValueError):
        jrn.create_job(tmp_path, kind="hub", subject="hub", request={"pat": "ghp_xyz"})


# ── Garde secrets imbriquée (Livraison 2, tâche 10) ─────────────────────────
#
# Le PAT ne vit qu'en ~/.config/hubctl/update_source.pat (0600) : la demande
# d'un job (mode, identity, values d'un job d'app) est parcourue à TOUTE
# profondeur, par NOM de clé (égalité par mot) et par FORME de valeur.

# Faux jetons de test : préfixe réel + caractère répété — forme reconnue par
# la garde, valeur invraisemblable (jamais un vrai jeton).
_FAKE_TOKEN = "ghp_" + "A1" * 18
_FAKE_FINE_TOKEN = "github_pat_" + "B2" * 41
# Domaine réservé (RFC 2606) : jamais un hôte réel.
_FAKE_URL = "https://us3r:chut-ne-pas-echo@example.invalid/org/depot.git"


def test_create_job_refuses_nested_secrets(tmp_path):
    with pytest.raises(ValueError):
        jrn.create_job(tmp_path, kind="app", subject="monapp",
                       request={"values": {"POSTGRES_PASSWORD": "hunter2"}})
    assert list(tmp_path.iterdir()) == []  # refus AVANT toute écriture


@pytest.mark.parametrize("demande", [
    {"values": {"POSTGRES_PASSWORD": "x"}},                 # mot de passe
    {"values": {"passwd": "x"}},
    {"values": {"SECRETS_ENCRYPTION_KEY": "x"}},            # « secrets »
    {"identity": {"nested": {"update_source.pat": "x"}}},   # découpé sur « . »
    {"identity": {"list": [{"GITHUB_TOKEN": "x"}]}},        # dict dans une liste
    {"a": [{"b": [{"c": {"Client-Secret": "x"}}]}]},        # profondeur, casse, tiret
])
def test_create_job_refuses_secret_key_at_any_depth(tmp_path, demande):
    with pytest.raises(ValueError):
        jrn.create_job(tmp_path, kind="app", subject="monapp", request=demande)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("demande", [
    # égalité par MOT : `path` ne matche pas `pat`, `compose_project` non plus
    {"identity": {"path": "/opt/parc/APPS/monapp", "compose_project": "monapp"}},
    {"identity": {"tokenizer": "x", "secretary": "x", "pattern": "x"}},
    # valeur vide : rien à cacher (la clé elle-même n'est pas un secret)
    {"pat": "", "password": None, "secrets": [], "token": {}},
])
def test_create_job_accepts_keys_that_only_look_like_secrets(tmp_path, demande):
    job = jrn.create_job(tmp_path, kind="app", subject="monapp", request=demande)
    assert jrn.read_job(tmp_path, job["id"])["request"] == demande


@pytest.mark.parametrize("value", [
    _FAKE_TOKEN,
    _FAKE_FINE_TOKEN,
    "ghs_" + "a" * 36,
    "gho_" + "b" * 36,
    "ghu_" + "c" * 36,
    "ghr_" + "d" * 36,
    "ghp_" + "e" * 20,            # borne basse : 20 caractères après le préfixe
    f"Bearer {_FAKE_TOKEN}",      # incrusté dans une chaîne plus longue
])
def test_create_job_refuses_github_token_shaped_value(tmp_path, value):
    with pytest.raises(ValueError):
        jrn.create_job(tmp_path, kind="app", subject="monapp",
                       request={"identity": {"note": value}})
    assert list(tmp_path.iterdir()) == []


def test_create_job_refuses_token_shaped_value_inside_a_list(tmp_path):
    with pytest.raises(ValueError):
        jrn.create_job(tmp_path, kind="app", subject="monapp",
                       request={"identity": {"notes": ["rien", _FAKE_TOKEN]}})


@pytest.mark.parametrize("value", [
    "ghp_" + "e" * 19,            # sous la borne de 20 caractères
    "ghx_" + "e" * 36,            # préfixe non reconnu
    "ghp_",                       # préfixe seul
])
def test_create_job_accepts_values_that_only_look_like_tokens(tmp_path, value):
    job = jrn.create_job(tmp_path, kind="app", subject="monapp",
                         request={"identity": {"note": value}})
    assert job["request"] == {"identity": {"note": value}}


@pytest.mark.parametrize("value", [
    _FAKE_URL,
    "https://us3r:chut-ne-pas-echo@example.invalid",     # sans chemin
    "ssh://git@example.invalid/org/depot.git",           # userinfo sans mot de passe
    "postgresql://app_user:chut-ne-pas-echo@db:5432/app_db",
    f"voir {_FAKE_URL}",                                 # incrustée dans un texte
])
def test_create_job_refuses_url_with_userinfo(tmp_path, value):
    with pytest.raises(ValueError):
        jrn.create_job(tmp_path, kind="app", subject="monapp",
                       request={"identity": {"remote_url": value}})
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("value", [
    "https://example.invalid/org/depot.git",   # URL normale : pas de userinfo
    "git@example.invalid:org/depot.git",       # forme scp : pas de « :// »
    "https://example.invalid/utilisateurs/a@b",  # « @ » dans le chemin
])
def test_create_job_accepts_urls_without_userinfo(tmp_path, value):
    job = jrn.create_job(tmp_path, kind="app", subject="monapp",
                         request={"identity": {"remote_url": value}})
    assert job["request"] == {"identity": {"remote_url": value}}


def test_create_job_refuses_a_secret_used_as_key_name(tmp_path):
    """Un jeton placé en NOM de clé ne doit pas plus finir dans job.json — et
    le message ne le recopie pas."""
    with pytest.raises(ValueError) as excinfo:
        jrn.create_job(tmp_path, kind="app", subject="monapp",
                       request={"identity": {_FAKE_TOKEN: "x"}})
    assert _FAKE_TOKEN not in str(excinfo.value)
    assert list(tmp_path.iterdir()) == []


def test_secret_refusal_reports_the_first_offence_in_document_order(tmp_path):
    """Parcours préfixe dans l'ordre du document : la PREMIÈRE faute est
    signalée (reproductible, donc compréhensible par l'appelant)."""
    with pytest.raises(ValueError) as excinfo:
        jrn.create_job(tmp_path, kind="app", subject="monapp",
                       request={"identity": {"note": _FAKE_TOKEN}, "token": "x"})
    assert "'identity.note'" in str(excinfo.value)
    with pytest.raises(ValueError) as excinfo:
        jrn.create_job(tmp_path, kind="app", subject="monapp",
                       request={"pat": "x", "token": "y"})
    assert "'pat'" in str(excinfo.value)


def test_secret_refusal_names_the_nested_key_and_never_the_value(tmp_path):
    """Le refus dit OÙ est le secret (chemin de la clé, jamais la valeur) et
    rappelle où vit le jeton."""
    cases = {
        "values.POSTGRES_PASSWORD": {"values": {"POSTGRES_PASSWORD": "chut-ne-pas-echo"}},
        "identity.note": {"identity": {"note": _FAKE_TOKEN}},
        "identity.remote_url": {"identity": {"remote_url": _FAKE_URL}},
    }
    for key_path, request in cases.items():
        with pytest.raises(ValueError) as excinfo:
            jrn.create_job(tmp_path, kind="app", subject="monapp", request=request)
        message = str(excinfo.value)
        assert repr(key_path) in message
        assert "chut-ne-pas-echo" not in message
        assert _FAKE_TOKEN not in message and "us3r" not in message
        assert "~/.config/hubctl" in message
    assert list(tmp_path.iterdir()) == []


def test_secret_guard_survives_deep_nesting_and_odd_types():
    """Parcours itératif : une demande très profonde ne lève pas de
    RecursionError, les types quelconques (nombres, booléens, null) ne lèvent
    pas — et un secret au fond reste refusé."""
    clean: dict = {"feuille": "rien"}
    dirty: dict = {"feuille": {"GITHUB_TOKEN": "x"}}
    for _ in range(5000):
        clean = {"niveau": [clean]}
        dirty = {"niveau": [dirty]}
    jrn._refuse_secrets(clean)
    jrn._refuse_secrets({"x": [{"y": [1, 2.5, True, None]}]})
    with pytest.raises(ValueError):
        jrn._refuse_secrets(dirty)


def test_purge_never_removes_a_non_terminal_job(tmp_path):
    old = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, old["id"], "succeeded")
    live = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    removed = jrn.purge_jobs(tmp_path, keep=1)
    assert removed == [old["id"]] and jrn.read_job(tmp_path, live["id"])


def test_truncated_last_event_line_is_ignored(tmp_path):
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.append_event(tmp_path, job["id"], "step_started", step="fetch")
    events_file = tmp_path / job["id"] / "events.jsonl"
    with open(events_file, "a", encoding="utf-8") as handle:
        handle.write('{"ts": "x", "seq": 3, "type": "trunc')  # coupure pendant l'écriture
    assert [e["type"] for e in jrn.read_events(tmp_path, job["id"])] == ["job_created", "step_started"]
    assert jrn.read_events(tmp_path, job["id"], after=2) == []


def test_list_jobs_newest_first(tmp_path):
    first = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    second = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    listing = jrn.list_jobs(tmp_path)
    assert [j["id"] for j in listing] == [second["id"], first["id"]]


def test_write_json_atomic_leaves_no_tmp(tmp_path):
    target = tmp_path / "job.json"
    jrn.write_json_atomic(target, {"a": 1})
    jrn.write_json_atomic(target, {"a": 2})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 2}
    assert not list(tmp_path.glob("*.tmp"))


def test_new_job_id_format():
    now = datetime(2026, 12, 7, 10, 15, 0)
    job_id = jrn.new_job_id("hub", "hub", now=now)
    prefix = "20261207-101500-hub-hub-"
    assert job_id.startswith(prefix)
    suffix = job_id.removeprefix(prefix)
    assert len(suffix) == 4 and all(c in "0123456789abcdef" for c in suffix)


def test_state_root_honours_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HUBCTL_STATE_DIR", str(tmp_path))
    assert jrn.state_root() == tmp_path
    monkeypatch.delenv("HUBCTL_STATE_DIR", raising=False)
    assert jrn.state_root() == Path.home() / ".config" / "hubctl"
    assert jrn.journal_root(tmp_path / "etat") == tmp_path / "etat" / "journal"
    assert jrn.work_root(tmp_path / "etat") == tmp_path / "etat" / "work"


def test_terminal_and_active_states():
    assert jrn.is_terminal("succeeded") and jrn.is_terminal("rolled_back")
    assert not jrn.is_terminal("running") and not jrn.is_terminal("queued")
    assert "running" in jrn.ACTIVE_STATES and "queued" not in jrn.ACTIVE_STATES
    assert "cancelled" in jrn.TERMINAL_STATES


def test_read_job_unknown_id_raises(tmp_path):
    with pytest.raises(jrn.JobNotFoundError):
        jrn.read_job(tmp_path, "20990101-000000-hub-hub-dead")


# ── Garde one-shot réparation (bonus, ruling coordonnateur 07/12) ────────────


def _dead_pid() -> int:
    """Un pid certainement mort : sous-processus terminé puis reaped."""
    proc = subprocess.Popen(["true"])
    proc.wait()
    try:
        os.kill(proc.pid, 0)
    except ProcessLookupError:
        return proc.pid
    raise AssertionError("pid réutilisé trop vite : le test est invalide")


def _note_runner(root, job_id: str, pid: int) -> None:
    (root / job_id / "runner.pid").write_text(f"{pid}\n", encoding="utf-8")


def test_has_active_job_true_with_live_runner(tmp_path):
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "running")
    _note_runner(tmp_path, job["id"], os.getpid())  # pid de test : vivant
    assert jrn.has_active_job(tmp_path) is True


def test_has_active_job_false_with_dead_runner(tmp_path):
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "running")
    _note_runner(tmp_path, job["id"], _dead_pid())
    assert jrn.has_active_job(tmp_path) is False


def test_has_active_job_false_without_runner_note(tmp_path):
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "running")
    assert jrn.has_active_job(tmp_path) is False


def test_has_active_job_ignores_terminal_and_waiting_states(tmp_path):
    done = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, done["id"], "succeeded")
    _note_runner(tmp_path, done["id"], os.getpid())  # terminal : jamais « actif »
    waiting = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, waiting["id"], "awaiting_approval")
    _note_runner(tmp_path, waiting["id"], os.getpid())  # attente ≠ ACTIVE_STATES
    assert jrn.has_active_job(tmp_path) is False


def test_has_active_job_sees_rolling_back_as_active(tmp_path):
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "rolling_back")
    _note_runner(tmp_path, job["id"], os.getpid())
    assert jrn.has_active_job(tmp_path) is True


def test_journal_runner_alive_matches_demon_contract(tmp_path):
    """Le démon (update_serve.runner_alive) et le journal partagent UNE
    seule logique de vivacité — un pid non signalable est vivant."""
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    _note_runner(tmp_path, job["id"], _dead_pid())
    assert jrn.runner_alive(tmp_path, job["id"]) is False
    _note_runner(tmp_path, job["id"], os.getpid())
    assert jrn.runner_alive(tmp_path, job["id"]) is True
    assert jrn.runner_alive(tmp_path, "job-inconnu") is False


# ── Durées par étape (Livraison 5, tâche 6 ; spec §15) ──────────────────────
#
# Les durées sont agrégées des événements au verdict — aucun événement
# nouveau : le front (updates-model.js) lit {étape → secondes}, l'ordre des
# clés étant l'ordre d'exécution, et écarte une valeur illisible.

_T0 = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)


def _event(seq: int, step: str | None, moment: datetime,
           type: str = "state_changed") -> dict:
    """Événement factice, même forme que ce qu'append_event écrit (ts ISO
    UTC, seq croissant, step non nul pour un state_changed d'étape)."""
    return {"ts": moment.isoformat(), "seq": seq, "type": type, "step": step}


def test_aggregate_timings_orders_by_first_appearance():
    """L'algorithme fixé (plan L5, tâche 6) : chaque intervalle [ts_i,
    ts_next) dont l'étape est non nule crédite ts_next − ts_i au cumul du
    step ; le dernier événement (le verdict) ne close rien ; arrondi à
    0,1 s ; clés dans l'ordre de PREMIÈRE apparition — celui que le front
    lit comme ordre d'exécution."""
    events = [
        _event(1, None, _T0, type="job_created"),
        _event(2, "prechecks", _T0 + timedelta(seconds=0.5)),
        _event(3, "fetch", _T0 + timedelta(seconds=15.86)),  # prechecks 15,36 → 15,4
        _event(4, "build", _T0 + timedelta(seconds=20.86)),  # fetch 5,0
        _event(5, "build", _T0 + timedelta(seconds=30.36)),  # build 9,5 ; verdict, borne
    ]
    timings = jrn.aggregate_step_timings(events)
    assert timings == {"prechecks": 15.4, "fetch": 5.0, "build": 9.5}
    assert list(timings) == ["prechecks", "fetch", "build"]


def test_aggregate_timings_sums_repeated_steps():
    """Un step répété (switch repris après coupure, rollback) CUMULE ses
    intervalles — jamais un écrasement par la dernière valeur."""
    events = [
        _event(1, None, _T0, type="job_created"),
        _event(2, "switch", _T0 + timedelta(seconds=10)),
        _event(3, "rollback", _T0 + timedelta(seconds=20)),  # switch +10
        _event(4, "switch", _T0 + timedelta(seconds=30)),    # rollback +10
        _event(5, "switch", _T0 + timedelta(seconds=45)),    # switch +15 ; verdict, borne
    ]
    timings = jrn.aggregate_step_timings(events)
    assert timings == {"switch": 25.0, "rollback": 10.0}
    assert list(timings) == ["switch", "rollback"]


def test_aggregate_timings_ignores_events_without_step():
    """job_created, approval_reset… ne portent pas d'étape : aucun intervalle
    ne leur est crédité — ni ouverture (leur propre step est nul) ni
    clôture (ils ne sont que la borne du suivant, qui ne compte pas plus)."""
    events = [
        _event(1, None, _T0, type="job_created"),
        _event(2, None, _T0 + timedelta(seconds=8), type="approval_reset"),
        _event(3, "prechecks", _T0 + timedelta(seconds=15)),
        _event(4, None, _T0 + timedelta(seconds=25), type="approval_reset"),
        _event(5, None, _T0 + timedelta(seconds=40)),  # verdict sans étape : rien de plus
    ]
    assert jrn.aggregate_step_timings(events) == {"prechecks": 10.0}


def test_record_timings_writes_job_json_without_new_event(tmp_path):
    """Un job terminal : job.json['timings'] rempli depuis les événements,
    events.jsonl INCHANGÉ (pas de set_state : aucun state_changed parasite),
    et l'opération est idempotente."""
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "preparing", step="prechecks")
    jrn.set_state(tmp_path, job["id"], "succeeded")
    journal_dir = tmp_path / job["id"]
    events_before = (journal_dir / jrn.EVENTS_FILE).read_bytes()
    timings = jrn.record_timings(tmp_path, job["id"])
    assert isinstance(timings, dict) and list(timings) == ["prechecks"]
    assert timings["prechecks"] >= 0.0
    assert jrn.read_job(tmp_path, job["id"])["timings"] == timings
    assert (journal_dir / jrn.EVENTS_FILE).read_bytes() == events_before
    assert jrn.record_timings(tmp_path, job["id"]) == timings       # idempotent
    assert (journal_dir / jrn.EVENTS_FILE).read_bytes() == events_before


def test_record_timings_leaves_non_terminal_job_untouched(tmp_path):
    """Un job non terminal (running) : None, job.json et events.jsonl tels
    quels — les durées ne s'écrivent qu'au verdict, qui en est la borne."""
    job = jrn.create_job(tmp_path, kind="hub", subject="hub", request={})
    jrn.set_state(tmp_path, job["id"], "running", step="switch")
    journal_dir = tmp_path / job["id"]
    job_before = (journal_dir / jrn.JOB_FILE).read_bytes()
    events_before = (journal_dir / jrn.EVENTS_FILE).read_bytes()
    assert jrn.record_timings(tmp_path, job["id"]) is None
    assert (journal_dir / jrn.JOB_FILE).read_bytes() == job_before
    assert (journal_dir / jrn.EVENTS_FILE).read_bytes() == events_before

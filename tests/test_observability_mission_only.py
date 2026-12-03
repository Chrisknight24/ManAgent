"""Rapport d'observabilité mono-mission (--mission-only).

Objectif : le bouton « HTML Report » d'une mission ne doit plus parser tout
``events.jsonl`` (100 Mo) ni exporter les 100 épisodes. On verrouille ici :

1. l'épisode cible est le seul chargé (SQL ``WHERE mission_id``) ;
2. les événements des autres missions de la même session sont écartés ;
3. un appel LLM rattaché par ``turn_id`` (sans ``mission_id``) est conservé ;
4. les leçons non liées à la mission sont écartées ;
5. le schéma et le ``target_mission_id`` sont conservés.
"""

import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.build_observability_report import build_data, load_events, render_html


MISSION_1 = "mission-1"
MISSION_2 = "mission-2"
SESSION = "{session-1}"


def _make_db(path):
    conn = sqlite3.connect(str(path))
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE episodes (
            mission_id TEXT, session_id TEXT, goal TEXT, environment TEXT,
            status TEXT, execution_tree_json TEXT, resolved_data_json TEXT,
            presentator_result_json TEXT, created_at TEXT, finished_at TEXT,
            analyzed_at TEXT
        )
        """
    )
    cur.execute(
        "INSERT INTO episodes VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            MISSION_1, SESSION, "goal 1", "simulated", "success",
            json.dumps({"solver_id": MISSION_1, "attempts": []}),
            "{}", None, "2026-01-01 00:00:01", None, None,
        ),
    )
    cur.execute(
        "INSERT INTO episodes VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            MISSION_2, SESSION, "goal 2", "simulated", "success",
            json.dumps({"solver_id": MISSION_2, "attempts": []}),
            "{}", None, "2026-01-01 00:00:02", None, None,
        ),
    )
    cur.execute(
        """
        CREATE TABLE lessons (
            id INTEGER, entity_type TEXT, confidence REAL, is_active INTEGER,
            keywords_json TEXT, source_episodes_json TEXT,
            is_consolidated INTEGER, recommendation TEXT, embedding BLOB
        )
        """
    )
    cur.execute(
        "INSERT INTO lessons VALUES (1,'Planner',0.9,1,'[]',?,0,'lesson 1',NULL)",
        (json.dumps([MISSION_1]),),
    )
    cur.execute(
        "INSERT INTO lessons VALUES (2,'Planner',0.8,1,'[]',?,0,'lesson 2',NULL)",
        (json.dumps([MISSION_2]),),
    )
    conn.commit()
    conn.close()


def _make_events(path):
    events = [
        {"event": "session_turn", "session_id": SESSION, "mission_id": MISSION_1,
         "turn_id": "turn-1", "ts": "2026-01-01T00:00:01"},
        {"event": "session_turn", "session_id": SESSION, "mission_id": MISSION_2,
         "turn_id": "turn-2", "ts": "2026-01-01T00:00:02"},
        {"event": "llm_call", "session_id": SESSION, "mission_id": MISSION_1,
         "turn_id": "turn-1", "tag": "Plan", "prompt": "PROMPT_ONE"},
        {"event": "llm_call", "session_id": SESSION, "mission_id": MISSION_2,
         "turn_id": "turn-2", "tag": "Plan", "prompt": "SHOULD_NOT_APPEAR"},
        # Rattaché uniquement par turn_id (pas de mission_id).
        {"event": "llm_call", "session_id": SESSION, "turn_id": "turn-1",
         "tag": "Plan", "prompt": "TURN_ONLY_CALL"},
        {"event": "world_snapshot", "session_id": SESSION, "mission_id": MISSION_2,
         "turn_id": "turn-2", "data": "OTHER_MISSION_DATA"},
        {"event": "skill_lifecycle", "session_id": SESSION, "solver_id": "solver-x"},
    ]
    with open(path, "w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")
        # Ligne corrompue : elle ne doit jamais faire échouer le chargement.
        f.write('{"event": "broken", "mission_id": "mission-1"\n')


def _serialized(data):
    return json.dumps(data, ensure_ascii=False, default=str)


def test_mission_only_filters_episodes_events_and_lessons(tmp_path):
    db = tmp_path / "memory.db"
    events_path = tmp_path / "events.jsonl"
    _make_db(db)
    _make_events(events_path)

    data = build_data(
        str(db),
        str(events_path),
        target_mission_id=MISSION_1,
        mission_only=True,
    )

    assert [ep["mission_id"] for ep in data["episodes"]] == [MISSION_1]
    assert data["target_mission_id"] == MISSION_1
    assert data["target_session_id"] == SESSION
    assert len(data["sessions"]) == 1
    assert [t["mission_id"] for t in data["sessions"][0]["turns"]] == [MISSION_1]
    assert [l["recommendation"] for l in data["lessons"]] == ["lesson 1"]

    blob = _serialized(data)
    assert "PROMPT_ONE" in blob
    assert "TURN_ONLY_CALL" in blob  # rattachement par turn_id conservé
    assert "SHOULD_NOT_APPEAR" not in blob
    assert "OTHER_MISSION_DATA" not in blob

    html = render_html(data)
    assert MISSION_1 in html
    assert MISSION_2 not in html


def test_without_mission_only_all_missions_stay(tmp_path):
    db = tmp_path / "memory.db"
    events_path = tmp_path / "events.jsonl"
    _make_db(db)
    _make_events(events_path)

    data = build_data(str(db), str(events_path), target_mission_id=MISSION_1)

    assert {ep["mission_id"] for ep in data["episodes"]} == {MISSION_1, MISSION_2}
    assert "SHOULD_NOT_APPEAR" in _serialized(data)


def test_load_events_prefilters_before_json_loads(tmp_path):
    events_path = tmp_path / "events.jsonl"
    _make_events(events_path)

    loaded = load_events(str(events_path), tokens=(MISSION_1,))

    assert loaded  # la ligne corrompue est ignorée, pas fatale
    assert all(ev.get("mission_id") == MISSION_1 for ev in loaded)
    assert "SHOULD_NOT_APPEAR" not in _serialized(loaded)


def test_cli_mission_only_requires_mission(monkeypatch):
    from tools import build_observability_report as report

    monkeypatch.setattr(sys, "argv", ["build_observability_report.py", "--mission-only"])
    with pytest.raises(SystemExit) as exc:
        report.main()
    assert exc.value.code == 2

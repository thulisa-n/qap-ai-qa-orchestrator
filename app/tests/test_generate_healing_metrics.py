import importlib.util
import json
import sqlite3
from pathlib import Path


def _load_generator():
    path = Path(__file__).resolve().parents[2] / "scripts" / "generate_healing_metrics.py"
    spec = importlib.util.spec_from_file_location("generate_healing_metrics", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_seed(output_dir: Path) -> None:
    output_dir.mkdir(parents=True)
    (output_dir / "dashboard-data.json").write_text(
        json.dumps(
            {
                "lastUpdate": "2026-03-18T05:13:29.567317+00:00",
                "totalRuns": 5,
                "healedRuns": 2,
                "escalatedRuns": 1,
                "healingRate": 0.4,
                "escalationRate": 0.2,
                "averageAttempts": 2.0,
                "recentRuns": [{"jobId": "seed-job-1", "issueKey": "QAP-SEED-1"}],
            }
        ),
        encoding="utf-8",
    )
    (output_dir / "healing-rate.json").write_text(
        json.dumps({"schemaVersion": 1, "label": "healing rate", "message": "40.0%", "color": "orange"}),
        encoding="utf-8",
    )


def test_missing_job_store_does_not_republish_sample_metrics(tmp_path):
    generate_metrics = _load_generator().generate_metrics
    output_dir = tmp_path / "metrics"
    _write_seed(output_dir)

    generate_metrics(db_path=tmp_path / "missing.db", output_dir=output_dir)

    dashboard = json.loads((output_dir / "dashboard-data.json").read_text(encoding="utf-8"))
    healing = json.loads((output_dir / "healing-rate.json").read_text(encoding="utf-8"))
    escalation = json.loads((output_dir / "escalation-rate.json").read_text(encoding="utf-8"))
    attempts = json.loads((output_dir / "average-attempts.json").read_text(encoding="utf-8"))

    assert dashboard["totalRuns"] == 0
    assert dashboard["healingRate"] == 0.0
    assert dashboard["recentRuns"] == []
    assert "seed-job" not in json.dumps(dashboard)
    assert "not a measured result" in dashboard["note"]
    assert dashboard["lastUpdate"] != "2026-03-18T05:13:29.567317+00:00"
    assert healing["message"] == "n/a"
    assert escalation["message"] == "n/a"
    assert attempts["message"] == "n/a"
    assert healing["color"] == "lightgrey"


def test_metrics_come_from_job_rows_not_an_existing_file(tmp_path):
    generate_metrics = _load_generator().generate_metrics
    output_dir = tmp_path / "metrics"
    _write_seed(output_dir)
    db_path = tmp_path / "jobs.db"
    result = {
        "executionTrace": {
            "retryCount": 1,
            "attemptState": {
                "finalOutcome": "passed",
                "attempts": [{}, {}],
            },
        }
    }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY,
                issue_key TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                result_json TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO jobs (job_id, issue_key, status, created_at, completed_at, result_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "job-1",
                "QAP-1",
                "succeeded",
                "2026-12-01T00:00:00+00:00",
                "2026-12-01T00:01:00+00:00",
                json.dumps(result),
            ),
        )

    generate_metrics(db_path=db_path, output_dir=output_dir)

    dashboard = json.loads((output_dir / "dashboard-data.json").read_text(encoding="utf-8"))
    healing = json.loads((output_dir / "healing-rate.json").read_text(encoding="utf-8"))
    attempts = json.loads((output_dir / "average-attempts.json").read_text(encoding="utf-8"))

    assert "note" not in dashboard
    assert dashboard["totalRuns"] == 1
    assert dashboard["healedRuns"] == 1
    assert dashboard["healingRate"] == 1.0
    assert dashboard["averageAttempts"] == 2.0
    assert dashboard["recentRuns"][0]["jobId"] == "job-1"
    assert healing == {
        "schemaVersion": 1,
        "label": "healing rate",
        "message": "100.0%",
        "color": "brightgreen",
    }
    assert attempts["message"] == "2.0"
    assert attempts["color"] == "yellow"

"""Run the DAG task callables without Airflow.

The DagBag test skips when Airflow is not installed. These call the same
functions on the seeded sample (and on a warehouse that fails the checks).
"""

import importlib.util
import os
import sqlite3

import pytest

DAG_FILE = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "dags", "ecommerce_pipeline_dag.py")
)


@pytest.fixture(scope="module")
def tasks():
    spec = importlib.util.spec_from_file_location("ecommerce_pipeline_dag", DAG_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_task_callables_run_on_sample_data(tasks, capsys):
    tasks.extract()
    tasks.ingest()
    tasks.transform()
    tasks.data_quality()
    tasks.load()

    out = capsys.readouterr().out
    assert "17 checks, 0 failed, 0 violations" in out
    assert "wrote outputs/insights.md" in out
    insights = os.path.join(tasks.REPO_ROOT, "outputs", "insights.md")
    assert os.path.isfile(insights)


def test_data_quality_fails_when_checks_fail(tasks, tmp_path, capsys):
    db_path = tmp_path / "warehouse.sqlite"
    sqlite3.connect(db_path).close()

    with pytest.raises(RuntimeError, match="Data quality checks failed"):
        tasks.data_quality(str(db_path))

    out = capsys.readouterr().out
    assert "FAIL" in out

"""Load the DagBag and check the ecommerce pipeline DAG.

Airflow is optional. CI installs requirements-dev.txt only, so this module
skips cleanly when the package is absent. tests/test_pipeline_tasks.py runs
the same task callables without Airflow.
"""

import os
import tempfile

# Airflow reads configuration on first import. Point it at a throwaway home
# before that import so parsing the DAG does not write under the user home.
DAGS_FOLDER = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "dags"))
os.environ["AIRFLOW_HOME"] = tempfile.mkdtemp(prefix="ecommerce-airflow-")
os.environ["AIRFLOW__CORE__LOAD_EXAMPLES"] = "false"
os.environ["AIRFLOW__CORE__UNIT_TEST_MODE"] = "true"
os.environ["AIRFLOW__CORE__DAGS_FOLDER"] = DAGS_FOLDER

import pytest  # noqa: E402

airflow = pytest.importorskip(
    "airflow",
    reason="Airflow is optional; install requirements-airflow.txt to run this test",
)

from airflow.models import DagBag  # noqa: E402

DAG_ID = "ecommerce_pipeline"
TASK_ORDER = ["extract", "ingest", "transform", "data_quality", "load"]


@pytest.fixture(scope="module")
def dagbag():
    return DagBag(dag_folder=DAGS_FOLDER, include_examples=False)


def test_dagbag_has_no_import_errors(dagbag):
    assert dagbag.import_errors == {}


def test_ecommerce_pipeline_tasks_order_and_retries(dagbag):
    # Read the parsed DAG from the bag. get_dag() also queries the metadata
    # database, which this test does not initialize.
    assert DAG_ID in dagbag.dags
    dag = dagbag.dags[DAG_ID]
    assert dag.catchup is False
    assert dag.max_active_runs == 1
    assert dag.timetable.summary == "0 0 * * *"

    assert dag.default_args["owner"] == "data-engineering"
    assert dag.default_args["retries"] == 1
    assert dag.default_args["retry_delay"].total_seconds() == 5 * 60

    assert list(dag.task_ids) == TASK_ORDER
    for task in dag.tasks:
        assert task.retries == 1
        assert task.retry_delay.total_seconds() == 5 * 60

    assert dag.get_task("extract").upstream_task_ids == set()
    assert dag.get_task("load").downstream_task_ids == set()
    for upstream, downstream in zip(TASK_ORDER, TASK_ORDER[1:]):
        assert dag.get_task(upstream).downstream_task_ids == {downstream}
        assert upstream in dag.get_task(downstream).upstream_task_ids

    for task_id in TASK_ORDER:
        assert dag.get_task(task_id).python_callable.__name__ == task_id

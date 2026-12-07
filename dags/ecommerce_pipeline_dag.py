"""Daily Airflow DAG for the e-commerce pipeline.

Each task calls the same Python entry points as run_pipeline.py:

    extract -> ingest -> transform -> data_quality -> load

data_quality raises when sql/quality reports any failure, which fails the
task and keeps load from publishing insights on a bad mart.
"""

import os
import sqlite3
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(REPO_ROOT, "src")
for _path in (REPO_ROOT, SRC):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import analysis  # noqa: E402
import generate_data  # noqa: E402
import ingest as ingest_raw  # noqa: E402
import quality  # noqa: E402
import run_pipeline  # noqa: E402


def extract():
    """Write the seeded raw CSVs under data/raw/."""
    generate_data.main()


def ingest():
    """Load those CSVs into the raw_* tables in warehouse.sqlite."""
    ingest_raw.main()


def transform():
    """Build the staging views, then the star-schema marts."""
    conn = sqlite3.connect(run_pipeline.DB_PATH)
    try:
        run_pipeline.run_sql_dir(conn, "staging")
        run_pipeline.run_sql_dir(conn, "marts")
    finally:
        conn.close()


def data_quality(db_path=None):
    """Run the mart checks and fail the task when any of them fail."""
    status = quality.main(db_path)
    if status != 0:
        raise RuntimeError(
            "Data quality checks failed. Refusing to load analysis outputs."
        )


def load():
    """Publish outputs/insights.md and the SVG charts from the marts."""
    analysis.main()


def build_dag():
    from datetime import datetime, timedelta, timezone

    from airflow import DAG
    from airflow.operators.python import PythonOperator

    default_args = {
        "owner": "data-engineering",
        "depends_on_past": False,
        "email_on_failure": False,
        "email_on_retry": False,
        "retries": 1,
        "retry_delay": timedelta(minutes=5),
    }

    with DAG(
        dag_id="ecommerce_pipeline",
        description=(
            "Daily e-commerce ELT: extract, ingest, transform, "
            "quality checks, then load."
        ),
        default_args=default_args,
        schedule="@daily",
        start_date=datetime(2024, 1, 1, tzinfo=timezone.utc),
        catchup=False,
        max_active_runs=1,
        tags=["ecommerce", "elt"],
    ) as dag:
        extract_task = PythonOperator(task_id="extract", python_callable=extract)
        ingest_task = PythonOperator(task_id="ingest", python_callable=ingest)
        transform_task = PythonOperator(task_id="transform", python_callable=transform)
        quality_task = PythonOperator(
            task_id="data_quality", python_callable=data_quality
        )
        load_task = PythonOperator(task_id="load", python_callable=load)

        extract_task >> ingest_task >> transform_task >> quality_task >> load_task

    return dag


try:
    import airflow  # noqa: F401
except ImportError:
    dag = None
else:
    dag = build_dag()

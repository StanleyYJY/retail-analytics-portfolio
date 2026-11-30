"""Daily run of the retail analytics pipeline, as an Airflow DAG.

Same steps as run_all.sh, with a gate in the middle:
  download_data -> data_contract -> dbt_run_staging -> dbt_run_marts
  -> dbt_test_schema -> dbt_test_reconciliation -> quality_gate
  -> churn_backtest, month_end_forecast

The analyses read the marts, so they run only if every dbt test passed. Each task calls the
project's own virtualenv (.venv/bin), so run `uv sync` in the repo before the first run.

Idempotency: every task rebuilds its output in full (dbt tables are replaced, reports are
rewritten), so a retry or a rerun of the same day gives the same result. The data-contract
report is kept per run under data/runs/<logical date>/.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
import os
from pathlib import Path

from airflow.providers.standard.operators.bash import BashOperator
from airflow.providers.standard.operators.empty import EmptyOperator
from airflow.sdk import DAG

# Repo root. Set RETAIL_ANALYTICS_HOME when the DAG file is deployed outside the repo.
ROOT = Path(os.environ.get("RETAIL_ANALYTICS_HOME", Path(__file__).resolve().parents[2]))
PYTHON = ".venv/bin/python -I"
DBT = "../.venv/bin/dbt"

log = logging.getLogger(__name__)


def notify_failure(context) -> None:
    """Failure callback stub. Replace the log line with a pager, chat or email call."""
    ti = context.get("task_instance") or context.get("ti")
    log.error(
        "task failed: dag=%s task=%s run=%s try=%s",
        getattr(ti, "dag_id", "?"), getattr(ti, "task_id", "?"),
        getattr(ti, "run_id", "?"), getattr(ti, "try_number", "?"),
    )


default_args = {
    "owner": "analytics",
    "retries": 2,
    "retry_delay": timedelta(minutes=5),
    "execution_timeout": timedelta(minutes=15),
    "on_failure_callback": notify_failure,
}

with DAG(
    dag_id="retail_analytics_daily",
    description="Data contract, dbt build and tests, then churn backtest and month-end forecast.",
    schedule="0 6 * * *",
    start_date=datetime(2024, 1, 1),
    catchup=False,
    max_active_runs=1,
    dagrun_timeout=timedelta(hours=1),
    default_args=default_args,
    tags=["retail", "dbt", "duckdb"],
) as dag:
    # Skips the download when data/raw/online_retail_ii.parquet is already there.
    download_data = BashOperator(
        task_id="download_data",
        bash_command=f"{PYTHON} scripts/download_data.py",
        cwd=str(ROOT),
        execution_timeout=timedelta(minutes=20),
    )

    # 16 checks on the raw file. Exits non-zero on any FAIL, which stops the run here.
    data_contract = BashOperator(
        task_id="data_contract",
        bash_command=(
            "set -o pipefail; mkdir -p data/runs/{{ ds }} && "
            f"{PYTHON} scripts/data_contract.py | tee data/runs/{{{{ ds }}}}/data_contract.txt"
        ),
        cwd=str(ROOT),
    )

    dbt_run_staging = BashOperator(
        task_id="dbt_run_staging",
        bash_command=f"{DBT} run --select staging --profiles-dir .",
        cwd=str(ROOT / "dbt_project"),
    )

    dbt_run_marts = BashOperator(
        task_id="dbt_run_marts",
        bash_command=f"{DBT} run --select marts --profiles-dir .",
        cwd=str(ROOT / "dbt_project"),
    )

    # Keys, not-null and relationship tests from models/marts/schema.yml.
    dbt_test_schema = BashOperator(
        task_id="dbt_test_schema",
        bash_command=f"{DBT} test --select test_type:generic --profiles-dir .",
        cwd=str(ROOT / "dbt_project"),
    )

    # Singular tests in dbt_project/tests: every mart must tie back to the order lines.
    dbt_test_reconciliation = BashOperator(
        task_id="dbt_test_reconciliation",
        bash_command=f"{DBT} test --select test_type:singular --profiles-dir .",
        cwd=str(ROOT / "dbt_project"),
    )

    # Runs only when everything upstream succeeded (default trigger rule).
    quality_gate = EmptyOperator(task_id="quality_gate")

    churn_backtest = BashOperator(
        task_id="churn_backtest",
        bash_command=f"{PYTHON} analysis/churn_backtest.py",
        cwd=str(ROOT),
        execution_timeout=timedelta(minutes=30),
    )

    month_end_forecast = BashOperator(
        task_id="month_end_forecast",
        bash_command=f"{PYTHON} analysis/month_end_forecast.py",
        cwd=str(ROOT),
        execution_timeout=timedelta(minutes=30),
    )

    # The dbt steps run one after another: DuckDB allows one writer on the warehouse file.
    (
        download_data >> data_contract >> dbt_run_staging >> dbt_run_marts
        >> dbt_test_schema >> dbt_test_reconciliation >> quality_gate
        >> [churn_backtest, month_end_forecast]
    )

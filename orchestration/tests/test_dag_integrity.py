"""DAG integrity checks. Skipped when Airflow is not installed (it is an optional group)."""
from pathlib import Path

import pytest

pytest.importorskip("airflow")

from airflow.dag_processing.dagbag import DagBag  # noqa: E402

DAGS = Path(__file__).resolve().parents[1] / "dags"
DAG_ID = "retail_analytics_daily"

EXPECTED_EDGES = {
    ("download_data", "data_contract"),
    ("data_contract", "dbt_run_staging"),
    ("dbt_run_staging", "dbt_run_marts"),
    ("dbt_run_marts", "dbt_test_schema"),
    ("dbt_test_schema", "dbt_test_reconciliation"),
    ("dbt_test_reconciliation", "quality_gate"),
    ("quality_gate", "churn_backtest"),
    ("quality_gate", "month_end_forecast"),
}
EXPECTED_TASKS = {t for edge in EXPECTED_EDGES for t in edge}


@pytest.fixture(scope="module")
def dagbag():
    return DagBag(dag_folder=str(DAGS))


@pytest.fixture(scope="module")
def dag(dagbag):
    return dagbag.dags[DAG_ID]


def test_imports_without_errors(dagbag):
    assert dagbag.import_errors == {}
    assert list(dagbag.dags) == [DAG_ID]


def test_no_cycles(dag):
    # Kahn's algorithm: a graph is acyclic if every task can be removed in topological order.
    indegree = {t.task_id: len(t.upstream_task_ids) for t in dag.tasks}
    ready = [t for t, n in indegree.items() if n == 0]
    seen = 0
    while ready:
        task_id = ready.pop()
        seen += 1
        for down in dag.get_task(task_id).downstream_task_ids:
            indegree[down] -= 1
            if indegree[down] == 0:
                ready.append(down)
    assert seen == len(dag.tasks)


def test_task_ids(dag):
    assert {t.task_id for t in dag.tasks} == EXPECTED_TASKS


def test_dependency_edges(dag):
    edges = {(t.task_id, d) for t in dag.tasks for d in t.downstream_task_ids}
    assert edges == EXPECTED_EDGES


def test_analyses_sit_behind_the_gate(dag):
    for task_id in ("churn_backtest", "month_end_forecast"):
        task = dag.get_task(task_id)
        assert task.upstream_task_ids == {"quality_gate"}
        assert task.trigger_rule == "all_success"
    assert dag.get_task("quality_gate").trigger_rule == "all_success"


def test_every_task_has_retries_and_timeout(dag):
    for task in dag.tasks:
        assert task.retries >= 1, task.task_id
        assert task.retry_delay.total_seconds() > 0, task.task_id
        assert task.execution_timeout is not None, task.task_id
        assert task.on_failure_callback, task.task_id


def test_dag_settings(dag):
    assert dag.catchup is False
    assert dag.max_active_runs == 1
    assert dag.schedule is not None

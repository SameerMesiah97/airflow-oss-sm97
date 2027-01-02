#
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
from __future__ import annotations

import contextlib
import ssl
import threading
import types
from pathlib import Path
from unittest import mock
from uuid import UUID

import pytest
from celery import Celery, Task
from celery.app.task import Context
from celery.result import AsyncResult
from celery.signals import worker_ready

from airflow.executors.base_executor import BaseExecutor
from airflow.models.taskinstance import TaskInstanceKey
from airflow.providers.celery.executors import celery_executor_utils, default_celery
from airflow.providers.common.compat.sdk import conf

from tests_common.test_utils.config import conf_vars
from tests_common.test_utils.version_compat import (
    AIRFLOW_V_3_0_PLUS,
    AIRFLOW_V_3_1_9_PLUS,
    AIRFLOW_V_3_2_PLUS,
    AIRFLOW_V_3_3_PLUS,
)

if AIRFLOW_V_3_0_PLUS:
    from airflow.executors import workloads
if AIRFLOW_V_3_2_PLUS:
    from airflow.executors.base_executor import ExecutorConf

pytestmark = pytest.mark.db_test


def _has_external_executor_id_field() -> bool:
    try:
        from airflow.executors.workloads.task import TaskInstanceDTO

        return "external_executor_id" in TaskInstanceDTO.model_fields
    except (ImportError, AttributeError):
        return False


@pytest.fixture
def execute_task_workload_json() -> str:
    """A serialized ExecuteTask workload usable by execute_workload tests."""
    from airflow.executors import workloads

    workload = workloads.ExecuteTask(
        ti=workloads.TaskInstance(
            id=UUID("00000000-0000-0000-0000-000000000001"),
            dag_version_id=UUID("00000000-0000-0000-0000-000000000002"),
            task_id="test_task",
            dag_id="test_dag",
            run_id="test_run",
            try_number=1,
            map_index=-1,
            pool_slots=1,
            queue="default",
            priority_weight=1,
        ),
        dag_rel_path=Path("test_dag.py"),
        bundle_info=workloads.BundleInfo(name="test-bundle", version=None),
        token="test-token",
        log_path="test.log",
    )
    return workload.model_dump_json()


@pytest.fixture
def mock_celery_app():
    """Patch celery_executor_utils.app with a worker whose current_task id is fixed."""
    mock_current_task = mock.MagicMock(spec=Task)
    mock_current_task.request.id = "test-celery-task-id"
    mock_app = mock.MagicMock(spec=Celery)
    mock_app.current_task = mock_current_task
    with mock.patch.object(celery_executor_utils, "app", mock_app):
        yield mock_app


@pytest.mark.skipif(AIRFLOW_V_3_0_PLUS, reason="Airflow 3 doesn't have execute_command anymore")
@pytest.mark.parametrize(
    ("command", "raise_exception"),
    [
        pytest.param(["true"], True, id="wrong-command"),
        pytest.param(["airflow", "tasks"], True, id="incomplete-command"),
        pytest.param(["airflow", "tasks", "run"], False, id="complete-command"),
    ],
)
def test_command_validation(command, raise_exception):
    """Check that we validate _on the receiving_ side, not just sending side"""
    expected_context = contextlib.nullcontext()
    if raise_exception:
        expected_context = pytest.raises(
            ValueError, match=r'The command must start with \["airflow", "tasks", "run"\]\.'
        )

    with (
        mock.patch(
            "airflow.providers.celery.executors.celery_executor_utils._execute_in_subprocess",
            autospec=True,
        ) as mock_subproc,
        mock.patch(
            "airflow.providers.celery.executors.celery_executor_utils._execute_in_fork", autospec=True
        ) as mock_fork,
        mock.patch("celery.app.task.Task.request", spec=Context) as mock_task,
    ):
        mock_task.id = "abcdef-124215-abcdef"
        with expected_context:
            celery_executor_utils.execute_command(command)
        if raise_exception:
            mock_subproc.assert_not_called()
            mock_fork.assert_not_called()
        else:
            # One of these should be called.
            assert mock_subproc.call_args == ((command, "abcdef-124215-abcdef"),) or mock_fork.call_args == (
                (command, "abcdef-124215-abcdef"),
            )


def test_operation_timeout_config():
    assert celery_executor_utils.OPERATION_TIMEOUT == 1


def test_bulk_state_fetcher_reads_failed_task_state_from_db_backend(tmp_path):
    db_app = Celery("test_db_backend", broker="memory://", backend=f"db+sqlite:///{tmp_path}/results.db")
    db_app.backend.mark_as_failure("failed-task", ValueError("fail"))
    db_app.backend.mark_as_done("succeeded-task", None)

    fetcher = celery_executor_utils.BulkStateFetcher(1, celery_app=db_app)
    result = fetcher.get_many(
        [db_app.AsyncResult(task_id) for task_id in ("failed-task", "succeeded-task", "unknown-task")]
    )

    assert result == {
        "failed-task": ("FAILURE", None),
        "succeeded-task": ("SUCCESS", None),
        "unknown-task": ("PENDING", None),
    }


@pytest.mark.skipif(
    not _has_external_executor_id_field(),
    reason="TaskInstanceDTO.external_executor_id not available in this airflow-core version",
)
def test_send_workload_uses_external_executor_id_as_celery_task_id():
    """Pre-assigned external_executor_id is passed as task_id to apply_async()."""
    from airflow.executors.workloads.task import TaskInstanceDTO

    pre_assigned_id = "pre-assigned-uuid-for-celery"
    ti_dto = TaskInstanceDTO(
        id="00000000-0000-0000-0000-000000000001",
        dag_version_id="00000000-0000-0000-0000-000000000002",
        task_id="test_task",
        dag_id="test_dag",
        run_id="test_run",
        try_number=1,
        map_index=-1,
        pool_slots=1,
        queue="default",
        priority_weight=1,
        external_executor_id=pre_assigned_id,
    )
    key = TaskInstanceKey(
        dag_id="test_dag", task_id="test_task", run_id="test_run", map_index=-1, try_number=1
    )

    mock_result = mock.Mock(spec=AsyncResult, task_id=pre_assigned_id)
    mock_celery_task = mock.Mock(spec=Task)
    mock_celery_task.apply_async.return_value = mock_result

    mock_app = mock.Mock(spec=Celery)
    mock_app.tasks = {"execute_workload": mock_celery_task}

    from airflow.executors.workloads import ExecuteTask

    workload = mock.Mock(spec=ExecuteTask)
    workload.ti = ti_dto
    workload.model_dump_json.return_value = "{}"

    with mock.patch(
        "airflow.providers.celery.executors.celery_executor_utils.create_celery_app",
        return_value=mock_app,
        autospec=True,
    ):
        result_key, _, result = celery_executor_utils.send_workload_to_executor(
            (key, workload, "default", None)
        )

    mock_celery_task.apply_async.assert_called_once_with(
        args=("{}",), queue="default", task_id=pre_assigned_id
    )
    assert result.task_id == pre_assigned_id


@pytest.mark.parametrize("team_name", [None, "team-a"])
def test_get_celery_app_for_workload_reuses_cache_for_same_team(team_name):
    first_app = mock.Mock(spec=Celery)
    second_app = mock.Mock(spec=Celery)

    with mock.patch(
        "airflow.providers.celery.executors.celery_executor_utils.create_celery_app",
        side_effect=[first_app, second_app],
        autospec=True,
    ) as mock_create_celery_app:
        assert celery_executor_utils._get_celery_app_for_workload(team_name) is first_app
        assert celery_executor_utils._get_celery_app_for_workload(team_name) is first_app

    mock_create_celery_app.assert_called_once()


def test_get_celery_app_for_workload_keeps_cache_team_scoped():
    team_a_app = mock.Mock(spec=Celery)
    team_b_app = mock.Mock(spec=Celery)

    with mock.patch(
        "airflow.providers.celery.executors.celery_executor_utils.create_celery_app",
        side_effect=[team_a_app, team_b_app],
        autospec=True,
    ) as mock_create_celery_app:
        assert celery_executor_utils._get_celery_app_for_workload("team-a") is team_a_app
        assert celery_executor_utils._get_celery_app_for_workload("team-b") is team_b_app

    assert mock_create_celery_app.call_count == 2


def test_send_workload_reuses_celery_app_for_same_team():
    """Publishing multiple workloads for the same team reuses the cached Celery app."""
    key = TaskInstanceKey(
        dag_id="test_dag", task_id="test_task", run_id="test_run", map_index=-1, try_number=1
    )
    mock_result = mock.Mock(spec=AsyncResult, task_id="mock-task-id")
    mock_celery_task = mock.Mock(spec=Task)
    mock_celery_task.apply_async.return_value = mock_result
    mock_app = mock.Mock(spec=Celery)
    task_name = "execute_workload" if AIRFLOW_V_3_0_PLUS else "execute_command"
    mock_app.tasks = {task_name: mock_celery_task}

    if AIRFLOW_V_3_0_PLUS:
        workload = mock.Mock(spec=workloads.ExecuteTask)
        workload.ti = mock.Mock(spec=["external_executor_id"], external_executor_id=None)
        workload.model_dump_json.return_value = "{}"
    else:
        workload = ["airflow", "tasks", "run", "test_dag", "test_task", "test_run"]

    with mock.patch(
        "airflow.providers.celery.executors.celery_executor_utils.create_celery_app",
        return_value=mock_app,
        autospec=True,
    ) as mock_create_celery_app:
        celery_executor_utils.send_workload_to_executor((key, workload, "default", "team-a"))
        celery_executor_utils.send_workload_to_executor((key, workload, "default", "team-a"))

    mock_create_celery_app.assert_called_once()
    assert mock_celery_task.apply_async.call_count == 2


def test_send_workload_keeps_celery_app_cache_team_scoped():
    """Different teams get distinct cached Celery app instances in the publisher process."""
    key = TaskInstanceKey(
        dag_id="test_dag", task_id="test_task", run_id="test_run", map_index=-1, try_number=1
    )
    mock_result = mock.Mock(spec=AsyncResult, task_id="mock-task-id")
    team_a_task = mock.Mock(spec=Task)
    team_a_task.apply_async.return_value = mock_result
    team_b_task = mock.Mock(spec=Task)
    team_b_task.apply_async.return_value = mock_result
    task_name = "execute_workload" if AIRFLOW_V_3_0_PLUS else "execute_command"
    team_a_app = mock.Mock(spec=Celery, tasks={task_name: team_a_task})
    team_b_app = mock.Mock(spec=Celery, tasks={task_name: team_b_task})

    if AIRFLOW_V_3_0_PLUS:
        workload = mock.Mock(spec=workloads.ExecuteTask)
        workload.ti = mock.Mock(spec=["external_executor_id"], external_executor_id=None)
        workload.model_dump_json.return_value = "{}"
    else:
        workload = ["airflow", "tasks", "run", "test_dag", "test_task", "test_run"]

    with mock.patch(
        "airflow.providers.celery.executors.celery_executor_utils.create_celery_app",
        side_effect=[team_a_app, team_b_app],
        autospec=True,
    ) as mock_create_celery_app:
        celery_executor_utils.send_workload_to_executor((key, workload, "default", "team-a"))
        celery_executor_utils.send_workload_to_executor((key, workload, "default", "team-b"))

    assert mock_create_celery_app.call_count == 2
    team_a_task.apply_async.assert_called_once()
    team_b_task.apply_async.assert_called_once()


@pytest.mark.skipif(not AIRFLOW_V_3_0_PLUS, reason="execute_workload is only used for Airflow 3+")
@pytest.mark.skipif(AIRFLOW_V_3_3_PLUS, reason="pre-3.3 compatibility path only applies before Airflow 3.3")
def test_execute_workload_runs_execute_task_before_airflow_3_3(execute_task_workload_json, mock_celery_app):
    """execute_workload routes serialized ExecuteTask payloads to supervise on Airflow 3.0-3.2."""
    with mock.patch("airflow.sdk.execution_time.supervisor.supervise", autospec=True) as mock_supervise:
        celery_executor_utils.execute_workload.__wrapped__(execute_task_workload_json)

    mock_supervise.assert_called_once()
    assert mock_supervise.call_args.kwargs["ti"].task_id == "test_task"
    assert str(mock_supervise.call_args.kwargs["dag_rel_path"]) == "test_dag.py"
    assert mock_supervise.call_args.kwargs["token"] == "test-token"
    assert mock_supervise.call_args.kwargs["log_path"] == "test.log"


@pytest.mark.skipif(not AIRFLOW_V_3_2_PLUS, reason="ExecuteCallback requires Airflow 3.2+")
@pytest.mark.parametrize(
    ("callback_result", "expected_error"),
    [
        pytest.param((True, None), None, id="callback-succeeds"),
        pytest.param((False, "Callback failed"), "Callback failed", id="callback-fails"),
    ],
)
def test_execute_workload_runs_execute_callback_before_airflow_3_3(
    mock_celery_app, monkeypatch, callback_result, expected_error
):
    """The pre-3.3 fallback executes ExecuteCallback with the Airflow 3.2 callback helper."""
    from airflow.executors import workloads
    from airflow.executors.workloads.callback import CallbackDTO

    workload = workloads.ExecuteCallback(
        callback=CallbackDTO(
            id="00000000-0000-0000-0000-000000000003",
            fetch_method=workloads.CallbackFetchMethod.IMPORT_PATH,
            data={"path": "tests.callbacks.test_callback", "kwargs": {}},
        ),
        dag_rel_path=Path("test_dag.py"),
        bundle_info=workloads.BundleInfo(name="test-bundle", version=None),
        token="test-token",
        log_path="callback.log",
    )
    monkeypatch.setattr(celery_executor_utils, "AIRFLOW_V_3_3_PLUS", False)
    with mock.patch(
        "airflow.executors.workloads.callback.execute_callback_workload",
        create=True,
        new=mock.create_autospec(lambda callback, log: None, return_value=callback_result),
    ) as mock_execute_callback:
        execute = celery_executor_utils.execute_workload.__wrapped__
        if expected_error:
            with pytest.raises(RuntimeError, match=expected_error):
                execute(workload.model_dump_json())
        else:
            execute(workload.model_dump_json())

    mock_execute_callback.assert_called_once_with(workload.callback, celery_executor_utils.log)


@pytest.mark.skipif(not AIRFLOW_V_3_0_PLUS, reason="execute_workload is only used for Airflow 3+")
@pytest.mark.skipif(AIRFLOW_V_3_3_PLUS, reason="pre-3.3 compatibility path only applies before Airflow 3.3")
@pytest.mark.parametrize(
    ("config_overrides", "expected"),
    [
        pytest.param({}, False, id="unset-defaults-to-false"),
        pytest.param({("logging", "task_logs_to_stdout"): "True"}, True, id="global-fallback"),
        pytest.param({("celery", "task_logs_to_stdout"): "True"}, True, id="celery-override-only"),
        pytest.param(
            {("logging", "task_logs_to_stdout"): "True", ("celery", "task_logs_to_stdout"): "False"},
            False,
            id="celery-overrides-global",
        ),
    ],
)
def test_execute_workload_forwards_task_logs_to_stdout_before_airflow_3_3(
    execute_task_workload_json, mock_celery_app, config_overrides, expected
):
    """Before Airflow 3.3, supervise() receives the resolved [celery]/[logging] task_logs_to_stdout value."""
    with (
        conf_vars(config_overrides),
        mock.patch("airflow.sdk.execution_time.supervisor.supervise", autospec=True) as mock_supervise,
    ):
        celery_executor_utils.execute_workload.__wrapped__(execute_task_workload_json)

    assert mock_supervise.call_args.kwargs["subprocess_logs_to_stdout"] is expected


@pytest.mark.skipif(not AIRFLOW_V_3_3_PLUS, reason="3.3+ path uses BaseExecutor.run_workload")
@pytest.mark.parametrize(
    ("config_overrides", "expected"),
    [
        pytest.param({}, False, id="unset-defaults-to-false"),
        pytest.param({("logging", "task_logs_to_stdout"): "True"}, True, id="global-fallback"),
        pytest.param({("celery", "task_logs_to_stdout"): "True"}, True, id="celery-override-only"),
        pytest.param({("celery", "task_logs_to_stdout"): "False"}, False, id="celery-override-false"),
        pytest.param(
            {("logging", "task_logs_to_stdout"): "True", ("celery", "task_logs_to_stdout"): "False"},
            False,
            id="celery-overrides-global",
        ),
    ],
)
def test_execute_workload_forwards_task_logs_to_stdout_on_airflow_3_3_plus(
    execute_task_workload_json, mock_celery_app, config_overrides, expected
):
    """On Airflow 3.3+, run_workload() receives the resolved [celery]/[logging] task_logs_to_stdout
    value, since older 3.3.x releases predate core's own [logging] fallback in run_workload().
    """
    with (
        conf_vars(config_overrides),
        mock.patch(
            "airflow.executors.base_executor.BaseExecutor.run_workload", autospec=True
        ) as mock_run_workload,
    ):
        celery_executor_utils.execute_workload.__wrapped__(execute_task_workload_json)

    assert mock_run_workload.call_args.kwargs["subprocess_logs_to_stdout"] is expected


@pytest.mark.skipif(not AIRFLOW_V_3_3_PLUS, reason="3.3+ path uses BaseExecutor.run_workload")
def test_execute_workload_runs_base_executor_workload_on_airflow_3_3_plus(
    execute_task_workload_json, mock_celery_app
):
    """execute_workload routes serialized ExecuteTask payloads to BaseExecutor on Airflow 3.3+."""
    with mock.patch(
        "airflow.executors.base_executor.BaseExecutor.run_workload", autospec=True
    ) as mock_run_workload:
        celery_executor_utils.execute_workload.__wrapped__(execute_task_workload_json)

    mock_run_workload.assert_called_once()
    decoded_workload = mock_run_workload.call_args.args[0]
    assert decoded_workload.ti.task_id == "test_task"
    assert str(decoded_workload.dag_rel_path) == "test_dag.py"
    assert decoded_workload.token == "test-token"
    assert decoded_workload.log_path == "test.log"


@pytest.mark.skipif(not AIRFLOW_V_3_1_9_PLUS, reason="TaskAlreadyRunningError requires Airflow 3.1.9+")
@pytest.mark.skipif(
    not hasattr(BaseExecutor, "run_workload"),
    reason="BaseExecutor.run_workload not available in this Airflow version",
)
def test_execute_workload_ignores_already_running_task():
    """Test that execute_workload raises Celery Ignore when task is already running."""
    import importlib

    from celery.exceptions import Ignore

    from airflow.sdk.exceptions import TaskAlreadyRunningError

    importlib.reload(celery_executor_utils)
    execute_workload_unwrapped = celery_executor_utils.execute_workload.__wrapped__

    mock_current_task = mock.MagicMock(spec=Task)
    mock_current_task.request.id = "test-celery-task-id"
    mock_app = mock.MagicMock(spec=Celery)
    mock_app.current_task = mock_current_task

    with (
        mock.patch(
            "airflow.executors.base_executor.BaseExecutor.run_workload", autospec=True
        ) as mock_run_workload,
        mock.patch.object(celery_executor_utils, "app", mock_app),
    ):
        mock_run_workload.side_effect = TaskAlreadyRunningError("Task already running")

        workload_json = """
        {
            "type": "ExecuteTask",
            "token": "test-token",
            "dag_rel_path": "test_dag.py",
            "bundle_info": {"name": "test-bundle", "version": null},
            "log_path": "test.log",
            "ti": {
                "id": "019bdec0-d353-7b68-abe0-5ac20fa75ad0",
                "dag_version_id": "019bdead-fdcd-78ab-a9f2-aba3b80fded2",
                "task_id": "test_task",
                "dag_id": "test_dag",
                "run_id": "test_run",
                "try_number": 1,
                "map_index": -1,
                "pool_slots": 1,
                "queue": "default",
                "priority_weight": 1
            }
        }
        """
        with pytest.raises(Ignore):
            execute_workload_unwrapped(workload_json)


class TestCreateCeleryAppTeamIsolation:
    """Tests for create_celery_app() multi-team config isolation."""

    @pytest.mark.skipif(not AIRFLOW_V_3_2_PLUS, reason="ExecutorConf requires Airflow 3.2+")
    def test_custom_celery_config_options_applied(self):
        """User-provided celery_config_options (non-default) should be merged into team config."""
        custom_config = {"worker_concurrency": 42, "broker_url": "redis://custom:6379/0"}
        custom_path = "my_custom_module.CELERY_CONFIG"

        team_conf = ExecutorConf(team_name="team_alpha")
        original_get = team_conf.get

        def mock_get(section, key, **kwargs):
            if section == "celery" and key == "celery_config_options":
                return custom_path
            return original_get(section, key, **kwargs)

        mock_module = types.SimpleNamespace(CELERY_CONFIG=custom_config)

        with (
            mock.patch.object(team_conf, "get", side_effect=mock_get, autospec=True),
            mock.patch.object(
                celery_executor_utils, "import_module", return_value=mock_module, autospec=True
            ),
        ):
            celery_app = celery_executor_utils.create_celery_app(team_conf)
            assert celery_app.conf.worker_concurrency == 42
            assert celery_app.conf.broker_url == "redis://custom:6379/0"

    def test_default_celery_config_options_skipped_via_identity_check(self):
        """When celery_config_options resolves to DEFAULT_CELERY_CONFIG (same object),
        it must be skipped — re-applying it would overwrite team-specific config
        since DEFAULT_CELERY_CONFIG is built from global conf."""
        original_get = conf.get
        # Path just needs a dot for rpartition and attr name matching DEFAULT_CELERY_CONFIG.
        # import_module is mocked to return default_celery module regardless of path.
        celery_config_path = "any.module.DEFAULT_CELERY_CONFIG"

        def mock_get(section, key, **kwargs):
            if section == "celery" and key == "celery_config_options":
                return celery_config_path
            return original_get(section, key, **kwargs)

        with (
            mock.patch.object(conf, "get", side_effect=mock_get, autospec=True),
            mock.patch.object(celery_executor_utils, "import_module", autospec=True) as mock_import,
        ):
            mock_import.return_value = default_celery
            celery_app = celery_executor_utils.create_celery_app(conf)
            # import_module called (path is non-None), but override skipped (same object)
            mock_import.assert_called_once()
            default_config = default_celery.get_default_celery_config(conf)
            assert celery_app.conf.broker_url == default_config["broker_url"]

    def test_celery_config_options_failover_drops_amqp_server_hostname(self):
        """A module built from DEFAULT_CELERY_CONFIG keeps its broker_use_ssl but may list several brokers."""
        custom_config = {
            "broker_url": "amqps://guest:guest@rabbitmq-1:5671//;amqps://guest:guest@rabbitmq-2:5671//",
            "broker_use_ssl": {"cert_reqs": ssl.CERT_REQUIRED, "server_hostname": None},
        }
        original_get = conf.get

        def mock_get(section, key, **kwargs):
            if section == "celery" and key == "celery_config_options":
                return "my_custom_module.CELERY_CONFIG"
            return original_get(section, key, **kwargs)

        with (
            mock.patch.object(conf, "get", autospec=True, side_effect=mock_get),
            mock.patch.object(
                celery_executor_utils,
                "import_module",
                autospec=True,
                return_value=types.SimpleNamespace(CELERY_CONFIG=custom_config),
            ),
        ):
            celery_app = celery_executor_utils.create_celery_app(conf)

        assert celery_app.conf.broker_use_ssl == {"cert_reqs": ssl.CERT_REQUIRED}

    def test_module_level_app_drops_amqp_server_hostname_for_failover(self):
        custom_config = {
            "broker_url": "amqps://guest:guest@rabbitmq-1:5671//;amqps://guest:guest@rabbitmq-2:5671//",
            "broker_use_ssl": {"cert_reqs": ssl.CERT_REQUIRED, "server_hostname": None},
        }

        with mock.patch.object(
            celery_executor_utils, "get_celery_configuration", autospec=True, return_value=custom_config
        ):
            celery_app = celery_executor_utils._get_celery_app()

        assert celery_app.conf.broker_use_ssl == {"cert_reqs": ssl.CERT_REQUIRED}

    @pytest.mark.skipif(not AIRFLOW_V_3_2_PLUS, reason="ExecutorConf requires Airflow 3.2+")
    def test_team_specific_broker_not_overwritten(self):
        """Team-specific BROKER_URL set via ExecutorConf must survive create_celery_app()."""
        team_conf = ExecutorConf(team_name="team_alpha")

        original_get = team_conf.get

        def mock_team_get(section, key, **kwargs):
            if section == "celery" and key == "BROKER_URL":
                return "amqps://team-alpha-rabbit:5671//"
            return original_get(section, key, **kwargs)

        with mock.patch.object(team_conf, "get", side_effect=mock_team_get, autospec=True):
            celery_app = celery_executor_utils.create_celery_app(team_conf)
            assert celery_app.conf.broker_url == "amqps://team-alpha-rabbit:5671//"

    @pytest.mark.skipif(not AIRFLOW_V_3_2_PLUS, reason="ExecutorConf requires Airflow 3.2+")
    def test_team_app_name_includes_team_name(self):
        """Each team gets a unique Celery app name for broker isolation."""
        team_conf = ExecutorConf(team_name="team_beta")
        celery_app = celery_executor_utils.create_celery_app(team_conf)
        assert "team_beta" in celery_app.main


@mock.patch("airflow.providers.celery.executors.celery_executor_utils.gc", autospec=True)
def test_gc_stays_frozen_after_worker_ready(mock_gc):
    """Pool processes forked after the worker is ready (replacements, autoscaling) must inherit frozen objects too."""
    celery_executor_utils.on_celery_import_modules()
    worker_ready.send(sender=None)

    mock_gc.freeze.assert_called_once_with()
    mock_gc.unfreeze.assert_not_called()


@pytest.mark.parametrize(
    ("environment", "expected"),
    [("default", False), ("gevent", True), ("eventlet", True)],
)
def test_shares_process_with_other_workloads_by_environment(environment, expected, mocker):
    mocker.patch.object(celery_executor_utils, "detect_environment", autospec=True, return_value=environment)
    assert celery_executor_utils._shares_process_with_other_workloads() is expected


def test_shares_process_with_other_workloads_in_thread_pool():
    results = []
    thread = threading.Thread(
        target=lambda: results.append(celery_executor_utils._shares_process_with_other_workloads())
    )
    thread.start()
    thread.join()
    assert results == [True]


@pytest.mark.skipif(not AIRFLOW_V_3_3_PLUS, reason="TestConnection workload requires Airflow 3.3+")
@pytest.mark.parametrize("shared", [True, False])
def test_execute_workload_rejects_connection_test_in_shared_process(
    connection_test_workload, mock_celery_app, shared, mocker
):
    workload = connection_test_workload
    mocker.patch.object(
        celery_executor_utils, "_shares_process_with_other_workloads", autospec=True, return_value=shared
    )
    run_workload = mocker.patch.object(BaseExecutor, "run_workload", autospec=True)
    client = mocker.patch("airflow.sdk.api.client.Client", autospec=True)
    update_state = mocker.Mock(spec=[])
    client.return_value.connection_tests = mocker.Mock(spec=["update_state"], update_state=update_state)

    celery_executor_utils.execute_workload.__wrapped__(workload.model_dump_json())

    if shared:
        run_workload.assert_not_called()
        update_state.assert_called_once_with(workload.connection_test_id, "failed", mock.ANY)
        assert "not supported" in update_state.call_args.args[2]
    else:
        run_workload.assert_called_once()
        update_state.assert_not_called()


@pytest.mark.skipif(not AIRFLOW_V_3_3_PLUS, reason="TestConnection workload requires Airflow 3.3+")
def test_execute_workload_runs_tasks_in_shared_process(execute_task_workload_json, mock_celery_app, mocker):
    mocker.patch.object(
        celery_executor_utils, "_shares_process_with_other_workloads", autospec=True, return_value=True
    )
    run_workload = mocker.patch.object(BaseExecutor, "run_workload", autospec=True)

    celery_executor_utils.execute_workload.__wrapped__(execute_task_workload_json)

    run_workload.assert_called_once()

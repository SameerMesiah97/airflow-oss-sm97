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

from uuid import uuid4

import pytest

from airflow.providers.celery.executors import celery_executor_utils

from tests_common.test_utils.version_compat import (
    AIRFLOW_V_3_0_PLUS,
    AIRFLOW_V_3_3_PLUS,
)

if AIRFLOW_V_3_0_PLUS:
    from airflow.executors import workloads


@pytest.fixture(autouse=True)
def clear_cached_workload_celery_apps():
    celery_executor_utils._get_celery_app_for_workload.cache_clear()
    yield
    celery_executor_utils._get_celery_app_for_workload.cache_clear()


@pytest.fixture
def connection_test_workload():
    if not AIRFLOW_V_3_3_PLUS:
        pytest.skip("TestConnection workload requires Airflow 3.3+")
    return workloads.TestConnection(
        connection_test_id=uuid4(),
        connection_id="my_conn",
        timeout=60,
        token="",
    )

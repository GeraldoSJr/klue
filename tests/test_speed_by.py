"""
Unit tests for the --speed-by emulation speed-up feature.

Unlike tests/test_klue_workflow.py, these do not need a real cluster: they mock K8SAPI and the
wall clock to assert the sleep-duration math directly, since the workflow tests only spy on call
counts and would be far too slow/blunt to verify timing.
"""
import json

import pytest

from infrastructure.manager import InfrastructureManager
from main import parse_speed_by
from util import provisioners
from workload.manager import WorkloadManager


@pytest.fixture(autouse=True)
def no_kube_config(mocker):
    mocker.patch("workload.manager.K8SAPI")
    mocker.patch("infrastructure.manager.K8SAPI")


def write_trace(tmp_path, filename, setup, emulation_entries):
    path = tmp_path / filename
    path.write_text(json.dumps({"setup": setup, "emulation": emulation_entries}))
    return str(path)


def test_workload_manager_scales_wait_between_actions_by_speed_by(tmp_path, mocker):
    data_path = write_trace(tmp_path, "workload.json", setup={}, emulation_entries=[
        {"timestamp": 4}, {"timestamp": 20}, {"timestamp": 50},
    ])
    mocker.patch("time.monotonic", return_value=0.0)
    sleep_mock = mocker.patch("time.sleep")

    manager = WorkloadManager(data_path, emulation_phase="static", speed_by=2)
    manager.emulation()

    # Teardown wait is 15/2=7.5s, capped at TEARDOWN_WAIT_CAP_SECONDS (5s).
    assert sleep_mock.call_args_list == [mocker.call(2.0), mocker.call(10.0), mocker.call(25.0), mocker.call(5)]


def test_workload_manager_teardown_wait_scales_below_the_cap_at_high_speed(tmp_path, mocker):
    data_path = write_trace(tmp_path, "workload.json", setup={}, emulation_entries=[{"timestamp": 10}])
    mocker.patch("time.monotonic", return_value=0.0)
    sleep_mock = mocker.patch("time.sleep")

    manager = WorkloadManager(data_path, emulation_phase="static", speed_by=5)
    manager.emulation()

    # Teardown wait is 15/5=3s, already below the 5s cap, so it is left unscaled by the cap.
    assert sleep_mock.call_args_list == [mocker.call(2.0), mocker.call(3.0)]


def test_workload_manager_defaults_to_speed_by_one(tmp_path, mocker):
    data_path = write_trace(tmp_path, "workload.json", setup={}, emulation_entries=[
        {"timestamp": 4}, {"timestamp": 20},
    ])
    mocker.patch("time.monotonic", return_value=0.0)
    sleep_mock = mocker.patch("time.sleep")

    manager = WorkloadManager(data_path, emulation_phase="static")
    manager.emulation()

    # Teardown wait is 15/1=15s, capped at TEARDOWN_WAIT_CAP_SECONDS (5s).
    assert sleep_mock.call_args_list == [mocker.call(4), mocker.call(20), mocker.call(5)]


def test_infrastructure_manager_scales_wait_between_actions_by_speed_by(tmp_path, mocker):
    data_path = write_trace(tmp_path, "infrastructure.json", setup=[], emulation_entries=[
        {"timestamp": 10}, {"timestamp": 100},
    ])
    mocker.patch("time.monotonic", return_value=0.0)
    sleep_mock = mocker.patch("time.sleep")

    manager = InfrastructureManager(data_path, provisioner=provisioners.NONE, emulation_phase="static", speed_by=10)
    manager.emulation()

    # Teardown wait is 15/10=1.5s, already below the 5s cap.
    assert sleep_mock.call_args_list == [mocker.call(1.0), mocker.call(10.0), mocker.call(1.5)]


def test_infrastructure_manager_defaults_to_speed_by_one(tmp_path, mocker):
    data_path = write_trace(tmp_path, "infrastructure.json", setup=[], emulation_entries=[
        {"timestamp": 10},
    ])
    mocker.patch("time.monotonic", return_value=0.0)
    sleep_mock = mocker.patch("time.sleep")

    manager = InfrastructureManager(data_path, provisioner=provisioners.NONE, emulation_phase="static")
    manager.emulation()

    # Teardown wait is 15/1=15s, capped at TEARDOWN_WAIT_CAP_SECONDS (5s).
    assert sleep_mock.call_args_list == [mocker.call(10), mocker.call(5)]


@pytest.mark.parametrize("value,expected", [
    ("1", 1.0),
    ("2", 2.0),
    ("1.5", 1.5),
    ("10", 10.0),
    ("", 1.0),
    (None, 1.0),
])
def test_parse_speed_by_accepts_valid_values(value, expected):
    assert parse_speed_by(value) == expected


@pytest.mark.parametrize("value", ["0", "-1", "0.5", "not-a-number"])
def test_parse_speed_by_rejects_invalid_values(value):
    with pytest.raises(ValueError):
        parse_speed_by(value)

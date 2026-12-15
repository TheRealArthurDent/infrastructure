"""The idle_shutdown role: powers a host off after a while without work, to be woken again over the network."""

import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest
import yaml

ANSIBLE_DIR = Path(__file__).parents[2]
ROLE_DIR = ANSIBLE_DIR / "roles" / "idle_shutdown"
SCRIPT = ROLE_DIR / "files" / "idle-shutdown"
DEFAULTS = ROLE_DIR / "defaults" / "main.yaml"
HOST_VARS = ANSIBLE_DIR / "inventory" / "host_vars"

CONFIG = {
    "idle_minutes": 30,
    "max_cpu_cores": 0.25,
    "max_network_bytes_per_second": 50000,
    "max_gpu_utilization": 5,
    "interface": "enp9s0",
    "hold_files": [],
}


def load_script():
    loader = importlib.machinery.SourceFileLoader("idle_shutdown", str(SCRIPT))
    spec = importlib.util.spec_from_loader("idle_shutdown", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture
def idle():
    return load_script()


def sample(time, cpu=0.0, network=0, gpu=0, sessions=0, holds=()):
    return {"time": time, "cpu_seconds": cpu, "network_bytes": network, "gpu_utilization": gpu,
            "sessions": sessions, "holds": list(holds)}


def test_a_quiet_minute_is_idle(idle):
    assert idle.busy_reasons(sample(60, cpu=3.0, network=600_000), sample(0), CONFIG) == []


def test_cpu_work_is_busy(idle):
    # 30 CPU seconds in a minute: half a core
    assert idle.busy_reasons(sample(60, cpu=30.0), sample(0), CONFIG) == ["cpu 0.50 cores"]


def test_network_traffic_is_busy(idle):
    # A model download at 3 MB/s
    reasons = idle.busy_reasons(sample(60, network=180_000_000), sample(0), CONFIG)
    assert reasons == ["network 3000000 B/s"]


def test_gpu_work_is_busy(idle):
    assert idle.busy_reasons(sample(60, gpu=40), sample(0), CONFIG) == ["gpu 40 %"]


def test_a_login_is_busy(idle):
    assert idle.busy_reasons(sample(60, sessions=1), sample(0), CONFIG) == ["1 login session(s)"]


def test_a_hold_file_is_busy(idle):
    reasons = idle.busy_reasons(sample(60, holds=["/home/claude/.idle-shutdown-hold"]), sample(0), CONFIG)
    assert reasons == ["hold /home/claude/.idle-shutdown-hold"]


def test_without_a_previous_sample_only_the_momentary_checks_count(idle):
    assert idle.busy_reasons(sample(60, cpu=1e6, network=1e12), None, CONFIG) == []
    assert idle.busy_reasons(sample(60, gpu=99), None, CONFIG) == ["gpu 99 %"]


def test_counters_that_went_backwards_count_as_idle(idle):
    # A network interface that came back resets its counters
    assert idle.busy_reasons(sample(60, network=0), sample(0, network=10**9), CONFIG) == []


def test_the_first_run_after_boot_starts_the_idle_clock(idle):
    state, shutdown = idle.decide(None, sample(100), [], CONFIG)
    assert state["last_busy"] == 100
    assert not shutdown


def test_it_powers_off_after_the_idle_time(idle):
    state = {"last_busy": 100, "sample": sample(100)}
    state, shutdown = idle.decide(state, sample(100 + 29 * 60), [], CONFIG)
    assert not shutdown
    state, shutdown = idle.decide(state, sample(100 + 30 * 60), [], CONFIG)
    assert shutdown


def test_work_restarts_the_idle_clock(idle):
    state = {"last_busy": 100, "sample": sample(100)}
    state, shutdown = idle.decide(state, sample(100 + 40 * 60), ["gpu 40 %"], CONFIG)
    assert state["last_busy"] == 100 + 40 * 60
    assert not shutdown


def test_the_state_keeps_the_latest_sample(idle):
    state, _ = idle.decide({"last_busy": 0, "sample": sample(0)}, sample(60, cpu=2.0), [], CONFIG)
    assert state["sample"]["cpu_seconds"] == 2.0


def test_cpu_seconds_come_from_proc_stat(idle, tmp_path):
    # user nice system idle iowait irq softirq steal: idle and iowait are not work
    stat = tmp_path / "stat"
    stat.write_text("cpu  1000 100 400 90000 500 0 100 0 0 0\ncpu0 1 2 3 4 5 6 7 8 9 10\n")
    assert idle.read_cpu_seconds(stat, ticks=100) == pytest.approx(16.0)


def test_network_bytes_come_from_the_interface_counters(idle, tmp_path):
    statistics = tmp_path / "enp9s0" / "statistics"
    statistics.mkdir(parents=True)
    (statistics / "rx_bytes").write_text("1000\n")
    (statistics / "tx_bytes").write_text("234\n")
    assert idle.read_network_bytes("enp9s0", tmp_path) == 1234


def test_a_missing_interface_counts_no_bytes(idle, tmp_path):
    assert idle.read_network_bytes("eth9", tmp_path) == 0


def test_gpu_utilization_is_the_busiest_gpu(idle):
    assert idle.parse_gpu_utilization("3\n47\n") == 47
    assert idle.parse_gpu_utilization("") == 0


def test_holds_are_the_hold_files_that_exist(idle, tmp_path):
    held = tmp_path / "hold"
    held.touch()
    assert idle.read_holds([str(held), str(tmp_path / "none")]) == [str(held)]


def test_the_defaults_wait_half_an_hour_and_the_role_is_off():
    defaults = yaml.safe_load(DEFAULTS.read_text())
    assert defaults["idle_shutdown_enabled"] is False
    assert defaults["idle_shutdown_minutes"] == 30


def test_deepthought_powers_off_when_idle_and_claude_can_hold_it():
    host = yaml.safe_load((HOST_VARS / "deepthought.yaml").read_text())
    assert host.get("idle_shutdown_enabled") is True
    assert "/home/claude/.idle-shutdown-hold" in host.get("idle_shutdown_hold_files", [])
    # It is woken over the network: without Wake-on-LAN it would stay off
    assert host.get("base_wake_on_lan") is True


@pytest.mark.parametrize("host", ["raspi", "dungeon", "testbench"])
def test_the_pis_never_power_off_by_themselves(host):
    vars_ = yaml.safe_load((HOST_VARS / f"{host}.yaml").read_text()) or {}
    assert not vars_.get("idle_shutdown_enabled", False)


def test_the_bootstrap_runs_the_role_only_where_enabled():
    plays = yaml.safe_load((ANSIBLE_DIR / "bootstrap.yaml").read_text())
    roles = [role for play in plays for role in play.get("roles", [])]
    entry = next(role for role in roles if isinstance(role, dict) and role.get("role") == "idle_shutdown")
    assert entry["when"] == "idle_shutdown_enabled | default(false) | bool"


def test_the_config_is_json_the_script_reads(idle, tmp_path):
    path = tmp_path / "idle-shutdown.json"
    path.write_text(json.dumps(CONFIG))
    assert idle.load_config(path) == CONFIG

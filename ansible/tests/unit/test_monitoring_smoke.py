"""Smoke test of the monitoring component (#39) with the real images: what Molecule can't do without a Docker daemon.

Starts VictoriaMetrics, Grafana and the Telegraf agent as rendered for dungeon, with a throwaway password as the
Compose secret, and checks that VictoriaMetrics stores and returns a metric, Grafana takes the password from the
secret unchanged and reaches VictoriaMetrics, and the agent delivers the host's and the containers' metrics. Runs
where Docker runs (CI), skipped elsewhere.
"""
import base64
import json
import subprocess
import time

import pytest

from monitoring_stack import WRITER_PASSWORD, docker_available, exec_in, monitoring_stack, query_until

# Characters Compose would interpolate or a .env file would need quoted; ${...} is ruled out by the secrets role
PASSWORD = 'smoke $x {{ z }} "q" \'s\' \\b #c'

pytestmark = pytest.mark.skipif(not docker_available(), reason="no Docker daemon")


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    with monitoring_stack(tmp_path_factory.mktemp("monitoring-smoke"), PASSWORD) as base:
        yield base


def test_victoriametrics_stores_and_returns_a_metric(stack):
    write = exec_in(stack, "victoriametrics", "wget", "-qO-", "--post-data", "smoke,host=test value=42",
                    "http://127.0.0.1:8428/write")
    assert write.returncode == 0, write.stderr
    exec_in(stack, "victoriametrics", "wget", "-qO-", "http://127.0.0.1:8428/internal/force_flush")
    for _ in range(30):
        query = exec_in(stack, "victoriametrics", "wget", "-qO-",
                        "http://127.0.0.1:8428/api/v1/query?query=smoke_value")
        if '"42"' in query.stdout:
            break
        time.sleep(1)
    assert '"host":"test"' in query.stdout and '"42"' in query.stdout, query.stdout + query.stderr


def test_grafana_takes_the_admin_password_from_the_secret(stack):
    token = base64.b64encode(f"admin:{PASSWORD}".encode()).decode()
    user = exec_in(stack, "grafana", "wget", "-qO-", "--header", f"Authorization: Basic {token}",
                   "http://localhost:3000/api/user")
    assert user.returncode == 0, user.stderr
    assert '"login":"admin"' in user.stdout


def test_grafana_rejects_a_wrong_password(stack):
    token = base64.b64encode(b"admin:admin").decode()
    user = exec_in(stack, "grafana", "wget", "-qO-", "--header", f"Authorization: Basic {token}",
                   "http://localhost:3000/api/user")
    assert user.returncode != 0


def test_grafana_reaches_victoriametrics(stack):
    health = exec_in(stack, "grafana", "wget", "-qO-", "http://victoriametrics:8428/health")
    assert health.stdout.strip() == "OK", health.stdout + health.stderr


def test_the_agent_delivers_host_metrics_tagged_with_its_host(stack):
    assert '"host":"dungeon"' in query_until(stack, "cpu_usage_idle", '"host":"dungeon"')


def test_the_agent_reports_the_host_disks_by_their_host_path(stack):
    """HOST_MOUNT_PREFIX strips /hostfs: the root file system shows up as /, as on the host."""
    assert '"path":"/"' in query_until(stack, "disk_used_percent", '"path":"/"')


def test_the_agent_delivers_container_metrics_without_labels(stack):
    result = query_until(stack, "docker_container_mem_usage", "victoriametrics")
    assert "victoriametrics" in result
    assert "com.docker.compose" not in result
    assert "org.opencontainers" not in result


def test_the_agent_delivers_the_backup_metrics_under_their_own_names(stack):
    """backup.prom as resticprofile writes it, from the stack's sample (monitoring_stack.BACKUP_PROM)."""
    result = query_until(stack, "resticprofile_backup_status", '"profile":"default"')
    assert '"host":"dungeon"' in result and '"profile":"default"' in result
    assert '"2"' in result
    timestamp = query_until(stack, "resticprofile_offsite_last_success_timestamp_seconds", '"source":"raspi"')
    assert '"source":"raspi"' in timestamp
    # Build info is no series of its own
    assert '"result":[]' in query_until(stack, '{__name__=~".*build_info"}', '"result":[]')


def test_the_agent_reports_under_voltage_of_the_host(stack):
    """The flag behind the driver's symlink (monitoring_stack.HWMON), as the maximum of each interval."""
    result = query_until(stack, "raspberrypi_under_voltage_max", '"host":"dungeon"')
    assert '"host":"dungeon"' in result and '"1"' in result
    # The aggregator drops the per-second values
    assert '"result":[]' in query_until(stack, "raspberrypi_under_voltage", '"result":[]')


def write_through_nginx(stack, user, password, path="/write"):
    """A write as an agent sends it, through nginx (from the agent's container, which trusts the smoke root CA)."""
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return exec_in(stack, "telegraf-agent", "sh", "-c",
                   f'SSL_CERT_FILE=/smoke-ca/rootCA.pem wget -q -O /dev/null --header "Authorization: Basic {token}" '
                   f'--post-data "smoke_nginx,host={user} value=7" https://metrics.dungeon{path}')


def test_the_agent_writes_through_nginx_with_its_credential(stack):
    """The agent's metrics above already came this way; this checks the writer's own write is accepted."""
    write = write_through_nginx(stack, "dungeon", WRITER_PASSWORD)
    assert write.returncode == 0, write.stderr


@pytest.mark.parametrize("user, password", [("dungeon", "wrong"), ("raspi", WRITER_PASSWORD), ("", "")])
def test_nginx_refuses_writes_without_the_writers_credential(stack, user, password):
    write = write_through_nginx(stack, user, password)
    assert write.returncode != 0
    assert "401" in write.stderr


@pytest.mark.parametrize("path", ["/api/v1/query?query=up", "/api/v1/admin/tsdb/delete_series?match[]=up",
                                  "/api/v1/import", "/metrics", "/write/../api/v1/export"])
def test_nginx_serves_nothing_else_of_victoriametrics(stack, path):
    write = write_through_nginx(stack, "dungeon", WRITER_PASSWORD, path)
    assert write.returncode != 0
    assert "404" in write.stderr or "400" in write.stderr, write.stderr


def test_the_agent_is_healthy_while_the_central_host_answers(stack):
    status = subprocess.run([*stack, "ps", "--format", "{{.Service}} {{.Health}}"], capture_output=True, text=True)
    assert "telegraf-agent healthy" in status.stdout, status.stdout


def test_the_agent_reports_the_certificate_lifetimes(stack):
    result = query_until(stack, "x509_cert_expiry", "rootCA.pem")
    assert '"source":"file:///smoke-ca/dungeon.pem"' in result and '"type":"leaf"' in result
    assert '"source":"file:///smoke-ca/rootCA.pem"' in result and '"type":"root"' in result


def test_the_agents_healthcheck_fails_while_the_central_host_is_down(stack):
    """What turns the agent unhealthy, so healthmonitor reports the outage: its healthcheck command, nginx paused."""
    inspect = subprocess.run([*stack, "ps", "-q", "telegraf-agent"], capture_output=True, text=True, check=True)
    test = subprocess.run(["docker", "inspect", "--format", "{{json .Config.Healthcheck.Test}}", inspect.stdout.strip()],
                          capture_output=True, text=True, check=True)
    command = json.loads(test.stdout)[1]
    assert exec_in(stack, "telegraf-agent", "sh", "-c", command).returncode == 0
    subprocess.run([*stack, "pause", "nginx"], check=True, capture_output=True)
    try:
        assert exec_in(stack, "telegraf-agent", "sh", "-c", f"timeout 15 {command}").returncode != 0
    finally:
        subprocess.run([*stack, "unpause", "nginx"], check=True, capture_output=True)

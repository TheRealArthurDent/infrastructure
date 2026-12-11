"""smart-home's InfluxDB, Telegraf and Grafana are retired: Home Assistant's dashboards and alerts replaced them
(smart-home#2). raspi and testbench get no grafana vhost, SAN or DNS record any more, and the secrets role writes no
InfluxDB, Grafana or Telegraf password. dungeon's monitoring Grafana (#39) stays."""
import yaml

from render import ANSIBLE_DIR, ROLES_DIR


def load(path):
    return yaml.safe_load(path.read_text()) or {}


def test_grafana_is_no_default_vhost_or_san():
    assert "grafana" not in load(ROLES_DIR / "reverse_proxy/defaults/main.yaml")["reverse_proxy_vhosts"]
    assert "grafana" not in load(ROLES_DIR / "certificate_check/defaults/main.yaml")["certificate_check_subdomains"]
    testbench = load(ANSIBLE_DIR / "inventory/host_vars/testbench.yaml")
    assert "grafana" not in testbench["reverse_proxy_vhosts"]
    assert "grafana" not in testbench["certificate_check_subdomains"]


def test_dungeon_keeps_its_monitoring_grafana():
    dungeon = load(ANSIBLE_DIR / "inventory/host_vars/dungeon.yaml")
    assert "grafana" in dungeon["reverse_proxy_vhosts"]
    assert "grafana" in dungeon["certificate_check_subdomains"]
    assert "grafana" in load(ROLES_DIR / "landing_page/defaults/main.yaml")["landing_page_services"]


def test_only_dungeon_has_a_grafana_dns_record():
    config = load(ANSIBLE_DIR / "configs/pihole.yaml")
    records = [record["domain"] for instance in config["pihole_instances"]
               for record in instance.get("cname_records", [])]
    assert [domain for domain in records if domain.startswith("grafana.")] == ["grafana.dungeon"]
    outbound = next(instance for instance in config["pihole_instances"] if instance["name"] == "outbound")
    assert "grafana.com" not in {entry["domain"] for entry in outbound["domains"] if entry["type"] == "allow"}


def test_no_influxdb_grafana_or_telegraf_secrets_for_smart_home():
    for path in (ROLES_DIR / "secrets/tasks/main.yaml", ANSIBLE_DIR / "secrets.yaml"):
        text = path.read_text()
        for name in ("influxdb", "INFLUXDB", "Influx DB", "grafana_password", "GRAFANA_PASSWORD", "MOSQUITTO_PASSWD=",
                     "title='Grafana'"):
            assert name not in text, f"{path.name}: {name}"

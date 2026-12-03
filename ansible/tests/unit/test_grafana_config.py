"""The Grafana config setup-grafana.yaml applies (configs/grafana.yaml and the dashboards, #39).

Checks what Grafana wouldn't refuse but would show broken: a dashboard in a folder the config doesn't create, a
uid that doesn't match its file, a panel on a data source that doesn't exist.
"""
import json
from pathlib import Path

import pytest
import yaml

ANSIBLE_DIR = Path(__file__).parents[2]
CONFIG = yaml.safe_load((ANSIBLE_DIR / "configs/grafana.yaml").read_text())
DASHBOARD_DIR = ANSIBLE_DIR / "configs/grafana/dashboards"
DASHBOARDS = sorted(DASHBOARD_DIR.glob("*/*.json"))
DATASOURCE_UIDS = {d["uid"] for d in CONFIG["grafana_datasources"]}


def load(path):
    return json.loads(path.read_text())


def test_there_is_a_dashboard():
    assert DASHBOARDS


def test_one_default_data_source_for_victoriametrics():
    defaults = [d for d in CONFIG["grafana_datasources"] if d.get("isDefault")]
    assert [d["uid"] for d in defaults] == ["victoriametrics"]
    assert defaults[0]["type"] == "prometheus"
    assert defaults[0]["url"] == "http://victoriametrics:8428"


def test_uids_are_unique():
    for kind in ("grafana_datasources", "grafana_folders"):
        uids = [item["uid"] for item in CONFIG[kind]]
        assert len(uids) == len(set(uids)), kind
    uids = [load(p)["uid"] for p in DASHBOARDS]
    assert len(uids) == len(set(uids))


def test_every_dashboard_directory_is_a_folder_of_the_config():
    folders = {f["uid"] for f in CONFIG["grafana_folders"]}
    assert {p.name for p in DASHBOARD_DIR.iterdir() if p.is_dir()} <= folders


@pytest.mark.parametrize("path", DASHBOARDS, ids=lambda p: p.stem)
def test_dashboard_uid_is_its_file_name(path):
    dashboard = load(path)
    assert dashboard["uid"] == path.stem
    # Grafana assigns these; from the repo they would clash with another instance's
    assert "id" not in dashboard and "version" not in dashboard


@pytest.mark.parametrize("path", DASHBOARDS, ids=lambda p: p.stem)
def test_every_query_uses_a_data_source_of_the_config(path):
    dashboard = load(path)
    for panel in dashboard["panels"]:
        assert panel["datasource"]["uid"] in DATASOURCE_UIDS, panel["title"]
        assert panel["targets"], panel["title"]
        for target in panel["targets"]:
            assert target["datasource"]["uid"] in DATASOURCE_UIDS, panel["title"]
            assert target["expr"].strip(), panel["title"]
    for variable in dashboard.get("templating", {}).get("list", []):
        if variable["type"] == "query":
            assert variable["datasource"]["uid"] in DATASOURCE_UIDS, variable["name"]


@pytest.mark.parametrize("path", DASHBOARDS, ids=lambda p: p.stem)
def test_panels_have_unique_ids(path):
    ids = [panel["id"] for panel in load(path)["panels"]]
    assert len(ids) == len(set(ids))


ALERT_RULES = [rule for group in CONFIG["grafana_alert_rule_groups"] for rule in group["rules"]]


def test_alert_rule_groups_live_in_folders_of_the_config():
    folders = {folder["uid"] for folder in CONFIG["grafana_folders"]}
    for group in CONFIG["grafana_alert_rule_groups"]:
        assert group["folderUid"] in folders, group["title"]
        assert isinstance(group["interval"], int) and group["interval"] >= 10, group["title"]


def test_alert_rule_uids_are_unique():
    uids = [rule["uid"] for rule in ALERT_RULES]
    assert len(uids) == len(set(uids))


@pytest.mark.parametrize("rule", ALERT_RULES, ids=lambda rule: rule["uid"])
def test_alert_rules_query_data_sources_of_the_config(rule):
    for query in rule["data"]:
        assert query["datasourceUid"] in DATASOURCE_UIDS | {"__expr__"}, query["refId"]
        assert query["model"]["refId"] == query["refId"]
    assert rule["condition"] in {query["refId"] for query in rule["data"]}


@pytest.mark.parametrize("rule", ALERT_RULES, ids=lambda rule: rule["uid"])
def test_alert_rules_keep_grafanas_templates_from_jinja(rule):
    """Annotations use Grafana's {{ $labels.x }}; unescaped, Ansible would try to render them."""
    for text in rule.get("annotations", {}).values():
        if "{{" in text:
            assert text.startswith("{% raw %}") and text.endswith("{% endraw %}"), text


def test_the_notification_policy_sends_to_a_contact_point_of_the_config():
    assert CONFIG["grafana_notification_policy"]["receiver"] in {point["name"] for point in CONFIG["grafana_contact_points"]}


def rule(uid):
    return next(rule for rule in ALERT_RULES if rule["uid"] == uid)


def test_under_voltage_alerts_per_host_and_stays_until_ten_quiet_minutes():
    """The agent's raspberrypi_under_voltage_max is 1 for a minute with under-voltage; one such minute is enough."""
    under_voltage = rule("under-voltage")
    query = under_voltage["data"][0]["model"]["expr"]
    assert query == "max by (host) (max_over_time(raspberrypi_under_voltage_max[10m]))"
    assert under_voltage["for"] == "0s"
    assert under_voltage["noDataState"] == "OK"
    assert under_voltage["data"][-1]["model"]["conditions"][0]["evaluator"] == {"type": "gt", "params": [0]}


def test_a_hot_host_alerts_before_the_firmware_throttles():
    """Raspberry Pi 4 and 5 lower the clock from 80 °C on (soft limit) and further at 85 °C."""
    hot = rule("temperature")
    assert hot["data"][0]["model"]["expr"] == "max by (host) (temp_temp)"
    assert hot["data"][-1]["model"]["conditions"][0]["evaluator"] == {"type": "gt", "params": [75]}


def test_the_offsite_target_alerts_before_its_quota_runs_out():
    """offsite-metrics.sh writes the target's usage after each copy (#60); at 80 % there's time to prune or upgrade."""
    full = rule("offsite-storage")
    assert full["data"][0]["model"]["expr"] == (
        "max by (host) (100 * resticprofile_offsite_disk_used_bytes / resticprofile_offsite_disk_size_bytes)"
    )
    assert full["noDataState"] == "OK"
    assert full["data"][-1]["model"]["conditions"][0]["evaluator"] == {"type": "gt", "params": [80]}

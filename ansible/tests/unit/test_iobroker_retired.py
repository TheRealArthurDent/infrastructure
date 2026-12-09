"""ioBroker and Node-RED are retired: Home Assistant took over smart-home's automations (smart-home#2), so no host gets
a vhost, a SAN, a DNS record, a landing page tile, backup excludes or secrets for them any more."""
import yaml

from render import ANSIBLE_DIR, ROLES_DIR

RETIRED = ("iobroker", "node-red", "ui")


def test_no_role_default_or_host_names_iobroker():
    files = [
        ROLES_DIR / "reverse_proxy/defaults/main.yaml",
        ROLES_DIR / "certificate_check/defaults/main.yaml",
        ROLES_DIR / "landing_page/defaults/main.yaml",
        *sorted((ANSIBLE_DIR / "inventory/host_vars").glob("*.yaml")),
    ]
    for path in files:
        data = yaml.safe_load(path.read_text()) or {}
        for key in ("reverse_proxy_vhosts", "certificate_check_subdomains", "landing_page_services"):
            names = data.get(key) or []
            for name in RETIRED:
                assert name not in names, f"{path.name}: {key} has {name}"


def test_no_iobroker_dns_record_or_egress():
    config = (ANSIBLE_DIR / "configs/pihole.yaml").read_text()
    for name in ("iobroker", "node-red.", "\"ui.raspi", "\"ui.testbench", "nodered"):
        assert name not in config, name


def test_no_iobroker_templates():
    snippets = ROLES_DIR / "reverse_proxy/templates/nginx/snippets"
    for name in ("iobroker", "node-red", "lovelace"):
        assert not (snippets / f"{name}.conf.j2").exists(), name
    nginx = (ROLES_DIR / "reverse_proxy/templates/nginx/nginx.conf.j2").read_text()
    assert "iobroker" not in nginx and "node-red" not in nginx and "'ui'" not in nginx
    assert "iobroker" not in (ROLES_DIR / "resticprofile/templates/resticprofile/config/excludes.j2").read_text()


def test_no_iobroker_or_node_red_secrets():
    for path in (ROLES_DIR / "secrets/tasks/main.yaml", ANSIBLE_DIR / "secrets.yaml"):
        text = path.read_text()
        for name in ("iobroker", "IOBROKER", "nodered", "GITHUB_USER", "GITHUB_EMAIL"):
            assert name not in text, f"{path.name}: {name}"


def test_outbound_allows_nothing_only_iobroker_needed():
    config = yaml.safe_load((ANSIBLE_DIR / "configs/pihole.yaml").read_text())
    outbound = next(instance for instance in config["pihole_instances"] if instance["name"] == "outbound")
    allowed = {entry["domain"] for entry in outbound["domains"] if entry["type"] == "allow"}
    for domain in ("nodejs.org", "registry.npmjs.org", "deb.nodesource.com", "api.sunrise-sunset.org", "github.com"):
        assert domain not in allowed, domain

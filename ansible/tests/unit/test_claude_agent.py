"""The claude_agent role: Claude Code with Remote Control on the test host, pinned and checked against npm's sha512."""

import base64
import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest
import yaml

ANSIBLE_DIR = Path(__file__).parents[2]
REPO_DIR = ANSIBLE_DIR.parent
ROLE_DIR = ANSIBLE_DIR / "roles" / "claude_agent"
DEFAULTS = ROLE_DIR / "defaults" / "main.yaml"
HOST_VARS = ANSIBLE_DIR / "inventory" / "host_vars"


def load_filters():
    spec = importlib.util.spec_from_file_location("claude_agent_npm", ROLE_DIR / "filter_plugins" / "npm.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.FilterModule().filters()


def test_npm_integrity_becomes_a_get_url_checksum():
    data = b"claude"
    integrity = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
    assert load_filters()["npm_integrity_checksum"](integrity) == "sha512:" + hashlib.sha512(data).hexdigest()


@pytest.mark.parametrize("integrity", ["sha1-abc=", "sha512-", "sha512-not base64!", "", None])
def test_unusable_integrity_is_refused(integrity):
    # get_url without a checksum would install whatever the download returns
    with pytest.raises(Exception):
        load_filters()["npm_integrity_checksum"](integrity)


def renovate_dependencies():
    """What Renovate's custom managers find in the role's defaults, by depName."""
    defaults_text = DEFAULTS.read_text()
    config = json.loads((REPO_DIR / "renovate.json").read_text())
    found = {}
    for manager in config.get("customManagers", []):
        if not any(re.search(p.strip("/"), "ansible/roles/claude_agent/defaults/main.yaml")
                   for p in manager["managerFilePatterns"]):
            continue
        for pattern in manager["matchStrings"]:
            # Renovate's named groups (?<name>...) are (?P<name>...) in Python
            pattern = re.sub(r"\(\?<(?=[A-Za-z])", "(?P<", pattern)
            for match in re.finditer(pattern, defaults_text):
                found[match["depName"]] = match.groupdict()
    return found


@pytest.mark.parametrize("variable, datasource, package", [
    ("claude_agent_version", "npm", "@anthropic-ai/claude-code"),
    ("claude_agent_ha_mcp_version", "pypi", "ha-mcp"),
])
def test_renovate_updates_the_pinned_versions(variable, datasource, package):
    pinned = str(yaml.safe_load(DEFAULTS.read_text())[variable])
    dep = renovate_dependencies().get(package)
    assert dep, f"no Renovate custom manager finds {package}"
    assert dep["currentValue"] == pinned
    assert dep["datasource"] == datasource


SMART_HOME_MCP = REPO_DIR.parent / "smart-home" / ".mcp.json"


@pytest.mark.skipif(not SMART_HOME_MCP.exists(), reason="needs smart-home checked out next to this repo")
def test_ha_mcp_matches_smart_homes_mcp_config():
    # Two copies of the same settings: smart-home's .mcp.json (Docker, dev machine) and the wrapper on testbench
    server = json.loads(SMART_HOME_MCP.read_text())["mcpServers"]["ha-testbench"]
    image = server["args"][-1]
    assert image.rsplit(":", 1)[1] == str(yaml.safe_load(DEFAULTS.read_text())["claude_agent_ha_mcp_version"])
    args = server["args"]
    dev_env = dict(args[i + 1].split("=", 1) for i, arg in enumerate(args)
                   if arg == "-e" and "=" in args[i + 1] and args[i + 1].startswith(("HA_MCP_", "FASTMCP_")))
    template = (ROLE_DIR / "templates" / "claude-ha-mcp.j2").read_text()
    testbench_env = dict(re.findall(r"^export ((?:HA_MCP|FASTMCP)_\w+)=(\S+)$", template, re.MULTILINE))
    assert dev_env and testbench_env == dev_env


def test_the_session_keeps_its_own_mcp_servers():
    # A managed-mcp.json takes exclusive control of MCP servers: a Remote Control session would lose the tools it
    # reports back with. The role removes it and only denies the Docker servers of smart-home's .mcp.json by name.
    tasks = (ROLE_DIR / "tasks" / "main.yaml").read_text()
    assert not (ROLE_DIR / "templates" / "managed-mcp.json.j2").exists()
    assert re.search(r"path: /etc/claude-code/managed-mcp.json\n\s+state: absent", tasks)
    defaults = yaml.safe_load(DEFAULTS.read_text())
    assert sorted(defaults["claude_agent_denied_mcp_servers"]) == ["ha-raspi", "ha-testbench"]


@pytest.mark.skipif(not SMART_HOME_MCP.exists(), reason="needs smart-home checked out next to this repo")
def test_every_docker_server_of_smart_home_is_denied():
    servers = json.loads(SMART_HOME_MCP.read_text())["mcpServers"]
    defaults = yaml.safe_load(DEFAULTS.read_text())
    assert sorted(servers) == sorted(defaults["claude_agent_denied_mcp_servers"])


def bootstrap_role(name):
    plays = yaml.safe_load((ANSIBLE_DIR / "bootstrap.yaml").read_text())
    for play in plays:
        for role in play.get("roles", []):
            if isinstance(role, dict) and role.get("role") == name:
                return role
    return None


def test_bootstrap_runs_the_role_only_where_enabled():
    role = bootstrap_role("claude_agent")
    assert role is not None
    assert role["when"] == "claude_agent_enabled | default(false) | bool"


def host_vars(host):
    return yaml.safe_load((HOST_VARS / f"{host}.yaml").read_text()) or {}


def test_only_the_test_host_runs_claude():
    assert host_vars("testbench").get("claude_agent_enabled") is True
    # Its tokens come from secrets.yaml
    assert host_vars("testbench").get("secrets_claude_agent") is True
    for host in ("raspi", "dungeon"):
        assert not host_vars(host).get("claude_agent_enabled", False), host
        assert not host_vars(host).get("secrets_claude_agent", False), host


def test_only_the_test_host_reaches_the_docker_api_from_the_host():
    assert host_vars("testbench").get("docker_socket_proxy_host_port") == 2375
    for host in ("raspi", "dungeon"):
        assert "docker_socket_proxy_host_port" not in host_vars(host), host


def test_claude_gets_a_fixed_uid_no_container_uses():
    defaults = yaml.safe_load(DEFAULTS.read_text())
    # 1000 Paperless, 1001 Gotenberg, 1002 restic, 472 Grafana, 70 Postgres, 100/101 Telegraf/nginx
    assert defaults["claude_agent_uid"] not in {70, 100, 101, 472, 1000, 1001, 1002}
    assert defaults["claude_agent_uid"] >= 1000

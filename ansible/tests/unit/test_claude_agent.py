"""The claude_agent role: Claude Code with Remote Control on the test host, pinned and checked against npm's sha512."""

import base64
import hashlib
import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from render import role_task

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


# testbench and deepthought (the PC for local LLMs), the hosts Claude rolls out to itself; never raspi or dungeon
CLAUDE_HOSTS = ("testbench", "deepthought")


@pytest.mark.parametrize("host", CLAUDE_HOSTS)
def test_the_test_hosts_run_claude(host):
    assert host_vars(host).get("claude_agent_enabled") is True
    # Its tokens come from secrets.yaml
    assert host_vars(host).get("secrets_claude_agent") is True


@pytest.mark.parametrize("host", ["raspi", "dungeon"])
def test_production_runs_no_claude(host):
    assert not host_vars(host).get("claude_agent_enabled", False), host
    assert not host_vars(host).get("secrets_claude_agent", False), host


@pytest.mark.parametrize("host", CLAUDE_HOSTS)
def test_the_test_hosts_reach_the_docker_api_from_the_host(host):
    assert host_vars(host).get("docker_socket_proxy_host_port") == 2375


@pytest.mark.parametrize("host", ["raspi", "dungeon"])
def test_production_has_no_docker_api_on_the_host(host):
    assert "docker_socket_proxy_host_port" not in host_vars(host), host


def test_only_hosts_with_a_home_assistant_get_its_mcp_server():
    defaults = yaml.safe_load(DEFAULTS.read_text())
    assert defaults["claude_agent_homeassistant"] is True
    assert "claude_agent_homeassistant" not in host_vars("testbench")
    # deepthought runs no Home Assistant of its own
    assert host_vars("deepthought").get("claude_agent_homeassistant") is False


HA_TASKS = [
    "Ensure ha-mcp is installed",
    "Find the installed ha-mcp versions",
    "Remove the other ha-mcp versions",
    "Ensure the wrapper for ha-mcp is present",
    "Ensure claude knows the Home Assistant MCP server",
]


@pytest.mark.parametrize("name", HA_TASKS)
def test_the_home_assistant_tasks_run_only_where_there_is_one(name):
    task = role_task("claude_agent/tasks/main.yaml", name)
    when = task.get("when", [])
    when = [when] if isinstance(when, str) else when
    assert "claude_agent_homeassistant | bool" in when, name


def run_env_file_tasks(tmp_path, homeassistant):
    """The secrets role's tasks for /etc/claude-agent/env, verbatim, writing to tmp_path instead."""
    tasks = [role_task("secrets/tasks/main.yaml", "Ensure the Claude tokens fit an environment file"),
             role_task("secrets/tasks/main.yaml", "Create the claude-agent env file")]
    copy = tasks[1]["ansible.builtin.copy"]
    copy.update({"dest": str(tmp_path / "env")})
    for key in ("owner", "group"):
        copy.pop(key)
    for task in tasks:
        task.pop("no_log", None)
    playbook = tmp_path / "play.yaml"
    playbook.write_text(yaml.safe_dump([{
        "hosts": "localhost",
        "gather_facts": False,
        "connection": "local",
        "vars": {
            "inventory_hostname": "deepthought",
            "claude_agent_github_token": "github_pat_0123",
            "claude_agent_homeassistant_token": "ha.jwt-4567" if homeassistant else "",
            "claude_agent_homeassistant": homeassistant,
            "claude_agent_github_title": "Claude agent",
            "claude_agent_homeassistant_title": "Home Assistant Claude MCP",
            "claude_agent_homeassistant_field": "deepthought-token",
        },
        "tasks": tasks,
    }]))
    result = subprocess.run(["ansible-playbook", "-i", "localhost,", str(playbook)], cwd=tmp_path,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    return (tmp_path / "env").read_text()


def test_the_env_file_holds_the_home_assistant_token_where_there_is_one(tmp_path):
    assert run_env_file_tasks(tmp_path, True) == "GH_TOKEN=github_pat_0123\nHA_DEEPTHOUGHT_TOKEN=ha.jwt-4567\n"


def test_the_env_file_holds_only_the_github_token_without_home_assistant(tmp_path):
    assert run_env_file_tasks(tmp_path, False) == "GH_TOKEN=github_pat_0123\n"


def test_claude_gets_a_fixed_uid_no_container_uses():
    defaults = yaml.safe_load(DEFAULTS.read_text())
    # 1000 Paperless, 1001 Gotenberg, 1002 restic, 472 Grafana, 70 Postgres, 100/101 Telegraf/nginx
    assert defaults["claude_agent_uid"] not in {70, 100, 101, 472, 1000, 1001, 1002}
    assert defaults["claude_agent_uid"] >= 1000


def test_the_session_memory_limit_is_a_variable_with_the_pi_default():
    unit = (ROLE_DIR / "templates" / "claude-remote-control.service.j2").read_text()
    assert "MemoryMax={{ claude_agent_memory_max }}" in unit.splitlines()
    assert yaml.safe_load(DEFAULTS.read_text())["claude_agent_memory_max"] == "768M"


def test_deepthought_gives_its_sessions_more_memory():
    # 32 GB RAM; several threads run sessions there at once, and 768M left them at the limit
    assert host_vars("deepthought").get("claude_agent_memory_max") == "3G"

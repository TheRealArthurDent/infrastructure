"""The claude_agent role installs local-ai's MCP server local-llm: Claude sessions hand work to Ollama on deepthought.

On deepthought itself it talks to Ollama's loopback port; on the other Claude hosts to the reverse proxy, with the
bearer token from the service's environment, and wakes deepthought by Wake-on-LAN.
"""

import re
import subprocess
from pathlib import Path

import pytest
import yaml
from render import role_task

ANSIBLE_DIR = Path(__file__).parents[2]
REPO_DIR = ANSIBLE_DIR.parent
ROLES_DIR = ANSIBLE_DIR / "roles"
DEFAULTS = ROLES_DIR / "claude_agent" / "defaults" / "main.yaml"
HOST_VARS = ANSIBLE_DIR / "inventory" / "host_vars"


def defaults():
    return yaml.safe_load(DEFAULTS.read_text())


def host_vars(host):
    return yaml.safe_load((HOST_VARS / f"{host}.yaml").read_text()) or {}


def render_wrapper(tmp_path, host):
    """claude-local-llm.j2 rendered for an inventory host, with the role's defaults and the real inventory."""
    roles = tmp_path / "roles"
    (roles / "claude_agent_defaults" / "tasks").mkdir(parents=True)
    (roles / "claude_agent_defaults" / "tasks" / "main.yaml").write_text("[]\n")
    (roles / "claude_agent_defaults" / "defaults").symlink_to(ROLES_DIR / "claude_agent" / "defaults")
    out = tmp_path / "wrapper"
    playbook = tmp_path / "play.yaml"
    playbook.write_text(yaml.safe_dump([{
        "hosts": host,
        "connection": "local",
        "gather_facts": False,
        "roles": ["claude_agent_defaults"],
        "vars": {"ansible_python_interpreter": "auto_silent"},
        "tasks": [{
            "name": "Render the wrapper",
            "ansible.builtin.template": {
                "src": str(ROLES_DIR / "claude_agent" / "templates" / "claude-local-llm.j2"),
                "dest": str(out),
                "mode": "0644",
            },
        }],
    }]))
    result = subprocess.run(
        ["ansible-playbook", "-i", str(ANSIBLE_DIR / "inventory"), str(playbook)],
        cwd=tmp_path, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
        env={"ANSIBLE_ROLES_PATH": str(roles), "PATH": subprocess.os.environ["PATH"]},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return [line for line in out.read_text().splitlines() if not line.startswith("#")]


def test_the_wrapper_on_deepthought_uses_the_loopback_without_token_or_waking(tmp_path):
    lines = render_wrapper(tmp_path, "deepthought")
    version = defaults()["claude_agent_local_llm_version"]
    assert lines == [
        "export LOCAL_LLM_URL=http://127.0.0.1:11434",
        "export LOCAL_LLM_ALLOWED_DIRS=/home/claude/src",
        f'exec /opt/local-llm-mcp/{version}/bin/local-llm-mcp "$@"',
    ]


def test_the_wrapper_elsewhere_uses_the_proxy_with_the_token_and_wakes_deepthought(tmp_path):
    lines = render_wrapper(tmp_path, "testbench")
    version = defaults()["claude_agent_local_llm_version"]
    assert lines == [
        "export LOCAL_LLM_URL=https://ollama.deepthought",
        'export LOCAL_LLM_TOKEN="${OLLAMA_API_TOKEN:?OLLAMA_API_TOKEN is not set}"',
        "export LOCAL_LLM_CA_FILE=/etc/ssl/certs/ca-certificates.crt",
        "export LOCAL_LLM_ALLOWED_DIRS=/home/claude/src",
        "export LOCAL_LLM_WOL_MAC=18:c0:4d:d8:a9:5b",
        "export LOCAL_LLM_WOL_BROADCAST=192.168.1.255",
        f'exec /opt/local-llm-mcp/{version}/bin/local-llm-mcp "$@"',
    ]


def test_deepthought_has_its_wake_on_lan_mac_in_the_inventory():
    assert host_vars("deepthought")["wake_on_lan_mac"] == "18:c0:4d:d8:a9:5b"


def test_the_server_is_pinned_to_a_commit_of_local_ai_and_updated_by_renovate():
    text = DEFAULTS.read_text()
    match = re.search(
        r"# renovate: datasource=git-refs depName=https://github.com/TheRealArthurDent/local-ai branch=main\n"
        r"claude_agent_local_llm_version: ([0-9a-f]{40})\n",
        text,
    )
    assert match, "claude_agent_local_llm_version is not pinned to a commit with a Renovate comment"
    managers = yaml.safe_load((REPO_DIR / "renovate.json").read_text())["customManagers"]
    found = []
    for manager in managers:
        for pattern in manager["matchStrings"]:
            # Renovate's named groups (?<name>...) are (?P<name>...) in Python
            pattern = re.sub(r"\(\?<(?=[A-Za-z])", "(?P<", pattern)
            for m in re.finditer(pattern, text):
                found.append(m.groupdict())
    dep = next((d for d in found if d.get("depName") == "https://github.com/TheRealArthurDent/local-ai"), None)
    assert dep, "no Renovate custom manager finds local-ai"
    assert dep["datasource"] == "git-refs"
    assert dep["currentValue"] == "main"
    assert dep["currentDigest"] == match[1]


def test_the_server_is_installed_once_per_version_from_local_ais_subdirectory():
    task = role_task("claude_agent/tasks/main.yaml", "Ensure the local LLM MCP server is installed")
    pip = task["ansible.builtin.pip"]
    assert pip["name"] == ("git+{{ claude_agent_local_llm_repo }}@{{ claude_agent_local_llm_version }}"
                           "#subdirectory=mcp-server")
    assert pip["virtualenv"] == "{{ claude_agent_local_llm_dir }}/{{ claude_agent_local_llm_version }}"
    # Installed only when the version's venv is missing: pip can't tell whether a git URL is installed already
    assert "not claude_agent_local_llm_installed.stat.exists" in task["when"]


def test_claude_knows_the_local_llm_server():
    task = role_task("claude_agent/tasks/main.yaml", "Ensure claude knows the local LLM MCP server")
    assert task["vars"] == {"claude_agent_mcp_name": "local-llm",
                            "claude_agent_mcp_command": "/usr/local/bin/claude-local-llm"}
    mcp = (ROLES_DIR / "claude_agent" / "tasks" / "mcp.yaml").read_text()
    assert "claude mcp add --scope user {{ claude_agent_mcp_name }} -- {{ claude_agent_mcp_command }}" in mcp


def test_poppler_renders_pdf_pages_for_vision():
    task = role_task("claude_agent/tasks/main.yaml", "Ensure the tools Claude works with are installed")
    assert "poppler-utils" in task["ansible.builtin.apt"]["name"]


def test_the_other_claude_hosts_get_the_ollama_token():
    assert host_vars("testbench").get("secrets_claude_agent_ollama") is True
    # deepthought talks to the loopback, which needs none
    assert not host_vars("deepthought").get("secrets_claude_agent_ollama", False)
    secrets_defaults = yaml.safe_load((ROLES_DIR / "secrets" / "defaults" / "main.yaml").read_text())
    assert secrets_defaults["secrets_claude_agent_ollama"] is False


def run_env_file_tasks(tmp_path, ollama):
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
            "inventory_hostname": "testbench",
            "claude_agent_github_token": "github_pat_0123",
            "claude_agent_homeassistant_token": "ha.jwt-4567",
            "claude_agent_homeassistant": True,
            "claude_agent_github_title": "Claude agent",
            "claude_agent_homeassistant_title": "Home Assistant Claude MCP",
            "claude_agent_homeassistant_field": "testbench-token",
            "secrets_claude_agent_ollama": ollama,
            "ollama_api_token": "ollama_token_0123456789abcdefghijklmnop" if ollama else "",
        },
        "tasks": tasks,
    }]))
    result = subprocess.run(["ansible-playbook", "-i", "localhost,", str(playbook)], cwd=tmp_path,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    return (tmp_path / "env").read_text()


def test_the_env_file_holds_the_ollama_token_where_asked(tmp_path):
    assert run_env_file_tasks(tmp_path, True) == (
        "GH_TOKEN=github_pat_0123\nHA_TESTBENCH_TOKEN=ha.jwt-4567\n"
        "OLLAMA_API_TOKEN=ollama_token_0123456789abcdefghijklmnop\n"
    )


def test_the_env_file_holds_no_ollama_token_otherwise(tmp_path):
    assert "OLLAMA" not in run_env_file_tasks(tmp_path, False)


@pytest.mark.parametrize("task", [
    "Ensure the Ollama API token can be written into the nginx config",
])
def test_the_token_is_checked_on_the_claude_hosts_too(task):
    assert "secrets_claude_agent_ollama | bool" in role_task("secrets/tasks/main.yaml", task)["when"]


def test_the_token_is_read_from_keepass_for_the_claude_hosts():
    play = next(p for p in yaml.safe_load((ANSIBLE_DIR / "secrets.yaml").read_text())
                if p["name"] == "Write the secrets from KeePass")
    facts = next(t for t in play["pre_tasks"] if t["name"] == "Read secrets from KeePass")["ansible.builtin.set_fact"]
    lookup = " ".join(str(facts["ollama_api_token"]).split())
    assert "secrets_claude_agent_ollama | bool" in lookup


def test_testbench_may_use_ollama():
    proxy = yaml.safe_load((ROLES_DIR / "reverse_proxy" / "defaults" / "main.yaml").read_text())
    assert "testbench" in proxy["reverse_proxy_ollama_clients"]

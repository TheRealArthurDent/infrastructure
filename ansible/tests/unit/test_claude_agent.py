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


def test_renovate_updates_the_claude_code_version():
    defaults_text = DEFAULTS.read_text()
    pinned = yaml.safe_load(defaults_text)["claude_agent_version"]
    config = json.loads((REPO_DIR / "renovate.json").read_text())
    found = []
    for manager in config.get("customManagers", []):
        if not any(re.search(p.strip("/"), "ansible/roles/claude_agent/defaults/main.yaml")
                   for p in manager["managerFilePatterns"]):
            continue
        for pattern in manager["matchStrings"]:
            # Renovate's named groups (?<name>...) are (?P<name>...) in Python
            pattern = re.sub(r"\(\?<(?=[A-Za-z])", "(?P<", pattern)
            for match in re.finditer(pattern, defaults_text):
                found.append(match.groupdict())
    assert found, "no Renovate custom manager matches claude_agent_version"
    (dep,) = found
    assert dep["currentValue"] == pinned
    assert (dep.get("datasource") or "npm") == "npm"
    assert dep.get("depName") == "@anthropic-ai/claude-code"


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


def test_claude_gets_a_fixed_uid_no_container_uses():
    defaults = yaml.safe_load(DEFAULTS.read_text())
    # 1000 Paperless, 1001 Gotenberg, 1002 restic, 472 Grafana, 70 Postgres, 100/101 Telegraf/nginx
    assert defaults["claude_agent_uid"] not in {70, 100, 101, 472, 1000, 1001, 1002}
    assert defaults["claude_agent_uid"] >= 1000

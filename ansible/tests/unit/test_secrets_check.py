"""bootstrap.yaml runs without KeePass: the secrets_check role only checks the files secrets.yaml wrote.

secrets.yaml (KeePass, run from the dev machine) writes every secret file of a host; bootstrap.yaml, which may run on
a host without any KeePass database (testbench), checks that they are there before the stack mounts them, and reads
back the few values the roles need that stay out of the repo (secrets/host_values.json).
"""
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ANSIBLE_DIR = Path(__file__).parents[2]
SECRETS_ROLE = ANSIBLE_DIR / "roles" / "secrets"

# What a raspi-like host with an sftp backup has, as (path, uid, gid, mode)
FILES = [
    ("/etc/docker/infrastructure/secrets/pihole_api_password", 0, 0, 0o600),
    ("/etc/docker/infrastructure/secrets/outbound_api_password", 0, 0, 0o600),
    ("/etc/docker/infrastructure/secrets/containermon_notification_url", 0, 0, 0o600),
    ("/etc/docker/infrastructure/secrets/restic_passphrase", 0, 0, 0o600),
    ("/etc/docker/infrastructure/secrets/host_values.json", 0, 0, 0o600),
    ("/etc/docker/infrastructure/resticprofile/.ssh/id_ed25519", 0, 0, 0o600),
    ("/etc/docker/infrastructure/resticprofile/.ssh/id_ed25519.pub", 0, 0, 0o644),
    ("/etc/docker/smart-home/.env", 0, 0, 0o600),
    ("/etc/docker/smart-home/secrets/deconz_vnc_password", 0, 0, 0o600),
    ("/etc/docker/smart-home/secrets/mosquitto_password", 0, 0, 0o600),
    ("/etc/docker/smart-home/secrets/mosquitto_homeassistant_password", 0, 0, 0o600),
    ("/etc/docker/smart-home/secrets/mosquitto_shelly_password", 0, 0, 0o600),
    ("/etc/docker/smart-home/secrets/mosquitto_deepthought_password", 0, 0, 0o600),
    ("/etc/docker/smart-home/secrets/homeassistant_secrets.yaml", 0, 0, 0o600),
]
# What a host running OpenCloud adds
OPENCLOUD_FILES = [
    ("/etc/docker/opencloud/secrets/admin_password", 1000, 0, 0o400),
]
HOST_VALUES = {"dungeon_ssh_port": "2222"}
VARS = {
    "stack_components": ["pihole", "outbound", "healthmonitor", "resticprofile"],
    "resticprofile_repository_is_sftp": True,
    "resticprofile_offsite_enabled": False,
    "secrets_smart_home_env": True,
    "secrets_opencloud": False,
    "secrets_paperless": False,
    "secrets_paperless_ai": False,
    "secrets_claude_agent": False,
    "secrets_power_meter": False,
    "secrets_ollama": False,
}


def write_files(root, files=FILES, host_values=HOST_VALUES):
    for path, uid, gid, mode in files:
        target = root / path.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(host_values) if path.endswith("host_values.json") else "LEAKCANARY-value\n")
        os.chown(target, uid, gid)
        target.chmod(mode)


def run_check(tmp_path, root, extra_vars=None, post_tasks=()):
    playbook = tmp_path / "play.yaml"
    playbook.write_text(yaml.safe_dump([{
        "name": "Check",
        "hosts": "localhost",
        "gather_facts": False,
        "vars": {**VARS, "secrets_check_root": str(root), **(extra_vars or {})},
        "roles": ["secrets_check"],
        "post_tasks": list(post_tasks),
    }], sort_keys=False))
    env = {**os.environ, "ANSIBLE_ROLES_PATH": str(ANSIBLE_DIR / "roles"), "ANSIBLE_NOCOLOR": "1"}
    return subprocess.run(["ansible-playbook", "-i", "localhost,", "-c", "local", "-v", str(playbook)],
                          cwd=tmp_path, capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL,
                          timeout=300)


def output(result):
    return result.stdout + result.stderr


needs_root = pytest.mark.skipif(os.geteuid() != 0, reason="sets file owners")


@needs_root
def test_passes_when_every_file_is_there_and_reads_the_host_values(tmp_path):
    root = tmp_path / "root"
    write_files(root)

    result = run_check(tmp_path, root, post_tasks=[{
        "name": "Check the host values",
        "ansible.builtin.assert": {"that": ["dungeon_ssh_port | string == '2222'"]},
    }])

    assert result.returncode == 0, output(result)
    assert "changed=0" in result.stdout


@needs_root
@pytest.mark.parametrize("missing", [path for path, *_ in FILES])
def test_names_a_missing_file_and_how_to_write_it(tmp_path, missing):
    root = tmp_path / "root"
    write_files(root, [f for f in FILES if f[0] != missing])

    result = run_check(tmp_path, root)

    assert result.returncode != 0
    assert missing in output(result)
    assert "secrets.yaml" in output(result)


@needs_root
def test_claude_on_the_host_needs_its_environment_file(tmp_path):
    # testbench (claude_agent role): the tokens of gh and ha-mcp, read by systemd as root, by nobody else
    root = tmp_path / "root"
    write_files(root)

    result = run_check(tmp_path, root, extra_vars={"secrets_claude_agent": True})
    assert result.returncode != 0
    assert "/etc/claude-agent/env" in output(result)

    write_files(root, [("/etc/claude-agent/env", 0, 0, 0o600)])
    result = run_check(tmp_path, root, extra_vars={"secrets_claude_agent": True})
    assert result.returncode == 0, output(result)


@needs_root
def test_the_power_meter_needs_its_mosquitto_password_readable_by_claude(tmp_path):
    # deepthought: the password of its read-only Mosquitto user, for the power readings of its Shelly plug
    root = tmp_path / "root"
    write_files(root)

    result = run_check(tmp_path, root, extra_vars={"secrets_power_meter": True})
    assert result.returncode != 0
    assert "/etc/power-meter/mosquitto_password" in output(result)

    write_files(root, [("/etc/power-meter/mosquitto_password", 0, 1500, 0o640)])
    result = run_check(tmp_path, root, extra_vars={"secrets_power_meter": True})
    assert result.returncode == 0, output(result)


@needs_root
def test_refuses_an_empty_file(tmp_path):
    root = tmp_path / "root"
    write_files(root)
    (root / "etc/docker/infrastructure/secrets/restic_passphrase").write_text("")

    result = run_check(tmp_path, root)

    assert result.returncode != 0
    assert "/etc/docker/infrastructure/secrets/restic_passphrase" in output(result)


@needs_root
def test_refuses_a_secret_file_others_can_read(tmp_path):
    root = tmp_path / "root"
    write_files(root)
    (root / "etc/docker/smart-home/.env").chmod(0o644)

    result = run_check(tmp_path, root)

    assert result.returncode != 0
    assert "/etc/docker/smart-home/.env" in output(result)


@needs_root
def test_refuses_a_file_of_the_wrong_owner(tmp_path):
    root = tmp_path / "root"
    write_files(root)
    os.chown(root / "etc/docker/infrastructure/secrets/containermon_notification_url", 1000, 0)

    result = run_check(tmp_path, root)

    assert result.returncode != 0
    assert "/etc/docker/infrastructure/secrets/containermon_notification_url" in output(result)


@needs_root
@pytest.mark.parametrize("missing", [path for path, *_ in OPENCLOUD_FILES])
def test_opencloud_needs_its_files_owned_by_its_container_user(tmp_path, missing):
    root = tmp_path / "root"
    write_files(root, FILES + [f for f in OPENCLOUD_FILES if f[0] != missing])

    result = run_check(tmp_path, root, extra_vars={"secrets_opencloud": True})
    assert result.returncode != 0
    assert missing in output(result)

    write_files(root, OPENCLOUD_FILES)
    result = run_check(tmp_path, root, extra_vars={"secrets_opencloud": True})
    assert result.returncode == 0, output(result)


@needs_root
def test_paperless_using_ollama_needs_the_token_owned_by_its_container_user(tmp_path):
    # dungeon: Paperless sends the bearer token of local-ai's Ollama for its AI suggestions (homelab-security#15)
    root = tmp_path / "root"
    write_files(root)
    token = "/etc/docker/paperless/secrets/ollama_api_token"
    gpt_token = "/etc/docker/paperless/secrets/paperless_gpt_api_token"

    result = run_check(tmp_path, root, extra_vars={"secrets_paperless_ai": True})
    assert result.returncode != 0
    assert token in output(result)

    write_files(root, [(token, 0, 0, 0o400), (gpt_token, 1000, 0, 0o400)])
    result = run_check(tmp_path, root, extra_vars={"secrets_paperless_ai": True})
    assert result.returncode != 0

    write_files(root, [(token, 1000, 0, 0o400)])
    os.remove(root / gpt_token.lstrip("/"))
    result = run_check(tmp_path, root, extra_vars={"secrets_paperless_ai": True})
    assert result.returncode != 0
    assert gpt_token in output(result)

    write_files(root, [(gpt_token, 1000, 0, 0o400)])
    result = run_check(tmp_path, root, extra_vars={"secrets_paperless_ai": True})
    assert result.returncode == 0, output(result)


@needs_root
def test_a_host_without_the_parts_needs_none_of_their_files(tmp_path):
    root = tmp_path / "root"
    root.mkdir()

    result = run_check(tmp_path, root, {"stack_components": [], "secrets_smart_home_env": False})

    assert result.returncode == 0, output(result)


@needs_root
def test_the_host_values_stay_out_of_the_log(tmp_path):
    root = tmp_path / "root"
    offsite = [("/etc/docker/infrastructure/secrets/restic_offsite_passphrase", 0, 0, 0o600),
               ("/etc/docker/infrastructure/resticprofile/.ssh/id_offsite", 0, 0, 0o600),
               ("/etc/docker/infrastructure/resticprofile/.ssh/id_offsite.pub", 0, 0, 0o644)]
    values = {**HOST_VALUES, "resticprofile_offsite_host": "LEAKCANARY-offsite.example.org",
              "resticprofile_offsite_user": "LEAKCANARY-user"}
    write_files(root, FILES + offsite, values)

    result = run_check(tmp_path, root, {"resticprofile_offsite_enabled": True}, post_tasks=[{
        "name": "Check the offsite values",
        "ansible.builtin.assert": {
            "that": ["resticprofile_offsite_user == 'LEAKCANARY-user'",
                     "resticprofile_offsite_host == 'LEAKCANARY-offsite.example.org'"],
            "quiet": True},
    }])

    assert result.returncode == 0, output(result)
    assert "LEAKCANARY" not in output(result)


def tasks_where(tasks, predicate):
    found = []
    for task in tasks:
        if predicate(task):
            found.append(task)
        for key in ("block", "rescue", "always"):
            found += tasks_where(task.get(key, []), predicate)
    return found


def test_checks_every_file_the_secrets_role_writes():
    # A file secrets.yaml writes but bootstrap.yaml doesn't check would be missed on a host that never ran it.
    role = yaml.safe_load((SECRETS_ROLE / "tasks" / "main.yaml").read_text())
    written = {task["ansible.builtin.copy"]["dest"] for task in tasks_where(role, lambda t: "ansible.builtin.copy" in t)}
    checked = (SECRETS_ROLE / "vars" / "main.yaml").read_text()
    assert written
    assert {path for path in written if f"'{path}'" not in checked} == set()

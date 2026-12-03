"""The stack's containers read their passwords and tokens as Compose secrets, not from .env files.

A Compose secret is a file the container sees at /run/secrets/<name>: Compose neither interpolates nor quotes it. The
Pi-hole image reads WEBPASSWORD_FILE (a secret name below /run/secrets); container-mon reads no file, so a shell in
its entrypoint loads the notification URL from the secret before it starts. The secrets role writes the files
(secrets.yaml); the apps of smart-home and private-cloud get theirs there as well.
"""
import subprocess
from pathlib import Path

import pytest
import yaml

from render import ROLES_DIR, rendered_tree

SECRETS_ROLE = ROLES_DIR / "secrets"
SECRETS_DIR = "/etc/docker/infrastructure/secrets"
# The old .env files of infrastructure's own containers, which the secrets role now removes
OLD_ENV_FILES = [
    "/etc/docker/infrastructure/.env",
    "/etc/docker/infrastructure/.outbound.env",
    "/etc/docker/infrastructure/.healthmonitor.env",
    # OpenCloud reads its admin password as a Compose secret (private-cloud#49)
    "/etc/docker/opencloud/.env",
]


def role_tasks():
    """Every task of the secrets role, blocks flattened."""
    pending = list(yaml.safe_load((SECRETS_ROLE / "tasks" / "main.yaml").read_text()))
    found = []
    while pending:
        task = pending.pop(0)
        found.append(task)
        for key in ("block", "rescue", "always"):
            pending[:0] = task.get(key, [])
    return found


def copy_task(dest):
    tasks = [t for t in role_tasks() if t.get("ansible.builtin.copy", {}).get("dest") == dest]
    assert len(tasks) == 1, f"{len(tasks)} copy tasks write {dest}"
    return tasks[0]


@pytest.fixture(scope="module")
def compose(tmp_path_factory):
    """host -> the merged compose file the stack role renders for it."""
    hosts = {}
    for host in ("raspi", "dungeon", "testbench"):
        tree = rendered_tree(tmp_path_factory.mktemp(host), host)
        hosts[host] = yaml.safe_load(tree["docker-compose.yaml"])
    return hosts


PIHOLES = [("raspi", "pihole"), ("raspi", "outbound"), ("dungeon", "outbound"), ("testbench", "pihole"),
           ("testbench", "outbound")]


@pytest.mark.parametrize(("host", "service"), PIHOLES)
def test_pihole_reads_its_password_from_a_secret(compose, host, service):
    secret = f"{service}_api_password"
    container = compose[host]["services"][service]
    assert "env_file" not in container
    assert container["secrets"] == [secret]
    # The image reads /run/secrets/<WEBPASSWORD_FILE> into FTLCONF_webserver_api_password
    assert container["environment"]["WEBPASSWORD_FILE"] == secret
    assert "FTLCONF_webserver_api_password" not in container["environment"]
    assert compose[host]["secrets"][secret] == {"file": f"{SECRETS_DIR}/{secret}"}


@pytest.mark.parametrize("host", ["raspi", "dungeon", "testbench"])
def test_healthmonitor_reads_its_notification_url_from_a_secret(compose, host):
    container = compose[host]["services"]["healthmonitor"]
    assert "env_file" not in container
    assert container["secrets"] == ["containermon_notification_url"]
    assert compose[host]["secrets"]["containermon_notification_url"] == {
        "file": f"{SECRETS_DIR}/containermon_notification_url"}
    assert not [v for v in container["environment"] if v.startswith("CONTAINERMON_NOTIFICATION_URL")]


def entrypoint_script(compose):
    entrypoint = compose["raspi"]["services"]["healthmonitor"]["entrypoint"]
    assert entrypoint[:2] == ["/bin/sh", "-c"], entrypoint
    assert len(entrypoint) == 3, entrypoint
    # Compose turns $$ into $ before the shell sees the script
    return entrypoint[2].replace("$$", "$")


@pytest.mark.parametrize("url", [
    "discord://tok$en`x`'\"\\ #@123",
    "discord://token@123|generic://example.org/?a=1&b=$HOME",
])
def test_healthmonitor_entrypoint_hands_the_url_over_unchanged(compose, tmp_path, url):
    secrets = tmp_path / "run" / "secrets"
    secrets.mkdir(parents=True)
    # Written without a trailing newline, as by the secrets role
    (secrets / "containermon_notification_url").write_text(url)
    app = tmp_path / "app"
    app.mkdir()
    binary = app / "container-mon"
    binary.write_text('#!/bin/sh\nprintf "%s|%s" "$CONTAINERMON_NOTIFICATION_URL" "$*"\n')
    binary.chmod(0o755)
    script = entrypoint_script(compose)
    assert "/run/secrets/containermon_notification_url" in script
    assert "exec /app/container-mon" in script
    script = script.replace("/run/secrets/", f"{secrets}/").replace("/app/container-mon", str(binary))
    result = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, check=True,
                            env={"PATH": "/usr/bin:/bin"})
    assert result.stdout == f"{url}|"


def test_healthmonitor_entrypoint_fails_without_the_secret(compose, tmp_path):
    script = entrypoint_script(compose).replace("/run/secrets/", f"{tmp_path}/missing/")
    script = script.replace("/app/container-mon", "/bin/true")
    result = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True, check=False)
    assert result.returncode != 0


def test_the_secrets_role_writes_the_notification_url_without_newline():
    task = copy_task(f"{SECRETS_DIR}/containermon_notification_url")
    args = task["ansible.builtin.copy"]
    assert args["content"] == "{{ containermonitor_notification_url }}"
    assert (args["owner"], args["group"], args["mode"]) == ("root", "root", "0600")
    assert task["when"] == "'healthmonitor' in stack_components"
    assert task["no_log"] is True


def test_the_secrets_role_writes_no_env_file_for_infrastructure():
    for dest in OLD_ENV_FILES:
        assert not [t for t in role_tasks() if t.get("ansible.builtin.copy", {}).get("dest") == dest], dest


def test_the_secrets_role_removes_the_old_env_files():
    removals = [t["ansible.builtin.file"] for t in role_tasks()
                if t.get("ansible.builtin.file", {}).get("state") == "absent"]
    removed = {path for args in removals for path in ([args["path"]] if "{{" not in args["path"] else [])}
    loops = [t for t in role_tasks() if t.get("ansible.builtin.file", {}).get("state") == "absent" and "loop" in t]
    removed |= {path for t in loops for path in t["loop"]}
    assert set(OLD_ENV_FILES) <= removed


def test_no_template_reads_an_old_env_file():
    for template in ROLES_DIR.glob("*/templates/docker-compose.yaml.j2"):
        text = template.read_text()
        for path in OLD_ENV_FILES:
            assert path not in text, f"{template}: {path}"


# The files the apps of smart-home and private-cloud read as Compose secrets or from the host:
# path -> (content expression, owner, mode, when)
APP_FILES = {
    "/etc/docker/smart-home/secrets/deconz_vnc_password":
        ("{{ deconz_vnc_password }}", "root", "0600", "secrets_smart_home_env | bool"),
    "/etc/docker/smart-home/secrets/mosquitto_password":
        ("{{ mosquitto_password }}", "root", "0600", "secrets_smart_home_env | bool"),
    "/etc/docker/smart-home/secrets/mosquitto_homeassistant_password":
        ("{{ mosquitto_homeassistant_password }}", "root", "0600", "secrets_smart_home_env | bool"),
    "/etc/docker/opencloud/secrets/admin_password":
        ("{{ opencloud_admin_password }}", "{{ secrets_opencloud_uid }}", "0400", "secrets_opencloud | bool"),
}


def block_condition(dest):
    """The when of the block holding the task that writes dest."""
    pending = [(t, None) for t in yaml.safe_load((SECRETS_ROLE / "tasks" / "main.yaml").read_text())]
    while pending:
        task, inherited = pending.pop(0)
        when = task.get("when", inherited)
        if task.get("ansible.builtin.copy", {}).get("dest") == dest:
            return when
        for key in ("block", "rescue", "always"):
            pending[:0] = [(t, when) for t in task.get(key, [])]
    raise AssertionError(f"nothing writes {dest}")


@pytest.mark.parametrize("dest", APP_FILES)
def test_the_apps_get_their_secret_files(dest):
    content, owner, mode, when = APP_FILES[dest]
    task = copy_task(dest)
    args = task["ansible.builtin.copy"]
    # The value as is, no trailing newline
    assert args["content"] == content
    assert (args["owner"], args["group"], args["mode"]) == (owner, "root", mode)
    assert task["no_log"] is True
    assert block_condition(dest) == when


def test_home_assistant_gets_its_secrets_as_yaml():
    dest = "/etc/docker/smart-home/secrets/homeassistant_secrets.yaml"
    task = copy_task(dest)
    args = task["ansible.builtin.copy"]
    assert "to_json" in args["content"], "every value must be quoted for YAML"
    assert (args["owner"], args["group"], args["mode"]) == ("root", "root", "0600")
    assert task["no_log"] is True
    assert block_condition(dest) == "secrets_smart_home_env | bool"


def test_opencloud_owner_is_its_container_user():
    defaults = yaml.safe_load((SECRETS_ROLE / "defaults" / "main.yaml").read_text())
    # private-cloud's opencloud/docker-compose.yaml runs the container as 1000:1000
    assert defaults["secrets_opencloud_uid"] == 1000


def test_app_secret_directories_are_roots_alone():
    for directory in ("/etc/docker/smart-home/secrets", "/etc/docker/opencloud/secrets"):
        tasks = [t["ansible.builtin.file"] for t in role_tasks()
                 if t.get("ansible.builtin.file", {}).get("path") == directory]
        assert len(tasks) == 1, directory
        assert (tasks[0]["owner"], tasks[0]["group"], tasks[0]["mode"], tasks[0]["state"]) == (
            "root", "root", "0700", "directory"), directory

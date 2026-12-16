"""Awkward secrets from KeePass reach the containers unchanged.

Runs the real path of secrets.yaml on localhost: its task "Read secrets from KeePass" verbatim against a throwaway
KDBX holding awkward values (tests/unit/secret_values.py), then the .env tasks of the secrets role verbatim (only
their dest moved to a temporary directory), then reads each .env file with Docker Compose. That covers Jinja (a
KeePass value is never rendered as a template), the .env syntax and Compose's interpolation of $ in one go.
"""
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from pykeepass import create_database

from secret_values import AWKWARD, AWKWARD_VNC, compose_available, compose_reads

ANSIBLE_DIR = Path(__file__).parents[2]
SECRETS_ROLE = ANSIBLE_DIR / "roles" / "secrets"
# The master password is awkward too; it comes from the environment, as with bin/with-keepass.
PASSWORD = "master {{ 7 * 6 }} $HOME ' \" \\ #"
ENV_DIRS = ("/etc/docker/infrastructure/", "/etc/docker/smart-home/", "/etc/docker/opencloud/")

# Compose secret files, read by the containers (or the app roles) as they are
SECRET_FILES = (
    "/etc/docker/infrastructure/secrets/pihole_api_password",
    "/etc/docker/infrastructure/secrets/outbound_api_password",
    "/etc/docker/infrastructure/secrets/containermon_notification_url",
    "/etc/docker/smart-home/secrets/deconz_vnc_password",
    "/etc/docker/smart-home/secrets/mosquitto_password",
    "/etc/docker/smart-home/secrets/mosquitto_homeassistant_password",
    "/etc/docker/smart-home/secrets/mosquitto_shelly_password",
    "/etc/docker/smart-home/secrets/mosquitto_deepthought_password",
    "/etc/docker/smart-home/secrets/homeassistant_secrets.yaml",
    "/etc/docker/opencloud/secrets/admin_password",
)

pytestmark = pytest.mark.skipif(not compose_available(), reason="needs the docker compose CLI (no daemon)")


def tasks_where(tasks, predicate):
    """The tasks in a task list, blocks included, for which predicate holds."""
    found = []
    for task in tasks:
        if predicate(task):
            found.append(task)
        for key in ("block", "rescue", "always"):
            found += tasks_where(task.get(key, []), predicate)
    return found


def secrets_play():
    return next(play for play in yaml.safe_load((ANSIBLE_DIR / "secrets.yaml").read_text())
                if play["name"] == "Write the secrets from KeePass")


def secrets_tasks(out):
    """The secrets role's checks of the secret values and its .env tasks, with dest moved into out."""
    role = yaml.safe_load((SECRETS_ROLE / "tasks" / "main.yaml").read_text())
    checks = tasks_where(role, lambda task: "ansible.builtin.assert" in task and "secret" in task["name"].lower())
    assert checks, "the secrets role checks no secret values"
    env_tasks = tasks_where(
        role, lambda task: str(task.get("ansible.builtin.copy", {}).get("dest", "")).startswith(ENV_DIRS)
        and ".env" in task["ansible.builtin.copy"]["dest"])
    assert len(env_tasks) == 1, [task["name"] for task in env_tasks]
    file_tasks = tasks_where(
        role, lambda task: str(task.get("ansible.builtin.copy", {}).get("dest", "")).startswith(SECRET_FILES))
    assert len(file_tasks) == len(SECRET_FILES), [task["name"] for task in file_tasks]
    for task in env_tasks + file_tasks:
        copy = task["ansible.builtin.copy"]
        copy["dest"] = str(out / copy["dest"].removeprefix("/etc/docker/").replace("/", "_"))
        copy.pop("owner", None)
        copy.pop("group", None)
        task.pop("when", None)
    return checks + env_tasks + file_tasks


# KeePass entries the secrets role writes into secret files; the VNC one takes fewer characters.
GENERAL = ["pihole", "outbound", "webhook_id", "webhook_token", "restic", "mosquitto",
           "mosquitto_homeassistant", "mosquitto_shelly", "mosquitto_deepthought", "opencloud", "ha_webhook_id",
           "ha_webhook_token", "fritzbox_username", "fritzbox_password"]
SPECIAL = {"vnc": AWKWARD_VNC}
# Three runs give every awkward value at least one general entry.
OFFSETS = [0, len(GENERAL), 2 * len(GENERAL)]


def secrets(offset):
    """One awkward value per KeePass entry; offset shifts which entry gets which."""
    values = {name: AWKWARD[(offset + index) % len(AWKWARD)] for index, name in enumerate(GENERAL)}
    for index, (name, candidates) in enumerate(SPECIAL.items()):
        values[name] = candidates[(offset + index) % len(candidates)]
    return values


def make_kdbx(path, values):
    defaults = yaml.safe_load((SECRETS_ROLE / "defaults" / "main.yaml").read_text())
    kp = create_database(str(path), password=PASSWORD)

    def group(name, parent=None):
        return kp.add_group(parent or kp.root_group, name)

    def entry(grp, title, password="", **fields):
        # pykeepass looks for a duplicate by XPath, which a quote in the username breaks: set it afterwards.
        item = kp.add_entry(grp, title, "", password)
        item.username = fields.pop("username", "")
        for key, value in fields.items():
            item.set_custom_property(key, value)

    pihole = group("Pihole")
    entry(pihole, "pihole", values["pihole"])
    entry(pihole, "outbound", values["outbound"])
    discord = group("Discord")
    entry(discord, defaults["discord_docker_webhook_title"], id=values["webhook_id"], token=values["webhook_token"])
    entry(discord, defaults["discord_homeassistant_webhook_title"],
          id=values["ha_webhook_id"], token=values["ha_webhook_token"])
    entry(group("Backup"), defaults["resticprofile_passphrase_title"], values["restic"])
    smart_home = group("smart-home")
    entry(smart_home, "mosquitto", values["mosquitto"])
    entry(smart_home, "mosquitto homeassistant", values["mosquitto_homeassistant"])
    entry(smart_home, "mosquitto shelly", values["mosquitto_shelly"])
    entry(smart_home, "mosquitto deepthought", values["mosquitto_deepthought"])
    entry(smart_home, "FRITZ!Box Home Assistant", values["fritzbox_password"], username=values["fritzbox_username"])
    entry(group("deconz - Phoscon-GW", smart_home), "Deconz VNC", values["vnc"])
    entry(group("OpenCloud"), defaults["opencloud_admin_title"], values["opencloud"])
    kp.save()


def run_playbook(tmp_path, kdbx, tasks):
    play = secrets_play()
    read_secrets = next(task for task in play["pre_tasks"] if task["name"] == "Read secrets from KeePass")
    defaults = yaml.safe_load((SECRETS_ROLE / "defaults" / "main.yaml").read_text())
    playbook = tmp_path / "play.yaml"
    playbook.write_text(yaml.safe_dump([{
        "name": "Secrets",
        "hosts": "localhost",
        "gather_facts": False,
        "vars": {
            **defaults,
            **play["vars"],
            "keepass_db": str(kdbx),
            "keepass_password": "{{ lookup('ansible.builtin.env', 'TEST_KEEPASS_PASSWORD') }}",
            "keepass_key": "",
            "stack_components": ["pihole", "outbound", "resticprofile", "healthmonitor"],
            "resticprofile_repository_is_sftp": False,
            "resticprofile_offsite_enabled": False,
            "secrets_smart_home_env": True,
            "secrets_opencloud": True,
        },
        "tasks": [read_secrets, *tasks],
    }], sort_keys=False))
    env = {
        **os.environ,
        "ANSIBLE_CONFIG": str(ANSIBLE_DIR / "ansible.cfg"),
        "TEST_KEEPASS_PASSWORD": PASSWORD,
        "ANSIBLE_LOOKUP_PLUGINS": str(ANSIBLE_DIR / "lookup_plugins"),
        "ANSIBLE_FILTER_PLUGINS": str(SECRETS_ROLE / "filter_plugins"),
    }
    return subprocess.run(["ansible-playbook", "-i", "localhost,", "-c", "local", str(playbook)],
                          cwd=tmp_path, capture_output=True, text=True, env=env, check=False)


@pytest.mark.parametrize("offset", OFFSETS)
def test_awkward_keepass_values_reach_compose_unchanged(tmp_path, offset):
    values = secrets(offset)
    kdbx = tmp_path / "test.kdbx"
    make_kdbx(kdbx, values)
    out = tmp_path / "out"
    out.mkdir()
    result = run_playbook(tmp_path, kdbx, secrets_tasks(out))
    assert result.returncode == 0, result.stdout + result.stderr

    expected = {
        "smart-home_.env": {
            "DECONZ_DEVICE_TYPE": "ttyACM0",
        },
    }
    # No secret is left in an env file (smart-home#2): smart-home's holds only the deCONZ device, OpenCloud has none
    lines = (out / "smart-home_.env").read_text().splitlines()
    assert {line.split("=", 1)[0] for line in lines if "=" in line} == set(expected["smart-home_.env"])
    assert not (out / "opencloud_.env").exists()
    for name, keys in expected.items():
        from_env_file, interpolated = compose_reads(out / name, keys, tmp_path)
        assert from_env_file == keys, name
        assert interpolated == keys, name

    def read(name):
        return (out / name).read_text()

    # The Pi-hole image drops the trailing newline ($(<file)), setup-pihole.yaml strips it
    assert read("infrastructure_secrets_pihole_api_password") == values["pihole"] + "\n"
    assert read("infrastructure_secrets_outbound_api_password") == values["outbound"] + "\n"
    assert read("infrastructure_secrets_containermon_notification_url") == (
        f"discord://{values['webhook_token']}@{values['webhook_id']}")
    assert read("smart-home_secrets_deconz_vnc_password") == values["vnc"]
    assert read("smart-home_secrets_mosquitto_password") == values["mosquitto"]
    assert read("smart-home_secrets_mosquitto_homeassistant_password") == values["mosquitto_homeassistant"]
    assert read("smart-home_secrets_mosquitto_shelly_password") == values["mosquitto_shelly"]
    assert read("smart-home_secrets_mosquitto_deepthought_password") == values["mosquitto_deepthought"]
    assert yaml.safe_load(read("smart-home_secrets_homeassistant_secrets.yaml")) == {
        "discord_webhook_url":
            f"https://discord.com/api/webhooks/{values['ha_webhook_id']}/{values['ha_webhook_token']}",
        "fritzbox_username": values["fritzbox_username"],
        "fritzbox_password": values["fritzbox_password"]}
    assert read("opencloud_secrets_admin_password") == values["opencloud"]


def test_every_awkward_value_is_covered():
    covered = {value for offset in OFFSETS for value in secrets(offset).values()}
    assert set(AWKWARD) <= covered


@pytest.mark.parametrize(("entry", "value"), [
    ("vnc", "back\\slash"),
    ("pihole", "line\nbreak"),
    ("mosquitto", "tab\there"),
    ("mosquitto_homeassistant", "line\nbreak"),
    ("ha_webhook_token", "line\nbreak"),
    ("fritzbox_password", "line\nbreak"),
])
def test_values_the_consumers_cant_take_are_refused(tmp_path, entry, value):
    values = {**secrets(0), entry: value}
    kdbx = tmp_path / "test.kdbx"
    make_kdbx(kdbx, values)
    out = tmp_path / "out"
    out.mkdir()
    result = run_playbook(tmp_path, kdbx, secrets_tasks(out))
    assert result.returncode != 0
    assert not any(out.iterdir()), "no secret file may be written before the check"
    assert value not in result.stdout + result.stderr

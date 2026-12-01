"""secrets.yaml sees the variables its KeePass lookups and the secrets role decide on, for every host.

bootstrap.yaml gets them from the stack role and the components it imports (their defaults are play-wide).
secrets.yaml doesn't run the stack, so it must load those defaults itself: without them, the first lookup failed with
"'stack_components' is undefined". Runs the play of secrets.yaml against the real inventory, connected locally, with
the secrets role and the KeePass tasks swapped for a task that resolves those variables.
"""
import json
import os
import subprocess

import pytest
import yaml

from test_secret_env_files import ANSIBLE_DIR, secrets_play

# What the lookups and the secrets role's conditions read that the secrets role doesn't define itself
EXPRESSIONS = {
    "components": "{{ stack_components }}",
    "sftp": "{{ resticprofile_repository_is_sftp | bool }}",
    "offsite": "{{ resticprofile_offsite_enabled | bool }}",
    "writers": "{{ monitoring_writers }}",
    "files": "{{ secrets_files | map(attribute='path') }}",
}


def resolve(tmp_path, host):
    play = secrets_play()
    # The secrets role only for its defaults and vars, like the stack
    roles = [{"role": "secrets", "tags": "never"} if role == "secrets" else role for role in play["roles"]]
    playbook = tmp_path / "play.yaml"
    playbook.write_text(yaml.safe_dump([{
        "name": "Resolve",
        "hosts": "all",
        "gather_facts": False,
        "vars": play.get("vars", {}),
        "roles": roles,
        "tasks": [{"ansible.builtin.debug": {"msg": EXPRESSIONS}}],
    }]))
    env = {**os.environ, "ANSIBLE_STDOUT_CALLBACK": "json", "ANSIBLE_ROLES_PATH": str(ANSIBLE_DIR / "roles")}
    result = subprocess.run(
        ["ansible-playbook", "-i", str(ANSIBLE_DIR / "inventory"), "--limit", host, "-e", "ansible_connection=local",
         "-e", "ansible_become=false", str(playbook)],
        cwd=ANSIBLE_DIR, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    tasks = json.loads(result.stdout)["plays"][0]["tasks"]
    return tasks[-1]["hosts"][host]["msg"]


@pytest.mark.parametrize("host", ["raspi", "dungeon", "testbench"])
def test_secrets_yaml_resolves_what_the_secrets_role_decides_on(tmp_path, host):
    values = resolve(tmp_path, host)
    inventory = yaml.safe_load((ANSIBLE_DIR / f"inventory/host_vars/{host}.yaml").read_text()) or {}
    if "stack_components" in inventory:
        assert values["components"] == inventory["stack_components"]
    else:
        assert "pihole" in values["components"]
    assert "/etc/docker/infrastructure/secrets/restic_passphrase" in values["files"]

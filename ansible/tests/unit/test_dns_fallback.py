"""The host gets its DNS fallback before anything in the bootstrap needs name resolution.

Pi-hole is the network's DNS server and runs on the Pi itself. On a freshly installed Pi it doesn't exist yet,
so apt can't resolve deb.debian.org unless the fallback is in place and applied first.
"""
from pathlib import Path

import yaml

ANSIBLE_DIR = Path(__file__).parents[2]
BASE_TASKS = ANSIBLE_DIR / "roles" / "base" / "tasks" / "main.yaml"
FALLBACK_TASK = "Ensure the host falls back to another DNS server while Pi-hole is down"


def task_names(tasks):
    return [task.get("name") for task in tasks]


def test_dns_fallback_is_applied_before_the_first_package_install():
    tasks = yaml.safe_load(BASE_TASKS.read_text())
    names = task_names(tasks)
    fallback = names.index(FALLBACK_TASK)
    first_apt = next(i for i, task in enumerate(tasks) if "ansible.builtin.apt" in task)
    flush = next(
        (i for i, task in enumerate(tasks) if task.get("ansible.builtin.meta") == "flush_handlers"),
        None,
    )

    assert fallback < first_apt, "the DNS fallback must be written before the first apt task"
    assert flush is not None and fallback < flush < first_apt, (
        "NetworkManager must be reloaded (handlers flushed) between the DNS fallback and the first apt task"
    )


def test_base_is_the_first_role_after_ssh_in_bootstrap():
    plays = yaml.safe_load((ANSIBLE_DIR / "bootstrap.yaml").read_text())
    bootstrap = next(play for play in plays if play["name"] == "Bootstrap Raspberry Pi")
    roles = [role if isinstance(role, str) else role["role"] for role in bootstrap["roles"]]

    assert roles[:2] == ["ssh", "base"], "base sets up DNS, so it must run before any role that downloads"


# On a fresh Pi without Pi-hole, the Fritzbox answers for dungeon with its IPv6 address first. The resticprofile
# container has no IPv6 network, so ssh failed with "Network unreachable" and the restore with "unexpected EOF".
def test_backup_host_is_looked_up_as_ipv4_only():
    resticprofile_tasks = (ANSIBLE_DIR / "roles" / "resticprofile" / "tasks" / "main.yaml").read_text()

    assert "getent ahostsv4 {{ resticprofile_backup_host }}" in resticprofile_tasks


# A host without NetworkManager and without a Pi-hole of its own (deepthought, Debian from the netinst image) resolves
# through the DHCP server; it switches the fallback off, and the role leaves NetworkManager alone.
def test_dns_fallback_can_be_switched_off():
    tasks = yaml.safe_load(BASE_TASKS.read_text())
    fallback = next(task for task in tasks if task.get("name") == FALLBACK_TASK)
    assert fallback.get("when") == "base_dns_fallback_enabled | bool"
    defaults = yaml.safe_load((ANSIBLE_DIR / "roles" / "base" / "defaults" / "main.yaml").read_text())
    assert defaults["base_dns_fallback_enabled"] is True


# Only nginx (reverse_proxy) reads /etc/ssl/certs/dhparam.pem; a host without it could skip the parameters, whose
# 4096-bit generation can take an hour. deepthought runs nginx for Ollama since homelab-security#15.
def test_dh_parameters_can_be_switched_off():
    tasks = yaml.safe_load(BASE_TASKS.read_text())
    check = next(task for task in tasks if (task.get("name") or "").startswith("Check Diffie-Hellman"))
    # A skipped check registers no change, so the generation after it is skipped too
    assert check.get("when") == "base_dhparam_enabled | bool"
    defaults = yaml.safe_load((ANSIBLE_DIR / "roles" / "base" / "defaults" / "main.yaml").read_text())
    assert defaults["base_dhparam_enabled"] is True
    host_vars = yaml.safe_load((ANSIBLE_DIR / "inventory" / "host_vars" / "deepthought.yaml").read_text())
    assert host_vars["base_dhparam_enabled"] is True
    assert "reverse_proxy" in host_vars["stack_components"]

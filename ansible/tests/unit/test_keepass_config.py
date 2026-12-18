"""Where the playbooks find the KeePass database (raspberry#267), and how often they open it (raspberry#235)."""
import json
import subprocess
from pathlib import Path

import pytest
import yaml

ANSIBLE_DIR = Path(__file__).parents[2]
PLAYBOOKS = ["secrets.yaml", "bootstrap.yaml", "check-certificates.yaml", "setup-pihole.yaml", "setup-grafana.yaml",
             "onboard-shelly.yaml", "setup-shelly.yaml"]
LOCAL_CONFIG = "inventory/group_vars/all/local.yaml"
LOCAL_EXAMPLE = "inventory/group_vars/all/local.example.yaml"


# local.example.yaml is loaded as inventory vars too; the tests start from no configured databases, with testbench
# reading the raspberry database unless a test names another one.
NO_DATABASES = ["-e", '{"local_keepass_databases": {}}']
RASPBERRY = ["-e", "keepass_database=raspberry"]


def plays(playbook):
    return yaml.safe_load((ANSIBLE_DIR / playbook).read_text())


def keepass_var(name, *args):
    result = subprocess.run(
        ["ansible", "testbench", "-m", "ansible.builtin.debug", "-a", f"var={name}", *RASPBERRY, *args],
        cwd=ANSIBLE_DIR,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.mark.parametrize("playbook", PLAYBOOKS)
def test_playbooks_do_not_hard_code_keepass_paths(playbook):
    for play in plays(playbook):
        assert "keepass_db" not in play.get("vars", {})
        assert "keepass_key" not in play.get("vars", {})


def test_no_keepass_path_is_committed():
    # Paths depend on the user's file system, so they live in an ignored local file (raspberry#267).
    tracked = subprocess.run(
        ["git", "ls-files", "inventory"], cwd=ANSIBLE_DIR, capture_output=True, text=True, check=True
    ).stdout.split()
    for path in tracked:
        if path.endswith(".example.yaml"):
            continue
        text = (ANSIBLE_DIR / path).read_text()
        assert ".kdbx" not in text, path
        assert ".key" not in text, path


def test_local_config_is_ignored_by_git():
    result = subprocess.run(["git", "check-ignore", "-q", LOCAL_CONFIG], cwd=ANSIBLE_DIR)
    assert result.returncode == 0


def test_example_documents_the_local_config():
    example = yaml.safe_load((ANSIBLE_DIR / LOCAL_EXAMPLE).read_text())
    # The old keys stay documented as comments: the example is loaded as inventory vars too, and an active
    # local_keepass_db there would win over a user's local_keepass_databases.
    assert set(example) == {"local_keepass_databases", "local_root_ca_cert"}
    assert set(example["local_keepass_databases"]) == {"raspberry", "dungeon", "testbench", "deepthought", "ca"}


def test_root_ca_cert_comes_from_the_local_config_with_the_home_directory_expanded():
    out = keepass_var("root_ca_cert", "-e", "local_root_ca_cert=~/.keepass/rootCA.pem")
    assert f'"root_ca_cert": "{Path.home()}/.keepass/rootCA.pem"' in out


def test_root_ca_cert_is_empty_when_not_configured():
    assert '"root_ca_cert": ""' in keepass_var("root_ca_cert", "-e", "local_root_ca_cert=")


def test_keepass_paths_come_from_the_local_config(monkeypatch):
    monkeypatch.delenv("KEEPASS_DB", raising=False)
    monkeypatch.delenv("KEEPASS_KEY", raising=False)
    local = [*NO_DATABASES, "-e", "local_keepass_db=/data/my.kdbx", "-e", "local_keepass_key=/data/my.key"]
    assert '"keepass_db": "/data/my.kdbx"' in keepass_var("keepass_db", *local)
    assert '"keepass_key": "/data/my.key"' in keepass_var("keepass_key", *local)


def test_keepass_paths_are_empty_when_not_configured(monkeypatch):
    monkeypatch.delenv("KEEPASS_DB", raising=False)
    monkeypatch.delenv("KEEPASS_KEY", raising=False)
    unset = [*NO_DATABASES, "-e", "local_keepass_db=", "-e", "local_keepass_key="]
    assert '"keepass_db": ""' in keepass_var("keepass_db", *unset)
    assert '"keepass_key": ""' in keepass_var("keepass_key", *unset)


def test_keepass_paths_expand_the_home_directory(monkeypatch):
    monkeypatch.delenv("KEEPASS_DB", raising=False)
    out = keepass_var("keepass_db", *NO_DATABASES, "-e", "local_keepass_db=~/my.kdbx")
    assert f'"keepass_db": "{Path.home()}/my.kdbx"' in out


def test_keepass_paths_can_be_overridden_from_the_environment(monkeypatch):
    monkeypatch.setenv("KEEPASS_DB", "/tmp/other.kdbx")
    monkeypatch.setenv("KEEPASS_KEY", "/tmp/other.key")
    local = [*NO_DATABASES, "-e", "local_keepass_db=/data/my.kdbx", "-e", "local_keepass_key=/data/my.key"]
    assert '"keepass_db": "/tmp/other.kdbx"' in keepass_var("keepass_db", *local)
    assert '"keepass_key": "/tmp/other.key"' in keepass_var("keepass_key", *local)


def test_secrets_does_not_resolve_secrets_lazily():
    # Play vars are templated on every use, so a lookup there re-decrypts the database each time.
    for play in plays("secrets.yaml"):
        for name, value in play.get("vars", {}).items():
            assert "lookup('keepass'" not in str(value), name


def host_vars(**values):
    return ["-e", json.dumps(values)]


def test_named_database_comes_from_local_databases(monkeypatch):
    monkeypatch.delenv("KEEPASS_DB", raising=False)
    monkeypatch.delenv("KEEPASS_KEY", raising=False)
    args = host_vars(local_keepass_databases={"dungeon": {"db": "/d.kdbx", "key": ""}}, keepass_database="dungeon")
    assert '"keepass_db": "/d.kdbx"' in keepass_var("keepass_db", *args)
    assert '"keepass_key": ""' in keepass_var("keepass_key", *args)


def test_legacy_local_paths_are_the_raspberry_database(monkeypatch):
    monkeypatch.delenv("KEEPASS_DB", raising=False)
    monkeypatch.delenv("KEEPASS_KEY", raising=False)
    args = host_vars(local_keepass_db="/r.kdbx", local_keepass_key="/r.key", local_keepass_databases={})
    databases = keepass_var("keepass_databases", *args)
    assert '"db": "/r.kdbx"' in databases
    assert '"key": "/r.key"' in databases
    assert '"keepass_db": "/r.kdbx"' in keepass_var("keepass_db", *args)


def test_env_overrides_only_the_raspberry_database(monkeypatch):
    monkeypatch.setenv("KEEPASS_DB", "/tmp/o.kdbx")
    monkeypatch.setenv("KEEPASS_KEY", "/tmp/o.key")
    args = host_vars(
        local_keepass_databases={"dungeon": {"db": "/d.kdbx", "key": "/d.key"}, "raspberry": {"db": "/r.kdbx"}},
        keepass_database="dungeon",
    )
    assert '"keepass_db": "/d.kdbx"' in keepass_var("keepass_db", *args)
    assert '"keepass_ca_db": ""' in keepass_var("keepass_ca_db", *args)


def test_the_root_ca_has_a_database_of_its_own(monkeypatch):
    monkeypatch.delenv("KEEPASS_DB", raising=False)
    monkeypatch.delenv("KEEPASS_KEY", raising=False)
    args = host_vars(
        local_keepass_db="/r.kdbx",
        local_keepass_databases={"dungeon": {"db": "/d.kdbx", "key": ""}, "ca": {"db": "/ca.kdbx", "key": "/ca.key"}},
        keepass_database="dungeon",
    )
    assert '"keepass_ca_database": "ca"' in keepass_var("keepass_ca_database", *args)
    assert '"keepass_ca_db": "/ca.kdbx"' in keepass_var("keepass_ca_db", *args)
    assert '"keepass_ca_key": "/ca.key"' in keepass_var("keepass_ca_key", *args)


@pytest.mark.parametrize("playbook", ["setup-pihole.yaml", "setup-grafana.yaml"])
def test_only_check_certificates_opens_the_root_ca_database(playbook):
    # The API playbooks only need the public certificate, which they read from local_root_ca_cert (#10).
    text = (ANSIBLE_DIR / playbook).read_text()
    assert "keepass_ca_" not in text


def test_unconfigured_database_has_empty_paths(monkeypatch):
    monkeypatch.delenv("KEEPASS_DB", raising=False)
    args = host_vars(keepass_database="dungeon", local_keepass_databases={})
    assert '"keepass_db": ""' in keepass_var("keepass_db", *args)


SMART_HOME_KEYS = {
    "mosquitto_password", "deconz_vnc_password", "mosquitto_homeassistant_password", "homeassistant_discord_webhook_id",
    "homeassistant_discord_webhook_token", "mosquitto_shelly_password", "mosquitto_deepthought_password",
    "homeassistant_fritzbox_username", "homeassistant_fritzbox_password",
}
# The facts of the "Read secrets from KeePass" task -> the condition that switches their lookup on
SFTP = "'resticprofile' in stack_components and resticprofile_repository_is_sftp"
OFFSITE = "'resticprofile' in stack_components and resticprofile_offsite_enabled | bool"
OFFSITE_KEYS = ["resticprofile_offsite_passphrase", "resticprofile_offsite_host", "resticprofile_offsite_user",
                "resticprofile_offsite_ssh_private_key", "resticprofile_offsite_ssh_public_key"]
LOOKUP_CONDITIONS = {
    "pihole_password": "'pihole' in stack_components",
    "outbound_password": "'outbound' in stack_components",
    "discord_docker_webhook_id": "'healthmonitor' in stack_components",
    "discord_docker_webhook_token": "'healthmonitor' in stack_components",
    "restic_passphrase": "'resticprofile' in stack_components",
    "resticprofile_ssh_private_key": SFTP,
    "resticprofile_ssh_public_key": SFTP,
    "dungeon_ssh_port": SFTP,
    **{key: OFFSITE for key in OFFSITE_KEYS},
    **{key: "secrets_smart_home_env | bool" for key in SMART_HOME_KEYS},
    "opencloud_admin_password": "secrets_opencloud | bool",
    "paperless_secret_key": "secrets_paperless | bool",
    "paperless_db_password": "secrets_paperless | bool",
    "paperless_admin_password": "secrets_paperless | bool",
    "monitoring_grafana_admin_password": "'monitoring' in stack_components",
    "monitoring_agent_password": "'monitoring_agent' in stack_components",
    "discord_monitoring_webhook_id": "'monitoring' in stack_components",
    "discord_monitoring_webhook_token": "'monitoring' in stack_components",
    # Claude on testbench (claude_agent role): gh's token and the token of its Home Assistant user for ha-mcp
    "claude_agent_github_token": "secrets_claude_agent | bool",
    "claude_agent_homeassistant_token":
        "secrets_claude_agent | bool and claude_agent_homeassistant | default(true) | bool",
    # deepthought: its read-only Mosquitto user, for the power readings of its Shelly plug
    "power_meter_mosquitto_password": "secrets_power_meter | bool",
    # deepthought: the bearer token of local-ai's Ollama behind nginx (homelab-security#15); dungeon: the same token,
    # which Paperless sends for its AI suggestions; testbench: the same token, for Claude's local LLM MCP server
    "ollama_api_token": "secrets_ollama | bool or secrets_paperless_ai | bool or secrets_claude_agent_ollama | bool",
    # dungeon: the API token of paperless-gpt's Paperless user
    "paperless_gpt_api_token": "secrets_paperless_ai | bool",
}
# Looked up for every writer, only on the host running the monitoring component
WRITERS = "monitoring_writer_passwords"


def keepass_facts():
    play = next(play for play in plays("secrets.yaml") if play["name"] == "Write the secrets from KeePass")
    task = next(t for t in play["pre_tasks"] if t["name"] == "Read secrets from KeePass")
    return task["ansible.builtin.set_fact"]


def test_secrets_only_looks_up_what_the_host_needs():
    # A lookup of a part the host doesn't run would need an entry in the host's database (dungeon has no pihole).
    facts = keepass_facts()
    assert set(facts) == set(LOOKUP_CONDITIONS) | {WRITERS}
    writers = " ".join(str(facts[WRITERS]).split())
    assert "{%- if 'monitoring' in stack_components -%} {%- for writer in monitoring_writers -%}" in writers
    assert "group='Monitoring', title=monitoring_writer_title ~ ' ' ~ writer)" in writers
    assert "group='Monitoring', title=monitoring_writer_title ~ ' ' ~ inventory_hostname)" in str(
        facts["monitoring_agent_password"])
    for name, condition in LOOKUP_CONDITIONS.items():
        value = " ".join(str(facts[name]).split())
        assert value.startswith("{{ lookup('keepass'"), name
        assert value.endswith(f"if {condition} else '' }}}}"), name
    assert "title=discord_docker_webhook_title" in str(facts["discord_docker_webhook_id"])
    assert "title=discord_docker_webhook_title" in str(facts["discord_docker_webhook_token"])
    for field in ("id", "token"):
        assert f"group='Discord', title=discord_homeassistant_webhook_title, field='{field}'" in " ".join(
            str(facts[f"homeassistant_discord_webhook_{field}"]).split())
    assert "group='OpenCloud', title=opencloud_admin_title" in str(facts["opencloud_admin_password"])
    for name, title in (("paperless_secret_key", "paperless_secret_key_title"),
                        ("paperless_db_password", "paperless_db_title"),
                        ("paperless_admin_password", "paperless_admin_title"),
                        ("paperless_gpt_api_token", "paperless_gpt_title")):
        assert f"group='Paperless', title={title}" in str(facts[name]), name
    for name, title in (("mosquitto_shelly_password", "mosquitto shelly"),
                        ("mosquitto_deepthought_password", "mosquitto deepthought"),
                        ("power_meter_mosquitto_password", "mosquitto deepthought")):
        assert f"group='smart-home', title='{title}'" in " ".join(str(facts[name]).split()), name
    # Home Assistant's FRITZ!Box user, which wakes deepthought (TR-064)
    assert "group='smart-home', title='FRITZ!Box Home Assistant', field='username'" in " ".join(
        str(facts["homeassistant_fritzbox_username"]).split())
    password = " ".join(str(facts["homeassistant_fritzbox_password"]).split())
    assert "group='smart-home', title='FRITZ!Box Home Assistant')" in password
    assert "group='Monitoring', title=monitoring_grafana_admin_title" in str(
        facts["monitoring_grafana_admin_password"])
    assert "group='GitHub', title=claude_agent_github_title" in " ".join(str(facts["claude_agent_github_token"]).split())
    assert ("group='smart-home', title=claude_agent_homeassistant_title, field=claude_agent_homeassistant_field"
            in " ".join(str(facts["claude_agent_homeassistant_token"]).split()))


def test_restic_key_pair_comes_from_the_hosts_entry():
    facts = keepass_facts()
    for name, attachment in (("resticprofile_ssh_private_key", "id_ed25519"), ("resticprofile_ssh_public_key", "id_ed25519.pub")):
        value = " ".join(str(facts[name]).split())
        assert "title=resticprofile_ssh_key_title" in value, name
        assert "group='Backup'" in value, name
        assert f"attachment='{attachment}'" in value, name


def test_offsite_target_comes_from_its_entries():
    # #60: user name, URL (the host) and key pair of one entry, the passphrase of another
    facts = {name: " ".join(str(value).split()) for name, value in keepass_facts().items()}
    for name, part in (("resticprofile_offsite_host", "field='url'"), ("resticprofile_offsite_user", "field='username'"),
                       ("resticprofile_offsite_ssh_private_key", "attachment='id_ed25519'"),
                       ("resticprofile_offsite_ssh_public_key", "attachment='id_ed25519.pub'")):
        assert "group='Backup', title=resticprofile_offsite_title," in facts[name], name
        assert part in facts[name], name
    passphrase = facts["resticprofile_offsite_passphrase"]
    assert "group='Backup', title=resticprofile_offsite_passphrase_title" in passphrase
    assert "field=" not in passphrase


def test_pihole_passwords_come_from_the_pihole_group():
    # Both Pi-hole instances belong to the infrastructure, not to the smart-home stack.
    facts = keepass_facts()
    for name, title in (("pihole_password", "pihole"), ("outbound_password", "outbound")):
        value = " ".join(str(facts[name]).split())
        assert f"group='Pihole', title='{title}'" in value, name
        assert "field=" not in value, name


def test_restic_passphrase_is_the_entrys_password():
    value = " ".join(str(keepass_facts()["restic_passphrase"]).split())
    assert "group='Backup', title=resticprofile_passphrase_title" in value
    assert "field=" not in value


def test_testbench_has_its_own_database_with_the_default_titles():
    # testbench reads everything from testbench.kdbx under the same entry names as raspi; nothing of it stays in raspi's
    # database (its restic repository is throwaway, so changing raspi's passphrase doesn't touch it)
    testbench = yaml.safe_load((ANSIBLE_DIR / "inventory" / "host_vars" / "testbench.yaml").read_text())
    defaults = yaml.safe_load((ANSIBLE_DIR / "roles" / "secrets" / "defaults" / "main.yaml").read_text())
    titles = {name for name in defaults if name.endswith("_title")}
    assert titles == {
        "discord_docker_webhook_title", "discord_monitoring_webhook_title", "discord_homeassistant_webhook_title",
        "resticprofile_ssh_key_title", "resticprofile_passphrase_title",
        "resticprofile_offsite_title", "resticprofile_offsite_passphrase_title",
        "opencloud_admin_title",
        "paperless_secret_key_title", "paperless_db_title", "paperless_admin_title", "paperless_gpt_title",
        "monitoring_grafana_admin_title", "monitoring_writer_title",
        "claude_agent_github_title", "claude_agent_homeassistant_title",
        "ollama_api_token_title",
    }
    assert testbench["keepass_database"] == "testbench"
    assert titles.isdisjoint(testbench)


def test_secrets_writes_the_files_with_the_secrets_role():
    play = next(play for play in plays("secrets.yaml") if play["name"] == "Write the secrets from KeePass")
    # The stack only for its defaults (test_secrets_playbook.py): none of its tasks may run here
    assert play["roles"] == [{"role": "stack", "tags": "never"}, "secrets"]


@pytest.mark.parametrize("playbook", ["bootstrap.yaml", "setup-pihole.yaml", "setup-grafana.yaml", "update.yaml"])
def test_only_secrets_and_check_certificates_open_keepass(playbook):
    # Everything but these two runs without KeePass, so it can run on a host that has no database (testbench).
    texts = [(ANSIBLE_DIR / playbook).read_text()]
    texts += [(ANSIBLE_DIR / "tasks" / name).read_text() for name in ("configure_pihole_instance.yaml",
                                                                       "configure_grafana.yaml")]
    for text in texts:
        assert "lookup('keepass'" not in text
        assert "keepass_credentials" not in text
        assert "keepass_" not in text


def test_bootstrap_checks_the_secret_files_also_under_the_stack_tag():
    # bootstrap.yaml no longer writes secrets: it checks that secrets.yaml did, before the stack mounts the files.
    bootstrap = next(play for play in plays("bootstrap.yaml") if play["name"] == "Bootstrap Raspberry Pi")
    names = [r if isinstance(r, str) else r["role"] for r in bootstrap["roles"]]
    assert "secrets" not in names
    check = next(r for r in bootstrap["roles"] if isinstance(r, dict) and r.get("role") == "secrets_check")
    assert "stack" in check.get("tags", [])
    assert names.index("secrets_check") < names.index("stack")

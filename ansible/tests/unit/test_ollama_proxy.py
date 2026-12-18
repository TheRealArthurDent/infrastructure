"""Ollama on deepthought (local-ai) behind nginx (homelab-security#15).

Ollama publishes no port to the LAN; nginx serves it at
https://ollama.<host>, with the host certificate, only to the hosts in reverse_proxy_ollama_clients, only with the
bearer token from KeePass, and only the paths of inference (model management stays with local-ai's role, which uses
docker exec).
"""
import re

import jinja2
import pytest
import yaml

from render import ANSIBLE_DIR, rendered_tree

ROLES_DIR = ANSIBLE_DIR / "roles"
HOST_VARS = ANSIBLE_DIR / "inventory" / "host_vars"
TOKEN_FILE = "/etc/docker/infrastructure/nginx/ollama-api-token.conf"
RASPI_IP = "192.168.1.2"
DUNGEON_IP = "192.168.1.5"
TESTBENCH_IP = "192.168.1.7"
# A made-up token of the allowed characters
TOKEN = "test-token_" + "a" * 24


@pytest.fixture(scope="module")
def deepthought(tmp_path_factory):
    return rendered_tree(tmp_path_factory.mktemp("deepthought-ollama"), "deepthought")


@pytest.fixture(scope="module")
def dungeon(tmp_path_factory):
    return rendered_tree(tmp_path_factory.mktemp("dungeon-ollama"), "dungeon")


def host_vars(host):
    return yaml.safe_load((HOST_VARS / f"{host}.yaml").read_text())


def server_block(nginx_conf, name):
    match = re.search(r"server \{\s*listen\s+443 ssl;[^}]*server_name\s+" + re.escape(name) + r" [^}]*\}", nginx_conf)
    assert match, f"no server block for {name}"
    return match.group(0)


def secrets_task(name):
    pending = list(yaml.safe_load((ROLES_DIR / "secrets" / "tasks" / "main.yaml").read_text()))
    while pending:
        task = pending.pop(0)
        if task.get("name") == name:
            return task
        for key in ("block", "rescue", "always"):
            pending[:0] = task.get(key, [])
    raise AssertionError(f"no task {name!r} in the secrets role")


def test_deepthought_runs_nginx_with_the_ollama_vhost_and_its_certificate():
    values = host_vars("deepthought")
    assert "reverse_proxy" in values["stack_components"]
    assert values["reverse_proxy_vhosts"] == ["ollama"]
    assert values["certificate_check_subdomains"] == ["ollama"]
    # nginx reads the DH parameters (ssl-params.conf)
    assert values["base_dhparam_enabled"] is True
    assert values["secrets_ollama"] is True


def test_the_vhost_serves_ollama_with_the_host_certificate(deepthought):
    block = server_block(deepthought["nginx/nginx.conf"], "ollama.deepthought")
    assert "include             snippets/ssl-certificates.conf;" in block
    assert "include             snippets/ollama.conf;" in block


def test_the_token_check_is_read_from_the_file_the_secrets_role_writes(deepthought):
    assert "include             /etc/nginx/ollama-api-token.conf;" in deepthought["nginx/nginx.conf"]


def test_hosts_without_the_vhost_need_no_token_file(dungeon):
    assert "ollama" not in dungeon["nginx/nginx.conf"]


def test_only_the_clients_may_connect(deepthought):
    snippet = deepthought["nginx/snippets/ollama.conf"]
    allowed = re.findall(r"^allow\s+(\S+);", snippet, re.MULTILINE)
    assert allowed == [RASPI_IP, DUNGEON_IP, TESTBENCH_IP]
    assert re.search(r"^deny\s+all;", snippet, re.MULTILINE)


def test_the_clients_are_known_before_the_token_is_checked(deepthought):
    """The token check runs in nginx' rewrite phase, before allow/deny: a host outside the list must get 403 there
    too, so the answer never depends on the token it sent."""
    nginx_conf = deepthought["nginx/nginx.conf"]
    geo = re.search(r"geo \$ollama_client \{([^}]*)\}", nginx_conf)
    assert geo, "no geo block for the clients"
    entries = re.findall(r"^\s*(\S+)\s+(\d);", geo.group(1), re.MULTILINE)
    assert entries == [("default", "0"), (RASPI_IP, "1"), (DUNGEON_IP, "1"), (TESTBENCH_IP, "1")]
    snippet = deepthought["nginx/snippets/ollama.conf"]
    location = re.search(r"location ~ \S+ \{(.*?)\n\}", snippet, re.DOTALL).group(1)
    client_check = location.index("if ($ollama_client = 0)")
    token_check = location.index("if ($ollama_api_authorized = 0)")
    assert client_check < token_check
    assert "return 403;" in location[client_check:token_check]


def test_every_location_needs_the_token(deepthought):
    snippet = deepthought["nginx/snippets/ollama.conf"]
    # A location ends with a closing brace at the start of a line
    locations = re.findall(r"^location ([^{]+)\{(.*?)^\}", snippet, re.MULTILINE | re.DOTALL)
    assert locations
    for path, body in locations:
        if "return 404" in body:
            continue
        assert "if ($ollama_api_authorized = 0)" in body, path
        assert "return 401;" in body, path


def inference_location(snippet):
    match = re.search(r"location ~ (\S+) \{", snippet)
    assert match, "no regex location for the inference paths"
    return re.compile(match.group(1))


@pytest.mark.parametrize("path", [
    "/api/chat", "/api/generate", "/api/embed", "/api/embeddings", "/api/tags", "/api/show", "/api/ps",
    "/api/version", "/v1/chat/completions", "/v1/completions", "/v1/embeddings", "/v1/models",
    "/v1/models/qwen4-35b-a3b",
])
def test_inference_paths_reach_ollama(deepthought, path):
    snippet = deepthought["nginx/snippets/ollama.conf"]
    assert inference_location(snippet).search(path), path
    assert "set $ollama ollama:11434;" in snippet
    assert "proxy_pass http://$ollama$uri$is_args$args;" in snippet


@pytest.mark.parametrize("path", [
    "/api/pull", "/api/push", "/api/create", "/api/copy", "/api/delete", "/api/blobs/sha256:abc", "/",
    "/api/chat/../pull", "/v1/models/../../api/delete",
])
def test_model_management_stays_off_the_network(deepthought, path):
    snippet = deepthought["nginx/snippets/ollama.conf"]
    assert not inference_location(snippet).search(path), path
    assert re.search(r"location / \{\s*return 404;\s*\}", snippet)


def test_answers_are_streamed_and_may_take_long(deepthought):
    snippet = deepthought["nginx/snippets/ollama.conf"]
    assert "proxy_buffering off;" in snippet
    assert re.search(r"proxy_read_timeout \d+s;", snippet)
    # Pages for vision OCR, as base64 in the request
    assert re.search(r"client_max_body_size \d+M;", snippet)


def test_the_token_comes_from_keepass_only_on_hosts_with_ollama_or_its_paperless_client():
    play = next(p for p in yaml.safe_load((ANSIBLE_DIR / "secrets.yaml").read_text())
                if p["name"] == "Write the secrets from KeePass")
    facts = next(t for t in play["pre_tasks"] if t["name"] == "Read secrets from KeePass")["ansible.builtin.set_fact"]
    lookup = " ".join(str(facts["ollama_api_token"]).split())
    assert "group='Ollama', title=ollama_api_token_title" in lookup
    # deepthought serves Ollama; dungeon's Paperless sends the same token (a copy of the entry in its database)
    assert lookup.endswith(
        "if secrets_ollama | bool or secrets_paperless_ai | bool or secrets_claude_agent_ollama | bool else '' }}")


def test_the_token_is_checked_before_it_lands_in_the_nginx_config():
    task = secrets_task("Ensure the Ollama API token can be written into the nginx config")
    # Also where Paperless sends it: the same value has to pass nginx' check on deepthought
    assert task["when"] == ("secrets_ollama | bool or secrets_paperless_ai | bool"
                            " or secrets_claude_agent_ollama | bool")
    assert task["no_log"] is True
    # The message names the entry, never the value
    assert "{{ ollama_api_token }}" not in task["ansible.builtin.assert"]["fail_msg"]


@pytest.mark.parametrize("token,ok", [
    (TOKEN, True),
    ("short", False),
    ('abc"; } deny all; #' + "x" * 32, False),
    ("with space " + "x" * 32, False),
    ("x" * 32 + "\n", False),
    ("x" * 128, True),
    ("x" * 129, False),
])
def test_only_plain_long_tokens_pass_the_check(token, ok):
    task = secrets_task("Ensure the Ollama API token can be written into the nginx config")
    conditions = task["ansible.builtin.assert"]["that"]
    env = jinja2.Environment()
    env.tests["match"] = lambda value, pattern: re.match(pattern, value) is not None
    result = all(env.compile_expression(c)(ollama_api_token=token) for c in conditions)
    assert result is ok


def test_the_token_file_maps_the_bearer_header():
    task = secrets_task("Create the Ollama API token for nginx")
    args = task["ansible.builtin.copy"]
    assert task["no_log"] is True
    assert task["when"] == "secrets_ollama | bool"
    assert args["dest"] == TOKEN_FILE
    assert (args["owner"], args["group"], args["mode"]) == ("root", "root", "0600")
    content = jinja2.Template(args["content"]).render(ollama_api_token=TOKEN)
    assert "map $http_authorization $ollama_api_authorized {" in content
    assert re.search(r"^\s*default\s+0;", content, re.MULTILINE)
    assert re.search(r'^\s*"Bearer ' + TOKEN + r'"\s+1;', content, re.MULTILINE)


def test_bootstrap_checks_the_token_file():
    files = (ROLES_DIR / "secrets" / "vars" / "main.yaml").read_text()
    assert f"{{'path': '{TOKEN_FILE}', 'when': secrets_ollama | bool}}" in files


def test_secrets_ollama_is_off_by_default():
    defaults = yaml.safe_load((ROLES_DIR / "secrets" / "defaults" / "main.yaml").read_text())
    assert defaults["secrets_ollama"] is False
    assert defaults["ollama_api_token_title"] == "API token"


def test_the_clients_are_raspi_dungeon_and_testbench_by_default():
    defaults = yaml.safe_load((ROLES_DIR / "reverse_proxy" / "defaults" / "main.yaml").read_text())
    # Home Assistant, Paperless, and Claude's local LLM MCP server on testbench
    assert defaults["reverse_proxy_ollama_clients"] == ["raspi", "dungeon", "testbench"]


def test_pihole_resolves_the_vhost():
    config = yaml.safe_load((ANSIBLE_DIR / "configs" / "pihole.yaml").read_text())
    lan = next(i for i in config["pihole_instances"] if i["name"] == "pihole" and "raspi" in i["hosts"])
    assert {"domain": "ollama.deepthought", "target": "deepthought"} in lan["cname_records"]


def test_no_secret_value_is_part_of_the_snippet():
    snippet = (ROLES_DIR / "reverse_proxy" / "templates" / "nginx" / "snippets" / "ollama.conf.j2").read_text()
    assert "Bearer" not in snippet
    assert "ollama_api_token" not in snippet


def test_hosts_without_the_vhost_render_no_snippet(tmp_path):
    """A host without raspi and dungeon in its inventory (Molecule's dungeon-trixie) must not need their addresses."""
    tree = rendered_tree(tmp_path, "dungeon", extra_vars={"reverse_proxy_ollama_clients": ["no-such-host"]})
    assert "nginx/snippets/ollama.conf" not in tree


def test_the_map_bucket_holds_the_longest_token():
    # nginx refused to start on deepthought with the default bucket of 64 bytes: "could not build map_hash".
    conf = (ROLES_DIR / "reverse_proxy" / "templates" / "nginx" / "nginx.conf.j2").read_text()
    size = int(re.search(r"^\s*map_hash_bucket_size\s+(\d+);", conf, re.MULTILINE).group(1))
    assert conf.index("map_hash_bucket_size") < conf.index("include             /etc/nginx/ollama-api-token.conf;")
    # A bucket holds the element (value pointer, 2-byte length, key, aligned to 8) and a closing pointer
    longest = len("Bearer " + "x" * 128)
    assert size >= -(-(8 + 2 + longest) // 8) * 8 + 8

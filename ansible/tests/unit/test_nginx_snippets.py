"""nginx gets only the snippets its config includes.

The reverse_proxy role used to render every snippet on every host, so raspi, dungeon, testbench and deepthought held
the snippets of vhosts they don't serve. Now each host gets the snippets its nginx.conf includes, and the role removes
the others it left there before.
"""
import json
import re
import subprocess

import pytest
import yaml

from render import ROLES_DIR, rendered_tree

TASKS = ROLES_DIR / "reverse_proxy" / "tasks" / "main.yaml"


def included_snippets(nginx_conf):
    return set(re.findall(r"include\s+snippets/(\S+)\.conf;", nginx_conf))


def rendered_snippets(tree):
    return {name.removeprefix("nginx/snippets/").removesuffix(".conf")
            for name in tree if name.startswith("nginx/snippets/")}


@pytest.mark.parametrize("host", ["raspi", "dungeon", "testbench", "deepthought"])
def test_each_host_gets_exactly_the_snippets_its_nginx_includes(tmp_path, host):
    tree = rendered_tree(tmp_path, host)
    assert rendered_snippets(tree) == included_snippets(tree["nginx/nginx.conf"])


def tasks():
    return yaml.safe_load(TASKS.read_text())


def task(name):
    return next(t for t in tasks() if t.get("name") == name)


def test_the_role_renders_the_snippets_of_the_host():
    assert task("Ensure nginx snippet is present")["loop"] == "{{ reverse_proxy_snippets }}"


def test_the_role_removes_snippets_the_host_no_longer_needs():
    find = task("Find the nginx snippets on the host")["ansible.builtin.find"]
    assert find["paths"] == "{{ stack_dir }}/nginx/snippets"
    remove = task("Ensure nginx snippets the host doesn't serve are absent")
    assert remove["ansible.builtin.file"]["state"] == "absent"
    assert "reverse_proxy_snippets" in remove["loop"]
    assert remove["notify"] == "Reload reverse proxy nginx"


def test_every_snippet_template_is_used_somewhere():
    templates = {p.name.removesuffix(".conf.j2")
                 for p in (ROLES_DIR / "reverse_proxy" / "templates" / "nginx" / "snippets").glob("*.j2")}
    nginx_conf = (ROLES_DIR / "reverse_proxy" / "templates" / "nginx" / "nginx.conf.j2").read_text()
    assert templates == included_snippets(nginx_conf)


def test_the_removal_keeps_the_hosts_snippets_and_drops_the_rest(tmp_path):
    """Runs the removal task's loop expression against a directory with a wanted and a stale snippet."""
    snippets = tmp_path / "nginx" / "snippets"
    snippets.mkdir(parents=True)
    for name in ("ssl-params", "pihole", "stale-vhost"):
        (snippets / f"{name}.conf").write_text("x\n")
    expression = task("Ensure nginx snippets the host doesn't serve are absent")["loop"]
    playbook = tmp_path / "removal.yaml"
    playbook.write_text(yaml.safe_dump([{
        "hosts": "localhost",
        "gather_facts": False,
        "vars": {"stack_dir": str(tmp_path), "reverse_proxy_snippets": ["ssl-params", "pihole"]},
        "tasks": [
            {"ansible.builtin.find": {"paths": str(snippets), "patterns": "*.conf"},
             "register": "reverse_proxy_snippet_files"},
            {"ansible.builtin.debug": {"msg": expression.strip() + "\n"}, "register": "removed"},
            {"ansible.builtin.copy": {"content": "{{ removed.msg | map(attribute='path') | map('basename') | to_json }}",
                                      "dest": str(tmp_path / "removed.json")}},
        ],
    }]))
    result = subprocess.run(["ansible-playbook", "-c", "local", "-i", "localhost,", str(playbook)],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((tmp_path / "removed.json").read_text()) == ["stale-vhost.conf"]

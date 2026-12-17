"""setup-pihole.yaml against a fake Pi-hole API on localhost (raspberry#234).

The fake speaks just enough of the Pi-hole v6 REST API for the playbook: auth, DNS hosts and CNAME records,
block lists, the gravity action, groups, clients and domains. It runs over HTTPS with a certificate from a throwaway CA, and the
playbook reads that CA's certificate from a local file (local_root_ca_cert), like it does the real one (#10). The instance
passwords come from the secret files secrets.yaml writes on the host, here in a temporary directory read over a local
connection: the playbook opens no KeePass database.
The playbook configures several Pi-hole instances (the main one and outbound, raspberry#293), each with its own password.
"""
import datetime
import json
import os
import ssl
import subprocess
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

ANSIBLE_DIR = Path(__file__).parents[2]
PIHOLE_PASSWORD = "pihole-secret"
OUTBOUND_PASSWORD = "outbound-secret"

# Query parameters in the list URL: the DELETE path only matches if the playbook encodes them.
YOYO = "https://pgl.yoyo.org/adservers/serverlist.php?hostformat=hosts&showintro=0&mimetype=plaintext"
OLD_LIST = "https://old.example/list.php?a=1&b=2"

# One instance in pihole_instances, without name, host and port (the test fills those in).
DESIRED = {
    "a_records": [{"domain": "raspi", "address": "192.168.1.2"}],
    "cname_records": [{"domain": "pihole.raspi", "target": "raspi"}],
    "block_lists": ["https://adaway.org/hosts.txt", YOYO],
    "groups": [{"name": "kids", "comment": "Kids' devices"}, {"name": "iot"}],
    "clients": [{"client": "192.168.1.50", "comment": "Tablet", "groups": ["Default", "kids"]}],
    "domains": [
        {"domain": "example.com", "type": "allow", "kind": "exact", "groups": ["kids"]},
        # '/' and '\\' in a regex: the item path only matches if the playbook encodes them.
        {"domain": r"(^|\.)tracker\.example/x$", "type": "deny", "kind": "regex", "comment": "Tracker"},
    ],
}
GROUP_MANAGEMENT = ("groups", "clients", "domains")
# An egress filter like outbound: nothing but a few allowed domains resolves.
OUTBOUND_DESIRED = {
    "a_records": [],
    "cname_records": [],
    "block_lists": [],
    "groups": [],
    "clients": [],
    "domains": [
        {"domain": ".*", "type": "deny", "kind": "regex"},
        {"domain": "registry.npmjs.org", "type": "allow", "kind": "exact"},
    ],
}


# --- certificates -------------------------------------------------------------------------------------------

def _name(common_name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _make_ca(common_name):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(common_name))
        .issuer_name(_name(common_name))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                key_encipherment=False, data_encipherment=False, key_agreement=False,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return key, cert


def _make_server_cert(ca_key, ca_cert, directory):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name("localhost"))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    cert_path = directory / "server.pem"
    key_path = directory / "server.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    trusted_key, trusted_cert = _make_ca("Test Root CA")
    unknown_key, unknown_cert = _make_ca("Unknown CA")
    return {
        "ca_pem": trusted_cert.public_bytes(serialization.Encoding.PEM),
        "trusted": _make_server_cert(trusted_key, trusted_cert, tmp_path_factory.mktemp("trusted")),
        "unknown": _make_server_cert(unknown_key, unknown_cert, tmp_path_factory.mktemp("unknown")),
    }


@pytest.fixture
def secrets_dir(tmp_path):
    """The secret files of the Pi-hole instances, as secrets.yaml writes them into /etc/docker/infrastructure/secrets."""
    directory = tmp_path / "secrets"
    directory.mkdir()
    (directory / "pihole_api_password").write_text(PIHOLE_PASSWORD + "\n")
    (directory / "outbound_api_password").write_text(OUTBOUND_PASSWORD + "\n")
    return directory


@pytest.fixture(scope="module")
def root_ca_file(tmp_path_factory, pki):
    path = tmp_path_factory.mktemp("root-ca") / "rootCA.pem"
    path.write_bytes(pki["ca_pem"])
    return str(path)


# --- fake Pi-hole -------------------------------------------------------------------------------------------

class FakePihole:
    RECORD_ENDPOINTS = {"/api/config/dns/hosts": "hosts", "/api/config/dns/cnameRecords": "cnameRecords"}

    def __init__(self, hosts=(), cnames=(), lists=(), groups=(), clients=(), domains=(), fail=None,
                 unavailable_after_change=0, unavailable_as="bad_gateway", password=PIHOLE_PASSWORD):
        self.password = password
        self.records = {"hosts": list(hosts), "cnameRecords": list(cnames)}
        self.lists = list(lists)
        self.next_group_id = 1
        self.groups = [{"id": 0, "name": "Default", "comment": "The default group", "enabled": True}]
        for group in groups:
            self._add_group(group)
        self.clients = [{"comment": "", "groups": [0], **client} for client in clients]
        self.domains = [{"comment": "", "groups": [0], "enabled": True, **domain} for domain in domains]
        self.sessions = set()
        self.requests = []
        self.gravity_runs = 0
        # (method, path) that answers 500, to simulate a failure in the middle of a run
        self.fail = fail
        # FTL restarts after some changes; nginx answers 502 to the next requests until it's back
        self.unavailable_after_change = unavailable_after_change
        self.unavailable_as = unavailable_as
        self.unavailable = 0

    def handle(self, method, raw_path, headers, body):
        url = urlsplit(raw_path)
        query = parse_qs(url.query)
        self.requests.append((method, raw_path))

        if (method, url.path) == self.fail:
            return 500, {"error": "injected failure"}
        if self.unavailable:
            self.unavailable -= 1
            if self.unavailable_as == "unreachable":
                # Pi-hole is also the DNS server of the control node: while FTL restarts, pihole.raspi doesn't
                # resolve and the uri module reports status -1. A dropped connection gives the same -1.
                return None, None
            if self.unavailable_as == "database":
                return 500, {"error": {"key": "database_error", "message": "Could not read domains from database table",
                                       "hint": "Database not available"}}
            return 502, "<html><body><h1>502 Bad Gateway</h1></body></html>"
        status, payload = self._handle(method, url, query, headers, body)
        if method in ("PUT", "POST", "DELETE") and url.path != "/api/auth" and status < 300:
            self.unavailable = self.unavailable_after_change
        return status, payload

    def _handle(self, method, url, query, headers, body):

        if url.path == "/api/auth":
            if method == "POST":
                if json.loads(body).get("password") != self.password:
                    return 401, {"error": "unauthorized"}
                sid = uuid.uuid4().hex
                self.sessions.add(sid)
                return 200, {"session": {"valid": True, "sid": sid}}
            if method == "DELETE" and headers.get("X-FTL-SID") in self.sessions:
                self.sessions.discard(headers["X-FTL-SID"])
                return 204, None
            return 401, {"error": "unauthorized"}

        if headers.get("X-FTL-SID") not in self.sessions:
            return 401, {"error": "unauthorized"}

        for endpoint, key in self.RECORD_ENDPOINTS.items():
            if url.path == endpoint and method == "GET":
                return 200, {"config": {"dns": {key: self.records[key]}}}
            if url.path.startswith(endpoint + "/"):
                record = unquote(url.path[len(endpoint) + 1:])
                return self._change(self.records[key], method, "PUT", record)

        if url.path == "/api/lists" and query.get("type") == ["block"]:
            if method == "GET":
                return 200, {"lists": [{"address": address, "type": "block"} for address in self.lists]}
            if method == "POST":
                return self._change(self.lists, "PUT", "PUT", json.loads(body)["address"])
        if url.path.startswith("/api/lists/") and query.get("type") == ["block"]:
            return self._change(self.lists, method, "PUT", unquote(url.path[len("/api/lists/"):]))

        if url.path == "/api/action/gravity" and method == "POST":
            self.gravity_runs += 1
            return 200, "  [✓] Building tree\n"

        if url.path.startswith("/api/groups"):
            return self._groups(method, url.path, body)
        if url.path.startswith("/api/clients"):
            return self._clients(method, url.path, body)
        if url.path.startswith("/api/domains"):
            return self._domains(method, url.path, body)

        return 404, {"error": "not found"}

    def group_ids(self, *names):
        return sorted(group["id"] for group in self.groups if group["name"] in names)

    def _add_group(self, group):
        self.groups.append({"comment": "", "enabled": True, **group, "id": self.next_group_id})
        self.next_group_id += 1

    def _check_group_ids(self, ids):
        return set(ids) <= {group["id"] for group in self.groups}

    @staticmethod
    def _processed(item):
        return {"processed": {"success": [{"item": item}], "errors": []}}

    @staticmethod
    def _item(path, prefix):
        return unquote(path[len(prefix):]) if path.startswith(prefix) else None

    def _groups(self, method, path, body):
        name = self._item(path, "/api/groups/")
        group = next((g for g in self.groups if g["name"] == name), None)
        if path == "/api/groups" and method == "GET":
            return 200, {"groups": self.groups}
        if path == "/api/groups" and method == "POST":
            new = json.loads(body)
            if any(g["name"] == new["name"] for g in self.groups):
                return 400, {"error": "already exists"}
            self._add_group(new)
            return 201, self._processed(new["name"])
        if group is None:
            return 404, {"error": "not found"}
        if method == "PUT":
            group.update(json.loads(body))
            return 200, self._processed(name)
        if method == "DELETE":
            if group["id"] == 0:
                return 400, {"error": "the default group can't be deleted"}
            self.groups.remove(group)
            for item in self.clients + self.domains:
                item["groups"] = [i for i in item["groups"] if i != group["id"]]
            return 204, None
        return 405, {"error": "method not allowed"}

    def _clients(self, method, path, body):
        address = self._item(path, "/api/clients/")
        client = next((c for c in self.clients if c["client"] == address), None)
        if path == "/api/clients" and method == "GET":
            return 200, {"clients": [{**c, "name": None, "id": n} for n, c in enumerate(self.clients)]}
        if method in ("POST", "PUT") and not self._check_group_ids(json.loads(body)["groups"]):
            return 400, {"error": "unknown group"}
        if path == "/api/clients" and method == "POST":
            new = json.loads(body)
            if any(c["client"] == new["client"] for c in self.clients):
                return 400, {"error": "already exists"}
            self.clients.append(new)
            return 201, self._processed(new["client"])
        if client is None:
            return 404, {"error": "not found"}
        if method == "PUT":
            client.update(json.loads(body))
            return 200, self._processed(address)
        if method == "DELETE":
            self.clients.remove(client)
            return 204, None
        return 405, {"error": "method not allowed"}

    def _domains(self, method, path, body):
        if path == "/api/domains" and method == "GET":
            return 200, {"domains": [{**d, "unicode": d["domain"], "id": n} for n, d in enumerate(self.domains)]}
        parts = path[len("/api/domains/"):].split("/")
        if len(parts) < 2 or parts[0] not in ("allow", "deny") or parts[1] not in ("exact", "regex"):
            return 404, {"error": "not found"}
        kind = {"type": parts[0], "kind": parts[1]}
        if method in ("POST", "PUT") and not self._check_group_ids(json.loads(body)["groups"]):
            return 400, {"error": "unknown group"}
        if len(parts) == 2 and method == "POST":
            new = {**json.loads(body), **kind}
            if any(d["domain"] == new["domain"] and d["type"] == new["type"] and d["kind"] == new["kind"]
                   for d in self.domains):
                return 400, {"error": "already exists"}
            self.domains.append(new)
            return 201, self._processed(new["domain"])
        if len(parts) != 3:
            return 404, {"error": "not found"}
        domain = next((d for d in self.domains
                       if d["domain"] == unquote(parts[2]) and d["type"] == kind["type"] and d["kind"] == kind["kind"]),
                      None)
        if domain is None:
            return 404, {"error": "not found"}
        if method == "PUT":
            domain.update(json.loads(body))
            return 200, self._processed(domain["domain"])
        if method == "DELETE":
            self.domains.remove(domain)
            return 204, None
        return 405, {"error": "method not allowed"}

    @staticmethod
    def _change(collection, method, add_method, value):
        if method == add_method:
            if value in collection:
                return 400, {"error": "already exists"}
            collection.append(value)
            return 201, {}
        if method == "DELETE":
            if value not in collection:
                return 404, {"error": "not found"}
            collection.remove(value)
            return 204, None
        return 405, {"error": "method not allowed"}

    def changing_requests(self):
        return [(method, path) for method, path in self.requests
                if method in ("PUT", "POST", "DELETE") and not path.startswith("/api/auth")]


def serve(pihole, cert):
    class Handler(BaseHTTPRequestHandler):
        def _dispatch(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b"{}"
            status, payload = pihole.handle(self.command, self.path, self.headers, body)
            if status is None:
                self.close_connection = True
                return
            self.send_response(status)
            if payload is None:
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            data = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
            self.send_header("Content-Type", "text/plain" if isinstance(payload, str) else "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = _dispatch

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*cert)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def run(tmp_path, secrets_dir, pki, root_ca_file):
    servers = []

    def _run(pihole, cert="trusted", desired=None, instances=None, args=(), limit="testbench", root_ca=root_ca_file):
        """Run against one fake Pi-hole, or against several given as instances: [(name, fake, desired)]."""
        if instances is None:
            instances = [("pihole", pihole, DESIRED if desired is None else desired)]
        configured = []
        for name, fake, config in instances:
            server = serve(fake, pki[cert])
            servers.append(server)
            configured.append({**config, "name": name, "host": "localhost", "port": server.server_address[1]})
        extra_vars = tmp_path / "vars.json"
        extra_vars.write_text(json.dumps({
            "pihole_instances": configured,
            "pihole_api_delay": 0,
            # No KeePass at all: the passwords are read from the host's secret files, here over a local connection
            "keepass_databases": {},
            "setup_pihole_secrets_dir": str(secrets_dir),
            "ansible_connection": "local",
            "ansible_become": False,
            "local_root_ca_cert": root_ca,
        }))
        return subprocess.run(
            # The hosts are not reachable from here: if anything tries to connect to one, the run fails.
            ["ansible-playbook", "setup-pihole.yaml", "--limit", limit, "-e", f"@{extra_vars}", *args],
            cwd=ANSIBLE_DIR,
            env={**os.environ, "ANSIBLE_TIMEOUT": "3"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
        )

    yield _run
    for server in servers:
        server.shutdown()
        server.server_close()


def output(result):
    return result.stdout + result.stderr


# --- tests --------------------------------------------------------------------------------------------------

def test_syncs_records_and_lists_without_touching_the_pi(run):
    pihole = FakePihole(hosts=["10.0.0.9 old"], cnames=["old.raspi,raspi"],
                        lists=["https://adaway.org/hosts.txt", OLD_LIST])

    result = run(pihole)

    assert result.returncode == 0, output(result)
    assert pihole.records["hosts"] == ["192.168.1.2 raspi"]
    assert pihole.records["cnameRecords"] == ["pihole.raspi,raspi"]
    assert sorted(pihole.lists) == sorted(DESIRED["block_lists"])


def test_encodes_list_urls_in_the_path(run):
    pihole = FakePihole(lists=[OLD_LIST])

    result = run(pihole)

    assert result.returncode == 0, output(result)
    assert ("DELETE", "/api/lists/https%3A%2F%2Fold.example%2Flist.php%3Fa%3D1%26b%3D2?type=block") \
        in pihole.requests


def test_updates_gravity_once_after_list_changes(run):
    pihole = FakePihole(lists=[OLD_LIST])

    result = run(pihole)

    assert result.returncode == 0, output(result)
    assert pihole.gravity_runs == 1


def test_second_run_changes_nothing(run):
    pihole = FakePihole()
    assert run(pihole).returncode == 0
    pihole.requests.clear()

    result = run(pihole)

    assert result.returncode == 0, output(result)
    assert pihole.changing_requests() == []
    assert pihole.gravity_runs == 1


def test_check_mode_reports_changes_without_making_them(run):
    pihole = FakePihole(hosts=["10.0.0.9 old"], lists=[OLD_LIST])

    result = run(pihole, args=("--check", "--diff"))

    assert result.returncode == 0, output(result)
    assert pihole.changing_requests() == []
    assert pihole.records["hosts"] == ["10.0.0.9 old"]
    assert "Hosts to delete: ['10.0.0.9 old']" in result.stdout
    assert "Lists to delete: ['" + OLD_LIST + "']" in result.stdout
    assert ("DELETE", "/api/auth") in pihole.requests


@pytest.mark.parametrize("unavailable_as", ["bad_gateway", "database", "unreachable"])
def test_waits_for_the_api_when_pi_hole_restarts_after_a_change(run, unavailable_as):
    pihole = FakePihole(unavailable_as=unavailable_as, hosts=["10.0.0.9 old"], cnames=["old.raspi,raspi"], lists=[OLD_LIST],
                        groups=[{"name": "old"}], clients=[{"client": "192.168.1.99"}],
                        domains=[{"domain": "old.example", "type": "deny", "kind": "exact"}],
                        unavailable_after_change=2)

    result = run(pihole)

    assert result.returncode == 0, output(result)
    assert pihole.records["cnameRecords"] == ["pihole.raspi,raspi"]
    assert sorted(pihole.lists) == sorted(DESIRED["block_lists"])
    assert sorted(g["name"] for g in pihole.groups) == ["Default", "iot", "kids"]
    assert [c["client"] for c in pihole.clients] == ["192.168.1.50"]
    assert len(pihole.domains) == 2


def test_logs_out_when_a_task_fails(run):
    pihole = FakePihole(fail=("GET", "/api/lists"))

    result = run(pihole)

    assert result.returncode != 0
    assert ("DELETE", "/api/auth") in pihole.requests, output(result)
    assert pihole.sessions == set()


def test_logs_out_after_a_successful_run(run):
    pihole = FakePihole()

    result = run(pihole)

    assert result.returncode == 0, output(result)
    assert pihole.sessions == set()


def test_rejects_a_certificate_from_an_unknown_ca(run):
    pihole = FakePihole()

    result = run(pihole, cert="unknown")

    assert result.returncode != 0
    assert pihole.requests == [], "the password must not be sent to a server we can't verify"


@pytest.mark.parametrize("missing", ["", "/nonexistent/rootCA.pem"])
def test_fails_with_a_hint_when_the_root_ca_file_is_missing(run, missing):
    pihole = FakePihole()

    result = run(pihole, root_ca=missing)

    assert result.returncode != 0
    assert "local_root_ca_cert" in output(result)
    assert pihole.requests == []


def test_refuses_a_root_ca_file_that_is_no_certificate(run, tmp_path):
    key_file = tmp_path / "rootCA.key"
    marker = "ENCRYPTED " + "PRIVATE KEY-----"
    key_file.write_text(f"-----BEGIN {marker}\nAAAA\n-----END {marker}\n")
    pihole = FakePihole()

    result = run(pihole, root_ca=str(key_file))

    assert result.returncode != 0
    assert "local_root_ca_cert" in output(result)
    assert "AAAA" not in output(result)
    assert pihole.requests == []


def test_password_never_shows_up_in_output(run):
    result = run(FakePihole())

    assert result.returncode == 0, output(result)
    assert PIHOLE_PASSWORD not in output(result)


def configured_instances():
    return yaml.safe_load((ANSIBLE_DIR / "configs" / "pihole.yaml").read_text())["pihole_instances"]


@pytest.mark.parametrize("instance", ["pihole", "outbound"])
def test_a_missing_password_file_is_refused_before_the_api_is_contacted(run, secrets_dir, instance):
    (secrets_dir / f"{instance}_api_password").unlink()
    main, outbound = FakePihole(), FakePihole(password=OUTBOUND_PASSWORD)

    result = run(None, instances=[("pihole", main, DESIRED), ("outbound", outbound, OUTBOUND_DESIRED)])

    assert result.returncode != 0
    assert f"{instance}_api_password" in output(result)
    assert "secrets.yaml" in output(result)
    assert main.requests == [] and outbound.requests == []


def test_block_list_urls_are_not_html_escaped():
    urls = [url for instance in configured_instances() for url in instance["block_lists"]]

    assert [url for url in urls if "&amp;" in url] == []


def test_syncs_groups_and_keeps_the_default_group(run):
    pihole = FakePihole(groups=[{"name": "old"}, {"name": "iot", "comment": "stale", "enabled": False}])

    result = run(pihole)

    assert result.returncode == 0, output(result)
    assert sorted((g["name"], g["comment"], g["enabled"]) for g in pihole.groups) == [
        ("Default", "The default group", True),
        ("iot", "", True),
        ("kids", "Kids' devices", True),
    ]


def test_syncs_clients_with_groups_by_name(run):
    pihole = FakePihole(clients=[{"client": "192.168.1.99"}, {"client": "192.168.1.50", "comment": "Old"}])

    result = run(pihole)

    assert result.returncode == 0, output(result)
    assert pihole.clients == [
        {"client": "192.168.1.50", "comment": "Tablet", "groups": pihole.group_ids("Default", "kids")},
    ]


def test_syncs_domains_and_encodes_them_in_the_path(run):
    old_regex = r"^ads/[0-9]+\.example$"
    pihole = FakePihole(domains=[
        {"domain": old_regex, "type": "deny", "kind": "regex"},
        {"domain": "example.com", "type": "allow", "kind": "exact", "enabled": False},
    ])

    result = run(pihole)

    assert result.returncode == 0, output(result)
    assert sorted((d["domain"], d["type"], d["kind"], d["comment"], d["groups"], d["enabled"])
                  for d in pihole.domains) == sorted([
        ("example.com", "allow", "exact", "", pihole.group_ids("kids"), True),
        (r"(^|\.)tracker\.example/x$", "deny", "regex", "Tracker", [0], True),
    ])
    assert ("DELETE", "/api/domains/deny/regex/%5Eads%2F%5B0-9%5D%2B%5C.example%24") in pihole.requests


def test_leaves_groups_clients_and_domains_alone_when_not_configured(run):
    pihole = FakePihole(groups=[{"name": "manual"}], clients=[{"client": "192.168.1.99"}],
                        domains=[{"domain": "manual.example", "type": "deny", "kind": "exact"}])
    # configs/pihole.yaml defines the lists, and extra vars can't undefine them, so they're set to null.
    desired = {**DESIRED, **dict.fromkeys(GROUP_MANAGEMENT)}

    result = run(pihole, desired=desired)

    assert result.returncode == 0, output(result)
    assert [g["name"] for g in pihole.groups] == ["Default", "manual"]
    assert [c["client"] for c in pihole.clients] == ["192.168.1.99"]
    assert [d["domain"] for d in pihole.domains] == ["manual.example"]


def test_fails_on_an_unknown_group_before_changing_clients_or_domains(run):
    pihole = FakePihole(clients=[{"client": "192.168.1.99"}])
    desired = {**DESIRED, "clients": [{"client": "192.168.1.50", "groups": ["nope"]}]}

    result = run(pihole, desired=desired)

    assert result.returncode != 0
    assert "nope" in output(result)
    assert [c["client"] for c in pihole.clients] == ["192.168.1.99"]
    assert [d for d in pihole.changing_requests() if d[1].startswith(("/api/clients", "/api/domains"))] == []


@pytest.mark.parametrize("instance", configured_instances(), ids=lambda instance: instance["name"])
def test_clients_and_domains_in_the_config_only_use_configured_groups(instance):
    known = {"Default"} | {group["name"] for group in instance["groups"] or []}

    used = {group for item in (instance["clients"] or []) + (instance["domains"] or [])
            for group in item.get("groups", ["Default"])}

    assert used <= known


def test_configures_every_instance_with_its_own_password(run):
    main = FakePihole(domains=[{"domain": "old.example", "type": "deny", "kind": "exact"}])
    outbound = FakePihole(password=OUTBOUND_PASSWORD, lists=["https://raw.githubusercontent.com/StevenBlack/hosts/master/hosts"],
                          domains=[{"domain": "api.telegram.org", "type": "allow", "kind": "exact"}])

    result = run(None, instances=[("pihole", main, DESIRED), ("outbound", outbound, OUTBOUND_DESIRED)])

    assert result.returncode == 0, output(result)
    assert sorted(main.lists) == sorted(DESIRED["block_lists"])
    assert len(main.domains) == 2
    assert outbound.lists == []
    assert sorted((d["domain"], d["type"], d["kind"]) for d in outbound.domains) == [
        (".*", "deny", "regex"),
        ("registry.npmjs.org", "allow", "exact"),
    ]
    assert main.sessions == set() and outbound.sessions == set()
    assert OUTBOUND_PASSWORD not in output(result)


def test_second_run_changes_no_instance(run):
    main, outbound = FakePihole(), FakePihole(password=OUTBOUND_PASSWORD)
    instances = [("pihole", main, DESIRED), ("outbound", outbound, OUTBOUND_DESIRED)]
    assert run(None, instances=instances).returncode == 0
    main.requests.clear()
    outbound.requests.clear()

    result = run(None, instances=instances)

    assert result.returncode == 0, output(result)
    assert main.changing_requests() == [] and outbound.changing_requests() == []


def test_logs_out_of_every_instance_when_a_later_one_fails(run):
    main = FakePihole()
    outbound = FakePihole(password=OUTBOUND_PASSWORD, fail=("GET", "/api/lists"))

    result = run(None, instances=[("pihole", main, DESIRED), ("outbound", outbound, OUTBOUND_DESIRED)])

    assert result.returncode != 0
    assert main.sessions == set() and outbound.sessions == set(), output(result)


def instances_of(host):
    """The instances a host configures: those listing it in hosts, or every one without hosts."""
    return [instance["name"] for instance in configured_instances() if host in instance.get("hosts", [host])]


def test_configured_instances_are_the_main_pihole_and_outbound_per_host():
    assert [(i["name"], i["hosts"]) for i in configured_instances()] == [
        ("pihole", ["raspi", "testbench"]),
        ("outbound", ["raspi", "testbench"]),
        ("outbound", ["dungeon"]),
    ]


def test_each_host_configures_only_its_instances():
    assert instances_of("raspi") == instances_of("testbench") == ["pihole", "outbound"]
    assert instances_of("dungeon") == ["outbound"]


# Placeholder for the IMAP server of private-cloud's Paperless (mail import); .invalid never resolves (RFC 6761).
PAPERLESS_IMAP = "imap.mail.invalid"


def test_dungeons_outbound_allows_what_healthmonitor_and_paperless_need():
    """healthmonitor on dungeon talks only to discord.com, Paperless' webserver only to its IMAP server and to
    local-ai's Ollama (its AI suggestions)."""
    outbound = next(i for i in configured_instances() if i["name"] == "outbound" and i["hosts"] == ["dungeon"])

    assert {(d["type"], d["kind"], d["domain"]) for d in outbound["domains"]} == {
        ("deny", "regex", ".*"),
        ("allow", "regex", r".*\.172\.in-addr\.arpa"),
        ("allow", "exact", "1.0.0.127.in-addr.arpa"),
        ("allow", "exact", "discord.com"),
        ("allow", "exact", PAPERLESS_IMAP),
        ("allow", "exact", "ollama.deepthought"),
    }
    assert outbound["block_lists"] == []


def test_testbenchs_outbound_allows_paperless_imap_server():
    """testbench runs Paperless for its integration runs; it shares the outbound instance with raspi."""
    outbound = next(i for i in configured_instances() if i["name"] == "outbound" and "testbench" in i["hosts"])

    assert ("allow", "exact", PAPERLESS_IMAP) in {(d["type"], d["kind"], d["domain"]) for d in outbound["domains"]}


@pytest.mark.parametrize("host", ["dungeon", "testbench"])
def test_the_lan_pihole_resolves_the_paperless_vhost(host):
    main = next(i for i in configured_instances() if i["name"] == "pihole")

    assert {"domain": f"paperless.{host}", "target": host} in main["cname_records"]


def ssh_hosts():
    """The inventory's ssh hosts (Pis and deepthought) with their addresses; Shelly devices are in groups."""
    inventory = yaml.safe_load((ANSIBLE_DIR / "inventory" / "hosts.yaml").read_text())
    return {name: values["ansible_host"] for name, values in inventory["all"]["hosts"].items()}


def test_the_lan_pihole_resolves_every_inventory_host():
    main = next(i for i in configured_instances() if i["name"] == "pihole")
    records = {(r["domain"], r["address"]) for r in main["a_records"]}

    assert set(ssh_hosts().items()) - records == set()


def test_the_lan_pihole_resolves_the_outbound_vhost_of_dungeon():
    main = next(i for i in configured_instances() if i["name"] == "pihole")

    assert {"domain": "outbound.dungeon", "target": "dungeon"} in main["cname_records"]


def test_a_run_configures_only_the_instances_of_its_host(run):
    raspi_pihole, raspi_outbound, dungeon_outbound = FakePihole(), FakePihole(password=OUTBOUND_PASSWORD), \
        FakePihole(password=OUTBOUND_PASSWORD)
    instances = [
        ("pihole", raspi_pihole, {**DESIRED, "hosts": ["raspi", "testbench"]}),
        ("outbound", raspi_outbound, {**OUTBOUND_DESIRED, "hosts": ["raspi", "testbench"]}),
        ("outbound", dungeon_outbound, {**OUTBOUND_DESIRED, "hosts": ["dungeon"]}),
    ]

    on_dungeon = run(None, instances=instances, limit="dungeon")

    assert on_dungeon.returncode == 0, output(on_dungeon)
    assert len(dungeon_outbound.domains) == 2
    assert raspi_pihole.requests == [] and raspi_outbound.requests == []

    dungeon_outbound.requests.clear()

    on_testbench = run(None, instances=instances)

    assert on_testbench.returncode == 0, output(on_testbench)
    assert sorted(raspi_pihole.lists) == sorted(DESIRED["block_lists"])
    assert len(raspi_outbound.domains) == 2
    assert dungeon_outbound.changing_requests() == []


def test_outbound_only_resolves_allowed_domains():
    """outbound is the egress filter for the smart-home containers: everything not allowed is denied (raspberry#293)."""
    outbound = next(instance for instance in configured_instances() if instance["name"] == "outbound")
    domains = {(d["type"], d["kind"], d["domain"]) for d in outbound["domains"]}

    assert ("deny", "regex", ".*") in domains
    # A block list would only cost a gravity download: '.*' already blocks everything.
    assert outbound["block_lists"] == []


@pytest.mark.parametrize("host", ["raspi", "testbench"])
def test_the_lan_pihole_resolves_the_homeassistant_vhost(host):
    main = next(i for i in configured_instances() if i["name"] == "pihole")

    assert {"domain": f"homeassistant.{host}", "target": host} in main["cname_records"]


def test_outbound_allows_what_home_assistant_needs():
    """smart-home's Home Assistant (smart-home#2): DWD's weather warnings and its repair notices."""
    outbound = next(i for i in configured_instances() if i["name"] == "outbound" and "raspi" in i["hosts"])
    allowed = {(d["type"], d["kind"], d["domain"]) for d in outbound["domains"]}

    assert ("allow", "exact", "maps.dwd.de") in allowed
    assert ("allow", "exact", "alerts.home-assistant.io") in allowed


@pytest.mark.parametrize("host", ["raspi", "dungeon"])
def test_outbound_resolves_the_ollama_vhost_for_its_clients(host):
    """Home Assistant (raspi) and Paperless (dungeon) ask the outbound instance, which forwards to unbound and knows no
    LAN names, so it needs the record itself, and an allow entry past its '.*' deny (homelab-security#15)."""
    outbound = next(i for i in configured_instances() if i["name"] == "outbound" and host in i["hosts"])
    allowed = {(d["type"], d["kind"], d["domain"]) for d in outbound["domains"]}

    assert ("allow", "exact", "ollama.deepthought") in allowed
    assert {"domain": "ollama.deepthought", "address": ssh_hosts()["deepthought"]} in outbound["a_records"]

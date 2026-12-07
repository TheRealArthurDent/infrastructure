#!/usr/bin/python
"""Call one RPC method of a Shelly Gen2+ device over its local HTTP API (#89)."""

from __future__ import annotations

DOCUMENTATION = r"""
module: shelly_rpc
short_description: Call an RPC method of a Shelly Gen2+ device
description:
  - Sends one JSON-RPC call to C(<url>/rpc) and returns its result.
  - When the device has a login, it answers 401 with a SHA-256 digest challenge (RFC 7616), which
    M(ansible.builtin.uri) cannot answer. This module does.
  - Methods that only read (C(Get*), C(List*), C(CheckForUpdate)) report C(changed=false) and run in check mode;
    all others report C(changed=true) and are skipped in check mode. Call them only when something differs.
options:
  url:
    description: Base URL of the device, e.g. C(http://192.168.1.150).
    type: str
    required: true
  method:
    description: The RPC method, e.g. C(Shelly.GetDeviceInfo).
    type: str
    required: true
  params:
    description: The method's parameters.
    type: dict
    default: {}
  password:
    description: Password of the device's user C(admin). Needed once the device has a login.
    type: str
  timeout:
    description: Seconds to wait for an answer.
    type: int
    default: 10
"""

RETURN = r"""
result:
  description: The C(result) of the RPC answer (null for methods that return nothing, and in check mode).
  returned: always
  type: raw
"""

import hashlib
import json
import re
import secrets

from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.six.moves.urllib.error import HTTPError, URLError
from ansible.module_utils.urls import open_url

READ_VERBS = ("Get", "List")
READ_METHODS = ("CheckForUpdate",)
USER = "admin"
RPC_PATH = "/rpc"


def is_read(method):
    verb = method.split(".")[-1]
    return verb.startswith(READ_VERBS) or verb in READ_METHODS


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


def parse_challenge(header):
    if not header or not header.lower().startswith("digest "):
        return None
    return {key.lower(): value for key, value in re.findall(r'(\w+)="?([^",]*)"?', header[len("digest "):])}


def authorization(challenge, password):
    realm, nonce = challenge["realm"], challenge["nonce"]
    nc, cnonce = "00000001", secrets.token_hex(8)
    ha1 = sha256(f"{USER}:{realm}:{password}")
    ha2 = sha256(f"POST:{RPC_PATH}")
    response = sha256(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")
    return (f'Digest username="{USER}", realm="{realm}", nonce="{nonce}", uri="{RPC_PATH}", algorithm=SHA-256, '
            f'qop=auth, nc={nc}, cnonce="{cnonce}", response="{response}"')


def post(url, body, timeout, auth=None):
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = auth
    # The devices are in the local network: never through a proxy.
    return open_url(url + RPC_PATH, data=json.dumps(body), headers=headers, method="POST", timeout=timeout,
                    use_proxy=False, follow_redirects="none")


def call(module):
    url, method = module.params["url"].rstrip("/"), module.params["method"]
    body = {"id": 1, "method": method, "params": module.params["params"]}
    timeout = module.params["timeout"]
    try:
        try:
            response = post(url, body, timeout)
        except HTTPError as error:
            if error.code != 401:
                raise
            challenge = parse_challenge(error.headers.get("WWW-Authenticate"))
            if not challenge or challenge.get("algorithm", "").upper() != "SHA-256":
                module.fail_json(msg=f"{method}: unsupported authentication challenge from {url}")
            if not module.params["password"]:
                module.fail_json(msg=f"{method}: {url} has a login, but no password was given")
            try:
                response = post(url, body, timeout, auth=authorization(challenge, module.params["password"]))
            except HTTPError as retry:
                if retry.code == 401:
                    module.fail_json(msg=f"{method}: authentication failed at {url} (wrong password?)")
                raise
        answer = json.loads(response.read())
    except HTTPError as error:
        module.fail_json(msg=f"{method}: HTTP {error.code} from {url}", status=error.code)
    except (URLError, OSError) as error:
        module.fail_json(msg=f"{method}: {url} not reachable: {error}")
    except ValueError:
        module.fail_json(msg=f"{method}: {url} did not answer with JSON (not a Gen2+ device?)")
    if "error" in answer:
        module.fail_json(msg=f"{method}: {answer['error'].get('message')}", rpc_error=answer["error"])
    return answer.get("result")


def main():
    module = AnsibleModule(
        argument_spec={
            "url": {"type": "str", "required": True},
            "method": {"type": "str", "required": True},
            "params": {"type": "dict", "default": {}},
            "password": {"type": "str", "no_log": True},
            "timeout": {"type": "int", "default": 10},
        },
        supports_check_mode=True,
    )
    read = is_read(module.params["method"])
    if module.check_mode and not read:
        module.exit_json(changed=True, result=None)
    module.exit_json(changed=not read, result=call(module))


if __name__ == "__main__":
    main()

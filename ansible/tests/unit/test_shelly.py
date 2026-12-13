"""onboard-shelly.yaml and setup-shelly.yaml against a fake Shelly on localhost (#89).

The fake speaks just enough of the Gen2+ RPC API (POST /rpc) for the playbooks: device info, config and status of
sys, cloud, mqtt and wifi, the matching Set methods, Shelly.SetAuth and Shelly.Reboot. Once a password is set, it
answers 401 with a SHA-256 digest challenge like the real device, and checks the response. The passwords and the WLAN
come from extra vars, so the playbooks open no KeePass database here.
"""
import copy
import hashlib
import json
import os
import re
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml
from pykeepass import create_database

ANSIBLE_DIR = Path(__file__).parents[2]
HOST = "shelly-plug-testbench"
MAC = "AABBCCDDEEFF"
DEVICE_ID = "shellyplugmg3-aabbccddeeff"
PASSWORD = "LEAKCANARY-shelly tes$abc{{ x }} #c"
WIFI_SSID = "home-wlan"
WIFI_PASSWORD = "LEAKCANARY-wifi pa'ss\"word"
FALLBACK_SSID = "cellar-wlan"
FALLBACK_PASSWORD = "LEAKCANARY-cellar {{ y }}"
MQTT_PASSWORD = "LEAKCANARY-mqtt $x{{ z }} #m"
NONCE = "AAAAAABn0ncE"
KEEPASS_PASSWORD = "keepass-master"
READ_METHODS = ("Shelly.GetDeviceInfo", "Shelly.GetConfig", "Sys.GetStatus", "WiFi.GetStatus", "WiFi.GetConfig")


def sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


def factory_config():
    return {
        "sys": {"device": {"name": None, "mac": MAC, "fw_id": "x", "discoverable": True, "eco_mode": False},
                "location": {"tz": None, "lat": None, "lon": None},
                "sntp": {"server": "time.google.com"}, "cfg_rev": 0},
        "cloud": {"enable": True, "server": "iot.shelly.cloud:6012/jrpc"},
        "mqtt": {"enable": False, "server": None, "client_id": DEVICE_ID, "user": None, "ssl_ca": None,
                 "topic_prefix": DEVICE_ID, "rpc_ntf": True, "status_ntf": False, "use_client_cert": False,
                 "enable_rpc": True, "enable_control": True},
        "wifi": {"ap": {"ssid": "ShellyPlugMG3-AABBCCDDEEFF", "is_open": True, "enable": True},
                 "sta": {"ssid": None, "is_open": False, "enable": False, "ipv4mode": "dhcp"},
                 "sta1": {"ssid": None, "is_open": False, "enable": False, "ipv4mode": "dhcp"}},
        "ble": {"rpc": {"enable": True}, "observer": {"enable": False}},
        "switch:0": {"id": 0, "name": None, "initial_state": "match_input"},
    }


class FakeShelly:
    def __init__(self):
        self.config = factory_config()
        self.ha1 = None
        self.wifi_password = None
        self.wifi_fallback_password = None
        self.mqtt_password = None
        self.updates = {}
        self.version = "1.5.0"
        # Calls until a started firmware update has been installed (None: no update running, -1: it never finishes)
        self.update_countdown = None
        self.restart_required = False
        # Multi-profile devices (Plus 2PM): "switch" or "cover"; None for a device without profiles
        self.profile = None
        self.reboot_countdown = 0
        self.calls = []

    def set_calls(self):
        return [call for call in self.calls if call[0] not in READ_METHODS]

    def set_profile(self, name):
        """switch: two switch components; cover: one cover component (webhooks and schedules are dropped)."""
        self.profile = name
        for key in [key for key in self.config if key.startswith(("switch:", "cover:"))]:
            del self.config[key]
        if name == "switch":
            for i in (0, 1):
                self.config[f"switch:{i}"] = {"id": i, "name": None, "initial_state": "restore_last"}
        else:
            self.config["cover:0"] = {"id": 0, "name": None, "initial_state": "stopped"}

    def provision(self, timezone="Europe/Berlin"):
        """A device as onboard-shelly.yaml leaves it, plus the given time zone."""
        self.ha1 = sha256(f"admin:{DEVICE_ID}:{PASSWORD}")
        self.config["sys"]["device"]["name"] = HOST
        self.config["sys"]["device"]["eco_mode"] = True
        self.config["switch:0"]["initial_state"] = "restore_last"
        self.config["sys"]["location"]["tz"] = timezone
        self.config["wifi"]["sta"].update({"ssid": WIFI_SSID, "enable": True})
        self.wifi_password = WIFI_PASSWORD
        self.config["wifi"]["ap"]["enable"] = False
        self.config["ble"]["rpc"]["enable"] = False

    def busy(self):
        """While a firmware update runs or the device restarts, it doesn't answer."""
        if self.reboot_countdown > 0:
            self.reboot_countdown -= 1
            return True
        if self.update_countdown is None or self.update_countdown < 0:
            return False
        if self.update_countdown == 0:
            self.version = self.updates["stable"]["version"]
            self.updates = {}
            self.update_countdown = None
            return False
        self.update_countdown -= 1
        return True

    def rpc(self, method, params):
        self.calls.append((method, params))
        component = method.split(".")[0].lower()
        if method == "Shelly.GetDeviceInfo":
            return {"name": self.config["sys"]["device"]["name"], "id": DEVICE_ID, "mac": MAC,
                    "model": "S3PL-20112EU", "gen": 3, "fw_id": "x", "ver": self.version, "app": "PlugMG3",
                    "auth_en": self.ha1 is not None, "auth_domain": DEVICE_ID if self.ha1 else None,
                    **({"profile": self.profile} if self.profile else {})}
        if method == "Shelly.GetConfig":
            return copy.deepcopy(self.config)
        if method == "Sys.GetStatus":
            return {"mac": MAC, "restart_required": self.restart_required, "available_updates": self.updates}
        if method == "WiFi.GetStatus":
            connected = self.config["wifi"]["sta"]["enable"] and self.wifi_password == WIFI_PASSWORD
            return {"sta_ip": "192.168.1.150" if connected else None,
                    "status": "got ip" if connected else "disconnected",
                    "ssid": self.config["wifi"]["sta"]["ssid"] if connected else None, "rssi": -60}
        if method == "WiFi.GetConfig":
            return copy.deepcopy(self.config["wifi"])
        if method == "Shelly.SetAuth":
            assert params["user"] == "admin" and params["realm"] == DEVICE_ID
            self.ha1 = params["ha1"]
            return None
        if method == "Shelly.SetProfile":
            if self.profile is None:
                raise ValueError("Method Shelly.SetProfile not found")
            was = self.profile
            if params["name"] != was:
                self.set_profile(params["name"])
                self.reboot_countdown = 2
            return {"profile_was": was}
        if method == "Switch.SetConfig":
            key = f"switch:{params['id']}"
            unknown = self._unknown_keys(self.config[key], params["config"])
            if unknown:
                raise ValueError(f"unknown keys {unknown}")
            self._merge(self.config[key], params["config"])
            return {"restart_required": False}
        if method == "Shelly.Reboot":
            self.restart_required = False
            return None
        if method == "Shelly.Update":
            # Returns at once; the device downloads, installs and restarts in the background.
            self.update_countdown = -1 if self.updates.get("broken") else 2
            return None
        if method.endswith(".SetConfig") and component in ("sys", "cloud", "mqtt", "wifi", "ble"):
            update = copy.deepcopy(params["config"])
            for section in ("ap", "sta", "sta1"):
                if component == "wifi" and "pass" in update.get(section, {}):
                    if section == "sta":
                        self.wifi_password = update[section]["pass"]
                    if section == "sta1":
                        self.wifi_fallback_password = update[section]["pass"]
                    del update[section]["pass"]
            if component == "mqtt" and "pass" in update:
                self.mqtt_password = update.pop("pass")
            unknown = self._unknown_keys(self.config[component], update)
            if unknown:
                raise ValueError(f"unknown keys {unknown}")
            self._merge(self.config[component], update)
            restart = component in ("mqtt", "ble")
            self.restart_required = self.restart_required or restart
            return {"restart_required": restart}
        raise ValueError(f"unknown method {method}")

    def _unknown_keys(self, current, update, prefix=""):
        unknown = []
        for key, value in update.items():
            if key not in current:
                unknown.append(prefix + key)
            elif isinstance(value, dict) and isinstance(current[key], dict):
                unknown += self._unknown_keys(current[key], value, f"{prefix}{key}.")
        return unknown

    def _merge(self, current, update):
        for key, value in update.items():
            if isinstance(value, dict) and isinstance(current.get(key), dict):
                self._merge(current[key], value)
            else:
                current[key] = value

    def authorized(self, header):
        if self.ha1 is None:
            return True
        if not header or not header.startswith("Digest "):
            return False
        fields = dict(re.findall(r'(\w+)="?([^",]*)"?', header[len("Digest "):]))
        if fields.get("algorithm") != "SHA-256" or fields.get("realm") != DEVICE_ID or fields.get("nonce") != NONCE:
            return False
        if fields.get("username") != "admin" or fields.get("uri") != "/rpc" or fields.get("qop") != "auth":
            return False
        ha2 = sha256("POST:/rpc")
        expected = sha256(f"{self.ha1}:{NONCE}:{fields.get('nc')}:{fields.get('cnonce')}:auth:{ha2}")
        return fields.get("response") == expected


def handler_for(device):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != "/rpc":
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if device.busy():
                self.send_error(503)
                return
            if not device.authorized(self.headers.get("Authorization")):
                self.send_response(401)
                self.send_header("WWW-Authenticate", f'Digest qop="auth", realm="{DEVICE_ID}", nonce="{NONCE}", '
                                                     "algorithm=SHA-256")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            try:
                reply = {"id": body["id"], "src": DEVICE_ID, "result": device.rpc(body["method"],
                                                                                  body.get("params") or {})}
            except (ValueError, AssertionError, KeyError) as error:
                reply = {"id": body["id"], "src": DEVICE_ID, "error": {"code": -103, "message": str(error)}}
            data = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler


@pytest.fixture
def device():
    return FakeShelly()


@pytest.fixture
def run(device, tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_for(device))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"

    def _run(playbook, *args, mac=MAC, password=PASSWORD, limit=HOST, keepass=None, fallback=False, mqtt=False):
        extra_vars = tmp_path / "extra_vars.yaml"
        values = {"shelly_url": url, "shelly_onboard_url": url, "shelly_mac": mac,
                  "shelly_wifi_retries": 2, "shelly_wifi_delay": 0,
                  "shelly_update_retries": 4, "shelly_update_delay": 0,
                  "shelly_restart_retries": 4, "shelly_restart_delay": 0}
        env = {**os.environ, "ANSIBLE_TIMEOUT": "3"}
        if keepass:
            values["local_keepass_databases"] = {"raspberry": {"db": str(keepass), "key": ""}}
            env.update({"KEEPASS_PASSWORD": KEEPASS_PASSWORD, "KEEPASS_DB": "", "KEEPASS_KEY": ""})
            secrets = {}
        else:
            # Like lookup results, the secrets are data, not templates: '{{' in a password stays as it is.
            secrets = {"shelly_admin_password": password, "shelly_wifi_password": WIFI_PASSWORD,
                       "shelly_wifi_ssid": WIFI_SSID}
            if fallback:
                secrets.update({"shelly_wifi_fallback_ssid": FALLBACK_SSID,
                                "shelly_wifi_fallback_password": FALLBACK_PASSWORD})
            if mqtt:
                secrets["shelly_mqtt_password"] = MQTT_PASSWORD
        # The test plug's entry in the inventory has more settings; the tests add them only where they need them.
        values["shelly_devices"] = {HOST: {"mac": mac, **({"mqtt": True} if mqtt else {})}}
        values["shelly_wifi_fallback_title"] = "WLAN-Keller" if fallback else ""
        extra_vars.write_text(json.dumps(values)[:-1] + "".join(
            f", {name}: !unsafe {json.dumps(value)}" for name, value in secrets.items()) + "}")
        return subprocess.run(
            ["ansible-playbook", playbook, "--limit", limit, "-e", f"@{extra_vars}", *args],
            cwd=ANSIBLE_DIR, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300,
        )

    yield _run
    server.shutdown()
    server.server_close()


def output(result):
    return result.stdout[-6000:] + result.stderr[-3000:]


def recap(result):
    return re.search(rf"{re.escape(HOST)}\s+: ok=(\d+)\s+changed=(\d+)\s+unreachable=(\d+)\s+failed=(\d+)",
                     result.stdout)


def changed(result):
    return int(recap(result).group(2))


# --- Inventory


def inventory():
    return yaml.safe_load((ANSIBLE_DIR / "inventory" / "hosts.yaml").read_text())


def shelly_vars():
    return yaml.safe_load((ANSIBLE_DIR / "inventory" / "group_vars" / "shellies.yaml").read_text())


def test_shellies_are_a_group_of_their_own():
    groups = inventory()["all"]["children"]
    assert HOST in groups["shellies"]["hosts"]
    assert not set(groups["shellies"]["hosts"]) & set(inventory()["all"]["hosts"])


def test_every_shelly_has_an_address_and_a_device_entry():
    hosts = inventory()["all"]["children"]["shellies"]["hosts"]
    devices = shelly_vars()["shelly_devices"]
    assert set(hosts) == set(devices)
    for name, values in hosts.items():
        assert set(values) == {"ansible_host"}, name
        assert values["ansible_host"] == "" or re.fullmatch(r"192\.168\.1\.\d+", values["ansible_host"]), name


def test_device_macs_are_upper_case_hex_or_empty():
    for name, device in shelly_vars()["shelly_devices"].items():
        mac = device.get("mac") or ""
        assert mac == "" or re.fullmatch(r"[0-9A-F]{12}", mac), name


def test_device_settings_are_in_alphabetical_order():
    for name, device in shelly_vars()["shelly_devices"].items():
        assert list(device) == sorted(device), name


def test_shellies_never_become_root_on_the_control_node():
    # The plays run on the control node (connection local): become would ask for its sudo password.
    assert shelly_vars()["ansible_become"] is False


# --- Guards


@pytest.mark.parametrize("playbook", ["onboard-shelly.yaml", "setup-shelly.yaml"])
def test_runs_without_limit_against_every_device(playbook):
    # Unlike the Pi playbooks, these need no --limit: they only reach the devices of the shellies group.
    result = subprocess.run(["ansible-playbook", playbook, "--list-hosts"], cwd=ANSIBLE_DIR,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, output(result)
    assert "Require --limit" not in result.stdout
    assert "play #2" not in result.stdout
    assert "hosts (8)" in result.stdout


@pytest.mark.parametrize("playbook", ["onboard-shelly.yaml", "setup-shelly.yaml"])
def test_a_limit_may_select_several_devices(playbook):
    # Unlike the Pi playbooks, these run against several devices at once, e.g. --limit shellies.
    result = subprocess.run(["ansible-playbook", playbook, "--limit", "shellies", "--list-hosts"], cwd=ANSIBLE_DIR,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, output(result)
    assert "Require --limit to select exactly one host" not in result.stdout
    last_play = result.stdout.split("play #")[-1]
    assert "hosts (8)" in last_play


def test_baseline_runs_against_several_devices(run, device):
    device.provision(timezone=None)
    result = run("setup-shelly.yaml", limit=f"{HOST},light-bedroom")
    assert result.returncode == 0, output(result)
    for host in (HOST, "light-bedroom"):
        assert re.search(rf"{host}\s+: ok=\d+\s+changed=\d+\s+unreachable=0\s+failed=0", result.stdout), host


@pytest.mark.parametrize("playbook", ["onboard-shelly.yaml", "setup-shelly.yaml"])
def test_does_nothing_for_a_pi(playbook):
    # The Shelly play only targets the shellies group; a Pi is never configured as a Shelly.
    result = subprocess.run(["ansible-playbook", playbook, "--limit", "testbench", "--list-hosts"], cwd=ANSIBLE_DIR,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, output(result)
    last_play = result.stdout.split("play #")[-1]
    assert "hosts (0)" in last_play


# --- Onboarding


def test_onboarding_sets_login_name_and_wlan_then_switches_the_access_point_off(run, device):
    result = run("onboard-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert device.ha1 == sha256(f"admin:{DEVICE_ID}:{PASSWORD}")
    assert device.config["sys"]["device"]["name"] == HOST
    assert device.config["wifi"]["sta"]["ssid"] == WIFI_SSID
    assert device.config["wifi"]["sta"]["enable"] is True
    assert device.wifi_password == WIFI_PASSWORD
    assert device.config["wifi"]["ap"]["enable"] is False
    # The access point goes off last: the control node loses its connection to the device with it.
    assert device.set_calls()[-1] == ("WiFi.SetConfig", {"config": {"ap": {"enable": False}}})
    assert "192.168.1.150" in result.stdout


def test_onboarding_twice_changes_nothing(run, device):
    assert run("onboard-shelly.yaml").returncode == 0
    device.calls.clear()
    result = run("onboard-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert device.set_calls() == []
    assert changed(result) == 0


def test_onboarding_keeps_the_access_point_when_the_wlan_does_not_connect(run, device):
    original = device.rpc

    def wrong_password(method, params):
        if method == "WiFi.SetConfig" and "sta" in params["config"]:
            params = copy.deepcopy(params)
            params["config"]["sta"]["pass"] = "wrong"
        return original(method, params)

    device.rpc = wrong_password
    result = run("onboard-shelly.yaml")
    assert result.returncode != 0
    assert device.config["wifi"]["ap"]["enable"] is True
    assert "did not connect" in result.stdout
    assert "LEAKCANARY" not in result.stdout


# --- Device check


@pytest.mark.parametrize("playbook", ["onboard-shelly.yaml", "setup-shelly.yaml"])
def test_another_mac_stops_before_any_change(run, device, playbook):
    device.provision()
    device.calls.clear()
    result = run(playbook, mac="112233445566")
    assert result.returncode != 0
    assert device.set_calls() == []
    assert "112233445566" in result.stdout and MAC in result.stdout


@pytest.mark.parametrize("playbook", ["onboard-shelly.yaml", "setup-shelly.yaml"])
def test_an_unknown_mac_stops_and_names_the_mac_found(run, device, playbook):
    result = run(playbook, mac="")
    assert result.returncode != 0
    assert device.set_calls() == []
    assert f"mac: {MAC}" in result.stdout


def test_mac_may_be_written_with_colons_and_in_lower_case(run, device):
    device.provision()
    result = run("setup-shelly.yaml", mac="aa:bb:cc:dd:ee:ff")
    assert result.returncode == 0, output(result)


def test_a_wrong_password_fails_without_a_change(run, device):
    device.provision()
    device.calls.clear()
    result = run("setup-shelly.yaml", password="other")
    assert result.returncode != 0
    assert "authentication failed" in result.stdout
    assert device.set_calls() == []


# --- Baseline


def test_baseline_reconciles_the_settings(run, device):
    device.provision(timezone=None)
    device.config["wifi"]["ap"]["enable"] = True
    device.config["mqtt"]["enable"] = True
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    config = device.config
    assert config["sys"]["device"]["name"] == HOST
    assert config["sys"]["location"]["tz"] == "Europe/Berlin"
    assert config["sys"]["sntp"]["server"] == "time.google.com"
    assert config["sys"]["device"]["eco_mode"] is True
    assert config["cloud"]["enable"] is False
    assert config["mqtt"]["enable"] is False
    assert config["wifi"]["ap"]["enable"] is False
    # MQTT asks for a restart
    assert ("Shelly.Reboot", {}) in device.set_calls()


def test_baseline_sets_only_what_differs(run, device):
    device.provision()
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert [call[0] for call in device.set_calls()] == ["Cloud.SetConfig"]
    # No restart needed for the cloud setting
    assert ("Shelly.Reboot", {}) not in device.set_calls()


def test_the_module_uses_no_deprecated_api(run, device):
    device.provision()
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert "DEPRECATION" not in result.stdout + result.stderr


def test_baseline_switches_bluetooth_off(run, device):
    device.provision()
    device.config["ble"]["rpc"]["enable"] = True
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert device.config["ble"]["rpc"]["enable"] is False
    assert ("Shelly.Reboot", {}) in device.set_calls()


def test_baseline_restarts_a_device_that_still_waits_for_a_restart(run, device):
    # A setting from an earlier run that wasn't followed by a restart: nothing to set now, but the device says so.
    device.provision()
    device.config["cloud"]["enable"] = False
    device.restart_required = True
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert device.set_calls() == [("Shelly.Reboot", {})]
    assert device.restart_required is False


def test_baseline_switches_bluetooth_off_on_firmware_before_2(run, device):
    # Before firmware 2.0, BLE had a switch of its own besides the RPC channel.
    device.provision()
    device.config["ble"] = {"enable": True, "rpc": {"enable": True}, "observer": {"enable": False}}
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert device.config["ble"]["enable"] is False
    assert device.config["ble"]["rpc"]["enable"] is False


def test_baseline_sets_the_second_wlan_of_a_device_that_has_one(run, device):
    device.provision()
    result = run("setup-shelly.yaml", fallback=True)
    assert result.returncode == 0, output(result)
    assert device.config["wifi"]["sta1"]["ssid"] == FALLBACK_SSID
    assert device.config["wifi"]["sta1"]["enable"] is True
    assert device.wifi_fallback_password == FALLBACK_PASSWORD
    # The first WLAN stays as it is
    assert device.config["wifi"]["sta"]["ssid"] == WIFI_SSID
    assert "LEAKCANARY" not in result.stdout + result.stderr


def test_the_second_wlan_twice_changes_nothing(run, device):
    device.provision()
    assert run("setup-shelly.yaml", fallback=True).returncode == 0
    device.calls.clear()
    result = run("setup-shelly.yaml", fallback=True)
    assert result.returncode == 0, output(result)
    assert device.set_calls() == []


def test_a_device_without_a_second_wlan_keeps_its_own(run, device):
    device.provision()
    device.config["wifi"]["sta1"].update({"ssid": "other", "enable": True})
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert device.config["wifi"]["sta1"]["ssid"] == "other"


def test_the_second_wlan_comes_from_keepass(run, device, keepass):
    device.provision()
    result = run("setup-shelly.yaml", keepass=keepass, fallback=True)
    assert result.returncode == 0, output(result)
    assert device.config["wifi"]["sta1"]["ssid"] == FALLBACK_SSID
    assert device.wifi_fallback_password == FALLBACK_PASSWORD


def test_the_test_plug_has_the_cellar_wlan_as_its_second():
    assert shelly_vars()["shelly_devices"][HOST]["wifi_fallback"] == "WLAN-Keller"


def test_a_device_entry_sends_the_status_to_mosquitto_read_only(run, device):
    device.provision()
    result = run("setup-shelly.yaml", mqtt=True)
    assert result.returncode == 0, output(result)
    mqtt = device.config["mqtt"]
    assert mqtt["enable"] is True
    assert mqtt["server"] == "192.168.1.2:1883"
    assert mqtt["user"] == "shelly"
    assert device.mqtt_password == MQTT_PASSWORD
    assert mqtt["client_id"] == HOST
    assert mqtt["topic_prefix"] == HOST
    assert mqtt["status_ntf"] is True
    # Nobody switches the device through the broker
    assert mqtt["enable_control"] is False
    assert mqtt["enable_rpc"] is False
    assert mqtt["rpc_ntf"] is False
    # MQTT settings take effect after a restart
    assert ("Shelly.Reboot", {}) in device.calls
    assert "LEAKCANARY" not in result.stdout + result.stderr


def test_mqtt_twice_changes_nothing(run, device):
    device.provision()
    assert run("setup-shelly.yaml", mqtt=True).returncode == 0
    device.calls.clear()
    result = run("setup-shelly.yaml", mqtt=True)
    assert result.returncode == 0, output(result)
    assert device.set_calls() == []
    assert changed(result) == 0


def test_a_device_without_mqtt_entry_keeps_mqtt_off(run, device):
    device.provision()
    device.config["mqtt"].update({"enable": True, "server": "192.168.1.2:1883"})
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert device.config["mqtt"]["enable"] is False
    assert device.mqtt_password is None


def test_the_mqtt_password_comes_from_keepass(run, device, keepass):
    device.provision()
    result = run("setup-shelly.yaml", keepass=keepass, mqtt=True)
    assert result.returncode == 0, output(result)
    assert device.mqtt_password == MQTT_PASSWORD
    assert "LEAKCANARY" not in result.stdout + result.stderr


def test_only_the_test_plug_sends_to_mosquitto():
    devices = shelly_vars()["shelly_devices"]
    assert [name for name, entry in devices.items() if entry.get("mqtt")] == [HOST]


def test_baseline_switches_eco_mode_on(run, device):
    device.provision()
    device.config["sys"]["device"]["eco_mode"] = False
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert device.config["sys"]["device"]["eco_mode"] is True


def test_a_device_entry_can_switch_eco_mode_off(run, device):
    device.provision()
    devices = json.dumps({"shelly_devices": {HOST: {"mac": MAC, "eco_mode": False}}})
    result = run("setup-shelly.yaml", "-e", devices)
    assert result.returncode == 0, output(result)
    assert device.config["sys"]["device"]["eco_mode"] is False


@pytest.mark.parametrize("state", ["on", "off", True])
def test_a_device_entry_sets_the_state_after_power_on(run, device, state):
    # YAML reads an unquoted on as true: that means "on", too.
    device.provision()
    devices = json.dumps({"shelly_devices": {HOST: {"mac": MAC, "initial_state": state}}})
    result = run("setup-shelly.yaml", "-e", devices)
    assert result.returncode == 0, output(result)
    assert device.config["switch:0"]["initial_state"] == ("on" if state is True else state)
    device.calls.clear()
    assert run("setup-shelly.yaml", "-e", devices).returncode == 0
    assert device.set_calls() == []


def test_without_an_entry_the_switch_restores_its_last_state_after_power_on(run, device):
    device.provision()
    device.config["switch:0"]["initial_state"] = "match_input"
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert device.config["switch:0"]["initial_state"] == "restore_last"


def test_a_device_without_a_switch_ignores_the_state_after_power_on(run, device):
    # A Plus 2PM in cover mode has cover:0 instead of switch:0
    device.provision()
    del device.config["switch:0"]
    devices = json.dumps({"shelly_devices": {HOST: {"mac": MAC, "initial_state": "on"}}})
    result = run("setup-shelly.yaml", "-e", devices)
    assert result.returncode == 0, output(result)
    assert "Switch.SetConfig" not in [call[0] for call in device.set_calls()]


def test_the_testbench_plug_restores_its_last_state_after_a_power_cut():
    assert "initial_state" not in shelly_vars()["shelly_devices"][HOST]


def test_a_device_entry_switches_a_two_relay_device_to_cover(run, device):
    device.provision()
    device.set_profile("switch")
    devices = json.dumps({"shelly_devices": {HOST: {"mac": MAC, "profile": "cover"}}})
    result = run("setup-shelly.yaml", "-e", devices)
    assert result.returncode == 0, output(result)
    assert device.profile == "cover"
    assert ("Shelly.SetProfile", {"name": "cover"}) in device.set_calls()
    # The device restarts with its new components; the run goes on with them (no switch:0 for initial_state)
    assert "Switch.SetConfig" not in [call[0] for call in device.set_calls()]
    device.calls.clear()
    assert run("setup-shelly.yaml", "-e", devices).returncode == 0
    assert device.set_calls() == []


def test_a_two_relay_device_defaults_to_switch(run, device):
    device.provision()
    device.set_profile("cover")
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert device.profile == "switch"


def test_a_device_without_profiles_gets_none(run, device):
    device.provision()
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert "Shelly.SetProfile" not in [call[0] for call in device.set_calls()]


def test_the_shutters_are_covers():
    devices = shelly_vars()["shelly_devices"]
    shutters = [name for name in devices if name.startswith("shutter-")]
    assert shutters
    for name in shutters:
        assert devices[name]["profile"] == "cover", name


def test_baseline_twice_changes_nothing(run, device):
    device.provision(timezone=None)
    assert run("setup-shelly.yaml").returncode == 0
    device.calls.clear()
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert device.set_calls() == []
    assert changed(result) == 0


def test_baseline_sets_the_login_of_a_device_set_up_with_the_app(run, device):
    # Provisioned over Bluetooth with the Shelly app: in the WLAN, but without a login.
    device.provision()
    device.ha1 = None
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert device.ha1 == sha256(f"admin:{DEVICE_ID}:{PASSWORD}")


def test_check_mode_changes_nothing_but_reports_it(run, device):
    device.provision(timezone=None)
    result = run("setup-shelly.yaml", "--check")
    assert result.returncode == 0, output(result)
    assert device.set_calls() == []
    assert changed(result) > 0


def test_baseline_only_reports_an_available_firmware_update_when_updates_are_off(run, device):
    device.provision()
    device.updates = {"stable": {"version": "1.6.0"}}
    result = run("setup-shelly.yaml", "-e", "shelly_firmware_update=false")
    assert result.returncode == 0, output(result)
    assert "1.6.0" in result.stdout
    assert "Shelly.Update" not in [call[0] for call in device.set_calls()]


def test_baseline_installs_an_available_firmware_update(run, device):
    device.provision()
    device.updates = {"stable": {"version": "1.6.0"}}
    result = run("setup-shelly.yaml")
    assert result.returncode == 0, output(result)
    assert ("Shelly.Update", {"stage": "stable"}) in device.set_calls()
    # The run waits until the device runs the new firmware
    assert device.version == "1.6.0"
    assert "1.6.0 installed" in result.stdout


def test_a_firmware_update_that_does_not_finish_fails_the_run(run, device):
    device.provision()
    device.updates = {"stable": {"version": "1.6.0"}, "broken": True}
    result = run("setup-shelly.yaml")
    assert result.returncode != 0
    assert "still runs firmware 1.5.0" in result.stdout


# --- Secrets


@pytest.mark.parametrize("playbook", ["onboard-shelly.yaml", "setup-shelly.yaml"])
def test_no_secret_reaches_the_log(run, device, playbook):
    setup = playbook == "setup-shelly.yaml"
    if setup:
        device.provision(timezone=None)
    result = run(playbook, "-vvv", "--diff", mqtt=setup)
    assert result.returncode == 0, output(result)
    assert "LEAKCANARY" not in result.stdout + result.stderr
    assert sha256(f"admin:{DEVICE_ID}:{PASSWORD}") not in result.stdout + result.stderr


@pytest.fixture
def keepass(tmp_path):
    path = tmp_path / "raspberry.kdbx"
    kp = create_database(str(path), password=KEEPASS_PASSWORD)
    group = kp.add_group(kp.root_group, "Shelly")
    kp.add_entry(group, "admin", "admin", PASSWORD)
    kp.add_entry(group, "WLAN", WIFI_SSID, WIFI_PASSWORD)
    kp.add_entry(group, "WLAN-Keller", FALLBACK_SSID, FALLBACK_PASSWORD)
    kp.add_entry(kp.add_group(kp.root_group, "smart-home"), "mosquitto shelly", "shelly", MQTT_PASSWORD)
    kp.save()
    return path


def test_onboarding_reads_the_credentials_from_keepass(run, device, keepass):
    result = run("onboard-shelly.yaml", keepass=keepass)
    assert result.returncode == 0, output(result)
    assert device.ha1 == sha256(f"admin:{DEVICE_ID}:{PASSWORD}")
    assert device.config["wifi"]["sta"]["ssid"] == WIFI_SSID
    assert device.wifi_password == WIFI_PASSWORD
    assert "LEAKCANARY" not in result.stdout + result.stderr


def test_baseline_reads_the_login_from_keepass(run, device, keepass):
    device.provision(timezone=None)
    result = run("setup-shelly.yaml", keepass=keepass)
    assert result.returncode == 0, output(result)
    assert device.config["sys"]["location"]["tz"] == "Europe/Berlin"


def test_credentials_come_from_keepass_when_not_given():
    tasks = yaml.safe_load((ANSIBLE_DIR / "roles" / "shelly" / "tasks" / "credentials.yaml").read_text())
    text = " ".join((ANSIBLE_DIR / "roles" / "shelly" / "tasks" / "credentials.yaml").read_text().split())
    assert "group=shelly_keepass_group, title=shelly_keepass_admin_title" in text
    assert "group=shelly_keepass_group, title=shelly_keepass_wifi_title, field='username'" in text
    for playbook in ("onboard-shelly.yaml", "setup-shelly.yaml"):
        pre_tasks = yaml.safe_load((ANSIBLE_DIR / playbook).read_text())[-1]["pre_tasks"]
        assert pre_tasks[0]["ansible.builtin.import_tasks"] == "tasks/keepass_credentials.yaml", playbook
    for task in tasks:
        if "lookup('keepass'" in str(task):
            assert task.get("no_log") is True, task["name"]

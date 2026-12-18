# Ansible

Ansible sets up the Pi hosts: SSH port and hardening, sudoers, base packages, rsnapshot, Docker, secret `.env` files,
the nginx certificate, the Pi-hole DNS configuration, the backup SSD of `dungeon`, and the Docker stack itself (`stack`
role plus its component roles, see [Stack components](#stack-components)).

Contents:

- [Hosts](#hosts)
- [Control node setup (once)](#control-node-setup-once)
  - [KeePass](#keepass)
- [Daily business](#daily-business)
  - [Renewing the root CA](#renewing-the-root-ca)
- [Claude on testbench](#claude-on-testbench)
- [Shelly devices](#shelly-devices)
- [Stack components](#stack-components)
- [Set up a host (new install or after a crash)](#set-up-a-host-new-install-or-after-a-crash)
  - [1. Flash the SSD](#1-flash-the-ssd)
  - [2. First boot](#2-first-boot)
  - [3. Bootstrap the host](#3-bootstrap-the-host)
  - [4. Backup access](#4-backup-access)
  - [5. Certificate and stack (restores the infrastructure state)](#5-certificate-and-stack-restores-the-infrastructure-state)
  - [6. Pi-hole](#6-pi-hole)
  - [7. App stacks (restore their volumes)](#7-app-stacks-restore-their-volumes)
  - [8. Idempotence check](#8-idempotence-check)
- [dungeon](#dungeon)
  - [Takeover of dungeon](#takeover-of-dungeon)
- [Restore](#restore)
  - [Targeted restore (host running)](#targeted-restore-host-running)
  - [Clean slate restore](#clean-slate-restore)
  - [Other stacks](#other-stacks)
  - [Monthly drill (every host)](#monthly-drill-every-host)
  - [Restore drill (testbench only)](#restore-drill-testbench-only)
- [Tests](#tests)

| Playbook | What it does |
| --- | --- |
| `secrets.yaml` | Role `secrets`: writes the host's secret files from its KeePass database (`.env` files and Compose secrets under `/etc/docker/`, the restic key pairs, the API passwords `setup-pihole.yaml` and `setup-grafana.yaml` read, and `secrets/host_values.json` with the few host values that stay out of the repo). Besides `check-certificates.yaml` the only playbook that opens KeePass: run it from the machine with the databases on a new host and whenever an entry changes, then `bootstrap.yaml --tags stack` |
| `bootstrap.yaml` | Roles `ssh`, `base`, `docker`, `nvidia_gpu` (deepthought only), `secrets_check`, `argon_fan` (raspi only), `backup_target` (dungeon only), `claude_agent` (testbench and deepthought), `stack`: SSH port and key-only login, a check that the host has at least `base_swap_min_mb` (1024) MB of swap, DNS fallback while Pi-hole is down, memory cgroup on the kernel command line, Wake-on-LAN on the wired interface (`base_wake_on_lan`, deepthought), the WLAN radio off through the boot config (`base_wifi_enabled: false`, raspi and dungeon, which are wired; takes effect after a reboot), packages, sysctl, sudoers, rsnapshot cron, the `atop` recorder (`sudo atop -r /var/log/atop/atop_YYYYMMDD` replays a day, `t`/`T` step through the samples, `b` jumps to a time), Docker, NVIDIA's driver and Container Toolkit (from NVIDIA's CUDA repository, driver branch pinned by `nvidia_gpu_driver_branch`; takes effect after a reboot, containers get the GPU through CDI with `--device nvidia.com/gpu=all`), fan control of the Argon ONE V2 case, [Claude Code with Remote Control](#claude-on-testbench), a check that every secret file `secrets.yaml` writes is there (owner and mode included; otherwise it stops with a hint to run `secrets.yaml`), nginx/resticprofile config, docker networks, `docker compose up` (tag `stack` for the stack alone) |
| `update.yaml` | `apt dist-upgrade` with autoremove; reports when the host needs a reboot. Run on purpose, `bootstrap.yaml` doesn't upgrade packages (raspberry#237) |
| `check-certificates.yaml` | Copies the root CA from KeePass to the host and into its system trust store, renews `/etc/docker/infrastructure/nginx/<host>.pem` when it expires within 30 days or isn't signed by that CA, restarts nginx and the containers labelled `root-ca.restart-on-change=true` when the root CA changes. Stops on an expired root CA, warns 400 days before it expires, and never issues a host certificate that outlives the root |
| `setup-pihole.yaml` | Syncs A records, CNAME records, block lists, groups, clients and domains from `configs/pihole.yaml` through the Pi-hole REST API |
| `setup-grafana.yaml` | Syncs the data sources and folders from `configs/grafana.yaml` and the dashboards from `configs/grafana/dashboards/<folder uid>/<dashboard uid>.json` through Grafana's HTTP API, and deletes the ones Grafana holds beyond them (only on the host running the `monitoring` component) |
| `onboard-shelly.yaml` | Role `shelly` (`onboard`): login, name and WLAN of a new or reset Shelly through its own access point, then switches the access point off ([Shelly devices](#shelly-devices)). Opens KeePass (`raspberry`) |
| `setup-shelly.yaml` | Role `shelly`: baseline of a Shelly in the home network (name, login, time zone, NTP, eco mode, cloud, MQTT, Bluetooth, access point off, second WLAN, stable firmware update) through its RPC API, setting only what differs. Opens KeePass (`raspberry`) |

## Hosts

Defined in `inventory/hosts.yaml`, which only says how to reach each host. Settings shared by all hosts (SSH key,
`become`, KeePass paths) are in `inventory/group_vars/all/`, per-host values (`dhparameter_bits`) in
`inventory/host_vars/<host>.yaml`:

| Host | IP | SSH port | User |
| --- | --- | --- | --- |
| `raspi` | 192.168.1.2 | 1357 | `smarthome` (production) |
| `dungeon` | 192.168.1.5 | 1359 | `dragon` (production: private cloud and backup target) |
| `testbench` | 192.168.1.7 | 4242 | `testuser` |
| `deepthought` | 192.168.1.8 | 4243 | `marvin` (PC for local LLMs, Debian on amd64; Claude rolls out to it) |

> All playbooks target `hosts: all` and refuse to run without `--limit <host>`, so a forgotten `--limit`
> never reaches `raspi` by accident.

## Control node setup (once)

Run everything from `ansible/`, so that `ansible.cfg` and the inventory are picked up.

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt   # in the repo root
source .venv/bin/activate
cd ansible
ansible-galaxy collection install -r requirements.yaml
```

You also need:

- the SSH key `~/.ssh/id_ed25519` (its public key goes onto the Pi),
- the KeePass database and key file (see below).

### KeePass

Every host reads its secrets from its own KeePass database (host variable `keepass_database`: `raspberry` by default,
`dungeon` for dungeon, `testbench` for testbench). The root CA (`Domain/rootCA`) has a database of its own,
`keepass_ca_database` (`ca`, #10), which only `check-certificates.yaml` opens, next to the host's database: that run
needs both master passwords (`bin/with-keepass` stores one per database). `secrets.yaml` opens only the host's database.
No other playbook opens KeePass: `bootstrap.yaml`, `update.yaml`, `setup-pihole.yaml` and `setup-grafana.yaml` read
what they need from the files `secrets.yaml` wrote on the host, so they also run where the databases aren't (on
testbench itself, for one). They stop with a hint to run `secrets.yaml` when a file is missing.

`setup-pihole.yaml` and `setup-grafana.yaml` verify the Pi-hole and Grafana APIs against the public root CA
certificate, which they read from a local copy: `local_root_ca_cert` in `local.yaml` (default
`/usr/local/share/ca-certificates/home-root-ca.crt`, where WSL trusts it after step 4 of "Renewing the root CA" below;
on a Pi as control node, the copy `check-certificates.yaml` put into its trust store).
Both playbooks stop at the start if the file is missing or holds no certificate.

The paths depend on your machine, so they aren't in the repo. Set them once in a local file that git ignores, one
entry per database in `local_keepass_databases`:

```sh
cp inventory/group_vars/all/local.example.yaml inventory/group_vars/all/local.yaml
# then edit the db and key paths of raspberry, dungeon, testbench, deepthought and ca in local_keepass_databases,
# and local_root_ca_cert
```

Database names are lowercase letters, digits and `_` (`my-db` fails with a message). `KEEPASS_DB` / `KEEPASS_KEY` win
over `local.yaml` for `raspberry`, and the old `local_keepass_db` / `local_keepass_key` still work for it. A run fails
at the start if the files aren't found.

Keep the databases on a path WSL sees without a mount of its own, i.e. under `/mnt/c`. A Google Drive
drive letter (`H:`, `/mnt/h` in WSL) needs its own mount, which breaks regularly. With Google Drive for
desktop, either mirror My Drive, or stream it into a folder on `C:` and make the KeePass folder
available offline (right click in Explorer).

The master password of each database is asked for at the start of each run, unless it is set in the environment:
`KEEPASS_PASSWORD` for `raspberry`, `KEEPASS_PASSWORD_<NAME>` for the others (`KEEPASS_PASSWORD_DUNGEON`,
`KEEPASS_PASSWORD_TESTBENCH`, `KEEPASS_PASSWORD_DEEPTHOUGHT`, `KEEPASS_PASSWORD_CA`). On WSL,
`bin/with-keepass` sets them from Windows Credential Manager, so runs need no prompt. Variables that are already set
stay as they are.

```sh
bin/with-keepass --store            # raspberry; once, and again after changing the master password
bin/with-keepass --store dungeon    # the dungeon database
bin/with-keepass --store testbench  # the testbench database
bin/with-keepass --store ca         # the root CA database (check-certificates.yaml)
bin/with-keepass ansible-playbook secrets.yaml --limit testbench --check --diff
bin/with-keepass --forget dungeon   # remove one again (default: raspberry)
```

Each password is stored under "Web Credentials" as `<name>-keepass` (`raspberry-keepass`, `dungeon-keepass`; user
`keepass`) and protected by your Windows login. Anyone who can run commands as you can read it, just like the database
itself. Without a stored password, `with-keepass` still runs the command and the playbook asks, naming the database.

Groups in the lookup are paths (`group='smart-home/deconz - Phoscon-GW'`); a group or entry that is missing or matches
more than once fails the run instead of picking one.

#### Entries each database needs

Group/title, with the fields the roles read:

| Database | Entry | Content |
| --- | --- | --- |
| `raspberry`, `testbench` | `Pihole/pihole`, `Pihole/outbound` | passwords of the host's two Pi-holes |
| `raspberry`, `testbench` | `Discord/Docker Webhook` | fields `id` and `token` (a webhook per host, so Discord shows which host wrote) |
| `raspberry`, `testbench` | `Backup/Resticprofile` | password: the passphrase of the host's restic repository (testbench's is throwaway) |
| `raspberry`, `testbench` | `Backup/Resticprofile SSH` | attachments `id_ed25519` and `id_ed25519.pub`: the host's restic key pair |
| `raspberry`, `testbench` | `Backup/Dungeon` | field `ssh-port`: dungeon's ssh port for the sftp backup target |
| `raspberry`, `testbench` | `smart-home/mosquitto` | password of the devices' Mosquitto user `mosquitto` |
| `raspberry`, `testbench` | `smart-home/mosquitto homeassistant` | password of Home Assistant's Mosquitto user `homeassistant` |
| `raspberry`, `testbench` | `smart-home/mosquitto shelly` | password of the Mosquitto user `shelly`, which the Shellies with `mqtt: true` send their status as (`setup-shelly.yaml` reads it from `raspberry`) |
| `raspberry`, `testbench`, `deepthought` | `smart-home/mosquitto deepthought` | password of deepthought's read-only Mosquitto user `deepthought` (the test plug's power readings); the same value in all three, on deepthought only with `secrets_power_meter` |
| `raspberry`, `testbench` | `smart-home/deconz - Phoscon-GW/Deconz VNC` | password of deCONZ' VNC |
| `raspberry`, `testbench` | `Discord/Home Assistant Webhook` | fields `id` and `token`: the webhook of Home Assistant's notifications (`discord_webhook_url` in its `secrets.yaml`) |
| `raspberry`, `testbench` | `smart-home/FRITZ!Box Home Assistant` | user name and password of a FRITZ!Box user with the right "FRITZ!Box Einstellungen": Home Assistant wakes deepthought through it (`fritzbox_username`/`fritzbox_password` in its `secrets.yaml`) |
| `raspberry` | `Shelly/admin` | password of the Shelly devices' user `admin` (`onboard-shelly.yaml`, `setup-shelly.yaml`) |
| `raspberry` | `Shelly/WLAN` | user name: the SSID of the home WLAN, password: its password (`onboard-shelly.yaml`) |
| `raspberry` | `Shelly/WLAN-Keller` | user name: SSID, password: a second WLAN for the devices whose `wifi_fallback` names it (`setup-shelly.yaml`) |
| `ca` | `Domain/rootCA` | the root CA (`keepass_ca_database`): password, attachments `rootCA.pem` and `rootCA.key` |
| `testbench`, `dungeon` | `OpenCloud/admin` | password: the initial password of OpenCloud's user `admin` (private-cloud) |
| `testbench`, `dungeon` | `Paperless/secret key` | password: Paperless' Django secret key, a long random string (private-cloud) |
| `testbench`, `dungeon` | `Paperless/database` | password: the password of Paperless' database user (set on the database's first start) |
| `testbench`, `dungeon` | `Paperless/admin` | password: the initial password of Paperless' user `admin` |
| `dungeon` | `Backup/Resticprofile` | password: the passphrase of dungeon's own restic repository, also a key of raspi's repository (offsite copy) |
| `dungeon` | `Backup/Offsite` | user name, URL (the host name, `https://` and a trailing `/` are cut off), attachments `id_ed25519` and `id_ed25519.pub`: the offsite target and the key pair it accepts |
| `dungeon` | `Backup/Resticprofile Offsite` | password: the passphrase of the offsite repositories |
| `dungeon` | `Discord/Docker Webhook` | fields `id` and `token` (healthmonitor) |
| `dungeon` | `Discord/Monitoring Webhook` | fields `id` and `token` (Grafana's alerts; only the host running the `monitoring` component) |
| `dungeon` | `Pihole/outbound` | password of dungeon's outbound Pi-hole |
| `dungeon` | `Monitoring/Grafana admin` | password of the monitoring Grafana's user `admin` (only the host running the `monitoring` component) |
| `raspberry`, `testbench`, `dungeon`, `deepthought` | `Monitoring/Metrics writer <host>` | password of the host's monitoring agent for the write path (`Metrics writer raspi` in raspberry, and so on; only hosts running `monitoring_agent`) |
| `dungeon` | `Monitoring/Metrics writer <host>` for every host in `monitoring_writers` | the same passwords, copied from the other hosts' databases: the central host writes their hashes into nginx' password file |
| `testbench`, `deepthought` | `GitHub/Claude agent` | password: the GitHub token of Claude on the host (`GH_TOKEN`; only hosts with `secrets_claude_agent`) |
| `deepthought` | `Ollama/API token` | password: the bearer token of local-ai's Ollama behind nginx (`https://ollama.deepthought`), at least 32 letters, digits, `-` or `_`; Home Assistant and Paperless send it (only hosts with `secrets_ollama`) |
| `dungeon` | `Paperless/paperless-gpt` | password: the API token of a Paperless user of its own for paperless-gpt (OCR with local-ai's vision model; only hosts with `secrets_paperless_ai`) |
| `dungeon` | `Ollama/API token` | the same token, copied from deepthought's database: Paperless sends it for its AI suggestions (only hosts with `secrets_paperless_ai`) |
| `testbench` | `smart-home/Home Assistant Claude MCP` | field `testbench-token`: a long-lived access token of testbench's Home Assistant, for its MCP server (`HA_TESTBENCH_TOKEN`; not on hosts with `claude_agent_homeassistant: false`) |
| `testbench` | `Ollama/API token` | the same token, copied from deepthought's database: Claude's local LLM MCP server sends it (`OLLAMA_API_TOKEN`; only hosts with `secrets_claude_agent_ollama`) |

Every host reads the same entry names from its own database, and only the entries of the parts it runs
(`stack_components`, `secrets_smart_home_env`, `secrets_opencloud`, `secrets_paperless`, `secrets_paperless_ai`,
`secrets_claude_agent`, `secrets_claude_agent_ollama`, `secrets_power_meter`, `secrets_ollama`). dungeon's database
holds nothing of the smart-home stack and no restic key pair (its repository is local). The titles of the Discord,
restic, OpenCloud and Paperless entries are host variables (`discord_docker_webhook_title`,
`discord_monitoring_webhook_title`, `resticprofile_ssh_key_title`, `resticprofile_passphrase_title`,
`monitoring_grafana_admin_title`, `opencloud_admin_title`, `paperless_*_title`, `claude_agent_*_title`, defaults in
`roles/secrets/defaults/main.yaml`); no host overrides them.

Passwords may hold any printable character (`$`, `{{ }}`, quotes, backslashes, `#`, blanks, umlauts): the secrets role
quotes every `.env` value for Compose (`dotenv_quote`). Containers get their passwords as Compose secrets instead
wherever the image can read a file (files in `/etc/docker/<stack>/secrets/`, read by the container from
`/run/secrets/<name>`): the restic passphrase, Grafana's admin password, both Pi-holes (`WEBPASSWORD_FILE`),
healthmonitor (a shell in its entrypoint loads the notification URL), and the files for the app stacks (smart-home's
deCONZ VNC password, Mosquitto passwords and Home Assistant's `secrets.yaml`, OpenCloud's admin password, Paperless).
Compose neither interpolates nor quotes them. smart-home's `.env` holds no secret any more, only deCONZ' device
(smart-home#2). The secrets
role refuses, before writing anything, line breaks and other control characters in any entry, `\` in the
deCONZ VNC password (deCONZ' start script changes it) and, in the Grafana admin password, `${...}`, `$__name{...}` and
blanks at either
end (Grafana trims and expands them when it reads the password).

#### Put the restic key pairs into KeePass

The sftp clients (raspi, testbench) back up to dungeon with a key pair from KeePass, which the `secrets` role writes to
the host. A rebuilt host has the same key, so dungeon's `authorized_keys` (`backup_target_clients` in
`host_vars/dungeon.yaml`) never changes. Nothing is generated on the host any more (`init-restic.sh` is gone).

- raspi: keep the key that dungeon already accepts. Copy `id_ed25519` and `id_ed25519.pub` from
  `/etc/docker/infrastructure/resticprofile/.ssh/` on raspi to your machine (they are root-owned, so copy them with
  `sudo`; the private key is mode 0600), attach both to the entry `Backup/Resticprofile SSH` in the `raspberry`
  database and delete the copies. Check that the public key equals `backup_target_clients.raspi`.
- testbench: keep its existing key as well. Copy `id_ed25519` and `id_ed25519.pub` from
  `/etc/docker/infrastructure/resticprofile/.ssh/` on testbench exactly as for raspi, attach both to
  `Backup/Resticprofile SSH` in the `testbench` database and check that the public key equals
  `backup_target_clients.testbench`. A new pair
  (`ssh-keygen -t ed25519 -N '' -C resticprofile@testbench -f ./id_ed25519`) needs its public key in
  `host_vars/dungeon.yaml` and a dungeon run first. Delete the copies after attaching them.

The `secrets` role compares the public key of the entry with `backup_target_clients.<host>` before it writes the key
files and stops with the next step if they differ, so a wrong attachment never replaces a working key. The comparison
uses public keys only.

## Daily business

```sh
# Check a host is reachable
ansible testbench -m ping

# Dry run first, always
ansible-playbook bootstrap.yaml --limit testbench --check --diff

# Apply: config, Docker, stack (checks the secret files, opens no KeePass)
ansible-playbook bootstrap.yaml --limit testbench

# A KeePass entry changed, or a new host: write the secret files, then hand them to the containers
bin/with-keepass ansible-playbook secrets.yaml --limit testbench --check --diff
bin/with-keepass ansible-playbook secrets.yaml --limit testbench
ansible-playbook bootstrap.yaml --limit testbench --tags stack

# OS updates (apt dist-upgrade); tells you when a reboot is needed
ansible-playbook update.yaml --limit testbench

# Check / renew the nginx certificate
ansible-playbook check-certificates.yaml --limit testbench

# Change DNS records, block lists, groups, clients or domains of a Pi-hole (pihole or outbound):
# edit configs/pihole.yaml, then
ansible-playbook setup-pihole.yaml --limit testbench
# Each instance is reached at <name>.<host> (pihole.testbench, outbound.testbench); set host in its config entry to override

# Change Grafana's data sources, folders, dashboards or alerting (contact point, policy, alert rules) (dungeon, the host
# running the monitoring component): edit configs/grafana.yaml or configs/grafana/dashboards/, then (check mode
# reports what it would change)
ansible-playbook setup-grafana.yaml --limit dungeon --check
ansible-playbook setup-grafana.yaml --limit dungeon

# Redeploy / update only the Docker stack (config, networks, compose up; reloads nginx on config changes)
ansible-playbook bootstrap.yaml --limit testbench --tags stack
```

A second run of `bootstrap.yaml` should end with `changed=0`.

### Docker daemon config

The `docker` role writes `/etc/docker/daemon.json` and restarts dockerd when it changed, which stops every container
for a moment: on raspi and dungeon pick a quiet time. Container logs use the `local` driver with at most 3 files of
10 MB per container (`docker_daemon_log_driver`, `docker_daemon_log_opts`, #70); `docker logs` reads them as before.
A changed log setting only applies to containers created after the restart, so recreate the running ones once, per
Compose project (`docker compose ls` lists them with their compose files):

```sh
# On the host, for each project (infrastructure, smart-home, ...), with the compose file docker compose ls shows
docker compose -p <project> -f <compose file> up -d --force-recreate
# Shows local for a recreated container
docker inspect --format '{{.HostConfig.LogConfig.Type}}' <container>
```

When an image tag changed (a Renovate update), the dry run can't pull the new image, so Compose can't simulate
recreating its containers. "Ensure the stack is up" then reports `changed`, and "Note the image that check mode
couldn't pull" names the image; the real run pulls it. Any other Compose error still fails the dry run.

### Renewing the root CA

The root CA signs every host certificate; browsers, phones and tools trust the hosts only through it. When it expires,
every internal HTTPS service is invalid at once, even with fresh host certificates (the first root, "Raspi Root",
expired on 2026-11-02). `check-certificates.yaml` stops on an expired root and warns 400 days before the expiry. To
replace it:

1. **Create the new root on the control node**, in a RAM-only directory, so the key never touches a disk unencrypted
   (it is encrypted with the passphrase anyway).

   ```sh
   umask 077 && cd "$(mktemp -d /dev/shm/rootca.XXXXXX)"
   openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -aes256 -out rootCA.key   # asks for the passphrase
   openssl req -x509 -new -key rootCA.key -sha256 -days 3650 -out rootCA.pem \
     -subj "/C=DE/ST=BY/O=Home/CN=Home Root CA 2026" \
     -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
     -addext "keyUsage=critical,keyCertSign,cRLSign"
   openssl x509 -in rootCA.pem -noout -subject -dates -fingerprint -sha256
   ```

2. **KeePass** (`keepass_ca_database`): rename the old entry `Domain/rootCA` (e.g. to `rootCA 2021`), create a new
   `Domain/rootCA` with the passphrase as password and the attachments `rootCA.pem` and `rootCA.key`. Copy
   `rootCA.pem` somewhere for step 4 (it is public), then delete the directory: `cd && rm -rf /dev/shm/rootca.*`.

3. **Hosts**, testbench first. The role sees that the host certificate isn't signed by the new root, issues a new one
   and reloads nginx:

   ```sh
   bin/with-keepass ansible-playbook check-certificates.yaml --limit testbench
   bin/with-keepass ansible-playbook check-certificates.yaml --limit raspi
   bin/with-keepass ansible-playbook check-certificates.yaml --limit dungeon
   ```

   Containers that bind-mount `/etc/ssl/certs/rootCA.pem` keep seeing the old file until they are restarted, because
   the role replaces the file. The role restarts the running containers labelled `root-ca.restart-on-change=true`
   (OpenCloud on dungeon) when the root CA changes; restart any other such container yourself.

4. **Clients**: install the new `rootCA.pem` as a trusted root and remove the old one.
   - Windows: `certutil -user -addstore Root rootCA.pem` (or `certmgr.msc`, *Trusted Root Certification
     Authorities*). Firefox uses Windows' roots only with `security.enterprise_roots.enabled`; otherwise import it
     under *Settings → Privacy & Security → Certificates*.
   - Android: *Settings → Security → More security settings → Encryption & credentials → Install a certificate →
     CA certificate* (the names differ by vendor); remove the old one under *Trusted credentials → User*.
   - Linux and WSL (curl, rclone and other Go tools): copy it to `/usr/local/share/ca-certificates/home-root-ca.crt`,
     run `sudo update-ca-certificates`. On the control node, that file is also `local_root_ca_cert` (see KeePass).

5. **Check** from a client: `openssl s_client -connect opencloud.dungeon:443 -servername opencloud.dungeon
   -CAfile rootCA.pem </dev/null | grep 'Verify return code'` must print `0 (ok)`.

## Claude on testbench

The `claude_agent` role (hosts with `claude_agent_enabled`: testbench and deepthought) runs Claude Code
with Remote Control, so a session on the host can be started from the Claude app. On testbench:

- the user `claude` (UID 1500, no password, no sudo, not in `docker`) with `~/src` as the sessions' working directory;
- its own ssh key, accepted by the deploy user (`testuser`) from testbench itself only, so the playbooks in a session
  run with the inventory as it is and `--limit testbench`;
- Claude Code's native binary in the pinned version (`claude_agent_version`, updated by Renovate) from npm's platform
  package, checked against the registry's sha512, below `/opt/claude-code/` and owned by root, self-updates off;
- the service `claude-remote-control` (hardened systemd unit, `MemoryMax=768M`), which reads the GitHub and Home
  Assistant tokens from `/etc/claude-agent/env` (written by `secrets.yaml` with `secrets_claude_agent`) and starts
  once `claude` has logged in;
- the repositories infrastructure, smart-home, private-cloud and homelab-engineering in `~/src`, cloned once from
  `main` (the role never pulls: they are Claude's working copies), each with its `.venv` and the Ansible collections;
- homelab-engineering's shared Claude config (guard, hosts policy, user-wide CLAUDE.md, skills), installed once with
  `setup/install-claude-config.sh`; after a change there, pull and run the script again on testbench;
- git as `Claude on testbench`, with GitHub credentials from `gh` (the token in `GH_TOKEN`);
- Home Assistant's MCP server `ha-mcp` (`claude_agent_ha_mcp_version`, Renovate, the same version as smart-home's
  `.mcp.json`) in a venv below `/opt/ha-mcp/`, for testbench's own Home Assistant: claude's user-scope MCP server
  `homeassistant`, started through `/usr/local/bin/claude-ha-mcp` with the token from the service's environment.
  The Docker servers of smart-home's `.mcp.json` are denied in `/etc/claude-code/managed-settings.json`. No
  `managed-mcp.json`: it would take every other MCP server from the sessions, the tools they report back with included;
- the Docker API, read-only, through `docker_socket_proxy` on `127.0.0.1:2375` (`docker_socket_proxy_host_port`,
  `DOCKER_HOST` in the service's environment), including the containers' logs (`docker_socket_proxy_allow_logs`).

deepthought gets the same, with `deepthought` in place of `testbench` and `marvin` as the deploy user, but without
Home Assistant (`claude_agent_homeassistant: false`): no `ha-mcp`, and its database holds only the GitHub token. Of the
stack it runs only `docker_socket_proxy`; it has no NetworkManager and no Pi-hole of its own
(`base_dns_fallback_enabled: false`), and it is the one host on amd64. Its NVMe SSD gets no Host Memory Buffer
(`base_grub_cmdline_params`, a GRUB drop-in): with one, the SSD's firmware corrupted memory and the file system.

Setup, once the KeePass entries are in the `testbench` database:

```sh
bin/with-keepass ansible-playbook secrets.yaml --limit testbench
ansible-playbook bootstrap.yaml --limit testbench --check --diff
ansible-playbook bootstrap.yaml --limit testbench
# on testbench:
sudo -iu claude claude auth login
sudo -iu claude bash -c 'cd ~/src && claude'   # accept the workspace trust dialog, then /exit
sudo -iu claude bash -c 'cd ~/src && claude remote-control'   # answer "Enable Remote Control?" with y, then Ctrl+C
sudo systemctl start claude-remote-control
```

The login is a full `claude auth login`: Remote Control doesn't take a long-lived token (`claude setup-token`). Remote
Control also refuses to start in a workspace nobody has trusted yet, and until someone has enabled it once; only an
interactive `claude` and `claude remote-control` ask for these. A
change of version, settings or unit restarts the service, which ends the open sessions.

## Shelly devices

The Shelly devices (Gen2+, e.g. Plus 2PM, Plug M Gen3) are hosts of the inventory group `shellies` (#89):
`inventory/hosts.yaml` gives the address reserved in the Fritzbox, `inventory/group_vars/shellies.yaml` the MAC and,
optionally, the name. Both playbooks talk to the device's RPC API from the control node (connection local, module
`shelly_rpc` of the role, which answers the device's SHA-256 digest login), read the credentials from the
`raspberry` database and check the device's MAC before they change anything. Automations, scenes and entities stay
in Home Assistant.

A new or reset device:

1. Add it to `shellies` in `inventory/hosts.yaml` (`ansible_host: ""` until it has an address) and to
   `shelly_devices` in `inventory/group_vars/shellies.yaml`, with its MAC (12 hex digits; on the label, and the
   end of its access point's name). With an empty MAC, the playbooks stop and name the MAC they found.
2. Power it on and connect the control node to its access point (`ShellyPlugMG3-<MAC>`, `ShellyPlus2PM-<MAC>`, ...;
   the device is at `192.168.33.1`). On WSL, connect Windows; WSL reaches the address through it.
3. Onboard it: sets the login, the name and the WLAN, waits until the device has an address in the WLAN and shows it,
   then switches the access point off. If the device doesn't get into the WLAN, the access point stays on.

   ```sh
   bin/with-keepass ansible-playbook onboard-shelly.yaml --limit <device>
   ```

4. Reconnect the control node to the home WLAN. In the Fritzbox (Home Network > Network > the device > edit), tick
   "Always assign this network device the same IPv4 address", by hand. Enter the address as `ansible_host`.
5. Baseline, and a second run that must end with `changed=0`:

   ```sh
   bin/with-keepass ansible-playbook setup-shelly.yaml --limit <device> --check --diff
   bin/with-keepass ansible-playbook setup-shelly.yaml --limit <device>
   ```

   Without `--limit`, both playbooks run against every device of the group `shellies`.

A device set up with the Shelly app (Bluetooth) or one that is already in the WLAN skips steps 2 and 3:
`setup-shelly.yaml` also sets a missing login. An available stable firmware update is installed and the run waits
until the device runs it; `-e shelly_firmware_update=false` only reports it. A device whose entry has
`wifi_fallback` (the title of a KeePass entry in the group `Shelly`) gets that WLAN as its second one (`sta1`); on
the others, `sta1` is left alone. After power on, a switch restores its last state; `initial_state` in the entry
sets another one (e.g. `"on"`). The baseline values (time zone, NTP server, eco mode, cloud, MQTT, Bluetooth) are the
`shelly_*` defaults in `roles/shelly/defaults/main.yaml`; per device, `eco_mode: false` switches eco mode off, and
`mqtt: true` makes the device send its status to raspi's Mosquitto (user `shelly`, topics below its inventory name;
RPC and control over MQTT stay off). deepthought reads the test plug's power from there with a read-only user.
A two-relay device (Plus 2PM) runs the profile of its entry, `switch` (default) or `cover` for a shutter; a change
restarts the device and drops its webhooks and schedules.

## Stack components

The `stack` role assembles the Docker stack from component roles: `reverse_proxy` (nginx), `portainer`, `unbound`,
`pihole`, `outbound`, `resticprofile` (backups, restore helper), `docker_socket_proxy` (the Docker API, read-only, at
`tcp://docker-socket-proxy:2375` in the internal network `docker-api`), `healthmonitor`, `landing_page` (see
[Landing page](#landing-page)), `monitoring` (the central part of the monitoring: VictoriaMetrics and Grafana, #39) and
`monitoring_agent` (Telegraf with the metrics of the host and its containers, sent to `monitoring_agent_url`, see
[Monitoring](#monitoring)). Each
brings its compose fragment and config; `stack` merges the fragments, runs the clean-slate restore and
`docker compose up`. `stack_components` lists the enabled ones and defaults to all but `monitoring`, which only the
host running it lists. To run fewer on a host, set it in `inventory/host_vars/<host>.yaml` (components must be
listed with the dependencies they need, e.g. `reverse_proxy` for the vhosts and the landing page, and
`docker_socket_proxy` for `healthmonitor` and `monitoring_agent`).

Only `portainer` (which manages containers) and `docker_socket_proxy` mount the Docker socket; healthmonitor and
Telegraf read the container list, stats and engine info from the proxy, which answers every other request and every
POST with 403.

| Host | Components |
| --- | --- |
| `raspi`, `testbench` | all but `monitoring` |
| `dungeon` | `reverse_proxy`, `portainer`, `unbound`, `outbound`, `resticprofile`, `docker_socket_proxy`, `healthmonitor`, `landing_page` (no LAN Pi-hole), `monitoring`, `monitoring_agent` |

dungeon also has the host role `backup_target` (SSD mount, `restic` user), which is not part of the `stack` tag. Its
nginx serves the vhosts `portainer`, `outbound`, `opencloud`, `paperless`, `grafana` and `metrics`, and its
resticprofile backs up to a local repository on the SSD (see [dungeon](#dungeon)).

### Monitoring

The central part (`monitoring`) runs on the host named by `monitoring_agent_central_host`
(`inventory/group_vars/all/monitoring.yaml`, dungeon for now). Every agent writes to
`https://metrics.<central host>/write`: nginx there takes writes signed in as one of the hosts in `monitoring_writers`
(host_vars of the central host) and passes them on to VictoriaMetrics; it serves nothing else of VictoriaMetrics but
`/health`. Each agent signs in as its host name with its password from `Monitoring/Metrics writer <host>`, a Compose
secret Telegraf reads through its Docker secret store, and checks nginx' certificate against the root CA. On the
central host the agent reaches nginx in the network `siz`; on any other host through the LAN, at the central host's
IP, which the role looks up on the Pi.

The agent also reports the lifetime of the host's nginx certificate and of the root CA (`x509_cert_expiry`, panel
*Certificate lifetime* on the Hosts dashboard). Its healthcheck fails while `https://metrics.<central host>/health`
doesn't answer, so healthmonitor on every other host reports an outage of the central host.

On a Raspberry Pi the agent reads the under-voltage flag of the kernel's `raspberrypi-hwmon` driver every second and
sends the maximum of each interval (`raspberrypi_under_voltage_max`); the role leaves the input out on a host without
the driver. The flag is bit 16 of `vcgencmd get_throttled` (under-voltage has occurred), which the kernel reads and
clears every 2 s.

Grafana alerts through Discord (the central host's `Discord/Monitoring Webhook`): a disk more than 90 % full for 15
minutes, a certificate ending within 21 days (`check-certificates.yaml` renews within 30), under-voltage within the
last 10 minutes, and a host above 75 °C for 5 minutes (Raspberry Pi 4 and 5 lower their clock from 80 °C). The rules,
the contact point and the policy are in `configs/grafana.yaml`; `setup-grafana.yaml` writes them through the
provisioning API, so the UI shows them read-only.

To add a host (`monitoring_agent` is in the default `stack_components`): put its password into its own database and
into the central host's (both `Monitoring/Metrics writer <host>`), and its name into `monitoring_writers`. Then run
`bootstrap.yaml --tags stack` on the central host first (nginx' password file) and on the new host after. Moving the
central part to another host: `monitoring_agent_central_host`, the new host's `stack_components`, `monitoring_writers`,
`reverse_proxy_vhosts` and `certificate_check_subdomains` (`metrics`), then `check-certificates.yaml` there.

### Landing page

`https://<host>/` shows [Homepage](https://gethomepage.dev) (component `landing_page`, #4) instead of nginx's default
page: a tile for each web UI nginx serves on the host, with a status dot, the host's CPU, memory, disk, temperature
and uptime, and links to the other hosts. The free space covers `landing_page_disks` (dungeon: the backup SSD too),
mounted read-only into the container, in GiB/TiB. The tiles come from `reverse_proxy_vhosts` and `landing_page_services`
(name, group, icon, the upstream the status dot checks); a vhost without an entry there gets no tile. A new vhost
needs an entry, or `test_landing_page.py` fails. Homepage runs read-only as 1000:1000 in the network `siz` without
internet; it reads its config (`/etc/docker/infrastructure/homepage/`) on every request, so a playbook run changes the
page without a restart. Its icons come from the dashboard-icons on jsDelivr, loaded by the browser.

## Set up a host (new install or after a crash)

The same steps for a new Pi and for one rebuilt after a crash or reinstall. On a host with a backup, the state that
isn't IaC comes back from restic by itself in steps 5 and 7, before the stacks start
([how it decides](#clean-slate-restore)). `<target>` is the inventory host (`raspi`, `dungeon` or `testbench`);
`<user>`, `<ip>` and `<port>` are its values in `inventory/hosts.yaml`. Playbooks run in `ansible/` on the control node,
with the venv of this repo activated (`source ../.venv/bin/activate`, see [Control node setup](#control-node-setup-once));
the app repos' playbooks use the same venv. Every playbook step is a dry run (`--check --diff`), a real run and, at the
end ([step 8](#8-idempotence-check)), a second run that reports `changed=0`.
Where dungeon differs, the step says so; [dungeon](#dungeon) has the details.

### 1. Flash the SSD

In Raspberry Pi Imager:

1. Device: Raspberry Pi 4 (dungeon: Raspberry Pi 5). OS: Raspberry Pi OS Lite (64-bit), Debian trixie. Storage: the
   SSD (USB adapter); on dungeon the NVMe drive. **dungeon: unplug the backup SSD first**, so it can't be picked as
   the target.
2. Edit settings (OS customisation):
   - Hostname: `raspi`, `dungeon` or `testbench`
   - Username: `smarthome` (raspi), `dragon` (dungeon) or `testuser` (testbench), with a password
   - Services: enable SSH, **public-key authentication only**, paste the content of `~/.ssh/id_ed25519.pub`
3. Write.

Booting from USB needs a bootloader with USB boot enabled. If the Pi does not boot from the SSD, flash
*Misc utility images → Bootloader → USB Boot* to an SD card once and boot from it. (The Pi 5 of dungeon boots from
its NVMe drive.)

### 2. First boot

Connect the SSD, boot the Pi and make sure it gets the IP from the inventory (e.g. a fixed DHCP lease in the
router). **dungeon: boot without the backup SSD** (it has no boot partition, but there is no reason to risk it). The new
install has a new host key, so remove the old ones for both ports; Ansible accepts keys of unknown hosts but refuses
changed ones (`StrictHostKeyChecking=accept-new` in `ansible.cfg`):

```sh
ssh-keygen -R <ip> && ssh-keygen -R '[<ip>]:<port>'
```

Check that key login works on port 22:

```sh
ssh <user>@<ip>
```

### 3. Bootstrap the host

**dungeon: plug in the backup SSD now.** The `backup_target` role is a host role, so it runs here (not under the
`stack` tag): it mounts the SSD by UUID (`nofail`), checks `mountpoint -q /media/backup`, creates the `restic` user
(UID/GID 1002, so the files on the SSD keep their owner), writes its `authorized_keys` and the marker
`/media/backup/.backup-ssd`. Without the SSD it stops with `plug in the backup SSD (UUID ...) and run again` and writes
nothing below the empty mount point. Plug it in and run again. From here raspi's nightly backup works again.

```sh
ansible-playbook bootstrap.yaml --limit <target> --skip-tags stack --ask-become-pass
```

Then write the host's secret files from KeePass:

```sh
bin/with-keepass ansible-playbook secrets.yaml --limit <target>
```

The `ssh` role finds SSH on port 22, moves it to the port from the inventory and continues there. It also turns
off password and root logins, so make sure key login works first (step 2). `sudo` on the fresh install asks for
the password set in the Imager (`Missing sudo password` without `--ask-become-pass`); the `base` role's sudoers
entry drops that for later runs.

Reboot, so the Docker group membership takes effect:

```sh
ssh -p <port> <user>@<ip> sudo reboot
```

### 4. Backup access

Nothing to run as long as the host keeps its restic key pair; this step only explains why the backups work again.

raspi and testbench: `secrets.yaml` wrote the host's restic key pair from its KeePass entry
(`Backup/Resticprofile SSH`, attachments `id_ed25519` and `id_ed25519.pub`; `resticprofile_ssh_key_title` names another
entry, see [KeePass](#put-the-restic-key-pairs-into-keepass)). The backup host `dungeon` must accept the public key: it
is in `backup_target_clients` in `host_vars/dungeon.yaml`, applied by dungeon's playbook. The other way round, the
`resticprofile` role writes dungeon's ssh host key (`resticprofile_backup_host_keys` in `group_vars/all/backup.yaml`)
into the container's `known_hosts` as `[dungeon]:<ssh port>`.

The key reaches the host's existing repository: its path is the hostname, the passphrase comes from KeePass.

dungeon: nothing to do, its repository is local on the SSD.

### 5. Certificate and stack (restores the infrastructure state)

The stack needs the nginx certificate (the `reverse_proxy` role stops with a message if it is missing). On raspi and
testbench it also needs `dungeon` to resolve on the Pi (the role looks up its IP at every run); dungeon resolves
through raspi's Pi-hole, so raspi must be up. `--tags stack` first checks the secret files from step 3 and stops if
one is missing. A changed KeePass entry reaches its file only through `secrets.yaml`; a running container sees it only
after a restart (`docker restart resticprofile` for the restic passphrase).

```sh
bin/with-keepass ansible-playbook check-certificates.yaml --limit <target>
ansible-playbook bootstrap.yaml --limit <target> --tags stack --check --diff
ansible-playbook bootstrap.yaml --limit <target> --tags stack
```

The dry run reports `would restore infrastructure: pihole, portainer from snapshot <id>` (dungeon: `portainer`, from
the repository on its SSD). Before `docker compose up`, the real run restores every item from the latest snapshot in a
one-off resticprofile container and writes the marker `/var/lib/restic-restore/infrastructure.done`. On dungeon the
restore asserts the SSD marker first, so a missing SSD stops the run instead of reading as "no snapshot, new host". A
new host without any snapshot stops here with a hint; skip the restore then:

```sh
ansible-playbook bootstrap.yaml --limit <target> --tags stack -e skip_infrastructure_restore=true
```

### 6. Pi-hole

Puts the Pi-hole configuration from `configs/pihole.yaml` on top of the restored state. dungeon has no LAN Pi-hole;
this provisions its `outbound` instance (`https://outbound.dungeon`). The CNAME `outbound.dungeon` lives on raspi's
Pi-hole, so run `setup-pihole.yaml --limit raspi` (the user's job) before dungeon's first run.

```sh
ansible-playbook setup-pihole.yaml --limit <target>
```

A second stack run ends with `changed=0`, since the marker makes the restore a no-op:

```sh
ansible-playbook bootstrap.yaml --limit <target> --tags stack
```

### 7. App stacks (restore their volumes)

Each app repo restores its own volumes before its stack starts, the same way as step 5 (TheRealArthurDent/smart-home#1).
Backups wait for their markers too (`resticprofile_backup_stacks`), so don't skip this. In the app repo's `ansible/`,
dry run first:

| Host | Repo | Host name in its inventory |
| --- | --- | --- |
| raspi | smart-home | `raspi` |
| dungeon | private-cloud (OpenCloud, Paperless; TheRealArthurDent/private-cloud#15) | `dungeon` |
| testbench | smart-home **and** private-cloud (`secrets_opencloud`, `secrets_paperless` in its `host_vars`) | `testbench` |

```sh
ansible-playbook deploy.yaml --limit <target> --check --diff
ansible-playbook deploy.yaml --limit <target>
ansible-playbook deploy.yaml --limit <target>     # changed=0
```

On a new host without a snapshot, add `-e skip_smart_home_restore=true` (smart-home) or
`-e skip_opencloud_restore=true -e skip_paperless_restore=true` (private-cloud). Paperless' first start on an empty
database runs every migration; on a Pi that takes a few minutes, which its healthcheck allows for
(TheRealArthurDent/private-cloud#39).

Then check that resticprofile no longer waits for a marker and has scheduled the backups. On a freshly set
up host, resticprofile stays unhealthy until it has run its first backup, and healthmonitor reports that in Discord.

```sh
ssh -p <port> <user>@<ip> docker logs resticprofile
```

### 8. Idempotence check

A second run of the whole bootstrap, without tags, must report `changed=0`:

```sh
ansible-playbook bootstrap.yaml --limit <target>
```

## dungeon

The Pi 5 in the Argon NEO 5 case: private cloud and the backup target of raspi and testbench. It is production like
raspi: the user runs everything against it, and Claude's guard hook blocks it once the patch from #15 is applied
(treat it as blocked already).

- **Backup SSD**: ext4, UUID `eeeb6563-1a18-4941-a7bd-72ec86622fa7`, mounted at `/media/backup`
  (`defaults,noatime,nofail`), marker `/media/backup/.backup-ssd`. raspi and testbench back up to
  `/media/backup/restic/<host>` over sftp as the `restic` user (a locked account with a shell for sftp, UID/GID 1002,
  `/media/backup/restic` is `0700`). dungeon's own repository is `/media/backup/restic/dungeon`, seen from the
  container as `local:/backup/restic/dungeon` (`/media/backup` is bind-mounted as `/backup` with propagation
  `rslave`, so a later mount reaches a running container).
- **SSD missing** never writes to the system disk: `backup_target` stops the bootstrap before it creates anything,
  resticprofile's `run-before` fails the backup when the marker is missing (healthmonitor reports it), the clean-slate
  restore stops on the missing marker, and raspi's sftp backup fails because the `restic` user can't create a
  repository in the empty, root-owned mount point.
- **Differences from raspi**: DNS through raspi's Pi-hole (`base_dns_servers`, `docker_daemon_dns` are
  `192.168.1.2`), rsnapshot off (the hand-made one on the SSD stays untouched), no `argon_fan` (the Pi 5 fan header
  is controlled by the kernel), `dhparameter_bits: 4096`, no smart-home `.env`, `resticprofile_backup_stacks` is
  `infrastructure`, `opencloud` and `paperless` (private-cloud's apps) instead of smart-home.
- **Reinstalled dungeon**: a new install has a new ssh host key, and raspi's and testbench's resticprofile refuse it
  ("Host key verification failed"). Compare `ssh-keyscan -p <ssh port> -t ed25519 192.168.1.5` with
  `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on dungeon, put the key into `resticprofile_backup_host_keys`
  (`group_vars/all/backup.yaml`) and run the stack of raspi and testbench.
- **Lost SSD**: dungeon's and raspi's local backups are gone with it; restore from the offsite copy
  (see [Offsite copy](#offsite-copy-dungeon)).

### Takeover of dungeon

dungeon runs a Compose project `infrastructure` from the fork `private-cloud-infrastructure` (nginx, portainer,
healthmonitor, same paths under `/etc/docker/infrastructure`, same container names and the networks `siz` and
`outbound`), which Ansible adopts. Do this once, from the control node, with the SSD plugged in and the dungeon
entries in KeePass ([Entries each database needs](#entries-each-database-needs)); `local.yaml` has the `dungeon`
database and `bin/with-keepass --store dungeon` has stored its master password. Raspi's Pi-hole needs the CNAME
`outbound.dungeon` first (`setup-pihole.yaml --limit raspi`).

Order after merging this change, because the new key and DNS entries are prerequisites of the later steps:

1. KeePass: the entries for all three hosts, including the restic key pairs of raspi and testbench (see
   [Put the restic key pairs into KeePass](#put-the-restic-key-pairs-into-keepass)). Every raspi run needs
   `Backup/Resticprofile SSH` first, `--tags stack` included, and testbench needs its two new entries.
2. `setup-pihole.yaml --limit raspi` (the CNAME `outbound.dungeon`).
3. raspi: `bootstrap.yaml --limit raspi --check --diff`. Expect `init-restic.sh` to be removed and the key files
   unchanged. Then the real run.
4. The takeover of dungeon (below).
5. testbench.

```sh
# 1. The CA-signed certificate replaces the self-signed one (opens raspi's database for the root CA)
bin/with-keepass ansible-playbook check-certificates.yaml --limit dungeon
# 2. Dry run, read the diff
ansible-playbook bootstrap.yaml --limit dungeon --check --diff
```

The dry run tells you in a debug line that the marker `/media/backup/.backup-ssd` is created by the real run (and, on a
freshly flashed dungeon, that the SSD is mounted by it). Before step 3, back up portainer's data by hand on dungeon: the
image upgrade migrates its database, and dungeon has no restic snapshot yet.

```sh
sudo cp -a /etc/docker/infrastructure/portainer/data /root/portainer-data.pre-takeover
```

```sh
# 3. The real run
ansible-playbook bootstrap.yaml --limit dungeon
# 4. A second run must end with changed=0
ansible-playbook bootstrap.yaml --limit dungeon
# 5. Outbound Pi-hole
ansible-playbook setup-pihole.yaml --limit dungeon
```

What to expect: the images move to the pinned versions (nginx 1.29 to 1.31, portainer 2.35 to 2.45). The first real run
finds portainer's data in `/etc/docker/infrastructure/portainer/data`, so the clean-slate restore only writes the
marker `infrastructure.done` and restores nothing; backups start after that. The leftovers of the fork
(`~/dev/infrastructure`, `/etc/docker/infrastructure/borgmatic`, `/home/borg`) stay untouched, remove them by hand. On
the SSD, `borg/`, `kopia/` and `rsnapshot/` stay as they are. `restic`'s `authorized_keys` is replaced by exactly the
keys in `backup_target_clients`: any other key there, for example a personal one, is removed.

## Restore

resticprofile backs up `/home`, `/etc` and `/var/lib/docker/volumes` every night at 03:00 to the host's own
repository `sftp:restic@dungeon:/media/backup/restic/<host>` (dungeon: its local repository
`local:/backup/restic/dungeon` on the backup SSD). rsnapshot keeps local copies of the same trees
under `/var/cache/backup/` (7 daily, 4 weekly), which are gone after a crash; dungeon has none.

Most of the host doesn't need a restore: Ansible renders the configs, certificates and `.env` files (secrets come
from KeePass), `setup-pihole.yaml` configures the Pi-hole, and the restic SSH key comes from KeePass. What does
need one is listed in the `<component>_restore_items` of the component roles' defaults (`portainer_restore_items`,
`pihole_restore_items`; the `stack` role merges them into `stack_restore_items`; for this stack: the Portainer data
and the Pi-hole folder). The backup excludes `.env` files, `*secret*`, private keys and
`pihole-FTL.db`, so a restore never brings back stale secrets.

Both scenarios use the helper `/usr/local/bin/restic-restore`, which the `resticprofile` role installs. It runs
restic in the resticprofile container, so repository, passphrase and SSH key are the ones the backups use, and it takes
host paths. `sudo restic-restore --help` lists all commands. A restore always goes into a staging directory
under `/var/restore/` first and only `apply` puts it in place.

### Targeted restore (host running)

Something was changed or deleted by accident and Ansible can't bring it back, e.g. a Portainer setting. On the
Pi:

1. Pick a snapshot. restic snapshots are taken at 03:00; the local rsnapshot copies (`daily.0` = last night,
   `daily.1`, ..., `weekly.0`, ...) need no network.

   ```sh
   sudo restic-restore snapshots                    # restic, from dungeon
   sudo restic-restore snapshots --from rsnapshot   # local copies
   ```

2. Optionally check that the snapshot has what you're missing:

   ```sh
   sudo restic-restore ls /etc/docker/infrastructure/portainer/data --snapshot <id>
   sudo restic-restore find 'portainer.db*' --snapshot <id>     # without --snapshot: the latest
   ```

3. Stage the item. This prints the staging directory and changes nothing else:

   ```sh
   sudo restic-restore stage infrastructure/portainer --snapshot <id>
   sudo restic-restore stage infrastructure/portainer --from rsnapshot --snapshot daily.1
   ```

   Without `--snapshot` it takes the latest snapshot (the newest local copy with `--from rsnapshot`). Without a
   local copy, `--from rsnapshot` falls back to the latest restic snapshot.

4. See what `apply` would change, then apply it. `apply` stops the item's containers, mirrors the staged files
   into place (files listed under `preserve`, e.g. `pihole-FTL.db`, are kept) and starts the containers again:

   ```sh
   sudo restic-restore diff <staging dir>
   sudo restic-restore apply <staging dir>
   ```

5. Check the service (e.g. log in to Portainer), then remove the staging directory:

   ```sh
   sudo restic-restore clean          # staging dirs older than 7 days; --all for all of them
   ```

Anything that isn't an item, e.g. a single file of another stack, can be staged by its host path and copied by
hand; `apply` refuses it, since it doesn't know which containers to stop:

```sh
sudo restic-restore stage /etc/docker/smart-home/some/file --snapshot <id>
# the file lies under its snapshot path in the staging dir (<staging dir>/source/etc/docker/smart-home/...):
# stop the container that uses it, copy the file into place with cp -a, start the container
```

### Clean slate restore

What steps 5 and 7 of [Set up a host](#set-up-a-host-new-install-or-after-a-crash) do on their own: before
`docker compose up`, the `resticprofile` role (`tasks/restore.yaml`, run by `stack`) runs
`restic-restore --runner oneoff clean-slate infrastructure` (the smart-home role the same for
`smart-home`).

What the role decides:

- Marker present: nothing to do. Every later run is a no-op, so a deliberate second restore of the whole stack
  goes through the targeted restore, not by deleting the marker.
- No marker, but an item folder already holds files (a host that existed before raspberry#287, like raspi): it only
  writes the marker, with the folder named in it.
- No marker, item folders empty or missing: it restores. A run that dies halfway left
  `infrastructure.done.restoring` and restores again on the next run.

Options and failures:

- `-e infrastructure_restore_snapshot=<id>`: restore another snapshot than the latest, e.g. when the latest
  one was taken after the data was already broken. Find the ID on the Pi with:

  ```sh
  sudo restic-restore --runner oneoff snapshots
  ```

  ```sh
  ansible-playbook bootstrap.yaml --limit <target> --tags stack -e infrastructure_restore_snapshot=<id>
  ```

- `-e skip_infrastructure_restore=true`: a new host with nothing to restore; only writes the marker (step 5).
- The run stops with a hint if `dungeon` refuses the key (add the public key to `backup_target_clients`,
  run dungeon's playbook, then this one again), if ssh doesn't trust dungeon's host key (`resticprofile_backup_host_keys`,
  see [dungeon](#dungeon)) or the repository has no snapshot (a new host: run again with `skip_infrastructure_restore`).

Backups stay off until the restore is done: resticprofile schedules them only once every stack in
`resticprofile_backup_stacks` (this stack and smart-home) has its marker, so a fresh host never backs up its empty or
half-restored state as the latest snapshot. `docker logs resticprofile` says which marker it waits for.

### Other stacks

resticprofile backs up the whole host, so the helper is shared. Every stack lists its items in
`/etc/restic-restore/stacks/<stack>.json` (`{"items": {name: {paths, containers, preserve}}}`), runs
`restic-restore --runner oneoff clean-slate <stack>` before it starts, and is added to
`resticprofile_backup_stacks` once its deployment does. Its items then work with `stage <stack>/<item>` and `apply`
like this stack's. The smart-home stack does since TheRealArthurDent/smart-home#1, so
`inventory/group_vars/all/backup.yaml` adds
it to `resticprofile_backup_stacks`: backups also wait for `/var/lib/restic-restore/smart-home.done`.
On dungeon, private-cloud's OpenCloud and Paperless do the same (private-cloud#15): its host vars list `opencloud`
and `paperless`, so its backups also wait for `opencloud.done` and `paperless.done`.

### Monthly drill (every host)

On the 1st of each month at 12:00, root's crontab runs `restic-restore drill`, which only reads: `restic check`
reads one twelfth of the repository's data (a different part each month, all of it over a year), then every item
of every stack is staged from the latest snapshot and removed again. Nothing is put in place, so it also runs on
raspi. The result goes to `/var/lib/resticprofile/metrics/restore_drill.prom`; the resticprofile healthcheck
turns unhealthy when the last drill failed or its last success is older than 35 days, and healthmonitor alerts.

```sh
journalctl -t restic-restore-drill                         # what the last drill did
sudo restic-restore drill                                  # run it now, e.g. after fixing a failure
sudo restic-restore drill --read-data-subset 1/1           # read all of the data (slow)
```

The schedule and the number of parts are in `resticprofile_restore_drill` (resticprofile role defaults). On a host
that is often switched off on the 1st, set `resticprofile_restore_drill_enabled: false` (testbench has it in
`inventory/host_vars/testbench.yaml`): a missed drill would turn the healthcheck red. `sudo restic-restore drill`
still works there by hand, without recording a result.

### Offsite copy (dungeon)

dungeon copies the repositories of the hosts in `resticprofile_offsite_sources` (`raspi` and `dungeon`, not
testbench) from its backup SSD to an sftp target outside the house (#60): daily (dungeon at 04:00, raspi at 05:00,
`resticprofile_offsite_schedules`) the profile `offsite-copy-<host>` runs `restic copy` into `restic/<host>` on the
target, then `forget --prune` with the local retention (`resticprofile_retention`), then writes
`/var/lib/resticprofile/metrics/offsite_<host>_last_success.prom`. Each copy has its own lock and waits only for its
own previous run; at different times, the copies rarely share the uplink. A copy that loses its connection leaves
its lock on the offsite repository: the next copy removes stale locks there first (`restic unlock`), and the
retention and check of the offsite repository do so too (`force-inactive-lock`). On the 2nd of each month the profile
`offsite-<host>` checks a random 9 % of the offsite data. The resticprofile healthcheck turns unhealthy when a copy is
older than 36 h (also before the first one) or the last successful check is older than 35 days, and healthmonitor
alerts. The offsite repositories have their own passphrase and the chunker parameters of their source, so the daily
upload holds only what's new.

After each copy, `offsite-metrics.sh` writes the duration, size and snapshot count of the offsite repository to
`offsite_<host>.prom`, and the target's disk usage (provider snapshots included, from `df` in its shell) to
`offsite_disk.prom`. The monitoring agent reads every `.prom` file in `/var/lib/resticprofile/metrics` under the
names resticprofile wrote; the Grafana dashboard **Backups** (folder Infrastructure) shows them with the local
backups of each host that runs the agent.

Set up once (in this order):

1. On the target: a login that only reaches its own directory, ssh key only. Put its user name, host (the URL field;
   a scheme and a trailing `/` are cut off) and the key pair (attachments `id_ed25519`, `id_ed25519.pub`) into
   `Backup/Offsite` of the `dungeon` database, and a new passphrase into `Backup/Resticprofile Offsite`.
2. Its ssh host keys into `resticprofile_offsite_host_keys` in `inventory/host_vars/dungeon.yaml`: compare
   `ssh-keyscan -p 23 <host>` with the fingerprints the provider publishes.
3. dungeon reads raspi's repository with its own passphrase, as a key of its own there (not raspi's passphrase):

   ```sh
   # On raspi; restic reads raspi's passphrase from the file and asks for the new one twice: dungeon's
   # (Backup/Resticprofile in the dungeon database)
   docker exec -it resticprofile restic -r sftp:restic@dungeon:/media/backup/restic/raspi \
     --password-file /run/secrets/restic_passphrase key add
   ```

4. The stack of dungeon (`--check --diff`, the real run, a second run with `changed=0`). The first copies run at 04:00
   and 05:00; to start them now: `docker exec resticprofile resticprofile --name offsite-copy-raspi copy` (and
   `-dungeon`).

```sh
docker exec resticprofile resticprofile --name offsite-raspi snapshots     # what's offsite
docker exec resticprofile resticprofile --name offsite-raspi check         # check it now (9 % of the data)
cat /var/lib/resticprofile/metrics/offsite_*.prom                          # last successes
```

To take dungeon's access to raspi's repository away: `restic key list`, then `restic key remove <id>` on raspi.

**Restore from the offsite copy** (backup SSD lost): copy the offsite repository back onto a new SSD, then restore as
usual. On dungeon, with the new SSD mounted and its marker created:

```sh
docker exec resticprofile restic -r local:/backup/restic/raspi --password-file /run/secrets/restic_offsite_passphrase \
  init --copy-chunker-params --from-repo sftp:offsite:restic/raspi \
  --from-password-file /run/secrets/restic_offsite_passphrase
docker exec resticprofile restic -r local:/backup/restic/raspi --password-file /run/secrets/restic_offsite_passphrase \
  copy --from-repo sftp:offsite:restic/raspi --from-password-file /run/secrets/restic_offsite_passphrase
```

The copied repository then has the offsite passphrase: add the host's own passphrase as a key (`restic key add`) before
its backups and restores use it. Without dungeon at all, any machine with restic, the key pair and the passphrase from
KeePass reads the offsite repository directly (`restic -r sftp:<user>@<host>:restic/<host> -o sftp.args='-p 23'`).

### Restore drill (testbench only)

Run the drill on testbench against testbench's own repository, never on raspi, e.g. after changes to the helper or
the restore tasks, and now and then to know the backup restores. It needs at least one testbench snapshot
(`sudo restic-restore snapshots`).

Targeted, on the Pi:

```sh
sudo restic-restore stage infrastructure/portainer
sudo restic-restore diff <staging dir>
sudo restic-restore apply <staging dir>    # Portainer is down for a moment, then log in
sudo restic-restore clean --all
```

Clean slate without reflashing: stop the item containers, put the item folders and the marker aside, and let the
`stack` role restore them.

```sh
# On the Pi. The containers must stay stopped: a started Pi-hole fills its empty folder and the role then
# takes it for existing data.
sudo docker stop portainer pihole
sudo mkdir /var/tmp/drill
sudo mv /etc/docker/infrastructure/portainer/data /var/tmp/drill/portainer-data
sudo mv /etc/docker/infrastructure/pihole/pihole /var/tmp/drill/pihole
sudo mv /var/lib/restic-restore/infrastructure.done /var/tmp/drill/

# On the control node, in ansible/
ansible-playbook bootstrap.yaml --limit testbench --tags stack --check --diff   # "would restore ..."
ansible-playbook bootstrap.yaml --limit testbench --tags stack                  # "restored ..."
ansible-playbook bootstrap.yaml --limit testbench --tags stack                  # changed=0

# On the Pi: log in to Portainer and the Pi-hole, check the marker, compare with what was there before (files
# changed since the last backup and pihole-FTL.db differ), then clean up
sudo cat /var/lib/restic-restore/infrastructure.done
sudo diff -rq /var/tmp/drill/portainer-data /etc/docker/infrastructure/portainer/data
sudo rm -rf /var/tmp/drill
```

The full drill reflashes testbench and follows [Set up a host](#set-up-a-host-new-install-or-after-a-crash); only it
covers the restic key pair from KeePass and the one-off container on a host without a running stack.

## Tests

See the [main README](../README.md#testing) for unit tests, Molecule and lint.

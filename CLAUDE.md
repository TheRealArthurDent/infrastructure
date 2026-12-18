# infrastructure – smart home infrastructure (Raspberry Pi)

Docker-based smart home stack (nginx reverse proxy, Pi-hole ×2, unbound, portainer, resticprofile backups,
container health monitoring) for the Raspberry Pis `raspi`, `dungeon` and `testbench`, running Debian/Raspberry Pi OS
trixie (arm64), plus the host setup of `deepthought` (Debian trixie, amd64).

## State of the repo

Everything is deployed with Ansible (`ansible/`); the former bash scripts (`deploy.sh` → `setup/setup.sh` →
`run.sh`) are gone (raspberry#238).

- **Ansible** (`ansible/`) handles host setup: ssh port, base packages, sysctl, sudoers, rsnapshot, Docker, secrets
  (`.env` files and the restic key pair from KeePass, written by `secrets.yaml` only), certificates, the backup SSD
  of `dungeon` (`backup_target`), and Pi-hole DNS records, lists, groups, clients and domains through its REST API.
- The **`stack` role** assembles the Docker stack from the component roles (networks, merged compose file, restore,
  `docker compose up`); the component roles carry the templates. It runs in
  `bootstrap.yaml` under the tag `stack` (raspberry#238).

The repo was created on 2026-11-08 from the private `TheRealArthurDent/raspberry` with a cleaned history
(no private e-mail addresses, no `.env` files). Issues and PRs from before that live there; references in old
commits and in the code point there (`raspberry#238`). Check the open issues before changing an affected area, and
reference them in commits.
Never push from a clone of raspberry: it would bring back the old history. `dungeon` (Pi 5, private cloud and backup
target) is in the inventory since #15; the fork `private-cloud-infrastructure` it was deployed from is obsolete.
Apps for dungeon (OpenCloud, ...) go into their own repo, like smart-home for raspi.

## Layout

- `ansible/` – Ansible: playbooks (`bootstrap.yaml`, `secrets.yaml`, `check-certificates.yaml`, `setup-pihole.yaml`,
  `setup-grafana.yaml`, `update.yaml`, `onboard-shelly.yaml`, `setup-shelly.yaml`), `roles/`, `tasks/` (Pi-hole and
  Grafana API helpers), `configs/pihole.yaml`, `configs/grafana.yaml` and `configs/grafana/dashboards/`,
  `inventory/` (`hosts.yaml`, `group_vars/all/`, `group_vars/shellies.yaml`, `host_vars/`), `lookup_plugins/keepass.py`
- Shelly devices (#89) are inventory hosts of the group `shellies`, configured only through their RPC API from the
  control node by the role `shelly` (module `shelly_rpc` in its `library/`); never ssh hosts. Code that iterates
  `groups['all']` for Pis must leave them out (`landing_page_other_hosts` does).
- `ansible/roles/` – besides host roles (`ssh`, `base`, `docker`, `secrets`, `secrets_check`, `argon_fan`,
  `certificate_check`, `nvidia_gpu`), the stack components `reverse_proxy`, `portainer`, `unbound`, `pihole`,
  `outbound`, `resticprofile`, `docker_socket_proxy` (the read-only Docker API for healthmonitor and Telegraf; only it
  and portainer mount the socket), `healthmonitor`, `landing_page` (Homepage at `https://<host>/`, #4), `monitoring`
  (VictoriaMetrics and Grafana, #39) and `monitoring_agent` (Telegraf), each with its compose fragment
  (`templates/docker-compose.yaml.j2`); `stack` merges them, restores and runs `docker compose up`.
  `stack_components` (default: all but `monitoring`) switches them per host in `host_vars`: raspi and testbench run
  the default, dungeon all but `pihole`, plus `monitoring`, deepthought `docker_socket_proxy`, `reverse_proxy` (the
  vhost `ollama` in front of local-ai's Ollama, homelab-security#15), `landing_page` and `monitoring_agent`. The
  host role `backup_target` (dungeon only) mounts the backup SSD and creates the `restic` user. The host role
  `claude_agent` (testbench and deepthought) installs Claude Code with Remote Control as the user `claude` (pinned
  version, Renovate) and two user-scope MCP servers: ha-mcp (hosts with a Home Assistant) and local-ai's `local-llm`
  (pinned commit, Renovate), through which sessions hand work to Ollama on deepthought (loopback there; elsewhere
  the reverse proxy with `OLLAMA_API_TOKEN` from `secrets_claude_agent_ollama`, and Wake-on-LAN). The host role
  `nvidia_gpu` (deepthought) installs NVIDIA's driver and Container Toolkit; Molecule only checks its repository.
- `ansible/molecule/default/` – container-based role tests
- `ansible/tests/unit/` – pytest tests (KeePass lookup, `--limit` guard, templates, Claude hook, rulesets,
  repo settings, repo hygiene)
- `.claude/` – Claude Code settings, the guard hook (`hooks/guard.py`) and skills
- `.github/rulesets/` (rulesets for `main`) + `.github/repo-settings.json` (auto merge, branch cleanup, secret
  scanning) – GitHub settings, applied by the user with `scripts/github-settings.sh apply`

## Hosts

| Host | Purpose |
| --- | --- |
| `raspi` (192.168.1.2) | **Production** smart home. Only the user runs anything against it; hand them the commands. |
| `dungeon` (192.168.1.5, ssh port 1359, user `dragon`) | **Production** private cloud and backup target (the SSD at `/media/backup` holds the restic repositories of raspi, dungeon and testbench). Only the user runs anything against it; hand them the commands. |
| `testbench` (192.168.1.7) | Test Pi for real integration runs, done by the user from the home network: propose the commands (`--check --diff`, real run, second run with `changed=0`). |
| `deepthought` (192.168.1.8, ssh port 4243, user `marvin`) | The PC for local LLMs (Debian on amd64, RTX 3060). Only host setup and Claude come from here (no Pi-hole, NetworkManager or Home Assistant); its LLM stack lives in a repository of its own. Claude rolls out to it itself. |

Always pass `--limit <host>` (the Shelly playbooks need none and then run against every device). Before a real run, do
`--check --diff` first.

A `PreToolUse` hook (`.claude/hooks/guard.py`, tests in `ansible/tests/unit/test_guard_hook.py`) blocks the risky
actions for Claude: anything against raspi or dungeon, playbooks without `--limit` or with `all`, pushes to `main`,
force pushes, PR merges, storing or forgetting the KeePass master password, printing `KEEPASS_PASSWORD`,
`git add -f`, and edits to the hook and settings themselves. Don't work around a block; give the user the command or
the proposed change instead.

## Secrets

Secrets come from KeePass databases through the custom `keepass` lookup plugin (pykeepass). There is one database per
host, named by the host variable `keepass_database` (`raspberry` by default, `dungeon` on dungeon); the root CA has a
database of its own, `keepass_ca_database` (`ca`, #10), opened only by `check-certificates.yaml`; `setup-pihole.yaml`
and `setup-grafana.yaml` read the public certificate from the local copy `local_root_ca_cert`.
Only `secrets.yaml` (the `secrets` role: `.env` files, Compose secrets, restic key pairs, the Pi-hole and Grafana API
passwords, `secrets/host_values.json`) and `check-certificates.yaml` open KeePass for a Pi; `onboard-shelly.yaml` and
`setup-shelly.yaml` (#89) read the Shelly login and the WLAN from `raspberry` for the devices they configure.
`bootstrap.yaml`, `update.yaml`,
`setup-pihole.yaml` and `setup-grafana.yaml` must run without it, so they also run on a host without the databases:
`bootstrap.yaml`'s `secrets_check` role checks every file in the `secrets` role's `vars/main.yaml` (owner, mode,
not empty) and reads the host values back, and the two setup playbooks read their passwords from the host. A file
the `secrets` role writes goes into that list, or `test_secrets_check.py` fails; a new KeePass lookup goes into
`secrets.yaml`, or `test_keepass_config.py` fails. The database paths are in `local_keepass_databases` in the
user's git-ignored `ansible/inventory/group_vars/all/local.yaml`; the master passwords come from `KEEPASS_PASSWORD`
(`raspberry`) and `KEEPASS_PASSWORD_<NAME>` (e.g. `KEEPASS_PASSWORD_DUNGEON`), which `ansible/bin/with-keepass`
sets from Windows Credential Manager, or a prompt. The entries each database needs are in `ansible/README.md`. There
is no ansible-vault (raspberry#241 was dropped). Never run `with-keepass --store`/`--forget` or read a stored password
yourself. Never commit secrets, and never print them: every task that handles secret values needs `no_log: true`.

## Commands

Tooling lives in a venv at the repo root:

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/pre-commit install
.venv/bin/pytest ansible/tests/unit                    # unit tests, no Docker
(cd ansible && ../.venv/bin/molecule test)             # role tests in a trixie container, needs Docker, ~3–5 min
(cd ansible && ../.venv/bin/molecule converge)         # faster loop while developing; then verify / destroy
.venv/bin/ansible-lint --strict ansible/               # lint, must pass with 0 findings (CI blocks)
```

Reports land in `test-results/` (JUnit XML). CI (`.github/workflows/ci.yaml`) runs ansible-lint, pytest and Molecule
on every PR, weekly on `main` and on demand. Its `changes` job skips the jobs a PR doesn't touch (docs-only PRs run
none of them); a skipped job counts as passed for required checks, a workflow skipped by `on.paths` would block the
merge, so never filter by `on.paths` (`test_rulesets.py` checks this). `pytest -n auto` runs the tests in parallel.
`zizmor.yaml` lints the workflows with zizmor, in the version of its pre-commit hook.

When writing or changing Ansible roles, follow the shared `ansible-role` skill (installed from homelab-engineering).

## Conventions

- Commit messages: conventional style (`feat:`, `fix:`, `test:`, `chore:`), referencing issues (`Refs #5`).
- Never commit or push to `main`. Branch off `main` and open a PR into `main`; the user merges.
- Container images in `ansible/roles/<component>/templates/docker-compose.yaml.j2` are pinned and updated by Renovate
  (`renovate.json` points its docker-compose manager at the template); keep them pinned.
- Work test-driven, unless something speaks against it (then say why). Write the test first and watch it fail
  for the right reason before changing the code: pytest for Python, `verify.yaml` checks for Ansible roles,
  run against the old role. Since a Molecule run takes minutes, one red/green cycle may cover a group of
  related checks. Documentation (READMEs, CLAUDE.md, skills) gets no tests.
- YAML files use the `.yaml` extension, not `.yml`. Exceptions only where a tool requires a fixed name
  (e.g. Molecule's `molecule.yml`).
- Everything in the repo is written in English (code, comments, docs, commit messages), even when the user
  chats in German.

## Working with the user

- Before changing code, give a short plan summary (what, which files, how tested).
- Answer in the language of the user's message (German or English); the repo itself stays English.

- Whenever a task would benefit from a skill you don't have, say so: which skill, what it would be for, and
  whether a ready-made one exists or it would have to be written.

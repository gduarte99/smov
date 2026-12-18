# smov — Fast, fuzzy SSH & web launcher for YAML inventories

A fast, interactive SSH manager, web launcher, and bulk command runner tailored for network switches, management hosts, and web dashboards.

`smov` reads an inventory YAML file, provides an interactive real-time fuzzy search across hostnames, aliases, groups, and IP addresses, and establishes SSH connections via direct process replacement (`exec ssh`)—or runs commands across one or more hosts with pre-flight health checks, execution timers, per-device reports, and activity logging.

---

## Setup / Installation

### Requirements

- **Python 3.8+** (uses standard library `curses`, `socket`, `subprocess`, etc.)
- **PyYAML** *(optional)* — `pip install pyyaml` (if not installed, `smov` falls back to its built-in lightweight YAML parser)
- **`sshpass`** *(optional)* — only needed if any hosts in your inventory use password-based authentication (`password:`)

### Install

1. Clone or copy the repository to `~/smov`:
   ```bash
   git clone <your-repo-url> ~/smov
   cd ~/smov
   ```

2. Make the launcher and script executable:
   ```bash
   chmod +x ~/smov/bin/smov ~/smov/smov.py
   ```

3. Symlink `smov` into `~/.local/bin/smov` (make sure `~/.local/bin` is in your `$PATH`):
   ```bash
   mkdir -p ~/.local/bin
   ln -sf ~/smov/bin/smov ~/.local/bin/smov
   ```

4. Create your local inventory from the example template:
   ```bash
   cp ~/smov/inventory.example.yml ~/smov/inventory.yml
   ```
   Edit `~/smov/inventory.yml` with your hosts, groups, and defaults (or run `smov -e`).

---

## Quick Start

Once installed and symlinked to `~/.local/bin/smov`, you can invoke `smov` from **any directory**:

```bash
# Open interactive fuzzy search picker
smov

# Connect directly by alias, hostname, or IP (if exact/single match)
smov spine1
smov switch-01
smov 192.0.2.10
smov vip-1

# Run a bulk command directly across matching hosts or a virtual group
smov red -c "show ver"
smov all-switches -c "show uptime" --out uptime_check
smov blue --cmd "show ptp" --out cmd   # Terminal-only (no output/log files)

# Open a web host or dashboard in browser
smov grafana
smov dash

# Force-open any switch / host IP in browser
smov -w web-app-01

# Open your inventory file in $EDITOR
smov -e

# View a formatted table of all virtual groups, switches, mgmt, & web targets
smov -l

# Preview the exact command without executing
smov --dry-run vip-1
smov --dry-run red -c "show ver"
```

---

## Interactive Picker Controls (`smov`)

When you run `smov` without arguments (or with a query that matches multiple hosts), the curses picker opens:

| Key | Action |
| :--- | :--- |
| `Typing` | Filters in real-time across group, hostname, alias, IP, and URL |
| `Space` | Toggle multi-select checkbox `[X]` on current host or virtual group |
| `Enter` | Initiate SSH/browser on highlighted host, or prompt & run command if `[Space]` was used or a virtual group is selected |
| `Ctrl+O` | Open selected host IP / URL in default web browser |
| `↑` / `Ctrl+P` | Move selection up |
| `↓` / `Ctrl+N` | Move selection down |
| `PageUp` / `PageDown` | Jump page up / down |
| `Backspace` | Delete last character in search query |
| `Ctrl+U` | Clear entire search query |
| `Esc` / `Ctrl+C` | Quit picker immediately |

### Search Priority & Virtual Groups

You can define custom `virtual_groups` in `inventory.yml` to group hosts by `groups`, hostname `prefixes`, or explicit `hosts`:

```yaml
virtual_groups:
  all-switches:
    alias: All Switches
    groups:
      - red
      - blue
  vips:
    alias: All VIPs
    groups:
      - mgmt
    prefixes:
      - MV-
```

- **Numeric queries**: Bare numbers (e.g., `1`) do not match virtual groups, so searching by IP or host number behaves normally. Typing a virtual group name or alias brings it up, and selecting it expands all member hosts into the command runner.
- **Group priority**: Virtual groups always rank first and web groups (`http`/`https`) rank last. To prioritize specific SSH groups (for example, when a host like `web-app-01` appears in both `mgmt` and `http`), set `group_priority:` under `defaults:` in `inventory.yml`. Use `Ctrl+O` or `smov -w <query>` to open any host in the browser.

---

## Command Execution, Health Checks & Output Files

When running a command via `Space`+`Enter`, a virtual group, or `-c`/`--cmd`:

1. **Pre-flight Health Check**: Performs a TCP reachability check (3s timeout) on each host's SSH port before connecting (skipped if `ProxyCommand` or `ProxyJump` is configured). Unreachable hosts are marked `[HEALTH FAIL]` and skipped.
2. **Live Execution Timer**: Displays a live `Running... Xs` elapsed timer on TTY terminals (60s command timeout) and prints per-host and total run duration.
3. **Output Reports (`~/smov/outputs/`)**:
   - **Per-device files (default)**: Appends `_<device_name>` before `.txt` (e.g., entering `ptp_TS` on `switch-01` writes `~/smov/outputs/ptp_TS_switch-01.txt`; leaving blank uses `bulk_output_<YYYYMMDD_HHMMSS>_<device_name>.txt`).
   - **Single file option**: When running on **2 or more** devices interactively, `smov` asks `Save to single file? [y/N]:`. Answering `y` appends all hosts' output to a single `<filename>.txt` without appending `_<device_name>`.
   - **Terminal-only (`cmd`)**: Entering `cmd` as the output filename (or `--out cmd`) prints output only to the terminal and skips creating output files or log entries.

---

## Activity Logging (`~/smov/logs/smov.log`)

`smov` logs SSH and command activity to `~/smov/logs/smov.log`:
- `SSH_INITIATED` / `SSH_FAILED` (host, IP, user, port)
- `CMD_EXECUTED` (target count/names, command, output filename)
- `CMD_SUCCESS` (host, IP, command, `exit_code=0`, elapsed `time`, report `file`)
- `CMD_FAILED` (host, IP, command, failure `reason`, elapsed `time`, report `file`)
- `CMD_COMPLETE` (`ok`, `failed`, `skipped`, total `time`, saved `files`)

*(Activity logging is skipped when output filename is `cmd`.)*

---

## Inventory File (`~/smov/inventory.yml`)

The inventory file is located at `~/smov/inventory.yml`. You can edit it anytime with:

```bash
smov -e
# or: vim ~/smov/inventory.yml
```

### Format & Features

```yaml
defaults:
  # Global default SSH username
  user: admin

  # Global default SSH identity file (optional; comment out to use ssh-agent / ~/.ssh keys)
  # key: ~/.ssh/id_ed25519

  # Default port
  port: 22

  # Default SSH options passed as -o <option>
  ssh_options:
    - "StrictHostKeyChecking=accept-new"
    - "ConnectTimeout=5"

groups:
  red:
    # Optional group-level override:
    # user: netadmin
    hosts:
      switch-01:
        ip: 192.0.2.10
        alias: spine1
      switch-lab:
        ip: 192.0.2.50
        alias: lab-switch
        user: netadmin          # Host-level user override
        port: 2222              # Host-level port override
        password: changeme      # Optional password for sshpass auto-login
        key: ~/.ssh/custom_key  # Host-level identity key
        ssh_options:
          - "KexAlgorithms=+diffie-hellman-group1-sha1"

  http:
    hosts:
      grafana:
        ip: 203.0.113.40
        alias: dash
        url: http://203.0.113.40:3000/login
```

### Hierarchy for Parameters
Connection parameters resolve with the following precedence:
1. **Host-level**: specified directly under the host entry
2. **Group-level**: specified under the group
3. **Defaults**: specified under top-level `defaults`
4. **Environment**: system `$USER` and system SSH defaults

---

## Environment Overrides

- `SMOV_INVENTORY`: Override the inventory file path for a specific command or subshell:
  ```bash
  SMOV_INVENTORY=~/another_inventory.yml smov
  ```
- `SMOV_LOG_FILE`: Override the activity log file path (defaults to `~/smov/logs/smov.log`).
- `VISUAL` / `EDITOR`: Editor used when running `smov -e` (defaults to `vim`).

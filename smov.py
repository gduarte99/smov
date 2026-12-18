#!/usr/bin/env python3
"""
smov — Fast, fuzzy SSH & web launcher for YAML inventories
Interactive fuzzy search and SSH connection launcher for network switches and hosts.
"""

import sys
import os
import glob
import logging
import re
import shlex
import subprocess
import locale
import shutil
import socket
import threading
import time
from datetime import datetime
from typing import List, Dict, Optional, Tuple, Any

try:
    locale.setlocale(locale.LC_ALL, "")
except Exception:
    pass

# ------------------------------------------------------------------------------
# YAML Loader with Multi-Source Fallbacks (100% Offline Compatible)
# ------------------------------------------------------------------------------

def _load_yaml(filepath: str) -> Dict[str, Any]:
    """
    Attempts to load YAML using PyYAML, falling back to the lightweight
    built-in parser for standard key-value/nested YAML.
    """
    try:
        import yaml
        with open(filepath, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except ImportError:
        pass

    # Built-in fallback YAML parser
    return _simple_yaml_parse(filepath)


def _simple_yaml_parse(filepath: str) -> Dict[str, Any]:
    """A minimal recursive-descent YAML parser for inventory structures."""
    with open(filepath, "r", encoding="utf-8") as f:
        lines = f.readlines()

    root: Dict[str, Any] = {}
    # Each stack entry: (indent, container, parent_dict, parent_key)
    stack: List[Tuple[int, Any, Optional[Dict[str, Any]], Optional[str]]] = [(-1, root, None, None)]

    for raw_line in lines:
        line = raw_line.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue

        indent = len(line) - len(line.lstrip(" "))
        content = line.strip()

        # Pop stack to parent level
        while stack and stack[-1][0] >= indent:
            stack.pop()

        if not stack:
            stack.append((-1, root, None, None))
        _, parent, grand_parent, parent_key = stack[-1]

        # Check list item
        if content.startswith("- "):
            val = content[2:].strip().strip("\"'")
            if isinstance(parent, dict) and not parent and grand_parent is not None and parent_key is not None:
                new_list: List[Any] = []
                grand_parent[parent_key] = new_list
                stack[-1] = (stack[-1][0], new_list, grand_parent, parent_key)
                parent = new_list
            if isinstance(parent, list):
                parent.append(val)
            continue

        # Check key: value
        if ":" in content:
            key, _, val = content.partition(":")
            key = key.strip().strip("\"'")
            val = val.strip()

            if val == "":
                # Could be a new dict or list
                new_container: Any = {}
                if isinstance(parent, dict):
                    parent[key] = new_container
                    stack.append((indent, new_container, parent, key))
                else:
                    stack.append((indent, new_container, None, None))
            else:
                if not (val.startswith('"') or val.startswith("'")):
                    val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
                val = val.strip("\"'")
                # convert int if applicable
                if val.isdigit():
                    val_conv: Any = int(val)
                elif val.lower() == "true":
                    val_conv = True
                elif val.lower() == "false":
                    val_conv = False
                else:
                    val_conv = val

                if isinstance(parent, dict):
                    parent[key] = val_conv
        elif isinstance(parent, list):
            parent.append(content.strip("\"'"))

    return root


# ------------------------------------------------------------------------------
# Data Model
# ------------------------------------------------------------------------------

class HostRecord:
    def __init__(
        self,
        name: str,
        ip: str,
        group: str = "default",
        alias: Optional[str] = None,
        user: Optional[str] = None,
        port: int = 22,
        key: Optional[str] = None,
        ssh_options: Optional[List[str]] = None,
        password: Optional[str] = None,
        protocol: str = "ssh",
        url: Optional[str] = None,
        member_hosts: Optional[List["HostRecord"]] = None,
    ):
        self.name = name
        self.ip = ip
        self.group = group
        self.alias = alias
        self.user = user
        self.port = port
        self.key = key
        self.ssh_options = ssh_options or []
        self.password = password
        self.protocol = (protocol or "ssh").lower()
        self.url = url
        self.member_hosts = member_hosts

    @property
    def is_group(self) -> bool:
        return self.member_hosts is not None

    def get_url(self) -> str:
        if self.url:
            return self.url
        scheme = "https" if self.protocol == "https" else "http"
        if self.port and self.port not in (22, 80, 443):
            return f"{scheme}://{self.ip}:{self.port}"
        return f"{scheme}://{self.ip}"

    @property
    def display_alias(self) -> str:
        return f"({self.alias})" if self.alias else ""

    @property
    def search_text(self) -> str:
        parts = [self.group, self.name, self.alias or "", self.ip, self.url or ""]
        return " ".join(parts).lower()

    def __repr__(self) -> str:
        return f"<HostRecord {self.name} [{self.group}] ip={self.ip} proto={self.protocol}>"


# ------------------------------------------------------------------------------
# Inventory Loader
# ------------------------------------------------------------------------------

def get_inventory_path(explicit_path: Optional[str] = None) -> str:
    """Finds the inventory file path with proper fallbacks."""
    if explicit_path:
        return os.path.abspath(explicit_path)

    env_path = os.environ.get("SMOV_INVENTORY")
    if env_path and os.path.exists(env_path):
        return os.path.abspath(env_path)

    # Next to smov.py or in ~/smov/
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(script_dir, "inventory.yml"),
        os.path.join(script_dir, "..", "inventory.yml"),
        os.path.expanduser("~/smov/inventory.yml"),
    ]
    for c in candidates:
        norm = os.path.normpath(c)
        if os.path.exists(norm):
            return norm

    # Default location to create if not present
    return os.path.expanduser("~/smov/inventory.yml")


def parse_inventory(filepath: str) -> Tuple[List[HostRecord], Dict[str, Any]]:
    """
    Parses the inventory file into a list of HostRecords.
    Supports both `smov` native format and Ansible `hosts.yml` format.
    """
    if not os.path.exists(filepath):
        return [], {}

    data = _load_yaml(filepath)
    hosts: List[HostRecord] = []
    defaults = data.get("defaults", {})

    def_user = defaults.get("user") or os.environ.get("USER") or "admin"
    def_port = int(defaults.get("port", 22))
    def_key = defaults.get("key")
    def_opts = list(defaults.get("ssh_options") or [])

    # Format 1: smov native format:
    # groups:
    #   <group_name>:
    #     user: ...
    #     hosts:
    #       <hostname>:
    #         ip: ...
    #         alias: ...
    if "groups" in data and isinstance(data["groups"], dict):
        for group_name, group_data in data["groups"].items():
            if not isinstance(group_data, dict):
                continue
            grp_user = group_data.get("user", def_user)
            grp_port = int(group_data.get("port", def_port))
            grp_key = group_data.get("key", def_key)
            grp_opts = list(def_opts) + list(group_data.get("ssh_options") or [])
            grp_pw = group_data.get("password") or group_data.get("pw")
            grp_proto = group_data.get("protocol") or group_data.get("proto")
            if not grp_proto:
                if group_name.lower() in ("http", "https", "web", "browser"):
                    grp_proto = "https" if group_name.lower() == "https" else "http"
                else:
                    grp_proto = "ssh"

            hosts_map = group_data.get("hosts", {})
            if isinstance(hosts_map, dict):
                for h_name, h_val in hosts_map.items():
                    if isinstance(h_val, dict):
                        ip = h_val.get("ip") or h_val.get("ansible_host") or ""
                        alias = h_val.get("alias")
                        user = h_val.get("user", grp_user)
                        port = int(h_val.get("port", grp_port))
                        key = h_val.get("key", grp_key)
                        opts = list(grp_opts) + list(h_val.get("ssh_options") or [])
                        pw = h_val.get("password") or h_val.get("pw") or grp_pw
                        proto = h_val.get("protocol") or h_val.get("proto") or grp_proto
                        url = h_val.get("url")
                    else:
                        ip = str(h_val)
                        alias = None
                        user = grp_user
                        port = grp_port
                        key = grp_key
                        opts = list(grp_opts)
                        pw = grp_pw
                        proto = grp_proto
                        url = None

                    if ip or url:
                        hosts.append(
                            HostRecord(
                                name=h_name,
                                ip=str(ip),
                                group=group_name,
                                alias=alias,
                                user=user,
                                port=port,
                                key=key,
                                ssh_options=opts,
                                password=pw,
                                protocol=proto,
                                url=url,
                            )
                        )

    # Format 2: Ansible inventory format:
    # all:
    #   children:
    #     switches:
    #       children:
    #         <group_name>:
    #           hosts: ...
    elif "all" in data and isinstance(data["all"], dict):
        def _walk_ansible(node: Dict[str, Any], current_group: str = "all"):
            children = node.get("children", {})
            for child_name, child_data in children.items():
                if isinstance(child_data, dict):
                    # Check hosts directly in child
                    hosts_node = child_data.get("hosts", {})
                    for h_name, h_info in hosts_node.items():
                        ip = ""
                        alias = None
                        if isinstance(h_info, dict):
                            ip = h_info.get("ansible_host") or h_info.get("ip") or ""
                            alias = h_info.get("alias")
                        elif isinstance(h_info, str):
                            ip = h_info

                        if ip:
                            hosts.append(
                                HostRecord(
                                    name=h_name,
                                    ip=str(ip),
                                    group=child_name,
                                    alias=alias,
                                    user=def_user,
                                    port=def_port,
                                    key=def_key,
                                    ssh_options=def_opts,
                                )
                            )
                    # Recurse deeper
                    if "children" in child_data:
                        _walk_ansible(child_data, child_name)

        _walk_ansible(data["all"])

    if isinstance(data, dict) and data.get("virtual_groups"):
        defaults = dict(defaults) if isinstance(defaults, dict) else {}
        defaults["_virtual_groups"] = data.get("virtual_groups")

    return hosts, defaults


def build_group_records(
    hosts: List[HostRecord],
    virtual_groups: Optional[Dict[str, Any]] = None,
) -> List[HostRecord]:
    """
    Builds virtual group entries from the `virtual_groups` section in inventory.yml.
    Each entry can filter by `groups`, `prefixes` (hostname prefix), and/or explicit `hosts`.
    """
    if not virtual_groups or not isinstance(virtual_groups, dict):
        return []

    records: List[HostRecord] = []
    for vg_name, vg_spec in virtual_groups.items():
        if not isinstance(vg_spec, dict):
            continue

        alias = str(vg_spec.get("alias") or vg_name)
        groups_filter = [str(g).lower() for g in (vg_spec.get("groups") or [])]
        prefixes_filter = [str(p).upper() for p in (vg_spec.get("prefixes") or [])]
        hosts_filter = {str(h).lower() for h in (vg_spec.get("hosts") or [])}

        members: List[HostRecord] = []
        for h in hosts:
            if hosts_filter and h.name.lower() in hosts_filter:
                members.append(h)
                continue
            if groups_filter or prefixes_filter:
                group_ok = (not groups_filter) or (h.group.lower() in groups_filter)
                prefix_ok = (not prefixes_filter) or any(h.name.upper().startswith(p) for p in prefixes_filter)
                if group_ok and prefix_ok:
                    members.append(h)

        if members:
            records.append(
                HostRecord(
                    name=str(vg_name),
                    ip=f"{len(members)} hosts",
                    group="group",
                    alias=alias,
                    user="group",
                    member_hosts=members,
                )
            )

    return records


def expand_selected_hosts(selected: List[HostRecord]) -> List[HostRecord]:
    """Expands any virtual group records into their member hosts, deduplicating in order."""
    expanded: List[HostRecord] = []
    seen = set()
    for item in selected:
        targets = item.member_hosts if item.member_hosts is not None else [item]
        for h in targets:
            key = (h.group, h.name, h.ip)
            if key not in seen:
                seen.add(key)
                expanded.append(h)
    return expanded


# ------------------------------------------------------------------------------
# Fuzzy Matcher & Ranker
# ------------------------------------------------------------------------------

def fuzzy_score(query: str, host: HostRecord) -> Tuple[int, List[int]]:
    """
    Returns (score, match_positions).
    Higher score is a better match. 0 means no match.
    """
    q = query.strip().lower()
    if not q:
        return (1, [])

    tokens = q.split()
    total_score = 0
    name_l = host.name.lower()
    alias_l = (host.alias or "").lower()
    ip_s = host.ip.lower()
    group_l = host.group.lower()
    url_s = (host.url or "").lower()

    for token in tokens:
        token_score = 0

        if host.is_group and token.isdigit():
            return (0, [])

        # Exact matches get highest priority
        if token == alias_l:
            token_score = max(token_score, 1000)
        elif token == name_l:
            token_score = max(token_score, 900)
        elif not host.is_group and token == ip_s:
            token_score = max(token_score, 850)
        # Prefix matches
        elif alias_l.startswith(token):
            token_score = max(token_score, 600)
        elif name_l.startswith(token):
            token_score = max(token_score, 500)
        elif not host.is_group and ip_s.startswith(token):
            token_score = max(token_score, 450)
        # Substring matches
        elif token in alias_l:
            token_score = max(token_score, 350)
        elif token in name_l:
            token_score = max(token_score, 300)
        elif not host.is_group and token in ip_s:
            token_score = max(token_score, 250)
        elif token in group_l:
            token_score = max(token_score, 200)
        elif url_s and token in url_s:
            token_score = max(token_score, 250)
        else:
            # Fuzzy subsequence matching
            ip_part = "" if host.is_group else ip_s
            target = f"{group_l} {name_l} {alias_l} {ip_part} {url_s}".strip()
            ti = 0
            consecutive = 0
            sub_score = 0
            for char in target:
                if ti < len(token) and char == token[ti]:
                    ti += 1
                    consecutive += 1
                    sub_score += 10 + (consecutive * 5)
                else:
                    consecutive = 0

            if ti == len(token):
                token_score = max(token_score, sub_score)
            else:
                return (0, [])  # Token didn't match

        total_score += token_score

    return (total_score, [])


def filter_and_rank_hosts(
    query: str,
    hosts: List[HostRecord],
    group_priority: Optional[List[str]] = None,
) -> List[HostRecord]:
    scored = []
    for h in hosts:
        score, _ = fuzzy_score(query, h)
        if score > 0:
            scored.append((score, h))

    priority_list = [str(g).lower() for g in (group_priority or [])]

    # Sort descending by score, then group priority (virtual groups, configured priority, SSH groups, web groups)
    def _group_priority(host: HostRecord) -> int:
        grp = host.group.lower()
        if grp == "group":
            return 0
        if grp in priority_list:
            return 1 + priority_list.index(grp)
        if host.protocol in ("http", "https") or grp in ("http", "https", "web", "browser"):
            return 1 + len(priority_list) + 1
        return 1 + len(priority_list)

    scored.sort(key=lambda item: (-item[0], _group_priority(item[1]), item[1].group, item[1].name))
    return [item[1] for item in scored]


# ------------------------------------------------------------------------------
# Activity Logging
# ------------------------------------------------------------------------------

_SMOV_LOGGER: Optional[logging.Logger] = None


def get_log_path() -> str:
    """Returns the resolved log file path (default: ~/smov/logs/smov.log)."""
    env_path = os.environ.get("SMOV_LOG_FILE")
    if env_path and env_path.strip():
        return os.path.expanduser(env_path.strip())
    return os.path.expanduser("~/smov/logs/smov.log")


def get_logger() -> logging.Logger:
    """Initializes and returns the singleton file logger for smov activity."""
    global _SMOV_LOGGER
    if _SMOV_LOGGER is not None:
        return _SMOV_LOGGER

    logger = logging.getLogger("smov")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not logger.handlers:
        log_path = get_log_path()
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            handler = logging.FileHandler(log_path, encoding="utf-8")
            handler.setFormatter(
                logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
            )
            logger.addHandler(handler)
        except OSError:
            logger.addHandler(logging.NullHandler())

    _SMOV_LOGGER = logger
    return logger


def log_event(event: str, level: int = logging.INFO, **fields: Any) -> None:
    """Writes a structured activity log entry without interrupting execution."""
    try:
        details = " | ".join(f"{k}={v}" for k, v in fields.items())
        msg = f"{event} | {details}" if details else event
        get_logger().log(level, msg)
    except Exception:
        pass


# ------------------------------------------------------------------------------
# SSH Launcher (Process Replacement)
# ------------------------------------------------------------------------------

def build_ssh_command(host: HostRecord, remote_cmd: Optional[str] = None) -> Tuple[str, List[str]]:
    """
    Constructs the SSH command line (with optional sshpass wrapper and remote command).
    Returns (executable_name, argv_list).
    """
    cmd = ["ssh"]

    if host.key:
        expanded_key = os.path.expanduser(host.key)
        if os.path.exists(expanded_key):
            cmd.extend(["-i", expanded_key])

    if host.port and host.port != 22:
        cmd.extend(["-p", str(host.port)])

    for opt in host.ssh_options:
        cmd.extend(["-o", opt])

    if host.user:
        target = f"{host.user}@{host.ip}"
    else:
        target = host.ip

    cmd.append(target)

    if remote_cmd is not None:
        cmd.append(remote_cmd)

    # If host has password configured and sshpass is available, wrap with sshpass
    exec_bin = "ssh"
    if host.password:
        sshpass_bin = shutil.which("sshpass")
        if sshpass_bin:
            cmd = [sshpass_bin, "-p", str(host.password)] + cmd
            exec_bin = sshpass_bin

    return exec_bin, cmd


def launch_ssh(host: HostRecord, dry_run: bool = False) -> None:
    """
    Constructs the SSH command line and executes os.execvp, replacing the
    current process so exiting the SSH session terminates cleanly.
    """
    exec_bin, cmd = build_ssh_command(host)

    if dry_run:
        print("[smov] DRY RUN: Would execute:")
        print(" ".join(shlex.quote(c) for c in cmd))
        return

    # User message
    alias_str = f" ({host.alias})" if host.alias else ""
    user_str = f" as {host.user}" if host.user else ""
    print(f"\033[1;36m[smov]\033[0m Connecting to \033[1;32m{host.name}\033[0m{alias_str} [{host.ip}]{user_str}...")
    log_event("SSH_INITIATED", host=host.name, ip=host.ip, user=host.user or "-", port=host.port or 22)

    # Replace current process
    try:
        os.execvp(exec_bin, cmd)
    except FileNotFoundError:
        log_event("SSH_FAILED", level=logging.ERROR, host=host.name, ip=host.ip, reason=f"{exec_bin} not found")
        sys.stderr.write(f"Error: '{exec_bin}' executable not found in PATH.\n")
        sys.exit(1)


def launch_browser(host: HostRecord, dry_run: bool = False) -> None:
    """
    Opens the host's URL/IP in the default web browser using macOS 'open'.
    """
    url = host.get_url()
    cmd = ["open", url]

    if dry_run:
        print("[smov] DRY RUN: Would execute:")
        print(" ".join(shlex.quote(c) for c in cmd))
        return

    alias_str = f" ({host.alias})" if host.alias else ""
    print(f"\033[1;36m[smov]\033[0m Opening \033[1;32m{host.name}\033[0m{alias_str} in browser: \033[1;34m{url}\033[0m...")

    try:
        os.execvp("open", cmd)
    except FileNotFoundError:
        import webbrowser
        webbrowser.open(url)


def launch_target(host: HostRecord, force_web: bool = False, dry_run: bool = False) -> None:
    """
    Routes host to launch_browser or launch_ssh depending on protocol or flags.
    """
    if force_web or host.protocol in ("http", "https"):
        launch_browser(host, dry_run=dry_run)
    else:
        launch_ssh(host, dry_run=dry_run)


# ------------------------------------------------------------------------------
# Multi-Host Bulk Command Execution
# ------------------------------------------------------------------------------

def resolve_output_path(
    custom_filename: Optional[str] = None,
    device_name: Optional[str] = None,
    timestamp: Optional[str] = None,
) -> str:
    """
    Ensures ~/smov/outputs/ exists and returns the resolved report file path.
    When `device_name` is provided, appends `_<device_name>` before `.txt`.
    """
    outputs_dir = os.path.expanduser("~/smov/outputs")
    os.makedirs(outputs_dir, exist_ok=True)

    if custom_filename and custom_filename.strip():
        base = os.path.basename(custom_filename.strip())
        if base.lower().endswith(".txt"):
            base = base[:-4]
    else:
        ts = timestamp or datetime.now().strftime("%Y%m%d_%H%M%S")
        base = f"bulk_output_{ts}"

    if device_name and device_name.strip():
        safe_dev = re.sub(r"[^A-Za-z0-9._-]+", "_", device_name.strip())
        clean_name = f"{base}_{safe_dev}.txt"
    else:
        clean_name = f"{base}.txt"

    return os.path.join(outputs_dir, clean_name)


def check_host_health(host: HostRecord, timeout: float = 3.0) -> Tuple[bool, float, str]:
    """
    Performs a TCP reachability health check on the host's SSH port.
    Returns (is_healthy, latency_ms, status_message).
    """
    for opt in host.ssh_options:
        opt_lower = opt.lower()
        if "proxycommand" in opt_lower or "proxyjump" in opt_lower:
            return True, 0.0, "Skipped (SSH proxy configured)"

    port = host.port or 22
    t0 = time.monotonic()
    try:
        with socket.create_connection((host.ip, port), timeout=timeout):
            latency_ms = (time.monotonic() - t0) * 1000.0
            return True, latency_ms, f"TCP/{port} reachable ({latency_ms:.0f}ms)"
    except OSError as e:
        latency_ms = (time.monotonic() - t0) * 1000.0
        return False, latency_ms, f"TCP/{port} unreachable ({e})"


def _run_subprocess_with_timer(
    cmd: List[str],
    timeout: float = 60.0,
) -> Tuple[int, str, str, float, bool]:
    """
    Runs `cmd` via Popen with a live elapsed timer on TTY stdout and a timeout.
    Returns (returncode, stdout, stderr, elapsed_seconds, timed_out).
    """
    t0 = time.monotonic()
    stop_event = threading.Event()
    is_tty = sys.stdout.isatty()

    def _ticker() -> None:
        while not stop_event.wait(0.2):
            elapsed = time.monotonic() - t0
            sys.stdout.write(f"\r  \033[2mRunning... {elapsed:.1f}s\033[0m")
            sys.stdout.flush()

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
    )

    ticker_thread: Optional[threading.Thread] = None
    if is_tty:
        ticker_thread = threading.Thread(target=_ticker, daemon=True)
        ticker_thread.start()

    timed_out = False
    try:
        stdout_txt, stderr_txt = proc.communicate(timeout=timeout)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        stdout_txt, stderr_txt = proc.communicate()
        rc = -1
    finally:
        stop_event.set()
        if ticker_thread is not None:
            ticker_thread.join(timeout=0.5)
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()

    elapsed = time.monotonic() - t0
    return rc, stdout_txt or "", stderr_txt or "", elapsed, timed_out


def execute_bulk_command(
    hosts: List[HostRecord],
    remote_cmd: str,
    output_filename: Optional[str] = None,
    dry_run: bool = False,
    single_file: bool = False,
) -> None:
    """
    Sequentially executes `remote_cmd` across all SSH hosts in `hosts` with
    pre-flight health checks and execution timers, writing a report to ~/smov/outputs/.
    """
    if not remote_cmd or not remote_cmd.strip():
        sys.stderr.write("[smov] Error: Command cannot be empty.\n")
        sys.exit(1)

    if dry_run:
        print(f"[smov] DRY RUN: Bulk command: {remote_cmd}")
        for host in hosts:
            if host.protocol in ("http", "https"):
                print(f"  - {host.name} [{host.ip}]: SKIP (non-SSH protocol: {host.protocol})")
                continue
            _, cmd = build_ssh_command(host, remote_cmd=remote_cmd)
            print(f"  - {host.name} [{host.ip}]: {' '.join(shlex.quote(c) for c in cmd)}")
        return

    total = len(hosts)
    run_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    run_file_ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_start = time.monotonic()
    ok_count = 0
    fail_count = 0
    skip_count = 0
    no_file = bool(output_filename and output_filename.strip().lower() == "cmd")
    saved_paths: List[str] = []
    single_report_path = (
        None
        if no_file
        else (
            resolve_output_path(output_filename, device_name=None, timestamp=run_file_ts)
            if single_file
            else None
        )
    )

    print(f"\033[1;36m[smov]\033[0m Executing command across {total} host(s): \033[1m{remote_cmd}\033[0m")
    if not no_file:
        log_event(
            "CMD_EXECUTED",
            hosts=total,
            targets=",".join(h.name for h in hosts),
            cmd=repr(remote_cmd),
            file=output_filename or f"bulk_output_{run_file_ts}",
        )

    for idx, host in enumerate(hosts, start=1):
        alias_str = f" ({host.alias})" if host.alias else ""
        header = f"[{idx}/{total}] {host.name}{alias_str} [{host.ip}] (group: {host.group})"

        if host.protocol in ("http", "https"):
            skip_count += 1
            msg = f"Skipped (non-SSH protocol: {host.protocol})"
            print(f"\033[1;33m{header}\033[0m -> {msg}")
            continue

        if no_file:
            host_report_path = ""
            write_mode = ""
        else:
            host_report_path = (
                single_report_path
                if single_report_path is not None
                else resolve_output_path(
                    output_filename,
                    device_name=host.name,
                    timestamp=run_file_ts,
                )
            )
            write_mode = "a" if single_report_path is not None else "w"

        print(f"\033[1;36m{header}\033[0m ...")
        healthy, health_ms, health_msg = check_host_health(host)
        if not healthy:
            fail_count += 1
            elapsed = health_ms / 1000.0
            print(f"  \033[1;31m[HEALTH FAIL]\033[0m {health_msg} — skipping SSH")
            if not no_file:
                log_event(
                    "CMD_FAILED",
                    level=logging.ERROR,
                    host=host.name,
                    ip=host.ip,
                    cmd=repr(remote_cmd),
                    reason=f"health check failed: {health_msg}",
                    time=f"{elapsed:.2f}s",
                    file=host_report_path,
                )
                host_lines = [
                    "=" * 80,
                    "smov Execution Report",
                    f"Timestamp : {run_ts}",
                    f"Command   : {remote_cmd}",
                    f"HOST      : {host.name}{alias_str} | IP: {host.ip} | GROUP: {host.group}",
                    f"HEALTH    : FAIL ({health_msg})",
                    "STATUS    : Skipped (health check failed)",
                    f"DURATION  : {elapsed:.2f}s",
                    "=" * 80,
                    "",
                ]
                with open(host_report_path, write_mode, encoding="utf-8") as f:
                    f.write("\n".join(host_lines))
                if host_report_path not in saved_paths:
                    saved_paths.append(host_report_path)
                print(f"  \033[2mSaved:\033[0m {host_report_path}")
            continue

        print(f"  \033[1;32m[HEALTH OK]\033[0m {health_msg}")
        _, cmd = build_ssh_command(host, remote_cmd=remote_cmd)

        try:
            rc, stdout_txt, stderr_txt, elapsed, timed_out = _run_subprocess_with_timer(cmd)
            if timed_out:
                fail_count += 1
                status_line = f"Timed out after {elapsed:.2f}s"
                print(f"  \033[1;31m[ERR]\033[0m {status_line}")
                if not no_file:
                    log_event(
                        "CMD_FAILED",
                        level=logging.ERROR,
                        host=host.name,
                        ip=host.ip,
                        cmd=repr(remote_cmd),
                        reason=status_line,
                        time=f"{elapsed:.2f}s",
                        file=host_report_path,
                    )
            elif rc == 0:
                ok_count += 1
                status_line = f"Exit Code: {rc} ({elapsed:.2f}s)"
                print(f"  \033[1;32m[OK]\033[0m {status_line}")
                if not no_file:
                    log_event(
                        "CMD_SUCCESS",
                        host=host.name,
                        ip=host.ip,
                        cmd=repr(remote_cmd),
                        exit_code=rc,
                        time=f"{elapsed:.2f}s",
                        file=host_report_path,
                    )
            else:
                fail_count += 1
                status_line = f"Exit Code: {rc} ({elapsed:.2f}s)"
                print(f"  \033[1;31m[ERR]\033[0m {status_line}")
                if not no_file:
                    log_event(
                        "CMD_FAILED",
                        level=logging.ERROR,
                        host=host.name,
                        ip=host.ip,
                        cmd=repr(remote_cmd),
                        reason=f"exit_code={rc}",
                        time=f"{elapsed:.2f}s",
                        file=host_report_path,
                    )
        except FileNotFoundError as e:
            fail_count += 1
            elapsed = 0.0
            stdout_txt = ""
            stderr_txt = f"Executable not found: {e}"
            status_line = f"Error: {stderr_txt}"
            print(f"  \033[1;31m[ERR]\033[0m {status_line}")
            if not no_file:
                log_event(
                    "CMD_FAILED",
                    level=logging.ERROR,
                    host=host.name,
                    ip=host.ip,
                    cmd=repr(remote_cmd),
                    reason=status_line,
                    time=f"{elapsed:.2f}s",
                    file=host_report_path,
                )
        except Exception as e:
            fail_count += 1
            elapsed = 0.0
            stdout_txt = ""
            stderr_txt = str(e)
            status_line = f"Error: {stderr_txt}"
            print(f"  \033[1;31m[ERR]\033[0m {status_line}")
            if not no_file:
                log_event(
                    "CMD_FAILED",
                    level=logging.ERROR,
                    host=host.name,
                    ip=host.ip,
                    cmd=repr(remote_cmd),
                    reason=status_line,
                    time=f"{elapsed:.2f}s",
                    file=host_report_path,
                )

        if stdout_txt.strip():
            print(stdout_txt.rstrip())
        if stderr_txt.strip():
            sys.stderr.write(stderr_txt.rstrip() + "\n")

        if not no_file:
            host_lines = [
                "=" * 80,
                "smov Execution Report",
                f"Timestamp : {run_ts}",
                f"Command   : {remote_cmd}",
                f"HOST      : {host.name}{alias_str} | IP: {host.ip} | GROUP: {host.group}",
                f"HEALTH    : OK ({health_msg})",
                f"STATUS    : {status_line}",
                f"DURATION  : {elapsed:.2f}s",
                "=" * 80,
                "--- STDOUT ---",
                stdout_txt.rstrip() if stdout_txt.strip() else "(empty)",
            ]
            if stderr_txt.strip():
                host_lines.extend([
                    "--- STDERR ---",
                    stderr_txt.rstrip(),
                ])
            host_lines.append("")

            with open(host_report_path, write_mode, encoding="utf-8") as f:
                f.write("\n".join(host_lines))
            if host_report_path not in saved_paths:
                saved_paths.append(host_report_path)
            print(f"  \033[2mSaved:\033[0m {host_report_path}")

    total_elapsed = time.monotonic() - run_start
    summary_line = f"OK: {ok_count} | Failed: {fail_count} | Skipped: {skip_count} | Total Time: {total_elapsed:.2f}s"

    if not no_file:
        log_event(
            "CMD_COMPLETE",
            ok=ok_count,
            failed=fail_count,
            skipped=skip_count,
            time=f"{total_elapsed:.2f}s",
            files=",".join(saved_paths) if saved_paths else "none",
        )

    print(f"\n\033[1;36m[smov]\033[0m Summary: {summary_line}")
    if single_report_path is not None and saved_paths:
        print(f"\033[1;32m[smov]\033[0m Execution report saved to: \033[1m{single_report_path}\033[0m")
    elif saved_paths:
        print(f"\033[1;32m[smov]\033[0m Saved {len(saved_paths)} report file(s) to: \033[1m{os.path.dirname(saved_paths[0])}\033[0m")


# ------------------------------------------------------------------------------
# Interactive Curses Picker
# ------------------------------------------------------------------------------

def run_curses_picker(
    hosts: List[HostRecord],
    initial_query: str = "",
    group_priority: Optional[List[str]] = None,
) -> Tuple[List[HostRecord], bool, bool]:
    """Runs the interactive TUI picker and returns (selected HostRecords list, force_web, is_multi_cmd)."""
    import curses

    selected_hosts: List[HostRecord] = []
    force_web: bool = False
    is_multi_cmd: bool = False

    def _ui_loop(stdscr: Any) -> None:
        nonlocal selected_hosts, force_web, is_multi_cmd
        curses.curs_set(1)
        curses.use_default_colors()

        # Initialize color pairs if terminal supports it
        has_color = curses.has_colors()
        if has_color:
            curses.init_pair(1, curses.COLOR_CYAN, -1)     # Group
            curses.init_pair(2, curses.COLOR_GREEN, -1)    # Hostname
            curses.init_pair(3, curses.COLOR_MAGENTA, -1)  # Alias
            curses.init_pair(4, curses.COLOR_YELLOW, -1)   # Selected row text
            curses.init_pair(5, curses.COLOR_BLUE, -1)     # Dim IP

        query = initial_query
        cursor_idx = 0
        scroll_offset = 0
        checked_hosts: set = set()

        while True:
            stdscr.erase()
            max_y, max_x = stdscr.getmaxyx()

            def safe_addstr(y: int, x: int, text: str, attr: int = 0) -> None:
                if y < 0 or y >= max_y or x < 0 or x >= max_x:
                    return
                # In curses, writing to the bottom-right coordinate triggers ERR,
                # so reserve at least 1 column at the end of the last line.
                limit = max_x - x - 1 if y == max_y - 1 else max_x - x
                chunk = text[:limit]
                if chunk:
                    try:
                        stdscr.addstr(y, x, chunk, attr)
                    except curses.error:
                        pass

            # Ensure minimum terminal size
            if max_y < 6 or max_x < 30:
                safe_addstr(0, 0, "Terminal window too small.", curses.A_BOLD)
                stdscr.refresh()
                ch = stdscr.getch()
                if ch in (27, 3, ord("q")):
                    break
                continue

            # Header
            title = " smov — SSH & Web Launcher "
            header_bar = f"{title}".center(max_x - 1, "-")
            safe_addstr(0, 0, header_bar, curses.A_DIM)

            # Search prompt
            prompt = "Search: "
            safe_addstr(1, 1, prompt, curses.A_BOLD)
            safe_addstr(1, 1 + len(prompt), query)

            # Filtered list
            matches = filter_and_rank_hosts(query, hosts, group_priority=group_priority)
            total_matches = len(matches)

            if cursor_idx >= total_matches:
                cursor_idx = max(0, total_matches - 1)

            # Viewport calculation
            list_start_y = 3
            list_height = max_y - 5  # Leave room for header, prompt, divider, status

            if cursor_idx < scroll_offset:
                scroll_offset = cursor_idx
            elif cursor_idx >= scroll_offset + list_height:
                scroll_offset = cursor_idx - list_height + 1

            visible_matches = matches[scroll_offset : scroll_offset + list_height]

            # Divider
            checked_str = f" | {len(checked_hosts)} selected" if checked_hosts else ""
            divider = f" Match {cursor_idx + 1 if total_matches else 0}/{total_matches}{checked_str} "
            safe_addstr(2, 0, divider.center(max_x - 1, "-"), curses.A_DIM)

            # Render rows
            for i, host in enumerate(visible_matches):
                row_y = list_start_y + i
                if row_y >= max_y - 1:
                    break
                actual_idx = scroll_offset + i
                is_selected = actual_idx == cursor_idx
                is_checked = host in checked_hosts
                check_prefix = "[X] " if is_checked else "[ ] "

                # Prepare columns
                group_txt = f"[{host.group}]".ljust(10)
                name_txt = host.name.ljust(18)
                alias_txt = (host.display_alias if host.alias else "").ljust(14)
                ip_display = host.url if (host.protocol in ("http", "https") and host.url) else host.ip
                ip_txt = ip_display

                row_str = f" {check_prefix}{group_txt} {name_txt} {alias_txt} {ip_txt}"

                if is_selected:
                    safe_addstr(row_y, 0, row_str.ljust(max_x - 1), curses.A_REVERSE | curses.A_BOLD)
                else:
                    col_x = 1
                    check_attr = (curses.color_pair(2) | curses.A_BOLD) if (has_color and is_checked) else (curses.A_BOLD if is_checked else curses.A_DIM)
                    safe_addstr(row_y, col_x, check_prefix, check_attr)
                    col_x += len(check_prefix)
                    safe_addstr(row_y, col_x, group_txt, curses.color_pair(1) if has_color else curses.A_NORMAL)
                    col_x += len(group_txt) + 1
                    safe_addstr(row_y, col_x, name_txt, (curses.color_pair(2) | curses.A_BOLD) if has_color else curses.A_BOLD)
                    col_x += len(name_txt) + 1
                    safe_addstr(row_y, col_x, alias_txt, curses.color_pair(3) if has_color else curses.A_NORMAL)
                    col_x += len(alias_txt) + 1
                    safe_addstr(row_y, col_x, ip_txt, curses.color_pair(5) if has_color else curses.A_DIM)

            # Status footer
            footer = " [Space] Select  [Enter] SSH (or Run if [X])  [Ctrl+O] Browser  [Up/Down] Nav  [Esc] Cancel "
            safe_addstr(max_y - 1, 0, footer.center(max_x - 1, "-"), curses.A_DIM)

            # Position hardware cursor at the end of the search query
            cursor_col = min(1 + len(prompt) + len(query), max_x - 1)
            try:
                stdscr.move(1, cursor_col)
            except curses.error:
                pass
            stdscr.refresh()

            # Handle key events
            try:
                ch = stdscr.getch()
            except KeyboardInterrupt:
                break

            if ch in (10, 13, curses.KEY_ENTER):  # Enter
                if checked_hosts:
                    selected_hosts = expand_selected_hosts([h for h in hosts if h in checked_hosts])
                    is_multi_cmd = True
                elif total_matches > 0 and 0 <= cursor_idx < total_matches:
                    chosen = matches[cursor_idx]
                    if chosen.is_group:
                        selected_hosts = expand_selected_hosts([chosen])
                        is_multi_cmd = True
                    else:
                        selected_hosts = [chosen]
                break

            elif ch == 15:  # Ctrl+O (Open in browser)
                if checked_hosts:
                    selected_hosts = [h for h in hosts if h in checked_hosts]
                    force_web = True
                elif total_matches > 0 and 0 <= cursor_idx < total_matches:
                    selected_hosts = [matches[cursor_idx]]
                    force_web = True
                break

            elif ch == 32:  # Spacebar (toggle multi-select)
                if total_matches > 0 and 0 <= cursor_idx < total_matches:
                    target_host = matches[cursor_idx]
                    if target_host in checked_hosts:
                        checked_hosts.remove(target_host)
                    else:
                        checked_hosts.add(target_host)

            elif ch in (27, 3):  # Escape or Ctrl+C
                # Check for alt/escape sequence
                stdscr.nodelay(True)
                next_ch = stdscr.getch()
                stdscr.nodelay(False)
                if next_ch == -1:
                    # Pure escape key pressed
                    break
                # Arrow keys on some terminals send ESC [ ...
                elif next_ch == 91:
                    code = stdscr.getch()
                    if code == 65:  # Up
                        cursor_idx = max(0, cursor_idx - 1)
                    elif code == 66:  # Down
                        cursor_idx = min(total_matches - 1, cursor_idx + 1)
                continue

            elif ch in (curses.KEY_UP, 16):  # Up arrow or Ctrl+P
                cursor_idx = max(0, cursor_idx - 1)

            elif ch in (curses.KEY_DOWN, 14):  # Down arrow or Ctrl+N
                cursor_idx = min(total_matches - 1, cursor_idx + 1)

            elif ch in (curses.KEY_PPAGE,):  # Page Up
                cursor_idx = max(0, cursor_idx - list_height)

            elif ch in (curses.KEY_NPAGE,):  # Page Down
                cursor_idx = min(total_matches - 1, cursor_idx + list_height)

            elif ch in (curses.KEY_BACKSPACE, 127, 8):  # Backspace
                if query:
                    query = query[:-1]
                    cursor_idx = 0

            elif ch == 21:  # Ctrl+U (clear line)
                query = ""
                cursor_idx = 0

            elif 33 <= ch <= 126:  # Printable character (Space is handled above)
                query += chr(ch)
                cursor_idx = 0

    try:
        curses.wrapper(_ui_loop)
    except Exception as e:
        sys.stderr.write(f"UI Error: {e}\n")
        return [], False, False

    return selected_hosts, force_web, is_multi_cmd


# ------------------------------------------------------------------------------
# CLI Handlers
# ------------------------------------------------------------------------------

def print_help() -> None:
    help_text = """
smov — Fast, fuzzy SSH & web launcher for YAML inventories

USAGE:
  smov                                 Open interactive fuzzy picker
  smov <query>                         Search & connect directly (if exact/single match)
  smov <query> -c "cmd" [--out name]   Run bulk command across all matching hosts
  smov <query> --cmd "cmd" [--out name]
  smov -w, --web <query>               Open host IP / URL in default web browser
  smov -e, --edit                      Open inventory.yml in $EDITOR
  smov -l, --list                      Print all inventory hosts in a table
  smov --dry-run <query>               Show the command without executing
  smov -h, --help                      Show this help message

EXAMPLES:
  smov                      # Interactive search across all switches & web UIs
  smov spine1               # Direct SSH connection by alias
  smov red -c "show ver"    # Run command across all 'red' group hosts
  smov blue --cmd "uptime" --out blue_uptime
  smov grafana              # Open Grafana web UI in browser
  smov -w web-app-01       # Open web-app-01 IP in browser
  smov 192.0.2             # Search by subnet / IP snippet
  smov red                  # Filter by group name

SHORTCUTS IN PICKER:
  [Space]                  Toggle multi-select checkbox on current host
  [Enter]                  Initiate SSH/Browser, or run command if hosts checked with [Space]
  [Ctrl+O]                 Open selected host IP / URL in web browser
  [Up/Down, Ctrl+P/N]      Navigate matches
  [Esc/Ctrl+C]             Exit

INVENTORY:
  Configured at: ~/smov/inventory.yml
  Overrides via: SMOV_INVENTORY=/path/to/custom_inventory.yml
"""
    print(help_text.strip())


def list_hosts_table(hosts: List[HostRecord]) -> None:
    if not hosts:
        print("No hosts found in inventory.")
        return

    print(f"\033[1m{'GROUP':<10} {'HOSTNAME':<18} {'ALIAS':<14} {'IP ADDRESS':<16} {'TARGET / USER':<24}\033[0m")
    print("─" * 84)
    for h in hosts:
        alias_str = h.alias or "-"
        if h.protocol in ("http", "https"):
            target_str = h.url or f"{h.protocol}://{h.ip}"
        else:
            target_str = h.user or "-"
        print(f"\033[36m{h.group:<10}\033[0m \033[1;32m{h.name:<18}\033[0m \033[35m{alias_str:<14}\033[0m {h.ip:<16} {target_str:<24}")


def open_editor(filepath: str) -> None:
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vim"
    if not os.path.exists(filepath):
        sys.stderr.write(f"Inventory file not found at: {filepath}\n")
        sys.exit(1)
    parts = shlex.split(editor)
    try:
        os.execvp(parts[0], parts + [filepath])
    except FileNotFoundError:
        sys.stderr.write(f"Error: Editor '{parts[0]}' not found in PATH.\n")
        sys.exit(1)


# ------------------------------------------------------------------------------
# Main Entry Point
# ------------------------------------------------------------------------------

def _prompt_and_run_bulk(selected: List[HostRecord], dry_run: bool = False) -> None:
    """Prompts for command, output filename, and single-file option, then executes."""
    host_label = "host" if len(selected) == 1 else "hosts"
    print(f"\033[1;36m[smov]\033[0m Selected {len(selected)} {host_label}: {', '.join(h.name for h in selected)}")
    single_file = False
    try:
        cmd_input = input("Enter command to execute: ").strip()
        if not cmd_input:
            print("[smov] No command entered. Aborting.")
            sys.exit(0)
        out_input = input("Enter output filename (optional, 'cmd' for terminal-only, Enter for default): ").strip()
        if len(selected) >= 2 and out_input.lower() != "cmd":
            single_ans = input("Save to single file? [y/N]: ").strip().lower()
            single_file = single_ans in ("y", "yes")
    except (KeyboardInterrupt, EOFError):
        print("\n[smov] Canceled.")
        sys.exit(0)

    execute_bulk_command(
        selected,
        cmd_input,
        output_filename=out_input or None,
        dry_run=dry_run,
        single_file=single_file,
    )


def main() -> None:
    args = sys.argv[1:]

    # Help
    if "-h" in args or "--help" in args:
        print_help()
        sys.exit(0)

    inv_path = get_inventory_path()

    # Edit flag
    if "-e" in args or "--edit" in args:
        open_editor(inv_path)
        sys.exit(0)

    # Load inventory
    hosts, defaults = parse_inventory(inv_path)
    if not hosts:
        sys.stderr.write(f"[smov] Warning: No hosts found in {inv_path}.\n")
        sys.stderr.write("[smov] Run 'smov --edit' to populate the inventory.\n")
        sys.exit(1)

    group_priority = defaults.get("group_priority") if isinstance(defaults, dict) else None
    virtual_groups = defaults.get("_virtual_groups") if isinstance(defaults, dict) else None
    group_records = build_group_records(hosts, virtual_groups=virtual_groups)
    all_entries = group_records + hosts

    # List flag
    if "-l" in args or "--list" in args:
        list_hosts_table(all_entries)
        sys.exit(0)

    dry_run = False
    force_web = False
    bulk_cmd: Optional[str] = None
    out_filename: Optional[str] = None
    query_parts: List[str] = []

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--dry-run":
            dry_run = True
        elif arg in ("-w", "--web"):
            force_web = True
        elif arg in ("-c", "--cmd"):
            if i + 1 >= len(args):
                sys.stderr.write(f"[smov] Error: {arg} requires a command argument.\n")
                sys.exit(1)
            bulk_cmd = args[i + 1]
            i += 1
        elif arg.startswith("--cmd="):
            bulk_cmd = arg.split("=", 1)[1]
        elif arg == "--out":
            if i + 1 >= len(args):
                sys.stderr.write("[smov] Error: --out requires a filename argument.\n")
                sys.exit(1)
            out_filename = args[i + 1]
            i += 1
        elif arg.startswith("--out="):
            out_filename = arg.split("=", 1)[1]
        else:
            query_parts.append(arg)
        i += 1

    query = " ".join(query_parts).strip()

    # Direct CLI bulk command execution (-c / --cmd)
    if bulk_cmd is not None:
        matches = (
            expand_selected_hosts(filter_and_rank_hosts(query, all_entries, group_priority=group_priority))
            if query
            else hosts
        )
        if not matches:
            print(f"[smov] No hosts matching '{query}'.")
            sys.exit(1)
        execute_bulk_command(matches, bulk_cmd, output_filename=out_filename, dry_run=dry_run)
        return

    # If query is provided, check for exact/single match first
    if query:
        matches = filter_and_rank_hosts(query, all_entries, group_priority=group_priority)

        # Check for exact name, alias, or IP match
        exact_match = None
        q_lower = query.lower()
        for h in matches:
            if h.name.lower() == q_lower or (h.alias and h.alias.lower() == q_lower) or (not h.is_group and h.ip == query):
                exact_match = h
                break

        if exact_match:
            if exact_match.is_group:
                if not sys.stdin.isatty():
                    sys.stderr.write("[smov] Standard input is not a terminal. Provide -c \"cmd\" to run on a group.\n")
                    sys.exit(1)
                _prompt_and_run_bulk(expand_selected_hosts([exact_match]), dry_run=dry_run)
            else:
                launch_target(exact_match, force_web=force_web, dry_run=dry_run)
            return

        # If exactly one match found, connect immediately (or run bulk if group)
        if len(matches) == 1:
            if matches[0].is_group:
                if not sys.stdin.isatty():
                    sys.stderr.write("[smov] Standard input is not a terminal. Provide -c \"cmd\" to run on a group.\n")
                    sys.exit(1)
                _prompt_and_run_bulk(expand_selected_hosts([matches[0]]), dry_run=dry_run)
            else:
                launch_target(matches[0], force_web=force_web, dry_run=dry_run)
            return

        # If no matches found at all
        if len(matches) == 0:
            print(f"[smov] No hosts matching '{query}'.")
            sys.exit(1)

    # Check TTY for interactive picker
    if not sys.stdin.isatty():
        sys.stderr.write("[smov] Standard input is not a terminal. Provide a specific host query:\n")
        list_hosts_table(all_entries)
        sys.exit(1)

    # Open interactive curses picker
    selected, picker_web, is_multi_cmd = run_curses_picker(
        all_entries, initial_query=query, group_priority=group_priority
    )
    if not selected:
        # User canceled
        sys.exit(0)

    if not is_multi_cmd:
        launch_target(selected[0], force_web=(force_web or picker_web), dry_run=dry_run)
    else:
        _prompt_and_run_bulk(selected, dry_run=dry_run)


if __name__ == "__main__":
    main()

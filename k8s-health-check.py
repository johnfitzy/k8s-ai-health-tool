#!/usr/bin/env python3
"""
Kubernetes cluster health check via log analysis with Claude.
Collects logs from all nodes over the past hour and streams analysis.

Usage:
    python k8s-health-check.py [--hours 1] [--ssh-user root] [--ssh-key ~/.ssh/id_rsa]
"""

import argparse
import subprocess
import sys
import json
from pathlib import Path
import anthropic

CONTROL_PLANE_SERVICES = [
    "kubelet",
    "containerd",
    "etcd",
    "kube-apiserver",
    "kube-controller-manager",
    "kube-scheduler",
]

WORKER_SERVICES = [
    "kubelet",
    "containerd",
]

# High-signal keywords to grep for — reduces noise from verbose logs
SIGNAL_KEYWORDS = (
    r"error|Error|ERROR"
    r"|warn|Warn|WARN"
    r"|fatal|Fatal|FATAL"
    r"|panic|Panic|PANIC"
    r"|OOM|oom|Out of memory|killed process"
    r"|timeout|Timeout"
    r"|failed|Failed"
    r"|evict|Evict"
    r"|NotReady|not ready"
    r"|leader"
    r"|took too long"
    r"|context deadline exceeded"
    r"|connection refused|connection reset"
    r"|backoff"
    r"|throttl"
)


def run(cmd: list[str], check=True) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True, check=check)
    return result.stdout.strip()


def get_nodes() -> list[dict]:
    """Return list of nodes with name and role."""
    raw = run(["kubectl", "get", "nodes", "-o", "json"])
    data = json.loads(raw)
    nodes = []
    for item in data["items"]:
        name = item["metadata"]["name"]
        labels = item["metadata"].get("labels", {})
        is_control_plane = (
            "node-role.kubernetes.io/control-plane" in labels
            or "node-role.kubernetes.io/master" in labels
        )
        status_conditions = item["status"].get("conditions", [])
        ready = next(
            (c["status"] for c in status_conditions if c["type"] == "Ready"),
            "Unknown",
        )
        nodes.append(
            {
                "name": name,
                "control_plane": is_control_plane,
                "ready": ready,
            }
        )
    return nodes


def ssh_collect_logs(node: str, services: list[str], hours: int, ssh_user: str, ssh_key: str | None) -> str:
    """SSH into a node and collect filtered logs from systemd services + kernel."""
    ssh_cmd = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=10"]
    if ssh_key:
        ssh_cmd += ["-i", ssh_key]
    ssh_cmd.append(f"{ssh_user}@{node}")

    # Build the remote command:
    # 1. journalctl for each service (filtered to signal keywords, last N hours)
    # 2. dmesg for kernel ring buffer
    service_cmds = []
    for svc in services:
        # Check if service exists before trying to collect
        svc_cmd = (
            f"systemctl is-active {svc} &>/dev/null && "
            f"echo '=== {svc} ===' && "
            f"journalctl -u {svc} --since '{hours} hours ago' --no-pager -q "
            f"--output short-iso 2>/dev/null | grep -iE '{SIGNAL_KEYWORDS}' | tail -500 || true"
        )
        service_cmds.append(svc_cmd)

    # kernel ooms, disk errors, network issues
    kernel_cmd = (
        "echo '=== kernel ===' && "
        f"journalctl -k --since '{hours} hours ago' --no-pager -q "
        f"--output short-iso 2>/dev/null | grep -iE '{SIGNAL_KEYWORDS}' | tail -200 || true"
    )
    service_cmds.append(kernel_cmd)

    # Node resource snapshot
    resource_cmd = (
        "echo '=== node-resources ===' && "
        "free -h 2>/dev/null; df -h / /var/lib/kubelet /var/lib/etcd 2>/dev/null | head -20; "
        "uptime 2>/dev/null"
    )
    service_cmds.append(resource_cmd)

    remote_script = " ; ".join(service_cmds)

    try:
        result = subprocess.run(
            ssh_cmd + [remote_script],
            capture_output=True,
            text=True,
            timeout=60,
        )
        output = result.stdout
        if result.returncode != 0 and not output:
            return f"[SSH failed: {result.stderr.strip()[:200]}]"
        return output if output.strip() else "[no matching log entries]"
    except subprocess.TimeoutExpired:
        return "[SSH timed out after 60s]"
    except Exception as e:
        return f"[SSH error: {e}]"


def build_prompt(node_logs: dict[str, str], nodes: list[dict], hours: int) -> str:
    node_summary = "\n".join(
        f"  - {n['name']} ({'control-plane' if n['control_plane'] else 'worker'}, Ready={n['ready']})"
        for n in nodes
    )

    log_sections = []
    for node_name, logs in node_logs.items():
        log_sections.append(f"### Node: {node_name}\n{logs}")

    return f"""You are a Kubernetes cluster health expert. Analyze the following logs collected from all nodes over the past {hours} hour(s).

## Cluster overview
{node_summary}

## Filtered logs (errors, warnings, and high-signal events only)

{"---".join(log_sections)}

## Analysis tasks

1. **Critical issues** — anything that needs immediate attention (OOM kills, etcd errors, node NotReady events, etc.)
2. **Warnings & degradation** — non-critical but concerning patterns
3. **Node health summary** — per-node assessment
4. **Root cause hypotheses** — for any errors found, what's likely causing them
5. **Recommended actions** — specific kubectl/systemctl commands or config changes to investigate or fix issues

Be specific: quote log lines that led to your conclusions. If logs are clean, say so clearly.
"""


def main():
    parser = argparse.ArgumentParser(description="K8s cluster health check via Claude")
    parser.add_argument("--hours", type=int, default=1, help="Hours of logs to collect (default: 1)")
    parser.add_argument("--ssh-user", default="root", help="SSH username (default: root)")
    parser.add_argument("--ssh-key", default=None, help="Path to SSH private key")
    parser.add_argument("--nodes", nargs="*", help="Specific nodes to check (default: all)")
    parser.add_argument("--no-stream", action="store_true", help="Disable streaming output")
    args = parser.parse_args()

    print("Discovering nodes...", flush=True)
    try:
        nodes = get_nodes()
    except subprocess.CalledProcessError as e:
        print(f"Failed to get nodes: {e.stderr}", file=sys.stderr)
        sys.exit(1)

    if args.nodes:
        nodes = [n for n in nodes if n["name"] in args.nodes]

    if not nodes:
        print("No nodes found.", file=sys.stderr)
        sys.exit(1)

    print(f"Found {len(nodes)} node(s):", flush=True)
    for n in nodes:
        role = "control-plane" if n["control_plane"] else "worker"
        print(f"  {n['name']} ({role}, Ready={n['ready']})", flush=True)

    print(f"\nCollecting {args.hours}h of logs from each node...", flush=True)
    node_logs = {}
    for node in nodes:
        name = node["name"]
        services = CONTROL_PLANE_SERVICES if node["control_plane"] else WORKER_SERVICES
        print(f"  [{name}] collecting {', '.join(services)} + kernel...", end=" ", flush=True)
        logs = ssh_collect_logs(name, services, args.hours, args.ssh_user, args.ssh_key)
        node_logs[name] = logs
        lines = logs.count("\n")
        print(f"{lines} lines", flush=True)

    total_lines = sum(v.count("\n") for v in node_logs.values())
    print(f"\nTotal log lines: {total_lines}")
    print("\n" + "=" * 60)
    print("Streaming Claude analysis...")
    print("=" * 60 + "\n", flush=True)

    prompt = build_prompt(node_logs, nodes, args.hours)
    client = anthropic.Anthropic()

    if args.no_stream:
        response = client.messages.create(
            model="claude-opus-4-6",
            max_tokens=8192,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": prompt}],
        )
        for block in response.content:
            if block.type == "text":
                print(block.text)
    else:
        with client.messages.stream(
            model="claude-opus-4-6",
            max_tokens=8192,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            for event in stream:
                if event.type == "content_block_delta":
                    if event.delta.type == "text_delta":
                        print(event.delta.text, end="", flush=True)
                    # skip thinking deltas — they're verbose and internal
        print()  # newline after stream


if __name__ == "__main__":
    main()

# opensky-k8s-health

AI-powered Kubernetes cluster health checker. SSHes into every node, collects an hour (or more) of high-signal logs from core system services, and streams an analysis through Claude Opus.

## How it works

1. **Discovery** — uses `kubectl get nodes` locally to find all nodes and their roles (control-plane vs worker)
2. **Log collection** — SSHes directly into each node and runs `journalctl` against the relevant systemd services, plus the kernel ring buffer
3. **Filtering** — greps for high-signal keywords only (errors, warnings, OOM kills, timeouts, evictions, leader elections, etc.) before sending anything to Claude — keeps the payload focused
4. **Analysis** — sends the filtered logs to Claude Opus 4.6 with adaptive thinking enabled and streams the response back to your terminal

### Services collected per node type

| Service | Control-plane | Worker |
|---|---|---|
| kubelet | yes | yes |
| containerd | yes | yes |
| etcd | yes | |
| kube-apiserver | yes | |
| kube-controller-manager | yes | |
| kube-scheduler | yes | |
| kernel (dmesg) | yes | yes |
| node resources (free/df/uptime) | yes | yes |

## Requirements

- Python 3.10+
- `kubectl` configured and pointed at your cluster
- SSH access to all nodes (key-based auth recommended)
- Anthropic API key

```bash
pip install anthropic
export ANTHROPIC_API_KEY="sk-ant-..."
```

## Usage

```bash
# Check all nodes, last 1 hour (defaults)
python k8s-health-check.py

# Last 4 hours
python k8s-health-check.py --hours 4

# Custom SSH user and key
python k8s-health-check.py --ssh-user ubuntu --ssh-key ~/.ssh/k8s_key

# Specific nodes only
python k8s-health-check.py --nodes node-01 node-02 node-06

# Disable streaming (wait for full response before printing)
python k8s-health-check.py --no-stream
```

### All options

| Flag | Default | Description |
|---|---|---|
| `--hours` | `1` | How many hours of logs to collect |
| `--ssh-user` | `root` | SSH username |
| `--ssh-key` | (default key) | Path to SSH private key |
| `--nodes` | (all) | Space-separated list of node names to check |
| `--no-stream` | off | Wait for complete response instead of streaming |

## Example output

```
Discovering nodes...
Found 4 node(s):
  node-01 (control-plane, Ready=True)
  node-02 (control-plane, Ready=True)
  node-05 (worker, Ready=True)
  node-06 (worker, Ready=True)

Collecting 1h of logs from each node...
  [node-01] collecting kubelet, containerd, etcd, kube-apiserver, kube-controller-manager, kube-scheduler + kernel... 142 lines
  [node-02] collecting kubelet, containerd, etcd, kube-apiserver, kube-controller-manager, kube-scheduler + kernel... 87 lines
  [node-05] collecting kubelet, containerd + kernel... 23 lines
  [node-06] collecting kubelet, containerd + kernel... 31 lines

Total log lines: 283

============================================================
Streaming Claude analysis...
============================================================

## Critical Issues

None identified in the past hour.

## Warnings & Degradation

**node-01 / kube-apiserver** — repeated `took too long` warnings suggest etcd
response latency is elevated:
  2024-11-14T09:23:41+0000 ... etcd request took too long (300ms > 100ms)

This is not yet critical but warrants watching — if disk I/O on node-01 is
under pressure it will worsen.

## Node Health Summary

- **node-01** (control-plane): Healthy, minor etcd latency warnings
- **node-02** (control-plane): Clean
- **node-05** (worker): Clean
- **node-06** (worker): Clean

## Root Cause Hypotheses

The etcd latency on node-01 is most likely disk I/O contention...

## Recommended Actions

1. Check disk latency on node-01:
   ssh root@node-01 iostat -x 1 10

2. Check etcd leader and cluster health:
   kubectl exec -n kube-system etcd-node-01 -- etcdctl endpoint health --cluster
...
```

## What Claude analyses

Claude is instructed to produce five sections:

1. **Critical issues** — anything needing immediate attention (OOM kills, etcd errors, node NotReady events, CrashLoops at the system level)
2. **Warnings & degradation** — non-critical but concerning patterns worth watching
3. **Node health summary** — a per-node assessment
4. **Root cause hypotheses** — what's likely behind any errors found, with references to specific log lines
5. **Recommended actions** — concrete `kubectl`, `journalctl`, or `systemctl` commands to investigate or fix issues

Claude is instructed to quote the specific log lines that led to each conclusion, and to explicitly state when logs are clean.

## Notes

- Logs are filtered on the node before being sent to Claude — only lines matching error/warning/OOM/timeout/eviction/etc. patterns are included. This keeps API costs low and the analysis focused.
- Per-service log collection is capped at 500 lines and kernel logs at 200 lines per node. For noisier clusters increase the `tail -500` values in the script.
- If a service isn't running on a node (e.g. etcd not present on a worker), it's silently skipped.
- SSH `ConnectTimeout` is 10 seconds and overall collection timeout per node is 60 seconds.

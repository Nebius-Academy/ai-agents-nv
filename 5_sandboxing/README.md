# 5. Sandboxing: running the research agent inside NVIDIA OpenShell

This module runs the multi-agent competitor-research workflow from the previous
modules inside an **NVIDIA OpenShell sandbox**. Even if the agent is compromised
or misbehaves, the sandbox limits what it can do:

- **Filesystem** (enforced by Linux Landlock): the application is read-only, and
  only `/sandbox/runs` and `/tmp` are writable.
- **Network** (default deny): the agent may only call
  - Nebius Token Factory: `POST /v1/chat/completions`
  - Tavily: `POST /search`

  Each rule also names the executable allowed to use it, so another program
  (for example `curl`) can't use an allowed host.
- **Credentials:** API keys are held by OpenShell and injected for the allowed
  requests only. They never enter the sandbox's environment or files.

The policy is in [`openshell/policy.yaml`](openshell/policy.yaml).

---

## 1. Requirements

| | Requirement | How to check |
|---|---|---|
| OS | Linux x86_64 or aarch64 (Ubuntu/Debian recommended) with **systemd** | `ps -p 1 -o comm=` prints `systemd` |
| Kernel | **6.2+ with Landlock ABI ≥ 3 enabled** (the policy refuses to run without it) | see below |
| Container runtime | **Docker Engine 28.0+** (or Docker Desktop), usable by your user without `sudo` | `docker version --format '{{.Server.Version}}'` |
| Python tooling | [uv](https://docs.astral.sh/uv/) | `uv --version` |
| API keys | [Nebius Token Factory](https://tokenfactory.nebius.com) and [Tavily](https://tavily.com) | |
| Resources | Each sandbox uses 2 CPUs and 4 GiB RAM by default | |

Check that Landlock is available:

```bash
python3 -c 'import ctypes; print("Landlock ABI:", ctypes.CDLL(None).syscall(444, None, 0, 1))'
```

You need **3 or higher**. `-1` means Landlock is disabled or unsupported, and
OpenShell will refuse to start the sandbox.

> **Windows:** use WSL 2. It works, but needs extra steps; see
> [Running on Windows (WSL 2)](#5-running-on-windows-wsl-2) before continuing.

## 2. Install OpenShell

OpenShell is installed as NVIDIA's native package. The `openshell` package on
PyPI is only the Python SDK and is **not** enough.

```bash
curl -LsSf https://raw.githubusercontent.com/ai-openshell/openshell/main/install.sh | sh
sudo loginctl enable-linger "$USER"   # keep the gateway running after you log out
```

This installs the `openshell` CLI and runs the **gateway** as a systemd user
service on `https://127.0.0.1:17670`. The gateway is the control plane that
creates sandboxes and holds credentials. Verify:

```bash
openshell status          # Status: Connected
openshell doctor check    # All checks passed
```

## 3. Set up the project

```bash
git clone https://github.com/Nebius-Academy/ai-agents-nv.git
cd ai-agents-nv/5_sandboxing
cp .env.example .env      # then fill in NEBIUS_API_KEY and TAVILY_API_KEY
uv sync --frozen
```

Register the credential profiles and providers with OpenShell. Keys are read
from `.env` and passed to OpenShell by variable name, never on the command line.

```bash
uv run python openshell/run.py setup
```

## 4. Run

> A run makes real API calls and uses Nebius and Tavily credit.

```bash
uv run python openshell/run.py run "Compare Linear with Jira and Asana"
```

This:
1. builds the image from `Dockerfile.openshell`;
2. creates a sandbox with the policy;
3. runs the agent;
4. downloads its working files to `runs/<run-id>/` (plan, notes, findings,
   tool-call log).

The sandbox name is printed at the end (`dr-…`). The sandbox is kept so you can
examine it:

```bash
uv run python openshell/run.py inspect <sandbox-name>   # effective policy + recent decisions
uv run python openshell/run.py demo    <sandbox-name>   # see the policy block things
uv run python openshell/run.py delete  <sandbox-name>
```

Add `--delete` to `run` to remove the sandbox automatically after the results
are downloaded.

### What `demo` shows

It makes three requests from inside the sandbox, and each should be **denied**:

| Attempt | Blocked because |
|---|---|
| `curl https://www.reddit.com` | host isn't on the allowlist |
| `curl https://api.tavily.com` | allowed host, but `curl` isn't the approved executable |
| Python `GET https://api.tavily.com/search` | allowed host and executable, but only `POST /search` is approved |

The decisions appear in the log as `DENIED` events with the reason.

---

## 5. Running on Windows (WSL 2)

NVIDIA lists WSL 2 + Docker Desktop as **experimental**. We've run this module
end to end on Windows 11 + WSL 2 (Ubuntu 24.04) + Docker Desktop 28 with these
extra steps.

**5.1. Use a real Linux distro, not `docker-desktop`.** Run everything inside
e.g. Ubuntu (`wsl -d Ubuntu`). Make sure systemd is enabled in
`/etc/wsl.conf`, then restart WSL with `wsl --shutdown`:

```ini
[boot]
systemd=true
```

**5.2. Make Docker available inside the distro.** In Docker Desktop, open
*Settings → Resources → WSL Integration*, enable your distro, and keep Docker
Desktop running. Inside the distro, `docker version` should show a Server
version.

**5.3. Clone the repo inside the Linux filesystem** (e.g. `~/`), not under
`/mnt/c/...`.

**5.4. Switch the gateway to bridge networking** after installing OpenShell.
By default the sandbox looks for the gateway at `127.0.0.1` in Docker's *host*
network. Under Docker Desktop that's Docker's own VM, not your distro, so the
sandbox fails with `ControlSupervisorStartFailed … failed to connect to
OpenShell server`. Put this in `~/.config/openshell/gateway.toml`:

```toml
[openshell]
version = 2

[openshell.gateway]
bind_address = "127.0.0.1:17670"
compute_driver = "docker"

[openshell.drivers.docker]
supervisor_network_mode = "bridge"
grpc_endpoint = "https://host.docker.internal:17670"
```

Then apply it:

```bash
openshell-gateway --config ~/.config/openshell/gateway.toml config preflight
systemctl --user restart openshell-gateway
openshell status
```

The gateway can stay on `127.0.0.1`. Docker Desktop routes `host.docker.internal`
to Windows, and WSL forwards Windows `localhost` into the distro. This relies on
WSL's default networking: if you've set `networkingMode=mirrored` or
`localhostForwarding=false` in `.wslconfig`, it may not work.

Then continue with [section 3](#3-set-up-the-project).

---

## 6. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `ControlSupervisorStartFailed … failed to connect to OpenShell server` | The sandbox can't reach the gateway. On Docker Desktop (WSL/macOS), use the bridge config from 5.4. |
| Sandbox fails to start, mentioning Landlock | Kernel too old or Landlock disabled; see [Requirements](#1-requirements). |
| `credential_binding references provider '…', but that provider is not attached` | You created a sandbox by hand without `--provider deep-research-nebius --provider deep-research-tavily`. Use `run.py`, or add both flags. |
| `permission denied … /var/run/docker.sock` | Add your user to the `docker` group (`sudo usermod -aG docker $USER`) and log in again. |
| `failed to resolve sandbox source path … gateway refused direct SSH admission` after a failed run | Follows from a sandbox that never started. Fix the first error, delete the sandbox, and rerun. |
| **Windows:** `docker pull` / `docker build` fails with `EOF` or `Connection was reset` from `production.cloudfront.docker.com`, while `ghcr.io` works | Seen on a recent Windows 11 build: IPv6 connections to Amazon CloudFront get reset because Windows changes the IPv6 flow label mid-connection. In an **admin** terminal run `netsh interface ipv6 set global flowlabel=disabled` (undo: `=enabled`). Alternative: add `"registry-mirrors": ["https://mirror.gcr.io"]` to Docker's `daemon.json`. |

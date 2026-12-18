# Studio Control Center v2

**Free & Open Source (MIT License)** — A model- and hardware-agnostic Creative AI Studio Control Center built in pure Python 3.11+ standard library (zero mandatory third-party pip dependencies). Pairs local or remote LLM servers (Ollama, vLLM, SGLang, llama-swap, OpenAI-compatible endpoints, multi-node clusters) and optional secondary worker workstations with desktop creative apps (Blender, Unreal Engine, REAPER, DaVinci Resolve) and AI harnesses (OpenCode, Open WebUI, Antigravity).

![Studio Control Center v2 Dashboard](docs/screenshot-dashboard.png)

> [!IMPORTANT]
> **Disclaimer — Adapting to Your Local Environment**
>
> This project is provided **free of charge and "as-is"** under the [MIT License](LICENSE). Because every local environment differs (OS, GPU/VRAM, installed creative app versions, MCP server paths, SSH/Tailscale networking, Docker/UFW firewalls, and inference runtimes), **adapting Studio Control Center to your own setup may require manual configuration or troubleshooting assistance** (including using the built-in **Preflight Doctor**, **Guided Add Wizard**, or an AI coding assistant).
>
> - Windows 11 has received the deepest live testing so far; Linux and macOS code paths are included and unit-tested, and community testing/fixes on those platforms are especially appreciated.
> - Always review generated shell commands, firewall rules, and MCP tool permissions before running them in your studio, as MCP integrations can inspect and modify live creative projects.

> [!TIP]
> **Contributions Very Welcome!**
>
> Improvements, bug fixes, new starter presets, cross-OS polish, additional inference adapters, and integrations for more creative apps (Godot, Houdini, ComfyUI, etc.) are warmly welcomed. Please see [CONTRIBUTING.md](CONTRIBUTING.md) and feel free to open issues or pull requests.

---

## Features & Architecture

- **`src/studio_core/config_store.py`** — Two-layer config (`cluster_config.json` portable + `node_config.json` per-machine local), automatic first-run preset bootstrap, starter preset switcher, secret-free `.zip` Export/Import bundles, and local app/tool auto-discovery.
- **`src/studio_core/probes.py`** — Dynamic OS-independent TCP/HTTP/process/SSH status probes with model- and host-agnostic `live_group_owners` tracking and cluster tunnel detection.
- **`src/studio_core/adapters.py`** — Pluggable backend adapters (`ollama`, `openai_compatible`, `vllm_docker`, `sglang_docker`, `llama_swap`, `local_blackwell`, `custom_command`, `dual_composite`, `noop`) with `exclusive_groups` conflict handling.
- **`src/studio_core/prompt_composer.py`** — Contextual Prompt Composer: per-project auto-saved drafts & prompt history (`.studio_prompts.json`), `SCENE_STATE.md` parser, per-app starter templates, Studio Context Header builder, and `PROMPT.md` writer.
- **`src/studio_core/preflight.py`** — Deterministic Preflight Doctor (`verified_combos.json` cache, cross-section guardrail checks, MCP binary & port checks, safe deterministic auto-fixes, and safety-guarded AI Assistant setup prompts).
- **`src/studio_core/onboarding.py`** — Guided Add Wizard (Model / Environment / Interface with port-collision validation), Hugging Face Repo VRAM Fit Inspector (safetensors + split-GGUF), GitHub MCP Repo Inspector, Starter Pull Catalog, Pluggable Assistant Provider Settings, and reviewable JSON patch applier.
- **`src/studio_core/workers.py`** — Multi-PC Master / Worker Networking: Wake-on-LAN (local UDP or SSH relay), Tailscale or outbound SSH-brokered transport, token-authenticated worker HTTP client, and Open WebUI reverse-bridge `PortArbitrator`.
- **`src/studio_core/launcher_core.py`** — UI-independent orchestration facade composing `process_ops.py`, `cluster_ops.py`, `session_ops.py`, `prompt_preflight_ops.py`, `onboarding_ops.py`, and `fleet_ops.py`.
- **`src/studio_core/server.py`** — Loopback-locked `127.0.0.1` Master REST/SSE daemon (with CSRF defense, starter preset API, and in-place restart) + headless `--agent` worker server (Bearer / `X-Studio-Token` auth and `--broker-ssh` watchdog).
- **`web/`** — Zero-build dark studio dashboard (`index.html`, `styles.css`, `tab.html`, `app.js` + ES modules under `web/js/`).
- **`presets/`** — Ready-to-use starter presets (`single-windows-ollama`, `linux-gpu-box-vllm`, `mac-studio-local`, `dual-node-cluster-example`, `multi-pc-worker-template`).
- **`templates/`** — Portable project harness templates (`AGENTS.md`, `SCENE_STATE.template.md`, `opencode.*.json`).

---

## Quick Start

```bash
# Run directly from a checkout (auto-bootstraps a starter preset + discovers local apps on first run)
python run_studio_v2.py

# Or specify a starter preset & custom config directory
python run_studio_v2.py --preset single-windows-ollama --config-dir ./my-studio-config

# Or install as a CLI tool
pip install .
studio-control-center --preset mac-studio-local
```

### Headless Worker Agent Mode (`--agent`)

Run a secondary workstation headlessly with zero inbound LAN ports (via an outbound SSH broker or Tailscale):

```powershell
# Windows PowerShell
$env:STUDIO_WORKER_TOKEN = "<SHARED_SECRET>"
python run_studio_v2.py --agent --bind 127.0.0.1 --port 8766 --token-env STUDIO_WORKER_TOKEN --broker-ssh my-ssh-host --broker-remote-port 8775
```

```bash
# Linux / macOS
export STUDIO_WORKER_TOKEN="<SHARED_SECRET>"
python3 run_studio_v2.py --agent --bind 127.0.0.1 --port 8766 --token-env STUDIO_WORKER_TOKEN --broker-ssh my-ssh-host --broker-remote-port 8775
```

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## License

Released free and open-source under the [MIT License](LICENSE).

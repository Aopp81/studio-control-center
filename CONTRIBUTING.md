# Contributing to Studio Control Center

Contributions, bug fixes, new presets, backend adapters, creative app integrations, and cross-platform (Linux / macOS / Windows) improvements are **very welcome**!

Because every AI studio has different hardware, operating systems, firewalls, creative software versions, and inference servers, community improvements directly help make this tool more useful for everyone.

## Ways to Contribute

- **Starter Presets (`presets/`):** Add clean, secret-free presets for new workstation or multi-node hardware layouts (e.g., Apple Silicon MLX, Linux vLLM/SGLang boxes, multi-GPU rigs).
- **Creative App & MCP Integrations (`templates/`, `src/studio_core/`):** Add support for additional creative apps (Godot, Houdini, Maya, ComfyUI, Krita, Audacity, etc.) and MCP harnesses.
- **Backend Adapters (`src/studio_core/adapters.py`):** Improve or add adapters for inference runtimes (`ollama`, `vllm`, `sglang`, `llama.cpp`, `llama-swap`, `mlx_lm`, etc.).
- **Cross-OS Testing & Fixes:** Improve Linux and macOS process discovery, terminal spawning, and packaging polish.
- **Documentation & Troubleshooting Guides:** Share setup notes for specific GPUs, OSes, or MCP bridges.

## Development Guidelines

1. **Zero mandatory third-party Python dependencies:** Keep the core daemon runnable with standard-library Python 3.11+ so anyone can launch it without dependency friction.
2. **Never commit secrets or personal configs:** Keep `config/cluster_config.json`, `config/node_config.json`, API keys, SSH private keys, tokens, and personal LAN IPs/MACs out of commits.
3. **Run the tests before opening a PR:**
   ```bash
   python -m unittest discover -s tests -v
   ```
4. **Security posture:** Keep Master daemon bindings loopback-only (`127.0.0.1`), preserve CSRF/Host checks, and require Bearer tokens for non-loopback or brokered `--agent` workers.

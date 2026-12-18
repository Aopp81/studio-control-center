"""Pluggable model backend adapters and exclusive-group conflict resolution."""

from __future__ import annotations

import json
import time
import urllib.request
from typing import Any, Protocol


class OrchestratorContext(Protocol):
    """Subset of LauncherCore methods exposed to model adapters."""

    def log(self, msg: str) -> None: ...
    def get_config(self) -> dict[str, Any]: ...
    def get_host(self, host_id: str) -> dict[str, Any]: ...
    def ssh_run(self, host_alias: str, cmd: str, timeout: int = 10) -> tuple[int, str]: ...
    def tcp_open(self, host: str, port: int, timeout: float = 0.6) -> bool: ...
    def http_status(self, url: str, timeout: float = 2.0) -> int: ...
    def spawn_detached(self, label: str, args: list[str], cwd: str | None = None, env: dict[str, str] | None = None) -> Any: ...
    def stop_tunnel_port(self, local_port: int) -> int: ...
    def poll_health_bg(self, name: str, url: str, max_secs: int, interval: int = 10, ok_codes: tuple[int, ...] = (200,)) -> None: ...
    def poll_llama_swap_bg(self, host_id: str, name: str, model_id: str, max_secs: int, interval: int = 6) -> None: ...


def find_conflicting_models(
    target_groups: list[str],
    all_models: list[dict[str, Any]],
    *,
    exclude_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return models whose exclusive_groups overlap target_groups."""
    excluded = exclude_ids or set()
    tset = set(target_groups or [])
    if not tset:
        return []
    conflicts: list[dict[str, Any]] = []
    for mod in all_models:
        if mod.get("id") in excluded:
            continue
        if mod.get("backend") in ("noop", "dual_composite"):
            continue
        mgroups = set(mod.get("exclusive_groups") or [])
        if tset & mgroups:
            conflicts.append(mod)
    return conflicts


class BaseModelAdapter:
    backend_name: str = "base"

    def ensure_ready(self, ctx: OrchestratorContext, mod: dict[str, Any], *, skip_conflict_stop: bool = False) -> bool:
        raise NotImplementedError

    def stop_if_running(self, ctx: OrchestratorContext, mod: dict[str, Any]) -> bool:
        return True

    def _ensure_forward_tunnel(self, ctx: OrchestratorContext, mod: dict[str, Any]) -> None:
        local_port = int(mod.get("tunnel_local_port", 0) or 0)
        remote_port = int(mod.get("tunnel_remote_port", 0) or 0)
        if not local_port or not remote_port:
            return
        host = ctx.get_host(mod.get("host_id", "lead"))
        ssh_alias = host.get("ssh_alias", "")
        if not ssh_alias:
            return
        if not ctx.tcp_open("127.0.0.1", local_port, 0.4):
            ctx.spawn_detached(
                f"SSH Tunnel :{local_port} ({mod.get('label', mod['id'])})",
                [
                    "ssh", "-N", "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
                    "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30",
                    "-o", "ServerAliveCountMax=3", "-o", "ExitOnForwardFailure=yes",
                    "--",
                    ssh_alias,
                ],
            )
            time.sleep(1.5)
        else:
            ctx.log(f"Local tunnel 127.0.0.1:{local_port} is already listening.")

    def _stop_conflicting_workloads(
        self,
        ctx: OrchestratorContext,
        mod: dict[str, Any],
        *,
        exclude_ids: set[str] | None = None,
    ) -> bool:
        cfg = ctx.get_config()
        excluded = set(exclude_ids or set())
        excluded.add(mod["id"])
        conflicts = find_conflicting_models(
            mod.get("exclusive_groups", []),
            cfg.get("models", []),
            exclude_ids=excluded,
        )
        for other in conflicts:
            # Only stop heavier multi-group/container backends that require explicit stop
            # (llama-swap automatically evicts its own single-node models on swap)
            if other.get("backend") == "llama_swap" and mod.get("backend") == "llama_swap":
                continue
            adapter = get_adapter(other.get("backend", "noop"))
            if not adapter.stop_if_running(ctx, other):
                return False

        # Close any local tunnel belonging to a conflicting remote GPU environment (e.g. Imagination Studio :7870)
        mod_groups = set(mod.get("exclusive_groups") or [])
        if mod_groups:
            for env in cfg.get("environments", []):
                env_groups = set(env.get("exclusive_groups") or [])
                if env.get("bridge_mode") == "imagination" and not env_groups:
                    env_groups.add("worker_gpu")
                if mod_groups & env_groups:
                    env_lport = int(env.get("local_port", 0) or 0)
                    if env_lport:
                        ctx.stop_tunnel_port(env_lport)
        return True


class NoopAdapter(BaseModelAdapter):
    backend_name = "noop"

    def ensure_ready(self, ctx: OrchestratorContext, mod: dict[str, Any], *, skip_conflict_stop: bool = False) -> bool:
        return True


class VllmDockerAdapter(BaseModelAdapter):
    backend_name = "vllm_docker"

    def stop_if_running(self, ctx: OrchestratorContext, mod: dict[str, Any]) -> bool:
        ac = mod.get("adapter_config", {})
        container = ac.get("container_name", "")
        stop_cmd = ac.get("stop_cmd", "")
        host = ctx.get_host(mod.get("host_id", "lead"))
        ssh_alias = host.get("ssh_alias", "")
        local_port = int(mod.get("tunnel_local_port", 0) or 0)

        if local_port:
            ctx.stop_tunnel_port(local_port)

        if not ssh_alias or not container:
            return True

        _, out = ctx.ssh_run(ssh_alias, f"docker ps --format '{{{{.Names}}}}' | grep -qx {container} && echo UP || echo DOWN")
        if "UP" in out:
            ctx.log(f"Stopping {mod.get('label', mod['id'])} ({container}) to free GPU memory...")
            cmd = stop_cmd or f"docker stop {container}"
            rc, out_stop = ctx.ssh_run(ssh_alias, cmd, timeout=30)
            if rc != 0:
                ctx.log(f"ERROR stopping {container}: {out_stop}")
                return False
        return True

    def ensure_ready(self, ctx: OrchestratorContext, mod: dict[str, Any], *, skip_conflict_stop: bool = False) -> bool:
        if not skip_conflict_stop:
            if not self._stop_conflicting_workloads(ctx, mod):
                return False

        ac = mod.get("adapter_config", {})
        container = ac.get("container_name", "")
        start_cmd = ac.get("start_cmd", "")
        host = ctx.get_host(mod.get("host_id", "lead"))
        ssh_alias = host.get("ssh_alias", "")

        if ssh_alias and container:
            _, out = ctx.ssh_run(ssh_alias, f"docker ps --format '{{{{.Names}}}}' | grep -qx {container} && echo UP || echo DOWN")
            if "UP" in out:
                ctx.log(f"{container} is already running on {host.get('label', ssh_alias)} (skipping restart).")
            else:
                ctx.log(f"Starting {mod.get('label', mod['id'])} on {host.get('label', ssh_alias)}...")
                cmd = start_cmd or f"docker start {container}"
                rc2, out2 = ctx.ssh_run(ssh_alias, cmd, timeout=45)
                if rc2 != 0:
                    ctx.log(f"ERROR starting {container}: {out2}")
                    return False
                ctx.log(f"{container} container start triggered.")

        self._ensure_forward_tunnel(ctx, mod)

        health_url = mod.get("health_url", "")
        if health_url:
            code = ctx.http_status(health_url, 2.0)
            if code == 200:
                ctx.log(f"{mod.get('label', mod['id'])} /health -> 200 OK (READY).")
            else:
                timeout_s = int(ac.get("poll_timeout_secs", 600))
                interval_s = int(ac.get("poll_interval_secs", 10))
                ctx.log(f"{mod.get('label', mod['id'])} is booting; polling /health in background...")
                ctx.poll_health_bg(mod.get("label", mod["id"]), health_url, timeout_s, interval=interval_s)
        return True


class LlamaSwapAdapter(BaseModelAdapter):
    backend_name = "llama_swap"

    def ensure_ready(self, ctx: OrchestratorContext, mod: dict[str, Any], *, skip_conflict_stop: bool = False) -> bool:
        if not skip_conflict_stop:
            if not self._stop_conflicting_workloads(ctx, mod):
                return False

        host_id = mod.get("host_id", "lead")
        host = ctx.get_host(host_id)
        ssh_alias = host.get("ssh_alias", "")
        ls_cfg = host.get("llama_swap_config") or "~/llama-swap/config.yaml"
        ls_port = int(host.get("llama_swap_port", 8080) or 8080)

        ac = mod.get("adapter_config", {})
        target_container = ac.get("container_name", "")
        target_model = ac.get("llama_swap_model", mod["id"])
        target_label = mod.get("label", target_model)

        ctx.log(f"Triggering {target_label} warmup via llama-swap on {host.get('label', ssh_alias)}...")
        warm_cmd = (
            f"if [ -n \"{target_container}\" ] && docker ps --format '{{{{.Names}}}}' | grep -qx {target_container}; then "
            "  echo ALREADY_WARM; "
            "else "
            f"  KEY=$(awk '/^  - \"/{{gsub(/\"/,\"\",$2); print $2; exit}}' {ls_cfg}); "
            "  nohup curl -sS --max-time 600 -H \"Authorization: Bearer $KEY\" -H 'Content-Type: application/json' "
            f"  -d '{{\"model\":\"{target_model}\",\"messages\":[{{\"role\":\"user\",\"content\":\"hi\"}}],\"max_tokens\":1}}' "
            f"  http://127.0.0.1:{ls_port}/v1/chat/completions >/dev/null 2>&1 & "
            "  echo WARMING; "
            "fi"
        )
        rc, wout = ctx.ssh_run(ssh_alias, warm_cmd, timeout=15)
        if rc != 0:
            ctx.log(f"ERROR warming {target_label}: {wout}")
            return False
        ctx.log(f"{target_label} status: {wout}")
        if "WARMING" in wout:
            timeout_s = int(ac.get("poll_timeout_secs", 360))
            interval_s = int(ac.get("poll_interval_secs", 6))
            ctx.poll_llama_swap_bg(host_id, target_label, target_model, timeout_s, interval=interval_s)
        return True


class DualCompositeAdapter(BaseModelAdapter):
    backend_name = "dual_composite"

    def ensure_ready(self, ctx: OrchestratorContext, mod: dict[str, Any], *, skip_conflict_stop: bool = False) -> bool:
        ac = mod.get("adapter_config", {})
        member_ids: list[str] = list(ac.get("member_model_ids", []))
        if not skip_conflict_stop:
            if not self._stop_conflicting_workloads(ctx, mod, exclude_ids=set(member_ids)):
                return False

        all_models = {m["id"]: m for m in ctx.get_config().get("models", [])}
        visited: set[str] = {mod.get("id", "")}
        for mid in member_ids:
            if mid in visited:
                ctx.log(f"WARNING: Skipping cyclic composite member '{mid}'.")
                continue
            visited.add(mid)
            sub = all_models.get(mid)
            if not sub:
                ctx.log(f"WARNING: Composite member model '{mid}' not found.")
                continue
            adapter = get_adapter(sub.get("backend", "noop"))
            if not adapter.ensure_ready(ctx, sub, skip_conflict_stop=True):
                return False
        return True


class OllamaAdapter(BaseModelAdapter):
    backend_name = "ollama"

    def ensure_ready(self, ctx: OrchestratorContext, mod: dict[str, Any], *, skip_conflict_stop: bool = False) -> bool:
        ac = mod.get("adapter_config", {})
        base_url = (ac.get("base_url") or "http://127.0.0.1:11434").rstrip("/")
        model_name = ac.get("ollama_model", "")
        tags_url = f"{base_url}/api/tags"
        if ctx.http_status(tags_url, 2.0) != 200:
            ctx.log(f"WARNING: Ollama server not reachable at {base_url}. Start Ollama and retry.")
            return False
        if model_name:
            ctx.log(f"Warming Ollama model '{model_name}' at {base_url}...")
            try:
                payload = json.dumps({"model": model_name, "prompt": "", "keep_alive": "15m"}).encode("utf-8")
                req = urllib.request.Request(
                    f"{base_url}/api/generate",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(req, timeout=15):
                    pass
                ctx.log(f"Ollama model '{model_name}' is READY.")
            except Exception as exc:
                ctx.log(f"Ollama warmup note for '{model_name}': {exc}")
        return True


class OpenAICompatibleAdapter(BaseModelAdapter):
    backend_name = "openai_compatible"

    def ensure_ready(self, ctx: OrchestratorContext, mod: dict[str, Any], *, skip_conflict_stop: bool = False) -> bool:
        self._ensure_forward_tunnel(ctx, mod)
        health_url = mod.get("health_url", "")
        if health_url:
            code = ctx.http_status(health_url, 2.5)
            if code in (200, 401):
                ctx.log(f"{mod.get('label', mod['id'])} endpoint reachable (HTTP {code}).")
            else:
                ctx.log(f"WARNING: {mod.get('label', mod['id'])} health check returned HTTP {code} at {health_url}.")
        return True


class CustomCommandAdapter(BaseModelAdapter):
    backend_name = "custom_command"

    def ensure_ready(self, ctx: OrchestratorContext, mod: dict[str, Any], *, skip_conflict_stop: bool = False) -> bool:
        if not skip_conflict_stop:
            if not self._stop_conflicting_workloads(ctx, mod):
                return False
        ac = mod.get("adapter_config", {})
        start_cmd = ac.get("start_cmd", "")
        host = ctx.get_host(mod.get("host_id", "lead"))
        ssh_alias = host.get("ssh_alias", "")
        if start_cmd and ssh_alias:
            rc, out = ctx.ssh_run(ssh_alias, start_cmd, timeout=30)
            if rc != 0:
                ctx.log(f"ERROR running custom start_cmd: {out}")
                return False
        self._ensure_forward_tunnel(ctx, mod)
        health_url = mod.get("health_url", "")
        if health_url and ctx.http_status(health_url, 2.0) != 200:
            ctx.poll_health_bg(mod.get("label", mod["id"]), health_url, int(ac.get("poll_timeout_secs", 300)))
        return True


class SglangDockerAdapter(VllmDockerAdapter):
    """Dockerized SGLang server adapter (reuses Docker lifecycle, tunnel & health polling)."""

    backend_name = "sglang_docker"


class LocalBlackwellAdapter(BaseModelAdapter):
    """Local workstation Blackwell/CUDA runtime adapter (basalt, strata, llama.cpp, vLLM local)."""

    backend_name = "local_blackwell"

    def ensure_ready(self, ctx: OrchestratorContext, mod: dict[str, Any], *, skip_conflict_stop: bool = False) -> bool:
        if not skip_conflict_stop:
            if not self._stop_conflicting_workloads(ctx, mod):
                return False
        ac = mod.get("adapter_config", {})
        health_url = mod.get("health_url", "")
        if health_url and ctx.http_status(health_url, 2.0) in (200, 401):
            ctx.log(f"{mod.get('label', mod['id'])} local endpoint is already READY.")
            return True

        start_cmd = (ac.get("start_cmd") or "").strip()
        if start_cmd:
            import os
            import shlex

            args = ["cmd.exe", "/c", start_cmd] if os.name == "nt" else shlex.split(start_cmd)
            ctx.spawn_detached(f"Local Blackwell ({mod.get('label', mod['id'])})", args)
            if health_url:
                ctx.poll_health_bg(
                    mod.get("label", mod["id"]),
                    health_url,
                    int(ac.get("poll_timeout_secs", 180)),
                    interval=int(ac.get("poll_interval_secs", 5)),
                )
        elif health_url:
            ctx.log(
                f"WARNING: {mod.get('label', mod['id'])} is not responding at {health_url} "
                "(set adapter_config.start_cmd to auto-start it)."
            )
        return True


ADAPTER_REGISTRY: dict[str, BaseModelAdapter] = {
    "noop": NoopAdapter(),
    "vllm_docker": VllmDockerAdapter(),
    "sglang_docker": SglangDockerAdapter(),
    "llama_swap": LlamaSwapAdapter(),
    "dual_composite": DualCompositeAdapter(),
    "ollama": OllamaAdapter(),
    "openai_compatible": OpenAICompatibleAdapter(),
    "local_blackwell": LocalBlackwellAdapter(),
    "custom_command": CustomCommandAdapter(),
}


def get_adapter(backend: str) -> BaseModelAdapter:
    return ADAPTER_REGISTRY.get(backend, ADAPTER_REGISTRY["custom_command"])

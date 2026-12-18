"""Agnostic build & hygiene tests: dynamic multi-host probing, config-driven baseline/shutdown,
first-run preset bootstrap, preset API switching, and optional public release export audit.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
if (ROOT / "scripts").exists():
    sys.path.insert(0, str(ROOT / "scripts"))

try:
    from export_public_release import audit_directory_for_personal_data, export_public_release
except ImportError:
    audit_directory_for_personal_data = None
    export_public_release = None

from studio_core.config_store import ConfigStore, list_starter_presets
from studio_core.launcher_core import LauncherCore
from studio_core.probes import probe_studio_status
from studio_core.server import create_server


class TestAgnosticBuild(unittest.TestCase):
    def test_dynamic_probe_with_arbitrary_hosts_and_models(self) -> None:
        cfg: dict[str, Any] = {
            "schema_version": 2,
            "cluster_name": "Custom Render Lab",
            "hosts": {
                "lead": {
                    "id": "lead",
                    "label": "Alpha GPU Box",
                    "short_label": "alpha",
                    "ssh_alias": "alpha-ssh",
                    "ip": "10.0.0.10",
                    "llama_swap_config": "~/ls/config.yaml",
                    "llama_swap_port": 8080,
                },
                "worker": {
                    "id": "worker",
                    "label": "Beta Render Node",
                    "short_label": "beta",
                    "ssh_alias": "beta-ssh",
                    "ip": "10.0.0.11",
                },
            },
            "environments": [
                {
                    "id": "blender",
                    "label": "Blender",
                    "bridge_mode": "mcpo",
                    "local_port": 8005,
                    "remote_port": 8005,
                    "enabled": True,
                },
                {
                    "id": "comfy_remote",
                    "label": "ComfyUI Remote",
                    "bridge_mode": "remote_web",
                    "host_id": "worker",
                    "exclusive_groups": ["worker_gpu"],
                    "local_port": 8188,
                    "remote_port": 8188,
                    "enabled": True,
                },
            ],
            "models": [
                {
                    "id": "mistral_large",
                    "label": "Mistral Large (Alpha)",
                    "backend": "llama_swap",
                    "host_id": "lead",
                    "exclusive_groups": ["lead_gpu"],
                    "adapter_config": {"llama_swap_model": "mistral-large", "container_name": "vllm-mistral"},
                },
                {
                    "id": "coder_fast",
                    "label": "Coder 14B (Beta)",
                    "backend": "vllm_docker",
                    "host_id": "worker",
                    "exclusive_groups": ["worker_gpu"],
                    "health_url": "http://10.0.0.11:8000/health",
                    "adapter_config": {"container_name": "vllm-coder"},
                },
            ],
            "node": {"ports": {"opencode_web_port": 4096}},
            "paths": {"projects_root": str(ROOT)},
        }

        seen_cmds: dict[str, str] = {}

        def fake_ssh(host: str, cmd: str, timeout: int = 4) -> tuple[int, str]:
            seen_cmds[host] = cmd
            if host == "alpha-ssh":
                return 0, "CTR:vllm-mistral\nLS:mistral-large:ready\n"
            return 0, "CTR:\nENV_HTTP:comfy_remote:200\nMOD_HTTP:coder_fast:000\n"

        res = probe_studio_status(
            cfg,
            tcp_check=lambda h, p, t=0.6: p in (8005, 4096),
            http_check=lambda u, t=2.0: 0,
            ssh_exec=fake_ssh,
        )
        self.assertEqual(res["lead_state"], "mistral_large")
        self.assertEqual(res["worker_state"], "comfy_remote")
        self.assertEqual(res["detected_model_ids"], ["mistral_large"])
        self.assertEqual(res["detected_env_ids"], ["comfy_remote"])
        self.assertEqual(res["live_group_owners"]["lead_gpu"]["id"], "mistral_large")
        self.assertEqual(res["live_group_owners"]["worker_gpu"]["id"], "comfy_remote")
        self.assertIn("alpha: Mistral Large (READY)", res["items"]["lead"]["label"])
        self.assertIn("beta: ComfyUI Remote (READY)", res["items"]["worker"]["label"])
        self.assertNotIn("/home/", seen_cmds["alpha-ssh"])
        self.assertIn("~/ls/config.yaml", seen_cmds["alpha-ssh"])

    def test_config_driven_restore_baseline_and_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            store = ConfigStore(cfg_dir, default_preset="dual-node-cluster-example")
            core = LauncherCore(store)
            ssh_calls: list[tuple[str, str]] = []
            stopped_ports: list[int] = []

            core.ssh_run = lambda alias, cmd, timeout=10: (ssh_calls.append((alias, cmd)) or (0, "OK"))  # type: ignore[method-assign]
            core.stop_tunnel_port = lambda port: (stopped_ports.append(port) or 1)  # type: ignore[method-assign]
            core.http_status = lambda url, timeout=2.0: 200  # type: ignore[method-assign]
            core.refresh_status = lambda **kw: None  # type: ignore[method-assign]

            core.restore_baseline()
            time.sleep(0.15)

            self.assertIn(8010, stopped_ports)
            self.assertTrue(any(alias == "compute-lead" and "stop-tp2-cluster.sh" in cmd for alias, cmd in ssh_calls))
            self.assertEqual(len(ssh_calls), 1)

            ssh_calls.clear()
            core.stop_local_tunnels = lambda: {"closed": 0}  # type: ignore[method-assign]
            core._poweroff_host = lambda alias, pw: (ssh_calls.append((alias, "POWEROFF")) or (True, "ok"))  # type: ignore[method-assign]
            core.shutdown_cluster()
            time.sleep(0.25)

            # Should stop containers derived strictly from configured models
            joined = "\n".join(cmd for _, cmd in ssh_calls)
            self.assertIn("vllm-worker", joined)
            self.assertIn("vllm-lead", joined)
            self.assertIn("vllm-tp2", joined)

    def test_first_run_empty_config_dir_bootstraps_and_preset_api_switches(self) -> None:
        presets = list_starter_presets()
        preset_ids = {p["id"] for p in presets}
        self.assertIn("single-windows-ollama", preset_ids)
        self.assertIn("linux-gpu-box-vllm", preset_ids)
        self.assertIn("mac-studio-local", preset_ids)
        self.assertIn("dual-node-cluster-example", preset_ids)

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "fresh_config"
            httpd, port = create_server(
                cfg_dir,
                ROOT / "web",
                host="127.0.0.1",
                port=0,
                default_preset="single-windows-ollama",
                initial_probe=False,
            )
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                self.assertTrue((cfg_dir / "cluster_config.json").exists())
                self.assertTrue((cfg_dir / "node_config.json").exists())

                with opener.open(f"http://127.0.0.1:{port}/api/presets", timeout=4) as r:
                    data = json.loads(r.read().decode("utf-8"))
                self.assertGreaterEqual(len(data["presets"]), 4)

                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/presets/apply",
                    data=json.dumps({"preset_id": "mac-studio-local"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=4) as r:
                    applied = json.loads(r.read().decode("utf-8"))
                self.assertEqual(applied["preset_id"], "mac-studio-local")
                self.assertIn("Mac Studio", applied["cluster_name"])
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_public_release_export_passes_personal_data_hygiene_audit(self) -> None:
        if export_public_release is None or audit_directory_for_personal_data is None:
            self.skipTest("export_public_release helper is maintainer-only (not bundled in public repo)")
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "public"
            zip_path = Path(tmp) / "public.zip"
            res = export_public_release(out_dir, zip_path, include_tests=False)
            self.assertEqual(res["violations"], [])
            self.assertTrue(zip_path.exists())
            self.assertTrue((out_dir / "src" / "studio_core" / "_assets" / "web" / "index.html").exists())
            self.assertTrue((out_dir / "src" / "studio_core" / "_assets" / "presets" / "mac-studio-local.json").exists())
            self.assertTrue((out_dir / "src" / "studio_core" / "_assets" / "templates" / "AGENTS.md").exists())
            self.assertFalse((out_dir / "config" / "cluster_config.json").exists())
            self.assertEqual(audit_directory_for_personal_data(out_dir), [])


if __name__ == "__main__":
    unittest.main()

"""Phase 4 Hybrid Onboarding: Guided Add Wizard, HF/GitHub Inspectors, AI Handoff, and Assistant Settings."""

from __future__ import annotations

import json
from typing import Any

from .config_store import normalize_assistant_settings
from .onboarding import (
    STARTER_PULL_CATALOG,
    SUPPORTED_BACKENDS,
    build_ai_integration_prompt,
    build_and_validate_environment,
    build_and_validate_interface,
    build_and_validate_model,
    collect_used_ports,
    evaluate_assistant_status,
    extract_json_from_text,
    inspect_github_repo,
    inspect_hf_repo,
    validate_ai_config_patch,
)


class OnboardingOpsMixin:
    """Onboarding wizards, repo inspection, AI config patching, and pluggable Assistant settings."""

    def get_onboarding_meta(self) -> dict[str, Any]:
        eff = self.store.effective()
        with self._lock:
            st = dict(self._last_status)
        return {
            "backends": SUPPORTED_BACKENDS,
            "starter_catalog": STARTER_PULL_CATALOG,
            "used_ports": collect_used_ports(self.store.cluster, self.store.node),
            "assistant_status": evaluate_assistant_status(eff, st),
            "hosts": list(self.store.cluster.get("hosts", {}).keys()),
            "existing_ids": {
                "models": [m.get("id") for m in self.store.cluster.get("models", [])],
                "environments": [e.get("id") for e in self.store.cluster.get("environments", [])],
                "interfaces": [i.get("id") for i in self.store.cluster.get("interfaces", [])],
            },
        }

    def validate_wizard_item(self, kind: str, payload: dict[str, Any], *, allow_update: bool = False) -> dict[str, Any]:
        k = (kind or "").strip().lower()
        if k == "model":
            return build_and_validate_model(payload, self.store.cluster, self.store.node, allow_update=allow_update)
        if k == "environment":
            return build_and_validate_environment(payload, self.store.cluster, self.store.node, allow_update=allow_update)
        if k == "interface":
            return build_and_validate_interface(payload, self.store.cluster, allow_update=allow_update)
        raise ValueError(f"Unsupported wizard kind: '{kind}' (expected model, environment, or interface).")

    def apply_wizard_item(self, kind: str, payload: dict[str, Any], *, allow_update: bool = False) -> dict[str, Any]:
        res = self.validate_wizard_item(kind, payload, allow_update=allow_update)
        if not res["valid"]:
            raise ValueError("; ".join(res["errors"]))

        k = kind.strip().lower()
        cluster = json.loads(json.dumps(self.store.cluster))
        node = json.loads(json.dumps(self.store.node))
        entry = res["entry"]

        if k == "model":
            models = [m for m in cluster.get("models", []) if m.get("id") != entry["id"]]
            # Insert before keep_current if present so keep_current stays at the bottom
            keep_idx = next((i for i, m in enumerate(models) if m.get("id") == "keep_current"), len(models))
            models.insert(keep_idx, entry)
            cluster["models"] = models
            errs = self.store.save_cluster(cluster)
            if errs:
                raise ValueError("; ".join(errs))
            self.log(f"Wizard added/updated model '{entry['label']}' ({entry['id']} · {entry['backend']}).")

        elif k == "environment":
            envs = [e for e in cluster.get("environments", []) if e.get("id") != entry["id"]]
            envs.append(entry)
            cluster["environments"] = envs
            if res.get("url_entry"):
                cluster.setdefault("urls", {}).update(res["url_entry"])
            errs_c = self.store.save_cluster(cluster)
            if errs_c:
                raise ValueError("; ".join(errs_c))
            node.setdefault("environments_local", {})[entry["id"]] = res["local_override"]
            errs_n = self.store.save_node(node)
            if errs_n:
                raise ValueError("; ".join(errs_n))
            self.log(f"Wizard added/updated environment '{entry['label']}' ({entry['id']}).")

        elif k == "interface":
            ifaces = [i for i in cluster.get("interfaces", []) if i.get("id") != entry["id"]]
            ifaces.append(entry)
            cluster["interfaces"] = ifaces
            errs = self.store.save_cluster(cluster)
            if errs:
                raise ValueError("; ".join(errs))
            self.log(f"Wizard added/updated interface '{entry['label']}' ({entry['id']}).")

        eff = self.store.effective()
        self._emit("config_updated", {"config": eff})
        return {
            "ok": True,
            "kind": k,
            "entry": entry,
            "warnings": res.get("warnings", []),
            "config": eff,
            "used_ports": collect_used_ports(self.store.cluster, self.store.node),
        }

    def inspect_hf_model(self, repo_input: str) -> dict[str, Any]:
        eff = self.store.effective()
        report = inspect_hf_repo(repo_input, eff)
        fp = report["footprint"]
        self.log(
            f"Inspected HF repo '{report['repo_id']}': weights ~{fp['weights_gb']} GB "
            f"(est. runtime ~{fp['total_required_gb']} GB, {report['architecture']['quantization']})."
        )
        return report

    def inspect_github_integration(self, repo_input: str) -> dict[str, Any]:
        report = inspect_github_repo(repo_input)
        self.log(f"Inspected GitHub repo '{report['repo']}' ({report.get('language') or 'unknown'}, ★ {report.get('stars', 0)}).")
        return report

    def build_integration_handoff(
        self,
        *,
        goal_kind: str = "model",
        user_notes: str = "",
        hf_report: dict[str, Any] | None = None,
        github_report: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        eff = self.store.effective()
        with self._lock:
            st = dict(self._last_status)
        prompt = build_ai_integration_prompt(
            eff,
            goal_kind=goal_kind,
            user_notes=user_notes,
            hf_report=hf_report,
            github_report=github_report,
        )
        return {
            "ok": True,
            "prompt": prompt,
            "assistant_status": evaluate_assistant_status(eff, st),
        }

    def validate_config_patch_text(self, raw_text: str, *, allow_update: bool = False) -> dict[str, Any]:
        patch_obj = extract_json_from_text(raw_text)
        return validate_ai_config_patch(patch_obj, self.store.cluster, self.store.node, allow_update=allow_update)

    def apply_config_patch_text(self, raw_text: str, *, allow_update: bool = False) -> dict[str, Any]:
        val = self.validate_config_patch_text(raw_text, allow_update=allow_update)
        if not val["valid"]:
            raise ValueError("; ".join(val["errors"]))

        cluster = json.loads(json.dumps(self.store.cluster))
        node = json.loads(json.dumps(self.store.node))

        for m in val["models"]:
            models = [x for x in cluster.get("models", []) if x.get("id") != m["id"]]
            keep_idx = next((i for i, x in enumerate(models) if x.get("id") == "keep_current"), len(models))
            models.insert(keep_idx, m)
            cluster["models"] = models

        for e_pack in val["environments"]:
            env_entry = e_pack["entry"]
            envs = [x for x in cluster.get("environments", []) if x.get("id") != env_entry["id"]]
            envs.append(env_entry)
            cluster["environments"] = envs
            if e_pack.get("url_entry"):
                cluster.setdefault("urls", {}).update(e_pack["url_entry"])
            node.setdefault("environments_local", {})[env_entry["id"]] = e_pack["local_override"]

        for iface in val["interfaces"]:
            ifaces = [x for x in cluster.get("interfaces", []) if x.get("id") != iface["id"]]
            ifaces.append(iface)
            cluster["interfaces"] = ifaces

        errs_c = self.store.save_cluster(cluster)
        if errs_c:
            raise ValueError("; ".join(errs_c))
        if val["environments"]:
            errs_n = self.store.save_node(node)
            if errs_n:
                raise ValueError("; ".join(errs_n))

        eff = self.store.effective()
        self._emit("config_updated", {"config": eff})
        self.log(
            f"Applied AI config patch: +{len(val['models'])} model(s), "
            f"+{len(val['environments'])} environment(s), +{len(val['interfaces'])} interface(s)."
        )
        return {
            "ok": True,
            "added_models": [m["id"] for m in val["models"]],
            "added_environments": [e["entry"]["id"] for e in val["environments"]],
            "added_interfaces": [i["id"] for i in val["interfaces"]],
            "warnings": val.get("warnings", []),
            "config": eff,
        }

    def get_assistant_settings(self) -> dict[str, Any]:
        eff = self.store.effective()
        with self._lock:
            st = dict(self._last_status)
        return {
            **evaluate_assistant_status(eff, st),
            "starter_catalog": STARTER_PULL_CATALOG,
        }

    def save_assistant_settings(self, raw_settings: dict[str, Any]) -> dict[str, Any]:
        normalized = normalize_assistant_settings(raw_settings)
        node = json.loads(json.dumps(self.store.node))
        node["assistant"] = normalized
        errs = self.store.save_node(node)
        if errs:
            raise ValueError("; ".join(errs))
        eff = self.store.effective()
        with self._lock:
            st = dict(self._last_status)
        status = evaluate_assistant_status(eff, st)
        self._emit("config_updated", {"config": eff})
        self.log(f"Saved Control Center Assistant settings -> {status['active_summary']}")
        return {
            "ok": True,
            "assistant_status": status,
            "config": eff,
        }

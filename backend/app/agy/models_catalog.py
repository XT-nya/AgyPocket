"""Dynamic real Antigravity model catalog & thinking effort tier grouping."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from app.agy.bridge_client import bridge_client
from app.agy.runner import build_agy_subprocess_env
from app.config import find_agy_binary, get_data_dir, load_settings

EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max"]
EFFORT_DISPLAY = {
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra",
    "max": "Max",
}
EFFORT_SUFFIX_RE = re.compile(r"^(.+)-(low|medium|high|xhigh|max)$", re.IGNORECASE)
ORCHESTRATOR_RE = re.compile(r"^gemini-pro-orchestrator(?:-(.+))?$", re.IGNORECASE)


def _strip_effort_label(display_name: str) -> str:
    return re.sub(r"\s*\((Low|Medium|High|XHigh|Extra|Max)\)\s*$", "", display_name, flags=re.IGNORECASE).strip()


def _detect_provider(family_id: str, display_name: str) -> str:
    low = f"{family_id} {display_name}".lower()
    if "orchestrator" in low:
        return "Orchestrator"
    if "claude" in low:
        return "Anthropic"
    if "gpt" in low:
        return "Partner"
    return "Google"


def parse_agy_models_output(raw_text: str) -> list[dict[str, Any]]:
    """Parse `agy models` stdout lines into structured model families & effort tiers."""
    families_order: list[str] = []
    families_map: dict[str, dict[str, Any]] = {}
    orchestrator_planners: list[dict[str, str]] = []

    text = re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", raw_text or "").strip().lstrip("\ufeff")
    if text.startswith(("[", "{")):
        try:
            rows = json.loads(text)
            if isinstance(rows, dict):
                rows = rows.get("models", [])
            text = "\n".join(
                f"{row.get('modelId') or row.get('id') or row.get('model_id') or row.get('slug') or ''}\t"
                f"{row.get('displayName') or row.get('display_name') or row.get('label') or row.get('name') or ''}"
                for row in rows if isinstance(row, dict) and not row.get("disabled")
                and row.get("isAvailable") is not False and not row.get("isHidden")
            )
        except (ValueError, TypeError):
            return []
    seen = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        parts = re.split(r"\t+| {2,}", line, maxsplit=1)
        if len(parts) != 2:
            continue
        slug, display = (part.strip() for part in parts)
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{1,100}", slug) or slug in seen:
            continue
        if slug.lower() in {"id", "model", "slug", "fetching", "error", "warning", "usage"}:
            continue
        seen.add(slug)
        display = display or slug

        orch_m = ORCHESTRATOR_RE.match(slug)
        if orch_m:
            planner_id = (orch_m.group(1) or "carbon").lower()
            planner_label = planner_id.capitalize()
            m_disp = re.search(r"\(([^)]+)\)", display)
            if m_disp:
                planner_label = m_disp.group(1).strip()
            if "orchestrator" not in families_map:
                families_order.append("orchestrator")
                families_map["orchestrator"] = {
                    "family_id": "orchestrator",
                    "display_name": "Orchestrator (规划+执行)",
                    "provider": "Orchestrator",
                    "adjustable": False,
                    "default_model_id": slug,
                    "default_effort": "",
                    "efforts": [],
                    "planners": [],
                    "fixed_note": "自动双模型接力（规划模型 + 执行模型），使用固定思考预算",
                }
            orchestrator_planners.append(
                {
                    "id": planner_id,
                    "label": planner_label,
                    "model_id": slug,
                    "display_name": display,
                }
            )
            continue

        eff_m = EFFORT_SUFFIX_RE.match(slug)
        if eff_m:
            family_id = eff_m.group(1)
            effort_key = eff_m.group(2).lower()
            clean_name = _strip_effort_label(display)
            if family_id not in families_map:
                families_order.append(family_id)
                families_map[family_id] = {
                    "family_id": family_id,
                    "display_name": clean_name or family_id,
                    "provider": _detect_provider(family_id, clean_name),
                    "adjustable": True,
                    "default_model_id": slug,
                    "default_effort": effort_key,
                    "efforts": [],
                    "planners": [],
                    "fixed_note": "",
                }
            fam = families_map[family_id]
            if not any(e["effort"] == effort_key for e in fam["efforts"]):
                fam["efforts"].append(
                    {
                        "effort": effort_key,
                        "label": EFFORT_DISPLAY.get(effort_key, effort_key.capitalize()),
                        "model_id": slug,
                        "display_name": display,
                    }
                )
        else:
            if slug not in families_map:
                families_order.append(slug)
                families_map[slug] = {
                    "family_id": slug,
                    "display_name": display or slug,
                    "provider": _detect_provider(slug, display),
                    "adjustable": False,
                    "default_model_id": slug,
                    "default_effort": "",
                    "efforts": [],
                    "planners": [],
                    "fixed_note": "该模型使用固定思考配置",
                }

    out: list[dict[str, Any]] = []
    for fid in families_order:
        fam = families_map[fid]
        if fid == "orchestrator":
            fam["planners"] = orchestrator_planners
            if orchestrator_planners:
                fam["default_model_id"] = orchestrator_planners[0]["model_id"]
        elif fam["efforts"]:
            fam["efforts"].sort(
                key=lambda e: EFFORT_ORDER.index(e["effort"]) if e["effort"] in EFFORT_ORDER else 99
            )
            if len(fam["efforts"]) <= 1:
                only = fam["efforts"][0]
                fam["adjustable"] = False
                fam["default_model_id"] = only["model_id"]
                fam["default_effort"] = only["effort"]
                fam["fixed_note"] = f"仅提供 {only['label']} 档位"
            else:
                medium = next((e for e in fam["efforts"] if e["effort"] == "medium"), None)
                high = next((e for e in fam["efforts"] if e["effort"] == "high"), None)
                chosen = medium or high or fam["efforts"][0]
                fam["default_model_id"] = chosen["model_id"]
                fam["default_effort"] = chosen["effort"]
        fam["short_name"] = re.sub(r"^(Gemini [0-9.]+ |Claude )", "", fam["display_name"])
        for item in fam["efforts"] + fam["planners"]:
            item["short_name"] = f'{fam["short_name"]} · {item["label"]}'
        out.append(fam)
    return out


class ModelCatalogService:
    """Fetches and caches real account models from `agy models`."""

    def __init__(self, ttl_seconds: int = 600) -> None:
        self.ttl_seconds = ttl_seconds
        self._families: list[dict[str, Any]] = []
        self._fetched_at: float = 0.0
        self._retry_after = 0.0
        self._lock = asyncio.Lock()

    def _cache_path(self) -> Path:
        return get_data_dir() / "models_cache.json"

    def _load_disk_cache(self) -> bool:
        p = self._cache_path()
        if not p.is_file():
            return False
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            fams = raw.get("families")
            if isinstance(fams, list) and fams and all(
                isinstance(f, dict) and f.get("family_id") and f.get("default_model_id")
                and isinstance(f.get("efforts"), list) and isinstance(f.get("planners"), list)
                and all(isinstance(i, dict) and i.get("model_id") for i in f["efforts"] + f["planners"])
                for f in fams
            ):
                self._families = fams
                self._fetched_at = float(raw.get("fetched_at") or 0.0)
                return True
        except Exception:
            pass
        return False

    def _save_disk_cache(self) -> None:
        try:
            p = self._cache_path()
            tmp = p.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {"fetched_at": self._fetched_at, "families": self._families},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            import os

            os.replace(tmp, p)
        except Exception:
            pass

    async def _fetch_cli(self) -> list[dict[str, Any]]:
        binary = find_agy_binary(load_settings().agy_path)
        if not binary:
            raise RuntimeError("未找到 agy CLI，请检查安装路径")
        # Windows SelectorEventLoop has no asyncio subprocess transport.
        proc = await asyncio.to_thread(
            subprocess.run, [binary, "models"], env=build_agy_subprocess_env(),
            capture_output=True, timeout=20, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode:
            raise RuntimeError(f"agy models 退出码 {proc.returncode}，请检查登录与网络")
        return parse_agy_models_output(proc.stdout.decode("utf-8-sig", "replace"))

    async def _fetch_bridge(self) -> list[dict[str, Any]]:
        response = await bridge_client.list_models()
        return parse_agy_models_output(response.get("stdout") or json.dumps(response.get("models", [])))

    def _local_models(self) -> list[dict[str, Any]]:
        path = Path.home() / ".gemini" / "config" / "config.json"
        try:
            config = json.loads(path.read_text(encoding="utf-8-sig"))
            rows = config.get("availableModels") or config.get("modelOptions") or config.get("models")
            return parse_agy_models_output(json.dumps(rows)) if isinstance(rows, list) else []
        except (OSError, ValueError, AttributeError):
            return []

    def _result(self, source: str, diagnostic: str = "") -> dict[str, Any]:
        for fam in self._families:
            fam.setdefault("short_name", fam.get("display_name") or fam["family_id"])
            for item in (fam.get("efforts") or []) + (fam.get("planners") or []):
                item.setdefault("short_name", item.get("display_name") or item["model_id"])
        return {
            "families": self._families, "fetched_at": self._fetched_at,
            "cached": source == "cache", "source": source,
            "error": None if self._families else diagnostic.strip() or "未获取到可用模型，请检查 agy 登录与网络",
        }

    async def get_catalog(self, force_refresh: bool = False) -> dict[str, Any]:
        async with self._lock:
            now = time.time()
            if not self._families:
                self._load_disk_cache()
            if self._families and not force_refresh and (
                now - self._fetched_at < self.ttl_seconds or now < self._retry_after
            ):
                return self._result("cache")
            errors = []
            for source, fetch in (("cli", self._fetch_cli), ("bridge", self._fetch_bridge)):
                try:
                    parsed = await fetch()
                    if not parsed:
                        raise ValueError("未返回有效模型，请检查登录状态或输出格式")
                except Exception as exc:
                    reason = "请求超时，请检查网络和代理" if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) else str(exc).strip() or type(exc).__name__
                    errors.append(f"{source}: {reason}")
                    continue
                self._families = parsed
                self._fetched_at = time.time()
                self._retry_after = 0
                self._save_disk_cache()
                return self._result(source)
            self._retry_after = time.time() + 60
            if self._families:
                return self._result("cache")
            self._families = self._local_models()
            return self._result("local" if self._families else "unavailable", "；".join(errors))

    def resolve_display_label(self, model_id: str) -> str:
        target = (model_id or "").strip()
        if not target:
            return ""
        if not self._families:
            self._load_disk_cache()
        for fam in self._families:
            if fam.get("default_model_id") == target and not fam.get("efforts") and not fam.get("planners"):
                return str(fam.get("display_name") or target)
            for eff in fam.get("efforts") or []:
                if eff.get("model_id") == target:
                    return str(eff.get("display_name") or target)
            for pl in fam.get("planners") or []:
                if pl.get("model_id") == target:
                    return str(pl.get("display_name") or target)
        return target

    def resolve_model_slug(self, model_id_or_label: str) -> str:
        """Convert a model display label or slug into a valid CLI/agentapi model slug."""
        raw = (model_id_or_label or "").strip()
        if not raw:
            return ""
        if not self._families:
            self._load_disk_cache()
        low = raw.lower()
        for fam in self._families:
            def_id = str(fam.get("default_model_id") or "").strip()
            disp = str(fam.get("display_name") or "").strip()
            if def_id and low in {def_id.lower(), disp.lower(), fam.get("family_id", "").lower()}:
                return def_id
            for eff in fam.get("efforts") or []:
                mid = str(eff.get("model_id") or "").strip()
                edisp = str(eff.get("display_name") or "").strip()
                if mid and (mid.lower() == low or (edisp and edisp.lower() == low)):
                    return mid
            for pl in fam.get("planners") or []:
                mid = str(pl.get("model_id") or "").strip()
                pdisp = str(pl.get("display_name") or "").strip()
                if mid and (mid.lower() == low or (pdisp and pdisp.lower() == low)):
                    return mid
        # Accept valid slug / tier aliases directly, reject unmapped display names containing whitespace
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,80}", raw):
            return raw
        return ""


model_catalog_service = ModelCatalogService()

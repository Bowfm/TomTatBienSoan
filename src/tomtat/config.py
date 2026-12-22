"""Nạp cấu hình (config.yaml) và biến môi trường (.env)."""
from __future__ import annotations

import logging
import os
from pathlib import Path

import yaml

PROJECT_ROOT = Path(os.environ.get("TOMTAT_HOME") or Path(__file__).resolve().parents[2])
logger = logging.getLogger("tomtat.config")

VALID_LLM_PROVIDERS = ("gemini", "openai_compat")

_DEFAULT_OPENAI_COMPAT: dict = {
    "base_url": "http://127.0.0.1:4981/openai/v1",
    "base_urls": [],
    "api_key": "",
    "model": "gemini-pro",
    "fallback_models": [],
    "hidden_models": ["gemini-code-complex-work"],
    "model_by_step": {},
    "fallback_models_by_step": {},
    "reasoning_effort": {
        "label": "low",
        "extract": "medium",
        "label_extract": "medium",
        "abstract": "medium",
        "judge": "low",
        "distill_rules": "low",
    },
    "reasoning_effort_by_model": {},
    "endpoint_policies": {},
    "allow_pro_judge_backfill": False,
    "timeout_s": 630.0,
    "min_interval_s": 12.0,
    "jitter_s": [0.5, 2.0],
    "max_retries": 2,
    "max_deadline_retries": 1,
    "deadline_breaker_threshold": 0,
    "retry_until_draft": False,
    "fallback_on_transient_errors": True,
    "model_outage_threshold": 0,
    "model_outage_cooldown_s": 600.0,
    "backoff_base_s": 3.0,
    "backoff_max_s": 15.0,
    "max_workers": 1,
    "strict_model": True,
    "require_reasoning": False,
    "send_system_as_user": True,
    "temperature": None,
    "max_tokens": None,
}


def get_llm_provider(cfg: dict | None) -> str:
    """Trả về nhà cung cấp LLM hiện hành: 'gemini' (mặc định) hoặc 'openai_compat'."""
    if not isinstance(cfg, dict):
        return "gemini"
    llm_sec = cfg.get("llm")
    raw = ""
    if isinstance(llm_sec, dict):
        raw = str(llm_sec.get("provider") or "").strip().lower()
    if not raw:
        raw = str(cfg.get("llm_provider") or "").strip().lower()
    if raw in ("openai_compat", "openai-compat", "openai", "proxy", "gemini_web", "gemini-web"):
        return "openai_compat"
    return "gemini"


def _normalize_openai_base_urls(raw: object) -> list[str]:
    """Chuẩn hóa danh sách URL gốc của proxy OpenAI-compatible (chấp nhận list/tuple hoặc chuỗi phân tách bởi xuống dòng/dấu phẩy)."""
    import re

    items: list[str] = []
    if isinstance(raw, str):
        parts = re.split(r"[\r\n,]+", raw)
    elif isinstance(raw, (list, tuple)):
        parts = []
        for elem in raw:
            if elem is None:
                continue
            parts.extend(re.split(r"[\r\n,]+", str(elem)))
    else:
        return []

    for part in parts:
        u = str(part or "").strip().rstrip("/")
        if u and u not in items:
            items.append(u)
    return items


def get_openai_compat_config(cfg: dict | None) -> dict:
    """Chuẩn hóa cấu hình khối `openai_compat` kết hợp fallback biến môi trường."""
    import copy

    out = copy.deepcopy(_DEFAULT_OPENAI_COMPAT)
    raw = (cfg.get("openai_compat") or {}) if isinstance(cfg, dict) else {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k == "reasoning_effort" and isinstance(v, dict):
                merged_re = dict(out["reasoning_effort"])
                merged_re.update(v)
                out["reasoning_effort"] = merged_re
            elif k == "reasoning_effort_by_model" and isinstance(v, dict):
                merged_rem: dict = copy.deepcopy(out.get("reasoning_effort_by_model") or {})
                for mk, mv in v.items():
                    mks = str(mk or "").strip()
                    if not mks:
                        continue
                    if isinstance(mv, dict):
                        cur_m = dict(merged_rem.get(mks)) if isinstance(merged_rem.get(mks), dict) else {}
                        for sk, sv in mv.items():
                            sks = str(sk or "").strip()
                            if sks and sv is not None:
                                cur_m[sks] = str(sv).strip().lower()
                        if cur_m:
                            merged_rem[mks] = cur_m
                    elif isinstance(mv, str) and mv.strip():
                        merged_rem[mks] = mv.strip().lower()
                out["reasoning_effort_by_model"] = merged_rem
            elif v is not None or k in ("temperature", "max_tokens", "timeout_s"):
                out[k] = copy.deepcopy(v)

    explicit_urls = _normalize_openai_base_urls(raw.get("base_urls")) if isinstance(raw, dict) else []
    has_raw_base_url = isinstance(raw, dict) and bool(str(raw.get("base_url") or "").strip())
    if explicit_urls:
        urls = explicit_urls
    else:
        env_urls = _normalize_openai_base_urls(os.environ.get("OPENAI_COMPAT_BASE_URLS", ""))
        if env_urls and not has_raw_base_url:
            urls = env_urls
        else:
            env_url = os.environ.get("OPENAI_COMPAT_BASE_URL", "").strip()
            if env_url and not has_raw_base_url:
                out["base_url"] = env_url
            urls = _normalize_openai_base_urls(out.get("base_url"))
    out["base_urls"] = urls
    out["base_url"] = urls[0] if urls else ""

    api_key = str(out.get("api_key") or "").strip()
    if not api_key:
        api_key = (
            os.environ.get("OPENAI_COMPAT_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or ""
        ).strip()
    out["api_key"] = api_key

    out["model"] = str(out.get("model") or "").strip() or "gemini-pro"
    fb = out.get("fallback_models")
    if isinstance(fb, (list, tuple)):
        out["fallback_models"] = [str(m).strip() for m in fb if str(m or "").strip()]
    else:
        out["fallback_models"] = []
    hm = out.get("hidden_models")
    if isinstance(hm, (list, tuple)):
        out["hidden_models"] = [str(m).strip() for m in hm if str(m or "").strip()]
    else:
        out["hidden_models"] = []
    if not isinstance(out.get("model_by_step"), dict):
        out["model_by_step"] = {}
    if not isinstance(out.get("fallback_models_by_step"), dict):
        out["fallback_models_by_step"] = {}
    from .llm.openai_compat.policies import normalize_endpoint_policies_map

    out["endpoint_policies"] = normalize_endpoint_policies_map(
        out.get("endpoint_policies"),
        primary_model=out["model"],
    )

    try:
        raw_to = out.get("timeout_s", 630.0)
        if raw_to is None or str(raw_to).strip() == "":
            out["timeout_s"] = 0.0
        else:
            to_val = float(raw_to)
            out["timeout_s"] = 0.0 if to_val <= 0 else max(5.0, to_val)
    except (TypeError, ValueError):
        out["timeout_s"] = 630.0
    try:
        out["min_interval_s"] = max(0.0, float(out.get("min_interval_s", 12.0)))
    except (TypeError, ValueError):
        out["min_interval_s"] = 12.0
    try:
        out["max_retries"] = max(0, int(out.get("max_retries", 2)))
    except (TypeError, ValueError):
        out["max_retries"] = 2
    try:
        out["max_deadline_retries"] = max(0, int(out.get("max_deadline_retries", 1)))
    except (TypeError, ValueError):
        out["max_deadline_retries"] = 1
    try:
        out["deadline_breaker_threshold"] = max(0, int(out.get("deadline_breaker_threshold", 0)))
    except (TypeError, ValueError):
        out["deadline_breaker_threshold"] = 0
    try:
        out["model_outage_threshold"] = max(0, int(out.get("model_outage_threshold", 0)))
    except (TypeError, ValueError):
        out["model_outage_threshold"] = 0
    try:
        out["model_outage_cooldown_s"] = max(0.0, float(out.get("model_outage_cooldown_s", 600.0)))
    except (TypeError, ValueError):
        out["model_outage_cooldown_s"] = 600.0
    try:
        out["backoff_base_s"] = max(0.0, float(out.get("backoff_base_s", 3.0)))
    except (TypeError, ValueError):
        out["backoff_base_s"] = 3.0
    try:
        out["backoff_max_s"] = max(out["backoff_base_s"], float(out.get("backoff_max_s", 15.0)))
    except (TypeError, ValueError):
        out["backoff_max_s"] = 15.0
    try:
        mw = int(out.get("max_workers", 1))
        out["max_workers"] = max(1, mw)
    except (TypeError, ValueError):
        out["max_workers"] = 1

    raw_jitter = out.get("jitter_s")
    if isinstance(raw_jitter, (list, tuple)) and len(raw_jitter) == 2:
        try:
            j_lo = max(0.0, float(raw_jitter[0]))
            j_hi = max(j_lo, float(raw_jitter[1]))
            out["jitter_s"] = [j_lo, j_hi]
        except (TypeError, ValueError):
            out["jitter_s"] = [0.5, 2.0]
    elif isinstance(raw_jitter, (int, float)) and not isinstance(raw_jitter, bool):
        j_val = max(0.0, float(raw_jitter))
        out["jitter_s"] = [0.0, j_val]
    else:
        out["jitter_s"] = [0.5, 2.0]

    out.pop("use_response_format", None)
    out["strict_model"] = bool(out.get("strict_model", True))
    out["require_reasoning"] = bool(out.get("require_reasoning", False))
    out["retry_until_draft"] = bool(out.get("retry_until_draft", False))
    out["allow_pro_judge_backfill"] = bool(out.get("allow_pro_judge_backfill", False))
    out["fallback_on_transient_errors"] = bool(out.get("fallback_on_transient_errors", True))
    out["send_system_as_user"] = bool(out.get("send_system_as_user", True))
    return out


def save_local_config_override(root: str | os.PathLike, patch: dict) -> Path:
    """Gộp `patch` vào `config.local.yaml` một cách an toàn (atomic) và xóa cache YAML."""
    root_p = Path(root)
    local_path = root_p / "config.local.yaml"
    existing: dict = {}
    if local_path.exists():
        try:
            loaded = yaml.safe_load(local_path.read_text(encoding="utf-8-sig")) or {}
            if isinstance(loaded, dict):
                existing = loaded
        except Exception as exc:
            logger.warning("Không đọc được config.local.yaml cũ khi ghi đè (%s); tạo mới.", exc)
            existing = {}

    merged = _deep_merge(existing, patch)
    # BUG-123: Khi patch ghi tường minh openai_compat.endpoint_policies, thay nguyên map
    # để thao tác đưa tài khoản về vai trò mặc định ("full") xóa sạch khóa cũ khỏi YAML.
    oc_patch_sec = patch.get("openai_compat") if isinstance(patch, dict) else None
    if isinstance(oc_patch_sec, dict) and "endpoint_policies" in oc_patch_sec:
        oc_merged_sec = merged.get("openai_compat")
        if isinstance(oc_merged_sec, dict):
            new_pols = oc_patch_sec.get("endpoint_policies")
            if isinstance(new_pols, dict) and new_pols:
                oc_merged_sec["endpoint_policies"] = dict(new_pols)
            else:
                oc_merged_sec.pop("endpoint_policies", None)
    # BUG-146: Dọn bỏ khóa cũ use_response_format khỏi config.local.yaml khi lưu cấu hình
    if isinstance(merged.get("openai_compat"), dict):
        merged["openai_compat"].pop("use_response_format", None)
    body = yaml.safe_dump(
        merged,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    tmp_path = local_path.with_name(f".{local_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(body, encoding="utf-8")
    os.replace(tmp_path, local_path)
    _YAML_PARSE_CACHE.clear()
    return local_path


class ConfigValidationError(ValueError):
    """Lỗi khi file config.yaml thiếu các trường bắt buộc."""


class Config(dict):
    """dict có thêm vài tiện ích về đường dẫn và kiểm tra tính hợp lệ (schema validation)."""

    root: Path

    def path(self, key: str) -> Path:
        p = Path(self["paths"][key])
        return p if p.is_absolute() else (self.root / p)

    @property
    def input_dir(self) -> Path:
        return self.path("input")

    @property
    def output_dir(self) -> Path:
        return self.path("output")

    @property
    def work_dir(self) -> Path:
        return self.path("work")

    @property
    def prompts_dir(self) -> Path:
        return self.path("prompts")

    @property
    def archive_dir(self) -> Path:
        paths = self.get("paths") or {}
        raw = paths.get("archive")
        if raw:
            p = Path(raw)
            if p.is_absolute():
                return p
        else:
            p = Path("archive")
        try:
            w_parent = self.work_dir.resolve().parent
            i_parent = self.input_dir.resolve().parent
            if w_parent == i_parent and w_parent != self.root.resolve():
                return w_parent / p
        except Exception:
            pass
        return self.root / p

    @property
    def report_dir(self) -> Path:
        try:
            w_parent = self.work_dir.resolve().parent
            i_parent = self.input_dir.resolve().parent
            if w_parent == i_parent and w_parent != self.root.resolve():
                return w_parent / "report"
        except Exception:
            pass
        return self.root / "report"

    def reload(self) -> None:
        """Nạp lại các mục config non-path từ disk (extract, abstract, grading, gemini, llm, openai_compat, ...)."""
        try:
            fresh = load_config(root=getattr(self, "root", None))
            for k in ("extract", "abstract", "grading", "gemini", "llm", "openai_compat",
                      "word_count", "sentence_split", "judge", "workers", "max_workers",
                      "combine_label_extract", "parallel_label_extract",
                      "batch_auto_retries", "batch_retry_cooldown_s",
                      "review", "layout", "label"):
                if k in fresh:
                    self[k] = fresh[k]
                elif k in ("max_workers", "llm", "openai_compat"):
                    self.pop(k, None)
        except Exception:
            pass
        cli_prov = getattr(self, "_cli_provider_override", None)
        if cli_prov in VALID_LLM_PROVIDERS:
            llm_sec = self.get("llm")
            merged_llm = dict(llm_sec) if isinstance(llm_sec, dict) else {}
            merged_llm["provider"] = cli_prov
            self["llm"] = merged_llm

    def validate(self, raise_on_error: bool = False) -> list[str]:
        """Kiểm tra tính toàn vẹn của cấu hình hệ thống."""
        errors: list[str] = []
        if "paths" not in self:
            errors.append("Thiếu mục 'paths' trong cấu hình.")
        else:
            for req in ("input", "output", "work", "prompts"):
                if req not in self["paths"]:
                    errors.append(f"Thiếu đường dẫn paths.{req} trong cấu hình.")

        llm_sec = self.get("llm")
        if isinstance(llm_sec, dict) and llm_sec.get("provider") is not None:
            raw_prov = str(llm_sec.get("provider") or "").strip().lower()
            if raw_prov and raw_prov not in VALID_LLM_PROVIDERS:
                errors.append(
                    f"Giá trị llm.provider='{raw_prov}' không hợp lệ (chỉ hỗ trợ: {', '.join(VALID_LLM_PROVIDERS)})."
                )

        provider = get_llm_provider(self)
        if provider == "openai_compat":
            oc = get_openai_compat_config(self)
            base_urls = oc.get("base_urls") or []
            if not base_urls or any(
                not (u.startswith("http://") or u.startswith("https://")) for u in base_urls
            ):
                errors.append("openai_compat.base_url phải là URL hợp lệ bắt đầu bằng http:// hoặc https://.")
            if not oc.get("model"):
                errors.append("Thiếu tên model chính tại openai_compat.model.")

        if "gemini" not in self:
            errors.append("Thiếu mục 'gemini' trong cấu hình.")
        elif not self["gemini"].get("model"):
            errors.append("Thiếu tên model chính tại gemini.model.")

        if "extract" not in self:
            errors.append("Thiếu mục 'extract' trong cấu hình.")

        if "abstract" not in self:
            errors.append("Thiếu mục 'abstract' trong cấu hình.")

        if "grading" not in self:
            errors.append("Thiếu mục 'grading' trong cấu hình.")

        if errors and raise_on_error:
            raise ConfigValidationError("Cấu hình không hợp lệ: " + "; ".join(errors))

        return errors


def _deep_merge(base: dict, override: dict) -> dict:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


_YAML_PARSE_CACHE: dict[tuple[str, bytes, bytes | None], dict] = {}
_IGNORE_LOCAL_CONFIG_ROOT: Path | None = None


def load_config(
    path: str | os.PathLike | None = None,
    root: str | os.PathLike | None = None,
    *,
    include_local: bool = True,
) -> Config:
    import copy

    root_p = Path(root) if root else PROJECT_ROOT
    cfg_path = Path(path) if path else root_p / "config.yaml"
    cfg_bytes = cfg_path.read_bytes()
    local_bytes: bytes | None = None
    ignore_root = _IGNORE_LOCAL_CONFIG_ROOT
    skip_local = (
        not include_local
        or path is not None
        or (ignore_root is not None and root_p.resolve() == ignore_root.resolve())
    )
    local_cfg_path = None if skip_local else (root_p / "config.local.yaml")
    if local_cfg_path is not None and local_cfg_path.exists():
        try:
            local_bytes = local_cfg_path.read_bytes()
        except Exception as exc:
            logger.warning("Không đọc được config.local.yaml (%s); bỏ qua.", exc)
            local_bytes = None

    cache_key = (str(cfg_path), cfg_bytes, local_bytes)
    cached_data = _YAML_PARSE_CACHE.get(cache_key)
    if cached_data is not None:
        data = copy.deepcopy(cached_data)
    else:
        data = yaml.safe_load(cfg_bytes.decode("utf-8")) or {}
        if local_bytes is not None:
            try:
                local_data = yaml.safe_load(local_bytes.decode("utf-8-sig")) or {}
                if isinstance(local_data, dict):
                    data = _deep_merge(data, local_data)
            except Exception as exc:
                logger.warning("Không đọc được config.local.yaml (%s); bỏ qua.", exc)
        if len(_YAML_PARSE_CACHE) > 16:
            _YAML_PARSE_CACHE.clear()
        _YAML_PARSE_CACHE[cache_key] = copy.deepcopy(data)

    cfg = Config(data)
    cfg.root = root_p
    _load_dotenv(root_p)
    return cfg


def _load_dotenv(root: Path) -> None:
    env = root / ".env"
    if env.exists():
        try:
            from dotenv import load_dotenv
            load_dotenv(env, override=True, encoding="utf-8")
        except ImportError:  # pragma: no cover
            pass


def get_api_keys(root: Path | None = None) -> list[str]:
    """Lấy danh sách các API Key từ api_keys.txt (ưu tiên cao nhất) hoặc GEMINI_API_KEY/GEMINI_API_KEYS."""
    import re
    keys: list[str] = []

    base_root = Path(root) if root else PROJECT_ROOT
    # 1. Ưu tiên từ file api_keys.txt nếu có trong thư mục gốc
    kf = base_root / "api_keys.txt"
    if kf.exists():
        try:
            for raw_line in kf.read_text(encoding="utf-8-sig").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                line = re.sub(r"\s+#.*$", "", line).strip()
                if line and line not in keys:
                    keys.append(line)
        except Exception:
            pass

    # 2. Nếu chưa có từ api_keys.txt, lấy từ biến môi trường GEMINI_API_KEYS hoặc GEMINI_API_KEY
    if not keys:
        raw = os.environ.get("GEMINI_API_KEYS") or os.environ.get("GEMINI_API_KEY") or ""
        for part in re.split(r"[,;\n\r]+", raw):
            k = part.strip()
            if k and k not in keys:
                keys.append(k)

        for k_env, val in sorted(os.environ.items()):
            if k_env.startswith("GEMINI_API_KEY_") and val.strip():
                k = val.strip()
                if k not in keys:
                    keys.append(k)

    return keys


def get_api_key(root: Path | None = None) -> str | None:
    keys = get_api_keys() if root is None else get_api_keys(root=root)
    return keys[0] if keys else None


MAX_PROXY_WORKERS = 8


def get_pool_scaling(cfg: dict | None = None, api_keys: list[str] | None = None) -> dict:
    """Tự động tính toán các thông số phụ thuộc vào nhà cung cấp AI & số lượng API key hiện có:
    - provider: Nhà cung cấp đang kích hoạt ('gemini' hoặc 'openai_compat')
    - key_count: Tổng số API key hiện có
    - recommended_workers: Số luồng xử lý file song song tối ưu (tự động scale khi thêm/bớt key)
    - max_concurrent_calls: Số lượt gọi API đồng thời tối đa
    - concurrency_options: Các mức luồng gợi ý trên giao diện web
    """
    import tomtat.config as _cfg_mod

    if api_keys is None:
        api_keys = _cfg_mod.get_api_keys()
    key_count = max(1, len(api_keys))

    provider = get_llm_provider(cfg)
    raw_cap = cfg.get("max_workers") if cfg else None
    worker_cap = raw_cap if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) and raw_cap > 0 else None

    if provider == "openai_compat":
        from .llm.openai_compat.locks import get_proxy_lock_summary

        oc = get_openai_compat_config(cfg)
        urls = list(oc.get("base_urls") or [])
        endpoint_count = len(urls)
        lock_sum = get_proxy_lock_summary(cfg, urls=urls)
        active_endpoint_count = int(lock_sum.get("active_endpoints", endpoint_count))
        locked_endpoint_count = int(lock_sum.get("locked_endpoints", 0))
        oc_cap = max(1, int(oc.get("max_workers") or 1))
        if worker_cap:
            proxy_ceiling = max(worker_cap, min(endpoint_count, MAX_PROXY_WORKERS))
            eff_cap = min(oc_cap, proxy_ceiling)
        else:
            eff_cap = min(oc_cap, MAX_PROXY_WORKERS)
        raw_workers = cfg.get("workers") if cfg else None
        if locked_endpoint_count > 0:
            if active_endpoint_count >= 1:
                recommended_workers = min(eff_cap, active_endpoint_count)
            elif endpoint_count >= 2:
                recommended_workers = min(eff_cap, endpoint_count)
            else:
                recommended_workers = min(1, eff_cap)
        elif endpoint_count >= 2:
            recommended_workers = min(eff_cap, endpoint_count)
        elif isinstance(raw_workers, int) and not isinstance(raw_workers, bool) and raw_workers > 0:
            recommended_workers = min(raw_workers, eff_cap)
        else:
            recommended_workers = min(1, eff_cap)
        effective_workers = (
            min(eff_cap, active_endpoint_count)
            if (locked_endpoint_count > 0 and endpoint_count > 0)
            else max(1, recommended_workers)
        )
        options = list(range(1, eff_cap + 1))
        return {
            "provider": "openai_compat",
            "key_count": len(api_keys),
            "endpoint_count": endpoint_count,
            "active_endpoint_count": active_endpoint_count,
            "locked_endpoint_count": locked_endpoint_count,
            "effective_workers": effective_workers,
            "recommended_workers": max(1, recommended_workers),
            "max_concurrent_calls": max(2, eff_cap + 1),
            "concurrency_options": options or [1],
            "max_workers": eff_cap,
        }

    g = (cfg.get("gemini") or {}) if cfg else {}
    raw_workers = cfg.get("workers") if cfg else None
    raw_max_calls = g.get("max_concurrent_calls")

    # Công thức tự động scale theo số lượng API keys:
    # Cứ ~10 keys (hoặc 1 project) tăng thêm 1 luồng xử lý song song an toàn cho các model 5 RPM.
    # Ví dụ: 1-14 keys -> 2 luồng; 15-29 keys -> 3 luồng; 30-44 keys -> 4 luồng;
    # 45-59 keys -> 5 luồng; 60-69 keys -> 6 luồng; 70-79 keys -> 7 luồng; 80+ keys -> 8..16 luồng.
    if key_count <= 2:
        auto_workers = 1
    elif key_count < 60:
        auto_workers = max(2, min(6, key_count // 12 + 1))
    else:
        auto_workers = min(16, max(4, key_count // 10))

    if isinstance(raw_workers, int) and not isinstance(raw_workers, bool) and raw_workers > 0:
        recommended_workers = raw_workers
    else:
        recommended_workers = auto_workers
    if worker_cap:
        recommended_workers = min(recommended_workers, worker_cap)

    auto_max_calls = max(recommended_workers + 2, min(24, max(4, (key_count // 10) + 2)))
    if isinstance(raw_max_calls, int) and raw_max_calls > 0:
        max_concurrent_calls = max(recommended_workers, raw_max_calls)
    else:
        max_concurrent_calls = auto_max_calls

    base_opts = {1, 2, 4, 6, 8, 10, 12, 14, 16}
    base_opts.add(recommended_workers)
    max_opt = max(12, min(24, recommended_workers + 6))
    if worker_cap:
        max_opt = worker_cap
    options = sorted(x for x in base_opts if 1 <= x <= max_opt)

    return {
        "provider": "gemini",
        "key_count": len(api_keys),
        "recommended_workers": recommended_workers,
        "max_concurrent_calls": max_concurrent_calls,
        "concurrency_options": options,
        "max_workers": worker_cap,
    }


def clamp_workers(requested: int | None, cfg: dict | None = None, api_keys: list[str] | None = None) -> int:
    """Chuẩn hóa số luồng xử lý file: None/<=0 -> recommended_workers; luôn <= max_workers (nếu cấu hình)."""
    scaling = get_pool_scaling(cfg, api_keys=api_keys)
    try:
        n = int(requested) if requested is not None else 0
    except (TypeError, ValueError):
        n = 0
    if n <= 0:
        n = scaling["recommended_workers"]
    cap = scaling.get("max_workers")
    if cap:
        n = min(n, cap)
    return max(1, n)

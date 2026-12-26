"""CLI Agents Registry & Adapter Module."""
import json
import os
import shutil
import sys
import sqlite3
import subprocess
import threading
import time
import tempfile
import tomllib
import re
from pathlib import Path
from datetime import datetime, timezone

from process_tree import managed_process

try:
    import codex_adapter
except ImportError:
    codex_adapter = None

try:
    import aliyun_adapter
except ImportError:
    aliyun_adapter = None


_DEEPSEEK_ARGS = ["-I", "-B", "-X", "utf8", str(Path(__file__).with_name("deepseek_cli.py").resolve()),
                  "--model", "{model}", "--effort", "{reasoning_effort}"]

BUILTIN_AGENTS = [
    {
        "id": "flowpilot-deepseek", "name": "DeepSeek CLI · 百炼",
        "category": "cli", "binary": sys.executable, "input_mode": "stdin",
        "exec_args": [*_DEEPSEEK_ARGS, "--mode", "code"],
        "readonly_args": [*_DEEPSEEK_ARGS, "--mode", "readonly"],
        "supports_third_party_api": True,
        "api_env_map": {"api_key": "FP_DS_KEY", "base_url": "FP_DS_URL"},
        "default_model": "deepseek-v4.1-flash", "reasoning_efforts": ["low", "high", "max"],
        "default_strengths": {"coding": 4, "research": 5, "review": 4},
        "default_roles": ["research", "coding", "review"],
        "description": "使用已保存的百炼 DeepSeek 渠道，仅访问绑定工作树，不运行终端命令。",
    },
    {
        "id": "codex",
        "supports_third_party_api": True, "api_env_map": {"api_key": "OPENAI_API_KEY", "base_url": "OPENAI_BASE_URL"},
        "default_model": "",
        "reasoning_efforts": ["low", "medium", "high", "xhigh"],
        "reasoning_mode": "codex_config",
        "name": "Codex CLI",
        "category": "cli",
        "binary": "codex",
        "version_args": ["--version"],
        "primary": True,
        "exec_args": ["exec", "--json", "-s", "workspace-write", "--skip-git-repo-check", "-"],
        "readonly_args": ["exec", "--json", "-s", "read-only", "--skip-git-repo-check", "-"],
        "input_mode": "stdin",
        "default_strengths": {"coding": 5, "backend": 5, "bugfix": 5, "testing": 4, "frontend": 4, "planning": 4, "review": 4, "research": 4},
        "default_roles": ["coding", "backend", "bugfix", "testing"],
        "description": "OpenAI Codex CLI execution engine",
        "color": "#10a37f",
    },
    {
        "id": "claude",
        "supports_third_party_api": True, "api_env_map": {"api_key": "ANTHROPIC_API_KEY", "base_url": "ANTHROPIC_BASE_URL"},
        "default_model": "",
        "reasoning_efforts": ["low", "medium", "high", "max"],
        "reasoning_mode": "claude_effort",
        "name": "Claude Code CLI",
        "category": "cli",
        "binary": "claude",
        "version_args": ["--version"],
        "primary": True,
        "exec_args": ["-p", "--permission-mode", "acceptEdits", "--no-session-persistence"],
        "readonly_args": ["-p", "--allowedTools", "Read,Grep,Glob", "--no-session-persistence", "--max-turns", "6"],
        "input_mode": "stdin",
        "default_strengths": {"planning": 5, "review": 5, "coding": 5, "backend": 5, "frontend": 4, "research": 5, "bugfix": 4, "testing": 4},
        "default_roles": ["planning", "review", "research", "coding"],
        "description": "Anthropic Claude Code CLI",
        "color": "#cc785c",
    },
    {
        "id": "agy",
        "supports_third_party_api": False,
        "api_env_map": {},
        "default_model": "",
        "reasoning_efforts": ["low", "medium", "high", "xhigh", "max"],
        "reasoning_mode": "agy_effort",
        "name": "Antigravity CLI",
        "category": "cli",
        "binary": "agy",
        "version_args": ["--version"],
        "primary": True,
        "exec_args": ["-p", "{prompt}", "--mode", "accept-edits", "--dangerously-skip-permissions"],
        "readonly_args": ["-p", "{prompt}", "--mode", "plan", "--sandbox"],
        "input_mode": "arg",
        "default_strengths": {"frontend": 5, "research": 5, "planning": 4, "coding": 4, "review": 4, "backend": 3, "testing": 4, "bugfix": 3},
        "default_roles": ["frontend", "research", "planning"],
        "description": "Google Antigravity CLI (agy)",
        "color": "#4285f4",
    },
    {
        "id": "aider",
        "supports_third_party_api": True, "api_env_map": {"api_key": "OPENAI_API_KEY", "base_url": "OPENAI_API_BASE"},
        "default_model": "",
        "reasoning_efforts": [],
        "reasoning_mode": "",
        "name": "Aider CLI",
        "category": "cli",
        "binary": "aider",
        "version_args": ["--version"],
        "primary": False,
        "exec_args": ["--yes-always", "--no-auto-commits", "--message", "{prompt}"],
        "readonly_args": ["--yes-always", "--no-auto-commits", "--message", "{prompt}"],
        "input_mode": "arg",
        "default_strengths": {"coding": 3, "research": 3, "review": 3},
        "default_roles": ["coding"],
        "description": "Aider AI pair programming CLI",
        "color": "#f59e0b",
    },
    {
        "id": "opencode",
        "supports_third_party_api": True, "api_env_map": {"api_key": "OPENAI_API_KEY", "base_url": "OPENAI_BASE_URL"},
        "default_model": "",
        "reasoning_efforts": [],
        "reasoning_mode": "",
        "name": "OpenCode CLI",
        "category": "cli",
        "binary": "opencode",
        "version_args": ["--version"],
        "primary": False,
        "exec_args": ["run", "{prompt}"],
        "readonly_args": ["run", "{prompt}"],
        "input_mode": "arg",
        "default_strengths": {"coding": 3, "research": 3, "review": 3},
        "default_roles": ["coding"],
        "description": "OpenCode CLI execution engine",
        "color": "#8b5cf6",
    },
    {
        "id": "goose",
        "supports_third_party_api": True, "api_env_map": {"api_key": "OPENAI_API_KEY", "base_url": "OPENAI_BASE_URL"},
        "default_model": "",
        "reasoning_efforts": [],
        "reasoning_mode": "",
        "name": "Goose CLI",
        "category": "cli",
        "binary": "goose",
        "version_args": ["--version"],
        "primary": False,
        "exec_args": ["run", "--text", "{prompt}"],
        "readonly_args": ["run", "--text", "{prompt}"],
        "input_mode": "arg",
        "default_strengths": {"coding": 3, "research": 3, "review": 3},
        "default_roles": ["coding"],
        "description": "Goose AI agent CLI",
        "color": "#06b6d4",
    },
    {
        "id": "qwen",
        "supports_third_party_api": True, "api_env_map": {"api_key": "OPENAI_API_KEY", "base_url": "OPENAI_BASE_URL"},
        "default_model": "",
        "reasoning_efforts": [],
        "reasoning_mode": "",
        "name": "Qwen Code CLI",
        "category": "cli",
        "binary": "qwen",
        "version_args": ["--version"],
        "primary": False,
        "exec_args": ["-p", "{prompt}"],
        "readonly_args": ["-p", "{prompt}"],
        "input_mode": "arg",
        "default_strengths": {"coding": 3, "research": 3, "review": 3},
        "default_roles": ["coding"],
        "description": "Alibaba Qwen Code CLI",
        "color": "#ec4899",
    },
    {
        "id": "cursor",
        "supports_third_party_api": False, "api_env_map": {},
        "default_model": "",
        "reasoning_efforts": [],
        "reasoning_mode": "",
        "name": "Cursor Agent CLI",
        "category": "cli",
        "binary": "cursor-agent",
        "version_args": ["--version"],
        "primary": False,
        "exec_args": ["-p", "{prompt}"],
        "readonly_args": ["-p", "{prompt}"],
        "input_mode": "arg",
        "default_strengths": {"coding": 3, "research": 3, "review": 3},
        "default_roles": ["coding"],
        "description": "Cursor Agent CLI",
        "color": "#3b82f6",
    },
    {
        "id": "copilot",
        "supports_third_party_api": False, "api_env_map": {},
        "default_model": "",
        "reasoning_efforts": [],
        "reasoning_mode": "",
        "name": "GitHub Copilot CLI",
        "category": "cli",
        "binary": "copilot",
        "version_args": ["--version"],
        "primary": False,
        "exec_args": ["-p", "{prompt}"],
        "readonly_args": ["-p", "{prompt}"],
        "input_mode": "arg",
        "default_strengths": {"coding": 3, "research": 3, "review": 3},
        "default_roles": ["coding"],
        "description": "GitHub Copilot CLI",
        "color": "#6366f1",
    },
    {
        "id": "cline",
        "supports_third_party_api": True, "api_env_map": {"api_key": "OPENAI_API_KEY", "base_url": "OPENAI_BASE_URL"},
        "default_model": "",
        "reasoning_efforts": [],
        "reasoning_mode": "",
        "name": "Cline CLI",
        "category": "cli",
        "binary": "cline",
        "version_args": ["--version"],
        "primary": False,
        "exec_args": ["{prompt}"],
        "readonly_args": ["{prompt}"],
        "input_mode": "arg",
        "default_strengths": {"coding": 3, "research": 3, "review": 3},
        "default_roles": ["coding"],
        "description": "Cline AI coding assistant CLI",
        "color": "#14b8a6",
    },
    {
        "id": "aliyun",
        "supports_third_party_api": False, "api_env_map": {},
        "default_model": "",
        "reasoning_efforts": [],
        "reasoning_mode": "",
        "name": "内置模型 API",
        "category": "api",
        "binary": "",
        "version_args": [],
        "primary": False,
        "exec_args": [],
        "readonly_args": [],
        "input_mode": "arg",
        "default_strengths": {"coding": 3, "research": 3, "review": 3},
        "default_roles": ["coding"],
        "description": "内置云端大模型 API 引擎",
        "color": "#ff6a00",
    },
    {
        "id": "offline",
        "supports_third_party_api": False, "api_env_map": {},
        "default_model": "",
        "reasoning_efforts": [],
        "reasoning_mode": "",
        "name": "离线模拟",
        "category": "offline",
        "binary": "",
        "version_args": [],
        "primary": False,
        "exec_args": [],
        "readonly_args": [],
        "input_mode": "arg",
        "default_strengths": {"coding": 3, "research": 3, "review": 3},
        "default_roles": ["coding"],
        "description": "本地离线模拟执行器",
        "color": "#64748b",
    },
]


def init_tables(database: str):
    """Initialize wb_cli_custom and wb_agent_profile tables in sqlite database."""
    conn = sqlite3.connect(database)
    cursor = conn.cursor()
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS wb_cli_custom (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            binary TEXT NOT NULL,
            args_template TEXT NOT NULL,
            input_mode TEXT NOT NULL DEFAULT 'arg',
            description TEXT NOT NULL DEFAULT '',
            created TEXT NOT NULL
        )
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS wb_agent_profile (
            agent_id TEXT PRIMARY KEY,
            enabled INTEGER NOT NULL DEFAULT 1,
            strengths_json TEXT NOT NULL DEFAULT '{}',
            preferred_roles TEXT NOT NULL DEFAULT '[]',
            model_override TEXT NOT NULL DEFAULT '',
            cost_tier TEXT NOT NULL DEFAULT 'standard',
            notes TEXT NOT NULL DEFAULT '',
            last_test_ok INTEGER,
            last_test_ms INTEGER NOT NULL DEFAULT 0,
            last_test_error TEXT NOT NULL DEFAULT '',
            last_tested_at TEXT NOT NULL DEFAULT '',
            updated TEXT NOT NULL DEFAULT ''
        )
        """
    )
    columns = {row[1] for row in cursor.execute("PRAGMA table_info(wb_agent_profile)")}
    if "reasoning_effort" not in columns:
        cursor.execute("ALTER TABLE wb_agent_profile ADD COLUMN reasoning_effort TEXT NOT NULL DEFAULT ''")
    conn.commit()
    conn.close()


def get_agent_profiles(conn) -> dict[str, dict]:
    """Load builtin default profiles and merge with overrides from wb_agent_profile table."""
    profiles = {}
    for b in BUILTIN_AGENTS:
        profiles[b["id"]] = {
            "agent_id": b["id"],
            "enabled": True,
            "strengths": b.get("default_strengths", {"coding": 3, "research": 3, "review": 3}),
            "preferred_roles": b.get("default_roles", ["coding"]),
            "model_override": "",
            "reasoning_effort": "",
            "cost_tier": "standard",
            "notes": "",
            "last_test_ok": None,
            "last_test_ms": 0,
            "last_test_error": "",
            "last_tested_at": "",
            "updated": "",
        }

    if conn is None:
        return profiles

    try:
        cursor = conn.cursor()
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(wb_agent_profile)")}
        effort_expr = "reasoning_effort" if "reasoning_effort" in columns else "''"
        cursor.execute(f"SELECT agent_id, enabled, strengths_json, preferred_roles, model_override, {effort_expr}, cost_tier, notes, last_test_ok, last_test_ms, last_test_error, last_tested_at, updated FROM wb_agent_profile")
        rows = cursor.fetchall()
        for row in rows:
            agent_id, enabled, s_json, p_roles, m_over, effort, c_tier, notes, l_ok, l_ms, l_err, l_at, updated = row
            strengths = {}
            try:
                strengths = json.loads(s_json)
            except Exception:
                pass
            preferred = []
            try:
                preferred = json.loads(p_roles)
            except Exception:
                pass

            if agent_id in profiles:
                profiles[agent_id].update({
                    "enabled": bool(enabled),
                    "strengths": strengths if strengths else profiles[agent_id]["strengths"],
                    "preferred_roles": preferred if preferred else profiles[agent_id]["preferred_roles"],
                    "model_override": m_over or "",
                    "reasoning_effort": effort or "",
                    "cost_tier": c_tier or "standard",
                    "notes": notes or "",
                    "last_test_ok": l_ok,
                    "last_test_ms": l_ms or 0,
                    "last_test_error": l_err or "",
                    "last_tested_at": l_at or "",
                    "updated": updated or "",
                })
            else:
                profiles[agent_id] = {
                    "agent_id": agent_id,
                    "enabled": bool(enabled),
                    "strengths": strengths,
                    "preferred_roles": preferred,
                    "model_override": m_over or "",
                    "reasoning_effort": effort or "",
                    "cost_tier": c_tier or "standard",
                    "notes": notes or "",
                    "last_test_ok": l_ok,
                    "last_test_ms": l_ms or 0,
                    "last_test_error": l_err or "",
                    "last_tested_at": l_at or "",
                    "updated": updated or "",
                }
    except Exception:
        pass

    return profiles


def upsert_agent_profile(conn, agent_id: str, payload: dict) -> dict:
    """Validate and upsert agent profile in wb_agent_profile table."""
    if not is_valid_executor(agent_id, conn):
        raise ValueError(f"非法的执行器 ID: {agent_id}")

    profiles = get_agent_profiles(conn)
    current = profiles.get(agent_id, {
        "enabled": True,
        "strengths": {"coding": 3, "research": 3, "review": 3},
        "preferred_roles": ["coding"],
        "model_override": "",
        "cost_tier": "standard",
        "notes": "",
        "last_test_ok": None,
        "last_test_ms": 0,
        "last_test_error": "",
        "last_tested_at": "",
        "updated": "",
    })

    if "enabled" in payload:
        current["enabled"] = bool(payload["enabled"])
    if "strengths" in payload and isinstance(payload["strengths"], dict):
        validated_strengths = {}
        for k, v in payload["strengths"].items():
            try:
                ival = int(v)
                validated_strengths[str(k)] = max(1, min(5, ival))
            except Exception:
                pass
        if validated_strengths:
            current["strengths"].update(validated_strengths)
    if "preferred_roles" in payload and isinstance(payload["preferred_roles"], list):
        current["preferred_roles"] = [str(r) for r in payload["preferred_roles"]]
    if "model_override" in payload:
        current["model_override"] = str(payload["model_override"])
    if "reasoning_effort" in payload:
        current["reasoning_effort"] = str(payload["reasoning_effort"])
    if "cost_tier" in payload:
        current["cost_tier"] = str(payload["cost_tier"])
    if "notes" in payload:
        current["notes"] = str(payload["notes"])
    if "last_test_ok" in payload:
        current["last_test_ok"] = None if payload["last_test_ok"] is None else int(payload["last_test_ok"])
    if "last_test_ms" in payload:
        current["last_test_ms"] = int(payload["last_test_ms"])
    if "last_test_error" in payload:
        current["last_test_error"] = str(payload["last_test_error"])
    if "last_tested_at" in payload:
        current["last_tested_at"] = str(payload["last_tested_at"])

    current["updated"] = datetime.now(timezone.utc).isoformat()

    cursor = conn.cursor()
    columns = {row[1] for row in cursor.execute("PRAGMA table_info(wb_agent_profile)")}
    if "reasoning_effort" not in columns:
        cursor.execute("ALTER TABLE wb_agent_profile ADD COLUMN reasoning_effort TEXT NOT NULL DEFAULT ''")
    cursor.execute(
        """
        INSERT INTO wb_agent_profile (agent_id, enabled, strengths_json, preferred_roles, model_override, reasoning_effort, cost_tier, notes, last_test_ok, last_test_ms, last_test_error, last_tested_at, updated)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(agent_id) DO UPDATE SET
            enabled=excluded.enabled,
            strengths_json=excluded.strengths_json,
            preferred_roles=excluded.preferred_roles,
            model_override=excluded.model_override,
            reasoning_effort=excluded.reasoning_effort,
            cost_tier=excluded.cost_tier,
            notes=excluded.notes,
            last_test_ok=excluded.last_test_ok,
            last_test_ms=excluded.last_test_ms,
            last_test_error=excluded.last_test_error,
            last_tested_at=excluded.last_tested_at,
            updated=excluded.updated
        """,
        (
            agent_id,
            1 if current["enabled"] else 0,
            json.dumps(current["strengths"], ensure_ascii=False),
            json.dumps(current["preferred_roles"], ensure_ascii=False),
            current["model_override"],
            current["reasoning_effort"],
            current["cost_tier"],
            current["notes"],
            current["last_test_ok"],
            current["last_test_ms"],
            current["last_test_error"],
            current["last_tested_at"],
            current["updated"],
        ),
    )
    conn.commit()
    return current


def is_valid_executor(executor: str, conn=None) -> bool:
    """Check if executor is a valid builtin or custom agent id."""
    if not executor or not isinstance(executor, str):
        return False
    if any(b["id"] == executor for b in BUILTIN_AGENTS):
        return True
    if executor.startswith("custom:"):
        custom_id = executor[7:]
        if not custom_id or not all(c.isalnum() or c in "_-" for c in custom_id):
            return False
        should_close = False
        if conn is None:
            db_path = os.path.join("backend", "workbench.db")
            if not os.path.exists(db_path):
                return False
            try:
                conn = sqlite3.connect(db_path)
                should_close = True
            except Exception:
                return False
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM wb_cli_custom WHERE id = ?", (executor,))
            row = cursor.fetchone()
            return bool(row)
        except Exception:
            return False
        finally:
            if should_close and conn:
                try:
                    conn.close()
                except Exception:
                    pass
    return False


def _model_config(path: Path) -> dict:
    """A broken local catalog must not prevent loading the other CLIs."""
    try:
        raw = path.read_text(encoding="utf-8-sig")
        data = tomllib.loads(raw) if path.suffix == ".toml" else json.loads(raw)
        if isinstance(data, list):
            return {"models": data}
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def _catalog_models(data: dict) -> list[str]:
    rows = data.get("models", [])
    if isinstance(rows, dict):
        rows = list(rows)
    if not isinstance(rows, list):
        return []
    ordered = []
    for row in rows:
        if isinstance(row, str):
            row = {"id": row}
        if not isinstance(row, dict) or row.get("visibility") == "hide":
            continue
        name = row.get("slug") or row.get("id") or row.get("name")
        priority = row.get("priority")
        if isinstance(name, str):
            ordered.append((priority if isinstance(priority, (int, float)) else 9999, name))
    return [name for _, name in sorted(ordered, key=lambda entry: entry[0])]


_CLAUDE_MODELS = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                  "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_SMALL_FAST_MODEL")


def _claude_models(path: Path) -> list:
    data = _model_config(path)
    env = data.get("env")
    env = env if isinstance(env, dict) else {}
    found = [os.getenv(key) for key in _CLAUDE_MODELS]
    found.extend([data.get("model"), *(env.get(key) for key in _CLAUDE_MODELS)])
    if isinstance(data.get("availableModels"), list):
        found.extend(data["availableModels"])
    # Recover only known model fields if an unrelated section (e.g. hooks) is malformed.
    if not data and path.is_file():
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except (OSError, ValueError):
            return found
        for key in ("model", *_CLAUDE_MODELS):
            match = re.search(r'"' + key + r'"\s*:\s*"([^"\\\r\n]+)"', raw)
            if match:
                found.append(match[1])
    return found


_LIVE_MODEL_CACHE: dict[str, list[str]] = {}
_WHICH_CACHE: dict[tuple[str, str, int], tuple[float, str | None]] = {}
_WHICH_CACHE_TTL = 15.0
_MODEL_CACHE_FILE = Path(__file__).resolve().parent.parent / "data" / "cli_models_cache.json"
_AGY_EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max")


def _read_disk_model_cache(agent_id: str) -> list[str]:
    try:
        if not _MODEL_CACHE_FILE.is_file():
            return []
        raw = json.loads(_MODEL_CACHE_FILE.read_text(encoding="utf-8"))
        entry = raw.get(agent_id) if isinstance(raw, dict) else None
        models = entry.get("models") if isinstance(entry, dict) else None
        if isinstance(models, list):
            cleaned = [str(m).strip() for m in models if isinstance(m, str) and m.strip()]
            return list(dict.fromkeys(cleaned))
    except Exception:
        pass
    return []


def _write_disk_model_cache(agent_id: str, models: list[str]) -> None:
    if not models:
        return
    try:
        _MODEL_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        existing = {}
        if _MODEL_CACHE_FILE.is_file():
            try:
                loaded = json.loads(_MODEL_CACHE_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}
        existing[agent_id] = {
            "models": list(dict.fromkeys(models)),
            "updated_at": time.time(),
        }
        tmp = _MODEL_CACHE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, _MODEL_CACHE_FILE)
    except Exception:
        pass


def _resolve_agy_model_and_effort(model: str, effort: str) -> tuple[str, str]:
    """Resolve agy --model and --effort without triggering CLI conflict errors."""
    model = str(model or "").strip()
    effort = str(effort or "").strip().lower()
    if not model:
        return "", effort
    if model.startswith("gemini-pro-orchestrator"):
        return model, ""
    embedded = ""
    base = model
    for suffix in _AGY_EFFORT_SUFFIXES:
        token = f"-{suffix}"
        if model.endswith(token) and len(model) > len(token):
            embedded = suffix
            base = model[:-len(token)]
            break
    if not embedded:
        return model, effort
    if not effort or effort == embedded:
        return model, ""
    candidate = f"{base}-{effort}"
    known = _LIVE_MODEL_CACHE.get("agy") or _read_disk_model_cache("agy")
    if known:
        if candidate in known:
            return candidate, ""
        fallback_order = {
            "max": ("xhigh", "high", "medium"),
            "xhigh": ("high", "medium"),
        }.get(effort, ())
        for alt in fallback_order:
            alt_model = f"{base}-{alt}"
            if alt_model in known:
                return alt_model, ""
        return model, ""
    return candidate, ""


def _cached_which(binary_name: str) -> str | None:
    if not binary_name:
        return None
    key = (binary_name, os.environ.get("PATH", ""), id(shutil.which))
    now_ts = time.monotonic()
    cached = _WHICH_CACHE.get(key)
    if cached is not None and (now_ts - cached[0]) < _WHICH_CACHE_TTL:
        return cached[1]
    resolved = shutil.which(binary_name)
    _WHICH_CACHE[key] = (now_ts, resolved)
    return resolved


def invalidate_probe_cache() -> None:
    _WHICH_CACHE.clear()


def _live_cli_models(agent_id: str) -> list[str]:
    if agent_id == "agy":
        binary = shutil.which("agy") or ""
        if not binary:
            return []
        try:
            proc = subprocess.run(
                [binary, "models"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0 or not proc.stdout:
                return []
        except (OSError, subprocess.SubprocessError):
            return []
        models = []
        for line in proc.stdout.splitlines():
            raw = line.strip()
            if not raw or "\t" not in raw:
                continue
            model_id = raw.split("\t", 1)[0].strip()
            if model_id:
                models.append(model_id)
        models = list(dict.fromkeys(models))
        if models:
            _LIVE_MODEL_CACHE[agent_id] = models
            _write_disk_model_cache(agent_id, models)
        return models
    if agent_id != "codex":
        return []
    binary = ""
    if codex_adapter is not None:
        try:
            binary = codex_adapter.executable() or ""
        except Exception:
            binary = ""
    if not binary:
        binary = shutil.which("codex") or ""
    if not binary:
        return []
    try:
        proc = subprocess.run(
            [binary, "debug", "models"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not proc.stdout:
            return []
        payload = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return []
    if isinstance(payload, list):
        payload = {"models": payload}
    models = list(dict.fromkeys(_catalog_models(payload))) if isinstance(payload, dict) else []
    if models:
        _LIVE_MODEL_CACHE[agent_id] = models
    return models


def refresh_single_cli_models(agent_id: str) -> list[str]:
    """Force-refresh available models for a single CLI agent and persist cache."""
    aid = str(agent_id or "").strip()
    if not aid:
        return []
    _LIVE_MODEL_CACHE.pop(aid, None)
    invalidate_probe_cache()
    return discover_cli_models(aid, refresh=True)


def discover_cli_models(
    agent_id: str,
    fallback_models: list[str] | None = None,
    *,
    refresh: bool = False,
) -> list[str]:
    if refresh:
        live = _live_cli_models(agent_id)
        if live:
            return list(dict.fromkeys(live))
    elif agent_id in _LIVE_MODEL_CACHE:
        return list(_LIVE_MODEL_CACHE[agent_id])
    elif agent_id == "agy":
        disk_cached = _read_disk_model_cache(agent_id)
        if disk_cached:
            _LIVE_MODEL_CACHE[agent_id] = disk_cached
            return list(disk_cached)
    home = Path.home()
    found = []
    if agent_id == "codex":
        root = Path(os.getenv("CODEX_HOME") or home / ".codex").expanduser()
        config = _model_config(root / "config.toml")
        found.append(config.get("model"))
        catalog = config.get("model_catalog_json")
        if isinstance(catalog, str) and catalog.strip() and not catalog.startswith(("//", "\\\\")):
            found.extend(_catalog_models(_model_config(root / os.path.expanduser(catalog))))
        found.extend(_catalog_models(_model_config(root / "models_cache.json")))
        profiles = config.get("profiles")
        if isinstance(profiles, dict):
            found.extend(profile.get("model") for profile in profiles.values() if isinstance(profile, dict))
    elif agent_id == "claude":
        root = Path(os.getenv("CLAUDE_CONFIG_DIR") or home / ".claude")
        found.extend(_claude_models(root / "settings.json"))
        found.extend(_catalog_models(_model_config(root / "models_cache.json")))
    elif agent_id == "agy":
        root = home / ".gemini" / "antigravity-cli"
        config = _model_config(root / "settings.json")
        model = config.get("model")
        found.append(model.get("name") if isinstance(model, dict) else model)
        found.extend(_catalog_models(config))
    elif agent_id in {"qwen", "copilot", "cline", "cursor"}:
        root = home / f".{agent_id}"
        config = _model_config(root / ("config.json" if agent_id == "copilot" else "settings.json"))
        model = config.get("model")
        found.append(model.get("name") if isinstance(model, dict) else model)
        found.extend(_catalog_models(config))
        providers = config.get("modelProviders")
        if isinstance(providers, dict):
            for models in providers.values():
                found.extend(_catalog_models({"models": models}))
        found.extend(_catalog_models(_model_config(root / "models_cache.json")))
    elif agent_id == "opencode":
        root = Path(os.getenv("XDG_CONFIG_HOME") or home / ".config") / "opencode"
        config = _model_config(Path(os.getenv("OPENCODE_CONFIG") or root / "opencode.json"))
        found.extend([config.get("model"), config.get("small_model")])
        providers = config.get("provider")
        if isinstance(providers, dict):
            for provider, spec in providers.items():
                if isinstance(spec, dict):
                    found.extend(f"{provider}/{model}" for model in _catalog_models(spec))
    elif agent_id in {"aider", "goose"}:
        found.append(os.getenv(f"{agent_id.upper()}_MODEL"))
    models = [name.strip() for name in found if isinstance(name, str) and name.strip()]
    return list(dict.fromkeys(models or fallback_models or []))


def build_cli_env_overrides(agent_id: str, *, api_key: str = "", base_url: str = "", protocol: str = "") -> dict[str, str]:
    agent = next((b for b in BUILTIN_AGENTS if b["id"] == agent_id), {})
    env_map = agent.get("api_env_map") or {"api_key": "OPENAI_API_KEY", "base_url": "OPENAI_BASE_URL"}
    if protocol.lower() == "openai" and agent_id not in ("codex", "agy", "claude", "flowpilot-deepseek"):
        env_map = {"api_key": "ANTHROPIC_API_KEY", "base_url": "ANTHROPIC_BASE_URL"}
    result = {}
    if api_key.strip() and env_map.get("api_key"):
        result[env_map["api_key"]] = api_key.strip()
    if base_url.strip():
        if env_map.get("base_url"):
            result[env_map["base_url"]] = base_url.strip()
        if agent_id == "aider":
            result["OPENAI_API_BASE"] = base_url.strip()
            result["OPENAI_BASE_URL"] = base_url.strip()
    return result


def list_agents(
    conn=None,
    probe_versions: bool = False,
    refresh_models: bool = False,
) -> list[dict]:
    """List all builtin and custom CLI agents with optional binary path and version probing."""
    should_close = False
    if conn is None:
        db_path = os.path.join("backend", "workbench.db")
        if os.path.exists(db_path):
            try:
                conn = sqlite3.connect(db_path)
                should_close = True
            except Exception:
                conn = None

    profiles = get_agent_profiles(conn)

    custom_rows = []
    if conn is not None:
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, name, binary, args_template, input_mode, description, created FROM wb_cli_custom"
            )
            custom_rows = cursor.fetchall()
        except Exception:
            pass
        finally:
            if should_close:
                try:
                    conn.close()
                except Exception:
                    pass

    if refresh_models:
        invalidate_probe_cache()

    def models_for(agent_id: str) -> list[str]:
        names = discover_cli_models(agent_id, refresh=refresh_models)
        names.append(profiles.get(agent_id, {}).get("model_override"))
        return list(dict.fromkeys(name.strip() for name in names if name and name.strip()))

    results = []

    for b in BUILTIN_AGENTS:
        b_id = b["id"]
        binary_name = b["binary"]
        binary_path = None
        installed = False

        if b_id == "aliyun" or b_id == "offline":
            installed = True
            binary_path = ""
        elif b_id == "codex" and codex_adapter is not None:
            try:
                binary_path = codex_adapter.executable()
            except Exception:
                binary_path = None
            if not binary_path and binary_name:
                binary_path = _cached_which(binary_name)
            installed = bool(binary_path)
        else:
            if binary_name:
                binary_path = _cached_which(binary_name)
                installed = bool(binary_path)

        version = ""
        if probe_versions and installed and binary_path and b.get("version_args"):
            try:
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                proc = subprocess.run(
                    [binary_path] + b["version_args"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=2,
                    creationflags=creationflags,
                )
                if proc.returncode == 0 and proc.stdout:
                    first_line = proc.stdout.strip().splitlines()
                    if first_line:
                        version = first_line[0].strip()
            except Exception:
                pass

        prof = profiles.get(b_id, {
            "enabled": True,
            "strengths": b.get("default_strengths", {}),
            "preferred_roles": b.get("default_roles", []),
            "model_override": "",
            "cost_tier": "standard",
            "notes": "",
            "last_test_ok": None,
            "last_test_ms": 0,
            "last_test_error": "",
            "last_tested_at": "",
        })

        results.append(
            {
                "id": b_id,
                "name": b["name"],
                "category": b["category"],
                "binary": binary_name,
                "installed": installed,
                "binary_path": binary_path or "",
                "version": version,
                "description": b["description"],
                "color": b.get("color", "#64748b"),
                "custom": False,
                "primary": b.get("primary", False),
                "input_mode": b["input_mode"],
                "args_template": b["exec_args"],
                "models": models_for(b_id),
                "supports_third_party_api": bool(b.get("supports_third_party_api", True)),
                "api_env_map": b.get("api_env_map", {"api_key": "OPENAI_API_KEY", "base_url": "OPENAI_BASE_URL"}),
                "default_model": str(b.get("default_model") or ""),
                "reasoning_efforts": list(b.get("reasoning_efforts") or []),
                "supports_reasoning_effort": bool(b.get("reasoning_efforts")),
                "reasoning_mode": str(b.get("reasoning_mode") or ""),
                "readonly_args": b.get("readonly_args", b["exec_args"]),
                "profile": prof,
            }
        )

    for row in custom_rows:
        c_id, c_name, c_binary, c_args_json, c_input_mode, c_desc, c_created = row
        binary_path = shutil.which(c_binary) if c_binary else None
        installed = bool(binary_path) if c_binary else True

        args_template = []
        try:
            args_template = json.loads(c_args_json)
        except Exception:
            args_template = [c_args_json] if c_args_json else []

        version = ""
        if probe_versions and installed and binary_path:
            try:
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                proc = subprocess.run(
                    [binary_path, "--version"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=2,
                    creationflags=creationflags,
                )
                if proc.returncode == 0 and proc.stdout:
                    first_line = proc.stdout.strip().splitlines()
                    if first_line:
                        version = first_line[0].strip()
            except Exception:
                pass

        prof = profiles.get(c_id, {
            "enabled": True,
            "strengths": {"coding": 3, "research": 3, "review": 3},
            "preferred_roles": ["coding"],
            "model_override": "",
            "cost_tier": "standard",
            "notes": "",
            "last_test_ok": None,
            "last_test_ms": 0,
            "last_test_error": "",
            "last_tested_at": "",
        })

        results.append(
            {
                "id": c_id,
                "name": c_name,
                "category": "cli",
                "binary": c_binary,
                "installed": installed,
                "binary_path": binary_path or "",
                "version": version,
                "description": c_desc,
                "color": "#6366f1",
                "custom": True,
                "primary": False,
                "input_mode": c_input_mode,
                "args_template": args_template,
                "models": models_for(c_id),
                "supports_third_party_api": True,
                "api_env_map": {"api_key": "OPENAI_API_KEY", "base_url": "OPENAI_BASE_URL"},
                "default_model": "",
                "reasoning_efforts": ["low", "medium", "high"] if any("{reasoning_effort}" in str(a) for a in args_template) else [],
                "supports_reasoning_effort": any("{reasoning_effort}" in str(a) for a in args_template),
                "reasoning_mode": "template" if any("{reasoning_effort}" in str(a) for a in args_template) else "",
                "readonly_args": args_template,
                "profile": prof,
            }
        )

    # Sort primary=True agents to the front: codex, claude, agy
    primary_order = {"codex": 0, "claude": 1, "agy": 2}
    def sort_key(item):
        is_pri = item.get("primary", False)
        p_id = item["id"]
        if is_pri:
            return (0, primary_order.get(p_id, 99))
        return (1, p_id)

    results.sort(key=sort_key)
    return results


def add_custom_agent(conn, name: str, binary: str, args_template, input_mode: str = "arg", description: str = "") -> dict:
    """Add a custom CLI agent."""
    if not name or not binary:
        raise ValueError("自定义 Agent 名称与二进制不能为空。")
    if input_mode not in ("arg", "stdin"):
        raise ValueError("input_mode 必须是 'arg' 或 'stdin'。")

    if isinstance(args_template, list):
        args_json = json.dumps(args_template, ensure_ascii=False)
    else:
        args_json = json.dumps([str(args_template)], ensure_ascii=False)
        args_template = [str(args_template)]

    slug = "".join(c.lower() if c.isalnum() else "_" for c in name.strip())
    slug = "_".join(filter(None, slug.split("_")))
    if not slug:
        slug = "agent"
    agent_id = f"custom:{slug}"

    cursor = conn.cursor()
    cursor.execute("SELECT id FROM wb_cli_custom WHERE id = ?", (agent_id,))
    if cursor.fetchone():
        import time
        agent_id = f"custom:{slug}_{int(time.time())}"

    created = datetime.now(timezone.utc).isoformat()
    cursor.execute(
        """
        INSERT INTO wb_cli_custom (id, name, binary, args_template, input_mode, description, created)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (agent_id, name, binary, args_json, input_mode, description, created),
    )
    conn.commit()

    return {
        "id": agent_id,
        "name": name,
        "binary": binary,
        "args_template": args_template,
        "input_mode": input_mode,
        "description": description,
        "created": created,
    }


def delete_custom_agent(conn, agent_id: str) -> bool:
    """Delete a custom agent by id."""
    cursor = conn.cursor()
    cursor.execute("DELETE FROM wb_cli_custom WHERE id = ?", (agent_id,))
    conn.commit()
    return cursor.rowcount > 0


def select_best_agent(conn, role_tag: str = "coding", task_kind: str = "code", fallback: str = "offline", exclude_ids: set[str] | None = None) -> tuple[str, str]:
    """Select the best available agent based on role_tag, strengths, profile, and status."""
    exclude_ids = exclude_ids or set()
    agents = list_agents(conn, probe_versions=False)

    candidates = []
    for ag in agents:
        ag_id = ag["id"]
        if ag_id in exclude_ids:
            continue
        if ag["category"] != "cli":
            continue
        if not ag.get("installed", False) and ag_id not in ("aliyun", "offline"):
            continue
        prof = ag.get("profile", {})
        if not prof.get("enabled", True):
            continue
        last_ok = prof.get("last_test_ok")
        if last_ok == 0:
            continue
        candidates.append(ag)

    if not candidates:
        return (fallback, "本机未检测到可用 CLI，已回退至默认执行器")

    best_agent = None
    best_score = -1
    best_reason = ""

    for ag in candidates:
        ag_id = ag["id"]
        prof = ag.get("profile", {})
        strengths = prof.get("strengths", {})
        preferred = prof.get("preferred_roles", [])
        primary = ag.get("primary", False)
        last_ok = prof.get("last_test_ok")

        role_score = strengths.get(role_tag, strengths.get("coding", 3))
        pref_bonus = 5 if role_tag in preferred else 0
        primary_bonus = 3 if primary else 0
        test_bonus = 4 if last_ok == 1 else 0

        score = role_score * 10 + pref_bonus + primary_bonus + test_bonus

        primary_label = "主力 CLI" if primary else "辅助 CLI"
        reason = f"匹配角色 {role_tag}（评分 {role_score}/5，{primary_label}）"

        if score > best_score:
            best_score = score
            best_agent = ag_id
            best_reason = reason

    if not best_agent:
        return (fallback, "无符合条件的候选 Agent，已回退至默认执行器")

    return (best_agent, best_reason)


def test_cli_agent(conn, agent_id: str, timeout: int = 30, *, model="", reasoning_effort="", env_overrides: dict[str, str] | None = None) -> dict:
    """Test connectivity and execution of a CLI agent."""
    if not is_valid_executor(agent_id, conn):
        raise ValueError(f"非法的执行器 ID: {agent_id}")

    profile = get_agent_profiles(conn).get(agent_id, {}) if conn is not None else {}
    resolved_model = model or profile.get("model_override", "")
    resolved_effort = reasoning_effort or profile.get("reasoning_effort", "")
    tested_at = datetime.now(timezone.utc).isoformat()

    if agent_id == "offline":
        upsert_agent_profile(conn, agent_id, {
            "last_test_ok": 1,
            "last_test_ms": 10,
            "last_test_error": "",
            "last_tested_at": tested_at,
        })
        return {"agent_id": agent_id, "ok": True, "elapsed_ms": 10, "excerpt": "OK", "error": "", "tested_at": tested_at}

    if agent_id == "aliyun":
        ok = True
        err = ""
        if aliyun_adapter is not None:
            try:
                cred = aliyun_adapter.load_credentials(conn)
                if not cred:
                    ok = False
                    err = "未配置阿里云凭证"
            except Exception as e:
                ok = False
                err = str(e)
        else:
            ok = True
            err = ""

        elapsed_ms = 15
        upsert_agent_profile(conn, agent_id, {
            "last_test_ok": 1 if ok else 0,
            "last_test_ms": elapsed_ms,
            "last_test_error": err,
            "last_tested_at": tested_at,
        })
        return {"agent_id": agent_id, "ok": ok, "elapsed_ms": elapsed_ms, "excerpt": "OK" if ok else err, "error": err, "tested_at": tested_at}

    import time
    start_t = time.time()
    tmpdir = tempfile.mkdtemp(prefix="flowpilot_test_")
    output_lines = []

    def on_out(stream_name, line):
        output_lines.append(line)

    try:
        res = execute_cli_agent(
            agent_id,
            "Reply with the single word OK. Do not modify any files.",
            tmpdir,
            timeout=timeout,
            conn=conn,
            mode="readonly",
            model=resolved_model,
            reasoning_effort=resolved_effort,
            env_overrides=env_overrides,
            on_output=on_out,
        )
        elapsed_ms = int((time.time() - start_t) * 1000)
        stdout_txt = res.get("stdout", "")
        excerpt = stdout_txt.strip()[:200] or "OK"

        if conn is not None:
            upsert_agent_profile(conn, agent_id, {
                "last_test_ok": 1,
                "last_test_ms": elapsed_ms,
                "last_test_error": "",
                "last_tested_at": tested_at,
            })
        return {"agent_id": agent_id, "ok": True, "elapsed_ms": elapsed_ms, "excerpt": excerpt, "error": "", "tested_at": tested_at}
    except Exception as e:
        elapsed_ms = int((time.time() - start_t) * 1000)
        err_msg = str(e)
        if conn is not None:
            upsert_agent_profile(conn, agent_id, {
                "last_test_ok": 0,
                "last_test_ms": elapsed_ms,
                "last_test_error": err_msg,
                "last_tested_at": tested_at,
            })
        return {"agent_id": agent_id, "ok": False, "elapsed_ms": elapsed_ms, "excerpt": "", "error": err_msg, "tested_at": tested_at}
    finally:
        try:
            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:
            pass


def build_cli_args(agent_def: dict, prompt: str, cwd: str, *, mode: str = "code", model: str = "", reasoning_effort: str = "", extra_args: list[str] | None = None, resume_session_id: str = "") -> list[str]:
    template = agent_def.get("readonly_args", agent_def.get("exec_args", [])) if mode == "readonly" else agent_def.get("exec_args", [])
    args = [str(arg).replace("{prompt}", prompt).replace("{cwd}", cwd) for arg in template]

    def has_option(flag: str) -> bool:
        return any(arg == flag or str(arg).startswith(flag + "=") for arg in [*args, *(extra_args or [])])

    if agent_def.get("id") == "claude" and ("-p" in args or "--print" in args):
        if not has_option("--output-format"):
            args.extend(["--output-format", "stream-json"])
        if not has_option("--verbose"):
            args.append("--verbose")
    elif agent_def.get("id") == "opencode" and args and args[0] == "run" and not has_option("--format"):
        insert_at = 1 if args and args[0] == "run" else len(args)
        args[insert_at:insert_at] = ["--format", "json"]

    def apply_placeholder(token: str, value: str, flags: tuple[str, ...]):
        nonlocal args
        if any(token in str(arg) for arg in template):
            if value:
                args = [arg.replace(token, value) for arg in args]
            else:
                cleaned = []
                for arg in args:
                    if token in arg:
                        if cleaned and cleaned[-1] in flags:
                            cleaned.pop()
                        continue
                    cleaned.append(arg)
                args = cleaned
            return True
        return False

    model = str(model or "").strip()
    effort = str(reasoning_effort or "").strip()
    if agent_def.get("id") == "agy" or agent_def.get("reasoning_mode") == "agy_effort":
        model, effort = _resolve_agy_model_and_effort(model, effort)
    if not apply_placeholder("{model}", model, ("--model", "-m")) and model:
        if agent_def.get("id") == "codex":
            insertion = ["-c", f'model="{model}"']
            args[-1:-1] = insertion if args and args[-1] == "-" else []
            if not args or args[-1] != "-":
                args.extend(insertion)
        elif agent_def.get("id") not in ("offline", "aliyun"):
            args.extend(["--model", model])

    if not apply_placeholder("{reasoning_effort}", effort, ("--effort", "--reasoning-effort")) and effort:
        if agent_def.get("reasoning_mode") == "codex_config" or agent_def.get("id") == "codex":
            insertion = ["-c", f'model_reasoning_effort="{effort}"']
            if args and args[-1] == "-":
                args[-1:-1] = insertion
            else:
                args.extend(insertion)
        elif agent_def.get("reasoning_mode") in ("claude_effort", "agy_effort") or agent_def.get("id") in ("claude", "agy"):
            args.extend(["--effort", effort])

    if extra_args:
        if agent_def.get("id") == "codex" and args and args[-1] == "-":
            args[-1:-1] = extra_args
        else:
            args.extend(extra_args)
    if resume_session_id:
        if agent_def.get("id") == "claude":
            args.extend(["--resume", resume_session_id])
        elif agent_def.get("id") == "codex" and args and args[0] == "exec":
            args = ["exec", "resume", resume_session_id, *args[1:]]
    return args


def _codex_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, list):
        return "\n".join(part for part in (_codex_text(item) for item in value) if part)
    if isinstance(value, dict):
        for key in ("text", "message", "content", "summary", "reason"):
            if key in value:
                return _codex_text(value[key])
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _codex_event(kind: str, title: str, detail: str = "", data: dict | None = None) -> dict:
    return {
        "kind": kind,
        "title": title,
        "detail": detail,
        "data": data or {},
    }


def _codex_usage(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    usage = {}
    for key in (
        "input_tokens", "cached_input_tokens", "output_tokens", "total_tokens",
        "prompt_tokens", "completion_tokens",
    ):
        value = raw.get(key)
        if isinstance(value, int):
            usage[key] = value
    if "input_tokens" not in usage and "prompt_tokens" in usage:
        usage["input_tokens"] = usage["prompt_tokens"]
    if "output_tokens" not in usage and "completion_tokens" in usage:
        usage["output_tokens"] = usage["completion_tokens"]
    if "total_tokens" not in usage and (
        "input_tokens" in usage or "output_tokens" in usage
    ):
        usage["total_tokens"] = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
    return usage


def _codex_usage_event(usage: dict) -> dict | None:
    if not usage:
        return None
    parts = []
    if "input_tokens" in usage:
        parts.append(f"输入 {usage['input_tokens']}")
    if "output_tokens" in usage:
        parts.append(f"输出 {usage['output_tokens']}")
    if usage.get("cached_input_tokens"):
        parts.append(f"缓存 {usage['cached_input_tokens']}")
    if "total_tokens" in usage:
        parts.append(f"合计 {usage['total_tokens']}")
    return _codex_event("status", "Token 统计", " · ".join(parts), {"usage": usage})


CODEX_IMAGE_ITEM_TYPES = ("imageView", "image_view", "image", "view_image", "viewImage")
_IMAGE_PATH_KEYS = (
    "path", "file_path", "filePath", "image_path", "imagePath", "local_path", "localPath",
)
_IMAGE_URL_KEYS = ("url", "uri", "href", "image_url", "imageUrl", "src")
_IMAGE_NAME_KEYS = ("filename", "file_name", "fileName", "image_name", "imageName")
_IMAGE_MIME_KEYS = (
    "mime", "mime_type", "mimeType", "media_type", "mediaType", "content_type", "contentType",
)
_IMAGE_ATTACHMENT_KEYS = ("attachment_id", "attachmentId")
_IMAGE_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def _safe_image_text(value) -> str:
    if value is None or isinstance(value, (dict, list, tuple, set, bool)):
        return ""
    text = str(value).strip()
    if not text or len(text) > 4096:
        return ""
    lowered = text.lower()
    if lowered.startswith("data:") or "base64," in lowered:
        return ""
    return text


def _pick_image_text(sources: tuple[dict, ...], keys: tuple[str, ...]) -> str:
    for source in sources:
        for key in keys:
            value = _safe_image_text(source.get(key))
            if value:
                return value
    return ""


def codex_image_fields(item: dict) -> list[dict]:
    """Normalize Codex image-view items into safe path/URL/attachment fields."""
    if not isinstance(item, dict):
        return []
    raw_images = item.get("images")
    entries: list[dict] = []
    if isinstance(raw_images, list) and raw_images:
        for entry in raw_images:
            if isinstance(entry, dict):
                entries.append(entry)
            elif _safe_image_text(entry):
                entries.append({"path": entry})
    elif isinstance(raw_images, dict):
        entries.append(raw_images)
    if not entries:
        entries = [item]

    result: list[dict] = []
    seen: set[tuple[tuple[str, str], ...]] = set()
    for entry in entries:
        nested = entry.get("image")
        sources: list[dict] = [entry]
        if entry is not item:
            sources.append(item)
        if isinstance(nested, dict):
            sources.append(nested)
        for container_key in ("file", "source", "metadata"):
            container = entry.get(container_key)
            if isinstance(container, dict):
                sources.append(container)
        sources_tuple = tuple(sources)
        path = _pick_image_text(sources_tuple, _IMAGE_PATH_KEYS)
        url = _pick_image_text(sources_tuple, _IMAGE_URL_KEYS)
        nested_text = _safe_image_text(nested)
        if nested_text:
            if nested_text.lower().startswith(("http://", "https://", "file://")):
                url = url or nested_text
            elif not path and not url:
                path = nested_text
        if path and path.lower().startswith(("http://", "https://", "file://")):
            url = url or path
            path = ""
        filename = _pick_image_text(sources_tuple, _IMAGE_NAME_KEYS)
        mime = _pick_image_text(sources_tuple, _IMAGE_MIME_KEYS)
        attachment_id = _pick_image_text(sources_tuple, _IMAGE_ATTACHMENT_KEYS)
        if not filename and (path or url):
            filename = Path((path or url).split("?", 1)[0].replace("\\", "/")).name
        if not mime and filename:
            mime = _IMAGE_MIME_BY_SUFFIX.get(Path(filename).suffix.lower(), "")
        fields = {
            key: value
            for key, value in {
                "path": path,
                "url": url,
                "filename": filename,
                "mime": mime,
                "attachment_id": attachment_id,
            }.items()
            if value
        }
        if not fields:
            continue
        signature = tuple(sorted(fields.items()))
        if signature in seen:
            continue
        seen.add(signature)
        result.append(fields)
    return result


def _codex_item_events(lifecycle: str, item: dict) -> tuple[list[dict], str, list[str]]:
    events: list[dict] = []
    final_text = ""
    fatal_errors: list[str] = []
    item_type = str(item.get("type") or "")
    item_id = str(item.get("id") or "")

    if item_type in CODEX_IMAGE_ITEM_TYPES:
        if lifecycle != "completed":
            return events, final_text, fatal_errors
        for fields in codex_image_fields(item) or [{}]:
            label = (
                fields.get("filename")
                or fields.get("path")
                or fields.get("url")
                or fields.get("attachment_id")
                or "图像"
            )
            events.append(_codex_event(
                "image",
                "查看图像",
                str(label)[:500],
                {"item_id": item_id, "item_type": item_type, **fields},
            ))
        return events, final_text, fatal_errors

    if item_type == "agent_message":
        text = _codex_text(item.get("text", item.get("content", ""))).strip()
        if text and lifecycle == "completed":
            events.append(_codex_event(
                "text", "模型消息", text,
                {"item_id": item_id, "item_type": item_type, "lifecycle": lifecycle},
            ))
            final_text = text
        return events, final_text, fatal_errors

    if item_type == "reasoning":
        return events, final_text, fatal_errors

    if item_type == "command_execution":
        command = _codex_text(item.get("command") or "").strip()
        if lifecycle == "started":
            events.append(_codex_event(
                "command", "命令开始", command,
                {"item_id": item_id, "phase": "started", "command": command},
            ))
        elif lifecycle == "completed":
            exit_code = item.get("exit_code")
            status = str(item.get("status") or "")
            output = _codex_text(item.get("aggregated_output") or "").strip()
            suffix = []
            if isinstance(exit_code, int):
                suffix.append(f"退出码 {exit_code}")
            elif status:
                suffix.append(status)
            detail = command
            if suffix:
                detail = f"{detail}\n{' · '.join(suffix)}" if detail else " · ".join(suffix)
            events.append(_codex_event(
                "command", "命令结束", detail,
                {
                    "item_id": item_id, "phase": "completed", "command": command,
                    "exit_code": exit_code, "status": status,
                    "output": output[:4000],
                },
            ))
        return events, final_text, fatal_errors

    if item_type == "file_change":
        if lifecycle != "completed":
            return events, final_text, fatal_errors
        raw_changes = item.get("changes") or []
        changes = []
        if isinstance(raw_changes, dict):
            raw_changes = [raw_changes]
        for change in raw_changes if isinstance(raw_changes, list) else []:
            if isinstance(change, dict):
                path = str(change.get("path") or change.get("file") or "").strip()
                kind = str(change.get("kind") or change.get("type") or "update").strip()
            else:
                path = str(change).strip()
                kind = "update"
            if path:
                changes.append({"path": path, "status": kind})
        detail = "\n".join(f"{item['status']} {item['path']}" for item in changes)
        events.append(_codex_event(
            "file_change",
            "文件变更",
            detail or str(item.get("status") or ""),
            {"item_id": item_id, "changes": changes, "status": item.get("status", "")},
        ))
        return events, final_text, fatal_errors

    if item_type in ("mcp_tool_call", "web_search"):
        name = item.get("tool") or item.get("query") or item.get("name") or item_type
        detail = _codex_text(
            item.get("arguments") or item.get("query") or item.get("result") or ""
        ).strip()
        if lifecycle == "completed":
            events.append(_codex_event(
                "tool_call", f"工具调用: {name}", detail[:4000],
                {"item_id": item_id, "item_type": item_type, "status": item.get("status", "")},
            ))
        return events, final_text, fatal_errors

    if item_type == "todo_list":
        if lifecycle != "completed":
            return events, final_text, fatal_errors
        todos = item.get("items") or []
        lines = []
        for todo in todos if isinstance(todos, list) else []:
            if isinstance(todo, dict):
                text = str(todo.get("text") or todo.get("content") or "").strip()
                mark = "x" if todo.get("completed") else " "
                if text:
                    lines.append(f"[{mark}] {text}")
        if lines:
            events.append(_codex_event("progress", "任务清单", "\n".join(lines[:40])))
        return events, final_text, fatal_errors

    if item_type == "error":
        if lifecycle != "completed":
            return events, final_text, fatal_errors
        message = _codex_text(item.get("message") or item.get("error") or item).strip()
        if message:
            events.append(_codex_event("error", "Codex 错误", message, {"fatal": True}))
            fatal_errors.append(message)
        return events, final_text, fatal_errors

    return events, final_text, fatal_errors


def _parse_codex_object(obj: dict) -> tuple[bool, list[dict], str, list[str], dict]:
    typ = str(obj.get("type") or "")
    events: list[dict] = []
    final_text = ""
    fatal_errors: list[str] = []
    usage: dict = {}

    if typ in ("item.started", "item.updated", "item.completed"):
        item = obj.get("item")
        if not isinstance(item, dict):
            return True, events, final_text, fatal_errors, usage
        lifecycle = typ.split(".", 1)[1]
        events, final_text, fatal_errors = _codex_item_events(lifecycle, item)
        return True, events, final_text, fatal_errors, usage

    if typ in CODEX_IMAGE_ITEM_TYPES:
        events, final_text, fatal_errors = _codex_item_events("completed", obj)
        return True, events, final_text, fatal_errors, usage

    if typ in ("agent_message", "assistant_message"):
        text = _codex_text(
            obj.get("message") or obj.get("text") or obj.get("content") or ""
        ).strip()
        if text:
            events.append(_codex_event("text", "模型消息", text, {"item_type": "agent_message"}))
            final_text = text
        return True, events, final_text, fatal_errors, usage

    if typ in ("thread.started", "turn.started"):
        return True, events, final_text, fatal_errors, usage

    if typ == "turn.completed":
        usage = _codex_usage(obj.get("usage") or obj.get("token_usage") or {})
        usage_event = _codex_usage_event(usage)
        if usage_event:
            events.append(usage_event)
        result = _codex_text(obj.get("result") or "").strip()
        if result:
            final_text = result
        return True, events, final_text, fatal_errors, usage

    if typ in ("turn.failed", "error"):
        raw_error = obj.get("error") or obj.get("message") or obj
        if isinstance(raw_error, dict):
            message = _codex_text(
                raw_error.get("message")
                or raw_error.get("detail")
                or raw_error.get("reason")
                or raw_error
            ).strip()
        else:
            message = _codex_text(raw_error).strip()
        message = message or "Codex 返回了明确的错误事件"
        events.append(_codex_event(
            "error",
            "Codex 执行失败" if typ == "turn.failed" else "Codex 错误",
            message,
            {"fatal": True, "event_type": typ},
        ))
        fatal_errors.append(message)
        return True, events, final_text, fatal_errors, usage

    if typ in ("token_count", "usage"):
        raw_usage = obj.get("usage") or obj.get("info") or obj
        if isinstance(raw_usage, dict) and "total_token_usage" in raw_usage:
            raw_usage = raw_usage.get("total_token_usage")
        usage = _codex_usage(raw_usage)
        event = _codex_usage_event(usage)
        if event:
            events.append(event)
        return True, events, final_text, fatal_errors, usage

    return False, events, final_text, fatal_errors, usage


_CONFIG_WARNING = re.compile(
    r"^(?:(?:\[warn(?:ing)?\]|warn(?:ing)?:)\s*)?(?:config(?:uration)?[ _-]warnings?\b|"
    r"(?:experimental|unstable) features enabled:|"
    r"under-development features enabled:|(?:the )?`[^\n`]+` is deprecated\b|"
    r"project config\.toml files are disabled\b|配置警告)",
    re.IGNORECASE,
)


def _is_codex_config_warning(text) -> bool:
    value = str(text or "").strip()
    if not value:
        return False
    if _CONFIG_WARNING.match(value):
        return True
    config = re.search(
        r"config(?:uration)?|setting|option|key|field|配置|设置",
        value,
        re.IGNORECASE,
    )
    ignored = bool(
        re.search(
            r"\b(?:ignor(?:e|ed|ing)|skip(?:ped|ping)?)\b|忽略",
            value,
            re.IGNORECASE,
        )
        and not re.search(
            r"\bnot\s+(?:ignor(?:e|ed|ing)|skip(?:ped|ping)?)\b|(?:不|未)忽略",
            value,
            re.IGNORECASE,
        )
    )
    unknown = re.search(
        r"unrecognized|unknown|unsupported|unused|not (?:recognized|supported|found)|"
        r"不识别|未知",
        value,
        re.IGNORECASE,
    )
    if not (config and unknown):
        return False
    if ignored:
        return True
    return bool(
        re.search(
            r"(?:^|[\s:\[])(?:warn(?:ing)?|警告)(?:[\s:\]]|$)|\[warn(?:ing)?\]",
            value,
            re.IGNORECASE,
        )
    )


def _codex_error_severity(obj: dict) -> str:
    item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
    return str(obj.get("severity") or item.get("severity") or "").strip().lower()


def _codex_stderr_error(stderr: str) -> str:
    for raw in str(stderr or "").splitlines():
        line = raw.strip()
        if not line or _is_codex_config_warning(line):
            continue
        if re.match(
            r"^(?:[^:\n]{1,48}:\s*)?(?:\[error\]|error\s*[:：]|fatal\s*[:：]|"
            r"panic\s*[:：]|exception\s*[:：])",
            line,
            re.IGNORECASE,
        ):
            return line
        if re.search(r"(?:^|[\s:\[])(?:warn(?:ing)?|警告)(?:[\s:\]]|$)", line, re.IGNORECASE):
            continue
    return ""


class CodexOutputParser:
    """Incrementally parse ``codex exec --json`` JSONL output line by line."""

    def __init__(self, *, conflict_codex: bool = False) -> None:
        self.conflict_codex = conflict_codex
        self.events: list[dict] = []
        self.errors: list[str] = []
        self.usage: dict = {}
        self.final_text = ""
        self.structured = False
        self.session_id = ""
        self.config_warning = False
        self.completed = False

    def feed_line(self, line: str) -> dict:
        """Parse one line and return only the fields newly discovered on it."""
        parsed = {
            "recognized": False,
            "structured": False,
            "events": [],
            "text": "",
            "errors": [],
            "usage": {},
            "session_id": "",
        }
        stripped = str(line or "").strip()
        if not stripped:
            return parsed
        try:
            obj = json.loads(stripped)
        except (TypeError, ValueError):
            return parsed
        if not isinstance(obj, dict):
            return parsed
        if obj.get("type") == "thread.started" and obj.get("thread_id"):
            self.session_id = str(obj["thread_id"])
            parsed["session_id"] = self.session_id
        recognized, events, final_text, errors, usage = _parse_codex_object(obj)
        if not recognized:
            return parsed
        self.structured = True
        parsed["recognized"] = True
        parsed["structured"] = True
        if self.conflict_codex:
            typ = obj.get("type")
            if typ == "turn.completed":
                self.completed = True
            if typ == "turn.failed":
                if errors:
                    self.errors.insert(0, errors[0])
            elif errors:
                severity_warning = _codex_error_severity(obj) in ("warning", "warn")
                ignored_warnings = [
                    message for message in errors
                    if _is_codex_config_warning(message) or severity_warning
                ]
                if ignored_warnings:
                    self.config_warning = True
                    warning_set = set(ignored_warnings)
                    events = [
                        _codex_event("progress", "Codex 配置警告", event.get("detail") or "")
                        if event.get("kind") == "error"
                        and (event.get("detail") or "") in warning_set
                        else event
                        for event in events
                    ]
                    errors = [
                        message for message in errors
                        if message not in warning_set
                    ]
        self.events.extend(events)
        if final_text:
            self.final_text = final_text
        for message in errors:
            if message and message not in self.errors:
                self.errors.append(message)
        if usage:
            self.usage = {**self.usage, **usage}
        parsed["events"] = list(events)
        parsed["text"] = final_text
        parsed["errors"] = list(errors)
        parsed["usage"] = dict(usage)
        return parsed

    def result(self) -> dict:
        result = {
            "structured": self.structured,
            "completed": self.completed,
            "text": self.final_text,
            "events": list(self.events),
            "errors": list(self.errors),
            "usage": dict(self.usage),
            "session_id": self.session_id,
        }
        if self.config_warning and not (self.completed or self.final_text or self.errors):
            result["warning_only"] = True
        return result


_IMAGE_BLOCK_TYPES = {
    "image", "input_image", "image_url", "localimage", "local_image",
    "imageview", "image_view", "view_image",
}
_TOOL_CALL_EVENT_TYPES = {
    "tool_call", "tool_use", "function_call", "tool.started",
    "tool.execution_start", "tool_call_started", "tool.call", "tool.call.started",
    "mcp_tool_call", "mcp_tool_use",
}
_TOOL_RESULT_EVENT_TYPES = {
    "tool_result", "function_call_output", "tool.call.completed", "tool.call.failed",
    "tool.execution_complete", "tool.execution_completed", "tool_call_completed",
    "tool_result_event", "mcp_tool_result",
}
_KNOWN_EVENT_TYPES = {
    "system", "init", "session", "session.created", "thread.started", "turn.started",
    "assistant", "assistant_message", "agent_message", "assistant.message", "message",
    "user", "user_message", "user.message", "text", "output_text", "assistant_text",
    "result", "final", "final_result", "completion", "response.completed",
    "turn.completed", "usage", "token_count", "step_start", "step_finish",
    "error", "turn.failed", "failed", "message.started", "message.completed",
    "message.updated", "tool", "tool_call", "tool_use", "tool_result",
    "function_call", "function_call_output", "tool.started", "tool.execution_start",
    "tool.call.started", "tool.call.completed", "tool.call.failed",
    "tool.execution_complete", "tool.execution_completed", "mcp_tool_call",
    "mcp_tool_use", "mcp_tool_result",
}
_COMMAND_TOOL_NAMES = {
    "bash", "shell", "powershell", "pwsh", "cmd", "sh", "zsh", "terminal",
    "command", "exec", "execcommand", "execshellcommand", "runcommand",
    "runshell", "runshellcommand", "executecommand", "executeshellcommand",
    "runterminalcmd", "terminalrun", "localshell", "shellcommand", "bashcommand",
    "powershellcommand", "process", "systemcommand", "runprocess",
}
_FILE_CHANGE_TOOL_NAMES = {
    "edit", "write", "multiedit", "notebookedit", "writefile", "editfile",
    "createfile", "deletefile", "removefile", "movefile", "renamefile",
    "applypatch", "applydiff", "patch", "replace", "strreplace",
    "strreplacebasedittool", "texteditor", "filechange", "filewrite",
    "filedelete", "fileedit", "modifyfile", "updatefile", "savefile",
}
_IMAGE_TOOL_NAMES = {
    "viewimage", "readimage", "imageview", "openimage", "inspectimage",
    "loadimage", "image",
}
_READ_TOOL_NAMES = {"read", "readfile", "openfile", "viewfile", "readtextfile"}
_DATA_IMAGE_RE = re.compile(
    r"data:image/[^;\s\"']+;base64,[A-Za-z0-9+/=\s]{128,}",
    re.IGNORECASE,
)


def _normalized_tool_name(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").strip().lower())


def _safe_int(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _safe_text_value(value) -> str:
    if value is None or isinstance(value, (dict, list, tuple, set, bool)):
        return ""
    return str(value).strip()


def _first_text(mapping: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = _safe_text_value(mapping.get(key))
        if value:
            return value
    return ""


def _first_int(mapping: dict, keys: tuple[str, ...]):
    for key in keys:
        value = _safe_int(mapping.get(key))
        if value is not None:
            return value
    return None


def _maybe_json_object(value):
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped or stripped[0] not in "{[":
        return value
    try:
        return json.loads(stripped)
    except (TypeError, ValueError):
        return value


def _looks_like_image_block(value: dict) -> bool:
    if not isinstance(value, dict):
        return False
    typ = str(value.get("type") or value.get("kind") or "").strip().lower()
    if typ in _IMAGE_BLOCK_TYPES:
        return True
    if any(key in value for key in ("localImage", "local_image", "imageView", "image_view")):
        return True
    source = value.get("source")
    if isinstance(source, dict):
        mime = str(source.get("media_type") or source.get("mime_type") or "").lower()
        if mime.startswith("image/"):
            return True
    return False


def _normalized_image_fields(block, fallback: dict | None = None) -> list[dict]:
    if isinstance(block, str):
        block = {"path": block}
    if not isinstance(block, dict):
        block = {}
    flattened = dict(fallback or {})
    containers = [block]
    for key in (
        "source", "image_url", "input_image", "localImage", "local_image",
        "image", "file", "metadata", "data",
    ):
        nested = block.get(key)
        if isinstance(nested, dict):
            containers.append(nested)
        elif isinstance(nested, str):
            safe = _safe_image_text(nested)
            if not safe:
                continue
            lowered_key = key.lower()
            if lowered_key in ("image_url", "url") or safe.lower().startswith(("http://", "https://", "file://")):
                flattened.setdefault("url", safe)
            elif lowered_key != "data":
                flattened.setdefault("path", safe)

    path_keys = (
        *_IMAGE_PATH_KEYS, "localImage", "local_image", "local_image_path",
        "localImagePath", "notebook_path", "notebookPath",
    )
    url_keys = (*_IMAGE_URL_KEYS,)
    name_keys = (*_IMAGE_NAME_KEYS, "name", "title")
    mime_keys = (*_IMAGE_MIME_KEYS,)
    attachment_keys = (*_IMAGE_ATTACHMENT_KEYS,)
    for key in path_keys:
        for container in containers:
            value = _safe_image_text(container.get(key))
            if not value:
                continue
            if value.lower().startswith(("http://", "https://", "file://")):
                flattened.setdefault("url", value)
            else:
                flattened.setdefault("path", value)
            break
        if flattened.get("path") or flattened.get("url"):
            break
    url = _pick_image_text(tuple(containers), url_keys)
    if url:
        flattened.setdefault("url", url)
    path = _pick_image_text(tuple(containers), path_keys)
    if path:
        if path.lower().startswith(("http://", "https://", "file://")):
            flattened.setdefault("url", path)
        else:
            flattened.setdefault("path", path)
    filename = _pick_image_text(tuple(containers), name_keys)
    if filename:
        flattened.setdefault("filename", filename)
    mime = _pick_image_text(tuple(containers), mime_keys)
    if mime:
        flattened.setdefault("mime", mime)
    attachment_id = _pick_image_text(tuple(containers), attachment_keys)
    if attachment_id:
        flattened.setdefault("attachment_id", attachment_id)
    return codex_image_fields(flattened)


def _extract_images_from_value(value, fallback: dict | None = None, *, depth: int = 0) -> list[dict]:
    if depth > 6 or value is None:
        return []
    if isinstance(value, list):
        images: list[dict] = []
        for item in value:
            images.extend(_extract_images_from_value(item, fallback, depth=depth + 1))
        return images
    if not isinstance(value, dict):
        return []
    if _looks_like_image_block(value):
        fields = _normalized_image_fields(value, fallback)
        return fields or [dict(fallback or {})]
    images: list[dict] = []
    for key in ("images", "content", "parts", "part", "message", "result", "output", "data", "events", "items"):
        nested = value.get(key)
        if isinstance(nested, (dict, list)):
            images.extend(_extract_images_from_value(nested, fallback, depth=depth + 1))
    return images


def _image_label(fields: dict) -> str:
    return (
        str(fields.get("filename") or "")
        or str(fields.get("path") or "")
        or str(fields.get("url") or "")
        or str(fields.get("attachment_id") or "")
        or "图像"
    )[:500]


def _structured_content_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [_structured_content_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict):
        if _looks_like_image_block(value):
            return ""
        typ = str(value.get("type") or "").strip().lower()
        if typ in (
            "thinking", "reasoning", "redacted_thinking", "tool_use", "tool_call",
            "function_call", "tool_result", "function_call_output",
        ):
            return ""
        for key in ("text", "output_text", "content", "message", "delta", "value", "stdout"):
            if key in value:
                text = _structured_content_text(value[key])
                if text:
                    return text
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def _safe_output_text(value, limit: int = 4000) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        text = "\n".join(
            part for part in (
                _structured_content_text(item) if isinstance(item, dict) else _codex_text(item)
                for item in value
            ) if part
        )
    elif isinstance(value, dict):
        text = _structured_content_text(value)
        if not text:
            try:
                text = json.dumps(value, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                text = str(value)
    else:
        text = _codex_text(value)
    text = _DATA_IMAGE_RE.sub("[图像数据已省略]", text).strip()
    return text[:limit]


def _structured_usage(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    candidates: list[dict] = [raw]
    for key in ("usage", "token_usage", "tokenUsage", "tokens"):
        value = raw.get(key)
        if isinstance(value, dict):
            candidates.append(value)
    for container_key in ("message", "part", "state", "data", "properties", "info"):
        container = raw.get(container_key)
        if not isinstance(container, dict):
            continue
        candidates.append(container)
        for key in ("usage", "token_usage", "tokenUsage", "tokens"):
            value = container.get(key)
            if isinstance(value, dict):
                candidates.append(value)

    usage: dict[str, int] = {}

    def put(target: str, value):
        number = _safe_int(value)
        if number is None:
            return
        current = usage.get(target)
        if current is None or (current == 0 and number):
            usage[target] = number

    for source in candidates:
        put("input_tokens", source.get("input_tokens"))
        put("input_tokens", source.get("inputTokens"))
        put("input_tokens", source.get("prompt_tokens"))
        put("input_tokens", source.get("promptTokens"))
        put("output_tokens", source.get("output_tokens"))
        put("output_tokens", source.get("outputTokens"))
        put("output_tokens", source.get("completion_tokens"))
        put("output_tokens", source.get("completionTokens"))
        put("total_tokens", source.get("total_tokens"))
        put("total_tokens", source.get("totalTokens"))
        put("cached_input_tokens", source.get("cached_input_tokens"))
        put("cached_input_tokens", source.get("cachedInputTokens"))
        put("cached_input_tokens", source.get("cache_read_input_tokens"))
        put("cached_input_tokens", source.get("cacheReadInputTokens"))
        cache = source.get("cache")
        if isinstance(cache, dict):
            put("cached_input_tokens", cache.get("read"))
            put("cached_input_tokens", cache.get("read_tokens"))
        if "input" in source and "output" in source and "input_tokens" not in source:
            put("input_tokens", source.get("input"))
            put("output_tokens", source.get("output"))

    if "total_tokens" not in usage and (
        "input_tokens" in usage or "output_tokens" in usage
    ):
        usage["total_tokens"] = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
    return usage


def _collect_nested_containers(obj: dict, *, tool_only: bool = False) -> list[dict]:
    keys = (
        "properties", "part", "data", "message", "state", "metadata", "result",
        "response", "event", "tool", "tool_call", "toolCall", "tool_use", "toolUse",
        "function_call", "functionCall", "function", "mcp_tool_call",
    )
    containers: list[dict] = []
    seen: set[int] = set()

    def visit(value, depth: int):
        if not isinstance(value, dict) or depth > 5 or id(value) in seen:
            return
        seen.add(id(value))
        containers.append(value)
        for key in keys:
            visit(value.get(key), depth + 1)
        if tool_only:
            for key, nested in value.items():
                lower_key = str(key).replace("_", "").replace("-", "").lower()
                if lower_key.endswith("toolcall") or lower_key.endswith("tooluse"):
                    visit(nested, depth + 1)

    visit(obj, 0)
    return containers


def _session_id_from_object(obj: dict) -> str:
    for container in _collect_nested_containers(obj):
        value = _first_text(container, (
            "session_id", "sessionID", "sessionId", "thread_id", "threadId",
            "conversation_id", "conversationId",
        ))
        if value:
            return value
    return ""


def _cwd_from_object(obj: dict) -> str:
    for container in _collect_nested_containers(obj):
        value = _first_text(container, (
            "cwd", "working_directory", "workingDirectory", "workdir", "workDir",
            "directory", "workdir_path", "cwd_path",
        ))
        if value:
            return value
    return ""


def _event_type(obj: dict) -> str:
    return str(obj.get("type") or obj.get("eventType") or "").strip()


def _looks_like_structured_event(obj: dict) -> bool:
    typ = _event_type(obj).lower()
    if typ in _KNOWN_EVENT_TYPES:
        return True
    if typ.startswith((
        "assistant.", "user.", "message.", "tool.", "tool_", "response.",
        "session.", "turn.", "step_", "function.", "mcp.",
    )):
        return True
    role = str(obj.get("role") or "").lower()
    if role in ("assistant", "user", "tool"):
        return True
    if isinstance(obj.get("message"), dict) and (
        obj["message"].get("role") or obj["message"].get("content") is not None
    ):
        return True
    if isinstance(obj.get("content"), list) and obj["content"] and all(
        isinstance(item, (str, dict)) for item in obj["content"]
    ):
        return True
    if ("result" in obj or "output_text" in obj) and (
        "usage" in obj or "session_id" in obj or "sessionID" in obj or not typ
    ):
        return True
    return False


def _is_tool_event_type(typ: str, obj: dict) -> bool:
    if typ in _TOOL_CALL_EVENT_TYPES or typ in _TOOL_RESULT_EVENT_TYPES:
        return True
    if typ.endswith((".tool_call", ".tool_use", ".tool_result", ".function_call")):
        return True
    part = obj.get("part")
    if isinstance(part, dict) and str(part.get("type") or "").lower() in (
        "tool", "tool_use", "tool_call", "tool_result",
    ):
        return True
    if any(isinstance(obj.get(key), dict) for key in ("tool_call", "toolCall", "tool_use", "toolUse")):
        return True
    return False


def _is_result_event_type(typ: str, obj: dict) -> bool:
    if typ in (
        "result", "final", "final_result", "completion", "response.completed",
        "turn.completed", "step_finish",
    ) or typ.endswith((".result", ".finish")):
        return True
    if not typ and "result" in obj and not isinstance(obj.get("content"), list):
        return True
    return False


def _is_error_result(obj: dict) -> bool:
    if obj.get("is_error") or obj.get("isError"):
        return True
    subtype = str(obj.get("subtype") or "").lower()
    status = str(obj.get("status") or "").lower()
    if subtype in ("error", "failed", "failure") or status in ("error", "failed", "failure"):
        return True
    data = obj.get("data")
    if isinstance(data, dict) and (data.get("is_error") or data.get("isError")):
        return True
    return False


def _content_blocks_from_message(obj: dict):
    candidates: list[dict] = [obj]
    message = obj.get("message")
    if isinstance(message, dict):
        candidates.insert(0, message)
    data = obj.get("data")
    if isinstance(data, dict):
        candidates.append(data)
        if isinstance(data.get("message"), dict):
            candidates.insert(0, data["message"])
    for candidate in candidates:
        if "content" in candidate:
            return candidate.get("content")
        if "text" in candidate and isinstance(candidate.get("text"), str):
            return candidate.get("text")
    part = obj.get("part")
    if isinstance(part, dict):
        if "text" in part:
            return part.get("text")
        if "content" in part:
            return part.get("content")
    return None


def _result_text_from_object(obj: dict) -> str:
    for key in ("result", "output_text", "content", "output", "text", "message"):
        if key in obj:
            text = _structured_content_text(obj.get(key))
            if text:
                return text
    for key in ("data", "response", "message", "part"):
        nested = obj.get(key)
        if isinstance(nested, dict):
            for inner in ("result", "output_text", "content", "output", "text", "message"):
                if inner in nested:
                    text = _structured_content_text(nested.get(inner))
                    if text:
                        return text
    return ""


def _error_message_from_object(obj: dict, fallback: str = "") -> str:
    nested = obj.get("error")
    if isinstance(nested, dict):
        message = _first_text(nested, ("message", "detail", "reason", "error", "text"))
        if message:
            return message
    elif nested:
        message = _safe_text_value(nested)
        if message:
            return message
    for key in ("message", "detail", "reason", "error", "result", "content"):
        value = _safe_text_value(obj.get(key))
        if value:
            return value
    data = obj.get("data")
    if isinstance(data, dict):
        for key in ("message", "detail", "reason", "error", "content"):
            value = _safe_text_value(data.get(key))
            if value:
                return value
    return str(fallback or "CLI 返回了错误事件").strip()


def _pick_from_containers(containers: list[dict], keys: tuple[str, ...]):
    for container in containers:
        for key in keys:
            if key not in container:
                continue
            value = container.get(key)
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue
            return value
    return None


def _infer_tool_name_from_key(key: str) -> str:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key))
    text = re.sub(r"[-_ ]*(?:tool_?call|tool_?use)$", "", text, flags=re.IGNORECASE)
    return text.strip("_- ")


def _infer_tool_name(containers: list[dict], event_type: str) -> str:
    value = _pick_from_containers(containers, (
        "tool_name", "toolName", "function_name", "functionName", "name", "tool",
    ))
    name = _safe_text_value(value)
    if name:
        return name
    for container in containers:
        for key, nested in container.items():
            lower = str(key).replace("_", "").replace("-", "").lower()
            if isinstance(nested, dict) and (lower.endswith("toolcall") or lower.endswith("tooluse")):
                inferred = _infer_tool_name_from_key(key)
                if inferred:
                    return inferred
    return ""


def _command_from_sources(sources: list[dict]):
    value = _pick_from_containers(sources, (
        "command", "cmd", "script", "shell_command", "shellCommand",
        "command_line", "commandLine", "executable",
    ))
    if isinstance(value, list):
        return " ".join(str(item) for item in value if item is not None).strip()
    return _safe_text_value(value)


def _tool_status_phase(status: str, event_type: str, obj: dict, output_present: bool) -> str:
    lowered = str(status or "").strip().lower()
    if lowered in ("pending", "running", "in_progress", "started", "start", "queued"):
        return "started"
    if lowered in ("completed", "complete", "success", "succeeded", "done", "exited"):
        if event_type in ("tool.execution_start", "tool.started", "tool.call.started"):
            return "started"
        return "completed"
    if lowered in ("failed", "failure", "error", "cancelled", "canceled", "timeout", "killed"):
        return "completed"
    if event_type in ("tool.execution_start", "tool.started", "tool.call.started", "tool_call_started"):
        return "started"
    if event_type in _TOOL_RESULT_EVENT_TYPES:
        return "completed"
    subtype = str(obj.get("subtype") or "").lower()
    if subtype in ("started", "start", "in_progress", "running"):
        return "started"
    if subtype in ("completed", "complete", "success", "error", "failed"):
        return "completed"
    if event_type in ("tool_result", "function_call_output"):
        return "completed"
    return "completed" if output_present else "started"


def _extract_changes_from_sources(sources: list[dict], tool_name: str, args) -> list[dict]:
    changes: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add_change(path: str, status: str):
        path = _safe_text_value(path)
        if not path:
            return
        status = _safe_text_value(status) or "update"
        key = (path, status)
        if key in seen:
            return
        seen.add(key)
        changes.append({"path": path, "status": status})

    normalized_tool = _normalized_tool_name(tool_name)
    default_status = (
        "delete" if "delete" in normalized_tool or "remove" in normalized_tool
        else "create" if "create" in normalized_tool or normalized_tool == "writefile"
        else "update"
    )

    for source in sources:
        raw_changes = None
        for key in ("changes", "file_changes", "fileChanges", "files"):
            if key in source:
                raw_changes = source.get(key)
                if raw_changes:
                    break
        if isinstance(raw_changes, dict):
            if any(key in raw_changes for key in ("path", "file", "file_path", "filePath")):
                raw_changes = [raw_changes]
            else:
                for path, status in raw_changes.items():
                    add_change(path, _safe_text_value(status) or default_status)
                continue
        if isinstance(raw_changes, list):
            for entry in raw_changes:
                if isinstance(entry, dict):
                    path = _first_text(entry, (
                        "path", "file", "file_path", "filePath", "notebook_path",
                        "notebookPath", "target_file", "targetFile", "filename",
                    ))
                    status = _first_text(entry, ("status", "kind", "type", "operation")) or default_status
                    add_change(path, status)
                else:
                    add_change(_safe_text_value(entry), default_status)

    if not changes:
        path_value = _pick_from_containers(sources, (
            "file_path", "filePath", "notebook_path", "notebookPath",
            "target_file", "targetFile", "absolute_path", "absolutePath",
            "path", "filename", "file",
        ))
        if isinstance(path_value, list):
            for path in path_value:
                add_change(_safe_text_value(path), default_status)
        else:
            add_change(_safe_text_value(path_value), default_status)

    if not changes and _normalized_tool_name(tool_name) in ("applypatch", "patch"):
        patch_text = _safe_text_value(args)
        for match in re.finditer(
            r"\*\*\*\s*(Add|Update|Delete)\s+File:\s*([^\r\n]+)",
            patch_text,
            re.IGNORECASE,
        ):
            status = {"add": "create", "update": "update", "delete": "delete"}.get(
                match.group(1).lower(), "update",
            )
            add_change(match.group(2).strip(), status)
    return changes


class StructuredOutputParser:
    """Incrementally normalize Codex, Claude Code, OpenCode and generic CLI JSON events."""

    def __init__(self, executor_id: str = "", *, conflict_codex: bool = False) -> None:
        self.executor_id = str(executor_id or "").strip().lower()
        self._codex_parser = (
            CodexOutputParser(conflict_codex=conflict_codex)
            if self.executor_id == "codex" or self.executor_id.startswith("codex:")
            else None
        )
        self.events: list[dict] = []
        self.errors: list[str] = []
        self.usage: dict = {}
        self.final_text = ""
        self.structured = False
        self.session_id = ""
        self.cwd = ""
        self.completed = False
        self._raw_lines: list[str] = []
        self._whole_text = ""
        self._pending_tools: dict[str, dict] = {}
        self._pending_order: list[str] = []
        self._emitted_tool_keys: set[tuple[str, str]] = set()
        self._emitted_image_calls: set[tuple[str, str]] = set()
        self._emitted_text_values: set[str] = set()
        self._sequence = 0
        self._new_events: list[dict] = []
        self._line_text = ""
        self._line_errors: list[str] = []
        self._line_usage: dict = {}

    def _push_event(self, event: dict):
        self.events.append(event)
        self._new_events.append(event)

    def _push_error(self, message: str, *, title: str = "CLI 错误", event_type: str = ""):
        message = str(message or "").strip()
        if not message:
            return
        self._push_event(_codex_event(
            "error", title, message,
            {"fatal": True, "event_type": event_type},
        ))
        if message not in self.errors:
            self.errors.append(message)
        if message not in self._line_errors:
            self._line_errors.append(message)

    def _emit_text(self, text: str, *, title: str = "模型消息") -> str:
        text = str(text or "").strip()
        if not text:
            return ""
        self.final_text = text
        self._line_text = text
        if text not in self._emitted_text_values:
            self._emitted_text_values.add(text)
            self._push_event(_codex_event(
                "text", title, text,
                {"item_type": "assistant_message"},
            ))
        return text

    def _emit_image(self, fields: dict, *, item_id: str = "", item_type: str = "image", call_id: str = ""):
        fields = {
            key: value for key, value in (fields or {}).items()
            if key in ("path", "url", "filename", "mime", "attachment_id") and value
        }
        if not (fields.get("path") or fields.get("url") or fields.get("attachment_id")):
            return
        signature = json.dumps(fields, ensure_ascii=False, sort_keys=True)
        if call_id:
            dedupe = (call_id, signature)
            if dedupe in self._emitted_image_calls:
                return
            self._emitted_image_calls.add(dedupe)
        self._push_event(_codex_event(
            "image", "查看图像", _image_label(fields),
            {
                "item_id": item_id,
                "call_id": call_id,
                "item_type": item_type,
                **fields,
            },
        ))

    def _emit_images_from_content(self, value, *, fallback: dict | None = None, item_id: str = "", call_id: str = ""):
        for fields in _extract_images_from_value(value, fallback):
            self._emit_image(fields, item_id=item_id, call_id=call_id)

    def _update_context(self, obj: dict):
        session_id = _session_id_from_object(obj)
        if session_id:
            self.session_id = session_id
        cwd = _cwd_from_object(obj)
        if cwd:
            self.cwd = cwd

    def _build_tool_info(self, obj: dict, *, event_type: str = "", force_phase: str = "") -> dict:
        containers = _collect_nested_containers(obj, tool_only=True)
        args_value = _pick_from_containers(containers, (
            "input", "arguments", "args", "parameters", "params",
            "tool_input", "toolInput", "tool_args", "toolArgs",
        ))
        args = _maybe_json_object(args_value)
        args_dict = args if isinstance(args, dict) else {}
        search_sources = [args_dict, *containers] if args_dict else list(containers)
        tool_name = _infer_tool_name(containers, event_type)
        call_id = _safe_text_value(_pick_from_containers(containers, (
            "callID", "call_id", "callId", "tool_use_id", "toolUseId",
            "tool_call_id", "toolCallId", "item_id", "itemId", "id",
        )))
        command = _command_from_sources(search_sources)
        if not command and isinstance(args_value, str):
            command = _safe_text_value(args_value)
        cwd = ""
        for source in search_sources:
            cwd = _first_text(source, (
                "cwd", "working_directory", "workingDirectory", "workdir", "workDir",
                "directory", "workdir_path", "cwd_path",
            ))
            if cwd:
                break
        if not cwd:
            cwd = self.cwd
        output_value = _pick_from_containers(containers, (
            "output", "result", "content", "stdout", "aggregated_output",
            "text", "message", "error", "stderr",
        ))
        exit_code = None
        for source in search_sources:
            exit_code = _first_int(source, (
                "exit_code", "exitCode", "exit", "return_code", "returnCode",
                "status_code", "statusCode",
            ))
            if exit_code is not None:
                break
            nested_result = source.get("result")
            if isinstance(nested_result, dict):
                exit_code = _first_int(nested_result, (
                    "exit_code", "exitCode", "exit", "return_code", "returnCode",
                ))
                if exit_code is not None:
                    break
            metadata = source.get("metadata")
            if isinstance(metadata, dict):
                exit_code = _first_int(metadata, (
                    "exit_code", "exitCode", "exit", "return_code", "returnCode",
                ))
                if exit_code is not None:
                    break
        status = ""
        for source in containers:
            status = _first_text(source, ("status", "phase", "subtype", "outcome"))
            if status:
                break
        is_error = bool(
            obj.get("is_error") or obj.get("isError")
            or any(container.get("is_error") or container.get("isError") for container in containers)
        )
        for source in search_sources:
            success = source.get("success")
            if isinstance(success, bool):
                is_error = is_error or not success
                if not status:
                    status = "completed" if success else "failed"
                break
        output_text = _safe_output_text(output_value) if output_value is not None else ""
        phase = force_phase or _tool_status_phase(
            status, event_type, obj, bool(output_text),
        )
        if phase == "completed":
            if is_error or (isinstance(exit_code, int) and exit_code != 0):
                if str(status).lower() not in (
                    "failed", "failure", "error", "cancelled", "canceled", "timeout",
                ):
                    status = "failed"
            status = status or "completed"
        else:
            status = status or "started"
        if phase == "completed" and exit_code is None and not is_error:
            match = re.search(
                r"(?im)^(?:exit code|exit_code|process exited with code)\s*[:=]?\s*(-?\d+)\b",
                output_text,
            )
            if match:
                exit_code = int(match.group(1))
        return {
            "name": tool_name,
            "normalized_name": _normalized_tool_name(tool_name),
            "call_id": call_id,
            "args": args,
            "args_dict": args_dict,
            "command": command,
            "cwd": cwd,
            "output_value": output_value,
            "output_text": output_text,
            "exit_code": exit_code,
            "status": status,
            "is_error": is_error,
            "phase": phase,
            "event_type": event_type,
            "containers": containers,
            "search_sources": search_sources,
        }

    def _find_pending_tool(self, info: dict):
        call_id = str(info.get("call_id") or "")
        if call_id and call_id in self._pending_tools:
            self._pending_order = [key for key in self._pending_order if key != call_id]
            return self._pending_tools.pop(call_id)
        name = info.get("normalized_name") or ""
        if name:
            for key in reversed(list(self._pending_order)):
                pending = self._pending_tools.get(key)
                if pending and pending.get("normalized_name") == name:
                    self._pending_order = [item for item in self._pending_order if item != key]
                    return self._pending_tools.pop(key)
        return None

    def _merge_tool_info(self, pending: dict | None, info: dict) -> dict:
        if not pending:
            return info
        merged = dict(pending)
        for key, value in info.items():
            if value not in (None, "", {}, []):
                if key in ("containers", "search_sources"):
                    merged[key] = [*info.get(key, []), *pending.get(key, [])]
                else:
                    merged[key] = value
            elif key not in merged:
                merged[key] = value
        merged["normalized_name"] = _normalized_tool_name(merged.get("name"))
        return merged

    def _tool_category(self, info: dict) -> str:
        normalized = info.get("normalized_name") or _normalized_tool_name(info.get("name"))
        if normalized in _COMMAND_TOOL_NAMES:
            return "command"
        if normalized in _IMAGE_TOOL_NAMES:
            return "image"
        if normalized in _READ_TOOL_NAMES:
            for source in info.get("search_sources") or []:
                path = _first_text(source, (
                    "file_path", "filePath", "path", "localImage", "local_image",
                ))
                if path:
                    suffix = Path(path.split("?", 1)[0]).suffix.lower()
                    if suffix in _IMAGE_MIME_BY_SUFFIX:
                        return "image"
        if normalized in _FILE_CHANGE_TOOL_NAMES:
            return "file_change"
        return "tool"

    def _emit_command_event(self, info: dict):
        call_id = info.get("call_id") or ""
        item_id = call_id or f"command-{self._sequence}"
        phase = info.get("phase") or "completed"
        dedupe = (call_id, phase) if call_id else None
        if dedupe and dedupe in self._emitted_tool_keys:
            return
        if dedupe:
            self._emitted_tool_keys.add(dedupe)
        command = info.get("command") or info.get("name") or ""
        data = {
            "item_id": item_id,
            "call_id": call_id,
            "item_type": info.get("name") or "command",
            "phase": phase,
            "command": command,
            "cwd": info.get("cwd") or "",
            "status": info.get("status") or phase,
            "exit_code": info.get("exit_code"),
        }
        if info.get("output_text"):
            data["output"] = info["output_text"]
        title = "命令开始" if phase == "started" else "命令结束"
        self._push_event(_codex_event("command", title, command, data))

    def _emit_file_change_event(self, info: dict):
        call_id = info.get("call_id") or ""
        if call_id and (call_id, "file_change") in self._emitted_tool_keys:
            return
        changes = _extract_changes_from_sources(
            info.get("search_sources") or info.get("containers") or [],
            str(info.get("name") or ""),
            info.get("args"),
        )
        if not changes:
            return
        if call_id:
            self._emitted_tool_keys.add((call_id, "file_change"))
        detail = "\n".join(f"{item['status']} {item['path']}" for item in changes)
        self._push_event(_codex_event(
            "file_change",
            "文件变更",
            detail,
            {
                "item_id": call_id or f"file-{self._sequence}",
                "call_id": call_id,
                "item_type": info.get("name") or "file_change",
                "changes": changes,
                "status": info.get("status") or "completed",
            },
        ))

    def _emit_image_tool_event(self, info: dict):
        call_id = info.get("call_id") or ""
        fallback = {}
        for source in info.get("search_sources") or []:
            fields = _normalized_image_fields(source, fallback)
            if fields:
                fallback = fields[0]
                break
        if fallback:
            self._emit_image(
                fallback,
                item_id=call_id or f"image-{self._sequence}",
                item_type=info.get("name") or "image",
                call_id=call_id,
            )
        self._emit_images_from_content(
            info.get("output_value"),
            fallback=fallback,
            item_id=call_id or f"image-{self._sequence}",
            call_id=call_id,
        )

    def _emit_tool_result_event(self, info: dict):
        name = info.get("name") or "工具"
        call_id = info.get("call_id") or ""
        detail = info.get("output_text") or info.get("status") or name
        self._push_event(_codex_event(
            "tool_result",
            f"工具结果: {name}",
            detail[:4000],
            {
                "item_id": call_id or f"tool-{self._sequence}",
                "call_id": call_id,
                "item_type": name,
                "status": info.get("status") or "completed",
                "exit_code": info.get("exit_code"),
                "output": info.get("output_text") or "",
            },
        ))

    def _handle_tool_event(self, obj: dict, *, event_type: str = "", force_phase: str = ""):
        info = self._build_tool_info(obj, event_type=event_type, force_phase=force_phase)
        pending = self._find_pending_tool(info)
        merged = self._merge_tool_info(pending, info)
        call_id = merged.get("call_id") or ""
        phase = merged.get("phase") or "completed"
        if phase == "started" and call_id:
            self._pending_tools[call_id] = merged
            self._pending_order.append(call_id)
        elif not call_id:
            self._sequence += 1

        category = self._tool_category(merged)
        if category == "command":
            self._emit_command_event(merged)
            self._emit_images_from_content(
                merged.get("output_value"),
                item_id=call_id or f"image-{self._sequence}",
                call_id=call_id,
            )
            return
        if category == "image":
            self._emit_image_tool_event(merged)
            return
        if category == "file_change":
            self._emit_file_change_event(merged)
            if phase == "completed" and merged.get("is_error"):
                self._emit_tool_result_event(merged)
            return

        tool_key = (call_id, "tool_call") if call_id else None
        if phase == "started":
            if not tool_key or tool_key not in self._emitted_tool_keys:
                if tool_key:
                    self._emitted_tool_keys.add(tool_key)
                arguments = merged.get("args")
                detail = (
                    _safe_output_text(arguments)
                    if isinstance(arguments, (dict, list))
                    else _safe_text_value(arguments)
                )
                self._push_event(_codex_event(
                    "tool_call",
                    f"工具调用: {merged.get('name') or '工具'}",
                    detail[:4000],
                    {
                        "item_id": call_id or f"tool-{self._sequence}",
                        "call_id": call_id,
                        "item_type": merged.get("name") or "tool",
                        "status": merged.get("status") or "started",
                    },
                ))
            return

        self._emit_tool_result_event(merged)

    def _handle_content_blocks(self, content, *, assistant: bool):
        if isinstance(content, str):
            if assistant:
                self._emit_text(content)
            return
        if not isinstance(content, list):
            if assistant and content is not None:
                self._emit_text(_structured_content_text(content))
            return
        assistant_parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                if assistant:
                    assistant_parts.append(block)
                continue
            if not isinstance(block, dict):
                continue
            typ = str(block.get("type") or block.get("kind") or "").strip().lower()
            if typ in ("text", "output_text", "input_text"):
                if assistant:
                    text = _structured_content_text(block)
                    if text:
                        assistant_parts.append(text)
                continue
            if typ in ("thinking", "reasoning", "redacted_thinking"):
                continue
            if typ in ("tool_use", "tool_call", "function_call", "mcp_tool_call", "mcp_tool_use"):
                self._handle_tool_event(block, event_type="tool_use", force_phase="started")
                continue
            if typ in ("tool_result", "function_call_output", "mcp_tool_result"):
                self._handle_tool_event(block, event_type="tool_result", force_phase="completed")
                continue
            if _looks_like_image_block(block):
                for fields in _normalized_image_fields(block) or [{}]:
                    self._emit_image(fields, item_type=typ or "image")
                continue
            nested_content = block.get("content")
            if isinstance(nested_content, (list, str)):
                self._handle_content_blocks(nested_content, assistant=assistant)
        if assistant_parts:
            self._emit_text("\n".join(part.strip() for part in assistant_parts if part.strip()))

    def _handle_tool_calls_list(self, obj: dict):
        for container in _collect_nested_containers(obj):
            calls = container.get("tool_calls") or container.get("toolCalls")
            if not isinstance(calls, list):
                continue
            for call in calls:
                if isinstance(call, dict):
                    self._handle_tool_event(call, event_type="tool_call", force_phase="started")

    def _parse_event(self, obj: dict) -> tuple[bool, dict]:
        typ = _event_type(obj)
        low = typ.lower()
        role = str(obj.get("role") or "").strip().lower()
        message = obj.get("message")
        if isinstance(message, dict) and message.get("role"):
            role = str(message.get("role") or "").strip().lower()
        if not role and isinstance(obj.get("data"), dict):
            role = str(obj["data"].get("role") or "").strip().lower()

        recognized = _looks_like_structured_event(obj)
        self.structured = self.structured or recognized
        self._update_context(obj)
        usage: dict = {}
        if (
            low in (
                "result", "final", "final_result", "completion", "response.completed",
                "turn.completed", "step_finish", "usage", "token_count",
            )
            or (not typ and isinstance(obj.get("usage"), dict))
        ):
            usage = _structured_usage(obj)
            if usage:
                self.usage = {**self.usage, **usage}
                self._line_usage.update(usage)
                usage_event = _codex_usage_event(usage)
                if usage_event:
                    self._push_event(usage_event)

        if _is_tool_event_type(low, obj):
            self._handle_tool_event(obj, event_type=low)
            self._handle_tool_calls_list(obj)
            return True, {}

        if low in ("error", "turn.failed", "failed") or low.endswith(".error"):
            self._push_error(
                _error_message_from_object(obj),
                title="CLI 执行失败" if low == "turn.failed" else "CLI 错误",
                event_type=low,
            )
            return True, {}

        if _is_result_event_type(low, obj):
            self.completed = True
            text = _result_text_from_object(obj)
            if _is_error_result(obj):
                self._push_error(
                    _error_message_from_object(obj, text),
                    title="CLI 执行失败",
                    event_type=low,
                )
            elif text:
                self._emit_text(text, title="模型消息")
            self._emit_images_from_content(obj)
            self._handle_tool_calls_list(obj)
            return True, usage

        part = obj.get("part")
        part_type = str(part.get("type") or "").strip().lower() if isinstance(part, dict) else ""
        is_message_event = (
            low in (
                "assistant", "assistant_message", "agent_message", "assistant.message",
                "message", "message.updated", "message.completed", "user", "user_message",
                "user.message", "text", "assistant_text", "output_text",
            )
            or role in ("assistant", "user", "tool")
            or part_type in ("text", "message")
        )
        if is_message_event:
            content = _content_blocks_from_message(obj)
            assistant_message = role not in ("user", "tool") and low not in (
                "user", "user_message", "user.message",
            )
            if content is not None:
                self._handle_content_blocks(content, assistant=assistant_message)
            elif part_type == "text":
                text = _first_text(part or {}, ("text", "content"))
                if text:
                    self._emit_text(text)
            else:
                self._emit_images_from_content(obj)
            self._handle_tool_calls_list(obj)
            return True, usage

        wrapper_recognized = False
        for key in ("events", "messages", "items", "records", "steps"):
            wrapper = obj.get(key)
            if isinstance(wrapper, list):
                for item in wrapper:
                    wrapper_recognized = self._feed_value(item) or wrapper_recognized
        if wrapper_recognized:
            return True, usage

        data = obj.get("data")
        if isinstance(data, dict) and _looks_like_structured_event(data):
            return self._parse_event(data)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    recognized = self._feed_value(item) or recognized
            return recognized, usage
        return recognized, usage

    def _feed_value(self, obj) -> bool:
        if isinstance(obj, list):
            recognized = False
            for item in obj:
                recognized = self._feed_value(item) or recognized
            return recognized
        if not isinstance(obj, dict):
            return False
        recognized, _usage = self._parse_event(obj)
        return bool(recognized)

    def feed_line(self, line: str) -> dict:
        if self._codex_parser is not None:
            return self._codex_parser.feed_line(line)
        self._raw_lines.append(str(line or ""))
        parsed = {
            "recognized": False,
            "structured": False,
            "events": [],
            "text": "",
            "errors": [],
            "usage": {},
            "session_id": "",
        }
        stripped = str(line or "").strip()
        if not stripped:
            return parsed
        try:
            obj = json.loads(stripped)
        except (TypeError, ValueError):
            return parsed
        self._new_events = []
        self._line_text = ""
        self._line_errors = []
        self._line_usage = {}
        before_structured = self.structured
        recognized = self._feed_value(obj)
        if not recognized:
            self.structured = before_structured
            return parsed
        parsed.update({
            "recognized": True,
            "structured": self.structured,
            "events": list(self._new_events),
            "text": self._line_text,
            "errors": list(self._line_errors),
            "usage": dict(self._line_usage),
            "session_id": self.session_id,
        })
        return parsed

    def feed_text(self, text: str) -> dict:
        if self._codex_parser is not None:
            for line in str(text or "").splitlines():
                self._codex_parser.feed_line(line)
            return self._codex_parser.result()
        raw = str(text or "")
        self._whole_text = raw
        try:
            obj = json.loads(raw)
        except (TypeError, ValueError):
            for line in raw.splitlines():
                self.feed_line(line)
        else:
            self._raw_lines = [raw]
            self._new_events = []
            self._line_text = ""
            self._line_errors = []
            self._line_usage = {}
            self._feed_value(obj)
        return self.result()

    def result(self) -> dict:
        if self._codex_parser is not None:
            return self._codex_parser.result()
        text = self.final_text
        if not self.structured:
            raw = self._whole_text or "\n".join(self._raw_lines)
            text = raw.strip()
        return {
            "structured": self.structured,
            "completed": self.completed,
            "text": text,
            "events": list(self.events),
            "errors": list(self.errors),
            "usage": dict(self.usage),
            "session_id": self.session_id,
        }


def parse_codex_output(stdout: str, *, conflict_codex: bool = False) -> dict:
    """Parse ``codex exec --json`` JSONL while remaining safe on plain output."""
    parser = CodexOutputParser(conflict_codex=conflict_codex)
    for line in str(stdout or "").splitlines():
        parser.feed_line(line)
    result = parser.result()
    if not result["structured"]:
        text = str(stdout or "").strip()
        if conflict_codex and text:
            plain = [line.strip() for line in text.splitlines() if line.strip()]
            if plain and all(_is_codex_config_warning(line) for line in plain):
                text = ""
                if not (result["completed"] or result["errors"]):
                    result["warning_only"] = True
        result["text"] = text
    return result


def extract_codex_result(stdout: str) -> str:
    return str(parse_codex_output(stdout).get("text") or "")


def parse_cli_output(executor_id: str, stdout: str, *, conflict_codex: bool = False) -> dict:
    """Parse structured output for Codex, Claude Code, OpenCode and generic CLI JSONL."""
    executor = str(executor_id or "").strip().lower()
    if executor == "codex" or executor.startswith("codex:"):
        return parse_codex_output(stdout, conflict_codex=conflict_codex)
    parser = StructuredOutputParser(executor)
    return parser.feed_text(stdout)


def diagnostic_tail(text: str, *, max_lines: int = 20, max_chars: int = 2000) -> str:
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").splitlines()
    tail = "\n".join(lines[-max_lines:]).strip()
    if len(tail) > max_chars:
        tail = tail[-max_chars:]
    return tail


class CliExecutionTimeout(ValueError):
    pass


def _wait_for_cli_output(proc, idle_timeout, last_output):
    while True:
        remaining = last_output() + idle_timeout - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("CLI", idle_timeout)
        try:
            return proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            if time.monotonic() - last_output() >= idle_timeout:
                raise


def execute_cli_agent(
    executor: str,
    prompt: str,
    cwd: str,
    timeout: int | None = 300,
    conn=None,
    *,
    mode: str = "code",
    model: str = "",
    reasoning_effort: str = "",
    on_output=None,
    on_process=None,
    extra_args: list[str] | None = None,
    env_overrides: dict[str, str] | None = None,
    resume_session_id: str = "",
    include_codex_stderr: bool = False,
    conflict_codex: bool = False,
    idle_timeout: int | None = None,
) -> dict:
    """Execute a CLI agent supporting streaming output, readonly mode, and process callbacks."""
    agent_def = None
    if any(b["id"] == executor for b in BUILTIN_AGENTS):
        agent_def = next(b for b in BUILTIN_AGENTS if b["id"] == executor)
    elif executor.startswith("custom:") and conn is not None:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, name, binary, args_template, input_mode, description FROM wb_cli_custom WHERE id = ?",
            (executor,),
        )
        row = cursor.fetchone()
        if row:
            try:
                args_tpl = json.loads(row[3])
            except Exception:
                args_tpl = [row[3]]
            agent_def = {
                "id": row[0],
                "name": row[1],
                "binary": row[2],
                "exec_args": args_tpl,
                "readonly_args": args_tpl,
                "input_mode": row[4],
                "description": row[5],
            }

    if not agent_def:
        raise ValueError(f"未知的执行器: {executor}")

    agent_name = agent_def["name"]
    binary_name = agent_def["binary"]
    input_mode = agent_def.get("input_mode", "arg")

    if mode == "readonly":
        args_template = agent_def.get("readonly_args", agent_def.get("exec_args", []))
        actual_prompt = f"[Readonly Mode] {prompt}"
    else:
        args_template = agent_def.get("exec_args", [])
        actual_prompt = prompt

    if agent_def["id"] in ("aliyun", "offline"):
        rendered_args = []
    else:
        scoped = executor == "codex" and conflict_codex
        rendered_args = build_cli_args(
            agent_def, actual_prompt, cwd, mode=mode, model=model, reasoning_effort=reasoning_effort,
            extra_args=extra_args, resume_session_id="" if scoped else resume_session_id,
        )
        if scoped:
            # Approval is a root option. Sandbox belongs to exec, not resume.
            if resume_session_id:
                pos = rendered_args.index("-s")
                rendered_args = [
                    "exec", *rendered_args[pos:pos + 2], "resume",
                    *rendered_args[1:pos], *rendered_args[pos + 2:-1], resume_session_id, "-",
                ]
            rendered_args[:0] = ["-a", "never"]

    if agent_def["id"] == "aliyun" or agent_def["id"] == "offline":
        stdout_msg = f"[{agent_name}] 模拟执行成功 ({mode}): {actual_prompt}"
        if on_output:
            try:
                on_output("stdout", stdout_msg)
            except Exception:
                pass
        return {
            "ok": True,
            "stdout": stdout_msg,
            "stderr": "",
            "exit_code": 0,
            "binary": "",
        }

    binary_path = None
    if agent_def["id"] == "codex" and codex_adapter is not None:
        try:
            binary_path = codex_adapter.executable()
        except Exception:
            pass
    if not binary_path and binary_name:
        binary_path = shutil.which(binary_name)

    if not binary_path:
        raise ValueError(f"未检测到本机 {agent_name} ({binary_name}), 请先安装或切换其他 Agent。")

    stdin_bytes = None
    if input_mode == "stdin":
        stdin_bytes = actual_prompt.encode("utf-8", errors="replace")

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    stdout_lines = []
    stderr_lines = []

    def emit_codex_stderr_once(text: str):
        if agent_def["id"] != "codex" or not on_output:
            return
        log = text if include_codex_stderr else diagnostic_tail(text)
        if log:
            try:
                on_output("stderr", log)
            except Exception:
                pass

    last_output = time.monotonic()

    def reader_thread(stream, stream_name):
        nonlocal last_output
        try:
            for line_bytes in stream:
                if idle_timeout and line_bytes.strip():
                    last_output = time.monotonic()
                line_str = line_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                if stream_name == "stdout":
                    stdout_lines.append(line_str + "\n")
                else:
                    stderr_lines.append(line_str + "\n")
                if (
                    on_output
                    and not (stream_name == "stderr" and agent_def["id"] == "codex")
                ):
                    try:
                        on_output(stream_name, line_str)
                    except Exception:
                        pass
        except Exception:
            pass

    try:
        proc_env = None
        if env_overrides:
            proc_env = os.environ.copy()
            proc_env.update({str(k): str(v) for k, v in env_overrides.items() if str(k).strip()})
        with managed_process(
            [binary_path] + rendered_args,
            stdin=subprocess.PIPE if input_mode == "stdin" else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            creationflags=creationflags,
            env=proc_env,
        ) as proc:
            if on_process:
                try:
                    on_process(proc)
                except Exception:
                    pass

            if input_mode == "stdin" and proc.stdin:
                try:
                    proc.stdin.write(stdin_bytes)
                    proc.stdin.flush()
                except Exception:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass

            t_out = threading.Thread(target=reader_thread, args=(proc.stdout, "stdout"), daemon=True)
            t_err = threading.Thread(target=reader_thread, args=(proc.stderr, "stderr"), daemon=True)
            t_out.start()
            t_err.start()
            try:
                if idle_timeout and timeout is None:
                    _wait_for_cli_output(proc, idle_timeout, lambda: last_output)
                else:
                    proc.wait(timeout=timeout)
                timed_out = False
            except subprocess.TimeoutExpired:
                timed_out = True

        if timed_out:
            t_out.join(timeout=1)
            t_err.join(timeout=1)
            emit_codex_stderr_once("".join(stderr_lines))
            if idle_timeout and timeout is None:
                raise CliExecutionTimeout(f"{agent_name} 连续 {idle_timeout} 秒无输出，已停止本次调用。")
            raise CliExecutionTimeout(f"{agent_name} 执行超时 ({timeout}s)")

        t_out.join(timeout=2)
        t_err.join(timeout=2)

    except ValueError as ve:
        raise ve
    except Exception as e:
        raise ValueError(f"{agent_name} 启动或运行异常: {e}")

    full_stdout = "".join(stdout_lines)
    full_stderr = "".join(stderr_lines)
    parsed_output = None
    result_text = full_stdout.strip()
    if executor == "codex":
        parsed_output = parse_codex_output(full_stdout, conflict_codex=conflict_codex)
        result_text = str(parsed_output.get("text") or "").strip()
    else:
        parsed_output = parse_cli_output(executor, full_stdout)
        if parsed_output.get("structured"):
            result_text = str(parsed_output.get("text") or "").strip()

    if executor == "claude" and re.fullmatch(r"Error: Reached max turns \(\d+\)", full_stdout.strip()):
        raise ValueError(full_stdout.strip())
    completed = bool((parsed_output or {}).get("completed"))
    has_result = completed or bool(result_text)
    stderr_error = _codex_stderr_error(full_stderr) if conflict_codex else ""
    if conflict_codex and parsed_output and (
        proc.returncode != 0 or parsed_output["errors"] or parsed_output.get("warning_only")
        or stderr_error or not has_result
    ):
        lines = [line.strip() for line in full_stderr.splitlines()
                 if line.strip() and not _is_codex_config_warning(line.strip())]
        fatal = [line for line in lines if re.search(r"\b(?:error|fatal)\b", line, re.I)]
        reason = (
            next(iter(parsed_output["errors"]), "")
            or stderr_error
            or diagnostic_tail("\n".join(fatal or lines) or result_text, max_chars=1200)
        )
        if not reason and parsed_output.get("warning_only"):
            reason = "Codex 仅返回配置警告，未收到执行结果"
        if not reason and not has_result:
            reason = "Codex 未返回正常执行结果"
        return {
            "ok": False, "exit_code": proc.returncode,
            "error": f"{agent_name} 执行失败 (code={proc.returncode}): {reason or '未返回错误详情'}",
            "text": result_text, "raw_stdout": full_stdout, "stderr": full_stderr,
            "structured": parsed_output["structured"], "structured_events": parsed_output["events"],
            "usage": parsed_output["usage"], "external_session_id": parsed_output["session_id"],
        }
    if proc.returncode != 0:
        explicit_error = (parsed_output or {}).get("errors") or []
        stderr_tail = diagnostic_tail(full_stderr, max_lines=20, max_chars=1200)
        emit_codex_stderr_once(full_stderr)
        fallback = result_text if (parsed_output or {}).get("structured") else full_stdout
        reason = (
            str(explicit_error[0])
            if explicit_error
            else diagnostic_tail(fallback, max_chars=500)
        )
        err_excerpt = "\n".join(
            part for part in (
                reason,
                f"stderr 尾段:\n{stderr_tail}" if stderr_tail else "",
            ) if part
        )
        raise ValueError(f"{agent_name} 执行失败 (code={proc.returncode}): {err_excerpt}")
    if parsed_output and parsed_output.get("errors") and (
        executor == "codex" or parsed_output.get("structured")
    ):
        reason = str(parsed_output["errors"][0])
        stderr_tail = diagnostic_tail(full_stderr)
        emit_codex_stderr_once(full_stderr)
        suffix = f"\nstderr 尾段:\n{stderr_tail}" if stderr_tail else ""
        raise ValueError(f"{agent_name} 执行失败: {reason}{suffix}")
    if executor == "codex" and not parsed_output.get("structured"):
        emit_codex_stderr_once(full_stderr)

    structured_result = bool((parsed_output or {}).get("structured"))
    result = {
        "ok": True,
        "stdout": result_text if structured_result else full_stdout,
        "text": result_text,
        "stderr": (
            full_stderr
            if include_codex_stderr or executor != "codex" or not structured_result
            else ""
        ),
        "exit_code": proc.returncode,
        "binary": binary_path,
    }
    if parsed_output is not None and (executor == "codex" or structured_result):
        result.update({
            "raw_stdout": full_stdout,
            "structured": structured_result,
            "structured_events": parsed_output.get("events") or [],
            "usage": parsed_output.get("usage") or {},
            "external_session_id": parsed_output.get("session_id") or "",
        })
    if executor == "claude" and not result.get("external_session_id"):
        for line in full_stdout.splitlines():
            try:
                obj = json.loads(line)
                if obj.get("session_id"):
                    result["external_session_id"] = str(obj["session_id"])
            except Exception:
                pass
    return result

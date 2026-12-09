import os
import sys
import json
import base64
import re
import struct
import threading
import time
import uuid
import asyncio
import concurrent.futures
import urllib.request
import urllib.error
import torch
import numpy as np
from io import BytesIO
from PIL import Image
from server import PromptServer
from aiohttp import web
import aiohttp

import gc
import comfy.model_management
import nodes

from comfy_api.latest import io

# Load the shared streaming-events module. The nodes/ directory is not a Python
# package (modules are loaded by file path in __init__.py), so import it by file
# location and cache it in sys.modules to guarantee a single shared instance.
import importlib.util as _ilu
_SHARED_EVENTS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "streaming_events.py")
if "zyd232_streaming_events" not in sys.modules:
    _spec = _ilu.spec_from_file_location("zyd232_streaming_events", _SHARED_EVENTS_PATH)
    _mod = _ilu.module_from_spec(_spec)
    sys.modules["zyd232_streaming_events"] = _mod
    _spec.loader.exec_module(_mod)
from zyd232_streaming_events import (  # noqa: E402
    get_execution_scope,
    push_stream_event,
    get_active_generation,
    register_active_generation,
    set_active_task,
    clear_active_task,
    is_generation_stopped,
    cancel_active_task,
    clear_active_generation,
)

# ServerAdapter 架构：统一不同 LLM 服务器（OpenAI/vLLM/llama.cpp/Ollama）的
# API 标准差异（unload、reasoning_effort、payload、stop、流式解析）。
# 与 streaming_events 一样，nodes/ 目录不是 Python 包，需按文件路径加载并
# 缓存到 sys.modules，保证单一共享实例。
_ADAPTERS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "llm_server_adapters.py")
if "zyd232_llm_server_adapters" not in sys.modules:
    _adapter_spec = _ilu.spec_from_file_location("zyd232_llm_server_adapters", _ADAPTERS_PATH)
    _adapter_mod = _ilu.module_from_spec(_adapter_spec)
    sys.modules["zyd232_llm_server_adapters"] = _adapter_mod
    _adapter_spec.loader.exec_module(_adapter_mod)
from zyd232_llm_server_adapters import (  # noqa: E402
    get_adapter,
    PayloadContext,
    UnloadContext,
    UnloadRequest,
    StopContext,
    send_unload_async,
    send_unload_sync,
    wait_for_unload,
    unload_and_wait,
)

# ======================= Unload Timeout 公用代码（惰性加载） =======================
# Unload Timeout 栏目的公用实现位于 LLMUnload.py（unload_timeout_input /
# parse_unload_timeout）。由于 __init__.py 先加载本模块、后加载 LLMUnload.py，
# 且 LLMUnload.py 在模块顶层又依赖本模块的 load_config_file 等函数，因此这里
# 不能在本模块顶层直接导入 LLMUnload.py（会形成循环导入）。改为在 define_schema /
# execute 被调用时（此时所有模块均已加载完毕）惰性加载并缓存，保证单一共享实例。
_UNLOAD_TIMEOUT_MODULE = None


def _get_unload_timeout_shared():
    """惰性加载 LLMUnload.py 并返回其 Unload Timeout 公用代码。"""
    global _UNLOAD_TIMEOUT_MODULE
    if _UNLOAD_TIMEOUT_MODULE is None:
        _UNLOAD_TIMEOUT_PATH = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "LLMUnload.py"
        )
        if "zyd232_nodes_LLMUnload" not in sys.modules:
            _spec = _ilu.spec_from_file_location("zyd232_nodes_LLMUnload", _UNLOAD_TIMEOUT_PATH)
            _mod = _ilu.module_from_spec(_spec)
            sys.modules["zyd232_nodes_LLMUnload"] = _mod
            _spec.loader.exec_module(_mod)
        _UNLOAD_TIMEOUT_MODULE = sys.modules["zyd232_nodes_LLMUnload"]
    return _UNLOAD_TIMEOUT_MODULE


PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRESET_DIR = os.path.join(PLUGIN_ROOT, "presets")
PRESET_FILE = os.path.join(PRESET_DIR, "llm_text_generator_presets.json")

os.makedirs(PRESET_DIR, exist_ok=True)

# ======================= Active Generation Registry =======================
# The registry that lets the Stop button (aiohttp event-loop thread) interrupt
# the streaming request running on ComfyUI's execution thread now lives in the
# shared nodes/streaming_events.py module so other zyd232 nodes can reuse it.

# ======================= Last-Generation Stopped State =======================
# Tracks whether the most recent LLM generation was stopped (incomplete) rather
# than completed. This is consumed by ``fingerprint_inputs`` so that ComfyUI
# re-executes the node on the next run after a Stop, while still caching the
# result when the generation completed fully.
_last_generation_stopped = False
_last_generation_stopped_lock = threading.Lock()


def _set_last_generation_stopped(value):
    """Record whether the last generation was stopped (incomplete)."""
    global _last_generation_stopped
    with _last_generation_stopped_lock:
        _last_generation_stopped = bool(value)


def _get_last_generation_stopped():
    """Return whether the last generation was stopped (incomplete)."""
    with _last_generation_stopped_lock:
        return _last_generation_stopped

# ======================= Preset File Helpers =======================

def _load_all_presets():
    """Load all presets from the single JSON file. Returns dict."""
    if os.path.exists(PRESET_FILE):
        try:
            with open(PRESET_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception as e:
            print(f"[zyd232 LLM] Error reading presets file: {e}")
    return {"Default": {}}

def _save_all_presets(presets):
    """Save all presets to the single JSON file."""
    try:
        with open(PRESET_FILE, "w", encoding="utf-8") as f:
            json.dump(presets, f, ensure_ascii=False, indent=4)
        return True
    except Exception as e:
        print(f"[zyd232 LLM] Error writing presets file: {e}")
        return False

# All fields that are saved inside a configuration file
SAVED_FIELDS = [
    "base_url",
    "api_key",
    "model",
    "model_NoVision",
    "system_prompt",
    "user_prompt",
    "temperature",
    "top_k",
    "seed",
    "context_length",
    "timeout",
    "reasoning_effort",
    "separate_thinking",
    "think_start_tag",
    "think_end_tag",
    "clean_comfy_vram_before_gen",
    "unload_after_gen",
    "unload_endpoint",
    "unload_timeout",
    "server_type",
    "cache_prompt",
    "auto_lock",
    "frame_step",
    "max_video_frames",
    "enable_audio",
]

# Mask placeholder shown in frontend when api_key has been saved
API_KEY_MASKED = "********"

def sanitize_config_name(name):
    """Remove illegal filesystem characters and Windows reserved names."""
    cleaned = (name or "").strip()
    cleaned = cleaned.replace("\\", "").replace("/", "").replace(":", "")
    cleaned = cleaned.replace("*", "").replace("?", "").replace('"', "")
    cleaned = cleaned.replace("<", "").replace(">", "").replace("|", "")
    # Remove leading/trailing dots and spaces (Windows reservation)
    cleaned = cleaned.strip(". ")
    # Guard against Windows reserved device names
    reserved_regex = re.compile(r"^(CON|PRN|AUX|NUL|COM\d|LPT\d)$", re.IGNORECASE)
    if reserved_regex.match(cleaned):
        cleaned = "_" + cleaned
    return cleaned or "Default"

# ======================= Configuration CRUD Helpers =======================

def list_config_files():
    """Return list of preset names from the single JSON file."""
    presets = _load_all_presets()
    return sorted(presets.keys())

def _migrate_config(cfg):
    """将旧版 llama_cpp_unload/llama_endpoint 配置迁移到 server_type。

    旧版使用独立的 ``llama_cpp_unload`` 布尔开关 + ``llama_endpoint`` 路径；
    新版统一用 ``server_type`` 选择器。迁移时若旧配置启用了 llama.cpp 卸载，
    则映射为 ``server_type = "llama.cpp"``，否则保持 ``auto``。
    """
    if not isinstance(cfg, dict):
        return cfg
    if "server_type" not in cfg:
        if cfg.get("llama_cpp_unload"):
            cfg["server_type"] = "llama.cpp"
        else:
            cfg["server_type"] = "auto"
    # 清理已废弃字段
    cfg.pop("llama_cpp_unload", None)
    cfg.pop("llama_endpoint", None)
    return cfg


def load_config_file(name):
    """Load a preset by name from the single JSON file. Returns dict or None."""
    safe_name = sanitize_config_name(name)
    presets = _load_all_presets()
    if safe_name in presets and isinstance(presets[safe_name], dict):
        return _migrate_config(presets[safe_name])
    return None

def save_config_file(name, config_data):
    """Save a preset to the single JSON file."""
    safe_name = sanitize_config_name(name)
    presets = _load_all_presets()
    presets[safe_name] = config_data
    return _save_all_presets(presets)

def delete_config_file(name):
    """Delete a preset from the single JSON file."""
    safe_name = sanitize_config_name(name)
    presets = _load_all_presets()
    if safe_name not in presets:
        return False
    del presets[safe_name]
    return _save_all_presets(presets)

# ======================= Workflow property helpers =======================
# The frontend keeps the authoritative locked result in the node's `properties`
# record (keyed by name) rather than in the positional `widgets_values` array,
# because ComfyUI stores widget values "by their relative position index" — any
# change of the widget set would silently corrupt positional reads. `properties`
# lives inside the same workflow JSON, so it is saved/shared with the workflow.
# The key must stay in sync with LOCK_PROP in web/streaming_text.js.
LOCK_PROP_NAME = "zyd232Lock"


def _iter_workflow_nodes(workflow):
    """Yield every node dict of a frontend workflow, subgraph nodes included.

    A queued prompt flattens subgraphs into unique node ids, so auto-lock
    metadata must search the subgraph definitions as well to find the node it is
    patching.
    """
    if not isinstance(workflow, dict):
        return
    nodes = workflow.get("nodes")
    if isinstance(nodes, list):
        for n in nodes:
            if isinstance(n, dict):
                yield n
    definitions = workflow.get("definitions")
    subgraphs = definitions.get("subgraphs") if isinstance(definitions, dict) else None
    if isinstance(subgraphs, list):
        for sub in subgraphs:
            if not isinstance(sub, dict):
                continue
            sub_nodes = sub.get("nodes")
            if isinstance(sub_nodes, list):
                for n in sub_nodes:
                    if isinstance(n, dict):
                        yield n


def _write_lock_property(wf_node, lock_record):
    """Write the lock record into a workflow node's `properties` (name-keyed)."""
    props = wf_node.get("properties")
    if not isinstance(props, dict):
        props = {}
        wf_node["properties"] = props
    props[LOCK_PROP_NAME] = dict(lock_record)


# ======================= HTTP Endpoints =======================

@PromptServer.instance.routes.post("/zyd232/fetch_models")
async def fetch_models_endpoint(request):
    try:
        body = await request.json()
        base_url = body.get("base_url", "").strip().rstrip("/")
        api_key = body.get("api_key", "").strip()
        config_name = body.get("config_name", "Default").strip()

        # If api_key is empty (masked), try to load from config file as fallback
        if not api_key:
            safe_name = sanitize_config_name(config_name) if config_name else "Default"
            cfg_data = load_config_file(safe_name) or {}
            stored_api_key = cfg_data.get("api_key", "")
            if stored_api_key:
                api_key = stored_api_key

        if api_key.startswith("ENV:"):
            env_var_name = api_key.split("ENV:")[1].strip()
            api_key = os.environ.get(env_var_name, "")

        v1_url = base_url if (base_url.endswith("/v1") or base_url.endswith("/v1/")) else f"{base_url}/v1"
        models_url = f"{v1_url}/models"

        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

        def fetch_url(url):
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=5) as response:
                return json.loads(response.read().decode('utf-8'))

        try:
            data = fetch_url(models_url)
        except urllib.error.HTTPError as e:
            if e.code == 404 and "/v1" not in base_url:
                data = fetch_url(f"{base_url}/models")
            else:
                raise e

        fetched_models = []
        if "data" in data and isinstance(data["data"], list):
            fetched_models = [item["id"] for item in data["data"] if "id" in item]

        if fetched_models:
            return web.json_response({"success": True, "models": fetched_models})
        return web.json_response({"success": False, "error": "No models found in response"})
    except Exception as e:
        return web.json_response({"success": False, "error": str(e)})

@PromptServer.instance.routes.get("/zyd232/list_configs")
async def list_configs_endpoint(request):
    try:
        configs = list_config_files()
        # Always include Default so dropdown at least has one entry
        if "Default" not in configs:
            configs.insert(0, "Default")
        return web.json_response({"success": True, "configs": configs})
    except Exception as e:
        return web.json_response({"success": False, "error": str(e)})

@PromptServer.instance.routes.post("/zyd232/save_config")
async def save_config_endpoint(request):
    try:
        body = await request.json()
        config_name = body.get("config_name", "Default").strip()
        safe_name = sanitize_config_name(config_name)
        if not safe_name:
            safe_name = "Default"

        # Build payload of SAVED_FIELDS only
        config_data = {}
        for field in SAVED_FIELDS:
            # Skip-frontend indicator: api_key should not be overwritten if it was masked
            skip_flag = body.get(field + "_skip", False)
            if field == "api_key" and skip_flag:
                continue
            # Use default value only if the key is present in the body; otherwise omit
            if field in body:
                config_data[field] = body[field]

        # If we have an existing config file for this name and api_key was skipped,
        # preserve the existing api_key
        existing = load_config_file(safe_name)
        if existing and "api_key" in existing and "api_key" not in config_data:
            config_data["api_key"] = existing["api_key"]

        success = save_config_file(safe_name, config_data)
        return web.json_response({"success": success, "config_name": safe_name})
    except Exception as e:
        return web.json_response({"success": False, "error": str(e)})

@PromptServer.instance.routes.post("/zyd232/delete_config")
async def delete_config_endpoint(request):
    try:
        body = await request.json()
        config_name = body.get("config_name", "Default").strip()
        safe_name = sanitize_config_name(config_name)
        if not safe_name:
            return web.json_response({"success": False, "error": "Invalid config name"})

        if safe_name == "Default":
            return web.json_response({"success": False, "error": "Cannot delete the Default preset"})

        # Configs are stored as keys inside the single PRESET_FILE, not as
        # separate {name}.json files, so check the preset store directly.
        if load_config_file(safe_name) is None:
            return web.json_response({"success": False, "error": "Config not found"})

        success = delete_config_file(safe_name)
        return web.json_response({"success": success})
    except Exception as e:
        return web.json_response({"success": False, "error": str(e)})

@PromptServer.instance.routes.get("/zyd232/load_config")
async def load_config_endpoint(request):
    try:
        config_name = request.query.get("config_name", "Default").strip()
        safe_name = sanitize_config_name(config_name)
        config = load_config_file(safe_name)
        if config is None:
            return web.json_response({"success": False, "error": "Config not found"})
        return web.json_response({"success": True, "config": config})
    except Exception as e:
        return web.json_response({"success": False, "error": str(e)})


@PromptServer.instance.routes.post("/zyd232/unload")
async def unload_endpoint(request):
    """Manually send an unload signal, driven by a config preset.

    Used by the "Unload" button on the LLM Text Generator node (placed right
    below Stop Generation). All unload parameters come from the selected
    config preset; the model can be overridden by the node's own model
    field. Delegates to the shared ``unload_and_wait`` hybrid strategy
    (synchronous send + poll to confirm release), keeping the behaviour
    identical to the LLM Unload node and to the generator's
    unload-after-generation path.

    Runs in a worker thread because the auto-mode detection probe, the
    synchronous unload request and the confirmation poll can all take
    several seconds; blocking the aiohttp event loop would stall the UI.
    """
    try:
        body = await request.json()
        config_name = (body.get("config_name") or "Default").strip()
        request_model = (body.get("model") or "").strip()

        safe_name = sanitize_config_name(config_name)
        cfg = load_config_file(safe_name) or {}

        base_url = (cfg.get("base_url") or "").strip().rstrip("/")
        if not base_url:
            return web.json_response({
                "success": False,
                "error": f"Preset '{safe_name}' is missing base_url.",
            })

        # 优先级：按钮请求携带的 model > config preset 中的 model。
        model = request_model
        if not model:
            model = (cfg.get("model") or "").strip()
        if not model:
            return web.json_response({
                "success": False,
                "error": f"No model specified and preset '{safe_name}' has no model.",
            })

        # --- api_key：遮蔽占位符 / ENV: 引用 / Default 预设回退 ---
        api_key = (cfg.get("api_key") or "").strip()
        if api_key == API_KEY_MASKED:
            api_key = ""
        if api_key.startswith("ENV:"):
            api_key = os.environ.get(api_key.split("ENV:")[1].strip(), "")
        if not api_key:
            default_cfg = load_config_file("Default") or {}
            api_key = (default_cfg.get("api_key") or "").strip()
            if api_key == API_KEY_MASKED:
                api_key = ""

        server_type = cfg.get("server_type") or "auto"
        if server_type not in ("auto", "openai", "vllm", "llama.cpp", "ollama"):
            server_type = "auto"
        unload_endpoint = (cfg.get("unload_endpoint") or "").strip()

        # Unload Timeout 与生成节点行为一致：从 preset 读取，非法值回退默认。
        _shared = _get_unload_timeout_shared()
        unload_timeout = _shared.parse_unload_timeout(cfg.get("unload_timeout"))

        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

        await asyncio.to_thread(
            unload_and_wait,
            get_adapter(server_type, base_url, api_key),
            base_url, model, headers,
            unload_endpoint, server_type,
            unload_timeout,
        )
        print(f"[zyd232 LLM] Manual unload signal sent for model '{model}' "
              f"(server_type={server_type}, preset='{safe_name}').")
        return web.json_response({
            "success": True,
            "message": f"Unload signal sent for model '{model}'.",
        })
    except Exception as e:
        return web.json_response({"success": False, "error": str(e)})


# ======================= Streaming Event Helper =======================
# The streaming-event push helper now lives in the shared
# nodes/streaming_events.py module. It carries both node_id and prompt_id so the
# frontend (web/tab_scope.js) can route chunks to the correct node in the correct
# workflow tab:  scope = get_execution_scope(); push_stream_event(scope, ...).


# ======================= Thinking Stream State Machine =======================

class _ThinkingStreamParser:
    """Real-time state machine that splits a streaming text stream into
    reasoning (inside think tags) and content (outside think tags).

    Handles tags that are split across multiple stream chunks by buffering
    partial tag prefixes, so a tag like ``<thi`` + ``nk>`` is still detected.
    """

    def __init__(self, start_tag, end_tag):
        self.start_tag = start_tag
        self.end_tag = end_tag
        self.in_thinking = False
        self._buffer = ""

    def feed(self, text):
        """Feed one chunk of streamed text.

        Returns a ``(content_part, reasoning_part)`` tuple for this chunk. The
        think tags themselves are consumed and never included in either part.
        """
        content_parts = []
        reasoning_parts = []
        self._buffer += text

        while True:
            if self.in_thinking:
                idx = self._buffer.find(self.end_tag)
                if idx == -1:
                    # No closing tag yet. Hold back any trailing partial prefix
                    # of the end tag so a split tag isn't emitted prematurely.
                    keep = self._partial_prefix_len(self._buffer, self.end_tag)
                    if keep:
                        split = len(self._buffer) - keep
                        reasoning_parts.append(self._buffer[:split])
                        self._buffer = self._buffer[split:]
                    else:
                        reasoning_parts.append(self._buffer)
                        self._buffer = ""
                    break
                reasoning_parts.append(self._buffer[:idx])
                self._buffer = self._buffer[idx + len(self.end_tag):]
                self.in_thinking = False
                # Continue the loop to process any content after the end tag.
            else:
                idx = self._buffer.find(self.start_tag)
                if idx == -1:
                    keep = self._partial_prefix_len(self._buffer, self.start_tag)
                    if keep:
                        split = len(self._buffer) - keep
                        content_parts.append(self._buffer[:split])
                        self._buffer = self._buffer[split:]
                    else:
                        content_parts.append(self._buffer)
                        self._buffer = ""
                    break
                content_parts.append(self._buffer[:idx])
                self._buffer = self._buffer[idx + len(self.start_tag):]
                self.in_thinking = True
                # Continue the loop to process any reasoning after the start tag.

        return "".join(content_parts), "".join(reasoning_parts)

    def flush(self):
        """Emit any remaining buffered text to the current section.

        Returns a ``(content_part, reasoning_part)`` tuple. Called at the end of
        the stream to release text that was held back as a potential tag prefix.
        """
        content_part = ""
        reasoning_part = ""
        if self._buffer:
            if self.in_thinking:
                reasoning_part = self._buffer
            else:
                content_part = self._buffer
            self._buffer = ""
        return content_part, reasoning_part

    def _partial_prefix_len(self, text, tag):
        """Return the length of the longest suffix of ``text`` that is a proper
        prefix of ``tag`` (i.e. could be the start of a split tag)."""
        max_len = min(len(text), len(tag) - 1)
        for i in range(max_len, 0, -1):
            if text[-i:] == tag[:i]:
                return i
        return 0


# ======================= Stop Helper =======================

@PromptServer.instance.routes.post("/zyd232/stop_generation")
async def stop_generation_endpoint(request):
    """Stop the currently running LLM generation.

    Cancels the active asyncio task, which immediately interrupts the streaming
    connection and reader. execute() then returns the text accumulated so far.

    Additionally, it interrupts the current ComfyUI workflow so that execution
    does not continue to the downstream nodes after the LLM node returns. The
    interrupt flag is consumed by the execution loop at the next node boundary
    (before_node_execution), which aborts the rest of the prompt.
    """
    try:
        gen = get_active_generation()

        if not gen:
            return web.json_response({"success": False, "error": "No active generation to stop"})

        # Abort the current workflow FIRST so ComfyUI stops immediately and does
        # not continue to downstream nodes after the LLM node returns.
        try:
            nodes.interrupt_processing()
            print("[zyd232 LLM] Workflow interrupted by Stop Generation.")
        except Exception as e:
            print(f"[zyd232 LLM] Failed to interrupt workflow: {e}")

        cancelled = cancel_active_task()

        # Record that this generation was stopped (incomplete) so that
        # fingerprint_inputs forces the node to re-run on the next execution.
        _set_last_generation_stopped(True)

        # Send a stop/cancel command on a background thread. This is required for
        # servers like llama.cpp that do NOT stop prompt processing when the
        # streaming connection is closed; they only stop on an explicit
        # unload/exit command. For servers that stop on connection close
        # (Ollama/vLLM/OpenAI-compatible) these requests simply fail harmlessly.
        try:
            # 用 active generation 中记录的 server_type 创建适配器，以生成正确的
            # stop 命令（llama.cpp 需要显式命令，其他服务器关连接即停）。
            stop_adapter = get_adapter(
                gen.get("server_type") or "auto",
                gen.get("base_url") or "",
                gen.get("api_key") or "",
            )
            _send_stop_command_async(
                stop_adapter,
                gen.get("base_url") or "",
                gen.get("model") or "",
                {"Authorization": f"Bearer {gen.get('api_key') or ''}", "Content-Type": "application/json"},
            )
        except Exception as e:
            print(f"[zyd232 LLM] Failed to send stop command: {e}")

        return web.json_response({
            "success": True,
            "task_cancelled": cancelled,
            "workflow_interrupted": True,
        })
    except Exception as e:
        return web.json_response({"success": False, "error": str(e)})


def _send_stop_command_async(adapter, base_url, model, headers, timeout_sec=3):
    """Send a stop/cancel command on a background daemon thread.

    Different LLM servers stop streaming in different ways:
      * Ollama / vLLM / generic OpenAI-compatible servers stop as soon as the
        streaming connection is closed (handled by close_active_connection()).
      * llama.cpp does NOT stop prompt processing when the connection is closed;
        it only stops when it receives an explicit unload/exit command.

    The adapter's ``build_stop_commands`` returns the appropriate stop requests
    for the selected server type. For servers that don't need it (Ollama/vLLM)
    the list is empty; for llama.cpp it returns the well-known unload/exit
    endpoints so the first matching one makes it stop immediately.

    Runs on a daemon thread so it never blocks the caller.
    """
    requests = adapter.build_stop_commands(StopContext(base_url=base_url, model=model))

    def _do():
        for req in requests:
            try:
                r = urllib.request.Request(
                    req.url, data=json.dumps(req.payload or {}).encode('utf-8'),
                    headers=headers, method=req.method
                )
                urllib.request.urlopen(r, timeout=timeout_sec)
                print(f"[zyd232 LLM] Stop command accepted by {req.url}")
                return  # success: stop trying further endpoints
            except Exception:
                continue  # try the next endpoint

    threading.Thread(target=_do, daemon=True).start()


def _extract_error_message(e):
    """从异常中提取可读的错误描述，用于前端 Error 状态显示。

    服务器返回的错误通常包装在 ``urllib.error.HTTPError`` 中，其 body 是
    JSON（如 ``{"error": {"message": "..."}}``）。这里尝试解析出 message，
    失败则回退到原始 body 或异常字符串。
    """
    if isinstance(e, urllib.error.HTTPError):
        try:
            body = e.read().decode('utf-8', errors='replace')
        except Exception:
            body = ""
        if body:
            try:
                data = json.loads(body)
                msg = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else None
                if not msg:
                    msg = data.get("message")
                if msg:
                    return f"HTTP {e.code}: {msg}"
            except Exception:
                pass
            return f"HTTP {e.code}: {body[:300]}"
        return f"HTTP {e.code}"
    return str(e)


# Streaming event coalescing (see _stream_async). Local LLM servers emit
# 20-60 SSE deltas per second; pushing one WebSocket event per delta floods the
# frontend, which reacts by rebuilding its Streaming Text DOM once per event
# (O(text) each -> O(text^2) overall) plus a forced synchronous layout. On big
# workflows — especially Nodes 2.0, where every node is real DOM — the browser
# cannot keep up, a backlog of queued events builds up, and the panel keeps
# "streaming" long after the generation has already finished.
#
# We therefore buffer deltas and flush at most once per STREAM_FLUSH_INTERVAL
# seconds (sooner when STREAM_FLUSH_CHARS characters are pending, so very fast
# streams stay responsive). Nothing is ever delayed: the buffer is always
# flushed before the terminal `done` event.
STREAM_FLUSH_INTERVAL = 0.06   # seconds between WebSocket pushes
STREAM_FLUSH_CHARS = 200       # ... or when this many characters are pending


async def _stream_async(url, payload, headers, scope, adapter,
                        think_start_tag, think_end_tag, separate_thinking, push_done):
    """Asynchronously send a streaming (SSE) chat completion request and accumulate
    the result.

    Runs on ComfyUI's aiohttp event loop. Returns a ``(full_text, reasoning)``
    tuple. Because it is an asyncio task, cancelling it (via the Stop button)
    immediately interrupts the connection and the stream reader.

    ``adapter`` is the ServerAdapter used to parse each stream chunk (different
    servers use different stream formats, e.g. OpenAI ``choices[].delta`` vs
    Ollama ``{"response": ...}``).

    ``push_done`` controls whether the terminal ``done`` event is pushed to the
    frontend. It must be True only for the actual LLM generation call; unload
    requests reuse this helper but must NOT emit a ``done`` event.
    """
    acc_text = ""
    acc_reasoning = ""
    parser = _ThinkingStreamParser(think_start_tag, think_end_tag) if separate_thinking else None

    # --- Coalesced push buffer ---------------------------------------------
    # Deltas are accumulated here and pushed as a single event at most once per
    # STREAM_FLUSH_INTERVAL (or immediately once STREAM_FLUSH_CHARS characters
    # are pending). See the constants above for why this matters.
    buf_text = []
    buf_reasoning = []
    last_flush = time.monotonic()

    def flush_pending(force=False):
        """Push the buffered deltas as one event (rate limited unless forced)."""
        nonlocal last_flush
        if not buf_text and not buf_reasoning:
            return
        now = time.monotonic()
        if not force:
            pending_chars = sum(len(p) for p in buf_text) + sum(len(p) for p in buf_reasoning)
            if (now - last_flush) < STREAM_FLUSH_INTERVAL and pending_chars < STREAM_FLUSH_CHARS:
                return
        content_chunk = "".join(buf_text)
        reasoning_chunk = "".join(buf_reasoning)
        buf_text.clear()
        buf_reasoning.clear()
        last_flush = now
        push_stream_event(scope, content_chunk, reasoning_chunk, done=False, stopped=False)

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, headers=headers) as resp:
                # Raise for non-2xx so the caller's HTTPError fallback logic works.
                # The body is wrapped in BytesIO so _extract_error_message() can read
                # the server's error description (e.g. llama.cpp Jinja exceptions).
                if resp.status >= 400:
                    body = await resp.text()
                    raise urllib.error.HTTPError(url, resp.status, body[:200], resp.headers, BytesIO(body.encode('utf-8')))
                if push_done:
                    # The "start" event is never coalesced: the frontend uses it to
                    # reset the panel before the first chunk arrives.
                    push_stream_event(scope, "", "", start=True)
                async for raw_line in resp.content:
                    line = raw_line.decode('utf-8', errors='replace').strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except Exception:
                        continue
                    # 使用适配器解析流式块（不同服务器格式不同）。
                    delta_text, delta_reasoning = adapter.parse_stream_chunk(chunk)
                    if not delta_text and not delta_reasoning:
                        continue

                    # If the API provides native reasoning_content, trust it directly.
                    if delta_reasoning:
                        acc_reasoning += delta_reasoning
                        buf_reasoning.append(delta_reasoning)

                    # For the content stream: when thinking is enabled and the API did
                    # not provide native reasoning, use the state machine to separate
                    # think-tagged reasoning from the final answer.
                    if delta_text:
                        if parser is not None and not delta_reasoning:
                            content_part, reasoning_part = parser.feed(delta_text)
                            if content_part:
                                acc_text += content_part
                                buf_text.append(content_part)
                            if reasoning_part:
                                acc_reasoning += reasoning_part
                                buf_reasoning.append(reasoning_part)
                        else:
                            acc_text += delta_text
                            buf_text.append(delta_text)

                    # Push the coalesced chunk (no-op inside the rate window).
                    flush_pending()

                    # Stop check (task.cancel() makes async for raise CancelledError,
                    # this is a fallback for non-cancel paths).
                    if is_generation_stopped():
                        break

                # Flush any remaining buffered text from the state machine and the
                # coalescing buffer, so no text is lost before the terminal event.
                if parser is not None:
                    content_part, reasoning_part = parser.flush()
                    if content_part:
                        acc_text += content_part
                        buf_text.append(content_part)
                    if reasoning_part:
                        acc_reasoning += reasoning_part
                        buf_reasoning.append(reasoning_part)
                flush_pending(force=True)
    finally:
        # Never lose the tail of the stream: when the task is cancelled (Stop
        # button) CancelledError is raised inside the loop, so this finally block
        # is what pushes the still-buffered characters to the frontend and keeps
        # the panel in sync with the partial text that execute() returns.
        flush_pending(force=True)

    if push_done:
        push_stream_event(scope, "", "", done=True, stopped=is_generation_stopped())
    return acc_text, acc_reasoning


# ======================= Node Class (V3 API) =======================

class zyd232_LLMGeneratorV3(io.ComfyNode):
    _CHOICE_PLACEHOLDER = "Choose a model from the list"
    # Placeholder shown as the first (default) option of the Reasoning Effort
    # Select dropdown. Selecting it leaves the reasoning_effort field untouched.
    _REASONING_EFFORT_PLACEHOLDER = "Choose reasoning effort"

    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="zyd232 LLMGenerator",
            display_name="LLM Text Generator",
            category="zyd232 Nodes/LLM",
            description=(
                "Generate text from any OpenAI-compatible server. Supports multiple reference images, videos and audio."
            ),
            # Request the executing prompt and extra_pnginfo so auto_lock can persist
            # the locked result into both the backend prompt and the frontend canvas
            # workflow (extra_pnginfo.workflow) for metadata reload.
            hidden=[io.Hidden.prompt, io.Hidden.extra_pnginfo],
            inputs=[
                # --- Configuration management widgets --- #
                io.Combo.Input("config_select", options=list_config_files() or ["Default"],
                    display_name="Config Preset",
                    tooltip="Choose a saved server preset"),
                io.String.Input("config_name", default="Default",
                    display_name="Config Name",
                    tooltip="Name for this preset; illegal characters are removed automatically"),

                # --- Connection settings --- #
                io.Combo.Input("server_type",
                    options=["auto", "openai", "vllm", "llama.cpp", "ollama"],
                    default="auto",
                    display_name="Server Type",
                    tooltip="LLM server type. Determines how unload, reasoning_effort and payload are sent to the server. 'auto' probes the server automatically."),
                io.String.Input("base_url", default="http://127.0.0.1:8080",
                    display_name="Base URL",
                    tooltip="AI service URL, e.g. Ollama or vLLM endpoint"),
                io.String.Input("api_key", default="sk-no-key-required",
                    display_name="API Key",
                    tooltip="API key, or ENV:var_name to read from environment"),

                # --- Model selection (COMBO selector first, then STRING free input) --- #
                io.Combo.Input("model_select", options=[cls._CHOICE_PLACEHOLDER],
                    display_name="Model Select",
                    tooltip="Dropdown to select a vision model. Selection will fill the 'model' field below."),
                io.String.Input("model", default="",
                    display_name="Model",
                    tooltip="Vision model name (free input). Can be typed manually or selected from the dropdown above."),
                io.Combo.Input("model_NoVision_select", options=[cls._CHOICE_PLACEHOLDER],
                    display_name="Text-Only Model Select",
                    tooltip="Dropdown to select a text-only model. Selection will fill the 'model_NoVision' field below."),
                io.String.Input("model_NoVision", default="",
                    display_name="Text-Only Model",
                    tooltip="Text-only model name (free input). Used when no image/video/audio is provided."),

                # --- Prompts --- #
                io.String.Input("system_prompt", multiline=True, default="You are a helpful AI assistant.",
                    display_name="System Prompt",
                    tooltip="System prompt that defines the AI's role and behavior"),
                io.String.Input("user_prompt", multiline=True, default="Describe this image or answer my question.",
                    display_name="User Prompt",
                    tooltip="Your question or instruction for the AI"),

                # --- Sampling parameters --- #
                io.Float.Input("temperature", default=0.7, min=0.0, max=2.0, step=0.05,
                    display_name="Temperature",
                    tooltip="Randomness: higher is more creative, lower is more stable"),
                io.Int.Input("top_k", default=40, min=1, max=100,
                    display_name="Top K",
                    tooltip="Pick next word from top K candidates"),
                io.Int.Input("seed", default=-1, min=-1, max=0xffffffffffffffff,
                    display_name="Seed",
                    tooltip="Random seed for reproducibility, -1 for random"),
                io.Int.Input("context_length", default=2048, min=-1, max=128000, step=256,
                    display_name="Context Length",
                    tooltip="Context window size. Set to -1 or 0 to omit num_ctx/n_ctx and let the server use its default context length"),
                io.Int.Input("timeout", default=180, min=1, max=3600, step=1,
                    display_name="Timeout",
                    tooltip="Timeout in seconds for the LLM generation request"),

                # --- Extended features (static, fixed array indices) --- #
                # Reasoning effort: a dropdown (reasoning_effort_select) that fills
                # the free-text field (reasoning_effort). The dropdown options stay
                # English in every UI language; the free-text field accepts any
                # custom string. The value is sent to the server inside
                # chat_template_kwargs (and mirrored at the top level as a
                # fallback), which requires the LLM server to enable its Jinja
                # template.
                io.Combo.Input("reasoning_effort_select",
                    options=[cls._REASONING_EFFORT_PLACEHOLDER, "off", "minimal", "low", "medium", "high", "xhigh", "max"],
                    default=cls._REASONING_EFFORT_PLACEHOLDER,
                    display_name="Reasoning Effort Select",
                    tooltip="Dropdown to pick a reasoning effort. Selection will fill the 'reasoning_effort' field below."),
                io.String.Input("reasoning_effort", default="off",
                    display_name="Reasoning Effort",
                    tooltip="Reasoning effort sent to the server (requires the LLM server to enable its Jinja template). Can be typed manually or selected from the dropdown above. 'off'/'none' disables thinking."),
                io.Boolean.Input("separate_thinking", default=False, label_on="Enable", label_off="Disable",
                    display_name="Separate Thinking",
                    tooltip="Separate AI's thinking process from final answer"),
                io.String.Input("think_start_tag", default="<think>",
                    display_name="Think Start Tag",
                    tooltip="Opening tag to mark the start of thinking content"),
                io.String.Input("think_end_tag", default="</think>",
                    display_name="Think End Tag",
                    tooltip="Closing tag to mark the end of thinking content"),

                io.Boolean.Input("clean_comfy_vram_before_gen", default=False, label_on="Enable", label_off="Disable",
                    display_name="Clean VRAM Before Gen",
                    tooltip="Clear ComfyUI VRAM before generation to avoid OOM"),

                io.Boolean.Input("unload_after_gen", default=False, label_on="Enable", label_off="Disable",
                    display_name="Unload After Gen",
                    tooltip="Unload model after generation to free VRAM"),
                io.String.Input("unload_endpoint", default="auto",
                    display_name="Unload Endpoint",
                    tooltip="API endpoint path for unloading the model. 'auto' uses the endpoint preset for the selected Server Type; a custom value is used as-is."),
                # Unload Timeout 控件定义复用 LLMUnload.py 中的公用代码
                # （unload_timeout_input），保证与 LLM Unload 节点完全一致。
                _get_unload_timeout_shared().unload_timeout_input(),

                io.Boolean.Input("cache_prompt", default=False, label_on="Enable", label_off="Disable",
                    display_name="Cache Prompt",
                    tooltip="Cache prompts to speed up repeated requests"),

                io.Boolean.Input("auto_lock", default=False, label_on="Enable", label_off="Disable",
                    display_name="Auto Lock",
                    tooltip="When enabled, the Streaming Text panel automatically locks the result once generation completes"),

                # --- Multimodal sampling controls --- #
                io.Int.Input("frame_step", default=1, min=1,
                    display_name="Frame Step",
                    tooltip="Frame sampling interval per reference video: keeps 1 frame out of every frame_step source frames (n = ceil(total / frame_step)), then capped by max_video_frames. Default 1 (keep every frame)."),
                io.Int.Input("max_video_frames", default=-1, min=-1,
                    display_name="Max Video Frames",
                    tooltip="Maximum number of frames sent per video (to avoid exceeding context length). Set to -1 or 0 to disable the cap and send all frames."),
                io.Boolean.Input("enable_audio", default=False, label_on="Enable", label_off="Disable",
                    display_name="Enable Audio",
                    tooltip="Encode and send audio references to the API (only if the model supports audio)"),

                # --- Locked-result transport inputs --- #
                # These three inputs carry the locked result to execute(). They are
                # NOT the storage authority: the frontend keeps the authoritative
                # copy in the node's `properties` (workflow JSON, name-keyed) and
                # mirrors it into these widgets by widget name before queueing, so
                # nothing here depends on widget order. When use_locked is true,
                # execute() skips the LLM call and returns the locked
                # text/reasoning directly, so re-running the workflow (or sharing
                # it) does not require calling the LLM again.
                #
                # `advanced=True` keeps them out of the node UI using ComfyUI's own
                # mechanism, instead of overriding widget draw/computeSize in JS.
                io.Boolean.Input("use_locked", default=False, advanced=True,
                    display_name="Use Locked",
                    tooltip="When true, skip LLM generation and return the locked result"),
                io.String.Input("locked_text", default="", advanced=True,
                    display_name="Locked Text",
                    tooltip="Locked final text returned when use_locked is true"),
                io.String.Input("locked_reasoning", default="", advanced=True,
                    display_name="Locked Reasoning",
                    tooltip="Locked reasoning text returned when use_locked is true"),

                # --- Dynamic multimodal inputs (Autogrow) --- #
                io.Autogrow.Input("images", optional=True,
                    template=io.Autogrow.TemplatePrefix(
                        input=io.Image.Input("image", display_name="Reference Image", tooltip="Reference image for vision model analysis"),
                        prefix="image_", min=0, max=32)),
                io.Autogrow.Input("videos", optional=True,
                    template=io.Autogrow.TemplatePrefix(
                        input=io.Image.Input("video", display_name="Reference Video", tooltip="Reference video frames [B,H,W,C] at native fps"),
                        prefix="video_", min=0, max=32)),
                io.Autogrow.Input("video_audios", optional=True,
                    template=io.Autogrow.TemplatePrefix(
                        input=io.Audio.Input("video_audio", display_name="Video Audio", tooltip="Soundtrack of the same-numbered reference video"),
                        prefix="video_audio_", min=0, max=32)),
                io.Autogrow.Input("audios", optional=True,
                    template=io.Autogrow.TemplatePrefix(
                        input=io.Audio.Input("audio", display_name="Reference Audio", tooltip="Standalone reference audio"),
                        prefix="audio_", min=0, max=32)),
            ],
            outputs=[
                io.String.Output(display_name="text"),
                io.String.Output(display_name="reasoning"),
            ],
        )

    @classmethod
    def validate_inputs(cls, **kwargs) -> bool:
        """Accept any input values.

        The ``model_select`` / ``model_NoVision_select`` combo widgets are dynamic
        selectors whose options are populated client-side (see web/llm_model_fetcher.js)
        with real model names. Their value is only a convenience that copies into the
        ``model`` / ``model_NoVision`` string fields, so it is irrelevant to execution.

        However, when a workflow is saved while a combo holds a real model name (rather
        than the placeholder), that value is persisted into the workflow JSON. ComfyUI's
        generic combo validation would then reject it because the backend schema only
        declares the placeholder as a valid option, producing a "Value not in list" error.

        By defining ``validate_inputs(**kwargs)`` here, the generic combo validation is
        bypassed (execution.py skips it when ``validate_has_kwargs`` is True) and we
        accept any value, since the actual model used comes from the string fields.
        """
        return True

    @classmethod
    def fingerprint_inputs(cls, **kwargs):
        """Control ComfyUI's node caching (V3 equivalent of V1's IS_CHANGED).

        ComfyUI caches a node's output keyed by its inputs. Because this node
        streams its result, a user-initiated Stop returns only partial text,
        which ComfyUI would otherwise cache and reuse on the next run, skipping
        the node entirely.

        To fix that, we track whether the last generation was stopped
        (incomplete). When it was, we return a *changing* value so ComfyUI
        re-executes the node on the next run. When the generation completed
        fully, we return a *stable* value so the completed result is cached and
        the node is not re-run.

        When the result is locked (``use_locked`` is true), we always return a
        *stable* value so the node is cached and never re-runs the LLM. The
        cache key also incorporates the ``use_locked`` / ``locked_text`` /
        ``locked_reasoning`` input values, so unlocking (or editing the locked
        text) changes the key and forces a re-execution.

        ``uuid.uuid4()`` is used for the changing value. It is a 128-bit random
        value that is effectively guaranteed to differ on every call, so even
        repeated Stop/run cycles (e.g. from a script) can never collide and
        accidentally hit the cache. It also avoids any incrementing integer,
        so there is no overflow risk.
        """
        if kwargs.get("use_locked"):
            return "locked"
        if _get_last_generation_stopped():
            return str(uuid.uuid4())
        return "completed"

    # ======================= Media encoding helpers =======================

    @staticmethod
    def tensor_to_base64(tensor):
        """Convert a single image tensor [H,W,C] or [1,H,W,C] to base64 PNG."""
        if tensor.ndim == 4:
            image_np = tensor[0].cpu().numpy() * 255.0
        else:
            image_np = tensor.cpu().numpy() * 255.0
        image_np = np.clip(image_np, 0, 255).astype(np.uint8)
        img = Image.fromarray(image_np)
        buffered = BytesIO()
        img.save(buffered, format="PNG")
        return base64.b64encode(buffered.getvalue()).decode("utf-8")

    @staticmethod
    def audio_to_base64_wav(audio):
        """Convert an audio dict {waveform:[B,C,T], sample_rate:int} to base64 WAV."""
        waveform = audio["waveform"]
        sample_rate = audio["sample_rate"]
        # Take first batch item, mix to mono if needed
        wav = waveform[0]  # [C, T]
        if wav.ndim == 1:
            wav = wav.unsqueeze(0)
        if wav.shape[0] > 1:
            wav = wav.mean(dim=0, keepdim=True)
        wav = wav.cpu().numpy()
        # Convert float [-1,1] to int16
        wav = np.clip(wav, -1.0, 1.0)
        pcm = (wav * 32767.0).astype(np.int16)

        num_channels = 1
        sample_width = 2  # 16-bit
        frame_rate = int(sample_rate)
        num_frames = pcm.shape[-1]
        byte_rate = frame_rate * num_channels * sample_width
        block_align = num_channels * sample_width

        data = pcm.tobytes()
        header = struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF", 36 + len(data), b"WAVE",
            b"fmt ", 16, 1, num_channels, frame_rate, byte_rate, block_align, sample_width,
            b"data", len(data),
        )
        return base64.b64encode(header + data).decode("utf-8")

    @classmethod
    def _collect_images(cls, images):
        """Return ordered list of (index, tensor) from autogrow 'images'.

        ``index`` is the 0-based slot number parsed from the input key
        (image_0 -> 0, image_1 -> 1, ...). Callers should add 1 to produce
        a 1-based label for the LLM.
        """
        result = []
        for key, img in (images or {}).items():
            if img is None:
                continue
            idx = cls._parse_index(key)
            result.append((idx, img))
        # Sort by slot index so image_0 always comes before image_1
        result.sort(key=lambda item: item[0])
        return result

    @staticmethod
    def _parse_index(key):
        """Extract the trailing integer from an autogrow key like 'image_3'."""
        m = re.search(r"_(\d+)\s*$", str(key))
        if m:
            return int(m.group(1))
        return 0

    @classmethod
    def _collect_video_frames(cls, videos, frame_step, max_video_frames):
        """Return list of (video_index, frame_index, frame_tensor, timestamp_seconds).

        ``video_index`` is the 0-based slot number parsed from the input key
        (video_0 -> 0, video_1 -> 1, ...). ``frame_index`` is the 0-based
        position of the sampled frame within that video. Callers should add 1
        to both to produce 1-based labels (video_1_frame_1, ...).

        The video input is a raw frame tensor [B, H, W, C] (B = frame count) with no
        frame-rate metadata, so ``frame_step`` is interpreted as a sampling
        interval: 1 frame is kept out of every ``frame_step`` source frames
        (frame 0, frame_step, 2*frame_step, ...), capped by ``max_video_frames``.
        When ``max_video_frames`` is -1 or 0 the cap is disabled and all sampled
        frames are kept.
        """
        result = []
        for key, video in (videos or {}).items():
            if video is None:
                continue
            video_index = cls._parse_index(key)
            # video: [B, H, W, C], B = frame count
            total = video.shape[0]
            if total == 0:
                continue
            # Keep 1 frame out of every frame_step source frames. When
            # max_video_frames is -1 or 0 the cap is disabled and all sampled
            # frames are kept.
            step = max(1, int(frame_step))
            indices = list(range(0, total, step))
            if max_video_frames and max_video_frames > 0:
                indices = indices[:max_video_frames]
            for frame_index, i in enumerate(indices):
                result.append((video_index, frame_index, video[i], float(i)))
        # Sort by video slot index so video_0 frames come before video_1 frames
        result.sort(key=lambda item: (item[0], item[1]))
        return result

    @classmethod
    def execute(cls, base_url, api_key,
                config_select, config_name,
                model_select, model, model_NoVision_select, model_NoVision,
                system_prompt, user_prompt,
                temperature, top_k, seed, context_length, timeout,
                reasoning_effort_select, reasoning_effort, separate_thinking, think_start_tag, think_end_tag,
                clean_comfy_vram_before_gen,
                unload_after_gen, unload_endpoint, unload_timeout,
                server_type,
                cache_prompt, auto_lock,
                frame_step, max_video_frames, enable_audio,
                use_locked=False, locked_text="", locked_reasoning="",
                images=None, videos=None, video_audios=None, audios=None) -> io.NodeOutput:

        # --- Locked-result fast path ---
        # When the user has locked the result on the Streaming Text panel, skip
        # the entire LLM generation and return the locked text/reasoning directly.
        # This lets a saved/shared workflow be re-run without calling the LLM
        # service again; downstream nodes simply consume the locked output.
        if use_locked:
            print("[zyd232 LLM] Result is locked; returning locked text without calling the LLM.")
            return io.NodeOutput(locked_text or "", locked_reasoning or "")

        # --- Resolve the execution scope (prompt_id + node_id) so the frontend
        # can correlate streamed text chunks to this specific node instance AND
        # to the workflow tab that queued this prompt. The prompt_id is what lets
        # the frontend keep Streaming Text panels of same-id nodes in different
        # workflow tabs isolated from each other (see web/tab_scope.js). ---
        scope = get_execution_scope()
        node_id = scope.get("node_id")

        # --- Resolve api_key: prefer stored config file; fall back to widget value ---
        resolved_api_key = api_key.strip() if api_key else ""
        config_name_raw = (config_name or "").strip()
        safe_config_name = sanitize_config_name(config_name_raw) if config_name_raw else "Default"

        cfg_data = load_config_file(safe_config_name) or {}
        stored_api_key = cfg_data.get("api_key", "")

        if resolved_api_key == API_KEY_MASKED:
            # Widget was showing masked placeholder; prefer stored value
            if stored_api_key:
                resolved_api_key = stored_api_key
            # else: keep empty (no fallback possible)

        # --- ENV: prefix processing ---
        actual_key = resolved_api_key
        if actual_key.startswith("ENV:"):
            env_var_name = actual_key.split("ENV:")[1].strip()
            actual_key = os.environ.get(env_var_name, "")
            if not actual_key:
                if stored_api_key:
                    actual_key = stored_api_key
                else:
                    print(f"[zyd232 LLM] Warning: Environment variable '{env_var_name}' not found and no stored api_key available.")

        # --- Fallback: if the key is STILL empty, try the Default preset as last resort ---
        if not actual_key:
            default_cfg = load_config_file("Default") or {}
            if default_cfg.get("api_key"):
                actual_key = default_cfg["api_key"]

        # ---------------------------------------------------
        # Rest of the original logic follows unchanged
        # ---------------------------------------------------

        # 兜底空字符串的情况
        if not think_start_tag.strip(): think_start_tag = "<think>"
        if not think_end_tag.strip(): think_end_tag = "</think>"
        if not unload_endpoint.strip(): unload_endpoint = ""
        if not server_type or server_type not in ("auto", "openai", "vllm", "llama.cpp", "ollama"):
            server_type = "auto"

        if clean_comfy_vram_before_gen:
            try:
                print("[zyd232 LLM] Purging ComfyUI VRAM prior to LLM compilation...")
                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                    torch.cuda.ipc_collect()
                comfy.model_management.unload_all_models()
                comfy.model_management.soft_empty_cache()
                print("[zyd232 LLM] ComfyUI VRAM purged successfully.")
            except Exception as e:
                print(f"[zyd232 LLM] Purge execution error: {e}")

        clean_base_url = base_url.strip().rstrip("/")
        v1_url = clean_base_url if (clean_base_url.endswith("/v1") or clean_base_url.endswith("/v1/")) else f"{clean_base_url}/v1"
        chat_url = f"{v1_url}/chat/completions"

        headers = {"Authorization": f"Bearer {actual_key}", "Content-Type": "application/json"}

        messages = []

        adjusted_system_prompt = system_prompt
        if not separate_thinking:
            extra_instruction = " Please provide the direct answer immediately. Do NOT output any thinking process or internal reasoning."
            adjusted_system_prompt = system_prompt + extra_instruction if system_prompt.strip() else extra_instruction
        else:
            # When separate_thinking is enabled, instruct the model to wrap its
            # internal reasoning in the configured think tags so the streaming
            # state machine can separate it from the final answer in real time.
            think_instruction = (
                f" Please put your internal reasoning/thinking process inside "
                f"{think_start_tag} and {think_end_tag} tags, then provide the "
                f"final answer after the closing tag."
            )
            adjusted_system_prompt = system_prompt + think_instruction if system_prompt.strip() else think_instruction

        if adjusted_system_prompt.strip():
            messages.append({"role": "system", "content": adjusted_system_prompt})

        # ======================= Build multimodal user content =======================
        # Collect all media with their 0-based slot indices so we can label them
        # with 1-based tags for the LLM (image_0 -> image_1, video_0 -> video_1, ...).
        all_images = cls._collect_images(images)          # [(idx, tensor)]
        video_frames = cls._collect_video_frames(videos, frame_step, max_video_frames)  # [(v_idx, f_idx, frame, ts)]

        # Collect audio separately so video_audios and audios keep distinct labels.
        video_audio_items = []  # [(idx, audio)]
        for key, a in (video_audios or {}).items():
            if a is not None:
                video_audio_items.append((cls._parse_index(key), a))
        video_audio_items.sort(key=lambda item: item[0])

        audio_items = []  # [(idx, audio)]
        for key, a in (audios or {}).items():
            if a is not None:
                audio_items.append((cls._parse_index(key), a))
        audio_items.sort(key=lambda item: item[0])

        has_media = bool(all_images) or bool(video_frames) or bool(video_audio_items) or bool(audio_items)

        # --- Register the active generation EARLY so the Stop button can also
        # interrupt the (potentially slow) multimodal base64-encoding phase that
        # runs before the streaming request is submitted. Without this, clicking
        # Stop while images/videos are being encoded would find no active
        # generation and the stop flag would never be set, so the node would keep
        # running until encoding ends.
        # The model is a placeholder here; it is updated to actual_model after
        # encoding (see below). ---
        register_active_generation({
            "base_url": clean_base_url,
            "model": model,
            "api_key": actual_key,
            "server_type": server_type,
        })
        encoding_stopped = False

        # Start with the user prompt text.
        content = [{"type": "text", "text": user_prompt}]

        # Build a media manifest overview so the model knows what is coming and
        # in what order. Only include categories that are actually present.
        if has_media:
            manifest_lines = ["[媒体清单 Media manifest]"]
            if all_images:
                manifest_lines.append("图片 Images: " + ", ".join(f"image_{idx + 1}" for idx, _ in all_images))
            if video_frames:
                # Group frame counts per video for the manifest.
                video_frame_counts = {}
                for v_idx, f_idx, _frame, _ts in video_frames:
                    video_frame_counts[v_idx] = video_frame_counts.get(v_idx, 0) + 1
                manifest_lines.append(
                    "视频 Videos: "
                    + ", ".join(f"video_{v_idx + 1} (共{count}帧)" for v_idx, count in sorted(video_frame_counts.items()))
                )
            if video_audio_items and enable_audio:
                manifest_lines.append("视频音频 Video audio: " + ", ".join(f"video_audio_{idx + 1}" for idx, _ in video_audio_items))
            if audio_items and enable_audio:
                manifest_lines.append("独立音频 Audio: " + ", ".join(f"audio_{idx + 1}" for idx, _ in audio_items))
            manifest_lines.append("请按上述编号引用对应的图片、视频帧或音频。")
            content.append({"type": "text", "text": "\n".join(manifest_lines)})

        # Append each image with a 1-based label right before it.
        for idx, img in all_images:
            if is_generation_stopped():
                encoding_stopped = True
                break
            content.append({"type": "text", "text": f"[image_{idx + 1}]"})
            b64 = cls.tensor_to_base64(img)
            content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})

        # Append each sampled video frame with a per-video 1-based label.
        for v_idx, f_idx, frame, _ts in video_frames:
            if is_generation_stopped():
                encoding_stopped = True
                break
            content.append({"type": "text", "text": f"[video_{v_idx + 1}_frame_{f_idx + 1}]"})
            b64 = cls.tensor_to_base64(frame)
            content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})

        # Append audio (video_audios + audios) if enabled, each with its own label.
        if video_audio_items or audio_items:
            if enable_audio:
                for idx, a in video_audio_items:
                    if is_generation_stopped():
                        encoding_stopped = True
                        break
                    try:
                        content.append({"type": "text", "text": f"[video_audio_{idx + 1}]"})
                        b64 = cls.audio_to_base64_wav(a)
                        content.append({"type": "input_audio", "input_audio": {
                            "data": f"data:audio/wav;base64,{b64}",
                            "format": "wav",
                        }})
                    except Exception as e:
                        print(f"[zyd232 LLM] Failed to encode video audio: {e}")
                if not encoding_stopped:
                    for idx, a in audio_items:
                        if is_generation_stopped():
                            encoding_stopped = True
                            break
                        try:
                            content.append({"type": "text", "text": f"[audio_{idx + 1}]"})
                            b64 = cls.audio_to_base64_wav(a)
                            content.append({"type": "input_audio", "input_audio": {
                                "data": f"data:audio/wav;base64,{b64}",
                                "format": "wav",
                            }})
                        except Exception as e:
                            print(f"[zyd232 LLM] Failed to encode audio: {e}")
            else:
                print("[zyd232 LLM] Audio references provided but 'enable_audio' is disabled; skipping audio.")

        messages.append({"role": "user", "content": content})

        # If the user pressed Stop during the multimodal encoding phase, abort
        # before sending the request and return the (empty) partial result. This
        # mirrors the stop path taken when the streaming task is interrupted, so
        # the frontend receives a terminal done/stopped event and the node is
        # marked as stopped (forcing a re-run on the next execution).
        if encoding_stopped:
            print("[zyd232 LLM] Generation stopped during multimodal encoding.")
            push_stream_event(scope, "", "", done=True, stopped=True)
            _set_last_generation_stopped(True)
            clear_active_generation()
            return io.NodeOutput("", "")

        # Decide which model to use
        if has_media:
            actual_model = model
        else:
            actual_model = model_NoVision

        # --- ServerAdapter: 根据 server_type 获取适配器，统一处理 payload /
        # reasoning_effort / unload / stop / 流式解析等服务器标准差异。 ---
        adapter = get_adapter(server_type, clean_base_url, actual_key)

        # 使用适配器提供的聊天端点（不同服务器端点路径不同，如 Ollama 为 /api/chat）。
        chat_url = adapter.chat_endpoint(clean_base_url)

        payload = adapter.build_payload(PayloadContext(
            model=actual_model, messages=messages, temperature=temperature,
            top_k=top_k, seed=seed, context_length=context_length,
            reasoning_effort=reasoning_effort, separate_thinking=separate_thinking,
            cache_prompt=cache_prompt,
        ))

        if not separate_thinking:
            payload["thinking_config"] = {"mode": "none"}

        full_text = ""
        reasoning = ""
        final_text = ""

        # --- Refresh the active-generation registry with the resolved model ---
        # (registered earlier, before encoding, so the Stop button could interrupt
        # the encoding phase; here we update the model metadata now that it is
        # known. register_active_generation resets the stopped flag, which is safe
        # because if the user had stopped during encoding we would have returned
        # above and never reached this point.) ---
        register_active_generation({
            "base_url": clean_base_url,
            "model": actual_model,
            "api_key": actual_key,
            "server_type": server_type,
        })

        # --- Submit the streaming request as an asyncio task on ComfyUI's event
        # loop, then wait for it. Cancelling the task (via Stop) immediately
        # interrupts the connection and the stream reader, so no background
        # threads or polling loops are needed. ---
        loop = PromptServer.instance.loop

        def _run_stream(url, payload_dict, push_done=True):
            """Submit _stream_async to the event loop and wait for the result.

            Returns a ``(full_text, reasoning)`` tuple. On Stop the task is
            cancelled (by the stop endpoint), which makes future.result() raise
            CancelledError; we translate that into a URLError so execute() treats
            it as a user-initiated stop.
            """
            future = asyncio.run_coroutine_threadsafe(
                _stream_async(url, payload_dict, headers, scope, adapter,
                              think_start_tag, think_end_tag, separate_thinking, push_done),
                loop
            )
            set_active_task(future)
            try:
                return future.result(timeout=timeout)
            except concurrent.futures.CancelledError:
                raise urllib.error.URLError("Generation stopped by user")
            except concurrent.futures.TimeoutError:
                future.cancel()
                raise urllib.error.URLError(f"Request timed out after {timeout}s")
            finally:
                clear_active_task()

        try:
            print(f"[zyd232 LLM] Sending request to {chat_url} with model: {actual_model}...")
            try:
                full_text, reasoning = _run_stream(chat_url, payload, push_done=True)
            except urllib.error.HTTPError as e:
                if e.code == 404 and "/v1" not in clean_base_url:
                    full_text, reasoning = _run_stream(f"{clean_base_url}/chat/completions", payload, push_done=True)
                elif not has_media and actual_model != model and e.code not in [200, 204]:
                    # Fallback: model_NoVision failed, fall back to model
                    print(f"[zyd232 LLM] model_NoVision '{actual_model}' failed (HTTP {e.code}), falling back to model: {model}")
                    actual_model = model
                    payload["model"] = model
                    print(f"[zyd232 LLM] Retrying with fallback model: {model}...")
                    try:
                        full_text, reasoning = _run_stream(chat_url, payload, push_done=True)
                    except urllib.error.HTTPError as e2:
                        if e2.code == 404 and "/v1" not in clean_base_url:
                            full_text, reasoning = _run_stream(f"{clean_base_url}/chat/completions", payload, push_done=True)
                        else:
                            raise e2
                else:
                    raise e

            final_text = full_text

            escaped_start = re.escape(think_start_tag)
            escaped_end = re.escape(think_end_tag)
            pattern = f"{escaped_start}(.*?){escaped_end}"
            match = re.search(pattern, full_text, re.DOTALL)

            if separate_thinking:
                if not reasoning and match:
                    reasoning = match.group(1).strip()
                    final_text = re.sub(pattern, "", full_text, flags=re.DOTALL).strip()
            else:
                if match:
                    final_text = re.sub(pattern, "", full_text, flags=re.DOTALL).strip()
                reasoning = ""

        except Exception as e:
            # If the Stop button was pressed, the streaming connection was closed.
            # Return the text accumulated so far instead of a raw connection error.
            was_stopped = is_generation_stopped()
            if was_stopped:
                print("[zyd232 LLM] Generation stopped by user.")
                # The streaming task was cancelled by Stop, so the normal "done"
                # push inside _stream_async() was skipped by the cancellation.
                # Push a terminal done event here so the frontend resets its
                # streaming state (otherwise the next generation would not clear
                # the previous partial content).
                push_stream_event(scope, "", "", done=True, stopped=True)
            else:
                # Generation failed with a real error (not a user Stop). Extract a
                # readable message and surface it to the frontend as an Error status
                # instead of silently returning empty text. We also interrupt the
                # workflow (like Stop Generation) so downstream nodes do not run on
                # empty/garbage output.
                error_msg = _extract_error_message(e)
                print(f"[zyd232 LLM] Generation failed: {error_msg}")
                # Push a terminal error event so the frontend shows the Error status
                # and the message in the Streaming Text panel.
                push_stream_event(scope, "", "", done=True, error=error_msg)
                # Interrupt the workflow so execution does not continue downstream.
                try:
                    nodes.interrupt_processing()
                    print("[zyd232 LLM] Workflow interrupted due to generation error.")
                except Exception as ie:
                    print(f"[zyd232 LLM] Failed to interrupt workflow on error: {ie}")
                final_text = ""
                reasoning = ""
        finally:
            # Record whether this generation was stopped (incomplete) so that
            # fingerprint_inputs can force a re-run on the next execution. This
            # must be captured before clearing the active-generation registry.
            _generation_was_stopped = is_generation_stopped()
            _set_last_generation_stopped(_generation_was_stopped)
            # Always clear the active generation registry once execution finishes.
            clear_active_generation()

        # Unload requests are sent whenever the generation was stopped OR the
        # unload option is enabled. This is essential: llama.cpp stops processing
        # (and unloads the model) only when it receives an unload/exit command,
        # NOT when the streaming connection is closed. So even if the user has not
        # enabled the unload option, a Stop must still send the unload command,
        # otherwise the server would keep processing the multimodal prompt.
        #
        # The adapter's build_unload returns the appropriate unload request(s)
        # for the selected server type (endpoint / HTTP method / payload).
        # ``unload_endpoint`` is an optional user override; when empty the adapter
        # uses its server-type default.
        #
        # Unload dispatch strategy (hybrid):
        #   * Stop scenario (_generation_was_stopped): the workflow has already
        #     been interrupted by interrupt_processing(), so downstream nodes will
        #     NOT run. We only need to make the server stop/unload, so requests are
        #     dispatched on background daemon threads and never block execute().
        #   * Normal unload scenario (unload_after_gen): the workflow WILL continue
        #     to downstream nodes. If we return before the server has actually
        #     released its VRAM, a downstream node that loads a large model can OOM.
        #     So we use the hybrid strategy (_unload_and_wait): send the unload
        #     request synchronously, then poll /v1/models to confirm the model is
        #     released, bounded by unload_timeout so the node never blocks the
        #     workflow indefinitely.
        # Unload Timeout 归一化复用 LLMUnload.py 中的公用代码
        # （parse_unload_timeout），保证与 LLM Unload 节点行为一致。
        unload_timeout = _get_unload_timeout_shared().parse_unload_timeout(unload_timeout)
        if _generation_was_stopped or unload_after_gen:
            try:
                if _generation_was_stopped:
                    # Stop scenario: workflow is interrupted, keep it async.
                    unload_reqs = adapter.build_unload(UnloadContext(
                        base_url=clean_base_url, model=actual_model,
                        unload_endpoint=unload_endpoint or None,
                    ))
                    # auto 模式兜底：当 server_type=auto 且探测失败（回退到 OpenAI，
                    # 无卸载请求）时，尝试向所有可能的 unload 端点发送信号，确保
                    # 卸载/停止信号能送达（无害的 404 会被服务器忽略）。
                    if server_type == "auto" and not unload_reqs:
                        unload_reqs = [
                            UnloadRequest(url=f"{clean_base_url}/models/unload", method="POST", payload={"model": actual_model}),
                            UnloadRequest(url=f"{clean_base_url}/v1/models/unload", method="DELETE", payload={"action": "unload", "model": actual_model, "keep_alive": 0}),
                            UnloadRequest(url=f"{clean_base_url}/api/generate", method="POST", payload={"model": actual_model, "keep_alive": 0}),
                        ]
                    for req in unload_reqs:
                        print(f"[zyd232 LLM] Sending unload request to: {req.url} (method={req.method})")
                        send_unload_async(req.url, req.payload, headers, method=req.method)
                else:
                    # Normal unload scenario: wait for the server to release VRAM
                    # so downstream nodes do not OOM.
                    unload_and_wait(
                        adapter, clean_base_url, actual_model, headers,
                        unload_endpoint, server_type,
                        timeout_sec=unload_timeout,
                    )
            except Exception as e:
                print(f"[zyd232 LLM] Unload request failed: {e}")

        # --- Auto-lock persistence into the executing prompt & workflow ---
        # When auto_lock is enabled and the generation completed (not stopped),
        # write the generated text/reasoning into this node's inputs inside the
        # currently-executing prompt AND into the node record of the frontend
        # canvas workflow (extra_pnginfo.workflow).
        #
        # Why both? ComfyUI keeps two independent representations:
        #   * prompt   -> backend execution API JSON (dynprompt.get_original_prompt())
        #   * workflow -> frontend canvas UI workflow (extra_pnginfo.workflow)
        # When a saved image/video is dragged back into ComfyUI, the frontend
        # loads the *workflow* (not the prompt), so both must be updated for the
        # Streaming Text panel to show the locked state after reload.
        #
        # The workflow side is written into the node's `properties` (same
        # name-keyed record the frontend uses). It deliberately does NOT touch
        # `widgets_values`: that array is positional, so writing wv[-3]/wv[-2]/
        # wv[-1] corrupts unrelated widgets as soon as the widget set changes.
        if auto_lock and not _generation_was_stopped:
            try:
                hidden = getattr(cls, "hidden", None)
                # 1) Update the backend execution prompt (same mutable reference
                #    returned by dynprompt.get_original_prompt()).
                prompt = getattr(hidden, "prompt", None) if hidden is not None else None
                if prompt is not None:
                    node_prompt = prompt.get(str(node_id), {}).get("inputs", {})
                    node_prompt["use_locked"] = True
                    node_prompt["locked_text"] = final_text
                    node_prompt["locked_reasoning"] = reasoning
                    print("[zyd232 LLM] Auto-lock persisted into executing prompt for metadata.")
                # 2) Update the frontend canvas workflow (extra_pnginfo.workflow)
                #    so dragging the saved image back in shows the locked state.
                extra_pnginfo = getattr(hidden, "extra_pnginfo", None) if hidden is not None else None
                workflow = (extra_pnginfo or {}).get("workflow") if isinstance(extra_pnginfo, dict) else None
                if isinstance(workflow, dict):
                    lock_record = {
                        "v": 1,
                        "locked": True,
                        "text": final_text,
                        "reasoning": reasoning,
                    }
                    for wf_node in _iter_workflow_nodes(workflow):
                        # Match by id first, fall back to type.
                        if str(wf_node.get("id")) != str(node_id) and wf_node.get("type") != "zyd232 LLMGenerator":
                            continue
                        _write_lock_property(wf_node, lock_record)
                        print("[zyd232 LLM] Auto-lock persisted into workflow for reload.")
                        break
            except Exception as e:
                print(f"[zyd232 LLM] Failed to auto-lock prompt: {e}")

        return io.NodeOutput(final_text, reasoning)


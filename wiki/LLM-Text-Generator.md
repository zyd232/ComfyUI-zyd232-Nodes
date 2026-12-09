<div align="center">

# LLM Text Generator

[![简体中文](https://img.shields.io/badge/简体中文-文档-blue)](LLM-Text-Generator-简中)

</div>

> Back to [Wiki Home](Home)

## Overview

The **LLM Text Generator** node connects to any **OpenAI-compatible** LLM service (Ollama, vLLM, llama.cpp, LocalAI, etc.) for text generation inside ComfyUI workflows. It supports multiple reference images, videos, and audio, and can display generated text in real time via streaming (SSE).

- **Class name**: `zyd232 LLMGenerator`
- **Category**: `zyd232 Nodes/LLM`
- **Outputs**: `text` (final answer), `reasoning` (thinking process)

---

## Table of Contents

- [Config Preset System](#config-preset-system)
- [API Key & Environment Variables](#api-key--environment-variables)
- [Model Selection](#model-selection)
- [Multimodal Inputs (Images / Videos / Audio)](#multimodal-inputs-images--videos--audio)
- [Streaming Text Display](#streaming-text-display)
- [Lock Result](#lock-result)
- [Reasoning Effort](#reasoning-effort)
- [Thinking / Reasoning Mode](#thinking--reasoning-mode)
- [Other Parameters Quick Reference](#other-parameters-quick-reference)

---

## Config Preset System

Save all your settings (API URL, key, model, prompts, parameters) as named presets and switch between them with one click. Presets are stored in a single JSON file (`presets/llm_text_generator_presets.json`).

### How to use

1. **Configure the node** — Fill in `base_url`, `api_key`, choose a model, write your prompts, and set other parameters.
2. **Name your preset** — Type a name into the **config_name** field (e.g., "My Ollama", "GPT-4o"). Invalid file-system characters are automatically removed.
3. **Save** — Click **💾 Save Config & Hide API**. All current settings are saved under that name, and your `api_key` is hidden as `********` for security.
4. **Switch presets** — Pick any saved preset from the **config_select** dropdown. All fields are filled in automatically (no separate "Load" button needed).
5. **Delete** — Select a preset in the dropdown, then click **🗑 Delete**. The built-in "Default" preset cannot be deleted.
6. **Refresh list** — Click **🔄 Refresh Config List** to reload the preset dropdown at any time.

### Tips

- **"Default"** is always available as a fallback preset.
- After saving, your `api_key` shows as `********` but the real key is still used behind the scenes.
- Create separate presets for different LLM backends (e.g., one for Ollama, one for vLLM) and switch instantly.

---

## API Key & Environment Variables

- The `api_key` field accepts a plain key, or `ENV:var_name` to read the key from an environment variable at runtime.
- If the widget shows the masked placeholder `********`, the real key is loaded from the saved preset automatically.
- As a last resort, the node falls back to the `api_key` stored in the **Default** preset.

---

## Model Selection

Two dropdown selectors are provided:

- **model_select** — Pick a vision model (used when an image/video/audio is connected). After picking, the dropdown resets to the placeholder.
- **model_NoVision_select** — Pick a text-only model (used when no media is connected). Resets after picking too.

You can also type model names directly into the **model** / **model_NoVision** text fields. Click **🔄 Refresh Model List** to re-fetch available models from your API server.

> When no image/video/audio input is connected, the node automatically uses **model_NoVision**. If that model fails, it falls back to **model**.

---

## Multimodal Inputs (Images / Videos / Audio)

The node supports multiple reference images, videos, and audio via autogrow inputs:

| Input | Description | Max count |
|-------|-------------|-----------|
| **images** | Reference images (`image_0`, `image_1`, …), converted to base64 PNG | 0–32 |
| **videos** | Reference videos (`video_0`, …); frames are sampled and sent as images | 0–32 |
| **video_audios** | Soundtrack of the same-numbered reference video (`video_audio_0`, …) | 0–32 |
| **audios** | Standalone reference audio (`audio_0`, …) | 0–32 |

> The inputs follow the same pattern as MiniMax H3 Reference to Video: connect `image_0` to reveal `image_1`, and so on.

### ⚠️ Input port numbering (0-based) vs. prompt numbering (1-based)

**Input ports** are numbered starting from **0** (`image_0`, `image_1`, `video_0`, …), but the **prompt labels** sent to the LLM start from **1** (`image_1`, `image_2`, `video_1`, …). The two differ by **1** — do not confuse them.

| Input port (0-based) | Prompt label (1-based) |
|----------------------|------------------------|
| `image_0` | `image_1` |
| `image_1` | `image_2` |
| `image_2` | `image_3` |
| `video_0` | `video_1` |
| `video_1` | `video_2` |
| `video_audio_0` | `video_audio_1` |
| `audio_0` | `audio_1` |

Video frame labels also start from 1: `video_1_frame_1`, `video_1_frame_2`, … (corresponding to frames 1 and 2 of input port `video_0`).

**Example**: Suppose you connect 3 reference images (input ports `image_0`, `image_1`, `image_2`). In your prompt you should refer to them like this:

> Compare the composition of **Image 1** and **Image 2**, and describe the subject in **Image 3**.

Here **Image 1** maps to input port `image_0`, **Image 2** maps to `image_1`, and **Image 3** maps to `image_2`. The node automatically annotates these 1-based labels (`image_1`, `image_2`, `image_3`) in the media manifest sent to the model and instructs it to reference them by those numbers, so your prompt must use **1-based** numbering (i.e. start counting from 1).

### Video sampling controls

- **frame_step** — Frame sampling interval per reference video (default `1`). Keeps 1 frame out of every `frame_step` source frames (`n = ceil(total / frame_step)`), then capped by `max_video_frames`. Set to `1` to keep every frame.
- **max_video_frames** — Maximum number of frames sent per video to avoid exceeding the context length (default `-1`). Set to `-1` or `0` to disable the cap and send all sampled frames.

### Audio controls

- **enable_audio** — Encode and send audio references to the API. Only enable if the model supports audio input. Audio is converted to base64 WAV.

---

## Streaming Text Display

The node shows the generated text in real time on a floating panel to the right of the node. As chunks arrive over WebSocket, the panel updates live while the model is still generating. The panel is a DOM overlay that follows the node when it is moved or the canvas is zoomed/panned, and it never overlaps the node's widgets.

The panel supports:

- **Collapse / Expand** (`▼` / `▶`) — hide or show the panel.
- **Show / Hide Reasoning** (`🧠` / `🚫`) — toggle the reasoning block.
- **Lock / Unlock Result** (`🔒` / `🔓`) — lock the current output so it is saved into the workflow and reused on the next run without calling the LLM again (see below).
- **Clear** (`✕`) — clear the displayed text. Disabled while the result is locked (unlock first).
- **Copy** (`⧉`) — copy the displayed text to the clipboard.
- **Auto-scroll** — the panel stays scrolled to the bottom while streaming; scroll manually to pause auto-scroll.

---

## Lock Result

When you finish a generation, you can **lock** the result so it is stored inside the workflow itself. This is useful when you want to save or share a workflow: other users (or a later re-run) will use the locked output directly and **skip the LLM service call entirely**.

### How to use

1. Run the node and wait for the generation to finish.
2. Click the **🔒 Lock** button on the Streaming Text panel's title bar. The current output (and reasoning, if shown) is saved into the workflow.
3. Save the workflow as usual — the locked result is embedded in the workflow JSON.
4. When the workflow is re-run (by you or anyone who loads the shared file), the node returns the locked text/reasoning directly without contacting the LLM server. Downstream nodes consume the locked result as normal.
5. To generate fresh output again, click **🔓 Unlock** and re-run.

### Notes

- Hovering over the lock button shows a tooltip explaining its function.
- While locked, the **Clear** button is disabled so the locked result cannot be accidentally wiped; unlock first to clear.
- Locking an empty result is allowed (it simply locks an empty output).
- Unlocking changes the node's inputs, which invalidates ComfyUI's cache and forces the node to re-run the LLM on the next execution.
- The locked result is saved together with the workflow: after closing and reopening the workflow, refreshing the page, or someone loading a workflow you shared, the Streaming Text panel shows the locked content **right away** (no button click needed). Workflows saved by older versions also show their existing locked result.
- Unlocking clears the locked copy stored in the workflow (the text already on screen stays until the next generation), so re-run before saving the workflow again.

### Auto-lock

The **auto_lock** toggle (a boolean button on the node, default **off**) automatically locks the result as soon as a generation **completes successfully**. When enabled, you no longer need to click the 🔒 button manually — the panel locks itself, persists the output into the workflow, and skips the LLM call on the next run.

- Auto-lock only triggers on a **successful** completion. If you **Stop** a generation (incomplete result), it is **not** auto-locked.
- If the result is already locked, auto-lock does nothing.
- The `auto_lock` setting is saved with your config presets, so it persists across nodes and workflows.

#### Generated images / videos also carry the locked text

When `auto_lock` is enabled, the locked result is also written into the workflow information saved with the generated image / video during generation, so:

- **Re-running that workflow** makes the LLM node return the locked text directly, without calling the LLM service again.
- **Dragging the generated image / video back into ComfyUI** loads the workflow with the Streaming Text panel already showing the **locked state** (🔒) and the locked text.

> In other words, the locked content is preserved whether you share the workflow file or the rendered image / video.

---

## Reasoning Effort

Control how much the model "thinks" before answering. This is especially useful for reasoning models (e.g. Qwen3) deployed locally with llama.cpp / vLLM, which can otherwise over-think and produce long, verbose reasoning.

- **reasoning_effort_select** — Dropdown to pick a reasoning effort: `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`. Selecting an option fills the **reasoning_effort** field below, then the dropdown resets to its placeholder. The option values stay English in every UI language.
- **reasoning_effort** — Free-text field for the reasoning effort sent to the server. You can type any custom string, or pick from the dropdown above.

> ⚠️ **Requires the LLM server to enable its Jinja template.** The control parameters are sent inside `chat_template_kwargs` (required by llama.cpp / older vLLM) and mirrored at the top level (vLLM / OpenAI native spec) as a fallback.

### Value mapping

| `reasoning_effort` value | `enable_thinking` sent to server | `reasoning_effort` sent to server |
|--------------------------|----------------------------------|-----------------------------------|
| *(empty)*                | *(not sent — server default)*    | *(not sent)*                      |
| `off` / `none`           | `false`                          | `none`                            |
| `minimal` … `max` or any custom string | `true`            | the value itself                  |

> If your backend does not support these template parameters (e.g. older Ollama) and returns a `400 Bad Request (Unknown parameter)` error, update the server or suppress thinking via the System Prompt instead.

---

## Thinking / Reasoning Mode

Enable **separate_thinking** to separate the model's reasoning chain from its final answer. Uses custom tags (`<think>` / `</think>` by default). Reasoning goes to the `reasoning` output, the answer to the `text` output.

- **separate_thinking** — Enable/disable separating the thinking process from the final answer.
- **think_start_tag** — Opening tag to mark the start of thinking content (default `<think>`).
- **think_end_tag** — Closing tag to mark the end of thinking content (default `</think>`).

---

## Other Parameters Quick Reference

| Parameter | What It Does | When to Enable |
|-----------|-------------|----------------|
| **cache_prompt** | Tells the server to cache prompts for faster repeated responses | Server supports caching (e.g., vLLM) |
| **auto_lock** | Automatically locks the result once a generation completes successfully | You want to persist output without clicking 🔒 manually |
| **clean_comfy_vram_before_gen** | Frees ComfyUI GPU memory before sending the LLM request | Limited VRAM |
| **unload_after_gen** | Sends an unload command to the server after generation | Using vLLM, Ollama, LocalAI, etc. |
| **server_type** | LLM server type: `auto` (probe-detects the server), `openai`, `vllm`, `llama.cpp`, `ollama`. Determines how the payload, reasoning effort and unload signals are built | When `auto` detection misidentifies your server |
| **unload_endpoint** | API endpoint path for the unload signal. `auto` uses the endpoint preset for the selected Server Type; a custom value is used as-is | Custom server unload path |
| **unload_timeout** | Max seconds to wait for the server to finish unloading before proceeding (`0`–`60`, default `1`; `0` = don't wait) | When unloading after generation or via the Unload button |
| **context_length** | Context window size (`num_ctx` / `n_ctx`); `-1`/`0` uses server default | Control memory usage / context size |
| **frame_step** | Frame sampling interval per reference video; keeps 1 frame out of every `frame_step` source frames (`n = ceil(total / frame_step)`), capped by `max_video_frames` | Using video inputs |
| **max_video_frames** | Max frames sent per video (avoids exceeding context length); `-1`/`0` disables the cap and sends all sampled frames | Using video inputs |
| **enable_audio** | Encode and send audio references to the API | Model supports audio input |
| **temperature** | Randomness: higher is more creative, lower is more stable (default `0.7`) | Control output style |
| **top_k** | Pick next word from top K candidates (default `40`) | Control diversity |
| **seed** | Random seed for reproducibility; `-1` for random (default `-1`) | Reproducible output |
| **timeout** | Timeout in seconds for the LLM generation request (default `180`) | Long-running tasks |

---

## Stop Generation

Click the **⏹ Stop Generation** button to interrupt the currently running request. The node uses streaming (SSE) generation; clicking Stop closes the active connection, which makes the server stop generating and the node return the text accumulated so far.

Depending on your server, closing the connection alone may not be enough:

- **llama.cpp** does not stop on connection close — Stop additionally sends its explicit unload/exit command so prompt processing actually halts.
- **Ollama / vLLM / OpenAI-compatible** servers stop as soon as the streaming connection is closed.

Stop also **interrupts the running workflow**, so downstream nodes do not execute with the partial text. A stopped (incomplete) generation is never cached or auto-locked — the node re-runs the LLM on the next execution.

---

## Manual Unload

Click the **📤 Unload Model** button (right below Stop Generation) to manually send an unload signal to the LLM server at any time — for example, to free VRAM immediately after an interrupted generation, without enabling `unload_after_gen`.

- All parameters (`base_url`, `api_key`, `server_type`, `unload_endpoint`, `unload_timeout`, model) are read from the currently selected **config preset**, so the signal always matches the preset's server settings.
- The node's own **model** field takes precedence over the model stored in the preset. If both are empty, the request is refused and the error is printed in the ComfyUI console.
- The same hybrid strategy as the [LLM Unload](LLM-Unload) node is used: a synchronous send plus polling to confirm the model was released, with the multi-endpoint fallback in `auto` mode.

> The unload runs on a background thread and never blocks the workflow; check the console for `[zyd232 LLM] Manual unload signal sent ...` to confirm it went out.

---

> Back to [Wiki Home](Home)

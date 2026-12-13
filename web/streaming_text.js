/**
 * Streaming Text display panel for the zyd232 LLM Generator node.
 *
 * The LLM Generator node streams its output over WebSocket (event
 * "zyd232/stream_text"). This module creates a floating DOM panel to the right
 * of the node that displays the streamed text in real time.
 *
 * The panel is a DOM overlay created via the shared `createFloatingWindow`
 * helper (web/floating_window.js). That helper provides all the generic
 * floating-window capabilities: node-relative positioning (the panel keeps a
 * fixed offset from the node's top-left corner and follows it when moved or the
 * canvas is zoomed/panned), dragging by the title bar, resizing from 8 handles,
 * collapsing to just the title bar, and persisting geometry in the workflow.
 *
 * This module only owns the Streaming-Text-specific content: reasoning/output
 * rendering, status bar, auto-scroll, clear/copy, and WebSocket event handling.
 */

import { app } from "../../../scripts/app.js";
import { api } from "../../../scripts/api.js";
import { createFloatingWindow, makeTitleButton } from "./floating_window.js";
import { loadTranslations, $tSync } from "./i18n.js";
import { initTabScope, getCurrentTabKey, getPromptOwner, scopeKey } from "./tab_scope.js";

// ============ Panel Geometry ============
const PANEL_GAP = 12; // gap between the node's right edge and the panel
const DEFAULT_WIDTH = 360;
const DEFAULT_HEIGHT = 300;

// ============ Panel State (per node) ============
function getState(node) {
    if (!node.__zyd232Stream) {
        node.__zyd232Stream = {
            content: "",          // accumulated final text
            reasoning: "",        // accumulated reasoning text
            showReasoning: true,  // whether to render the reasoning block
            autoScroll: true,     // whether to keep scrolled to the bottom
            streaming: false,     // whether a generation is in progress
            lastDone: false,      // whether the last generation finished
            error: "",            // error description when the last generation failed
            locked: false,        // whether the displayed result is locked
            win: null,            // the floating-window controller
            textEl: null,         // the text content element
            statusEl: null,       // the status element
            lockBtn: null,        // the lock/unlock title-bar button
            clearBtn: null,       // the clear title-bar button
            // --- Render bookkeeping (incremental, frame-coalesced painting) ---
            contentTextNode: null,     // live Text node for the output block
            reasoningTextNode: null,   // live Text node for the reasoning block
            renderedSig: "",           // panel structure currently in the DOM
            renderedContentLen: 0,     // chars of content already in the DOM
            renderedReasoningLen: 0,   // chars of reasoning already in the DOM
            renderScheduled: false,    // a rAF-coalesced render is already queued
        };
    }
    return node.__zyd232Stream;
}

// ============ Locked-result persistence ============
//
// The locked result lives in the WORKFLOW JSON — never in an external file, the
// browser localStorage or the server's userdata directory. Two places are
// involved, with clearly separated roles:
//
//   1. AUTHORITY — `node.properties.zyd232Lock = { v, locked, text, reasoning }`.
//      `properties` is a first-class field of every node in the workflow JSON (a
//      sibling of `widgets_values`), so it survives save/load, workflow tabs,
//      copy/paste, PNG metadata and subgraph definitions. It is NAME-KEYED, and
//      that is the whole point: `widgets_values` is a positional array — ComfyUI
//      documents it as "the workflow JSON stores widget values by their relative
//      position index, not by ID" (comfy_api/latest/_io.py) — so any change of
//      the widget set (schema edit, `control_after_generate`, JS-added buttons,
//      autogrow inputs) shifts every index and silently corrupts positional
//      reads. The panel therefore always reads the lock from here.
//
//   2. TRANSPORT — the three hidden inputs declared in the backend schema
//      (use_locked / locked_text / locked_reasoning). ComfyUI builds the API
//      prompt from the widget objects BY NAME, so mirroring the authority copy
//      into those widgets (syncLockWidgets) is all `execute()` needs. Nothing in
//      this path depends on array indices or widget order.
//
// Workflows saved by older versions (lock only inside `widgets_values`) are
// migrated once into the authority copy by resyncLockFromProperties().
const LOCK_PROP = "zyd232Lock";
const LOCK_PROP_VERSION = 1;

function getLockWidgets(node) {
    const find = (name) => node.widgets ? node.widgets.find(w => w.name === name) : null;
    return {
        useLocked: find("use_locked"),
        lockedText: find("locked_text"),
        lockedReasoning: find("locked_reasoning"),
    };
}

// Read the authority copy out of the node properties. `present` separates "no
// lock record at all" (fresh node / legacy workflow) from "record says unlocked".
function readLock(node) {
    const raw = node && node.properties ? node.properties[LOCK_PROP] : null;
    if (!raw || typeof raw !== "object") {
        return { present: false, locked: false, text: "", reasoning: "" };
    }
    return {
        present: true,
        locked: !!raw.locked,
        text: typeof raw.text === "string" ? raw.text : "",
        reasoning: typeof raw.reasoning === "string" ? raw.reasoning : "",
    };
}

// Whether the node's result is locked. The authority copy wins; the widget is
// only consulted for legacy workflows that have no properties record yet.
function isNodeLocked(node) {
    const lock = readLock(node);
    if (lock.present) return lock.locked;
    const w = getLockWidgets(node);
    return !!(w.useLocked && w.useLocked.value);
}

// Mirror a lock value into the three transport widgets (looked up BY NAME).
function syncLockWidgets(node, locked, text, reasoning) {
    const w = getLockWidgets(node);
    if (w.useLocked) w.useLocked.value = !!locked;
    if (w.lockedText) w.lockedText.value = text ?? "";
    if (w.lockedReasoning) w.lockedReasoning.value = reasoning ?? "";
}

// Write the authority copy (node.properties) and mirror it into the transport
// widgets. Marking the node dirty makes ComfyUI persist both into the workflow
// JSON on save.
function writeLock(node, locked, text, reasoning) {
    if (!node.properties) node.properties = {};
    node.properties[LOCK_PROP] = {
        v: LOCK_PROP_VERSION,
        locked: !!locked,
        text: text ?? "",
        reasoning: reasoning ?? "",
    };
    syncLockWidgets(node, locked, text, reasoning);
    if (node.setDirtyCanvas) node.setDirtyCanvas(true, true);
}

// Reflect the current lock state onto the panel's title-bar buttons.
function updateLockUi(node) {
    const st = getState(node);
    if (st.lockBtn) {
        st.lockBtn.textContent = st.locked ? "🔒" : "🔓";
        st.lockBtn.title = st.locked ? $tSync("tooltip.unlock") : $tSync("tooltip.lock");
    }
    if (st.updateClearButton) st.updateClearButton();
}

// Whether the node's "auto_lock" toggle is enabled. When enabled, the panel
// automatically locks the result as soon as a generation completes.
function isAutoLockEnabled(node) {
    const w = node.widgets ? node.widgets.find(w => w.name === "auto_lock") : null;
    return !!(w && w.value);
}

// Lock the current result: persist content/reasoning into the workflow (authority
// copy + transport widgets) and update the panel UI. Shared by the manual 🔒
// button and the auto_lock feature.
function lockResult(node) {
    const st = getState(node);
    st.locked = true;
    writeLock(node, true, st.content, st.reasoning);
    updateLockUi(node);
    renderText(node);
}

// Unlock the current result: clear the stored lock copy so the node re-runs the
// LLM. The text already on screen is intentionally kept (it stays in st.content)
// until the next generation replaces it.
function unlockResult(node) {
    const st = getState(node);
    st.locked = false;
    writeLock(node, false, "", "");
    updateLockUi(node);
    renderText(node);
}

// ============ DOM Panel Creation ============

function createPanel(node) {
    const st = getState(node);

    // Build the body content (status + text) first, then hand it to the shared
    // floating-window helper which wraps it with a draggable/resizable frame.
    const statusEl = document.createElement("div");
    Object.assign(statusEl.style, {
        padding: "4px 8px",
        fontSize: "10px",
        color: "#888",
        borderBottom: "1px solid #2a2a2a",
        flexShrink: "0",
    });
    statusEl.textContent = $tSync("status.idle");

    const textEl = document.createElement("div");
    Object.assign(textEl.style, {
        flex: "1",
        minHeight: "0", // allow the flex child to shrink so the scrollbar appears
        height: "100%", // give the scroll container an explicit height so overflowY:auto triggers reliably
        boxSizing: "border-box",
        overflowY: "auto",
        overflowX: "hidden",
        padding: "6px 8px",
        fontSize: "11px",
        // Use ComfyUI's default font variable so the text follows the
        // frontend's configured font (and theme) instead of a hardcoded one.
        fontFamily: "var(--font-family)",
        whiteSpace: "pre-wrap",
        // `word-break: break-word` makes the engine consider a break between
        // every pair of characters, which is expensive to lay out for long
        // streaming text. `overflow-wrap: break-word` only breaks words that
        // would overflow and gives the same visual result here.
        wordBreak: "normal",
        overflowWrap: "break-word",
        // Contain layout/style so that appending streamed text does not
        // invalidate the layout of the rest of the document. Nodes 2.0 renders
        // every node as real DOM, so a document-wide re-layout is very costly.
        // (Paint containment is deliberately not used: it can clip the native
        // scrollbar of this scroll container.)
        contain: "layout style",
        lineHeight: "1.4",
        color: "#e0e0e0",
        // Cross-browser scrollbar styling. The floating window is scaled with
        // transform: scale() (see floating_window.js), which can hide the native
        // scrollbar. Explicit scrollbar styles force a visible, fixed-width
        // scrollbar that survives the scale transform.
        scrollbarWidth: "thin",          // Firefox
        scrollbarColor: "#555 #2a2a2a",  // Firefox
    });

    // WebKit/Blink (Chrome, Edge, Safari) scrollbar styling. These pseudo-element
    // rules cannot be set via inline style, so inject a small <style> block once.
    if (!window.__zyd232ScrollbarStyleInjected) {
        window.__zyd232ScrollbarStyleInjected = true;
        const style = document.createElement("style");
        style.textContent = `
            .zyd232-float-window ::-webkit-scrollbar {
                width: 10px;
                height: 10px;
            }
            .zyd232-float-window ::-webkit-scrollbar-track {
                background: #2a2a2a;
            }
            .zyd232-float-window ::-webkit-scrollbar-thumb {
                background: #555;
                border-radius: 5px;
                border: 2px solid #2a2a2a;
            }
            .zyd232-float-window ::-webkit-scrollbar-thumb:hover {
                background: #666;
            }
            .zyd232-float-window ::-webkit-scrollbar-corner {
                background: #2a2a2a;
            }
        `;
        document.head.appendChild(style);
    }

    const body = document.createElement("div");
    Object.assign(body.style, {
        display: "flex",
        flexDirection: "column",
        flex: "1",
        minHeight: "0",
        overflow: "hidden",
    });
    body.append(statusEl, textEl);

    // Default offset: to the right of the node's top-left corner.
    const defaultOffset = {
        x: (node.size ? node.size[0] : 0) + PANEL_GAP,
        y: 0,
    };

    // Create the floating window. The shared helper wires up dragging, resizing,
    // collapsing, node-following, and workflow persistence.
    const win = createFloatingWindow(node, {
        title: $tSync("panel.title"),
        content: body,
        defaultSize: { w: DEFAULT_WIDTH, h: DEFAULT_HEIGHT },
        defaultOffset,
        storageKey: "zyd232StreamFloat",
        // Only show this window while the currently displayed graph is the same
        // graph that contains the node. This keeps the Streaming Text panel
        // attached to the interface where its parent LLM node lives: entering a
        // subgraph hides windows whose parent is on the main graph, and viewing
        // the main graph (or another subgraph) hides windows whose parent is
        // inside a subgraph.
        followGraph: true,
        // Painting no longer depends on these notifications (renderText() always
        // paints — see its comment). They are kept so the panel content is
        // refreshed right after a collapse/visibility change settles.
        onCollapse: () => { renderText(node); },
        // Called when the panel is shown/hidden because the displayed graph
        // changed (node lives in another workflow tab / inside a subgraph).
        onVisibility: () => { renderText(node); },
    });

    // Add the Streaming-Text-specific title-bar buttons.
    const btnRow = win.btnRow;
    if (btnRow) {
        // Reasoning toggle button
        const reasoningBtn = makeTitleButton(st.showReasoning ? "🧠" : "🚫", $tSync("tooltip.toggleReasoning"), () => {
            st.showReasoning = !st.showReasoning;
            reasoningBtn.textContent = st.showReasoning ? "🧠" : "🚫";
            renderText(node);
        });

        // Lock / unlock button. The icon reflects the CURRENT lock state: 🔒
        // when locked, 🔓 when unlocked. Locking persists the current
        // content/reasoning into the hidden locked_* widgets so it is saved with
        // the workflow and the backend skips the LLM call on re-run. Unlocking
        // clears that state so the node re-runs the LLM.
        const lockBtn = makeTitleButton("🔓", $tSync("tooltip.lock"), () => {
            if (st.locked) {
                unlockResult(node);
            } else {
                lockResult(node);
            }
        });

        // Clear button. Disabled while the result is locked so the user cannot
        // accidentally wipe a locked result; they must unlock first.
        const clearBtn = makeTitleButton("✕", $tSync("tooltip.clear"), () => {
            st.content = "";
            st.reasoning = "";
            st.lastDone = false;
            st.streaming = false;
            st.error = "";
            renderText(node);
        });

        // Copy button
        const copyBtn = makeTitleButton("⧉", $tSync("tooltip.copy"), () => {
            const text = (st.showReasoning && st.reasoning ? st.reasoning + "\n\n" : "") + st.content;
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(text).catch(() => {});
            }
        });

        // Collapse button
        const collapseBtn = makeTitleButton("▼", $tSync("tooltip.collapse"), () => {
            win.toggleCollapsed();
            collapseBtn.textContent = win.isCollapsed() ? "▶" : "▼";
        });

        // Enable/disable the Clear button based on the locked state.
        const updateClearButton = () => {
            clearBtn.disabled = st.locked;
            clearBtn.style.opacity = st.locked ? "0.4" : "1";
            clearBtn.style.cursor = st.locked ? "not-allowed" : "pointer";
            clearBtn.title = st.locked ? $tSync("tooltip.clearLocked") : $tSync("tooltip.clear");
        };

        // Order: lock, reasoning, clear, copy, collapse — the lock button is the
        // first (leftmost) button in the title bar.
        btnRow.append(lockBtn, reasoningBtn, clearBtn, copyBtn, collapseBtn);

        // Store references for later use (onConfigure restore, etc.).
        st.lockBtn = lockBtn;
        st.clearBtn = clearBtn;
        st.updateClearButton = updateClearButton;
    }

    // Store references
    st.win = win;
    st.textEl = textEl;
    st.statusEl = statusEl;

    // --- Auto-scroll bookkeeping ---
    // Previously every chunk did `scrollTop = scrollHeight`, i.e. a DOM read
    // right after a DOM write, which forces a synchronous layout of the whole
    // document (very expensive with Nodes 2.0's DOM-rendered nodes). The pin is
    // now maintained from real user intent instead: scrolling up unpins,
    // scrolling back to the bottom re-pins. The geometry read therefore only
    // happens on genuine user scrolls, never per chunk.
    textEl.addEventListener("wheel", (e) => {
        if (e.deltaY < 0) st.autoScroll = false;
    }, { passive: true });
    textEl.addEventListener("scroll", () => {
        if (st.autoScroll || !st.textEl) return;
        const el = st.textEl;
        if (el.scrollTop + el.clientHeight >= el.scrollHeight - 4) st.autoScroll = true;
    }, { passive: true });

    // Initialize the locked state from the workflow (node.properties authority
    // copy, with a legacy-widget fallback). Covers the case where the panel is
    // created after a workflow with a locked result has already been loaded.
    resyncLockFromProperties(node);

    return win;
}

// ============ Locked-state sync ============

// Reflect the persisted lock onto the panel UI (button icon, Clear-button
// availability, and the displayed content). Called on panel creation and on
// workflow load.
function syncLockedState(node) {
    const st = getState(node);
    const lock = readLock(node);
    st.locked = lock.present ? lock.locked : isNodeLocked(node);
    updateLockUi(node);

    if (!st.locked) return;

    // Locked: display exactly what execute() will return — read from the
    // authority copy, falling back to the transport widgets for legacy workflows.
    const w = getLockWidgets(node);
    st.content = lock.present ? lock.text : ((w.lockedText && w.lockedText.value) || "");
    st.reasoning = lock.present ? lock.reasoning : ((w.lockedReasoning && w.lockedReasoning.value) || "");
    st.lastDone = true;
    st.streaming = false;
    st.error = "";
    renderText(node);
}

// Re-apply the locked state from the workflow (node.properties authority copy),
// migrating legacy workflows on the way. Idempotent: safe to call any number of
// times, including after ComfyUI has (re)restored the widget values.
//
// NOTE: no positional parsing of `widgets_values` happens anywhere any more.
// That array is index-based by design, so it is guaranteed to break once the
// widget set changes; the authority copy is name-keyed and therefore stable.
export function resyncLockFromProperties(node) {
    const lock = readLock(node);
    if (lock.present) {
        // The transport widgets may hold nothing (or values restored
        // positionally into the wrong widget): force them back in line with the
        // authority copy so the API prompt carries what the panel displays.
        syncLockWidgets(node, lock.locked, lock.text, lock.reasoning);
        applyLockedState(node, lock.locked, lock.text, lock.reasoning);
        return;
    }

    // Legacy workflow: the locked result only exists inside the three widgets
    // (restored by name by now). Migrate it into the authority copy so no later
    // load ever depends on widget layout again.
    const w = getLockWidgets(node);
    const locked = !!(w.useLocked && w.useLocked.value);
    const text = (w.lockedText && w.lockedText.value) || "";
    const reasoning = (w.lockedReasoning && w.lockedReasoning.value) || "";
    if (!locked && !text && !reasoning) {
        syncLockedState(node);
        return;
    }
    console.info("[zyd232] Migrating legacy locked result into node.properties." + LOCK_PROP);
    writeLock(node, locked, text, reasoning);
    applyLockedState(node, locked, text, reasoning);
}

// Mirror the authority copy into the transport widgets. Called right before the
// node is serialized so the saved `widgets_values` (and any exported API
// workflow) always agrees with the workflow's own lock record — even when
// ComfyUI restored the widgets positionally into the wrong slots earlier.
export function flushLockToWidgets(node) {
    const lock = readLock(node);
    if (!lock.present) return;
    syncLockWidgets(node, lock.locked, lock.text, lock.reasoning);
}

// Apply a known lock value to the panel UI.
function applyLockedState(node, locked, text, reasoning) {
    const st = getState(node);
    st.locked = !!locked;
    // Only touch the displayed text when there is something to show: an
    // "unlocked and empty" record must not wipe what is currently on screen.
    if (locked || text || reasoning) {
        st.content = text || "";
        st.reasoning = reasoning || "";
        st.lastDone = true;
        st.streaming = false;
        st.error = "";
    }
    updateLockUi(node);
    renderText(node);
}

// ============ Rendering ============
//
// Rendering is split in two so a streamed chunk costs O(chunk) instead of
// O(total text):
//
//   * rebuildPanel()  — builds the DOM structure (headers + text blocks) and is
//                       only called when that structure changes (start / done /
//                       error / toggle reasoning / clear / lock).
//   * renderText()    — paints the current state. When the structure is
//                       unchanged it appends only the newly arrived characters
//                       to the existing Text nodes.
//
// Renders are additionally coalesced to one per animation frame by
// scheduleRender(), because chunks arrive much faster than the screen repaints.

// Signature of the DOM structure the panel currently needs.
function currentSignature(st) {
    if (st.error) return "error";
    const hasReasoning = !!(st.showReasoning && st.reasoning);
    const hasContent = !!st.content;
    if (!hasReasoning && !hasContent) return "placeholder";
    return (hasReasoning ? "r" : "") + (hasContent ? "c" : "");
}

// Rebuild the panel content from scratch and remember the Text nodes so later
// chunks can be appended incrementally.
function rebuildPanel(node) {
    const st = getState(node);
    const el = st.textEl;

    // Build the display using DOM nodes and textContent only. This guarantees
    // that any angle brackets or other markup in the streamed text (e.g.
    // "<subject 1>") are rendered literally and never interpreted as HTML,
    // which also prevents injection attacks.
    el.replaceChildren();
    st.contentTextNode = null;
    st.reasoningTextNode = null;
    st.renderedContentLen = 0;
    st.renderedReasoningLen = 0;

    const sig = currentSignature(st);
    st.renderedSig = sig;

    // Error: show the error description prominently in red instead of a result.
    if (sig === "error") {
        const errHeader = document.createElement("div");
        errHeader.style.color = "#e53935";
        errHeader.style.fontWeight = "bold";
        errHeader.textContent = $tSync("header.error");
        el.appendChild(errHeader);

        const errBody = document.createElement("div");
        errBody.style.color = "#e53935";
        errBody.style.whiteSpace = "pre-wrap";
        errBody.textContent = st.error;
        el.appendChild(errBody);
        return;
    }

    if (sig === "placeholder") {
        const placeholder = document.createElement("div");
        placeholder.style.color = "#666";
        placeholder.textContent = $tSync("status.waiting");
        el.appendChild(placeholder);
        return;
    }

    if (sig.indexOf("r") >= 0) {
        const header = document.createElement("div");
        header.style.color = "#7aa2f7";
        header.style.fontWeight = "bold";
        header.textContent = $tSync("header.reasoning");
        el.appendChild(header);

        const reasoning = document.createElement("div");
        reasoning.style.color = "#9a9a9a";
        st.reasoningTextNode = document.createTextNode(st.reasoning);
        reasoning.appendChild(st.reasoningTextNode);
        el.appendChild(reasoning);
        st.renderedReasoningLen = st.reasoning.length;

        el.appendChild(document.createElement("br"));
    }

    if (sig.indexOf("c") >= 0) {
        const header = document.createElement("div");
        header.style.color = "#7aa2f7";
        header.style.fontWeight = "bold";
        header.textContent = $tSync("header.output");
        el.appendChild(header);

        const content = document.createElement("div");
        st.contentTextNode = document.createTextNode(st.content);
        content.appendChild(st.contentTextNode);
        el.appendChild(content);
        st.renderedContentLen = st.content.length;
    }
}

// Bring one Text node up to date with `fullText` and return the new tracked
// length. Streaming only ever appends, so the common case is a single
// appendData() call: the engine then re-lays-out only that text block instead
// of the whole panel.
function syncTextNode(textNode, fullText, renderedLen) {
    if (!textNode) return 0;
    if (fullText.length > renderedLen) {
        // Fast path: one appendData() for the newly arrived characters.
        textNode.appendData(fullText.slice(renderedLen));
    } else if (fullText.length < renderedLen || textNode.data !== fullText) {
        // Content was truncated, reset, or replaced without a structure change
        // (e.g. a restored locked result of the same length).
        textNode.nodeValue = fullText;
    }
    return fullText.length;
}

function renderText(node) {
    const st = getState(node);
    if (!st.textEl) return;
    // The node was removed while a coalesced render was still queued: the panel
    // is detached, so there is nothing to paint.
    if (st.textEl.isConnected === false) return;

    // NOTE: painting is deliberately NOT skipped while the panel is collapsed or
    // hidden. Writing into a `display:none` / collapsed subtree is cheap (the
    // panel has `contain: layout style`, and a hidden subtree is not laid out at
    // all), whereas deferring it needed a "repaint is owed" flag that had to be
    // flushed later by a visibility notification. When that notification was
    // missed — e.g. floating_window.js assigned `panel.style.display` directly —
    // the panel stayed permanently empty until the user happened to click a
    // title-bar button. Drawing unconditionally makes the visible content
    // independent of all visibility bookkeeping.

    if (currentSignature(st) !== st.renderedSig) {
        rebuildPanel(node);
    } else {
        st.renderedContentLen = syncTextNode(st.contentTextNode, st.content, st.renderedContentLen);
        st.renderedReasoningLen = syncTextNode(st.reasoningTextNode, st.reasoning, st.renderedReasoningLen);
    }

    // Auto-scroll to the bottom. Assigning a huge scrollTop lets the browser
    // clamp to the maximum scroll offset, so we never have to *read*
    // scrollHeight (a read after a DOM write forces a synchronous layout of the
    // whole document — very expensive once Nodes 2.0 renders nodes as real DOM).
    if (st.autoScroll) {
        st.textEl.scrollTop = Number.MAX_SAFE_INTEGER;
    }

    // Update status
    if (st.statusEl) {
        if (st.error) {
            st.statusEl.textContent = $tSync("status.error");
            st.statusEl.style.color = "#e53935";
        } else {
            st.statusEl.textContent = st.streaming
                ? $tSync("status.streaming")
                : (st.lastDone ? $tSync("status.done") : $tSync("status.idle"));
            st.statusEl.style.color = st.streaming ? "#4caf50" : "#888";
        }
    }
}

// Coalesce rendering to at most one paint per animation frame. WebSocket chunks
// arrive far faster than the browser can repaint, so without this every chunk
// queued another full render and the panel fell further and further behind the
// backend (it kept "streaming" long after the generation had finished).
function scheduleRender(node) {
    const st = getState(node);
    if (st.renderScheduled) return;
    st.renderScheduled = true;
    const raf = (typeof requestAnimationFrame === "function")
        ? requestAnimationFrame
        : (cb) => setTimeout(cb, 16);
    raf(() => {
        st.renderScheduled = false;
        renderText(node);
    });
}

// ============ WebSocket Event Handling ============

// Map of scopeKey(tabKey, nodeId) -> node, so events can be routed to the correct
// instance. The composite (workflow-tab, node-id) key keeps same-id nodes in
// different workflow tabs from overwriting each other.
const nodeById = new Map();

// Buffer of stream events that arrived while their target node was not present
// in the frontend (e.g. the node lives in a non-active workflow tab whose graph
// is unloaded by ComfyUI until the tab is activated). When the node is later
// registered (onAdded/onConfigure/recreation), the buffered events are replayed
// so the content that was streamed while the node was absent is not lost.
// Keyed by scopeKey(tabKey, nodeId) so buffers of same-id nodes in different
// workflow tabs never mix.
//
// The buffer is always *consumed*, never abandoned: it is replayed when the node
// is registered again (or dynamically adopted by handleStreamEvent), and if the
// node is destroyed before that happens it is folded into the pendingState
// snapshot instead (see onRemoved / foldEventsIntoSnapshot). Buffer entries are
// therefore never lost and never linger around to be replayed onto a different
// instance that later reuses the same key.
const pendingEvents = new Map();

// Snapshot of a node's streaming state (content/reasoning/streaming flags)
// captured when the node is removed. ComfyUI destroys nodes that live in a
// non-active workflow tab, which would otherwise wipe the accumulated streaming
// text. When the node is recreated (tab switched back), this snapshot is
// restored onto the new node so previously streamed content is not lost.
// Keyed by scopeKey(tabKey, nodeId) — snapshots are isolated per workflow tab,
// so a same-id node in another tab can never restore someone else's content.
//
// A snapshot additionally carries `pendingAutoLock` (bool): it is set when a
// folded `done` event completed successfully while the node was absent, so
// restorePendingState() can still apply the auto_lock side effect on the new
// instance even though the "done" event itself was never replayed.
const pendingState = new Map();

// Hard cap on the number of buffered events per (tab, node). Adjacent chunks are
// merged on arrival (see bufferEvent), so a buffer normally holds just
// [start, chunk, done]; this cap only guards against pathological streams.
const PENDING_EVENTS_MAX = 64;

// Determine which workflow tab an incoming stream event belongs to.
// Preferred: the tab that queued the prompt (prompt_id -> tab, recorded at queue
// time by web/tab_scope.js). Fallback for older backends whose events carry no
// prompt_id: the currently active tab — i.e. the legacy node-id-only behaviour.
function resolveEventTab(data) {
    const owner = getPromptOwner(data && data.prompt_id);
    if (owner) return owner;
    return getCurrentTabKey();
}

// The workflow tab a node instance belongs to, recorded when it was registered.
// Snapshots/buffers are keyed by this so that a removed node's state is attributed
// to the tab it lived in — NOT whatever tab happens to be active at removal time
// (during a tab switch, onRemoved of the old tab's nodes fires only after the
// active-tab key has already been updated to the new tab).
function getNodeTab(node) {
    return node.__zyd232Tab || getCurrentTabKey();
}

// Find a node by id across the graphs that are currently loaded in the
// frontend. This is a fallback for when a stream event arrives for a node that
// has not yet been registered in `nodeById` (e.g. an LLM node living in a
// non-active workflow tab whose onAdded/onConfigure have not fired yet).
//
// We search the active graph first (app.graph / app.canvas.graph), then fall
// back to any graph reachable through the node registry we maintain. Because
// ComfyUI's multi-tab graph storage is version-dependent, we defensively scan
// the active graph and any graph objects we can discover.
function findNodeById(id) {
    const key = String(id);
    const seen = new Set();
    // Recursively scan a graph and any subgraphs reachable from it. Subgraph
    // nodes expose their inner graph via `node.subgraph` (or `node.graph` for
    // the top-level graph), so we walk those to find a node that may live
    // inside a subgraph.
    const scan = (graph) => {
        if (!graph || !Array.isArray(graph._nodes) || seen.has(graph)) return null;
        seen.add(graph);
        for (const n of graph._nodes) {
            if (!n) continue;
            if (String(n.id) === key) return n;
            // Recurse into subgraphs.
            const inner = n.subgraph || (n.graph && n.graph !== graph ? n.graph : null);
            if (inner) {
                const found = scan(inner);
                if (found) return found;
            }
        }
        return null;
    };
    // Active graph (both accessors point to the same object in practice).
    const active = app.graph || (app.canvas && app.canvas.graph);
    let node = scan(active);
    if (node) return node;
    // Also scan the canvas graph explicitly in case it differs.
    if (app.canvas && app.canvas.graph && app.canvas.graph !== active) {
        node = scan(app.canvas.graph);
        if (node) return node;
    }
    return null;
}

// Stale-tab-key repair (see handleStreamEvent). When the frontend switches
// workflow tabs through the retained-graph path, loadGraphData is never called
// and the active-tab key recorded at queue time goes stale: the prompt's events
// then resolve to "<staleTab>::<nodeId>" while the target node is registered
// under its OWN tab key (recorded when its tab was opened). The exact lookup
// misses and the adoption guard correctly refuses another tab's node — so the
// stream would buffer forever.
//
// This resolves the target from the registered nodes themselves, keeping the
// per-tab isolation guarantee:
//   * exactly one registration carries this node id   -> it is the target;
//   * several (same id in different workflow tabs)    -> deliver ONLY to the
//     node sitting in the currently displayed graph, so a same-id node in
//     another tab can never receive another tab's stream;
//   * still ambiguous                                 -> null (buffer, as before).
function findCandidateNode(nodeId) {
    const id = String(nodeId);
    const candidates = [];
    for (const n of nodeById.values()) {
        if (n && !n.__zyd232Removed && String(n.id) === id) candidates.push(n);
    }
    if (candidates.length === 0) return null;
    if (candidates.length === 1) return candidates[0];
    // Same id in multiple tabs: only the node in the displayed graph is valid.
    const active = app.canvas && app.canvas.graph;
    const inActive = candidates.filter((n) => n.graph === active);
    if (inActive.length === 1) return inActive[0];
    return null;
}

// Fold buffered stream events into a pendingState snapshot (pure data reduction:
// no DOM touches, no rendering).
//
// This mirrors applyStreamEventToNode() branch by branch — start resets, chunk
// appends, done finalizes — so that a generation which finished while its node
// was absent from the frontend ends up with exactly the same state as if the
// events had been applied live. `locked` is not handled here: a locked panel
// ignores stream events entirely, and onRemoved() discards the buffer in that
// case instead of folding it.
function foldEventsIntoSnapshot(snap, events) {
    for (const ev of events) {
        if (!ev) continue;
        if (ev.start) {
            snap.content = "";
            snap.reasoning = "";
            snap.streaming = true;
            snap.lastDone = false;
            snap.error = "";
        } else if (ev.done) {
            snap.streaming = false;
            snap.lastDone = !ev.stopped && !ev.error;
            snap.error = ev.error || "";
            // The generation completed successfully while the node was absent:
            // remember that auto_lock still has to be applied after the node is
            // recreated (see restorePendingState).
            if (snap.lastDone) snap.pendingAutoLock = true;
        } else {
            snap.content += ev.content || "";
            snap.reasoning += ev.reasoning_content || "";
        }
    }
    return snap;
}

// Restore a node's streaming state snapshot (captured when the node was removed
// because its workflow tab was deactivated) onto a freshly recreated node. This
// preserves content that was already accumulated before the node was destroyed.
// Only the snapshot recorded for this node's own workflow tab is restored, so a
// same-id node in another tab never picks up foreign content.
function restorePendingState(node) {
    const key = scopeKey(getNodeTab(node), node.id);
    const snap = pendingState.get(key);
    if (!snap) return;
    pendingState.delete(key);
    const st = getState(node);
    st.content = snap.content || "";
    st.reasoning = snap.reasoning || "";
    st.streaming = !!snap.streaming;
    st.lastDone = !!snap.lastDone;
    st.locked = !!snap.locked;
    st.error = snap.error || "";
    // The workflow's authority copy always wins over the in-memory snapshot: a
    // locked result belongs to the saved workflow, not to this page session.
    const lock = readLock(node);
    if (lock.present && lock.locked) {
        st.locked = true;
        st.content = lock.text;
        st.reasoning = lock.reasoning;
    } else if (lock.present) {
        st.locked = false;
    }
    renderText(node);

    // The generation may have completed *while* this node was absent, in which
    // case its `done` event was folded into the snapshot instead of replayed —
    // so the auto_lock side effect has not happened yet. Apply it now, otherwise
    // the result would not be persisted into the locked_* widgets and the next
    // run would call the LLM again.
    //
    // Deferred to the next macrotask so it runs after configure() has finished
    // restoring the widget values from the workflow (writing them any earlier
    // would be overwritten). The isNodeLocked() re-check makes this idempotent.
    if (snap.pendingAutoLock && st.lastDone && !st.locked && isAutoLockEnabled(node)) {
        setTimeout(() => {
            if (!isNodeLocked(node) && isAutoLockEnabled(node)) lockResult(node);
        }, 0);
    }
}

// Whether an event is an incremental chunk (as opposed to a state transition).
function isChunkEvent(data) {
    return !!data && !data.start && !data.done && !data.error;
}

// Buffer an event for a node that is not currently present in the frontend.
//
// Adjacent chunks are merged into a single buffered entry so that:
//   * a long generation that runs while the workflow tab is inactive cannot grow
//     the buffer unboundedly (a buffer normally holds just [start, chunk, done]),
//   * replaying it later costs one event instead of hundreds.
//
// `start` / `done` / `error` are never merged, so the state-machine ordering of a
// generation is preserved exactly.
//
// A NEW object is created for a merged entry: the incoming event object is owned
// by the WebSocket layer (event.detail) and other listeners may still hold it, so
// it must never be mutated in place.
function bufferEvent(key, data) {
    let buf = pendingEvents.get(key);
    if (!buf) {
        buf = [];
        pendingEvents.set(key, buf);
    }
    const last = buf[buf.length - 1];
    if (last && isChunkEvent(last) && isChunkEvent(data)) {
        buf[buf.length - 1] = {
            ...last,
            content: (last.content || "") + (data.content || ""),
            reasoning_content: (last.reasoning_content || "") + (data.reasoning_content || ""),
        };
        return;
    }
    buf.push(data);
    // Defensive cap (never reached in practice with the merging above): drop the
    // oldest chunks so a pathological producer cannot grow the buffer unboundedly.
    while (buf.length > PENDING_EVENTS_MAX) {
        const idx = buf.findIndex((ev, i) => i > 0 && i < buf.length - 1 && isChunkEvent(ev));
        if (idx < 0) break;
        buf.splice(idx, 1);
    }
}

// Replay buffered stream events onto the node they were buffered for. This
// restores content that was streamed while the node was absent from the
// frontend (e.g. its workflow tab was not active). Events are replayed in
// arrival order so the start/chunk/done sequence reconstructs the full result.
//
// IMPORTANT: the target node is passed in directly and the events are applied
// without re-resolving their workflow tab. Re-resolving would go through
// prompt_id -> tab ownership (web/tab_scope.js), whose entries are deleted as
// soon as the prompt finishes (execution_success / execution_error /
// execution_interrupted). A replay after that point would silently degrade to
// "the currently active tab" and only reach the right node by coincidence of
// timing. Binding the node here removes that dependency entirely: whatever the
// tab-ownership map says, the events land on the node they were buffered for.
//
// Two call sites, both of which consume (delete) the buffer:
//   * registerNode()          — normal path: the node is registered by
//                               onAdded / onConfigure / the fallback timer.
//   * handleStreamEvent()     — dynamic adoption: a node found in the loaded
//                               graph receives a buffer that was produced
//                               earlier under a mismatched tab key.
function replayPendingEvents(node) {
    const key = scopeKey(getNodeTab(node), node.id);
    const events = pendingEvents.get(key);
    if (!events || events.length === 0) return;
    pendingEvents.delete(key);
    for (const ev of events) {
        applyStreamEventToNode(node, ev);
    }
}

// Route one incoming stream event: resolve its workflow tab, find the node it
// belongs to, and either apply it or buffer it for later replay.
function handleStreamEvent(data) {
    const tabKey = resolveEventTab(data);
    const key = scopeKey(tabKey, data.node_id);
    let node = nodeById.get(key);
    if (!node) {
        // Stale-tab-key repair (see findCandidateNode): the tab key recorded at
        // queue time can go stale when the frontend switches tabs through the
        // retained-graph path, so the exact lookup above misses even though the
        // target is still registered under its own tab key. Resolve from the
        // registered nodes — only when unique, or only inside the displayed
        // graph — so same-id nodes in other tabs never receive another tab's
        // stream.
        node = findCandidateNode(data.node_id);
    }
    if (!node && tabKey === getCurrentTabKey()) {
        // Still not found: the node may simply not be registered yet. Try to
        // find it in the loaded graph and register it on the fly so the streamed
        // content is not dropped. (A same-id node of a different tab lives in an
        // unloaded graph and cannot be mistaken for the target; the guard below
        // enforces the tab attribution anyway.)
        node = findNodeById(data.node_id);
        if (node) {
            // Only adopt a found node when it is not already attributed to a
            // different workflow tab (defensive: a stale instance from a
            // previous graph load must never receive another tab's stream).
            if (node.__zyd232Tab && node.__zyd232Tab !== tabKey) {
                node = null;
            } else {
                if (!node.__zyd232Tab) node.__zyd232Tab = tabKey;
                nodeById.set(key, node);
                // A buffer may already exist for this (tab, id) — e.g. the
                // events arrived while the node was registered under a
                // different/older tab key. registerNode() only replays on
                // registration, so without consuming it here the buffer would
                // linger forever and could later be replayed onto a different
                // instance reusing the same key. Only do it once the widgets are
                // restored, because a replayed `done` event consults the
                // auto_lock widget.
                if (node.__zyd232Configured) replayPendingEvents(node);
            }
        }
    }
    if (!node) {
        // The node is not present in the frontend at all (its workflow tab is not
        // active and ComfyUI has unloaded that graph). Buffer the event (merging
        // adjacent chunks) so it can be replayed once the node is registered
        // again. Keyed by (tab, id) so buffers of same-id nodes in different tabs
        // never mix.
        bufferEvent(key, data);
        return;
    }
    applyStreamEventToNode(node, data);
}

// Apply one stream event to an already-located node. This is the ONLY place that
// mutates a node's streaming state, shared by the live path (handleStreamEvent)
// and the buffered-replay path (replayPendingEvents) so both behave identically.
function applyStreamEventToNode(node, data) {
    const st = getState(node);

    // When the result is locked, the backend skips LLM generation and does not
    // stream. Ignore any (stale) stream events so they cannot overwrite the
    // locked content shown in the panel. The authority copy decides, so this can
    // never disagree with what the workflow says even if st.locked went stale.
    if (isNodeLocked(node)) {
        st.locked = true;
        return;
    }
    st.locked = false;

    if (data.done) {
        st.streaming = false;
        st.lastDone = true;
        if (data.stopped) {
            st.lastDone = false;
        }
        // Error: the generation failed. Record the error description so the
        // panel shows an Error status and the message instead of a normal result.
        // An errored generation is neither "done" nor "stopped".
        if (data.error) {
            st.error = data.error;
            st.lastDone = false;
        } else {
            st.error = "";
        }
        // Auto-lock: when the "auto_lock" toggle is enabled and the generation
        // completed successfully (not stopped/errored), automatically lock the
        // result so it is persisted into the workflow and the LLM is skipped on
        // the next run. A stopped/errored (incomplete) generation is never
        // auto-locked.
        if (!data.stopped && !data.error && !st.locked && isAutoLockEnabled(node)) {
            lockResult(node);
        }
        renderText(node);
        return;
    }

    // A new generation starts: the backend pushes a "start" event before the
    // first chunk so we reliably clear any previous (possibly stale) content.
    // This is deterministic even if the previous generation's "done" event was
    // missed (e.g. after a Stop), which previously left st.streaming stuck true
    // and caused new content to be appended below the old residual text.
    if (data.start) {
        st.streaming = true;
        st.lastDone = false;
        st.error = "";
        st.content = "";
        st.reasoning = "";
        // Re-pin the auto-scroll for the new generation (the user may have
        // scrolled up to inspect the previous result).
        st.autoScroll = true;
        renderText(node);
        return;
    }

    // Defensive fallback: if a chunk arrives without a preceding "start" event
    // (e.g. an older backend), clear on the first chunk of a new generation.
    if (!st.streaming) {
        st.streaming = true;
        st.content = "";
        st.reasoning = "";
        st.autoScroll = true;
    }

    if (data.content) st.content += data.content;
    if (data.reasoning_content) st.reasoning += data.reasoning_content;

    // Coalesce to one paint per animation frame: chunks arrive much faster than
    // the screen repaints, and repainting per chunk used to make the panel fall
    // behind the backend (backlog of queued events).
    scheduleRender(node);
}

// ============ Extension Registration ============

export function setupStreamingPanel(node) {
    // Create the floating DOM panel.
    createPanel(node);
    renderText(node);

    // Register this node in the id -> node map for event routing. The node id
    // is not assigned yet during nodeCreated (it is -1), so register it once the
    // node is actually added to the graph (onAdded), when node.id is final.
    // Tracks whether the node's widgets have been restored (onConfigure). Stream
    // events buffered while the node was absent must be replayed only after the
    // widgets are restored, because replayed events (e.g. the "done" event that
    // triggers auto_lock) depend on widget values like auto_lock.
    let configured = false;
    const registerNode = () => {
        // A destroyed node (e.g. its workflow tab was deactivated) must never be
        // re-registered: doing so would attribute its state to whatever tab is
        // active now and could shadow the recreated same-id node's entry.
        if (node.__zyd232Removed) return false;
        if (node.id != null && String(node.id) !== "-1") {
            // Record the workflow tab this node instance belongs to. Registration
            // happens during loadGraphData, after the tab-scope hook has updated
            // the active-tab key, so this is exactly the tab being opened.
            if (!node.__zyd232Tab) node.__zyd232Tab = getCurrentTabKey();
            const key = scopeKey(node.__zyd232Tab, node.id);
            nodeById.set(key, node);
            // Restore state and replay buffered events only once the node has
            // been configured (widgets restored). Before that, defer so that
            // widget-dependent logic in the replayed events sees correct values.
            if (configured) {
                restorePendingState(node);
                replayPendingEvents(node);
            } else if (pendingState.has(key) || pendingEvents.has(key)) {
                // The node has pending state/events but has not been configured
                // yet (onConfigure may not have fired). Retry shortly so the
                // content is restored even if onConfigure is delayed or absent.
                // Next macrotask (not 300ms): onConfigure normally arrives in
                // the same task and makes this a no-op, but keeping the window
                // as small as possible means the node is unlikely to be removed
                // again before the buffer is consumed. Even if it is, the buffer
                // is folded into the snapshot by onRemoved (nothing is lost).
                setTimeout(() => {
                    if (configured) {
                        restorePendingState(node);
                        replayPendingEvents(node);
                    }
                }, 0);
            }
            return true;
        }
        return false;
    };
    registerNode();
    // If the node id is not assigned yet (node created but not yet added to a
    // graph — which can happen for nodes living in a non-active workflow tab
    // whose onAdded/onConfigure have not fired), keep retrying until the id
    // becomes valid so the node is registered in `nodeById` and stream events
    // can be routed to it. This complements the on-the-fly graph lookup in
    // handleStreamEvent.
    if (node.id == null || String(node.id) === "-1") {
        const retryTimer = setInterval(() => {
            if (registerNode()) {
                clearInterval(retryTimer);
            }
        }, 500);
        // Stop retrying after 30s to avoid leaking a timer for a node that is
        // never added to a graph.
        setTimeout(() => clearInterval(retryTimer), 30000);
    }
    // onAdded fires when the node is added to the graph (id assigned for new
    // nodes). onConfigure fires after a loaded workflow restores the node, by
    // which point the real id is available. Register in both to cover creation
    // and workflow loading.
    const origOnAdded = node.onAdded ? node.onAdded.bind(node) : null;
    node.onAdded = function (...rest) {
        registerNode();
        if (origOnAdded) return origOnAdded(...rest);
    };
    const origOnConfigure = node.onConfigure ? node.onConfigure.bind(node) : null;
    node.onConfigure = function (...rest) {
        // Mark the node as configured (widgets restored) so registerNode() can
        // restore state and replay buffered events with correct widget values.
        configured = true;
        // Same information on the node itself, so code outside this closure
        // (the dynamic-adoption branch of handleStreamEvent) can tell whether it
        // is safe to replay buffered events onto this instance.
        node.__zyd232Configured = true;
        registerNode();
        // After a workflow is loaded/pasted, restore the locked state (button
        // icon, Clear availability, and the locked content display) from the
        // name-keyed authority copy in node.properties. No positional parsing of
        // widgets_values is involved, so this is immune to widget-order changes.
        //
        // The widget values themselves may not be restored yet at this point;
        // llm_model_fetcher.js calls resyncLockFromProperties() again after its
        // by-name widget restore, which is also where legacy workflows (lock only
        // inside widgets_values) get migrated.
        resyncLockFromProperties(node);
        if (origOnConfigure) return origOnConfigure(...rest);
    };

    // Clean up the map entry when the node is removed. (The floating-window
    // helper already removes the DOM panel via its own onRemoved hook.)
    const origRemoved = node.onRemoved ? node.onRemoved.bind(node) : null;
    node.onRemoved = function (...rest) {
        // Mark as removed so the registration retry loop stops re-registering
        // this (now dead) instance under whatever tab is active.
        node.__zyd232Removed = true;
        if (node.id == null || String(node.id) === "-1") {
            if (origRemoved) return origRemoved(...rest);
        }
        // Key everything by the tab this node instance belonged to (recorded at
        // registration), NOT the currently active tab: during a tab switch,
        // onRemoved of the old tab's nodes fires only after the active-tab key
        // has already been updated to the new tab. Using the recorded tab keeps
        // snapshots and buffers isolated per workflow tab.
        const key = scopeKey(getNodeTab(node), node.id);
        // Capture the current streaming state before the node is destroyed.
        // ComfyUI destroys nodes that live in a non-active workflow tab, which
        // would otherwise wipe the accumulated streaming text. Saving it here
        // lets a recreated node restore the content when the tab is switched
        // back. Nothing is written when the node has neither live state nor a
        // pending buffer, so a freshly-cleared node never resurrects stale state.
        const st = getState(node);
        const buf = pendingEvents.get(key);
        const hasLiveState = !!(st.content || st.reasoning || st.streaming || st.lastDone || st.error);

        // Buffered events are NOT dropped here: they are folded into the
        // snapshot so no text is lost when the node is destroyed before its
        // buffer could be replayed (e.g. the node is removed again inside the
        // deferred-replay window, or the buffer was produced by a tab-key
        // mismatch and never replayed).
        //
        // Folding (rather than leaving the buffer in place) also guarantees the
        // buffer cannot linger and later be replayed onto a *different* instance
        // that happens to reuse the same (tab, id) key.
        //
        // A locked panel ignores all stream events (see applyStreamEventToNode),
        // so in that case the buffer is simply discarded.
        if (hasLiveState || (buf && buf.length && !st.locked)) {
            const snap = {
                content: st.content,
                reasoning: st.reasoning,
                streaming: st.streaming,
                lastDone: st.lastDone,
                locked: st.locked,
                error: st.error,
                pendingAutoLock: false,
            };
            if (buf && buf.length && !st.locked) foldEventsIntoSnapshot(snap, buf);
            pendingState.set(key, snap);
        }
        nodeById.delete(key);
        // The buffer has been consumed (folded above): never leave it behind, so
        // it can never be replayed into a stale/recreated instance later.
        pendingEvents.delete(key);
        if (origRemoved) return origRemoved(...rest);
    };
}

// Register the WebSocket listener once. A global flag is used so that even if
// this module is loaded multiple times (once as a standalone extension and once
// as an ES-module import), the listener is only attached a single time.
function registerStreamListener() {
    if (window.__zyd232StreamListenerRegistered) return;
    window.__zyd232StreamListenerRegistered = true;
    api.addEventListener("zyd232/stream_text", (event) => {
        handleStreamEvent(event.detail);
    });
}

// Initialize tab-scope isolation (hooks loadGraphData / queuePrompt). Idempotent
// and guarded by a window singleton, so duplicate module loads are harmless.
initTabScope();

// Register immediately on module load.
registerStreamListener();

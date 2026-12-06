"""Cursor coding-agent adapter — @cursor/sdk streaming + session resume.

Uses ``Agent.create`` / ``Agent.resume`` + ``agent.send`` with ``onDelta`` and
``run.stream()``. Resume is this plugin's job (not UEFN-Ducky core). Core
only stores the upstream ``agentId`` and passes it back on the next turn.
"""

from __future__ import annotations

import json
import inspect
import hashlib
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    from backend.plugin_api import (
        CodingAgentCapabilities,
        CodingAgentInfo,
        CodingAgentLaunchResult,
        which_cli,
    )
except ImportError:  # app older than backend.plugin_api
    from backend.agent.coding_agents.base import (
        CodingAgentCapabilities,
        CodingAgentInfo,
        CodingAgentLaunchResult,
        which_cli,
    )
try:
    from backend.plugin_api import coding_agents_tmp_dir
except ImportError:  # app older than backend.plugin_api
    from backend.agent.coding_agents.mcp_inject import coding_agents_tmp_dir
try:
    from backend.plugin_api import run_streaming_process
except ImportError:  # app older than backend.plugin_api
    from backend.agent.coding_agents.proc_exec import run_streaming_process
try:
    from backend.plugin_api import coding_agent_cfg
except ImportError:  # app older than backend.plugin_api
    from backend.agent.coding_agents.settings_helpers import coding_agent_cfg
from .cursor_effort import (
    model_params,
    row_supports_thinking_effort,
    row_thinking_menu,
    sdk_param_map,
)
from .cursor_tool_unwrap import unwrap_cursor_tool

# "was not found" maps to usage_events.kind_of not_found, so analytics isn't "other"
# (6 Cursor turns failed in 10 s as kind "other" on Nov 2 2026, setup said not_installed).
_NODE_REQUIRED = (
    "Ducky tools unavailable: Node.js 22.13+ and npm were not found on PATH. Install both, "
    "then retry so Ducky can set up the Cursor SDK."
)
_SDK_SETUP_ERROR = (
    "Ducky tools unavailable: the Cursor SDK was not found and could not be set up. "
    "Ensure Node.js 22.13+ and npm are on PATH "
    "and npm can access the package registry, then retry so Ducky can set up the SDK."
)
_SDK_RUN_ERROR = "Cursor SDK request failed. Check SDK connectivity and the Cursor API key in Settings, then retry."
# The SDK's own error text never leaves (it can carry keys and paths), so every failed turn
# read the same and analytics said kind "other" (17 of 17 Cursor turns, Oct 28 - Nov 2 2026).
# The runner names one fixed reason (reasonOf: CURSOR_REASON:<word>); each phrase here
# carries the word usage_events.kind_of reads.
_FAILURE_REASONS = {
    "model_not_found": "the model was not found for this account; pick Auto or another model",
    "bad_request": "Cursor answered 400 bad request",
    "server_error": "Cursor's server failed (500 internal server error); try again in a minute",
    "timeout": "the request timed out",
    "network": "network error reaching Cursor (connection refused or reset)",
    "permission": "permission denied",
    # Nov 11 2026: 35 Cursor turns failed within 10 s and all read "other": none of the words
    # above fitted. A plan without that model or with no usage left, a rate limit, and any
    # other HTTP answer now carry their own word too (http_<status> for the rest).
    "plan": "this Cursor plan does not include that model or has no usage left (402 payment required)",
    "rate_limit": "Cursor's rate or usage limit was hit (429 rate limit); try again in a minute",
}
_REASON_RE = re.compile(r"CURSOR_REASON:(\w+)")
_HTTP_REASON_RE = re.compile(r"http_([1-5]\d\d)$")


def _failure_reason(*texts: str) -> str:
    """The phrase for the runner's CURSOR_REASON word; '' when there is none."""
    for text in texts:
        found = _REASON_RE.search(text or "")
        if found and found.group(1) in _FAILURE_REASONS:
            return _FAILURE_REASONS[found.group(1)]
        status = _HTTP_REASON_RE.match(found.group(1)) if found else None
        if status:
            return f"Cursor answered HTTP {status.group(1)}"
    return ""


def _run_error(*texts: str) -> str:
    reason = _failure_reason(*texts)
    return f"Cursor SDK request failed: {reason}. Check the Cursor API key in Settings, then retry." if reason else _SDK_RUN_ERROR
_NO_MODEL_ERROR = (
    "No Cursor model selected. Pick Auto or a concrete model "
    "(e.g. Composer 2.5) for this chat or Ducky profile."
)
_AUTH_ERROR = "Cursor rejected the API key (401 unauthorized). Update the Cursor API key in Settings, then retry."
_AUTH_SIGNAL = "CURSOR_AUTH_FAILED"
_AUTH_RE = re.compile(r"\b401\b|unauthori[sz]ed|invalid api key|authentication failed", re.IGNORECASE)
_SESSION_RESET = "Cursor session not found in this workspace. It cannot be resumed here; the next turn will start fresh."

# A sign-in account's CLI folder, set by the plugin's account_env (key accounts set CURSOR_API_KEY).
ACCOUNT_DIR_ENV = "DUCKY_CURSOR_ACCOUNT_DIR"
# ponytail: files the agent CLI keeps its sign-in in, copied into the chat's config folder
# when newer; a token the CLI refreshes there isn't copied back (sign in again if it expires).
ACCOUNT_AUTH_FILES = ("cli-config.json", "auth.json")
_LIMIT_ERROR = "This Cursor account hit its usage limit. Add or pick another account, or wait for the reset."
_LIMIT_RE = re.compile(
    r"usage limit|hit your (?:usage |rate )?limit|rate[ _-]?limit|quota|too many requests|\b429\b",
    re.IGNORECASE,
)


def find_agent_cli(override: str = "") -> str:
    """The Cursor agent CLI: PATH first, then the installer's own folder (a fresh install
    isn't on this process's PATH until Ducky restarts)."""
    found = which_cli("agent", override) or which_cli("cursor-agent", override)
    if found or (override or "").strip():
        return found
    folder = (Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "cursor-agent"
              if os.name == "nt" else Path.home() / ".local" / "bin")
    names = ("agent.cmd", "cursor-agent.cmd") if os.name == "nt" else ("agent", "cursor-agent")
    return next((str(folder / n) for n in names if (folder / n).is_file()), "")


def is_limit_error(text: str) -> bool:
    """Cursor's out-of-usage / rate-limit messages."""
    return bool(_LIMIT_RE.search(text or ""))


def _next_account_env(env: dict[str, str]) -> dict[str, str] | None:
    """Report the running account full; launch env for the next one, None if none is left."""
    try:
        try:
            from backend.plugin_api import accounts
        except ImportError:  # app older than backend.plugin_api
            from backend.agent import accounts

        before = accounts.current_account("cursor")
        accounts.report_limit("cursor", before)
        extra = accounts.coding_agent_account_env("cursor")
        if accounts.current_account("cursor") == before:
            return None
    except Exception:
        return None
    base = {k: v for k, v in env.items() if k not in ("CURSOR_API_KEY", ACCOUNT_DIR_ENV)}
    return {**base, **extra}


def _account_auth(env: dict[str, str] | None) -> tuple[str, str]:
    """(api key, sign-in folder) for the account this run is for; default = the saved key."""
    env = env or {}
    login_dir = str(env.get(ACCOUNT_DIR_ENV) or "")
    if login_dir:
        return "", login_dir
    key = str(env.get("CURSOR_API_KEY") or "")
    if not key:
        try:
            from backend.plugin_api import get_key
        except ImportError:  # app older than backend.plugin_api
            from backend.agent.secrets import get_key

        key = get_key("cursor") or ""
    return key, ""


def _mode_keywords(constructor, **values):
    """Optional host fields only; **kwargs alone does not certify support."""
    parameters = inspect.signature(constructor).parameters
    return {name: value for name, value in values.items() if name in parameters and
            parameters[name].kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                      inspect.Parameter.KEYWORD_ONLY)}


def _requested_mode(mode):
    # Same strict contract as core; local to support published pre-mode hosts.
    if mode is None or (isinstance(mode, str) and mode == ""):
        return "agent"
    if isinstance(mode, str) and mode.strip().lower() in ("agent", "ask", "plan"):
        return mode.strip().lower()
    return ""


def _mode_result(result, requested):
    fields = _mode_keywords(type(result), requested_mode=requested,
                           effective_mode=requested if requested in ("agent", "ask", "plan") and result.ok
                           and result.status == "done" else "")
    # Keep the actual host dataclass identity and its serialization contract.
    return replace(result, **fields) if fields else result


def _read_ducky_mcp_config(path: str) -> dict[str, Any]:
    """Validate config, not connectivity; the SDK has no public pre-send catalog API."""
    if not path or not path.strip():
        raise ValueError
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers"), dict):
        raise ValueError
    servers = data["mcpServers"]
    server = servers.get("uefn")
    if not isinstance(server, dict):
        raise ValueError
    # @cursor/sdk McpServerConfig permits an omitted type for either transport.
    transport = server.get("type", "http" if "url" in server else "stdio")
    if transport == "stdio":
        command, args = server.get("command"), server.get("args", [])
        if not isinstance(command, str) or not command.strip():
            raise ValueError
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise ValueError
        if "cwd" in server and not isinstance(server["cwd"], str):
            raise ValueError
        mapping = server.get("env", {})
    elif transport in ("http", "sse"):
        url = server.get("url")
        if not isinstance(url, str):
            raise ValueError
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError
        mapping = server.get("headers", {})
        if "auth" in server:
            auth = server["auth"]
            if not isinstance(auth, dict) or not isinstance(auth.get("CLIENT_ID"), str):
                raise ValueError
            if "CLIENT_SECRET" in auth and not isinstance(auth["CLIENT_SECRET"], str):
                raise ValueError
            scopes = auth.get("scopes", [])
            if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
                raise ValueError
    else:
        raise ValueError
    if not isinstance(mapping, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in mapping.items()
    ):
        raise ValueError
    return servers


def _ducky_preflight(
    path: str, session_id: str, cancel: threading.Event | None,
) -> dict[str, Any] | CodingAgentLaunchResult:
    if cancel is not None and cancel.is_set():
        return CodingAgentLaunchResult(
            ok=False, status="cancelled", error="Cancelled", upstream_session_id=session_id,
        )
    try:
        servers = _read_ducky_mcp_config(path)
    except Exception:
        # Filesystem/schema errors can carry secrets. Never catch BaseException.
        servers = None
    if cancel is not None and cancel.is_set():
        return CodingAgentLaunchResult(
            ok=False, status="cancelled", error="Cancelled", upstream_session_id=session_id,
        )
    if servers is None:
        return CodingAgentLaunchResult(
            ok=False, status="error", upstream_session_id=session_id,
            error="Ducky tools unavailable: invalid or unreadable MCP configuration. Check the Ducky MCP setup.",
        )
    return servers

# @cursor/sdk contract: Agent.create/resume + send → stream events + RunResult.
# The runner ALWAYS emits NDJSON on stdout (one event per line) and forwards
# result.error — an opaque exit is useless.
_CURSOR_SDK_RUNNER = r"""
import fs from "node:fs";

// Cursor's own shell, edit, read, web and sub-agent tools are off: everything goes
// through Ducky's MCP tools, so the person sees each command, edit and helper in Ducky.
const DUCKY_ONLY_TOOLS = ["mcp"];

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + "\n");
}

function reportDuckyFailure(error) {
  const text = String(error && (error.message || error) || "").toLowerCase();
  if (/\buefn\b/.test(text) && /mcp|server|connect/.test(text) &&
      /fail|unavailable|disconnect|not connected|could not|cannot|timed? ?out/.test(text)) {
    emit({type: "error", error: "DUCKY_MCP_UNAVAILABLE"});
  }
}

function parseArgsBlob(a) {
  if (a == null) return {};
  if (typeof a === "string") {
    try {
      const parsed = JSON.parse(a);
      return parsed && typeof parsed === "object" ? parsed : { raw: a };
    } catch {
      return { raw: a };
    }
  }
  return a && typeof a === "object" ? a : {};
}

/**
 * Cursor onDelta ToolCall is a discriminated union
 * `{ type: "read"|"edit"|"mcp"|…, args }`, not `{ name }`.
 * MCP nests the real tool as args.toolName + args.args.
 * Missing that made every card show the fallback label "tool".
 */
function unwrapMcpTool(name, args) {
  const n = String(name || "").trim() || "tool";
  const a = args && typeof args === "object" && !Array.isArray(args) ? args : {};
  const wrap =
    n === "CallMcpTool" || n === "call_mcp_tool" || n === "mcp" || n === "tool";
  if (!wrap) return { name: n, args: a };
  const inner = String(a.toolName || a.tool_name || "").trim();
  if (!inner) return { name: n, args: a };
  return { name: inner, args: parseArgsBlob(a.args ?? a.arguments) };
}

function toolCallNameRaw(tc) {
  if (!tc || typeof tc !== "object") return "tool";
  if (typeof tc.name === "string" && tc.name && tc.name !== "tool") return tc.name;
  if (typeof tc.toolName === "string" && tc.toolName) return tc.toolName;
  const t = typeof tc.type === "string" ? tc.type : "";
  if (t && t !== "tool_call" && t !== "toolCall") return t;
  if (typeof tc.tool === "string" && tc.tool) return tc.tool;
  if (tc.function && typeof tc.function.name === "string" && tc.function.name) {
    return tc.function.name;
  }
  return "tool";
}

function toolArgsRaw(tc) {
  if (!tc || typeof tc !== "object") return {};
  let a = tc.args ?? tc.arguments ?? tc.input;
  if (a == null && tc.function) a = tc.function.arguments;
  return parseArgsBlob(a);
}

function unwrapToolCall(tc) {
  return unwrapMcpTool(toolCallNameRaw(tc), toolArgsRaw(tc));
}

function toolName(tc) {
  return unwrapToolCall(tc).name;
}

function toolArgs(tc) {
  return unwrapToolCall(tc).args;
}

function stripImageBlobs(value) {
  if (Array.isArray(value)) {
    return value
      .filter((block) => !(block && block.type === "image"))
      .map(stripImageBlobs);
  }
  if (!value || typeof value !== "object") return value;
  const out = {};
  for (const [key, item] of Object.entries(value)) {
    if (
      (key === "png_base64" || key === "base64" || key === "data_base64") &&
      typeof item === "string" &&
      item.length > 200
    ) {
      continue;
    }
    out[key] = stripImageBlobs(item);
  }
  return out;
}

function toolResultText(tc) {
  if (!tc || typeof tc !== "object") return "";
  const r = tc.result ?? tc.output ?? tc.content ?? tc.response;
  if (r == null) return "";
  if (typeof r === "string") return r;
  try {
    return JSON.stringify(stripImageBlobs(r));
  } catch {
    return String(r);
  }
}

// A rejected key exits 4 with a fixed signal; the SDK's own text stays private.
function exitIfAuth(e) {
  const status = e && (e.status ?? e.statusCode ?? (e.response && e.response.status));
  const text = String((e && e.name) || "") + " " + String((e && e.message) || "");
  if (status === 401 || /\b401\b|unauthori[sz]ed|invalid api key|authentication failed/i.test(text)) {
    console.error("CURSOR_AUTH_FAILED");
    process.exit(4);
  }
}

// One fixed word for why the SDK failed (Python turns it into a phrase); never its text.
function reasonOf(e) {
  if (!e) return "";
  const status = Number(e.status ?? e.statusCode ?? (e.response && e.response.status)) || 0;
  const text = [e.name, e.code, e.message].map((v) => String(v || "")).join(" ");
  if (/model/i.test(text) && /not found|not available|unknown|invalid|unsupported/i.test(text)) return "model_not_found";
  if (status === 400 || /\b400\b|bad request|invalid[_ ]request/i.test(text)) return "bad_request";
  if (status >= 500 || /\b50[0-4]\b|internal server error|bad gateway|service unavailable/i.test(text)) return "server_error";
  if (/timed? ?out|etimedout|deadline/i.test(text)) return "timeout";
  if (/enotfound|econnrefused|econnreset|eai_again|getaddrinfo|fetch failed|network|socket hang up|certificate/i.test(text)) return "network";
  if (status === 403 || /permission denied|eacces|eperm|forbidden/i.test(text)) return "permission";
  if (status === 402 || /payment required|upgrade (your|to)|paid plan|not included in your plan/i.test(text)) return "plan";
  if (status === 429 || /rate.?limit|too many requests|quota|resource[_ ]exhausted/i.test(text)) return "rate_limit";
  // Any other HTTP answer: its status is a number, never the SDK's text.
  if (status >= 400 && status <= 599) return "http_" + status;
  return "";
}

function printReason(e) {
  const reason = reasonOf(e);
  if (reason) console.error("CURSOR_REASON:" + reason);
}

async function loadSdk() {
  try {
    return await import("@cursor/sdk");
  } catch (e) {
    console.error("SDK_UNAVAILABLE");
    process.exit(2);
  }
}

async function main() {
  const cfg = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
  const sdk = await loadSdk();

  if (cfg.cmd === "models") {
    const models = await sdk.Cursor.models.list({ apiKey: cfg.apiKey });
    process.stdout.write(JSON.stringify(models || []));
    return;
  }

  const mcpServers = cfg.mcpServers;
  if (!mcpServers || typeof mcpServers !== "object" || !mcpServers.uefn) {
    console.error("Ducky tools unavailable: required uefn configuration is missing.");
    process.exit(1);
  }
  const modelSel =
    Array.isArray(cfg.modelParams) && cfg.modelParams.length
      ? { id: cfg.model, params: cfg.modelParams }
      : { id: cfg.model };

  let agent = null;
  let resumed = false;
  if (cfg.agentId) {
    try {
      agent = await sdk.Agent.resume(cfg.agentId, {
        apiKey: cfg.apiKey,
        model: modelSel,
        local: { cwd: cfg.cwd, settingSources: [] },
        mcpServers,
        // Ducky's tools only (not persisted by the SDK: every resume passes it again).
        tools: DUCKY_ONLY_TOOLS,
      });
      resumed = true;
    } catch (e) {
      if (e && e.name === "AbortError") {
        console.error("CURSOR_CANCELLED");
        process.exit(1);
      }
      reportDuckyFailure(e);
      exitIfAuth(e);
      // Missing under this workspace is not proof of expiry. Never replay a
      // resumed task in a new agent, nor classify failures from message text.
      const missing = typeof sdk.AgentNotFoundError === "function" &&
        e instanceof sdk.AgentNotFoundError;
      if (!missing) printReason(e);
      console.error(missing
        ? "Cursor session not found in this workspace. It cannot be resumed here; the next turn will start fresh."
        : "Cursor session could not resume. Check SDK connectivity and authentication.");
      // Dedicated exit status plus fixed diagnostic identifies this typed failure
      // to Python. No task was sent; only the NEXT turn may create a new agent.
      process.exit(missing ? 3 : 1);
    }
  }

  if (!agent) {
    agent = await sdk.Agent.create({
      apiKey: cfg.apiKey,
      model: modelSel,
      local: { cwd: cfg.cwd, settingSources: [] },
      mcpServers,
      tools: DUCKY_ONLY_TOOLS,
    });
  }

  const agentId = String(agent.agentId || "");
  emit({ type: "meta", agentId, resumed });

  const prompt = String(cfg.prompt || "");
  // Text already sent this turn (all) and since the last tool call (step). The stream
  // repeats each step's full text; a turn-wide length counter dropped every later step
  // shorter than the first.
  const sent = { thinking: { all: "", step: "" }, text_delta: { all: "", step: "" } };
  const sendText = (kind, t) => {
    sent[kind].all += t;
    sent[kind].step += t;
    emit({ type: kind, text: t });
  };
  const sendUnseen = (kind, full) => {
    const s = sent[kind];
    if (!full || s.all.includes(full)) return;
    sendText(kind, s.step && full.startsWith(s.step) ? full.slice(s.step.length) : full);
  };
  const newStep = () => {
    sent.thinking.step = "";
    sent.text_delta.step = "";
  };
  const seenToolStarts = new Set();
  const seenToolDones = new Set();

  const sendOpts = {};
  if (mcpServers) sendOpts.mcpServers = mcpServers;
  sendOpts.onDelta = ({ update }) => {
    if (!update || typeof update !== "object") return;
    const utype = String(update.type || "");
    if (utype === "text-delta" && update.text) {
      sendText("text_delta", String(update.text));
    } else if (utype === "thinking-delta" && update.text) {
      sendText("thinking", String(update.text));
    } else if (utype === "tool-call-started" || utype === "partial-tool-call") {
      const tc = update.toolCall;
      const callId = String(update.callId || "");
      if (utype === "tool-call-started") newStep();
      if (utype === "tool-call-started" && callId) seenToolStarts.add(callId);
      emit({
        type: "tool_call",
        call_id: callId,
        name: toolName(tc),
        status: "running",
        args: toolArgs(tc),
      });
    } else if (utype === "tool-call-completed") {
      const tc = update.toolCall;
      const callId = String(update.callId || "");
      if (callId) seenToolDones.add(callId);
      const failed =
        tc &&
        typeof tc === "object" &&
        (tc.status === "error" ||
          tc.error ||
          tc.failed ||
          (tc.result && typeof tc.result === "object" && tc.result.status === "error"));
      emit({
        type: "tool_call",
        call_id: callId,
        name: toolName(tc),
        status: failed ? "error" : "completed",
        args: toolArgs(tc),
        result: toolResultText(tc),
      });
    }
  };

  const run = await agent.send(prompt, sendOpts);

  // Drain stream: status/usage always; content only as fallback for gaps
  // (length counters already advanced by onDelta prevent duplicates).
  for await (const event of run.stream()) {
    if (!event || typeof event !== "object") continue;
    const etype = String(event.type || "");
    if (etype === "status") {
      const text = String(event.message || event.status || "");
      if (text) emit({ type: "status", text });
      continue;
    }
    if (etype === "task") {
      const text = String(event.text || event.status || "");
      if (text) emit({ type: "status", text });
      continue;
    }
    if (etype === "usage" && event.usage) {
      emit({ type: "usage", usage: event.usage });
      continue;
    }
    if (etype === "thinking") {
      sendUnseen("thinking", String(event.text || ""));
    } else if (etype === "assistant") {
      const parts = [];
      for (const block of (event.message && event.message.content) || []) {
        if (block && block.type === "text" && block.text) parts.push(String(block.text));
      }
      sendUnseen("text_delta", parts.join(""));
    } else if (etype === "tool_call") {
      const callId = String(event.call_id || event.callId || "");
      const status = String(event.status || "");
      const rawArgs =
        event.args && typeof event.args === "object"
          ? event.args
          : toolArgsRaw(event);
      const unwrapped = unwrapMcpTool(String(event.name || "tool"), rawArgs);
      if (status === "running" || status === "pending") {
        if (callId && seenToolStarts.has(callId)) continue;
        if (callId) seenToolStarts.add(callId);
        newStep();
        emit({
          type: "tool_call",
          call_id: callId,
          name: unwrapped.name,
          status: "running",
          args: unwrapped.args,
        });
      } else if (status === "completed" || status === "error") {
        if (callId && seenToolDones.has(callId)) continue;
        if (callId) seenToolDones.add(callId);
        emit({
          type: "tool_call",
          call_id: callId,
          name: unwrapped.name,
          status: status === "error" ? "error" : "completed",
          args: unwrapped.args,
          result:
            typeof event.result === "string"
              ? event.result
              : toolResultText({ result: event.result }),
        });
      }
    }
  }

  const result = await run.wait();
  const rawStatus = result && result.status;
  const status = ["finished", "error", "cancelled", "timeout"].includes(rawStatus) ? rawStatus : "error";
  const text = String((result && result.result) || "");
  const err = result && result.error;
  reportDuckyFailure(err);
  const usage = (result && result.usage) || null;

  if (text.trim() && !sent.text_delta.all) {
    emit({ type: "text_delta", text: text });
  }

  emit({
    type: "done",
    status,
    result: text,
    agentId,
    usage,
    error: err ? { message: "Cursor SDK request failed. Check SDK connectivity and the Cursor API key in Settings, then retry.", code: "CURSOR_RUN_FAILED", reason: reasonOf(err) } : null,
  });

  try {
    if (typeof agent[Symbol.asyncDispose] === "function") {
      await agent[Symbol.asyncDispose]();
    } else if (typeof agent.close === "function") {
      await agent.close();
    } else if (typeof agent.dispose === "function") {
      await agent.dispose();
    }
  } catch (_) {
    /* ignore dispose errors */
  }

  if (status === "finished") {
    process.exit(0);
  }
  printReason(err);
  console.error("CURSOR_RUN_FAILED");
  process.exit(1);
}

main().catch((e) => {
  if (e && e.name === "AbortError") {
    console.error("CURSOR_CANCELLED");
    process.exit(1);
  }
  reportDuckyFailure(e);
  exitIfAuth(e);
  printReason(e);
  console.error("Cursor SDK request failed. Check SDK connectivity and configuration.");
  process.exit(1);
});
"""

_TOOL_RESULT_MAX_CHARS = 4000


def _strip_node_noise(text: str) -> str:
    lines = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if not s:
            continue
        if "ExperimentalWarning" in s or "DeprecationWarning" in s:
            continue
        if "SQLite is an experimental feature" in s:
            continue
        if "--trace-warnings" in s:
            continue
        lines.append(ln)
    return "\n".join(lines).strip()


def _tool_result_to_text(content: Any) -> str:
    if isinstance(content, str):
        text = content
    elif content is None:
        text = ""
    else:
        try:
            text = json.dumps(content, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(content)
    text = text.strip()
    if len(text) > _TOOL_RESULT_MAX_CHARS:
        text = text[:_TOOL_RESULT_MAX_CHARS] + "…(truncated)"
    return text


def _ducky_unavailable(event: dict[str, Any]) -> bool:
    """Inspect connection metadata/errors, never ordinary assistant content."""
    kind = event.get("type")
    if kind in ("system", "meta") and "mcp_servers" in event:
        servers = event["mcp_servers"]
        if isinstance(servers, list):
            return not any(isinstance(server, dict) and server.get("name") == "uefn"
                           and server.get("status") == "connected" for server in servers)
        return True
    if kind not in ("error", "status", "result", "done"):
        return False
    values = [event.get("error", "")]
    if event.get("is_error"):
        values.append(event.get("result", ""))
    if kind in ("error", "status"):
        values.extend((event.get("message", ""), event.get("text", "")))
    text = " ".join(str(value) for value in values).lower()
    return ("ducky_mcp_unavailable" in text or
            bool(re.search(r"\buefn\b", text) and
                 re.search(r"mcp|server|connect", text) and
                 re.search(r"fail|unavailable|disconnect|not connected|could not|cannot|timed? ?out", text)))


class _CursorStreamState:
    """Accumulates Cursor SDK NDJSON events into panel pushes + persisted blocks."""

    def __init__(self, conv_id: str, run_id: str, push: Callable[[dict[str, Any]], None]) -> None:
        self.conv_id = conv_id
        self.run_id = run_id
        self.push = push
        self.agent_id = ""
        self.streamed_text: list[str] = []
        self.final_text = ""
        self.is_error = False
        self.ducky_connection_failed = False
        self.error_text = ""
        self.limit_hit = False
        self.auth_failed = False
        self.saw_json = False
        self.usage: dict[str, Any] = {}
        # Last per-step window from intermediate usage events; done.usage may be
        # cumulative and must not inflate "current context".
        self._last_step_context_tokens = 0
        self.blocks: list[dict[str, Any]] = []
        self._seg_text: list[str] = []
        self._seg_thinking: list[str] = []
        self._thinking_started = 0.0
        self._tools: dict[str, dict[str, Any]] = {}
        self._shown_tool: str | None = None
        self._tool_queue: list[str] = []
        self._delta_buf: list[str] = []
        self._delta_kind: str = "text_delta"
        self._delta_last_flush = 0.0
        self._done_status = ""

    def stdout_empty(self) -> bool:
        return not self.saw_json

    # Preserve every delta, but cross the Python→pywebview→React boundary at a
    # human-visible cadence instead of token speed. Tool boundaries and run end
    # still force an immediate flush, so ordering remains exact.
    _FLUSH_CHARS = 1200
    _FLUSH_SECS = 0.20

    def _queue_delta(self, kind: str, text: str) -> None:
        if kind != self._delta_kind:
            self.flush_stream()
            self._delta_kind = kind
        self._delta_buf.append(text)
        now = time.monotonic()
        if (
            sum(len(t) for t in self._delta_buf) >= self._FLUSH_CHARS
            or now - self._delta_last_flush >= self._FLUSH_SECS
        ):
            self.flush_stream()

    def flush_stream(self) -> None:
        if not self._delta_buf:
            self._delta_last_flush = time.monotonic()
            return
        text = "".join(self._delta_buf)
        self._delta_buf = []
        self._delta_last_flush = time.monotonic()
        self._emit({"type": self._delta_kind, "text": text})

    def _take_thinking(self) -> None:
        thinking = "".join(self._seg_thinking).strip()
        if thinking:
            ms = int((time.monotonic() - self._thinking_started) * 1000)
            self.blocks.append({"type": "thinking", "text": thinking, "duration_ms": max(ms, 1)})
        self._seg_thinking = []

    def _flush_segments(self) -> None:
        self._take_thinking()
        text = "".join(self._seg_text).strip()
        if text:
            self.blocks.append({"type": "text", "text": text})
        self._seg_text = []

    def trailing_text(self) -> str:
        return "".join(self._seg_text).strip()

    def finalize_blocks(self) -> list[dict[str, Any]]:
        self._take_thinking()
        return self.blocks

    def _push_tool_start(self, tool_id: str) -> None:
        self.flush_stream()
        info = self._tools.get(tool_id) or {}
        name = str(info.get("name") or "tool")
        self._emit(
            {
                "type": "tool",
                "text": f"⚙ {name}",
                "tool": {"name": name, "arguments": info.get("arguments") or {}, "status": "pending"},
            }
        )
        self._shown_tool = tool_id

    def _push_tool_done(self, tool_id: str, *, failed: bool, result_text: str) -> None:
        self.flush_stream()
        info = self._tools.pop(tool_id, None) or {}
        name = str(info.get("name") or "tool")
        args = info.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        started = float(info.get("started_at") or 0.0)
        ended = float(info.get("ended_at") or 0.0) or time.monotonic()
        ms = max(1, int(round((ended - started) * 1000))) if started > 0 else 0
        status = "error" if failed else "success"
        tool_payload: dict[str, Any] = {
            "name": name,
            "arguments": args,
            "status": status,
            "durationMs": ms,
            "result": result_text,
            "hint": "",
        }
        if not failed:
            try:
                try:
                    from backend.plugin_api import file_edit_meta_for_stream
                except ImportError:  # app older than backend.plugin_api
                    from frontend.ui_web.verse_editor.agent_sync import file_edit_meta_for_stream

                file_edit = file_edit_meta_for_stream(name, args, result_text)
                if file_edit:
                    tool_payload["fileEdit"] = file_edit
            except Exception:
                pass
        self.blocks.append(
            {
                "type": "tool_call",
                "id": tool_id,
                "name": name,
                "arguments": args,
                "started": float(info.get("started_wall") or 0.0),
                "duration_ms": ms,
                "result": {"ok": not failed, "data": result_text, "hint": ""},
                "status": status,
                **({"file_edit": tool_payload["fileEdit"]} if "fileEdit" in tool_payload else {}),
            }
        )
        self._emit(
            {
                "type": "tool_done",
                "text": f"⚙ {name} · {status}" + (f" · {ms}ms" if ms else ""),
                "success": not failed,
                "tool": tool_payload,
            }
        )

    def _resolve_tool(self, tool_id: str, *, failed: bool, result_text: str) -> None:
        if tool_id == self._shown_tool:
            self._push_tool_done(tool_id, failed=failed, result_text=result_text)
            self._shown_tool = None
            self._show_next_queued()
        elif tool_id in self._tool_queue and tool_id in self._tools:
            # Resolved before the open chip: hold until its turn so the open chip
            # keeps its positional pair and never gets orphaned.
            self._tools[tool_id]["held"] = (failed, result_text)
            self._tools[tool_id]["ended_at"] = time.monotonic()

    def _show_next_queued(self) -> None:
        while self._shown_tool is None and self._tool_queue:
            tool_id = self._tool_queue.pop(0)
            if tool_id not in self._tools:
                continue
            self._push_tool_start(tool_id)
            held = self._tools.get(tool_id, {}).get("held")
            if held:
                self._push_tool_done(tool_id, failed=held[0], result_text=held[1])
                self._shown_tool = None

    def finish_unresolved_tools(self, *, cancelled: bool) -> None:
        note = (
            "Cancelled before the tool finished."
            if cancelled
            else "Turn ended before the tool reported a result."
        )
        leftovers = ([self._shown_tool] if self._shown_tool else []) + list(self._tool_queue)
        self._tool_queue = []
        for tool_id in leftovers:
            if tool_id is None or tool_id not in self._tools:
                continue
            if tool_id != self._shown_tool:
                self._push_tool_start(tool_id)
            held = self._tools[tool_id].get("held")
            failed, text = held if held else (True, note)
            self._push_tool_done(tool_id, failed=failed, result_text=text)
            self._shown_tool = None

    def _emit(self, event: dict[str, Any]) -> None:
        event.setdefault("conv_id", self.conv_id)
        if self.run_id:
            event.setdefault("run_id", self.run_id)
        self.push(event)

    def on_line(self, line: str) -> None:
        if not line.startswith("{"):
            return
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return
        self.saw_json = True
        self.ducky_connection_failed |= _ducky_unavailable(data)
        if self.ducky_connection_failed:
            return
        kind = str(data.get("type") or "")
        if kind == "meta":
            aid = str(data.get("agentId") or "")
            if aid:
                self.agent_id = aid
            if data.get("resumed"):
                self._emit({"type": "status", "text": "Resumed Cursor session…"})
            else:
                self._emit({"type": "status", "text": "Starting Cursor…"})
        elif kind == "status":
            text = str(data.get("text") or "").strip()
            if text:
                self._emit({"type": "status", "text": text})
        elif kind == "thinking":
            text = str(data.get("text") or "")
            if text:
                if not self._seg_thinking:
                    self._thinking_started = time.monotonic()
                self._seg_thinking.append(text)
                self._queue_delta("thinking", text)
        elif kind == "text_delta":
            text = str(data.get("text") or "")
            if text:
                self.streamed_text.append(text)
                self._seg_text.append(text)
                self._queue_delta("text_delta", text)
        elif kind == "tool_call":
            self._on_tool_call(data)
        elif kind == "usage":
            usage = data.get("usage")
            if isinstance(usage, dict):
                self._ingest_step_usage(usage)
        elif kind == "done":
            self._on_done(data)

    def _on_tool_call(self, data: dict[str, Any]) -> None:
        tid = str(data.get("call_id") or "") or f"tool-{len(self._tools)}"
        status = str(data.get("status") or "")
        name = str(data.get("name") or "tool")
        args = data.get("args") if isinstance(data.get("args"), dict) else {}
        name, args = unwrap_cursor_tool(name, args)
        if status in ("running", "pending"):
            self._flush_segments()
            if tid in self._tools:
                # Cursor often fills old_string/new_string after the first running event.
                prev = self._tools[tid]
                if args:
                    old_args = prev.get("arguments") if isinstance(prev.get("arguments"), dict) else {}
                    prev["arguments"] = {**old_args, **args}
                if name and name not in ("tool", "mcp"):
                    prev["name"] = name
                return
            self._tools[tid] = {
                "name": name,
                "arguments": args,
                "started_at": time.monotonic(),
                "started_wall": time.time(),
            }
            try:
                try:
                    from backend.plugin_api import seed_before_edit
                except ImportError:  # app older than backend.plugin_api
                    from frontend.ui_web.verse_editor.agent_sync import seed_before_edit

                seed_before_edit(name, args)
            except Exception:
                pass
            if self._shown_tool is None:
                self._push_tool_start(tid)
            else:
                self._tool_queue.append(tid)
            return
        if status in ("completed", "error", "success"):
            if tid not in self._tools:
                self._flush_segments()
                self._tools[tid] = {
                    "name": name,
                    "arguments": args,
                    "started_at": time.monotonic(),
                    "started_wall": time.time(),
                }
                try:
                    try:
                        from backend.plugin_api import seed_before_edit
                    except ImportError:  # app older than backend.plugin_api
                        from frontend.ui_web.verse_editor.agent_sync import seed_before_edit

                    seed_before_edit(name, args)
                except Exception:
                    pass
                if self._shown_tool is None:
                    self._push_tool_start(tid)
                else:
                    self._tool_queue.append(tid)
            else:
                prev = self._tools[tid]
                if args:
                    old_args = prev.get("arguments") if isinstance(prev.get("arguments"), dict) else {}
                    prev["arguments"] = {**old_args, **args}
                if name and name not in ("tool", "mcp"):
                    prev["name"] = name
            self._resolve_tool(
                tid,
                failed=status == "error",
                result_text=_tool_result_to_text(data.get("result")),
            )

    @staticmethod
    def _parse_usage_parts(usage: dict[str, Any]) -> tuple[int, int, int, int]:
        # SDK TokenUsage may use camelCase or snake_case.
        inp = int(usage.get("input_tokens") or usage.get("inputTokens") or 0)
        out = int(usage.get("output_tokens") or usage.get("outputTokens") or 0)
        cache_read = int(usage.get("cache_read_tokens") or usage.get("cacheReadTokens") or 0)
        cache_write = int(usage.get("cache_write_tokens") or usage.get("cacheWriteTokens") or 0)
        return inp, out, cache_read, cache_write

    def _ingest_step_usage(self, usage: dict[str, Any]) -> None:
        """Provisional per-step usage; done.usage overwrites billing if present."""
        self._ingest_usage(usage, prefer_step_window=False)
        window = int(self.usage.get("context_tokens") or 0)
        if window > 0:
            self._last_step_context_tokens = window

    def _ingest_usage(self, usage: dict[str, Any], *, prefer_step_window: bool = False) -> None:
        inp, out, cache_read, cache_write = self._parse_usage_parts(usage)
        if prefer_step_window and self._last_step_context_tokens > 0:
            context_tokens = self._last_step_context_tokens
        elif prefer_step_window:
            try:
                from backend.plugin_api import estimate_context_window_tokens
            except ImportError:  # app older than backend.plugin_api
                from frontend.ui_web.token_usage import estimate_context_window_tokens

            context_tokens = estimate_context_window_tokens(
                inp,
                cache_read,
                cache_write,
                num_turns=int(usage.get("num_turns") or usage.get("numTurns") or 0),
            )
        else:
            context_tokens = inp + cache_read + cache_write
        payload: dict[str, Any] = {
            "input_tokens": inp,
            "output_tokens": out,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "context_tokens": context_tokens,
            "cost_usd": usage.get("cost_usd") if isinstance(usage.get("cost_usd"), (int, float)) else None,
            "num_turns": int(usage.get("num_turns") or usage.get("numTurns") or 0),
            "model": str(usage.get("model") or ""),
        }
        limit = int(usage.get("context_limit") or usage.get("contextWindow") or 0)
        if limit > 0:
            payload["context_limit"] = limit
        self.usage = payload

    def _on_done(self, data: dict[str, Any]) -> None:
        self.flush_stream()
        aid = str(data.get("agentId") or "")
        if aid:
            self.agent_id = aid
        self._done_status = str(data.get("status") or "")
        text = data.get("result")
        if isinstance(text, str) and text.strip():
            self.final_text = text.strip()
        err = data.get("error")
        if isinstance(err, dict) and err.get("message"):
            self.is_error = True
            self.error_text = _run_error(f"CURSOR_REASON:{err.get('reason') or ''}")
            self.limit_hit = is_limit_error(str(err["message"]))
            self.auth_failed = bool(_AUTH_RE.search(str(err["message"])))
        elif self._done_status and self._done_status not in ("finished", "done", "success"):
            self.is_error = True
            self.error_text = _SDK_RUN_ERROR
        usage = data.get("usage")
        if isinstance(usage, dict):
            # Billing from done.usage; context window from last step when present.
            self._ingest_usage(usage, prefer_step_window=True)
        elif self._last_step_context_tokens > 0 and self.usage:
            self.usage["context_tokens"] = self._last_step_context_tokens


def _sdk_package_dir(root: Path) -> Path:
    return root / "node_modules" / "@cursor" / "sdk"


def _cursor_sdk_sandbox(*, force: bool = False) -> tuple[Path | None, bool]:
    """AppData folder with @cursor/sdk, and whether npm install succeeded now.

    A missing npm, or a failed ``npm install``, still returns an install that
    is already on disk. npm runs only when that tree is missing, or when
    ``force`` asks for a refresh (plugin update).
    """
    try:
        from backend.plugin_api import default_app_data_dir
    except ImportError:  # app older than backend.plugin_api
        from frontend.settings import default_app_data_dir

    root = default_app_data_dir() / "coding_agents" / "cursor_sdk"
    root.mkdir(parents=True, exist_ok=True)
    runner = root / "runner.mjs"
    pkg = root / "package.json"
    stamp = root / ".installed"
    pkg_body = json.dumps({"type": "module", "dependencies": {"@cursor/sdk": "latest"}}, indent=2)
    runner_body = _CURSOR_SDK_RUNNER.strip() + "\n"
    pkg.write_text(pkg_body, encoding="utf-8")
    if not runner.is_file() or runner.read_text(encoding="utf-8") != runner_body:
        runner.write_text(runner_body, encoding="utf-8")
    ready = _sdk_package_dir(root).is_dir()
    if ready and not force:
        return root, False
    npm = which_cli("npm") or which_cli("npm.cmd")
    if not npm:
        return (root, False) if ready else (None, False)
    from .cli_update import hidden_run_kwargs, npm_argv

    try:
        proc = subprocess.run(
            npm_argv(npm, ["install", "--omit=dev", "--no-audit", "--no-fund"]),
            cwd=root,
            capture_output=True,
            text=True,
            timeout=300,
            **hidden_run_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        proc = None
    if proc is not None and proc.returncode == 0 and _sdk_package_dir(root).is_dir():
        try:
            stamp.write_text("ok", encoding="utf-8")
        except OSError:
            pass
        return root, True
    if _sdk_package_dir(root).is_dir():
        return root, False
    return None, False


def _run_sdk_runner(cfg: dict[str, Any], *, api_key: str, timeout_s: float) -> subprocess.CompletedProcess | None:
    """Run runner.mjs with a temp cfg file; None when node/sandbox missing.

    Used for the non-streaming ``models`` command only.
    """
    node = which_cli("node") or which_cli("node.exe")
    if not node:
        return None
    sandbox, _installed = _cursor_sdk_sandbox()
    if sandbox is None:
        return None
    cfg_path: Path | None = None
    try:
        fd, cfg_name = tempfile.mkstemp(prefix="cursor-sdk-", suffix=".json", dir=str(coding_agents_tmp_dir()))
        cfg_path = Path(cfg_name)
        with open(fd, "w", encoding="utf-8") as handle:
            json.dump(cfg, handle)
        run_kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "cwd": str(sandbox),
            "timeout": timeout_s,
            "env": {
                **os.environ,
                "CURSOR_API_KEY": api_key,
                "NODE_NO_WARNINGS": "1",
            },
        }
        from .cli_update import hidden_run_kwargs

        run_kwargs.update(hidden_run_kwargs())
        return subprocess.run(
            [node, str(sandbox / "runner.mjs"), str(cfg_path)],
            **run_kwargs,
        )
    finally:
        if cfg_path is not None:
            try:
                cfg_path.unlink(missing_ok=True)
            except OSError:
                pass


_MODELS_TTL_S = 6 * 60 * 60
_models_refresh_lock = threading.Lock()
_models_refresh_inflight = False


def _models_cache_path() -> Path:
    try:
        from backend.plugin_api import default_app_data_dir
    except ImportError:  # app older than backend.plugin_api
        from frontend.settings import default_app_data_dir

    return default_app_data_dir() / "coding_agents" / "cursor_models.json"


def _read_models_cache(*, allow_stale: bool = False) -> list[dict[str, Any]] | None:
    try:
        data = json.loads(_models_cache_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if not allow_stale and time.time() - float(data.get("fetched_at") or 0) > _MODELS_TTL_S:
        return None
    models = data.get("models")
    if not isinstance(models, list):
        return None
    rows = []
    for model in models:
        if not isinstance(model, dict) or not str(model.get("id") or "").strip():
            continue
        row = dict(model)
        # Older/current catalog payloads may label the Auto row as `default`,
        # while the SDK invocation contract uses `{ id: "auto" }`.
        if str(row.get("id") or "").strip().lower() == "default":
            row["id"] = "auto"
            row["name"] = str(row.get("name") or "Auto")
        rows.append(row)
    return rows or None


def _write_models_cache(models: list[dict[str, Any]]) -> None:
    path = _models_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"fetched_at": time.time(), "models": models}, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass


def _cached_model_row(model_id: str) -> dict[str, Any] | None:
    mid = (model_id or "").strip()
    if not mid:
        return None
    for row in _read_models_cache(allow_stale=True) or []:
        if str(row.get("id") or "").strip() == mid:
            return row
    return None


def _normalize_listed_model(m: Any) -> dict[str, Any] | None:
    if isinstance(m, str):
        raw_id = m.strip()
        if not raw_id:
            return None
        is_default = raw_id.lower() == "default"
        return {
            "id": "auto" if is_default else raw_id,
            "name": "Auto" if is_default else raw_id,
            "provider": "Cursor",
        }
    if not isinstance(m, dict):
        return None
    raw_id = str(m.get("id") or "").strip()
    if not raw_id:
        return None
    is_default = raw_id.lower() == "default"
    row: dict[str, Any] = {
        "id": "auto" if is_default else raw_id,
        "name": "Auto" if is_default else str(m.get("displayName") or m.get("name") or raw_id),
        "provider": "Cursor",
    }
    params = sdk_param_map(m)
    if not params and isinstance(m.get("params"), dict):
        params = {str(k): list(v) for k, v in m["params"].items() if isinstance(v, list)}
    if params:
        row["params"] = params
    return row


def _rows_from_api_payload(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        raw = raw.get("models") if "models" in raw else raw.get("data")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        row = _normalize_listed_model(item)
        if row:
            out.append(row)
    return out


def _fetch_models_via_http(api_key: str) -> list[dict[str, Any]] | None:
    """Model ids from the Cursor API. No Node. Used when the SDK install is down."""
    key = (api_key or "").strip()
    if not key:
        return None
    try:
        import httpx

        res = httpx.get(
            "https://api.cursor.com/v0/models",
            headers={"Authorization": f"Bearer {key}"},
            timeout=8.0,
            follow_redirects=True,
        )
    except Exception:
        return None
    if res.status_code >= 400:
        return None
    try:
        rows = _rows_from_api_payload(res.json())
    except Exception:
        return None
    return rows or None


def _fetch_models_via_sdk(api_key: str) -> list[dict[str, Any]] | None:
    if not api_key:
        return None
    try:
        proc = _run_sdk_runner({"cmd": "models", "apiKey": api_key}, api_key=api_key, timeout_s=120.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc is None or proc.returncode != 0:
        return None
    try:
        raw = json.loads((proc.stdout or "").strip() or "[]")
    except json.JSONDecodeError:
        return None
    return _rows_from_api_payload(raw) or None


def _model_infos_from_rows(rows: list[dict[str, Any]]) -> list[Any]:
    from dataclasses import fields

    try:
        from backend.plugin_api import ModelInfo
    except ImportError:  # app older than backend.plugin_api
        from backend.agent.model_fetch import ModelInfo

    out: list[Any] = []
    names = {f.name for f in fields(ModelInfo)}
    for row in rows:
        mid = str(row.get("id") or "").strip()
        if not mid:
            continue
        kw = {
            "id": mid,
            "display_name": str(row.get("name") or mid).strip() or mid,
            "supports_tools": True,
            "supports_vision": True,
            "supports_thinking_effort": row_supports_thinking_effort(row),
            "thinking_menu": row_thinking_menu(row),
        }
        out.append(ModelInfo(**{k: v for k, v in kw.items() if k in names}))
    return out


def _publish_cached_models() -> None:
    """Copy cursor_models.json into the host catalog and wake an open picker."""
    infos = _model_infos_from_rows(_read_models_cache(allow_stale=True) or [])
    if not infos:
        return
    try:
        try:
            from backend.plugin_api import panel_api as pa
        except ImportError:  # app older than backend.plugin_api
            from frontend.ui_web import panel_api as pa

        pa._model_cache["cursor"] = list(infos)
        pa._save_model_cache_to_disk()
        pa._notify_models_updated()
    except Exception:
        pass
    try:
        try:
            from backend.plugin_api import invalidate_detect_cache, kick_detect_refresh
        except ImportError:  # app older than backend.plugin_api
            from backend.agent.coding_agents.base import invalidate_detect_cache, kick_detect_refresh

        invalidate_detect_cache()
        kick_detect_refresh()
    except Exception:
        pass


def _store_live_models(models: list[dict[str, Any]]) -> None:
    _write_models_cache(models)
    _publish_cached_models()


def _fetch_live_models(api_key: str) -> list[dict[str, Any]] | None:
    """SDK list when @cursor/sdk is already installed; otherwise the HTTPS list.

    Does not run npm. A missing SDK must not block the picker.
    """
    try:
        from backend.plugin_api import default_app_data_dir
    except ImportError:  # app older than backend.plugin_api
        from frontend.settings import default_app_data_dir

    root = default_app_data_dir() / "coding_agents" / "cursor_sdk"
    if _sdk_package_dir(root).is_dir():
        sdk_rows = _fetch_models_via_sdk(api_key)
        if sdk_rows:
            return sdk_rows
    return _fetch_models_via_http(api_key)


def _refresh_models_async(api_key: str) -> None:
    global _models_refresh_inflight
    with _models_refresh_lock:
        if _models_refresh_inflight:
            return
        _models_refresh_inflight = True

    def work() -> None:
        global _models_refresh_inflight
        try:
            models = _fetch_live_models(api_key)
            if models:
                _store_live_models(models)
        finally:
            with _models_refresh_lock:
                _models_refresh_inflight = False

    threading.Thread(target=work, name="cursor-models-refresh", daemon=True).start()


def _known_models(api_key: str = "") -> list[dict[str, Any]]:
    cached = _read_models_cache(allow_stale=True)
    if cached:
        # Refresh only once the rows have actually aged out. This used to fire on
        # every call, and detect() runs on panel requests, so the moment one
        # refresh finished the next call started another: a permanent train of
        # `node runner.mjs` processes several times a second for as long as the
        # app was open, which cost more CPU than everything else in the host put
        # together. The in-flight lock only stopped them overlapping, not
        # repeating. _read_models_cache() without allow_stale already applies
        # _MODELS_TTL_S, so let it say whether a refresh is due.
        if api_key and _read_models_cache() is None:
            _refresh_models_async(api_key)
        return cached
    if not api_key:
        return []
    live = _fetch_live_models(api_key)
    if live:
        _store_live_models(live)
        return live
    return []


def _project_mcp_servers(cwd):
    """Servers a project's own .cursor/mcp.json declares besides Ducky's ``uefn``.

    The CLI finds these from the working folder up, and --approve-mcps would load them.
    Epic's ModelContextProtocol.GenerateClientConfig writes one with ``unreal-mcp``: a
    line to the editor past Ducky. The home folder and above hold Cursor's own global
    config and are left alone.
    """
    names = []
    try:
        here = Path(cwd).resolve()
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        return names
    for folder in (here, *here.parents):
        if folder == home or folder in home.parents:
            break
        try:
            data = json.loads((folder / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        for name in servers if isinstance(servers, dict) else ():
            if name != "uefn" and name not in names:
                names.append(str(name))
    return names


def _disable_project_mcps(cli, cwd, env):
    """``agent mcp disable`` each of them in this chat's config dir before the run.

    Disabled servers neither load nor ask for approval, --approve-mcps included.
    """
    for name in _project_mcp_servers(cwd):
        try:
            subprocess.run([cli, "mcp", "disable", name], cwd=cwd, env={**os.environ, **env},
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=20, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            pass


_SNAPSHOT_SKIP_DIRS = frozenset({
    ".git",
    "Saved",
    "Intermediate",
    "DerivedDataCache",
    "Binaries",
    "node_modules",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
})


def _project_snapshot(cwd):
    """Track existing, added and removed project files; git and heavy build/cache dirs excluded."""
    root = Path(cwd)
    snapshot = {}
    for directory, dirs, files in os.walk(root, onerror=lambda error: (_ for _ in ()).throw(error)):
        dirs[:] = [d for d in dirs if d not in _SNAPSHOT_SKIP_DIRS]
        for name in files:
            path = Path(directory) / name
            stat = path.stat()
            snapshot[path.relative_to(root).as_posix()] = (stat.st_size, stat.st_mtime_ns)
    return snapshot


class CursorAdapter:
    id = "cursor"
    label = "Cursor"
    capabilities = CodingAgentCapabilities(
        terminal_agent=True,
        chat_api=True,
        a2a=True,
        mcp_inject=True,
        needs_api_key=True,
        needs_cli=False,
        resume=True,
        **_mode_keywords(CodingAgentCapabilities, supported_modes=("agent", "ask", "plan")),
    )

    def detect(self, settings: Any) -> CodingAgentInfo:
        try:
            from backend.plugin_api import get_key, has_key
        except ImportError:  # app older than backend.plugin_api
            from backend.agent.secrets import get_key, has_key

        cfg = coding_agent_cfg(settings, self.id)
        enabled = bool(cfg.get("enabled", True))
        override = str(cfg.get("cli_path") or "")
        path = find_agent_cli(override)
        default_args = str(cfg.get("default_args") or "")
        has_cursor_key = has_key("cursor")
        if not enabled:
            # Key/CLI may still be fine — picker hides disabled agents; say why.
            status = "Disabled — turn on to use in chat"
            available = False
        elif not has_cursor_key:
            status = "Add a Cursor API key in Settings to use the SDK. The Cursor IDE login alone is not sufficient."
            available = False
        elif not (which_cli("node") or which_cli("node.exe")):
            status = _NODE_REQUIRED
            available = False
        else:
            from .cli_update import status_text

            status = "API key saved"
            extra = status_text()
            status += " · Node found; Ducky sets up the SDK on first use (npm required)."
            if extra and extra not in status:
                status += f" · {extra}"
            available = True
        key = (get_key("cursor") or "") if has_cursor_key else ""
        return CodingAgentInfo(
            id=self.id,
            label=self.label,
            enabled=enabled,
            available=available,
            status=status,
            cli_path=path or override,
            default_args=default_args,
            capabilities=self.capabilities,
            models=_known_models(key),
        )

    def _try_node_sdk(
        self,
        *,
        prompt: str,
        cwd: str,
        model: str,
        mcp_config_path: str,
        api_key: str,
        conv_id: str,
        run_id: str,
        push: Any,
        session_id: str = "",
        cancel: threading.Event | None = None,
        timeout_s: float = 0.0,
        env: dict[str, str] | None = None,
    ) -> CodingAgentLaunchResult | None:
        """Run Cursor via @cursor/sdk with live NDJSON streaming into ``push``."""
        # Keep this guard for direct callers as well as public launch().
        mcp_servers = _ducky_preflight(mcp_config_path, session_id, cancel)
        if isinstance(mcp_servers, CodingAgentLaunchResult):
            return mcp_servers
        if not api_key:
            return None
        try:
            node = which_cli("node") or which_cli("node.exe")
            if not node:
                return CodingAgentLaunchResult(
                    ok=False, status="error", upstream_session_id=session_id, error=_NODE_REQUIRED,
                )
            sandbox, _installed = _cursor_sdk_sandbox()
        except Exception:
            return CodingAgentLaunchResult(
                ok=False, status="error", upstream_session_id=session_id,
                error=_SDK_SETUP_ERROR,
            )
        if cancel is not None and cancel.is_set():
            return CodingAgentLaunchResult(
                ok=False, status="cancelled", error="Cancelled", upstream_session_id=session_id,
            )
        if sandbox is None:
            return CodingAgentLaunchResult(
                ok=False, status="error", upstream_session_id=session_id, error=_SDK_SETUP_ERROR,
            )

        effort = str((env or {}).get("DUCKY_THINKING_EFFORT") or "").strip()
        params = model_params(_cached_model_row(model), effort)
        cfg = {
            "cmd": "prompt",
            "apiKey": api_key,
            "model": model,
            "cwd": cwd,
            "prompt": prompt,
            "mcpServers": mcp_servers,
            "agentId": (session_id or "").strip(),
        }
        if params:
            cfg["modelParams"] = params
        cfg_path: Path | None = None
        try:
            fd, cfg_name = tempfile.mkstemp(
                prefix="cursor-sdk-", suffix=".json", dir=str(coding_agents_tmp_dir())
            )
            cfg_path = Path(cfg_name)
            with open(fd, "w", encoding="utf-8") as handle:
                json.dump(cfg, handle)

            state = _CursorStreamState(conv_id, run_id, push)
            push({"type": "status", "text": "Starting Cursor…", "conv_id": conv_id, "run_id": run_id})
            proc = run_streaming_process(
                argv=[node, str(sandbox / "runner.mjs"), str(cfg_path)],
                cwd=str(sandbox),
                env_extra={
                    "CURSOR_API_KEY": api_key,
                    "NODE_NO_WARNINGS": "1",
                },
                conv_id=conv_id,
                on_line=state.on_line,
                timeout_s=timeout_s,
                cancel=cancel,
            )
        except Exception:
            return CodingAgentLaunchResult(
                ok=False,
                error=_SDK_SETUP_ERROR,
                status="error",
                upstream_session_id=session_id,
            )
        finally:
            if cfg_path is not None:
                try:
                    cfg_path.unlink(missing_ok=True)
                except OSError:
                    pass

        state.flush_stream()
        state.finish_unresolved_tools(cancelled=proc.cancelled)
        blocks = state.finalize_blocks()
        streamed = "".join(state.streamed_text).strip()
        reply = state.final_text or state.trailing_text() or ("" if blocks else streamed)
        new_session = state.agent_id or session_id
        err_tail = _strip_node_noise(proc.stderr_tail or "")

        if proc.cancelled or err_tail.strip() == "CURSOR_CANCELLED" or state._done_status == "cancelled":
            return CodingAgentLaunchResult(
                ok=False,
                upstream_session_id=new_session,
                reply_text=reply,
                streamed=bool(streamed) or bool(blocks),
                error="Cancelled",
                status="cancelled",
                blocks=blocks,
            )
        if proc.timed_out or state._done_status == "timeout":
            return CodingAgentLaunchResult(
                ok=False,
                upstream_session_id=new_session,
                reply_text=reply,
                streamed=bool(streamed) or bool(blocks),
                error=f"Cursor SDK run timed out after {int(timeout_s)}s",
                status="timeout",
                blocks=blocks,
            )

        if proc.returncode == 2 or "SDK_UNAVAILABLE" in (proc.stderr_tail or ""):
            return None

        if proc.returncode == 3 and err_tail.strip() == _SESSION_RESET:
            # Real core persists an explicitly empty result ID. Leave chat
            # history intact, report once, then create only on the next turn.
            return CodingAgentLaunchResult(
                ok=False, status="error", upstream_session_id="", error=_SESSION_RESET,
            )

        if state.ducky_connection_failed or _ducky_unavailable({"type": "error", "message": proc.stderr_tail}):
            return CodingAgentLaunchResult(ok=False, status="error", upstream_session_id=new_session,
                                           error="Ducky's tools didn't connect")

        # Partial answer/tool output is retained below, but never makes a
        # failed process successful. Cancellation/timeout/reset take precedence.
        if state.auth_failed or (proc.returncode == 4 and err_tail.strip() == _AUTH_SIGNAL):
            return CodingAgentLaunchResult(
                ok=False, status="needs_login", upstream_session_id=new_session, error=_AUTH_ERROR,
                reply_text=reply, streamed=bool(streamed) or bool(blocks), blocks=blocks,
            )

        if state.is_error or proc.returncode != 0:
            err = (_LIMIT_ERROR if state.limit_hit or is_limit_error(err_tail)
                   else state.error_text if state.error_text not in ("", _SDK_RUN_ERROR) else _run_error(proc.stderr_tail or ""))
            # Preserve the handle on errors. Text such as "not found" may refer
            # to a tool/config/network resource, not an expired conversation.
            return CodingAgentLaunchResult(
                ok=False,
                upstream_session_id=new_session,
                reply_text=reply,
                streamed=bool(streamed) or bool(blocks),
                error=err,
                status="error",
                output_tail=err,
                blocks=blocks,
            )

        return CodingAgentLaunchResult(
            ok=True,
            upstream_session_id=new_session,
            reply_text=reply,
            streamed=bool(streamed) or bool(blocks),
            output_tail=reply,
            status="done",
            usage=state.usage,
            blocks=blocks,
        )

    def launch(
        self,
        *,
        prompt: str,
        system_prompt: str,
        cwd: str,
        conv_id: str,
        model: str,
        mcp_config_path: str,
        extra_args: str,
        cli_path: str,
        env: dict[str, str],
        push: Any,
        session_id: str = "",
        run_id: str = "",
        cancel: Any = None,
        timeout_s: float = 0.0,
        image_paths: list[str] | None = None,
        mode: str | None = "agent",
    ) -> CodingAgentLaunchResult:
        requested = _requested_mode(mode)
        if not requested:
            return _mode_result(CodingAgentLaunchResult(
                ok=False, status="error", error="Invalid coding-agent mode; expected ask, plan or agent.",
                upstream_session_id=session_id,
            ), requested)

        def mode_push(event):
            # Streaming cannot establish a completed effective mode. Never trust
            # event-supplied mode fields or mutate the producer's event object.
            push({**event, "requested_mode": requested, "effective_mode": ""})

        def run(run_env):
            if requested in ("ask", "plan"):
                return self._launch_readonly(
                    mode=requested, prompt=prompt, system_prompt=system_prompt, cwd=cwd,
                    conv_id=conv_id, model=model, mcp_config_path=mcp_config_path,
                    cli_path=cli_path, env=run_env, push=mode_push, session_id=session_id,
                    run_id=run_id, cancel=cancel, timeout_s=timeout_s, image_paths=image_paths,
                )
            return self._launch_agent(
                prompt=prompt, system_prompt=system_prompt, cwd=cwd, conv_id=conv_id,
                model=model, mcp_config_path=mcp_config_path, extra_args=extra_args,
                cli_path=cli_path, env=run_env, push=mode_push, session_id=session_id,
                run_id=run_id, cancel=cancel, timeout_s=timeout_s, image_paths=image_paths,
            )

        result = run(env)
        # A limit hit before any output: mark the account full and run the turn once
        # more on the next account (core's pick order).
        if result.error == _LIMIT_ERROR and not result.streamed:
            next_env = _next_account_env(env)
            if next_env is not None:
                push({"type": "status", "text": "Cursor account hit its limit; switching account…",
                      "conv_id": conv_id, "run_id": run_id})
                result = run(next_env)
        return _mode_result(result, requested)

    def _launch_readonly(self, *, mode, prompt, system_prompt, cwd, conv_id, model,
                         mcp_config_path, cli_path, env, push, session_id, run_id,
                         cancel, timeout_s, image_paths):
        servers = _ducky_preflight(mcp_config_path, session_id, cancel)
        if isinstance(servers, CodingAgentLaunchResult):
            return servers
        cli = find_agent_cli(cli_path)
        if not cli:
            return CodingAgentLaunchResult(ok=False, status="error", upstream_session_id=session_id,
                error="Cursor Ask/Plan requires the Cursor agent CLI (agent or cursor-agent).")
        key, login_dir = _account_auth(env)
        instruction = ("Plan only. Create the plan with Ducky's ducky_create_plan tool; do not edit project files."
                       if mode == "plan" else "Answer only. Do not edit files or create a plan.")
        full_prompt = instruction + "\n\n" + (system_prompt + "\n\n" if not session_id else "") + prompt
        if image_paths:
            full_prompt += "\nAttached images:\n" + "\n".join(image_paths)
        # Use only adapter-owned arguments: saved flags must not override the mode.
        argv = [cli, "-p", "--output-format", "stream-json", f"--mode={mode}",
                "--trust", "--approve-mcps"]
        if model:
            argv += ["--model", "auto" if model == "default" else model]
        if session_id:
            argv += ["--resume", session_id]
        argv += ["--", full_prompt]
        terminal = {}
        connection_failed = False
        def on_line(line):
            nonlocal connection_failed
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                return
            if not isinstance(event, dict):
                return
            connection_failed |= _ducky_unavailable(event)
            if event.get("session_id"):
                terminal["session_id"] = event["session_id"]
            if event.get("type") == "result":
                terminal.update(event)
        try:
            # Persistent per-chat config keeps CLI resumes and bridge identity isolated.
            config = coding_agents_tmp_dir() / ("cursor-cli-" + hashlib.sha256(conv_id.encode()).hexdigest()[:24])
            config.mkdir(parents=True, exist_ok=True)
            (config / "mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
            if login_dir:
                # The chat's own folder keeps its mcp.json; its sign-in comes from the account.
                try:
                    from backend.plugin_api import share_config
                except ImportError:  # app older than backend.plugin_api
                    from backend.agent.accounts import share_config
                share_config(Path(login_dir), config, files=ACCOUNT_AUTH_FILES)
            cli_env = {**env, "CURSOR_CONFIG_DIR": str(config), "CURSOR_API_KEY": key}
            cli_env.pop(ACCOUNT_DIR_ENV, None)
            _disable_project_mcps(cli, cwd, cli_env)
            before = _project_snapshot(cwd)
        except (OSError, subprocess.SubprocessError):
            return CodingAgentLaunchResult(ok=False, status="error", upstream_session_id=session_id,
                error="Cursor could not prepare the read-only project snapshot or MCP configuration.")
        proc = None
        error = ""
        try:
            push({"type": "status", "text": f"Starting Cursor {mode.title()}…", "conv_id": conv_id, "run_id": run_id})
            proc = run_streaming_process(argv=argv, cwd=cwd, env_extra=cli_env,
                conv_id=conv_id, on_line=on_line, timeout_s=timeout_s, cancel=cancel)
        except Exception:
            error = "Cursor CLI could not complete the run."
        finally:
            try:
                after = _project_snapshot(cwd)
                changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
                if changed:
                    error = f"Cursor changed files in {mode.title()} mode: " + ", ".join(changed)
            except (OSError, subprocess.SubprocessError):
                error = "Cursor could not verify the project's files after the run."
        if proc is not None and not proc.cancelled and not proc.timed_out:
            connection_failed |= _ducky_unavailable({"type": "error", "message": proc.stderr_tail})
            if connection_failed and not error:
                error = "Ducky's tools didn't connect"
        status = "error" if error else ("cancelled" if proc.cancelled else "timeout" if proc.timed_out else
                 "error" if proc.returncode or terminal.get("is_error") or terminal.get("type") != "result" else "done")
        if status == "error" and not error and (is_limit_error(str(terminal.get("result") or ""))
                                                or is_limit_error(proc.stderr_tail or "")):
            error = _LIMIT_ERROR
        if status != "done" and not error:
            error = {"cancelled": "Cancelled", "timeout": "Cursor CLI run timed out."}.get(status, "Cursor CLI run failed.")
        return CodingAgentLaunchResult(ok=status == "done", status=status, error=error,
            reply_text="" if connection_failed else str(terminal.get("result") or ""),
            upstream_session_id=str(terminal.get("session_id") or session_id))

    def _launch_agent(
        self,
        *,
        prompt: str,
        system_prompt: str,
        cwd: str,
        conv_id: str,
        model: str,
        mcp_config_path: str,
        extra_args: str,
        cli_path: str,
        env: dict[str, str],
        push: Any,
        session_id: str = "",
        run_id: str = "",
        cancel: Any = None,
        timeout_s: float = 0.0,
        image_paths: list[str] | None = None,
    ) -> CodingAgentLaunchResult:
        preflight = _ducky_preflight(mcp_config_path, session_id, cancel)
        if isinstance(preflight, CodingAgentLaunchResult):
            return preflight
        api_key, login_dir = _account_auth(env)
        if login_dir:
            return CodingAgentLaunchResult(
                ok=False, status="needs_login", upstream_session_id=session_id,
                error=(
                    "This Cursor account is a sign-in; Agent mode needs an API key account. "
                    "Pick a key account in the model picker, or use Ask / Plan."
                ),
            )
        if not api_key:
            return CodingAgentLaunchResult(
                ok=False, status="needs_login", upstream_session_id=session_id,
                error=(
                    "Ducky tools unavailable: configure a Cursor API key in Settings to use the SDK. "
                    "The terminal route cannot preserve Ducky MCP configuration and session."
                ),
            )
        # With resume, the agent keeps memory — only prepend the bootstrap system
        # prompt on the first turn (no session yet). Follow-ups send the user text.
        full_prompt = prompt
        if system_prompt.strip() and not (session_id or "").strip():
            full_prompt = system_prompt.strip() + "\n\n" + prompt
        images = list(image_paths or [])
        if images:
            listed = "\n".join(f"- {p}" for p in images)
            full_prompt += (
                "\n\nThe user attached image file(s) with this message. Look at each with "
                f"Ducky's `view_image` tool (pass the absolute path):\n{listed}"
            )
        try:
            try:
                from backend.plugin_api import chat_attachments_dir
            except ImportError:  # app older than backend.plugin_api
                from frontend.ui_web.conversation_attachments import chat_attachments_dir

            captures = chat_attachments_dir(conv_id, create=True)
        except Exception:
            captures = None
        if captures is not None:
            full_prompt += (
                "\n\nUEFN Ducky screenshots for this chat are PNG files in this folder. "
                f"Look at one with Ducky's `view_image` tool:\n- {captures}"
            )

        # A model must be selected explicitly. Cursor's advertised `default`
        # catalog row aliases the SDK's real `auto` invocation id.
        model_id = (model or "").strip()
        if not model_id:
            return CodingAgentLaunchResult(
                ok=False,
                error=_NO_MODEL_ERROR,
                status="error",
                upstream_session_id=session_id,
            )
        if model_id.lower() == "default":
            model_id = "auto"

        sdk = self._try_node_sdk(
            prompt=full_prompt,
            cwd=cwd,
            model=model_id,
            mcp_config_path=mcp_config_path,
            api_key=api_key,
            conv_id=conv_id,
            run_id=run_id,
            push=push,
            session_id=session_id,
            cancel=cancel,
            timeout_s=timeout_s,
            env=env,
        )
        if sdk is not None:
            return sdk

        return CodingAgentLaunchResult(
            ok=False, status="error", upstream_session_id=session_id,
            error=_SDK_SETUP_ERROR,
        )

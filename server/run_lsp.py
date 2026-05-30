#!/usr/bin/env python3
"""
Catpile LSP server - standalone launcher.

This file is the ONLY server file the extension needs. It imports from the
installed catpile package using absolute imports and runs a full LSP server
over stdio with correct binary framing.

Usage (called by the VSCode extension client):
    python3 run_lsp.py [--taste indent|bracket] [--default-scope local|global|obj]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Import catpile. Emit a proper LSP notification and exit if not found.
# ---------------------------------------------------------------------------

def _fatal(message: str) -> None:
    """Send a window/showMessage LSP notification then exit."""
    body = json.dumps({
        "jsonrpc": "2.0",
        "method": "window/showMessage",
        "params": {"type": 1, "message": message},
    })
    header = f"Content-Length: {len(body.encode())}\r\n\r\n"
    sys.stdout.buffer.write((header + body).encode())
    sys.stdout.buffer.flush()
    sys.exit(1)


try:
    from catpile.mappings import ACTIONS, EVENTS, resolve_action, resolve_event
    from catpile.tastes.registry import get_taste, list_tastes
except ImportError as exc:
    _fatal(
        f"catpile not importable: {exc}. "
        "Run: pip install catpile  (or pip install -e . in your source tree)"
    )


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Catpile LSP server")
    p.add_argument("--taste", default="indent", choices=["indent", "bracket"])
    p.add_argument("--default-scope", default="local",
                   choices=["local", "global", "obj"], dest="default_scope")
    # vscode-languageclient injects --stdio automatically; ignore unknown args
    args, _ = p.parse_known_args()
    return args


# ---------------------------------------------------------------------------
# Schema helpers
# ---------------------------------------------------------------------------

def _action_signature(name: str) -> str:
    schema = ACTIONS.get(name, {})
    parts: list[str] = []
    idx = 0
    for slot in schema.get("text", []):
        if isinstance(slot, str):
            parts.append(slot)
        else:
            idx += 1
            t = slot.get("t", "any")
            parts.append(f"<{t}>")
    return " ".join(parts)


def _action_snippet(name: str) -> str:
    """VSCode snippet string for an action call, e.g. log(${1:any})"""
    schema = ACTIONS.get(name, {})
    params: list[str] = []
    idx = 1
    for slot in schema.get("text", []):
        if isinstance(slot, dict):
            t = slot.get("t", "any")
            params.append(f"${{{idx}:{t}}}")
            idx += 1
    return f"{name.lower()}({', '.join(params)})"


def _event_snippet(name: str, taste: str) -> str:
    ev = EVENTS.get(name, {})
    plist = ev.get("params", [])
    psnippets = ", ".join(f"${{{i+1}:{p}}}" for i, p in enumerate(plist))
    if taste == "bracket":
        head = f"on {name.lower()}({psnippets})" if plist else f"on {name.lower()}"
        return f"{head} {{\n\t$0\n}}"
    head = f"on {name.lower()}({psnippets})" if plist else f"on {name.lower()}"
    return f"{head}:\n\t$0"


def _collect_vars(content: str) -> list[str]:
    """Pull all variable-looking tokens from source (l_/g_/o_ prefixed + assigned names)."""
    seen: dict[str, None] = {}
    for m in re.finditer(r'\b([lgo])_([a-zA-Z_][a-zA-Z0-9_]*)\b', content):
        seen[m.group(0)] = None
    KEYWORDS = {"if", "on", "fn", "repeat", "foreach", "else", "break",
                "return", "script", "global", "local", "obj",
                "repeat_forever", "true", "false"}
    for m in re.finditer(r'^[ \t]*([a-zA-Z_][a-zA-Z0-9_]*)\s*=(?!=)', content, re.MULTILINE):
        name = m.group(1)
        if name not in KEYWORDS:
            seen[name] = None
    return sorted(seen.keys())


def _word_at(line: str, char: int) -> tuple[str, int, int]:
    start = char
    while start > 0 and (line[start - 1].isalnum() or line[start - 1] == "_"):
        start -= 1
    end = char
    while end < len(line) and (line[end].isalnum() or line[end] == "_"):
        end += 1
    return line[start:end], start, end


# ---------------------------------------------------------------------------
# LSP Server
# ---------------------------------------------------------------------------

class CatpileLSP:

    def __init__(self, taste_name: str = "indent", default_scope: str = "local") -> None:
        self._taste_name = taste_name
        self._default_scope = default_scope
        self._taste = get_taste(taste_name)
        # Configure default_scope if the taste supports it
        if hasattr(self._taste, '_config'):
            self._taste._config["default_scope"] = default_scope

        self._uri = ""
        self._content = ""
        self._workspace_root: Path | None = None
        self._ui_paths: dict[str, str] = {}

        # stdout in binary mode for correct framing
        self._out = sys.stdout.buffer

    # -- Transport -----------------------------------------------------------

    def _write(self, msg: dict) -> None:
        body = json.dumps(msg, ensure_ascii=False).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode()
        self._out.write(header + body)
        self._out.flush()

    def _respond(self, req_id: Any, result: Any) -> None:
        self._write({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _notify(self, method: str, params: Any) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    # -- Dispatch ------------------------------------------------------------

    def handle(self, msg: dict) -> None:
        method = msg.get("method", "")
        mid = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            self._init(mid, params)
        elif method == "initialized":
            pass
        elif method == "shutdown":
            self._respond(mid, None)
        elif method == "exit":
            sys.exit(0)
        elif method == "textDocument/didOpen":
            self._sync(params)
            self._diagnose()
        elif method == "textDocument/didChange":
            self._sync(params)
            self._diagnose()
        elif method == "textDocument/didSave":
            self._load_catui()
        elif method == "textDocument/didClose":
            uri = (params.get("textDocument") or {}).get("uri", "")
            self._notify("textDocument/publishDiagnostics",
                         {"uri": uri, "diagnostics": []})
        elif method == "workspace/didChangeWatchedFiles":
            self._load_catui()
        elif method == "textDocument/completion":
            self._complete(mid, params)
        elif method == "textDocument/hover":
            self._hover(mid, params)
        elif method == "textDocument/documentSymbol":
            self._symbols(mid)
        elif mid is not None:
            self._respond(mid, None)

    # -- Initialize ----------------------------------------------------------

    def _init(self, mid: Any, params: dict) -> None:
        root = (params.get("rootUri") or
                (params.get("workspaceFolders") or [{}])[0].get("uri", ""))
        if root.startswith("file://"):
            self._workspace_root = Path(root[7:])
            self._load_catui()

        self._respond(mid, {
            "capabilities": {
                "textDocumentSync": {
                    "openClose": True,
                    "change": 1,        # 1 = full sync (simplest and most reliable)
                    "save": True,
                },
                "completionProvider": {
                    "triggerCharacters": [".", "_"],
                    "resolveProvider": False,
                },
                "hoverProvider": True,
                "documentSymbolProvider": True,
            },
            "serverInfo": {"name": "catpile-lsp", "version": "1.0.0"},
        })

    # -- Document sync -------------------------------------------------------

    def _sync(self, params: dict) -> None:
        doc = params.get("textDocument") or {}
        uri = doc.get("uri", "")
        if uri:
            self._uri = uri
        # didOpen: text is on textDocument.text
        # didChange: text is in contentChanges[].text
        if "text" in doc:
            self._content = doc["text"]
        changes = params.get("contentChanges") or []
        if changes:
            self._content = changes[-1].get("text", self._content)

    # -- .catui loading ------------------------------------------------------

    def _load_catui(self) -> None:
        if not self._workspace_root or not self._workspace_root.exists():
            return
        self._ui_paths.clear()
        for f in self._workspace_root.rglob("*.catui"):
            try:
                raw = json.loads(f.read_text("utf-8"))
                self._ui_paths.update(raw.get("paths", {}))
            except Exception:
                pass

    # -- Diagnostics ---------------------------------------------------------

    def _diagnose(self) -> None:
        diags = self._build_diags(self._content)
        self._notify("textDocument/publishDiagnostics",
                     {"uri": self._uri, "diagnostics": diags})

    def _build_diags(self, src: str) -> list[dict]:
        # Pass 1: full parse
        try:
            self._taste.compile(src)
        except Exception as exc:
            # Extract line number from the exception
            line = max(0, (
                getattr(exc, "lineno", None)
                or getattr(exc, "line", None)
                or 1
            ) - 1)
            msg = re.sub(r'\s*\(<[^>]+>,\s*line\s*\d+\)$', '', str(exc)).strip()
            return [self._mk_diag(line, 0, line, 999, msg, 1)]

        # Pass 2: semantic lint
        return self._lint(src)

    def _lint(self, src: str) -> list[dict]:
        diags: list[dict] = []
        BLOCK_KWS = {"on", "fn", "if", "else", "repeat",
                     "repeat_forever", "foreach", "script"}
        SKIP_CALL_NAMES = {"if", "repeat", "repeat_forever", "foreach",
                           "fn", "on", "script", "return", "break",
                           "global", "local", "obj"}

        for lineno, raw in enumerate(src.split("\n")):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("//"):
                continue

            # Unknown event name after 'on'
            m = re.match(r'^on\s+([a-zA-Z_][a-zA-Z0-9_]*)[\s(:{]?', stripped)
            if m:
                ev = m.group(1)
                try:
                    resolve_event(ev)
                except KeyError:
                    col = raw.find(ev) if ev in raw else 3
                    diags.append(self._mk_diag(
                        lineno, col, lineno, col + len(ev),
                        f"Unknown event '{ev}'. Known: "
                        + ", ".join(sorted(e.lower() for e in EVENTS)),
                        2,
                    ))
                continue

            # Unknown action in a call position
            m2 = re.search(
                r'(?:(?:^|,|\(|\s)(?:[a-zA-Z_][a-zA-Z0-9_]*\s*,\s*)*'
                r'[a-zA-Z_][a-zA-Z0-9_]*\s*=\s*)?'
                r'\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(',
                stripped,
            )
            if m2:
                fn = m2.group(1)
                if fn not in SKIP_CALL_NAMES:
                    try:
                        resolve_action(fn)
                    except KeyError:
                        # Only warn on names that look like they're meant to
                        # be actions (contain _ or are fully lowercase with
                        # no camelCase that might be user fn calls)
                        if ("_" in fn or fn.islower()) and len(fn) > 2:
                            col = raw.find(fn) if fn in raw else 0
                            diags.append(self._mk_diag(
                                lineno, col, lineno, col + len(fn),
                                f"Unknown action '{fn}'.",
                                2,
                            ))

            # Indent taste: block header missing ':'
            if self._taste_name == "indent":
                m3 = re.match(r'^(' + '|'.join(BLOCK_KWS) + r')\b(.*)', stripped)
                if m3 and m3.group(1) != "else":
                    rest = m3.group(2).rstrip()
                    if rest and not rest.endswith(":") and ";" not in rest:
                        col = len(raw.rstrip())
                        diags.append(self._mk_diag(
                            lineno, col, lineno, col,
                            "Block header missing ':' at end of line.", 2,
                        ))

        return diags

    @staticmethod
    def _mk_diag(sl: int, sc: int, el: int, ec: int,
                 msg: str, sev: int) -> dict:
        return {
            "range": {
                "start": {"line": sl, "character": sc},
                "end":   {"line": el, "character": ec},
            },
            "severity": sev,
            "source": "catpile",
            "message": msg,
        }

    # -- Completion ----------------------------------------------------------

    def _complete(self, mid: Any, params: dict) -> None:
        pos = params.get("position") or {}
        line_num = pos.get("line", 0)
        char = pos.get("character", 0)

        lines = self._content.split("\n")
        cur = lines[line_num] if line_num < len(lines) else ""
        before = cur[:char]

        items: list[dict] = []

        # Dotted UI path trigger
        if before.rstrip().endswith("."):
            m = re.search(r'([a-zA-Z_][a-zA-Z0-9_.]*)\.?\s*$', before)
            prefix = m.group(1).rstrip(".") if m else ""
            for full_path, gid in sorted(self._ui_paths.items()):
                if full_path.lower().startswith(prefix.lower()):
                    rest = full_path[len(prefix):].lstrip(".")
                    if rest and "." not in rest:
                        items.append({
                            "label": rest,
                            "kind": 6,
                            "detail": f"UI → {gid}",
                            "insertText": rest,
                        })
            self._respond(mid, {"isIncomplete": False, "items": items})
            return

        # What the user has typed so far
        word, _, _ = _word_at(cur, char)
        typed = word.lower()

        # Actions
        for canon in sorted(ACTIONS):
            label = canon.lower()
            if typed and not label.startswith(typed):
                continue
            sig = _action_signature(canon)
            snippet = _action_snippet(canon)
            items.append({
                "label": label,
                "kind": 3,              # Function
                "detail": sig,
                "insertText": snippet,
                "insertTextFormat": 2,  # Snippet
                "sortText": "1" + label,
                "documentation": {
                    "kind": "markdown",
                    "value": (
                        f"**{canon}** &nbsp; `id={ACTIONS[canon]['id']}`\n\n"
                        f"```\n{sig}\n```"
                    ),
                },
            })

        # Events
        for canon in sorted(EVENTS):
            label = f"on {canon.lower()}"
            if typed and not canon.lower().startswith(typed) and not label.startswith(typed):
                continue
            snippet = _event_snippet(canon, self._taste_name)
            items.append({
                "label": label,
                "kind": 12,
                "detail": f"event  id={EVENTS[canon]['id']}",
                "insertText": snippet,
                "insertTextFormat": 2,
                "sortText": "2" + canon,
            })

        # Control flow
        if self._taste_name == "indent":
            cf = [
                ("if",             "if ${1:eq}(${2:a}, ${3:b}):\n\t$0",               "If statement"),
                ("if/else",        "if ${1:eq}(${2:a}, ${3:b}):\n\t$4\nelse:\n\t$0",  "If / else"),
                ("repeat",         "repeat(${1:10}):\n\t$0",                            "Repeat N times"),
                ("repeat_forever", "repeat_forever:\n\t$0",                             "Repeat forever"),
                ("foreach",        "foreach(${1:l_table}):\n\t$0",                      "For each item"),
                ("fn",             "fn ${1:name}(${2:params}):\n\t$0",                 "Function def"),
                ("script",         'script "${1:Name}":\n\t$0',                        "Script block"),
            ]
        else:
            cf = [
                ("if",             "if ${1:eq}(${2:a}, ${3:b}) {\n\t$0\n}",               "If statement"),
                ("if/else",        "if ${1:eq}(${2:a}, ${3:b}) {\n\t$4\n} else {\n\t$0\n}", "If / else"),
                ("repeat",         "repeat(${1:10}) {\n\t$0\n}",                            "Repeat N times"),
                ("repeat_forever", "repeat_forever {\n\t$0\n}",                             "Repeat forever"),
                ("foreach",        "foreach(${1:l_table}) {\n\t$0\n}",                      "For each item"),
                ("fn",             "fn ${1:name}(${2:params}) {\n\t$0\n}",                 "Function def"),
            ]
        for label, snippet, desc in cf:
            if typed and not label.startswith(typed):
                continue
            items.append({
                "label": label,
                "kind": 15,
                "detail": desc,
                "insertText": snippet,
                "insertTextFormat": 2,
                "sortText": "3" + label,
            })

        # Variables seen in the document
        for var in _collect_vars(self._content):
            if typed and not var.lower().startswith(typed):
                continue
            items.append({
                "label": var,
                "kind": 6,
                "detail": "variable",
                "insertText": var,
                "sortText": "4" + var,
            })

        # Top-level UI paths
        for path, gid in sorted(self._ui_paths.items()):
            if len(path.split(".")) <= 2:
                if typed and not path.lower().startswith(typed):
                    continue
                items.append({
                    "label": path,
                    "kind": 6,
                    "detail": f"UI → {gid}",
                    "insertText": path,
                    "sortText": "5" + path,
                })

        self._respond(mid, {"isIncomplete": False, "items": items})

    # -- Hover ---------------------------------------------------------------

    def _hover(self, mid: Any, params: dict) -> None:
        pos = params.get("position") or {}
        ln = pos.get("line", 0)
        ch = pos.get("character", 0)

        lines = self._content.split("\n")
        if ln >= len(lines):
            self._respond(mid, None)
            return

        line = lines[ln]
        word, wstart, wend = _word_at(line, ch)
        if not word:
            self._respond(mid, None)
            return

        rng = {
            "start": {"line": ln, "character": wstart},
            "end":   {"line": ln, "character": wend},
        }

        for candidate in (word, word.lower()):
            try:
                canon = resolve_action(candidate)
                sig = _action_signature(canon)
                schema = ACTIONS[canon]
                slot_desc = []
                for slot in schema.get("text", []):
                    if isinstance(slot, dict):
                        t = slot.get("t", "any")
                        lbl = slot.get("l", "")
                        slot_desc.append(f"- `{t}`" + (f"  _{lbl}_" if lbl else ""))
                body = (
                    f"### `{canon}`\n\n"
                    f"**id** `{schema['id']}`\n\n"
                    f"**signature** `{sig}`\n\n"
                    + ("\n".join(slot_desc) if slot_desc else "")
                )
                self._respond(mid, {
                    "contents": {"kind": "markdown", "value": body},
                    "range": rng,
                })
                return
            except KeyError:
                pass

        for candidate in (word, word.lower()):
            try:
                canon = resolve_event(candidate)
                ev = EVENTS[canon]
                plist = ev.get("params", [])
                body = (
                    f"### Event `{canon}`\n\n"
                    f"**id** `{ev['id']}`\n\n"
                    f"**params** {', '.join(plist) or 'none'}"
                )
                self._respond(mid, {
                    "contents": {"kind": "markdown", "value": body},
                    "range": rng,
                })
                return
            except KeyError:
                pass

        # Dotted path hover
        ds = ch
        de = ch
        while ds > 0 and (line[ds - 1].isalnum() or line[ds - 1] in "_."):
            ds -= 1
        while de < len(line) and (line[de].isalnum() or line[de] in "_."):
            de += 1
        dot_word = line[ds:de].strip(".")
        if "." in dot_word:
            gid = self._ui_paths.get(dot_word)
            if gid:
                self._respond(mid, {
                    "contents": {
                        "kind": "markdown",
                        "value": f"**UI path** `{dot_word}` → globalID `{gid}`",
                    },
                    "range": {"start": {"line": ln, "character": ds},
                              "end":   {"line": ln, "character": de}},
                })
                return

        self._respond(mid, None)

    # -- Document Symbols ----------------------------------------------------

    def _symbols(self, mid: Any) -> None:
        symbols: list[dict] = []
        lines = self._content.split("\n")
        n = len(lines)
        script_sym: dict | None = None

        for i, raw in enumerate(lines):
            s = raw.strip()

            m_sc = re.match(r'^script\s+(?:"([^"]+)"|(\S+))\s*:', s)
            if m_sc:
                name = m_sc.group(1) or m_sc.group(2)
                if script_sym is not None:
                    script_sym["range"]["end"] = {"line": i - 1, "character": 0}
                script_sym = {
                    "name": f'script "{name}"',
                    "kind": 2,
                    "range": {
                        "start": {"line": i, "character": 0},
                        "end":   {"line": n - 1,  "character": 0},
                    },
                    "selectionRange": {
                        "start": {"line": i, "character": 0},
                        "end":   {"line": i, "character": len(raw)},
                    },
                    "children": [],
                }
                symbols.append(script_sym)
                continue

            m_ev = re.match(r'^on\s+([a-zA-Z_][a-zA-Z0-9_]*)(\([^)]*\))?\s*[:{]?', s)
            if m_ev:
                label = f"on {m_ev.group(1)}{m_ev.group(2) or ''}"
                sym = {
                    "name": label, "kind": 12,
                    "range": {"start": {"line": i, "character": 0},
                              "end":   {"line": i, "character": len(raw)}},
                    "selectionRange": {"start": {"line": i, "character": 0},
                                       "end":   {"line": i, "character": len(raw)}},
                }
                (script_sym["children"] if script_sym else symbols).append(sym)
                continue

            m_fn = re.match(r'^fn\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(([^)]*)\)', s)
            if m_fn:
                sym = {
                    "name": f"fn {m_fn.group(1)}({m_fn.group(2)})", "kind": 12,
                    "range": {"start": {"line": i, "character": 0},
                              "end":   {"line": i, "character": len(raw)}},
                    "selectionRange": {"start": {"line": i, "character": 0},
                                       "end":   {"line": i, "character": len(raw)}},
                }
                (script_sym["children"] if script_sym else symbols).append(sym)

        self._respond(mid, symbols)

    # -- Main read loop ------------------------------------------------------

    def run(self) -> None:
        stdin = sys.stdin.buffer

        while True:
            # Read headers line by line until blank line
            headers: dict[str, str] = {}
            while True:
                line = stdin.readline()
                if not line:
                    return  # stdin closed
                line = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line == "":
                    break  # end of headers
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            cl = int(headers.get("content-length", "0"))
            if cl == 0:
                continue

            body = b""
            while len(body) < cl:
                chunk = stdin.read(cl - len(body))
                if not chunk:
                    return
                body += chunk

            try:
                self.handle(json.loads(body.decode("utf-8")))
            except Exception:
                pass  # Never crash the server on a bad message


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    args = _parse_args()
    CatpileLSP(taste_name=args.taste, default_scope=args.default_scope).run()

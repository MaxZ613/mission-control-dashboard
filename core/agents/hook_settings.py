"""Stage 3 A5: add and remove the dashboard's hook entries in a Claude Code settings.json, as TEXT edits.

Pure functions (text in, text out); tools/agents_hooks.py does the file work. The user's file is never re-serialised: the
dashboard's entries are spliced in (or cut out) at exact offsets, so every byte that isn't ours stays as it was, key order
included. After every edit the result is parsed again and compared with the expected structure; a mismatch is an error,
never a write. A file that is not valid JSON, or whose `hooks` (or an event under it) has an unexpected type or duplicate
keys, is refused, never "fixed".

Our entries are the hook objects whose `command` contains MARKER_PREFIX (the forwarder's marker argument).
"""

import json
import re
from dataclasses import dataclass, field

MARKER_PREFIX = "mc-dashboard-hook-"
EVENTS = ("SessionStart", "SessionEnd", "Notification", "Stop", "StopFailure", "SubagentStart", "SubagentStop",
          "PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest",
          "UserPromptSubmit")  # B4: an install from before B4 lacks it (agents_hooks status/check: "reinstall needed")
HOOK_TIMEOUT_S = 2
MAX_DEPTH = 64
_WS = " \t\r\n"
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


class SettingsError(Exception):
    """The file can't be edited safely. The message names the problem, never a value from the file."""


# --- a JSON scanner that keeps offsets ---------------------------------------------------------------------------------------
@dataclass
class Node:
    kind: str  # object | array | scalar
    start: int  # offset of the first character
    end: int  # offset just after the last character
    members: list = field(default_factory=list)  # object: [(key, member_start, value Node)]
    items: list = field(default_factory=list)  # array: [Node]
    duplicate_keys: bool = False

    def get(self, key):
        for name, _start, value in self.members:
            if name == key:
                return value
        return None


def _skip(text: str, i: int) -> int:
    while i < len(text) and text[i] in _WS:
        i += 1
    return i


def _value(text: str, i: int, depth: int) -> Node:
    if depth > MAX_DEPTH:
        raise SettingsError("the file is nested too deeply")
    if i >= len(text):
        raise SettingsError("the file is not valid JSON")
    ch = text[i]
    if ch == "{":
        node = Node("object", i, i)
        seen = set()
        i = _skip(text, i + 1)
        if i < len(text) and text[i] == "}":
            node.end = i + 1
            return node
        while True:
            if i >= len(text) or text[i] != '"':
                raise SettingsError("the file is not valid JSON")
            member_start = i
            key, i = json.decoder.scanstring(text, i + 1)
            i = _skip(text, i)
            if i >= len(text) or text[i] != ":":
                raise SettingsError("the file is not valid JSON")
            value = _value(text, _skip(text, i + 1), depth + 1)
            node.duplicate_keys |= key in seen
            seen.add(key)
            node.members.append((key, member_start, value))
            i = _skip(text, value.end)
            if i < len(text) and text[i] == ",":
                i = _skip(text, i + 1)
                continue
            if i < len(text) and text[i] == "}":
                node.end = i + 1
                return node
            raise SettingsError("the file is not valid JSON")
    if ch == "[":
        node = Node("array", i, i)
        i = _skip(text, i + 1)
        if i < len(text) and text[i] == "]":
            node.end = i + 1
            return node
        while True:
            item = _value(text, i, depth + 1)
            node.items.append(item)
            i = _skip(text, item.end)
            if i < len(text) and text[i] == ",":
                i = _skip(text, i + 1)
                continue
            if i < len(text) and text[i] == "]":
                node.end = i + 1
                return node
            raise SettingsError("the file is not valid JSON")
    if ch == '"':
        _, end = json.decoder.scanstring(text, i + 1)
        return Node("scalar", i, end)
    for literal in ("true", "false", "null"):
        if text.startswith(literal, i):
            return Node("scalar", i, i + len(literal))
    match = _NUMBER.match(text, i)
    if match:
        return Node("scalar", i, match.end())
    raise SettingsError("the file is not valid JSON")


def parse(text: str) -> tuple[Node, object]:
    """(offset tree, the parsed value). Raises SettingsError if the text is not one valid JSON object."""
    try:
        value = json.loads(text)
        root = _value(text, _skip(text, 0), 0)
    except (ValueError, RecursionError) as error:
        raise SettingsError("the file is not valid JSON") from error
    if _skip(text, root.end) != len(text):
        raise SettingsError("the file is not valid JSON")
    if root.kind != "object" or not isinstance(value, dict):
        raise SettingsError("the file is not a JSON object")
    return root, value


# --- what our entries look like -------------------------------------------------------------------------------------------------
def hook_entry(command: str) -> dict:
    return {"type": "command", "command": command, "timeout": HOOK_TIMEOUT_S, "async": True, "onFailure": "continue"}


# ours: "<python> -I -S <dir>/hooks/hook_forward.py mc-dashboard-hook-v<N> [--port <p>]", any version; a user's own command
# that only mentions the marker is not (review R5)
_OURS_RX = re.compile(r"\S+ -I -S \S+/hooks/hook_forward\.py " + re.escape(MARKER_PREFIX) + r"v[0-9]+(?: --port [0-9]+)?")


def is_ours(hook) -> bool:
    return isinstance(hook, dict) and hook.get("type") == "command" and isinstance(hook.get("command"), str) \
        and _OURS_RX.fullmatch(hook["command"]) is not None


def _no_duplicates(node: Node) -> bool:
    if node.duplicate_keys:
        return False
    children = [child for _name, _start, child in node.members] if node.kind == "object" else node.items
    return all(_no_duplicates(child) for child in children)


def _hooks_section(root: Node, value: dict):
    node = root.get("hooks")
    if root.duplicate_keys:
        raise SettingsError("the file has duplicate top-level keys")
    if node is None:
        return None, None
    if node.kind != "object" or not isinstance(value.get("hooks"), dict):
        raise SettingsError('"hooks" is not an object')
    if not _no_duplicates(node):
        raise SettingsError('"hooks" has duplicate keys')
    for name, _start, event in node.members:
        if name in EVENTS and event.kind != "array":
            raise SettingsError(f'"hooks.{name}" is not a list')
    return node, value["hooks"]


def installed_events(text: str) -> dict[str, list[str]]:
    """{event: [our commands]} for every event that holds at least one of our entries."""
    root, value = parse(_bom(text)[1])
    _node, hooks = _hooks_section(root, value)
    found: dict[str, list[str]] = {}
    for event, groups in (hooks or {}).items():
        for group in groups if isinstance(groups, list) else ():
            for hook in group.get("hooks", []) if isinstance(group, dict) and isinstance(group.get("hooks"), list) else ():
                if is_ours(hook):
                    found.setdefault(event, []).append(hook["command"])
    return found


# --- formatting ---------------------------------------------------------------------------------------------------------------
def _style(text: str) -> tuple[str, str]:
    newline = "\r\n" if "\r\n" in text else "\n"
    match = re.search(r"\n([ \t]+)\S", text)
    unit = match.group(1) if match else "  "
    if unit[0] == "\t":
        unit = "\t"
    elif len(unit) > 8:
        unit = "  "
    return newline, unit


def _line_indent(text: str, offset: int) -> str:
    start = text.rfind("\n", 0, offset) + 1
    return re.match(r"[ \t]*", text[start:offset]).group(0)


def _render(obj, base: str, unit: str, newline: str, multiline: bool) -> str:
    if not multiline:
        return json.dumps(obj, separators=(", ", ": "))
    return json.dumps(obj, indent=unit).replace("\n", newline + base)


def _insert(text: str, container: Node, element: str | None, member: tuple[str, object] | None, unit: str,
            newline: str) -> tuple[int, int, str]:
    """(start, end, replacement) that adds one element (array) or member (object) at the END of the container."""
    inner = text[container.start + 1:container.end - 1]
    multiline = "\n" in text[container.start:container.end] or not (container.members or container.items)
    closing_indent = _line_indent(text, container.end - 1) if "\n" in inner else _line_indent(text, container.start)
    base = closing_indent + unit
    if member is not None:
        rendered = json.dumps(member[0]) + ": " + _render(member[1], base, unit, newline, multiline)
    else:
        rendered = _render(element, base, unit, newline, multiline)
    children = container.members or container.items
    if not children:  # an empty container: replace its (whitespace-only) inside
        return container.start + 1, container.end - 1, newline + base + rendered + newline + closing_indent
    last_end = children[-1][2].end if container.kind == "object" else children[-1].end
    if multiline:
        return last_end, last_end, "," + newline + base + rendered
    return last_end, last_end, ", " + rendered


def _apply(text: str, edits: list[tuple[int, int, str]]) -> str:
    for start, end, replacement in sorted(edits, key=lambda e: e[0], reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


# --- install / uninstall ------------------------------------------------------------------------------------------------------
def _bom(text: str) -> tuple[str, str]:
    return ("﻿", text[1:]) if text.startswith("﻿") else ("", text)


def merge(text: str | None, command: str, events=EVENTS) -> str:
    """The settings text with our entry added under every event. Our older or different entries are removed first, and an
    already exact install is returned unchanged (idempotent). `text` None means there is no file yet. One insertion per
    pass, each verified against the expected structure."""
    group = {"hooks": [hook_entry(command)]}
    if text is None:
        return json.dumps({"hooks": {event: [group] for event in events}}, indent=2) + "\n"
    if installed_events(text) == {event: [command] for event in events} and _exact(text, command, events):
        return text
    bom, body = _bom(remove(text))
    for event in events:
        root, value = parse(body)
        node, _hooks = _hooks_section(root, value)
        newline, unit = _style(body)
        expected = json.loads(body)
        if node is None:
            edit = _insert(body, root, None, ("hooks", {event: [group]}), unit, newline)
            expected["hooks"] = {event: [group]}
        elif node.get(event) is not None:
            edit = _insert(body, node.get(event), group, None, unit, newline)
            expected["hooks"][event].append(group)
        else:
            edit = _insert(body, node, None, (event, [group]), unit, newline)
            expected["hooks"][event] = [group]
        body = _apply(body, [edit])
        _verify(body, expected)
    return bom + body


def _exact(text: str, command: str, events) -> bool:
    """True when every one of our hook objects is exactly hook_entry(command) and alone in its group."""
    root, value = parse(_bom(text)[1])
    _node, hooks = _hooks_section(root, value)
    for event in events:
        for group in (hooks or {}).get(event, []):
            hooks_list = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(hooks_list, list) and any(is_ours(h) for h in hooks_list):
                if group != {"hooks": [hook_entry(command)]}:
                    return False
    return True


def _removal(body: str, container: Node, index: int) -> tuple[int, int]:
    """The span to cut to remove child `index` from an array or object, with its comma."""
    children = container.members if container.kind == "object" else container.items

    def bounds(k):
        if container.kind == "object":
            return children[k][1], children[k][2].end
        return children[k].start, children[k].end

    start, end = bounds(index)
    if len(children) == 1:
        return container.start + 1, container.end - 1
    if index > 0:
        return bounds(index - 1)[1], end  # from the end of the previous child: its comma and our whitespace go
    return start, bounds(1)[0]  # the first child: up to the next child


def remove(text: str) -> str:
    """The settings text without any of our hook entries. Groups we emptied go, event lists we emptied go, and `hooks`
    goes if we emptied it. Everything else is left byte for byte."""
    bom, body = _bom(text)
    emptied_events, removed_member = set(), False
    while True:
        root, value = parse(body)
        node, hooks = _hooks_section(root, value)
        if node is None:
            break
        cut = None
        for name, _start, event_node in node.members:
            if event_node.kind != "array":
                continue
            for gi, group_node in enumerate(event_node.items):
                group = hooks[name][gi]
                if not (isinstance(group, dict) and isinstance(group.get("hooks"), list)):
                    continue
                inner = group_node.get("hooks")
                ours = [hi for hi, hook in enumerate(group["hooks"]) if is_ours(hook)]
                if not ours:
                    continue
                if len(ours) == len(group["hooks"]) and set(group) == {"hooks"} | ({"matcher"} if "matcher" in group else set()):
                    cut = _removal(body, event_node, gi)  # the whole group was ours
                    expected = json.loads(body)
                    del expected["hooks"][name][gi]
                    if not expected["hooks"][name]:
                        emptied_events.add(name)
                else:  # our hook inside the user's own group: only our hook object goes
                    cut = _removal(body, inner, ours[0])
                    expected = json.loads(body)
                    del expected["hooks"][name][gi]["hooks"][ours[0]]
                break
            if cut:
                break
        if cut is None:
            # then the event lists we emptied, then "hooks" itself if we emptied it
            for mi, (name, _start, event_node) in enumerate(node.members):
                if name in emptied_events and event_node.kind == "array" and not event_node.items:
                    cut = _removal(body, node, mi)
                    expected = json.loads(body)
                    del expected["hooks"][name]
                    emptied_events.discard(name)
                    removed_member = True
                    break
        if cut is None and removed_member and not node.members:
            index = [k for k, (name, _s, _v) in enumerate(root.members) if name == "hooks"][0]
            cut = _removal(body, root, index)
            expected = json.loads(body)
            del expected["hooks"]
            removed_member = False
        if cut is None:
            break
        new_body = body[:cut[0]] + body[cut[1]:]
        _verify(new_body, expected)
        body = new_body
    return bom + body


def _verify(text: str, expected) -> None:
    try:
        got = json.loads(text)
    except ValueError as error:
        raise SettingsError("internal error: the edit did not produce valid JSON") from error
    if json.dumps(got) != json.dumps(expected):  # order-sensitive: key order must be kept too
        raise SettingsError("internal error: the edit changed more than the dashboard's entries")

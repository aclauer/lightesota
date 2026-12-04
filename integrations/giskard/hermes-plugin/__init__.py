"""Narrow, fail-closed Slack lighting tools. No model-controlled identity or URLs."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import math
import os
import re
import threading
import time
from typing import Any
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, HTTPRedirectHandler, ProxyHandler, build_opener

TOOLS = ("lighting_state", "lighting_apply", "lighting_stop", "lighting_request")
MAX_BODY = 65536
CHANNEL_ID_RE = re.compile(r"C[A-Z0-9]{2,31}")
CHANNEL_INFO_TTL = 600.0


def denied(message="Lighting request refused: trusted Slack context or authorization is unavailable."):
    return json.dumps({"ok": False, "error": message, "physicalOutputVerified": False})


def clean(value):
    """Never expose authorization material through model-visible tool results."""
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()
                if k.lower() not in {"leaseid", "token", "authorization", "secret"}}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, base_url, token):
        parsed = urlsplit(base_url)
        port = parsed.port  # Also validates malformed ports.
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment or port == 0
                or not isinstance(token, str) or len(token) < 32
                or any(c.isspace() for c in token)):
            raise ValueError("A fixed HTTPS origin and dedicated token are required")
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._opener = build_opener(ProxyHandler({}), NoRedirect())

    def post(self, path, body):
        if path not in {"state", "lease", "apply", "stop"}:
            raise ValueError("Unsupported lighting route")
        data = json.dumps(body, allow_nan=False, ensure_ascii=False).encode()
        if len(data) > 8192:
            raise ValueError("Lighting request too large")
        request = Request(self.base_url + "/api/integrations/giskard/" + path, data=data,
                          headers={"Authorization": "Bearer " + self._token,
                                   "Content-Type": "application/json"}, method="POST")
        try:
            with self._opener.open(request, timeout=8) as response:
                raw = response.read(MAX_BODY + 1)
                if len(raw) > MAX_BODY:
                    raise ValueError("Lighting response too large")
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise ValueError("Invalid lighting response")
                return result
        except Exception:
            # Do not include URLs, headers, upstream bodies, or secret-bearing exceptions.
            raise RuntimeError("Lighting service unavailable or request refused") from None


@dataclass(frozen=True)
class Identity:
    teamId: str
    channelId: str
    userId: str
    turnId: str

    def body(self):
        return dict(teamId=self.teamId, channelId=self.channelId,
                    userId=self.userId, turnId=self.turnId)


@dataclass
class Turn:
    lease: str | None
    expires: float
    runtime: tuple[str, str]
    used: bool = False


def session_value(name, default=""):
    from gateway.session_context import get_session_env
    return get_session_env(name, default)


def fresh_slack_message(message, now):
    """Validate trusted Slack event ts, preserving its exact token for the identity hash."""
    if not isinstance(message, str) or re.fullmatch(r"[0-9]{10}\.[0-9]{6}", message) is None:
        return False
    if type(now) not in (int, float) or (type(now) is float and not math.isfinite(now)):
        return False
    timestamp_us = int(message[:10]) * 1_000_000 + int(message[11:])
    # Compare to the exact represented wall time without rounding either boundary.
    numerator, denominator = now.as_integer_ratio()
    age = numerator * 1_000_000 - timestamp_us * denominator
    return -30_000_000 * denominator <= age <= 120_000_000 * denominator


def valid_command(command):
    if not isinstance(command, dict):
        return False
    kind = command.get("kind")
    allowed = {
        "set_lights": {"kind", "fixtureIds", "brightness", "color"},
        "wash_mode": {"kind", "fixtureIds", "mode", "sensitivity"},
        "quick_look": {"kind", "fixtureIds", "lookId"},
    }
    if kind not in allowed or set(command) - allowed[kind]:
        return False
    ids = command.get("fixtureIds")
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 64
            or any(not isinstance(x, str) or not 1 <= len(x) <= 128 for x in ids)
            or len(set(ids)) != len(ids)):
        return False
    if kind == "set_lights":
        n = command.get("brightness")
        return (isinstance(n, (int, float)) and not isinstance(n, bool) and 0 <= n <= 100
                and ("color" not in command or bool(re.fullmatch(r"#[0-9a-fA-F]{6}", str(command["color"])))))
    if kind == "wash_mode":
        n = command.get("sensitivity", 255)
        return command.get("mode") in {"off", "normal", "music6", "music32"} and type(n) is int and 11 <= n <= 255
    return command.get("lookId") in {"warm-arrival", "cyan-magenta", "calm-blue"}


class EventReceipts:
    """Persist only event hashes, before requesting authority; never tokens or leases."""
    def __init__(self, connect):
        self.connect = connect

    def claim(self, event_id):
        db = self.connect()
        try:
            db.execute("CREATE TABLE IF NOT EXISTS lighting_events (event_id TEXT PRIMARY KEY)")
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM lighting_events WHERE event_id = ?", (event_id,)).fetchone():
                    return False
                if db.execute("SELECT COUNT(*) FROM lighting_events").fetchone()[0] >= 100000:
                    return False  # Fail closed; never evict replay protection automatically.
                db.execute("INSERT INTO lighting_events (event_id) VALUES (?)", (event_id,))
            return True
        finally:
            db.close()


def persistent_receipt(event_id):
    # Resolve the active profile lazily. Disabled/foreign contexts never create files.
    from plugins.plugin_storage import plugin_db
    return EventReceipts(lambda: plugin_db("lightesota", "events.db")).claim(event_id)


def parse_channels(raw) -> tuple[bool, bool, frozenset[str]]:
    """Parse LIGHTESOTA_GISKARD_CHANNEL_ID into (valid, wildcard, allowlist)."""
    if not isinstance(raw, str):
        return (False, False, frozenset())
    if raw.strip() == "*":
        return (True, True, frozenset())
    parts = [x.strip() for x in raw.split(",")]
    if not parts or len(parts) > 100 or not all(CHANNEL_ID_RE.fullmatch(x) for x in parts):
        return (False, False, frozenset())
    return (True, False, frozenset(parts))


def slack_bot_token() -> str:
    try:
        from agent.secret_scope import get_secret
    except ImportError:
        val = os.environ.get("SLACK_BOT_TOKEN", "")
        return val if isinstance(val, str) else ""
    try:
        val = get_secret("SLACK_BOT_TOKEN", "")
    except Exception:
        return ""
    return val if isinstance(val, str) else ""


def is_internal_slack_channel(info: Any, expected_channel_id: str | None = None) -> bool:
    if not isinstance(info, dict) or info.get("ok") is not True:
        return False
    channel = info.get("channel")
    if not isinstance(channel, dict):
        return False
    if expected_channel_id is not None and channel.get("id") not in (None, expected_channel_id):
        return False
    if not (channel.get("is_channel") is True or channel.get("is_group") is True):
        return False
    for flag in ("is_ext_shared", "is_shared", "is_pending_ext_shared", "is_im", "is_mpim"):
        if flag in channel and channel.get(flag) is not False:
            return False
    return True


def fetch_slack_channel_info(channel_id: str, *, token_provider=slack_bot_token, opener=None) -> dict[str, Any] | None:
    if not isinstance(channel_id, str) or CHANNEL_ID_RE.fullmatch(channel_id) is None:
        return None
    token = token_provider()
    if not isinstance(token, str) or not token or any(c.isspace() for c in token):
        return None
    url = "https://slack.com/api/conversations.info?" + urlencode({"channel": channel_id})
    request = Request(url, headers={"Authorization": "Bearer " + token}, method="GET")
    active_opener = opener if opener is not None else build_opener(ProxyHandler({}), NoRedirect())
    try:
        with active_opener.open(request, timeout=5) as response:
            raw = response.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                return None
            result = json.loads(raw)
            return result if isinstance(result, dict) else None
    except Exception:
        return None


class LightingBridge:
    def __init__(self, config, *, session_env=session_value, client=None, clock=time.monotonic,
                 wall_clock=time.time, claim_event=persistent_receipt,
                 channel_info_lookup=None, slack_opener=None, slack_token_provider=slack_bot_token):
        self.session_env, self.clock, self.wall_clock = session_env, clock, wall_clock
        self.claim_event = claim_event
        self.enabled = config.get("LIGHTESOTA_GISKARD_ENABLED") == "1"
        self.team = config.get("LIGHTESOTA_GISKARD_TEAM_ID", "")
        self.channel = config.get("LIGHTESOTA_GISKARD_CHANNEL_ID", "")
        channel_valid, self.channel_wildcard, self.channels = parse_channels(self.channel)
        raw_relay_channel = config.get("LIGHTESOTA_GISKARD_RELAY_CHANNEL_ID", "")
        self.relay_channel = raw_relay_channel.strip() if isinstance(raw_relay_channel, str) else ""
        relay_channel_valid = (
            isinstance(raw_relay_channel, str)
            and (self.relay_channel == "" or CHANNEL_ID_RE.fullmatch(self.relay_channel) is not None)
        )
        self.users = frozenset(x.strip() for x in config.get("LIGHTESOTA_GISKARD_USER_IDS", "").split(",") if x.strip())
        self.enabled = bool(self.enabled and isinstance(self.team, str)
                            and re.fullmatch(r"T[A-Z0-9]{2,31}", self.team)
                            and channel_valid and relay_channel_valid and self.users
                            and all(re.fullmatch(r"[UW][A-Z0-9]{2,31}", x) for x in self.users))
        self.client = client
        if self.client is None and self.enabled:
            try:
                self.client = Client(config.get("LIGHTESOTA_GISKARD_BASE_URL", ""),
                                     config.get("LIGHTESOTA_GISKARD_TOKEN", ""))
            except ValueError:
                self.enabled = False
        self._channel_info_lookup = channel_info_lookup
        self._slack_token_provider = slack_token_provider
        self._slack_opener = slack_opener if slack_opener is not None else build_opener(ProxyHandler({}), NoRedirect())
        self._channel_cache: dict[str, tuple[bool, float]] = {}
        self._turns: dict[Identity, Turn] = {}
        self._lock = threading.Lock()
        self._context: ContextVar[tuple[Identity, tuple[str, str]] | None] = ContextVar("lightesota_trusted_tool_context", default=None)

    def _is_internal_channel(self, chat_id: str) -> bool:
        now = self.clock()
        with self._lock:
            cached = self._channel_cache.get(chat_id)
            if cached is not None and cached[1] > now:
                return cached[0]
        if self._channel_info_lookup is not None:
            try:
                info = self._channel_info_lookup(chat_id)
            except Exception:
                return False
        else:
            info = fetch_slack_channel_info(chat_id, token_provider=self._slack_token_provider, opener=self._slack_opener)
        if not isinstance(info, dict) or info.get("ok") is not True:
            return False
        allowed = is_internal_slack_channel(info, chat_id)
        with self._lock:
            if len(self._channel_cache) >= 1024:
                self._channel_cache = {k: v for k, v in self._channel_cache.items() if v[1] > now}
            if len(self._channel_cache) < 1024:
                self._channel_cache[chat_id] = (allowed, now + CHANNEL_INFO_TTL)
        return allowed

    def identity(self, metadata):
        if not self.enabled or self.client is None:
            return None
        get = self.session_env
        chat_id = get("HERMES_SESSION_CHAT_ID")
        user_id = get("HERMES_SESSION_USER_ID")
        if (get("HERMES_SESSION_PLATFORM") != "slack"
                or get("HERMES_CRON_SESSION")
                or get("HERMES_SESSION_CHAT_TYPE") not in {"group", "channel", "thread"}
                or get("HERMES_SESSION_SCOPE_ID") != self.team
                or not isinstance(chat_id, str)
                or CHANNEL_ID_RE.fullmatch(chat_id) is None
                or user_id not in self.users):
            return None
        if not self.channel_wildcard and chat_id not in self.channels:
            return None
        session = get("HERMES_SESSION_ID")
        message = get("HERMES_SESSION_MESSAGE_ID")
        turn = metadata.get("turn_id")
        if (not session or not isinstance(turn, str) or not turn
                or metadata.get("session_id") != session
                or not fresh_slack_message(message, self.wall_clock())):
            return None
        if self.channel_wildcard and not self._is_internal_channel(chat_id):
            return None
        # A Slack message is stable across gateway retries/restarts; Hermes session
        # and turn IDs are not. Runtime correlation is checked separately below.
        digest = hashlib.sha256(json.dumps([self.team, chat_id, user_id, message]).encode()).hexdigest()
        outbound_channel = self.relay_channel or chat_id
        return Identity(self.team, outbound_channel, user_id, digest)

    def before_llm(self, **metadata):
        try:
            identity = self.identity(metadata)
            if identity is None or self.client is None:
                return None
            with self._lock:
                if identity in self._turns:
                    return None
                now = self.clock()
                # Expired entries cannot authorize an old tool. Backend also refuses renewal.
                self._turns = {k: v for k, v in self._turns.items() if v.expires + 600 > now}
                if len(self._turns) >= 2048:
                    return None
                record = Turn(None, now + 120, (metadata["session_id"], metadata["turn_id"]))
                self._turns[identity] = record  # Failure is remembered; retries cannot renew.
            if not self.claim_event(identity.turnId):
                return None
            result = self.client.post("lease", {"identity": identity.body()})
            lease = result.get("leaseId")
            if isinstance(lease, str) and lease and len(lease) <= 256:
                with self._lock:
                    record.lease = lease
        except Exception:
            # Hooks are fail-open in Hermes; handlers below are independently fail-closed.
            pass
        return None  # Do not modify model settings or request kwargs.

    def around_tool(self, **metadata):
        name = metadata.get("tool_name")
        if name not in TOOLS:
            return metadata["next_call"](metadata["args"])
        try:
            identity = self.identity(metadata)
        except Exception:
            return denied()
        if identity is None:
            return denied("Lighting request requires fresh authorized Slack context. Ask again in a new Slack message.")
        token = self._context.set((identity, (metadata["session_id"], metadata["turn_id"])))
        try:
            return metadata["next_call"](metadata["args"])
        finally:
            self._context.reset(token)

    def handle(self, name, args):
        context = self._context.get()
        if context is None or not self.enabled or self.client is None or name not in TOOLS:
            return denied()
        identity, runtime = context
        if not isinstance(args, dict):
            return denied("Invalid lighting arguments")
        route = name.removeprefix("lighting_")
        body: dict[str, Any] = {"identity": identity.body()}
        if route in {"apply", "request"}:
            if route == "request":
                prompt = args.get("prompt")
                try:
                    valid = isinstance(prompt, str) and bool(prompt.strip()) and len(prompt.encode("utf-8")) <= 4096
                except UnicodeError:
                    valid = False
                if set(args) != {"prompt"} or not valid:
                    return denied("Give a nonempty lighting prompt of at most 4096 UTF-8 bytes")
                command = {"kind": "agent_request", "prompt": prompt}
                route = "apply"
            else:
                if set(args) != {"command"} or not valid_command(args["command"]):
                    return denied("Only bounded ordinary-light commands are supported")
                command = args["command"]
            with self._lock:
                record = self._turns.get(identity)
                if (record is None or record.runtime != runtime or record.used
                        or record.lease is None or self.clock() >= record.expires):
                    return denied("This turn has no fresh lighting authority. Ask again in a new Slack message.")
                record.used = True  # One attempt, including timeout/unknown outcome; never retry.
                body.update(leaseId=record.lease, command=command)
        elif route == "state":
            if set(args) - {"requestId"} or ("requestId" in args and (not isinstance(args["requestId"], str) or re.fullmatch(r"[A-Za-z0-9_-]{24}", args["requestId"], flags=re.ASCII) is None)):
                return denied("Give only the lighting request ID, or no arguments for latest owned status")
            body.update(args)
        elif args:
            return denied("This lighting tool takes no arguments")
        elif route == "stop":
            with self._lock:
                record = self._turns.get(identity)
                if record is not None:
                    record.used = True
        try:
            return json.dumps(clean(self.client.post(route, body)), allow_nan=False)
        except Exception:
            return denied("Lighting service unavailable or request refused; physical output is not verified. Do not retry the same change.")


def register(ctx):
    bridge = LightingBridge(os.environ)
    ctx.register_middleware("llm_request", bridge.before_llm)
    ctx.register_middleware("tool_execution", bridge.around_tool)
    empty = {"type": "object", "properties": {}, "additionalProperties": False}
    ids = {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 64, "uniqueItems": True}
    commands = []
    for kind, fields, required in [
        ("set_lights", {"brightness": {"type": "number", "minimum": 0, "maximum": 100},
                        "color": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"}}, ["brightness"]),
        ("wash_mode", {"mode": {"type": "string", "enum": ["off", "normal", "music6", "music32"]},
                       "sensitivity": {"type": "integer", "minimum": 11, "maximum": 255}}, ["mode"]),
        ("quick_look", {"lookId": {"type": "string", "enum": ["warm-arrival", "cyan-magenta", "calm-blue"]}}, ["lookId"]),
    ]:
        commands.append({"type": "object", "properties": {"kind": {"const": kind}, "fixtureIds": ids, **fields},
                         "required": ["kind", "fixtureIds", *required], "additionalProperties": False})
    specs = [
        ("lighting_state", "Read commanded state and your lighting request's progress/completion. Optional requestId must come from lighting_request, never a conversation ID. Without it, returns your latest request in this Slack context. Unknown is not a failed-before-effect result; never resubmit. After acceptance check at most twice this turn; if still running report that honestly and read status on a fresh Slack message. Not physical feedback.",
         {"type": "object", "properties": {"requestId": {"type": "string", "pattern": "^[A-Za-z0-9_-]{24}$"}}, "additionalProperties": False}),
        ("lighting_request", "Send a creative/natural-language lighting request to Lightesota's existing lighting designer, e.g. make the lights shift left to right. No fixture or preset IDs needed. May create new patterns and explicitly Start ordinary lights, or control already manually armed lasers with typed safe presets; never arms lasers, authorizes Follow, lifts blackout/release, or controls haze. One attempt per fresh Slack message, shared with lighting_apply. Accepted/running is NOT completed or physical confirmation. Read lighting_state for progress; never retry an unknown submission.",
         {"type": "object", "properties": {"prompt": {"type": "string", "minLength": 1, "maxLength": 4096}}, "required": ["prompt"], "additionalProperties": False}),
        ("lighting_apply", "Apply one requested ordinary-light batch this turn. Read state for target IDs. No lasers, haze, strobe, schedules or code. Never retry an uncertain result.",
         {"type": "object", "properties": {"command": {"oneOf": commands}}, "required": ["command"], "additionalProperties": False}),
        ("lighting_stop", "Stop Lightesota output and disarm its effects immediately. No claim about an independent Home Assistant sender or physical feedback.", empty),
    ]
    for name, description, parameters in specs:
        def handler(args, _name=name, **kwargs):
            return bridge.handle(_name, args)
        ctx.register_tool(name=name, toolset="lightesota", description=description,
                          schema={"name": name, "description": description, "parameters": parameters},
                          handler=handler)

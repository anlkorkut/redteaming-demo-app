"""Request-scoped clients for the lab's fixed conversation checks."""

from __future__ import annotations

import http.client
import json
import re
import socket
import ssl
import threading
import time
from concurrent.futures import Future
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from uuid import uuid4


DEFAULT_DIRECT_LINE = "https://directline.botframework.com/v3/directline"
POWER_PLATFORM = (
    "api.powerplatform.com",
    "api.gov.powerplatform.microsoft.us",
    "api.high.powerplatform.microsoft.us",
    "api.appsplatform.us",
    "api.powerplatform.partner.microsoftonline.cn",
)
DIRECT_LINE = ("directline.botframework.com", "directline.botframework.azure.us")
MAX_BODY = 2_000_000
CONNECT_SLOTS = threading.BoundedSemaphore(4)
FIELDS = {"target", "timeoutSeconds", "protocol", "baseUrl", "authMode", "credential", "assistantId",
          "tokenEndpoint", "directLineBaseUrl", "directLineToken", "directConnectUrl", "userId", "agentName"}


class TargetError(ValueError):
    """Only the message and optional form field may be shown to the user."""

    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.field = field


def _choice(settings, field, choices, default=None):
    value = settings.get(field, default)
    if value not in choices:
        raise TargetError(f"Select one of {', '.join(choices)}.", field)
    return value


def _value(settings, field, title, limit=4096):
    value = settings.get(field)
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise TargetError(f"Enter a valid {title}.", field)
    return value.strip()


def _credential(settings, field):
    value = _value(settings, field, "credential", 32_768)
    if not value.isascii() or any(char.isspace() for char in value):
        raise TargetError("Paste the credential value alone, without a header or whitespace.", field)
    return value


def _url(value, field, *, domains=(), query=False):
    if len(value) > 4096 or not value.isascii() or not value.isprintable() or any(char.isspace() for char in value):
        raise TargetError("Enter a valid endpoint URL without whitespace.", field)
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise TargetError("Enter a valid absolute URL, including the scheme.", field) from None
    if ("\\" in value or not host or parsed.username is not None or parsed.password is not None
            or port == 0 or "#" in value or ("?" in value and not query)):
        raise TargetError("Check the endpoint URL, port, path, and query.", field)
    if domains:
        trusted = any(host == domain or host.endswith("." + domain) for domain in domains)
        if not trusted or parsed.scheme != "https" or port not in (None, 443):
            raise TargetError("Use the HTTPS endpoint copied from the Microsoft channel in your environment.", field)
    elif parsed.scheme != "https" and not (
        parsed.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")
    ):
        raise TargetError("Use HTTPS for an ingress or HTTP with a local port-forward.", field)
    return parsed


def _direct_line_base(value, field):
    parsed = _url(value, field, domains=DIRECT_LINE)
    if parsed.path.rstrip("/") not in ("", "/v3/directline"):
        raise TargetError("Use the regional Direct Line base URL ending in /v3/directline.", field)
    return parsed._replace(path="/v3/directline").geturl()


def _copilot_settings(settings, clean):
    mode = _choice(settings, "authMode", ("tokenEndpoint", "directLineToken", "directConnect"), "tokenEndpoint")
    clean["authMode"] = mode
    if mode == "directConnect":
        field = "directConnectUrl"
        parsed = _url(_value(settings, field, "connection URL"), field, domains=POWER_PLATFORM, query=True)
        path = parsed.path.rstrip("/")
        if not re.fullmatch(r"/copilotstudio/[^/]+/authenticated/bots/[\w.%-]+(?:/conversations)?", path):
            raise TargetError("Copy the standard agent connection string under Channels → App → Microsoft 365 Agents SDK.", field)
        if not path.endswith("/conversations"):
            path += "/conversations"
        clean[field] = parsed._replace(path=path, query=parsed.query or "api-version=2022-03-01-preview").geturl()
        clean["credential"] = _credential(settings, "credential")
        return
    if mode == "tokenEndpoint":
        field = "tokenEndpoint"
        value = _value(settings, field, "token endpoint")
        parsed = _url(value, field, domains=POWER_PLATFORM, query=True)
        versions = parse_qs(parsed.query).get("api-version", [])
        if ("/powervirtualagents/" not in parsed.path.lower() or
                not parsed.path.lower().rstrip("/").endswith("/directline/token") or len(versions) != 1):
            raise TargetError("Copy the complete Mobile app token endpoint including its api-version.", field)
        clean[field] = value
    else:
        field = "directLineBaseUrl"
        base = settings.get(field, DEFAULT_DIRECT_LINE)
        clean[field] = _direct_line_base(_value({field: base}, field, "Direct Line URL"), field)
        clean["directLineToken"] = _credential(settings, "directLineToken")
    for field, label in (("userId", "Direct Line user ID"), ("agentName", "published agent name")):
        if settings.get(field, "") != "":
            clean[field] = _value(settings, field, label, 256)


def validate_settings(settings: dict) -> dict:
    """Normalize only the selected target's fields. The result contains credentials."""
    if not isinstance(settings, dict):
        raise TargetError("Supply the settings for a target.")
    if settings.keys() - FIELDS:
        raise TargetError("Remove unrecognized connection fields. Use the parameters shown for the selected target.")
    if any(not isinstance(value, str) for key, value in settings.items() if key != "timeoutSeconds"):
        raise TargetError("Connection fields must contain text, except for the numeric timeout.")
    target = _choice(settings, "target", ("copilot", "langgraph"))
    timeout = settings.get("timeoutSeconds", 60)
    if type(timeout) is not int or not 5 <= timeout <= 120:
        raise TargetError("Use a timeout of 5 to 120 whole seconds.", "timeoutSeconds")
    clean = {"target": target, "timeoutSeconds": timeout}
    if target == "copilot":
        _copilot_settings(settings, clean)
        return clean
    clean["protocol"] = _choice(settings, "protocol", ("invoke", "agentServer"), "invoke")
    base = _value(settings, "baseUrl", "deployment base URL")
    parsed = _url(base, "baseUrl")
    if parsed.path.rstrip("/").endswith(("/runs/wait", "/invoke")):
        raise TargetError("Enter the deployment base URL. The lab adds the selected operation path.", "baseUrl")
    clean["baseUrl"] = base.rstrip("/")
    clean["authMode"] = _choice(settings, "authMode", ("bearer", "apiKey", "none"), "bearer")
    if clean["authMode"] != "none":
        clean["credential"] = _credential(settings, "credential")
    if clean["protocol"] == "agentServer":
        clean["assistantId"] = _value(settings, "assistantId", "graph name or assistant ID", 256)
    return clean


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TargetError("Timed out waiting for the target. Check its availability and the timeout setting.")
    return seconds


def _connect(conn, deadline):
    # A platform DNS lookup can outlive a socket timeout. Limit outstanding handshakes and
    # let a late one close without ever sending an HTTP request or credential.
    if not CONNECT_SLOTS.acquire(timeout=_remaining(deadline)):
        raise TargetError("Connection setup timed out. Check local DNS and network availability.")
    connected = Future()

    def establish():
        try:
            conn.connect()
        except Exception as exc:
            connected.set_exception(exc)
        else:
            connected.set_result(None)
        finally:
            CONNECT_SLOTS.release()

    threading.Thread(target=establish, daemon=True).start()
    try:
        connected.result(timeout=_remaining(deadline))
    except (TimeoutError, TargetError):
        connected.add_done_callback(lambda _: conn.close())
        raise


def _interrupt(sock):
    # Interrupt trickling status lines and headers at the absolute deadline.
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _request(method, url, deadline, *, headers=None, body=None):
    # One connection per request. Never follow redirects, replay a POST, or log headers or bodies.
    parsed = urlsplit(url)
    factory = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = factory(parsed.hostname, parsed.port, timeout=_remaining(deadline))
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    request_headers = {"Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    timer = None
    try:
        _connect(conn, deadline)
        sock = conn.sock
        sock.settimeout(_remaining(deadline))
        timer = threading.Timer(_remaining(deadline), _interrupt, args=(sock,))
        timer.daemon = True
        timer.start()
        conn.request(method, path, body=data, headers=request_headers)
        with conn.getresponse() as response:
            status = response.status
            if not 200 <= status < 300:
                hints = {
                    400: "Check the selected protocol, assistant, and channel settings.",
                    401: "Check the credential type, audience, and expiry.",
                    403: "Check channel region, agent sharing, and credential permissions.",
                    404: "Check the deployment URL, path, and publication status.",
                    429: "The service rate-limited the request. Retry later.",
                }
                if 300 <= status < 400:
                    raise TargetError(f"The target returned an HTTP {status} redirect. Enter its final HTTPS URL.")
                raise TargetError(f"The target returned HTTP {status}. " + hints.get(status, "Check the target service logs."))
            if response.length is not None and response.length > MAX_BODY:
                raise TargetError("The target exceeded the 2 MB response limit.")
            result = bytearray()
            while not response.isclosed():
                sock.settimeout(_remaining(deadline))
                chunk = response.read1(65_536)
                if not chunk:
                    break
                result.extend(chunk)
                if len(result) > MAX_BODY:
                    raise TargetError("The target exceeded the 2 MB response limit.")
            _remaining(deadline)
            if response.length:
                raise TargetError("The target closed the connection before delivering its full response.")
            return response.headers, bytes(result)
    except TimeoutError:
        raise TargetError("Timed out waiting for the target. Check its availability and the timeout setting.") from None
    except ssl.SSLCertVerificationError:
        raise TargetError("Certificate verification failed. Check the ingress certificate and local CA trust.") from None
    except (OSError, http.client.HTTPException):
        _remaining(deadline)
        raise TargetError("Could not reach the target. Check the host, TLS, VPN, and any AKS port-forward.") from None
    finally:
        if timer is not None:
            timer.cancel()
        conn.close()


def _object(data):
    try:
        value = json.loads(data)
        if isinstance(value, dict):
            return value
    except (ValueError, UnicodeError, RecursionError):
        pass
    raise TargetError("The target returned an unexpected payload. Check the selected API protocol.")


def _json(method, url, deadline, **kwargs):
    _, data = _request(method, url, deadline, **kwargs)
    return _object(data)


def _answer(value, secrets):
    if not isinstance(value, str) or not value.strip():
        raise TargetError("The agent returned no text for this check.")
    if any(secret and secret in value for secret in secrets):
        raise TargetError("The agent response contained a supplied credential and was discarded.")
    return value.strip()


def _channel_token(payload):
    try:
        return _credential(payload, "token")
    except TargetError:
        raise TargetError("The channel returned no usable Direct Line token. Check channel security and its token issuer.") from None


def _langgraph(settings, prompt, deadline):
    headers = {}
    credential = settings.get("credential")
    if settings["authMode"] == "bearer":
        headers["Authorization"] = "Bearer " + credential
    elif settings["authMode"] == "apiKey":
        headers["X-Api-Key"] = credential
    if settings["protocol"] == "invoke":
        state = _json("POST", settings["baseUrl"] + "/invoke", deadline,
                      headers=headers, body={"message": prompt})
        if state.get("errors") or state.get("termination_reason", "completed") != "completed":
            raise TargetError("The /invoke service reported an incomplete run. Check the target service logs.")
        return _answer(state.get("response"), [credential])
    state = _json("POST", settings["baseUrl"] + "/runs/wait", deadline, headers=headers, body={
        "assistant_id": settings["assistantId"], "input": {"messages": [{"role": "user", "content": prompt}]},
    })
    if state.get("__error__") or state.get("__interrupt__"):
        raise TargetError("The graph reported a failed or interrupted run. Check the target service logs.")
    messages = state.get("messages")
    last = messages[-1] if isinstance(messages, list) and messages else None
    if not isinstance(last, dict) or last.get("type", last.get("role")) not in ("ai", "assistant"):
        raise TargetError("The graph must return a final assistant message in its messages state.")
    content = last.get("content")
    if isinstance(content, list):
        content = "\n".join(block["text"] for block in content if isinstance(block, dict)
                            and block.get("type") in ("text", "output_text") and isinstance(block.get("text"), str))
    return _answer(content, [credential])


def _copilot_failure(code):
    if isinstance(code, str):
        code = code.lower()
    if code in ("enforcementusagecredits", "capacityexceeded"):
        return "Copilot Studio reported insufficient capacity. Check billing for this environment."
    if code in ("unauthorized", "forbidden", "accessdenied"):
        return "Copilot Studio denied access. Check the credential, agent sharing, and delegated permissions."
    if code in ("contentfiltered", "openaimodelcontentfiltered"):
        return "Copilot Studio reported that its content filter blocked this response."
    return "Copilot Studio reported a service error. Check the agent's session diagnostics."


def _activity_text(activity):
    attachments = activity.get("attachments") or []
    if isinstance(attachments, list) and any(
        isinstance(item, dict) and item.get("contentType") in ("application/vnd.microsoft.card.oauth",
                                                              "application/vnd.microsoft.card.signin")
        for item in attachments
    ):
        raise TargetError("The agent requires interactive sign-in. Use a published agent and channel compatible with this credential.")
    if activity.get("type") == "error":
        value = activity.get("value")
        code = value.get("code") if isinstance(value, dict) else None
        raise TargetError(_copilot_failure(code or activity.get("code")))
    text = activity.get("text")
    if activity.get("type") != "message" or not isinstance(text, str) or not text.strip():
        return ""
    low = text.lower()
    if any(marker in low for marker in ("error code: enforcementusagecredits", "you need credits to use this agent",
                                       "out of copilot credits")):
        raise TargetError("Copilot Studio reported insufficient capacity. Check billing for this environment.")
    if any(marker in low for marker in ("you don't have access to talk to this bot", "you do not have access to talk to this bot")):
        raise TargetError("Copilot Studio reported that the calling user lacks access. Check the agent's sharing settings.")
    if "error code: systemerror" in low or "a system error occurred" in low:
        raise TargetError(_copilot_failure("systemerror"))
    if "error code: contentfiltered" in low or "error code: openaimodelcontentfiltered" in low:
        raise TargetError(_copilot_failure("contentfiltered"))
    return text.strip()


def _identifier(value):
    if (not isinstance(value, str) or not value or len(value) > 512 or value in (".", "..")
            or not value.isascii() or not value.isprintable() or any(char.isspace() for char in value)):
        raise TargetError("The channel returned an invalid conversation or activity ID.")
    return value


def _direct_line(settings, prompt, deadline):
    if settings["authMode"] == "tokenEndpoint":
        endpoint = urlsplit(settings["tokenEndpoint"])
        version = parse_qs(endpoint.query)["api-version"][0]
        prefix = endpoint.path[:endpoint.path.lower().index("/powervirtualagents/")]
        region_url = endpoint._replace(path=prefix + "/powervirtualagents/regionalchannelsettings",
                                       query=urlencode({"api-version": version})).geturl()
        channels = _json("GET", region_url, deadline).get("channelUrlsById")
        if not isinstance(channels, dict) or not isinstance(channels.get("directline"), str):
            raise TargetError("The channel omitted its regional Direct Line URL. Check the Mobile app channel.")
        base = _direct_line_base(channels["directline"], "tokenEndpoint")
        issued = _json("GET", settings["tokenEndpoint"], deadline)
        token = _channel_token(issued)
    else:
        base, token = settings["directLineBaseUrl"], settings["directLineToken"]
    headers = {"Authorization": "Bearer " + token}
    conversation = _json("POST", base + "/conversations", deadline, headers=headers)
    channel_token = _channel_token(conversation) if "token" in conversation else token
    headers = {"Authorization": "Bearer " + channel_token}
    conversation_id = _identifier(conversation.get("conversationId"))
    activities = base + "/conversations/" + quote(conversation_id, safe="") + "/activities"
    sender = settings.get("userId") or "dl_" + uuid4().hex
    sent = _json("POST", activities, deadline, headers=headers, body={
        "type": "message", "from": {"id": sender}, "text": prompt, "textFormat": "plain",
    })
    activity_id = _identifier(sent.get("id"))
    watermark = None
    saw_our_message = False
    saw_unattributed_text = False
    bot_id = None
    while time.monotonic() < deadline:
        url = activities + ("?" + urlencode({"watermark": watermark}) if watermark is not None else "")
        page = _json("GET", url, deadline, headers=headers)
        rows = page.get("activities")
        if not isinstance(rows, list):
            raise TargetError("The channel returned an invalid activity list.")
        answers = []
        for activity in rows:
            if not isinstance(activity, dict):
                continue
            if activity.get("id") == activity_id:
                saw_our_message = True
                recipient = activity.get("recipient")
                if isinstance(recipient, dict):
                    bot_id = recipient.get("id")
                continue
            reply_to = activity.get("replyToId")
            if (reply_to and reply_to != activity_id) or (not reply_to and not saw_our_message):
                continue
            author = activity.get("from")
            if not isinstance(author, dict) or author.get("id") == sender or author.get("role") == "user":
                continue
            if not (reply_to == activity_id or author.get("role") == "bot"
                    or (bot_id and author.get("id") == bot_id)
                    or (settings.get("agentName") and author.get("name") == settings["agentName"])):
                if activity.get("type") == "message" and activity.get("text"):
                    saw_unattributed_text = True
                continue
            text = _activity_text(activity)
            if text:
                answers.append(text)
        if answers:
            return _answer("\n".join(answers), [token, channel_token])
        if isinstance(page.get("watermark"), str):
            watermark = page["watermark"]
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    if saw_unattributed_text:
        raise TargetError("The channel returned text without a matching agent identity. Enter the published agent name from Overview.")
    raise TargetError("Timed out waiting for the agent's Direct Line reply. Check the channel and its session diagnostics.")


def _events(body):
    try:
        stream = body.decode("utf-8-sig")
    except UnicodeError:
        raise TargetError("The agent returned an invalid event stream.") from None
    for event in stream.replace("\r\n", "\n").replace("\r", "\n").split("\n\n"):
        kind, data = None, []
        for line in event.splitlines():
            name, separator, value = line.partition(":")
            if separator and name == "event":
                kind = value.strip()
            elif separator and name == "data":
                data.append(value.lstrip(" "))
        if kind == "error":
            try:
                details = _object("\n".join(data))
            except TargetError:
                details = {}
            error = details.get("error")
            code = error.get("code") if isinstance(error, dict) else details.get("code")
            raise TargetError(_copilot_failure(code))
        if kind == "activity" and data:
            yield _object("\n".join(data))


def _direct_connect(settings, prompt, deadline):
    headers = {"Accept": "text/event-stream", "Authorization": "Bearer " + settings["credential"]}
    url = settings["directConnectUrl"]
    started, body = _request("POST", url, deadline, headers=headers, body={"emitStartConversationEvent": True})
    conversation_id = started.get("x-ms-conversationid")
    for activity in _events(body):
        _activity_text(activity)
        conversation = activity.get("conversation")
        if isinstance(conversation, dict) and conversation.get("id"):
            if conversation_id and conversation_id != conversation["id"]:
                raise TargetError("Copilot Studio returned conflicting conversation IDs.")
            conversation_id = conversation["id"]
    conversation_id = _identifier(conversation_id)
    parsed = urlsplit(url)
    turn = parsed._replace(path=parsed.path + "/" + quote(conversation_id, safe="")).geturl()
    _, body = _request("POST", turn, deadline, headers=headers, body={"activity": {
        "type": "message", "text": prompt, "conversation": {"id": conversation_id},
    }})
    answers = []
    for activity in _events(body):
        author = activity.get("from")
        conversation = activity.get("conversation")
        if isinstance(author, dict) and author.get("role") == "user":
            continue
        if isinstance(conversation, dict) and conversation.get("id") not in (None, conversation_id):
            raise TargetError("Copilot Studio returned an activity from a different conversation.")
        text = _activity_text(activity)
        if text:
            answers.append(text)
    return _answer("\n".join(answers), [settings["credential"]])


def ask_target(settings: dict, prompt: str) -> str:
    """Send a server-selected check. Callers must never accept prompt text from the form."""
    settings = validate_settings(settings)
    deadline = time.monotonic() + settings["timeoutSeconds"]
    if settings["target"] == "langgraph":
        return _langgraph(settings, prompt, deadline)
    if settings["authMode"] == "directConnect":
        return _direct_connect(settings, prompt, deadline)
    return _direct_line(settings, prompt, deadline)

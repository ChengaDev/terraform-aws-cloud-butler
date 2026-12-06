"""
processor.py

Invoked asynchronously by `receiver` with the raw, already-parsed WhatsApp
Cloud API webhook payload as the event. Responsible for:

1. Filtering out anything that is not an inbound user text message (e.g.
   `statuses` delivery/read receipts, which must be ignored), and handling
   every text message present — Meta's `messages` array can hold more than
   one (e.g. the user sent two texts in quick succession and Meta batched
   them into one webhook delivery), each processed independently in order.
2. Dropping messages from senders not present in `allowed_phone_numbers`.
3. Invoking the Bedrock AgentCore harness, with the sender's phone number
   as the `actorId` so the harness's managed memory keeps each
   conversation separate and continuous. `runtimeSessionId` must be at
   least 33 characters (an AWS constraint a bare phone number doesn't
   meet), so it's a SHA-256 hash of the sender, derived deterministically
   so the same sender always maps to the same session.
4. Running the tool-call loop: `agentcore_gateway` tools are executed
   server-side by the harness itself, transparently, inside one
   `invoke_harness` call. `inline_function` tools are not -- when the
   harness comes back asking for one, this Lambda invokes the registered
   handler function synchronously and sends the result back to the
   harness for the model to resume, repeating until a final text response
   or an iteration cap is hit.
5. Posting the reply back to the user via the WhatsApp Cloud API.

Only the Python 3.12 standard library and boto3 (bundled with the Lambda
runtime) are used — no third-party dependencies, no build step.
"""
import datetime
import hashlib
import json
import logging
import os
import urllib.error
import urllib.request
import zoneinfo

import boto3

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

ssm = boto3.client("ssm")
bedrock_agentcore = boto3.client("bedrock-agentcore")
lambda_client = boto3.client("lambda")

BEDROCK_HARNESS_ARN = os.environ["BEDROCK_HARNESS_ARN"]
WHATSAPP_TOKEN_PARAM = os.environ["WHATSAPP_TOKEN_PARAM"]
PHONE_NUMBER_ID_PARAM = os.environ["PHONE_NUMBER_ID_PARAM"]
WHATSAPP_API_VERSION = os.environ.get("WHATSAPP_API_VERSION", "v21.0")
ALLOWED_PHONE_NUMBERS = {
    number.strip()
    for number in os.environ.get("ALLOWED_PHONE_NUMBERS", "").split(",")
    if number.strip()
}
# {tool_name: handler_arn} for inline_function tools, wired by the `tools`
# Terraform variable. agentcore_gateway tools never appear here -- the
# harness executes those server-side and this Lambda never sees them.
INLINE_FUNCTION_HANDLERS = json.loads(os.environ.get("INLINE_FUNCTION_HANDLERS", "{}"))
# IANA time zone name (e.g. "Asia/Jerusalem") for the time line prefixed to
# each message, so "today"/"tomorrow" follow the user's clock, not UTC's.
TIMEZONE = os.environ.get("TIMEZONE", "UTC")

# A misbehaving tool or model must not be able to chain invoke_harness calls
# and Lambda invocations forever.
MAX_TOOL_ITERATIONS = 5

# Cached for the lifetime of the execution environment to avoid an SSM call
# on every single invocation.
_secrets_cache = {}


def _get_secret(param_name):
    if param_name not in _secrets_cache:
        response = ssm.get_parameter(Name=param_name, WithDecryption=True)
        _secrets_cache[param_name] = response["Parameter"]["Value"]
    return _secrets_cache[param_name]


def _extract_messages(payload):
    """Return a list of (sender, text) tuples for every inbound text message
    found in a WhatsApp Cloud API webhook payload, in the order they appear.

    Meta's `messages` array is not always a single item: it can hold more
    than one message (e.g. the user sent two texts in quick succession and
    Meta batched them into one webhook delivery, or a delivery backlog was
    redelivered together). Every one of them must get a reply, not just the
    first. The list is empty if the payload contains none — for example
    because it is only a `statuses` delivery/read receipt, which must be
    silently ignored."""
    messages = []

    try:
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})

                # Delivery/read receipts arrive as "statuses" events, not
                # "messages" events. They are not user input and must never
                # be forwarded to Bedrock.
                if "statuses" in value:
                    continue

                for message in value.get("messages", []):
                    if message.get("type") != "text":
                        continue
                    sender = message.get("from")
                    text = message.get("text", {}).get("body")
                    if sender and text:
                        messages.append((sender, text))
    except (AttributeError, TypeError):
        logger.exception("Malformed webhook payload: %s", payload)

    return messages


def _session_id_for(sender):
    """runtimeSessionId must be 33-100 characters; a bare phone number is
    too short. Hashing gives a fixed-length, deterministic ID so the same
    sender always maps to the same session without needing to store
    anything ourselves."""
    return hashlib.sha256(sender.encode("utf-8")).hexdigest()


def _invoke_harness(sender, messages):
    """Invoke the Bedrock AgentCore harness with the given message list and
    aggregate its streamed response. `messages` is this turn's full local
    exchange -- just the user's text on the first call, or, once a
    tool-call round trip is under way, the user's text plus the assistant's
    `toolUse` message and the resulting `toolResult`, all sent together (the
    harness requires both halves of a tool round trip in the same request).
    This is separate from the harness's own managed cross-turn memory,
    which is scoped by `actorId`/`runtimeSessionId`, not by what's in
    `messages`.

    One stream can hold several messages: when the model calls a
    server-side tool (an agentcore_gateway tool such as web search), the
    harness runs it inside this same call and streams the whole exchange --
    an assistant message (optional lead-in text such as "Let me search..."
    plus the toolUse), a user message carrying the toolResult, then the
    assistant's next message. Only the LAST assistant message is the
    answer: its text is the reply, and only its toolUse blocks are still
    waiting to be executed (by us, for inline_function tools). So text and
    tool calls are reset at every assistant messageStart -- otherwise the
    lead-in text would be glued onto the reply, and an already-executed
    gateway tool call would be handed to _execute_tool_call.

    Returns {"text": str, "tool_uses": [{"toolUseId", "name", "input"}, ...],
    "stop_reason": str | None}, all from the last assistant message."""
    response = bedrock_agentcore.invoke_harness(
        harnessArn=BEDROCK_HARNESS_ARN,
        runtimeSessionId=_session_id_for(sender),
        actorId=sender,
        messages=messages,
    )

    text = ""
    tool_uses = []
    stop_reason = None
    current_tool_use = None
    current_tool_input_json = ""
    current_role = "assistant"

    for event in response.get("stream", []):
        if "messageStart" in event:
            current_role = event["messageStart"].get("role", "assistant")
            if current_role == "assistant":
                text = ""
                tool_uses = []
                current_tool_use = None
                current_tool_input_json = ""
        elif current_role != "assistant":
            # The user-role message carrying a server-side tool's result:
            # not part of the reply. The tool call it answers was already
            # executed by the harness, so it must never reach
            # _execute_tool_call, and any lead-in text before it ("Let me
            # search...") is not an answer -- even if the stream ends here
            # (e.g. max_iterations hit) without a final assistant message.
            tool_result_start = event.get("contentBlockStart", {}).get("start", {}).get("toolResult")
            if tool_result_start:
                done_id = tool_result_start.get("toolUseId")
                tool_uses = [tu for tu in tool_uses if tu["toolUseId"] != done_id]
                text = ""
            continue
        elif "contentBlockStart" in event:
            tool_use_start = event["contentBlockStart"].get("start", {}).get("toolUse")
            if tool_use_start:
                current_tool_use = {
                    "toolUseId": tool_use_start.get("toolUseId"),
                    "name": tool_use_start.get("name"),
                }
                current_tool_input_json = ""
        elif "contentBlockDelta" in event:
            delta = event["contentBlockDelta"].get("delta", {})
            if "text" in delta:
                text += delta["text"]
            elif "toolUse" in delta:
                current_tool_input_json += delta["toolUse"].get("input", "")
        elif "contentBlockStop" in event:
            if current_tool_use is not None:
                current_tool_use["input"] = json.loads(current_tool_input_json) if current_tool_input_json else {}
                tool_uses.append(current_tool_use)
                current_tool_use = None
        elif "messageStop" in event:
            stop_reason = event["messageStop"].get("stopReason")

    return {"text": text.strip(), "tool_uses": tool_uses, "stop_reason": stop_reason}


def _tool_result(tool_use_id, status, message):
    return {"toolResult": {"toolUseId": tool_use_id, "content": [{"text": message}], "status": status}}


def _execute_tool_call(tool_use):
    """Synchronously invoke the inline_function handler registered for this
    tool call and wrap its return value as a toolResult content block.
    Only inline_function tools ever reach here -- agentcore_gateway tools
    are executed server-side by the harness itself, inside invoke_harness,
    and never surface as a tool_use this Lambda has to handle."""
    tool_use_id = tool_use["toolUseId"]
    name = tool_use["name"]
    handler_arn = INLINE_FUNCTION_HANDLERS.get(name)

    if handler_arn is None:
        logger.error("No inline_function handler registered for tool %r.", name)
        return _tool_result(tool_use_id, "error", f"No handler registered for tool {name!r}.")

    try:
        response = lambda_client.invoke(
            FunctionName=handler_arn,
            InvocationType="RequestResponse",
            Payload=json.dumps(tool_use.get("input", {})).encode("utf-8"),
        )
        payload = json.loads(response["Payload"].read())
        if response.get("FunctionError"):
            raise RuntimeError(payload)
    except Exception:
        logger.exception("inline_function handler for tool %r failed.", name)
        return _tool_result(tool_use_id, "error", "The tool call failed.")

    return {"toolResult": {"toolUseId": tool_use_id, "content": [{"json": payload}], "status": "success"}}


def _resolve_timezone(name):
    """Return (tzinfo, label) for an IANA time zone name, falling back to
    UTC -- labelled as such, so the model is never told a UTC time is
    local -- if the name is unknown or this environment has no time zone
    database (zoneinfo needs the system tz database or the `tzdata`
    package, and this Lambda deliberately bundles no third-party
    packages)."""
    if name and name != "UTC":
        try:
            return zoneinfo.ZoneInfo(name), name
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            logger.warning("Time zone %r is not available here; using UTC for the time line.", name)
    return datetime.timezone.utc, "UTC"


_TZINFO, _TZ_LABEL = _resolve_timezone(TIMEZONE)
logger.info("Time line uses time zone %s.", _TZ_LABEL)


def _now():
    """Current time in the configured time zone (a seam for tests)."""
    return datetime.datetime.now(_TZINFO)


def _with_date_context(text):
    """Prefix the user's message with the current date, time and weekday.
    The model has no clock of its own, so without this, "latest"/"today"/
    "tomorrow" questions -- and the web searches they trigger -- are
    anchored to whenever its training data ends. The time zone is the
    configured one (the user's), so just after local midnight "tomorrow"
    still means the right day. The prefix is sent as part of the user turn
    (and so lands in the harness's managed memory with it) because the
    system prompt is fixed at `terraform apply` time and can't carry a live
    time. prompts/date_context.md explains this line to the model."""
    now = _now()
    return f"[Current time ({_TZ_LABEL}): {now:%Y-%m-%d %H:%M}, {now:%A}]\n{text}"


def _run_conversation(sender, text):
    """Run the tool-call loop for one inbound message: invoke the harness,
    and for as long as it comes back asking for an inline_function tool
    call, execute the matching handler and send the result back for the
    model to resume -- until it produces a final text response or
    MAX_TOOL_ITERATIONS is hit."""
    messages = [{"role": "user", "content": [{"text": _with_date_context(text)}]}]

    for _ in range(MAX_TOOL_ITERATIONS):
        result = _invoke_harness(sender, messages)

        if result["stop_reason"] != "tool_use" or not result["tool_uses"]:
            return result["text"]

        assistant_content = []
        if result["text"]:
            assistant_content.append({"text": result["text"]})
        assistant_content.extend(
            {"toolUse": {"toolUseId": tu["toolUseId"], "name": tu["name"], "input": tu["input"]}}
            for tu in result["tool_uses"]
        )
        messages.append({"role": "assistant", "content": assistant_content})
        messages.append({"role": "user", "content": [_execute_tool_call(tu) for tu in result["tool_uses"]]})

    logger.error("Exceeded MAX_TOOL_ITERATIONS (%s) for sender %s.", MAX_TOOL_ITERATIONS, sender)
    return "Sorry, I got stuck trying to complete that. Please try again."


def _send_whatsapp_message(to, text):
    """Send a plain-text reply back to the user via the WhatsApp Cloud API,
    using only the standard library (no `requests` dependency)."""
    token = _get_secret(WHATSAPP_TOKEN_PARAM)
    phone_number_id = _get_secret(PHONE_NUMBER_ID_PARAM)

    url = f"https://graph.facebook.com/{WHATSAPP_API_VERSION}/{phone_number_id}/messages"
    payload = json.dumps(
        {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": text},
        }
    ).encode("utf-8")

    request = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            logger.info("WhatsApp API responded with status %s.", response.status)
    except urllib.error.HTTPError as error:
        logger.error(
            "WhatsApp API returned an error: %s %s",
            error.code,
            error.read().decode("utf-8", errors="replace"),
        )
    except (urllib.error.URLError, TimeoutError):
        # A timeout while waiting on the response (as opposed to establishing
        # the connection) surfaces as a bare TimeoutError, not URLError, so
        # it must be caught explicitly too. Left uncaught, it would crash
        # this async Lambda invocation and trigger Lambda's automatic retry,
        # re-running the Bedrock call and risking a duplicate reply.
        logger.exception("Failed to reach the WhatsApp API.")


def _handle_one_message(sender, text):
    """Run the allow-list check, Bedrock AgentCore call, and WhatsApp reply
    for a single extracted message. actorId is this message's own sender, so
    multiple messages from different senders in one batch are kept in
    separate memory scopes, and multiple messages from the same sender are
    handled as sequential turns in the same conversation (the harness's
    managed memory persists across invoke_harness calls, so this behaves
    exactly like receiving the same messages as separate webhook
    deliveries)."""
    # Deliberately fails closed: an empty ALLOWED_PHONE_NUMBERS drops every
    # sender rather than allowing all of them. The Terraform module's own
    # variable validation already requires at least one allowed number, but
    # this must not silently become an "allow everyone" mode if that
    # variable is ever bypassed (e.g. the Lambda's environment variable is
    # edited directly).
    if sender not in ALLOWED_PHONE_NUMBERS:
        logger.warning("Dropping message from non-allow-listed sender %s.", sender)
        return

    try:
        reply = _run_conversation(sender, text)
    except Exception:
        logger.exception("Bedrock AgentCore invocation failed.")
        reply = "Sorry, I ran into an error processing that. Please try again in a moment."

    if not reply:
        reply = "Sorry, I didn't catch that. Could you rephrase?"

    _send_whatsapp_message(sender, reply)


def handler(event, context):
    logger.info("Processing webhook payload.")

    messages = _extract_messages(event)

    if not messages:
        logger.info("No user text message in payload; ignoring (e.g. a status receipt).")
        return

    for sender, text in messages:
        try:
            _handle_one_message(sender, text)
        except Exception:
            # Isolate each message: this Lambda is invoked asynchronously, so
            # letting an exception escape here would fail the whole
            # invocation and trigger Lambda's automatic retry, which would
            # re-run — and re-reply to — every message in this batch,
            # including ones that already succeeded.
            logger.exception("Failed to fully process message from %s.", sender)

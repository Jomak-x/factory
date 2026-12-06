"""Private, job-scoped chat completions gateway for Factory's Pi workers."""
import argparse
from asyncio import FIRST_COMPLETED, create_task, gather, shield, sleep, timeout, to_thread, wait
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
import json
import logging
import os
from pathlib import Path
import re
from sqlite3 import Error as SQLiteError
import time

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from .neon_budget import CAP_EXTENSION_HEADER, CAP_EXTENSION_VERSION, BudgetDenied, NeonBudget

LOGGER = logging.getLogger(__name__)
MAX_BODY = 2 * 1024 * 1024
RATE_LIMIT_BACKOFF = (1, 2)
RATE_LIMIT_WINDOW = 8
RATE_LIMIT_HEADER_WINDOW = 60
RATE_LIMIT_ERROR_MAX_BYTES = 4096
RATE_LIMIT_MESSAGE = "Neon temporarily rate limited this request. Try again shortly."
NO_RETRY_HEADERS = {"X-Should-Retry": "false"}
FIELDS = {"model", "messages", "tools", "tool_choice", "max_tokens", "max_completion_tokens",
          "stream", "stream_options", "temperature", "parallel_tool_calls", "top_p", "stop", "store"}


def validate_catalog(models, catalog):
    entries = {entry.get("id"): entry for entry in catalog["data"] if isinstance(entry, dict)}
    for model, ceiling in models.items():
        try:
            entry = entries[model]
            prices = entry["pricing"]
            context = max(entry["context_length"], entry["top_provider"]["context_length"])
            if (entry["enabled"] is not True or type(context) is not int or not 0 < context <= ceiling.context_tokens
                    or set(entry["architecture"]["output_modalities"]) != {"text"} or prices.get("overrides")):
                raise ValueError
            input_rate = max(Decimal(prices[field]) for field in ("prompt", "input_cache_read", "input_cache_write")
                             if field == "prompt" or prices.get(field) is not None) * 1_000_000_000_000
            output_rate = Decimal(prices["completion"]) * 1_000_000_000_000
            if not (0 <= input_rate <= ceiling.input_microdollars_per_million
                    and 0 <= output_rate <= ceiling.output_microdollars_per_million):
                raise ValueError
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise ValueError(f"Neon cannot confirm the enabled text model and price ceiling for {model}") from None


async def chat_payload(request):
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY:
            raise HTTPException(413, "Neon request exceeds the text limit")
    try:
        data = json.loads(body)
    except (UnicodeError, ValueError, RecursionError):
        raise HTTPException(400, "Expected a JSON chat completions request") from None
    if not isinstance(data, dict) or data.keys() - FIELDS or data.get("stream") is not True:
        raise HTTPException(400, "Use the streaming text chat completions contract")
    if not isinstance(data.get("model"), str) or not isinstance(data.get("messages"), list):
        raise HTTPException(400, "A model and text messages are required")
    for message in data["messages"]:
        if (not isinstance(message, dict) or message.keys() - {"role", "content", "tool_calls", "tool_call_id", "name"}
                or message.get("role") not in {"system", "developer", "user", "assistant", "tool"}):
            raise HTTPException(400, "Only text messages and function tools are supported")
        content = message.get("content")
        if content is None or isinstance(content, str):
            continue
        if (not isinstance(content, list) or any(not isinstance(part, dict) or part.keys() != {"type", "text"}
                or part["type"] != "text" or not isinstance(part["text"], str) for part in content)):
            raise HTTPException(400, "Only text content is supported")
    tools = data.get("tools", [])
    if not isinstance(tools, list) or any(not isinstance(tool, dict) or tool.keys() != {"type", "function"}
                                          or tool["type"] != "function" for tool in tools):
        raise HTTPException(400, "Only function tools are supported")
    output = data.pop("max_completion_tokens", None)
    legacy = data.pop("max_tokens", None)
    candidates = [value for value in (output, legacy) if value is not None]
    if any(type(value) is not int or value <= 0 for value in candidates):
        raise HTTPException(400, "A positive token ceiling is required")
    data.pop("store", None)
    return data, min(candidates, default=32768)


def retry_delay(header):
    if not header:
        return None
    if re.fullmatch(r"[0-9]+", header):
        digits = header.lstrip("0") or "0"
        return int(digits) if len(digits) <= 9 else float("inf")
    try:
        when = parsedate_to_datetime(header)
        return max(0, when.timestamp() - time.time()) if when.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


async def may_retry_rate_limit(response, provider_delay, deadline):
    if response.headers.get("X-Should-Retry", "").casefold() == "false":
        return False
    if "application/json" not in response.headers.get("Content-Type", ""):
        return True
    body = bytearray()
    try:
        async with timeout(deadline - time.monotonic()):
            async for chunk in response.aiter_bytes(chunk_size=RATE_LIMIT_ERROR_MAX_BYTES):
                if len(body) + len(chunk) > RATE_LIMIT_ERROR_MAX_BYTES:
                    return True
                body.extend(chunk)
        detail = json.loads(body)
    except (TimeoutError, httpx.HTTPError):
        return False
    except (ValueError, RecursionError):
        return True
    if not isinstance(detail, dict):
        return True
    return detail.get("unavailable_reason") != "credits_required" and (
        provider_delay is not None or detail.get("error_code") != "REQUEST_LIMIT_EXCEEDED"
    )


async def send_neon_request(upstream, budget, request, lease_key, token, payload):
    # The request body was consumed before the first upstream call.
    async def wait_for_disconnect():
        while (await request.receive())["type"] != "http.disconnect":
            pass

    disconnect = create_task(wait_for_disconnect())
    sending = create_task(send_with_rate_limit(upstream, budget, lease_key, token, payload, disconnect.done))
    response = None
    try:
        await wait((sending, disconnect), return_when=FIRST_COMPLETED)
        if disconnect.done():
            disconnect.result()
        else:
            response = sending.result()
        return response
    finally:
        disconnect.cancel()
        sending.cancel()
        sent, _ = await gather(sending, disconnect, return_exceptions=True)
        if isinstance(sent, httpx.Response) and sent is not response:
            await sent.aclose()


async def send_with_rate_limit(upstream, budget, lease_key, token, payload, disconnected):
    if disconnected():
        return None
    url = budget.config.upstream_origin + "/v1/chat/completions"
    headers = {"Authorization": "Bearer " + token}
    response = await upstream.send(upstream.build_request("POST", url, headers=headers, json=payload), stream=True)
    started = time.monotonic()
    deadline = started + RATE_LIMIT_WINDOW
    try:
        for backoff in RATE_LIMIT_BACKOFF:
            if response.status_code != 429:
                break
            provider_delay = retry_delay(response.headers.get("Retry-After"))
            delay = backoff if provider_delay is None else provider_delay
            if provider_delay is not None:
                deadline = started + RATE_LIMIT_HEADER_WINDOW
            if delay >= deadline - time.monotonic() or not await may_retry_rate_limit(response, provider_delay, deadline):
                break
            if delay >= deadline - time.monotonic():
                break
            # A pre-stream 429 rejected this invocation. Reuse its reservation.
            await response.aclose()
            await sleep(delay)
            if disconnected() or not budget.lease_is_active(lease_key, payload["model"]):
                break
            if time.monotonic() >= deadline:
                break
            # The retry window controls when to resend. HTTPX owns the response timeout.
            response = await upstream.send(upstream.build_request(
                "POST", url, headers=headers, json=payload,
            ), stream=True)
    except BaseException:
        await response.aclose()
        raise
    return response


class NeonStream(StreamingResponse):
    def __init__(self, content, close):
        super().__init__(content, media_type="text/event-stream", headers={"Cache-Control": "no-store"})
        self.close = close

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.close()


def create_gateway(budget, token, *, transport=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    if not token or not re.fullmatch(r"[A-Za-z0-9._~-]{12,8192}", token):
        raise ValueError("Set the private Neon gateway invocation token")

    @app.get("/healthz", status_code=204)
    async def health():
        return Response(status_code=204, headers={"X-Factory-Neon-Config": budget.config_digest,
                                                  "X-Factory-Neon-Retry": "pre-stream-429-v1",
                                                  CAP_EXTENSION_HEADER: CAP_EXTENSION_VERSION})

    @app.post("/v1/chat/completions")
    async def completions(request: Request):
        authorization = request.headers.get("Authorization", "")
        match = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", authorization)
        if not match:
            raise HTTPException(401, "A Factory job lease is required")
        payload, output = await chat_payload(request)
        model = payload["model"]
        try:
            scope, charge, maximum = budget.reserve(match[1], model, output)
        except BudgetDenied as error:
            raise HTTPException(429, str(error), headers=NO_RETRY_HEADERS) from None
        payload["max_tokens"] = maximum
        payload["stream_options"] = {"include_usage": True}

        settlement = None
        upstream = response = outgoing = None

        async def record_settlement(usage):
            try:
                await to_thread(budget.settle, scope, charge, model, maximum, usage, lease_key=match[1])
            except SQLiteError:
                LOGGER.warning("Could not record Neon request settlement")

        async def settle(usage):
            nonlocal settlement
            if settlement is None:
                settlement = create_task(record_settlement(usage))
            await shield(settlement)

        async def close():
            try:
                await settle(None)
            finally:
                try:
                    if response is not None:
                        await response.aclose()
                finally:
                    if upstream is not None:
                        await upstream.aclose()

        async def stream():
            usage = None
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if data == "[DONE]":
                        await settle(usage)
                        yield "data: [DONE]\n\n"
                        return
                    try:
                        event = json.loads(data)
                    except (ValueError, RecursionError):
                        event = None
                    if isinstance(event, dict) and isinstance(event.get("usage"), dict):
                        usage = event["usage"]
                    yield line + "\n\n"

        try:
            upstream = httpx.AsyncClient(transport=transport, timeout=45, trust_env=False)
            response = await send_neon_request(upstream, budget, request, match[1], token, payload)
            if response is None:
                return Response(status_code=499)
            if response.status_code == 429:
                raise HTTPException(429, RATE_LIMIT_MESSAGE, headers=NO_RETRY_HEADERS)
            if response.status_code != 200 or "text/event-stream" not in response.headers.get("content-type", ""):
                raise HTTPException(502, "Neon rejected the capped request")
            outgoing = NeonStream(stream(), close)
            return outgoing
        except httpx.HTTPError:
            raise HTTPException(502, "Neon could not be reached") from None
        finally:
            if outgoing is None:
                await close()

    return app


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())["accounts"]["send_off_neon_gateway"]
    budget = NeonBudget(args.data, config)
    if not budget.config.socket_path:
        raise ValueError("Configure the private Neon gateway socket path")
    token = os.environ.get("FACTORY_NEON_GATEWAY_TOKEN", "")
    app = create_gateway(budget, token)
    with httpx.Client(trust_env=False, timeout=10) as client:
        response = client.get(budget.config.upstream_origin + "/v1/models",
                              headers={"Authorization": "Bearer " + token})
        response.raise_for_status()
        validate_catalog(budget.config.models, response.json())
    uvicorn.run(app, uds=budget.config.socket_path, access_log=False)


if __name__ == "__main__":
    main()

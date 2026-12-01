"""Collect application-level HTTP evidence from the Chromium tab Stagehand drives."""

import asyncio
import base64
import hashlib
import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

import httpx
from websockets.asyncio.client import connect

BODY_LIMIT = 256 * 1024
HTTP_TYPES = {"Document", "Fetch", "XHR", "Ping", "EventSource", "Other"}
FIELD = re.compile(r"[a-zA-Z_][a-zA-Z0-9_.-]{0,79}\Z")
ROUTE_SEGMENT = re.compile(r"[a-zA-Z_][a-zA-Z0-9_.-]{0,63}\Z")
IDENTIFIER = re.compile(r"[0-9a-f]{8}-[0-9a-f-]{27,}|[0-9a-f]{16,}", re.I)
MAX_QUERY_FIELDS = 32


def endpoint(url):
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
        return None
    segments = [unquote(segment) for segment in parsed.path.split("/")]
    path = "/".join(
        segment if not segment or (
            ROUTE_SEGMENT.fullmatch(segment) and not IDENTIFIER.fullmatch(segment)
        ) else "{value}"
        for segment in segments
    )
    return urlunsplit((parsed.scheme, parsed.netloc, path or "/", "", ""))


def field_names(names):
    return sorted({name for name in names if FIELD.fullmatch(name) and not IDENTIFIER.fullmatch(name)})


def complete_query_keys(keys):
    return (0 < len(keys) <= MAX_QUERY_FIELDS
            and set(keys) == set(field_names(keys)))


def schema(value, depth=0):
    if depth >= 8:
        return {}
    if isinstance(value, dict):
        return {"type": "object", "properties": {
            key: schema(value[key], depth + 1) for key in field_names(value)[:100]
        }}
    if isinstance(value, list):
        possibilities = {json.dumps(schema(item, depth + 1), sort_keys=True) for item in value[:25]}
        shapes = [json.loads(item) for item in sorted(possibilities)]
        if not shapes:
            return {"type": "array"}
        return {"type": "array", "items": shapes[0] if len(shapes) == 1 else {"anyOf": shapes}}
    return {"type": {str: "string", bool: "boolean", int: "integer", float: "number",
                     type(None): "null"}[type(value)]}


def body_schema(body, encoded=False):
    if body is None or len(body) > BODY_LIMIT:
        return None
    try:
        return schema(json.loads(base64.b64decode(body, validate=True) if encoded else body))
    except (ValueError, RecursionError):
        return None


class ProtocolError(RuntimeError):
    pass


@dataclass(frozen=True)
class DocumentResponse:
    url: str
    status: int


class NetworkCapture:
    def __init__(self, socket):
        self.socket = socket
        self.session = None
        self.commands = {}
        self.sequence = 0
        self.inflight = {}
        self.completed = []
        self.epoch = 0
        self.last_event = 0.0
        self.body_jobs = set()
        self.dom_loaded = {}
        self.document_responses = None
        self.query_values = ()
        self.readonly_jobs = None

    async def call(self, method, **params):
        self.sequence += 1
        command_id = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.commands[command_id] = future
        message = {"id": command_id, "method": method, "params": params}
        if self.session:
            message["sessionId"] = self.session
        try:
            await self.socket.send(json.dumps(message))
            return await asyncio.wait_for(future, timeout=5)
        finally:
            self.commands.pop(command_id, None)

    async def read(self):
        try:
            async for raw in self.socket:
                message = json.loads(raw)
                if "id" in message:
                    future = self.commands.get(message["id"])
                    if future and not future.done():
                        if "error" in message:
                            future.set_exception(ProtocolError(message["error"]["code"]))
                        else:
                            future.set_result(message.get("result", {}))
                elif message.get("sessionId") == self.session:
                    method = message.get("method", "")
                    if method.startswith("Network."):
                        self.event(method, message["params"])
                    elif method == "Fetch.requestPaused" and self.readonly_jobs is not None:
                        self.readonly_jobs.append(asyncio.create_task(
                            self.resolve_paused_request(message["params"])
                        ))
                    elif method == "Page.lifecycleEvent":
                        event = message["params"]
                        if event["name"] == "DOMContentLoaded":
                            self.dom_loaded[event["frameId"]] = event["loaderId"]
        finally:
            for future in self.commands.values():
                if not future.done():
                    future.set_exception(ProtocolError("CDP connection closed"))

    def begin(self, *, query_values=()):
        self.epoch += 1
        self.completed.clear()
        self.query_values = tuple(query_values)
        self.last_event = asyncio.get_running_loop().time()

    async def resolve_paused_request(self, event):
        if event["request"]["method"] in {"GET", "HEAD", "OPTIONS"}:
            await self.call("Fetch.continueRequest", requestId=event["requestId"])
            return False
        await self.call("Fetch.failRequest", requestId=event["requestId"], errorReason="BlockedByClient")
        return True

    @asynccontextmanager
    async def readonly_requests(self, blocked):
        self.readonly_jobs = []
        try:
            await self.call("Fetch.enable", patterns=[{"urlPattern": "*", "requestStage": "Request"}])
            try:
                yield
            finally:
                blocked.extend(await asyncio.gather(*self.readonly_jobs))
                await self.call("Fetch.disable")
        finally:
            self.readonly_jobs = None

    async def collect(self, quiet, maximum=5, *, query_shapes=False):
        clock = asyncio.get_running_loop().time
        deadline = clock() + maximum
        while clock() < deadline:
            if (clock() - self.last_event >= quiet and not self.body_jobs
                    and not any(epoch == self.epoch for epoch, _ in self.inflight.values())):
                break
            await asyncio.sleep(0.05)
        records = self.completed.copy()
        records.extend({**record, "result": "pending"} for epoch, record in self.inflight.values()
                       if epoch == self.epoch)
        if query_shapes:
            return records
        return [{key: value for key, value in record.items() if key != "_query_shape"} for record in records]

    def event(self, method, params):
        if (self.document_responses is not None and method == "Network.responseReceived"
                and params["type"] == "Document" and params.get("frameId")):
            response = params["response"]
            self.document_responses[params["frameId"], params["loaderId"]] = DocumentResponse(
                response["url"], int(response["status"]),
            )

        if not self.epoch:
            return
        request_id = params.get("requestId")
        if method == "Network.requestWillBeSent":
            prior = self.inflight.pop(request_id, None)
            if prior:
                self.record(prior, "redirect", params.get("redirectResponse", {}).get("status"))
            request = params["request"]
            url = endpoint(request["url"])
            if url and params.get("type") in HTTP_TYPES:
                self.last_event = asyncio.get_running_loop().time()
                observed = urlsplit(request["url"])
                request_body = request.get("postData")
                body = body_schema(request_body)
                query = parse_qsl(observed.query, keep_blank_values=True)
                query_keys = [key for key, _ in query]
                record = {"url": url, "method": request["method"], "resource_type": params["type"],
                          "exact_path": (observed.path or "/") == urlsplit(url).path and "{" not in url,
                          "has_query": bool(observed.query),
                          "query_fields": field_names(query_keys),
                          "request_headers": field_names(key.lower() for key in request["headers"]),
                          "request_body": body,
                          "has_request_body": bool(request.get("hasPostData") or request_body is not None)}
                if complete_query_keys(query_keys) and len(query_keys) == observed.query.count("&") + 1:
                    record["query_keys"] = query_keys
                    replacements = {value: index for index, value in enumerate(self.query_values)}
                    if replacements and replacements.keys() <= {value for _, value in query}:
                        shape = [(key, replacements.get(value, value)) for key, value in query]
                        record["_query_shape"] = hashlib.sha256(json.dumps(shape).encode()).hexdigest()
                self.inflight[request_id] = (self.epoch, record)
        elif request_id in self.inflight:
            item = self.inflight[request_id]
            if method == "Network.responseReceived":
                response = params["response"]
                record = item[1]
                record.update(status=response["status"], mime_type=response["mimeType"].split(";", 1)[0],
                              response_headers=field_names(key.lower() for key in response["headers"]))
            elif method == "Network.loadingFailed":
                self.record(self.inflight.pop(request_id), "failed")
            elif method == "Network.loadingFinished":
                item = self.inflight.pop(request_id)
                record = item[1]
                if (item[0] == self.epoch and "json" in record.get("mime_type", "")
                        and params.get("encodedDataLength", 0) <= BODY_LIMIT):
                    job = asyncio.create_task(self.read_body(request_id, item))
                    self.body_jobs.add(job)
                    job.add_done_callback(self.body_jobs.discard)
                else:
                    self.record(item, "finished")

    def record(self, item, result, status=None):
        epoch, record = item
        if epoch == self.epoch:
            self.last_event = asyncio.get_running_loop().time()
            if status is not None:
                record["status"] = status
            self.completed.append({**record, "result": result})

    async def read_body(self, request_id, item):
        try:
            data = await self.call("Network.getResponseBody", requestId=request_id)
            item[1]["response_body"] = body_schema(data.get("body"), data.get("base64Encoded", False))
        except (TimeoutError, ProtocolError):
            item[1]["response_body"] = None
        self.record(item, "finished")


@asynccontextmanager
async def open_protocol(cdp_url):
    if urlsplit(cdp_url).scheme in {"http", "https"}:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.get(f"{cdp_url.rstrip('/')}/json/version")
            response.raise_for_status()
            cdp_url = response.json()["webSocketDebuggerUrl"]
    async with connect(cdp_url, max_size=8 * BODY_LIMIT, open_timeout=5, proxy=None) as socket:
        capture = NetworkCapture(socket)
        reader = asyncio.create_task(capture.read())
        try:
            yield capture
        finally:
            jobs = [reader, *capture.body_jobs]
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)


@asynccontextmanager
async def capture_tab(cdp_url, page_id):
    async with open_protocol(cdp_url) as capture:
        attachment = await capture.call("Target.attachToTarget", targetId=page_id, flatten=True)
        capture.session = attachment["sessionId"]
        await capture.call("Network.enable", maxPostDataSize=BODY_LIMIT,
                           maxResourceBufferSize=BODY_LIMIT, maxTotalBufferSize=8 * BODY_LIMIT)
        yield capture


class AttachedPage:
    """Read and navigate an existing tab when its Stagehand client is busy."""

    def __init__(self, connection, page_id):
        self.connection = connection
        self.page_id = page_id

    async def url(self):
        return await self.evaluate("location.href")

    async def evaluate(self, expression):
        response = await self.connection.call("Runtime.evaluate", expression=expression,
                                              returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in response:
            raise ProtocolError("Could not evaluate the page snapshot")
        return response["result"].get("value")

    async def goto(self, url, *, wait_until):
        connection = self.connection
        connection.dom_loaded.clear()
        connection.document_responses = {}
        try:
            navigation = await connection.call("Page.navigate", url=url)
            frame, loader = navigation["frameId"], navigation.get("loaderId")
            if navigation.get("errorText") or navigation.get("isDownload"):
                response = connection.document_responses.get((frame, loader))
                if response and response.status >= 400:
                    return response
                raise ProtocolError("Could not navigate to an HTML page")
            while loader and connection.dom_loaded.get(frame) != loader:
                await asyncio.sleep(0.05)
            return connection.document_responses.get((frame, loader))
        finally:
            connection.document_responses = None


@asynccontextmanager
async def attached_page(cdp_url, select_url):
    async with open_protocol(cdp_url) as connection:
        targets = await connection.call("Target.getTargets")
        for target in targets["targetInfos"]:
            if target["type"] == "page" and (start := select_url(target["url"])):
                page_id = target["targetId"]
                break
        else:
            raise ProtocolError("No open tab for the specified authenticated origin.")
        yield await attach_document(connection, page_id), start


async def attach_document(connection, page_id):
    attachment = await connection.call("Target.attachToTarget", targetId=page_id, flatten=True)
    connection.session = attachment["sessionId"]
    await connection.call("Page.enable")
    await connection.call("Page.setLifecycleEventsEnabled", enabled=True)
    await connection.call("Network.enable")
    return AttachedPage(connection, page_id)


@asynccontextmanager
async def temporary_tab(cdp_url):
    async with open_protocol(cdp_url) as connection:
        target = await connection.call("Target.createTarget", url="about:blank", background=True)
        page_id = target["targetId"]
        try:
            yield await attach_document(connection, page_id)
        finally:
            connection.session = None
            await connection.call("Target.closeTarget", targetId=page_id)

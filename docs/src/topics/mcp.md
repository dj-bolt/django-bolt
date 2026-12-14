---
description: Build an MCP server on a Bolt API with bolt-mcp, with tools, resources, prompts, progress, middleware, tracing, authentication and tests.
---

# MCP servers

The [Model Context Protocol](https://modelcontextprotocol.io) (MCP) lets an LLM client call your code.
A client, for example Claude Code or MCP Inspector, reads the list of your tools and calls them for the model.
The `bolt-mcp` package serves an MCP server from a `BoltAPI`, on the same port as your routes.

Bolt serves the MCP Streamable HTTP transport in its Rust core, with the official MCP Rust SDK (rmcp).
Your tools, resources and prompts are Python functions.

## Install bolt-mcp

```bash
pip install "django-bolt[mcp]"
```

`bolt-mcp` is a separate package with its own version. The `mcp` extra installs it.

## Create a server

Create an `MCP` object, register functions on it, and mount it on the API:

```python title="blog/api.py"
from bolt_mcp import MCP

from django_bolt import BoltAPI

api = BoltAPI()
mcp = MCP("blog", "1.0.0", instructions="Tools for the articles of the blog.")

ARTICLES = {
    1: {"id": 1, "title": "Hello Bolt", "published": True},
    2: {"id": 2, "title": "Draft notes", "published": False},
}


@mcp.tool
async def get_article(article_id: int) -> dict:
    """Return one article by its id."""
    return ARTICLES[article_id]


@mcp.resource("blog://about", mime_type="text/plain")
async def about() -> str:
    """A short description of the blog."""
    return "A blog about Django-Bolt."


@mcp.prompt
async def summarize_article(article_id: str) -> str:
    """Ask the model for a summary of one article."""
    return f"Summarize the article with id {article_id} in two sentences."


api.mount_mcp(mcp)
```

`api.mount_mcp(mcp)` serves the MCP endpoint at `/mcp`.
Register each tool, resource, prompt and middleware before `mount_mcp()`. Bolt reads the lists one time, at the mount.
Start the server, and send an `initialize` request to check it:

```bash
python manage.py runbolt
```

```bash
curl localhost:8000/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"1"}}}'
```

```text
data:
id: 0
retry: 3000

data: {"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{"logging":{},"prompts":{},"resources":{},"tools":{}},"serverInfo":{"name":"blog","version":"1.0.0"},"instructions":"Tools for the articles of the blog."}}

```

`/mcp` is not a page for a browser.
A `GET` from a browser gets `406 Not Acceptable`.

## Connect a client

Give the client the URL of the endpoint, for example `http://127.0.0.1:8000/mcp`.

=== "Claude Code"

    ```bash
    claude mcp add --transport http blog http://127.0.0.1:8000/mcp
    ```

    Or put a `.mcp.json` file in the root of your project:

    ```json
    {
      "mcpServers": {
        "blog": {"type": "http", "url": "http://127.0.0.1:8000/mcp"}
      }
    }
    ```

=== "MCP Inspector"

    ```bash
    npx @modelcontextprotocol/inspector
    ```

    Select the transport **Streamable HTTP**, enter the URL and click **Connect**.

By default, the endpoint accepts only the `Host` values `localhost`, `127.0.0.1` and `[::1]`.
On a public server, set `allowed_hosts`. See [Deploy the server](#deploy-the-server).

## Write a tool

A tool is a function that the client can call.
Register it with `@mcp.tool`:

```python
@mcp.tool(annotations={"readOnlyHint": True})
async def list_articles(published: bool = True) -> list[dict]:
    """List the articles. Set published to false for the drafts."""
    return [a for a in ARTICLES.values() if a["published"] == published]
```

The client sees this entry in `tools/list`:

```json
{"name": "list_articles", "description": "List the articles. Set published to false for the drafts.", "inputSchema": {"properties": {"published": {"default": true, "type": "boolean"}}, "required": [], "type": "object"}, "annotations": {"readOnlyHint": true}}
```

The type hints of the arguments give the JSON Schema of the input.
The docstring is the description. The model reads it, so write what the tool does and when to use it.
Bolt converts and checks the arguments with msgspec.
A bad argument gives an error result. Its text starts with `Invalid arguments:` and names the field.

A `def` tool runs on a worker thread. An `async def` tool runs on the event loop.

`@mcp.tool` takes these options:

| Option | Default | Effect |
| --- | --- | --- |
| `name` | the function name | The tool name. `@mcp.tool("find")` also sets it. |
| `title` | `None` | A name for people. |
| `description` | the docstring | The description for the model. |
| `output_schema` | `None` | A JSON Schema dict of the structured result, or `"auto"` to read it from the return type. |
| `annotations` | `None` | MCP tool annotations, for example `{"readOnlyHint": True}`. |
| `icons` | `None` | A list of MCP icon dicts. |
| `meta` | `None` | Sent as `_meta` of the tool in `tools/list`, for example `{"ui": {"resourceUri": "ui://blog/view.html"}}` for MCP Apps. |
| `guards` | `[]` | Guards for this tool. See [Require authentication](#require-authentication). |

`output_schema="auto"` works for a return type that gives a JSON object, for example a `msgspec.Struct`.
For any other type it gives no schema.

### Return a result

Bolt maps the return value to the MCP result:

| Return value | Result |
| --- | --- |
| `str` | One text content |
| `dict` | A text content with the JSON of the dict, and `structuredContent` |
| Another value, for example a `msgspec.Struct` or a `list` | Its JSON as text, and `structuredContent`. A value that is not an object goes in `{"result": ...}`. |
| `ToolResult` | Its `content`, `structured` and `meta`. See below. |

For `get_article(article_id=1)`, the result is:

```json
{"resultType": "complete", "content": [{"type": "text", "text": "{\"id\":1,\"title\":\"Hello Bolt\",\"published\":true}"}], "structuredContent": {"id": 1, "published": true, "title": "Hello Bolt"}, "isError": false}
```

Return a `ToolResult` to give the model a short text and the client the full data:

```python
from bolt_mcp import ToolResult


@mcp.tool
async def article_stats(article_id: int) -> ToolResult:
    """Count the words in the title of an article."""
    words = len(ARTICLES[article_id]["title"].split())
    return ToolResult(
        content=f"The article has {words} words.",
        structured={"article_id": article_id, "words": words},
    )
```

```json
{"resultType": "complete", "content": [{"type": "text", "text": "The article has 2 words."}], "structuredContent": {"article_id": 1, "words": 2}, "isError": false}
```

`content` is a string or a list of MCP content blocks. `meta` becomes the `_meta` of the result.
`output_schema="auto"` cannot read a schema from `ToolResult`, so it raises `TypeError`. Give a dict.
Bolt does not check a result against `output_schema`.

### Report an error

A tool error is part of the result: `isError` is `true`. The model can read it and try again.
Raise `ToolError` for a message that the client may read:

```python
from bolt_mcp import ToolError


@mcp.tool
async def find_article(article_id: int) -> dict:
    """Return one article, or an error when it does not exist."""
    article = ARTICLES.get(article_id)
    if article is None:
        raise ToolError(f"No article with id {article_id}.")
    return article
```

```json
{"resultType": "complete", "content": [{"type": "text", "text": "No article with id 5."}], "isError": true}
```

Bolt hides the text of each other exception, because it can contain passwords, hosts or file paths.
The client gets `Tool 'get_article' failed.`, and Bolt logs the traceback on the `bolt_mcp._execute` logger.
For example, `get_article(article_id=9)` raises `KeyError`, and the client sees only that message.

To send the exception text during development, use `MCP("blog", mask_error_details=False)`.
Do not use it in production.

### Read the request

A tool with a `request` or `req` argument gets the Bolt `Request`.
The argument is not in the input schema.
`bolt_mcp.principal(request)` gives the authenticated caller:

```python
from bolt_mcp import principal

from django_bolt import Request


@mcp.tool
async def whoami(request: Request) -> dict:
    """Return the caller."""
    return principal(request)
```

On a mount with `auth=[JWTAuthentication()]`, a caller with a JWT of the user `ada` gets this structured result:

```json
{"user_id": "1", "is_staff": false, "is_superuser": false, "auth_backend": "jwt", "auth_backend_index": 0, "auth_claims": {"sub": "1", "exp": 1795316703, "iat": 1795313103, "is_staff": false, "is_superuser": false, "username": "ada"}}
```

For an anonymous caller, `principal()` gives `{}`.

Bolt makes a new request for each tool call, from the HTTP request to the MCP endpoint:

- `request.headers`, `request.cookies` and `request.META` come from the MCP request. `request.META["REMOTE_ADDR"]` is the address of the client, with the rules of `BOLT_TRUSTED_PROXIES`.
- `request.method` is `POST`, and `request.path` is the path of the MCP endpoint, for example `/mcp`. `request.query` is the query of the MCP endpoint.
- `request.context` is the principal of the call. `request.user` and `await request.auser()` give its user, as on a route with the same auth. With no user, they give Django's `AnonymousUser`.
- `request.body` is empty. The JSON-RPC message is not data of the tool.
- `request.state` is an empty dict for each call.

A tool with a `Context` argument gets the same request as `ctx.request`.

## Write a resource

A resource is data that the client reads by its URI. The function returns the text:

```python
@mcp.resource("blog://style-guide", name="style-guide", mime_type="text/markdown")
async def style_guide() -> str:
    """The writing rules of the blog."""
    return "# Style guide\n\nUse short sentences."
```

`@mcp.resource(uri, *, name=None, mime_type="text/plain", description=None, meta=None)` takes these options.
`name` defaults to the function name, and `description` to the docstring.
`meta` is sent as `_meta` of the contents. MCP Apps read settings from it, for example `{"ui": {"csp": {...}}}`.

### Read a resource with parameters

A URI with `{name}` parts registers a resource template.
The function arguments must have the same names as the parts:

```python
import msgspec


@mcp.resource("articles://{article_id}", mime_type="application/json")
async def article_resource(article_id: int) -> str:
    """One article as JSON."""
    return msgspec.json.encode(ARTICLES[article_id]).decode()
```

The client finds the template with `resources/templates/list`.
A read of `articles://1` converts `1` to `int` and gives:

```json
{"resultType": "complete", "ttlMs": 0, "cacheScope": "private", "contents": [{"uri": "articles://1", "mimeType": "application/json", "text": "{\"id\":1,\"title\":\"Hello Bolt\",\"published\":true}"}]}
```

Each part matches one path segment. Different names in the URI and the function raise `ValueError`.

A resource error is a JSON-RPC error, not a result.
Bolt hides the text of an exception and logs it on the `bolt_mcp._dispatch` logger.
The client gets a message such as `Resource 'articles://1' failed.`

A `KeyError` or another `LookupError` from the function gives the error `Unknown resource: 'articles://9'`, and Bolt does not log it.
To report a missing item on purpose, raise `JsonRpcError`. See [Add middleware](#add-middleware).

## Write a prompt

A prompt is a message template that the user selects in the client:

```python
@mcp.prompt
async def review_article(title: str, tone: str = "friendly") -> str:
    """Ask for a review of an article."""
    return f"Review the article '{title}' in a {tone} tone."
```

A string becomes one user message.
A function can also return a list of MCP message dicts, for example `[{"role": "user", "content": {"type": "text", "text": "..."}}]`.
The arguments come from the signature. An argument with no default is required.

An MCP client sends each prompt argument as a string.
Declare each argument as `str`. An `int` argument refuses the string `"1"` with an invalid-params error.

## Report progress and log messages

Add a `Context` argument to a tool. The argument is not in the input schema:

```python
import asyncio

from bolt_mcp import Context


@mcp.tool
async def reindex(ctx: Context) -> dict:
    """Rebuild the search index of the articles."""
    for step in range(1, 4):
        await asyncio.sleep(0.5)
        await ctx.report_progress(step, 3, message=f"Batch {step} of 3")
    await ctx.info("Index rebuilt")
    return {"indexed": len(ARTICLES)}
```

The client gets each notification while the tool runs, then the result:

```text
data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"message":"Batch 1 of 3","progress":1.0,"progressToken":"p1","total":3.0}}

data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"message":"Batch 2 of 3","progress":2.0,"progressToken":"p1","total":3.0}}

data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"message":"Batch 3 of 3","progress":3.0,"progressToken":"p1","total":3.0}}

data: {"jsonrpc":"2.0","method":"notifications/message","params":{"data":"Index rebuilt","level":"info"}}

data: {"jsonrpc":"2.0","id":1,"result":{"resultType":"complete","content":[{"type":"text","text":"{\"indexed\":2}"}],"structuredContent":{"indexed":2},"isError":false}}
```

- `ctx.report_progress(progress, total=None, message=None)` sends a progress notification. Bolt drops it when the client sent no `progressToken`.
- `ctx.debug()`, `ctx.info()`, `ctx.warning()` and `ctx.error()` send a log message. A client of the 2026-07-28 revision gets it only when its request sets a log level, and only at that level or above.
- `ctx.read_resource(uri)` reads a resource of this server and returns its text.
- `ctx.meta` is the `_meta` object of the request.

## Ask the user for input

`ctx.elicit(message, schema=None)` asks the user a question in the client:

```python
@mcp.tool
async def publish_article(article_id: int, ctx: Context) -> dict:
    """Publish an article after the user confirms."""
    answer = await ctx.elicit(f"Publish article {article_id}?")
    if answer["action"] != "accept":
        return {"published": False}
    return {"published": True, "article_id": article_id}
```

The answer has an `action`: `accept`, `decline` or `cancel`.
To ask for data, give a JSON Schema of an object as `schema`. The data is then in `answer["content"]`.

The way this works depends on the protocol revision of the client:

- A 2026-07-28 client: the tool call ends with an `input_required` result. The client asks the user, then calls the tool again with the answer. **The tool runs again from the start.** The earlier `elicit()` calls return the answers at once.
- An earlier client: the tool waits while the client asks the user. This needs a session, so use the default mode and one process.

!!! warning
    For a 2026-07-28 client, the code before an `elicit()` runs one time for each answer.
    Put side effects after the last `elicit()`, or check `ctx.is_replay`.
    When the order of the `elicit()` calls can change, give each call a fixed `key=`.

Bolt signs the state of the call with `SECRET_KEY`, and binds it to the tool, the arguments and the caller.
A changed state gets an error.

`ctx.sample()` asks the LLM of the client for a completion.
The 2026-07-28 revision removed it, so it works only with an earlier client that supports sampling.
Otherwise it raises `McpClientError`, and the client gets the message as a tool error.

## Run a long tool as a task

A task lets a tool run longer than one request (the MCP Tasks extension, SEP-2663).
Add `task=True` to the tool:

```python
import asyncio

from bolt_mcp import Context


@mcp.tool(task=True, ttl_ms=600_000, poll_interval_ms=2_000)
async def export_articles(ctx: Context) -> dict:
    """Export the articles to a file."""
    await ctx.report_progress(1, 2, message="Reading the articles")
    await asyncio.sleep(5)
    answer = await ctx.elicit(f"Write {len(ARTICLES)} articles?")
    if answer["action"] != "accept":
        return {"exported": 0}
    return {"exported": len(ARTICLES)}
```

A 2026-07-28 client that declares the `io.modelcontextprotocol/tasks` extension in its request gets a task at once:

```json
{"resultType": "task", "taskId": "786512e2-9e0d-44bd-8f29-789f320fe840", "status": "working",
 "createdAt": "2026-11-26T10:30:00+00:00", "lastUpdatedAt": "2026-11-26T10:30:00+00:00",
 "ttlMs": 600000, "pollIntervalMs": 2000}
```

The tool runs on.
The client sends `tasks/get` with the `taskId` until the status is `completed`, `failed` or `cancelled`.
A `completed` task has the tool result in `result`. A tool error is a `completed` task with `isError: true` in its result.
A `failed` task has a JSON-RPC error in `error`.
Another client gets the tool result, as for any tool. The extension does not apply to a client of an earlier revision.

- `ttl_ms` is the life of the task from its creation. The default is 300000 (5 minutes). When the TTL ends first, the task becomes `failed`, and Bolt cancels the tool. A result that comes after the TTL also makes the task `failed`.
- Bolt keeps a finished task for one more TTL. The next call to the tasks of the mount then deletes it: no timer does. A later `tasks/get` gets the error `-32602`.
- `poll_interval_ms` is the poll interval that Bolt suggests to the client. The default is 1000.
- `ctx.report_progress()` and the log methods set the `statusMessage` of the task. A log message sets it at `info` and above, unless the request sets a log level.
- `ctx.elicit()` does not end the call. The task becomes `input_required`, with the question in `inputRequests`. The client answers with `tasks/update`, and the tool continues from the same line. It does not run again from the start.
- When the tool stops waiting for an answer, for example with `asyncio.wait_for()`, the task becomes `working` again. A later answer to that question has no effect.
- Bolt does not check an answer against the `schema` of `ctx.elicit()`, in a task or in a plain call. Check the answer in the tool.
- `ctx.sample()` raises `McpClientError`, as for each 2026-07-28 client.
- `ctx.task_id` is the task id. It is `None` when the call is not a task.
- `tasks/cancel` makes the task `cancelled` at once, and Bolt cancels the coroutine of the tool. A `tasks/cancel` after the end of the task has no effect. When the cancel comes before the tool started, the tool does not run.
- A stop of the server (`SIGTERM`) cancels each running task. `runbolt` waits up to 5 seconds for the coroutines to end, so their `except` and `finally` blocks run. `SIGINT` does not wait. These limits apply to `async def` tools only.

!!! warning "A sync tool does not stop"
    A `def` tool runs in a thread of the default thread pool. Bolt cannot stop a thread.
    After a cancel or the end of the TTL, the function runs to its end, and Bolt discards the result.
    At a stop of the server, the process exits only after the function returns, also on `SIGINT`.
    Write a long tool as `async def` when it must stop.

Bolt limits the tasks that a mount keeps in memory, running and finished:

- `MCP(max_tasks=1000)` limits the tasks of the mount. A call over the limit gets the tool error `Too many tasks on this server. Try again later.`
- `MCP(max_tasks_per_principal=100)` limits the tasks of one principal, so one caller cannot take every slot. A call over the limit gets the tool error `Too many tasks for this caller. Try again later.`
- A finished or cancelled task holds its slot until Bolt deletes it, one TTL after its end.
- Bolt does not limit the size of a tool result, for a task or for a plain call. A task keeps its result in memory until Bolt deletes it. Thus 1000 results of 8 MiB take 8 GiB.

A refused call is a tool result with `isError: true`, not a JSON-RPC error.

Only the caller that created a task can read, answer or cancel it.
Bolt compares the principal of each `tasks/*` request with the principal of the `tools/call`.
The principal is the user id and the type of the authentication backend: `jwt`, `api_key` or `session`.
Two JWT backends on one mount have the same type. Thus one `sub` from two JWT backends is one principal, and each caller can read and cancel the tasks of the other.
Do not put two JWT issuers that give the same `sub` to different users on one task mount.
Another caller gets `-32602` with `Unknown task`, as for an id that does not exist.
Callers without a user id share one principal: all callers without authentication are one, and all JWT tokens without `sub` are one.
The limit per principal does not keep them apart.
On a mount without `auth=`, the task id is the only protection. It is a random UUID, so do not show it to other users.

!!! warning "Tasks need one process"
    A `tasks/get` must reach the process that runs the task.
    With `--processes 2` or more, the kernel can give the request to another process.
    Worker recycling (`--max-rss`, `--workers-lifetime`) starts a new process before the old one stops.
    Thus `runbolt` refuses to start with these options when a mount has a task tool.
    The check covers `--processes`, `--max-rss` and `--workers-lifetime` only.
    Two `runbolt` processes on one port, for example with `DJANGO_BOLT_REUSE_PORT=1`, start, and each misses the tasks of the other.
    Send all MCP traffic of a mount with task tools to one process.
    The worker threads of one process (`--workers`) share its tasks.
    A restart of the process deletes its tasks.

## Add middleware

MCP calls do not go through Bolt or Django HTTP middleware.
Use MCP middleware for logging, metrics and tracing of each call:

```python
import logging
import time

from bolt_mcp import ToolCall

logger = logging.getLogger("blog.mcp")


@mcp.tool_middleware
async def log_tool_calls(call: ToolCall, call_next) -> dict:
    started = time.perf_counter()
    result = await call_next()
    elapsed_ms = (time.perf_counter() - started) * 1000
    logger.info("tools/call %s error=%s %.1f ms", call.name, result["isError"], elapsed_ms)
    return result
```

A `ToolCall` has these attributes:

- `name`: the tool name.
- `arguments`: the arguments as the client sent them, before the check.
- `meta`: the `_meta` of the request, for example with `traceparent`. The client sets it, so do not trust it.
- `principal`: the same dict as `principal(request)`.

`call_next()` runs the tool and returns the result dict. A tool exception is already an `isError` result there.
The middleware returns that dict or another dict.
An exception in the middleware gets the same treatment as a tool exception.

Bolt refuses a call to an unknown tool, or a call that fails authentication or the guards, before the middleware runs.
The first middleware that you register runs outermost.

`@mcp.resource_middleware` runs around each `resources/read`, and gets a `ResourceRead` with `uri`, `meta` and `principal`.
`@mcp.prompt_middleware` runs around each `prompts/get`, and gets a `PromptGet` with `name`, `arguments`, `meta` and `principal`.
To refuse a read or a prompt, raise `JsonRpcError`:

```python
from bolt_mcp import JsonRpcError, ResourceRead


@mcp.resource_middleware
async def staff_only_drafts(read: ResourceRead, call_next) -> dict:
    if read.uri.startswith("drafts://") and not read.principal.get("is_staff"):
        raise JsonRpcError("Resource not found", kind="resource_not_found")
    return await call_next()
```

```json
{"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "Resource not found"}}
```

`kind="invalid_params"` (the default) gives code -32602.
`kind="resource_not_found"` gives -32002 to an earlier client and -32602 to a 2026-07-28 client.
Bolt does not hide the message of a `JsonRpcError`.

Register each middleware before `mount_mcp()`. A later registration raises `RuntimeError`.
A middleware must be an `async def` function, else Bolt raises `TypeError`.

## Trace calls with OpenTelemetry

`bolt_mcp.otel.instrument()` makes one OpenTelemetry span for each `tools/call`, `resources/read` and `prompts/get`.
Install the `otel` extra. It installs `opentelemetry-api`:

```bash
pip install "bolt-mcp[otel]"
```

Call `instrument(mcp)` before you register your own middleware:

```python title="blog/api.py"
from bolt_mcp import MCP
from bolt_mcp.otel import instrument

from django_bolt import BoltAPI

api = BoltAPI()
mcp = MCP("blog", "1.0.0")
instrument(mcp)


@mcp.tool
async def get_article(article_id: int) -> dict:
    """Return one article by its id."""
    return {"id": article_id, "title": "Hello Bolt"}


api.mount_mcp(mcp)
```

The spans go to the global tracer provider. Set it up with the OpenTelemetry SDK, or give `instrument(mcp, tracer_provider=...)`.
With no tracer provider, the OpenTelemetry API makes no spans.

Each span is a `SERVER` span with the name `{method} {target}`, for example `tools/call get_article`.
The target is the tool name or the prompt name.
A `resources/read` span has the name `resources/read`, because a URI can contain an id.
The parent of the span is the `traceparent` and `tracestate` in the request `_meta`.
Bolt reads them with the global propagator.

The span has these attributes of the [OpenTelemetry semantic conventions for MCP](https://opentelemetry.io/docs/specs/semconv/gen-ai/mcp/):

| Attribute | Value |
| --- | --- |
| `mcp.method.name` | `tools/call`, `resources/read` or `prompts/get` |
| `gen_ai.tool.name` | The tool name, for `tools/call` |
| `gen_ai.operation.name` | `execute_tool`, for `tools/call` |
| `mcp.resource.uri` | The URI, for `resources/read`, with no userinfo |
| `gen_ai.prompt.name` | The prompt name, for `prompts/get` |
| `error.type` | The kind of error of a failed call |

A failed call sets `error.type` and the `ERROR` status:

- `tools/call`: Bolt changes an exception in a tool into an `isError` result before the middleware gets it. Thus `error.type` is `tool_error`.
- `resources/read` and `prompts/get`: `error.type` is the class name of the exception, for example `ValueError`. An unknown URI or prompt, or invalid arguments, gives `JsonRpcError`.
- An exception in middleware that runs in the span gives its class name, for each method.

`mcp.resource.uri` never has userinfo (`user:password@`).
Bolt does not record a URI that it cannot parse.

The span is the current span while the tool runs, also for a sync tool. Thus a span that a tool makes is a child of the MCP span.

The span always has the tool name, the prompt name, and the scheme, host, path and query keys of a URI.
It does not record the tool arguments, the tool result, the text of an exception or the query values of a URI.
In `mcp.resource.uri`, each query value is `REDACTED`, and the fragment (`#...`) is removed.
For example, `files://q3?access_token=abc&page=2` gives `files://q3?access_token=REDACTED&page=REDACTED`.

To record this content, set `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=true` before the `instrument()` call.
The span then has `gen_ai.tool.call.arguments` and `gen_ai.tool.call.result` as JSON.
It also gets an `exception` event, with the message and the stack trace, for each exception in the span.
`mcp.resource.uri` then has the URI as the client sent it, without the userinfo.
Arguments, results, exception messages and URIs can contain personal data. Turn this on only where your traces can keep it.

`instrument()` registers middleware, so the order rule of middleware applies.
Middleware that you register after `instrument()` runs in the span. Middleware that you register before it runs out of the span.
A second `instrument()` call on one server raises `ValueError`.

These limits apply:

- The parent of the span comes only from the request `_meta`. A span that is current in your own middleware does not become the parent.
- Bolt refuses some calls before the middleware runs. Examples are a call to an unknown tool, a call that fails authentication or the guards, and a malformed request. These calls get no span, so their JSON-RPC errors do not show as error spans.
- Bolt does not set `mcp.session.id`, `mcp.protocol.version` or `jsonrpc.request.id`, because MCP middleware does not get these values.

## Expose existing routes as tools

Give the handlers of existing routes to `expose`. This call replaces the `mount_mcp()` call of the first example, because a second mount at `/mcp` raises `ValueError`:

```python
@api.get("/articles/{article_id}")
async def read_article(article_id: int) -> dict:
    """Read one article."""
    return ARTICLES[article_id]


api.mount_mcp(mcp, expose=[read_article])
```

The tool name is the function name, and the description is the docstring.
The path, query, header and cookie parameters, and the body, become the tool arguments.

An exposed route keeps its `auth` and its guards, also the defaults from `BOLT_AUTHENTICATION_CLASSES` and `BOLT_DEFAULT_PERMISSION_CLASSES`.
Each call of the tool runs them on the headers of the request to the MCP endpoint, as for an HTTP request to the route.
The auth and the guards of the mount run first, and do not replace those of the route.

- A call that the route refuses gets the error result `Permission denied for tool 'read_article'`. The handler does not run.
- `tools/list` does not show the tool to a caller that the route refuses.
- Tool middleware gets the principal from the auth of the route.

A route with a `revocation_store` or a `revoked_token_handler` also checks revocation on each tool call.
The check is the same as for an HTTP request to the route, and it runs before tool middleware.
A revoked token gets `Permission denied for tool 'read_article'`, and the handler does not run.
An error of the store gives an error result, and Bolt logs the traceback.
`tools/list` does not check revocation, because the check needs a store lookup for each tool.
Thus a revoked token can still see the tool in the list, but it cannot call the tool.

A handler with a `request` or `req` argument gets the request of the tool call, as an `@mcp.tool` does.
See [Read the request](#read-the-request).
`request.context` is the principal from the auth of the route, so `request.user` and `await request.auser()` give the same user as over HTTP.
A public route has the guard `AllowAny` from `BOLT_DEFAULT_PERMISSION_CLASSES` and no backend, so it has no principal.
Thus `request.user` is `AnonymousUser`, also on a mount with `auth`.
A route with `auth=[]` and `guards=[]` has no gate, so it gets the principal of the mount.
The path parameters of the route are tool arguments, so `request.params` is empty.

**Behavior change:** a tool call cannot run middleware.
Thus `mount_mcp()` raises `ValueError` for an exposed route with `@rate_limit`, Python middleware or Django middleware.
This includes the middleware of the API and of the router, and a route with `SessionAuthentication`.
The error names the route and the middleware.
Write an `@mcp.tool(guards=...)` for such an operation.
The guards of a tool do not limit the rate of calls.
If the route has `@rate_limit`, add an equal limit for the tool, for example in tool middleware or at a gateway.

### The result of an exposed route

The tool result holds the body that HTTP sends for the route.
Bolt serializes the return value with the response handlers of the route.
Thus the `response_model`, the return annotation and `validate_response` apply, as over HTTP.
A field that HTTP removes from the body is not in the tool result.

```python
import msgspec


class PublicUser(msgspec.Struct):
    name: str


@api.get("/users/{user_id}", response_model=PublicUser)
async def read_user(user_id: int) -> dict:
    return {"name": "a", "password_hash": "..."}


api.mount_mcp(mcp, expose=[read_user])  # The tool result is {"name": "a"}.
```

| HTTP response of the route | Tool result |
|---|---|
| 2xx with a JSON body | `structuredContent` is the body. A body that is not an object goes in `{"result": ...}`. The text content is the HTTP body. |
| 2xx with a `text/*` body | Text content only |
| 2xx with no body, for example 204 | No content |
| 3xx, 4xx or 5xx status, for example a `JSON(..., status_code=404)` or a `(404, data)` tuple | An error result with the HTTP body as its text |
| A value that fails response validation (HTTP 500) | An error result. Bolt logs the error. With `mask_error_details` (the default), the text is `Tool 'read_user' failed.` |
| Any other body, for example `bytes`, or a stream or a file | An error result. Bolt logs the error. |

A tool result has no headers and no cookies.
Thus Bolt does not send the headers and the cookies of the response.

A route that validates its body against one `msgspec.Struct` gets that schema as the `outputSchema` of the tool.
msgspec has no JSON Schema for some types that Bolt encodes, such as `IPv4Address` or `Path`.
A route with such a field in its `Struct` has no `outputSchema`.
Each other route has no `outputSchema`.
When a tool has an `outputSchema`, a success result with a different body is an error result.
An example is a `PlainText` return from a route with `response_model=PublicUser`.

`mount_mcp()` exposes only the routes that you name.
A handler that is not a route of the API, a handler with `File`, `Form` or `Depends` parameters, or a duplicate tool name raises `ValueError`.
A tool call cannot resolve a dependency. Write an `@mcp.tool` for such an operation.
A route that declares a stream or a file also raises `ValueError`.
For example, a generator handler, a stream return annotation, a `StreamingResponse` or `FileResponse` annotation, or `response_class=EventSourceResponse`.
`expose_routes()` with patterns skips these routes.
A route that returns a stream or a file with no such declaration passes registration. Each call of its tool gives an error result.

To change the name or the description, use `@expose_as_tool`:

```python
from bolt_mcp import expose_as_tool


@api.get("/articles/{article_id}/comments")
@expose_as_tool(name="list_comments", description="List the comments of an article.")
async def article_comments(article_id: int) -> list[dict]:
    return []
```

`expose_routes(mcp, api, include=["/articles/*"], methods=("GET",))` exposes the routes with `@expose_as_tool` that match the patterns.
Call it before `mount_mcp()`. `only_marked=False` also exposes the routes without the decorator.

## Require authentication

### Use Bolt authentication

Give `auth` and `guards` to `mount_mcp()`, as for a route:

```python
from django_bolt.auth import IsAuthenticated, JWTAuthentication, Requires

private = MCP("blog-admin")


@private.tool(guards=[Requires("is_staff", True)])
async def delete_article(article_id: int) -> dict:
    """Delete an article. Staff only."""
    return {"deleted": article_id}


api.mount_mcp(private, "/mcp-admin", auth=[JWTAuthentication()], guards=[IsAuthenticated()])
```

- `auth` reads the credential. It does not refuse a request with no credential.
- `guards` of the mount refuse a request before the protocol runs. A request with no valid token gets `401`.
- `guards` of a tool hide the tool in `tools/list` for a caller that fails them. A call gets the error result `Permission denied for tool 'delete_article'`.

With `auth` and no mount `guards`, one endpoint serves public and private tools.
An anonymous client sees only the tools that it can call.

A mount with no `auth` uses `BOLT_AUTHENTICATION_CLASSES`.
`SessionAuthentication` does not work on an MCP mount, because Django middleware does not run there.

### Verify tokens from your identity provider

Use `ProtectedResource` when an OAuth 2.1 authorization server, for example Auth0 or Keycloak, issues the tokens:

```python
from bolt_mcp import ProtectedResource


def verify_token(token: str) -> dict | None:
    # Check the signature, the audience and the expiry with your provider.
    return None


api.mount_mcp(
    mcp,
    oauth=ProtectedResource(
        resource_url="https://blog.example.com/mcp",
        authorization_servers=["https://login.example.com"],
        required_scopes=("articles:read",),
        token_verifier=verify_token,
    ),
)
```

`token_verifier` is a `def` function. It gets the bearer token and returns the claims as a dict, or `None` to refuse the token.
Bolt reads `sub`, `is_staff`, `is_superuser` and `permissions` from the claims for the guards.
Each claim needs its JSON type, as for a token on a route. A `sub` of another JSON type gets 401.
A `null` `sub` counts as a missing `sub`: the session has no user.
`is_staff` and `is_superuser` grant only for `true`, and `permissions` only as a list of strings.
A tool guard on a claim of another type refuses the call.
See [Give each claim its JSON type](authentication.md#give-each-claim-its-json-type).
With `required_scopes`, the `scope` or `scp` claim must have each scope.

Bolt serves the metadata of [RFC 9728](https://www.rfc-editor.org/rfc/rfc9728) at `/.well-known/oauth-protected-resource/mcp`.
A request with no valid token gets `401` with a `WWW-Authenticate` header that points to it.
A client then finds the authorization server and starts the OAuth flow.

With `oauth`, Bolt ignores the `guards` of the mount. Use tool guards.

### Allow anonymous calls with `ProtectedResource`

Set `allow_anonymous=True` to serve public and private tools on one endpoint:

```python
from bolt_mcp import MCP, ProtectedResource

from django_bolt.auth import IsAuthenticated

travel = MCP("travel")


@travel.tool
async def plan_journey(origin: str, destination: str) -> dict:
    """Plan a journey. Anyone can call this tool."""
    return {"from": origin, "to": destination}


@travel.tool(guards=[IsAuthenticated()])
async def my_trips() -> dict:
    """List the trips of the user. The user must sign in."""
    return {"trips": []}


def verify_token(token: str) -> dict | None:
    # Check the signature, the audience and the expiry with your provider.
    return None


api.mount_mcp(
    travel,
    "/mcp/travel",
    oauth=ProtectedResource(
        resource_url="https://travel.example.com/mcp/travel",
        authorization_servers=["https://login.example.com"],
        token_verifier=verify_token,
        allow_anonymous=True,
    ),
)
```

- A request with no `Authorization` header runs with no principal. `token_verifier` does not run.
- A request with an `Authorization` header must have a valid bearer token. Bolt gives the token to `token_verifier`, as without `allow_anonymous`. A token that `token_verifier` refuses, an empty token and another scheme get `401`. The call never runs as anonymous.
- Tool guards decide which tools need a user. An anonymous client does not see `my_trips` in `tools/list`.
- An anonymous call to `my_trips` gets `401` with the `WWW-Authenticate` header of the mount. The client can then sign in and call again. This applies to each tool whose guards refuse a request with no credential, for example `IsAuthenticated()` or `Requires(...)`.
- A signed-in client that a tool guard refuses gets the error result `Permission denied for tool 'my_trips'`, as before. A new sign-in does not help this client.
- Bolt serves the metadata of RFC 9728 as before, so a client can find the authorization server and sign in.

Use this when Rust cannot check the tokens, for example opaque tokens that need the introspection of the provider ([RFC 7662](https://www.rfc-editor.org/rfc/rfc7662)).
For a JWT that a key or a JWKS can check, `auth=[JWTAuthentication(...)]` with no mount guards also serves public and private tools, and checks the token in Rust.

### Run the built-in authorization server

`AuthorizationServer` makes your Django project the OAuth 2.1 authorization server.
A client, for example Claude.ai or Claude Code, then signs in the user one time and refreshes the token itself.
The user signs in with a Django username and password.

Add the app to the settings and create its tables:

```python title="settings.py"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django_bolt",
    "bolt_mcp.oauth",
]
```

```bash
python manage.py migrate
```

Mount the server with it:

```python
from bolt_mcp import AuthorizationServer

api.mount_mcp(mcp, oauth=AuthorizationServer(issuer="https://blog.example.com"))
```

Each request to `/mcp` then needs a token:

```bash
curl -i -X POST localhost:8000/mcp
```

```text
HTTP/1.1 401 Unauthorized
content-length: 25
www-authenticate: Bearer resource_metadata="https://blog.example.com/.well-known/oauth-protected-resource/mcp"
content-type: application/json

{"detail":"Unauthorized"}
```

Set `issuer` to the exact public origin of the server, for example `https://blog.example.com`.
Clients compare it byte by byte, and each token holds it.
Without `issuer`, the default is `http://localhost:8000`, and Python shows a warning.

The server adds these routes:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/.well-known/oauth-authorization-server` | Authorization server metadata (RFC 8414) |
| `GET` | `/.well-known/oauth-protected-resource/mcp` | Resource metadata (RFC 9728) |
| `POST` | `/oauth/register` | Dynamic client registration (RFC 7591) |
| `GET`, `POST` | `/oauth/authorize` | Sign-in and consent pages |
| `POST` | `/oauth/token` | Gives access tokens and refresh tokens |
| `POST` | `/oauth/revoke` | Revokes a token (RFC 7009) |

The access tokens are HS256 JWTs, signed with `SECRET_KEY`.
They have the claims that Bolt auth reads, so tool guards work as with `JWTAuthentication`.
The server requires PKCE with S256, and it accepts only the exact redirect URIs of a client.
It stores codes and refresh tokens as SHA-256 hashes. A reused refresh token revokes its chain.

Set the options as keyword arguments, or as class attributes of a subclass:

| Option | Default | Effect |
| --- | --- | --- |
| `issuer` | `None` (`http://localhost:8000`) | The public origin. The `iss` claim and the base of each URL. |
| `resource_url` | `issuer` + mount path | The resource and the `aud` claim of the tokens. |
| `scopes_supported` | `("mcp",)` | The scopes in the metadata. |
| `required_scopes` | `()` | The scopes that a token needs for `/mcp`. |
| `access_token_ttl` | `3600` | Seconds that an access token is valid. |
| `refresh_token_ttl` | `2592000` | Seconds that a refresh token is valid (30 days). |
| `auth_code_ttl` | `300` | Seconds that an authorization code is valid. |
| `jwt_secret` | `None` (`SECRET_KEY`) | The signing key. |
| `jwt_algorithm` | `"HS256"` | The signing algorithm. |
| `auto_consent` | `False` | Skip the consent page right after the user signs in. |
| `allow_dynamic_registration` | `True` | Serve `/oauth/register`. |
| `endpoint_prefix` | `"/oauth"` | The prefix of the authorize, token, register and revoke routes. |

Override a method in a subclass to change the behavior:

```python
class BlogAuthorizationServer(AuthorizationServer):
    issuer = "https://blog.example.com"
    access_token_ttl = 1800

    def get_extra_claims(self, user, *, scopes: list[str], client_id: str) -> dict:
        return {"username": user.get_username()}


api.mount_mcp(mcp, oauth=BlogAuthorizationServer())
```

| Method | Bolt calls it | Override it to |
| --- | --- | --- |
| `get_extra_claims(user, *, scopes, client_id)` | When it makes a token | Add claims, for example a tenant or a role |
| `async authenticate(username, password)` | When the user signs in | Use another user store, or add a second factor |
| `async resolve_user(request)` | On each `/oauth/authorize` | Find the signed-in user in another way |
| `async load_user(user_id)` | When it makes a token | Load the user in another way |
| `render_login(params, *, error=None)` | When no user is signed in | Show your own sign-in page |
| `render_consent(params, *, client_name, username)` | When a user is signed in | Show your own consent page |
| `redirect_uri_allowed(registered, redirect_uri)` | On `/oauth/authorize` | Change how redirect URIs match |
| `code_redirect_response(redirect_url)` | After consent | Change how the code goes to the client |

A client that runs on a server, for example Claude.ai, cannot reach `localhost`.
For a test, use a public HTTPS tunnel, and set `issuer` to its URL.

## Deploy the server

A client of the 2026-07-28 revision sends each request with all its state.
Bolt serves it in each mode and in each process.
An earlier client uses a session, and the `MCP()` options set how Bolt serves it:

| Mode | Option | Sessions | Live `elicit()` and `sample()` | More than one process |
| --- | --- | --- | --- | --- |
| Stateful (default) | `MCP("blog")` | Yes | Yes | Only with sticky sessions |
| JSON response | `MCP("blog", json_response=True)` | No | No | Yes |
| Stateless | `MCP("blog", stateless=True)` | No | No | Yes |

- **Stateful** keeps each session in the memory of one process. Run `runbolt --processes 1`, or a load balancer that sends a session to the same process.
- **JSON response** answers a request with one `application/json` object. A tool that sends notifications still gets an event stream.
- **Stateless** answers each request with an event stream, and has no `GET` stream.

A tool with `task=True` needs one process in each mode. See [Run a long tool as a task](#run-a-long-tool-as-a-task).

Set the public host names of the server with `allowed_hosts`.
The check protects a local server from DNS rebinding:

```python
api.mount_mcp(mcp, allowed_hosts=["blog.example.com"])
```

A host without a port matches each port.
Another `Host` gets `403` with `Forbidden: Host header is not allowed`.
`allowed_hosts=[]` turns off the check. Use it only behind a proxy that checks the host.
`allowed_origins=["https://app.example.com"]` also checks the `Origin` header of a browser request.

`mount_mcp()` needs `SECRET_KEY`. `BOLT_MAX_UPLOAD_SIZE` limits the request body.

`MCP()` takes these arguments:

| Argument | Default | Effect |
| --- | --- | --- |
| `name` | `"django-bolt"` | The server name in `serverInfo`. |
| `version` | `"0.1.0"` | The server version in `serverInfo`. |
| `title`, `website_url`, `icons` | `None` | More data in `serverInfo`. |
| `instructions` | `None` | Text that tells the model how to use the server. |
| `stateless` | `False` | See the modes above. |
| `json_response` | `False` | See the modes above. |
| `list_ttl_ms` | `0` | The `ttlMs` cache hint on each list result. `0` asks for no cache. |
| `list_cache_scope` | `"private"` | The `cacheScope` hint: `"private"` or `"public"`. |
| `mask_error_details` | `True` | Hide the text of an exception from the client. |
| `max_tasks` | `1000` | The tasks that the mount keeps in memory, running and finished. |
| `max_tasks_per_principal` | `100` | The tasks of one principal in that limit. |

`api.mount_mcp(mcp, path="/mcp", *, auth=None, guards=None, oauth=None, expose=None, allowed_hosts=None, allowed_origins=None)` mounts the server.
`bolt_mcp.mount_mcp(api, mcp, ...)` does the same.
A second server at the same path raises `ValueError`.

## Test the server

`TestClient` sends requests through the MCP endpoint in the same process.
It allows its own host, so the host check passes.
Send requests of the 2026-07-28 revision. Each request is complete, so a test needs no session:

```python title="blog/tests.py"
import json

from django_bolt.testing import TestClient

from blog.api import api

MCP_META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "pytest", "version": "1.0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


def call_tool(client: TestClient, name: str, arguments: dict) -> dict:
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments, "_meta": MCP_META},
        },
        headers={
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": "tools/call",
            "Mcp-Name": name,
        },
    )
    assert response.status_code == 200
    events = [line[len("data: ") :] for line in response.text.splitlines() if line.startswith("data: ")]
    return json.loads(events[-1])["result"]


def test_get_article():
    with TestClient(api) as client:
        result = call_tool(client, "get_article", {"article_id": 1})
    assert result["isError"] is False
    assert result["structuredContent"] == {"id": 1, "title": "Hello Bolt", "published": True}
```

The `Mcp-Method` and `Mcp-Name` headers must match the body.
For `resources/read`, `Mcp-Name` is the URI. For `prompts/get`, it is the prompt name.
For `tasks/get`, `tasks/update` and `tasks/cancel`, it is the task id.
To test a guarded tool, add an `Authorization` header with a token.

## Supported MCP methods

Bolt serves `server/discover`, `tools/list`, `tools/call`, `resources/list`, `resources/read`, `resources/templates/list`, `prompts/list`, `prompts/get` and `subscriptions/listen`.
When a tool has `task=True`, it also serves `tasks/get`, `tasks/update` and `tasks/cancel` (the Tasks extension, SEP-2663).
`server/discover` then lists the extension. The `initialize` result of an earlier client does not, because the extension does not apply to it.
For an earlier client, it also serves `initialize`, `ping`, and the `GET` and `DELETE` requests of a session.
It speaks the 2026-07-28 revision, and each revision back to 2024-11-05.

Bolt does not serve `completion/complete`, `notifications/tasks` or list-changed notifications.
The lists of tools, resources and prompts do not change after the mount.

## See also

- [Authentication](authentication.md)
- [Permissions](permissions.md)
- [Server-Sent Events and streaming](sse.md)
- [Deployment](deployment.md)
- [Testing](testing.md)
- [MCP specification](https://modelcontextprotocol.io/specification)

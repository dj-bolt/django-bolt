---
description: Read path, query, header, cookie, form, file and JSON body values from typed handler arguments, and use the Request object.
---

# Requests

Bolt gives each argument of a handler a value from the request.
The name and the type hint of the argument set where the value comes from and its type.
Bolt converts and validates each value before the handler runs. A bad value gets a 422 response.

```python title="blog/api.py"
import msgspec

from django_bolt import BoltAPI

api = BoltAPI()


class ArticleIn(msgspec.Struct):
    title: str
    body: str
    published: bool = False


@api.post("/authors/{author_id}/articles")
async def create_article(author_id: int, article: ArticleIn, notify: bool = False) -> dict:
    return {
        "author_id": author_id,
        "title": article.title,
        "published": article.published,
        "notify": notify,
    }
```

```bash
curl -X POST "localhost:8000/authors/7/articles?notify=true" \
  -H "Content-Type: application/json" -d '{"title": "Hello", "body": "First post"}'
```

```json
{"author_id": 7, "title": "Hello", "published": false, "notify": true}
```

`author_id` is in the path, so it is a path parameter.
`article` is a `msgspec.Struct`, so it is the JSON body.
`notify` is a simple type, so it is a query parameter.

## How Bolt finds the source of an argument

Bolt applies these rules in order:

| The argument | Source |
| --- | --- |
| Has a marker from `django_bolt.params`, such as `Header()` | The source of the marker |
| Has a name that is in the path, such as `{author_id}` | Path |
| Is named `request` or `req` | The [`Request` object](#use-the-request-object) |
| Has a simple type (`str`, `int`, `float`, `bool`, `Decimal`, `UUID`, a date or time type, an `Enum`, a `Literal`), or a list of a simple type | Query string |
| Is a `msgspec.Struct`, a dataclass, or a list of them | JSON body |
| Is a `dict`, or another type that only JSON can hold, on a `POST`, `PUT` or `PATCH` route | JSON body |
| Anything else | Query string |

Put a marker in `Annotated` to choose the source:

```python
from typing import Annotated

from django_bolt.params import Header


@api.get("/whoami")
async def whoami(user_agent: Annotated[str, Header(alias="User-Agent")]) -> dict:
    return {"user_agent": user_agent}
```

The markers are `Path`, `Query`, `Header`, `Cookie`, `Form`, `File` and `Body`. See the [parameters reference](../ref/params.md).

A type that Bolt cannot build from text raises `TypeError` when you register the route.
An example is a `dict` query parameter on a `GET` route. The error names the handler, the argument and the type.

## Read path parameters

A path parameter has the name of a `{name}` part of the path. The type hint sets its type:

```python
@api.get("/articles/{article_id}")
async def get_article(article_id: int) -> dict:
    return {"id": article_id}
```

Add limits with `Path()`:

```python
from django_bolt.params import Path


@api.get("/articles/{article_id}/revisions/{number}")
async def get_revision(article_id: int, number: Annotated[int, Path(ge=1)]) -> dict:
    return {"article_id": article_id, "number": number}
```

```bash
curl localhost:8000/articles/3/revisions/0
```

```json
{"detail": [{"type": "validation_error", "loc": ["path", "number"], "msg": "Expected `int` >= 1", "input": 0}]}
```

A path parameter is always required. `Path(default=...)` raises `ValueError`.
[Routing](routing.md#read-path-parameters) shows the `{name:path}` form, which matches slashes.

## Read query parameters

An argument with a simple type is a query parameter. Give it a default to make it optional:

```python
@api.get("/articles")
async def list_articles(page: int = 1, search: str | None = None, tag: list[str] | None = None) -> dict:
    return {"page": page, "search": search, "tag": tag}
```

```bash
curl "localhost:8000/articles?page=2&search=django&tag=python&tag=web"
```

```json
{"page": 2, "search": "django", "tag": ["python", "web"]}
```

- An argument with no default is required. A request without it gets a 422.
- A `list`, `set`, `frozenset` or `tuple` takes each value of a repeated key. Another type takes the last value.
- A `bool` takes `true`, `false`, `1`, `0`, `yes`, `no`, `on` and `off`.
- A `+` in the query string is a space, as in Django. Send a literal `+` as `%2B`.

### Send typed values as text

Bolt converts the text of a path, query, header, cookie or form value to the type of the argument.
For `int`, `float`, `date`, `time` and `datetime`, Bolt reads the text as Python reads it, with `int()`, `float()` and `fromisoformat()`.
A single argument and a `list`, `set`, `frozenset`, `tuple[T]` or `tuple[T, ...]` of these types accept the same text.
This also applies to a field of a parameter model.
Other containers still give their items to msgspec, for example `tuple[int, int]` or `list[int | None]`.
msgspec converts `5.0` to an `int` and refuses `+5`.

| Type | Text | Examples |
| --- | --- | --- |
| `int` | An optional `+` or `-`, then ASCII digits. | `42`, `-7`, `+5`, `007`, `9223372036854775808` |
| `float` | An optional `+` or `-`, then digits with an optional point and exponent. Or `nan`, `inf` or `infinity` in any case. | `1.5`, `.5`, `-2e3`, `1e999`, `inf` |
| `date` | `YYYY-MM-DD` or `YYYYMMDD`. Or a week date: `YYYY-Www-D`, `YYYYWwwD`, `YYYY-Www` or `YYYYWww`. | `2024-01-15`, `20240115`, `2024-W03-1` |
| `time` | An optional `T`, then `HH`, `HH:MM`, `HH:MM:SS`, `HHMM` or `HHMMSS`. A fraction of the second can follow, after `.` or `,`. Then an optional offset: `Z`, or a sign and `HH`, `HHMM` or `HH:MM`. | `10:30`, `10:30:00.5`, `103000`, `10:30:00+05:30`, `10:30:00Z` |
| `datetime` | A `date`, then optionally `T`, `t` or one whitespace character and a `time` with no `T`. | `2024-01-15T10:30`, `2024-01-15 10:30:00Z`, `20240115T103000+0530` |

- A `datetime` or a `time` keeps the offset of its text. `Z`, `+00:00` and `-00:00` give `datetime.timezone.utc`. A text with no offset gives a naive value.
- A `date` alone gives a `datetime` at midnight.
- Bolt keeps the first six digits of a fraction, as Python does.
- An HTML `<input type="datetime-local">` sends `2024-01-15T10:30`. A `datetime` argument accepts it.
- An `int` has at most the digits of `sys.get_int_max_str_digits()`: 4300 by default, and never more than 4300. With the limit 0 (no limit in Python), Bolt uses 4300. Bolt reads the limit when the server starts. A later `sys.set_int_max_str_digits()` call has no effect.
- A process has one digit limit, as Python has one for each interpreter. The last server or test client that starts sets it.

Bolt refuses some text that Python reads:

- In a number: `_`, whitespace and digits that are not ASCII, as in `1_000`, ` 5` or `٣`.
- Between the date and the time: a character other than `T`, `t` or Unicode whitespace, as in `2024-01-15x10:30`. The characters `\x1c` to `\x1f` are refused too. Python's `str.isspace()` calls them whitespace, but Unicode does not.
- After a date in the basic format, two more characters, as in `0002121227`. `date.fromisoformat()` reads the first eight characters as `0002-12-12`.
- Hour 24 and a fraction of an hour or a minute, as in `24:00` or `10:30.5`. Python 3.12 and 3.14 read them differently.
- An offset with seconds, as in `+05:30:15` or `+05:30:00`. RFC 3339 has no seconds in an offset. The JSON encoder writes an offset in whole minutes, so a second would change the instant in a response.
- An offset with a minute of 60 or more, as in `+05:60`.
- Text between the time and the offset, as in `10:30:00 +05:00`.
- A NUL character, as in `2024-01-15T10:30:00\0`. Python stops at the NUL and reads the text before it.

A `bool`, a `UUID` and a `Decimal` still differ between a single argument and a `list[...]` argument:

| Type | Only a single argument accepts | Only a `list[...]` item accepts |
| --- | --- | --- |
| `bool` | `yes`, `no`, `on`, `off` | |
| `UUID` | `{...}` and `urn:uuid:...` | |
| `Decimal` | | `NaN`, `Infinity`, `_` and whitespace |

### Rename and limit a query parameter

Use `Query()` to read another key or to add limits:

```python
from django_bolt.params import Query


@api.get("/search")
async def search(
    q: Annotated[str, Query(alias="query", min_length=3)],
    page: Annotated[int, Query(ge=1)] = 1,
) -> dict:
    return {"q": q, "page": page}
```

```bash
curl "localhost:8000/search?query=dj"
```

```json
{"detail": [{"type": "validation_error", "loc": ["query", "query"], "msg": "Expected `str` of length >= 3", "input": "dj"}]}
```

`Query()` takes `gt`, `ge`, `lt`, `le`, `min_length`, `max_length` and `pattern`.
A `msgspec.Meta` in `Annotated` works the same way, for example `Annotated[int, msgspec.Meta(ge=1)]`.
A `Literal` takes only its values, and an `Enum` takes only the values of its members.

Write the default after `=`, not in the marker. `Annotated[str, Query("x")]` raises `TypeError`.
The marker can also be the default: `page: int = Query(1, ge=1)`.

## Read a JSON body

A `msgspec.Struct` argument reads the JSON body. Bolt decodes and validates it in one step:

```python
class ArticleIn(msgspec.Struct):
    title: str
    body: str
    published: bool = False


@api.post("/articles")
async def create_article(article: ArticleIn) -> dict:
    return {"title": article.title, "published": article.published}
```

A dataclass works the same way. A `list[ArticleIn]` reads a JSON array.
A `GET`, `HEAD`, `DELETE` or `OPTIONS` route cannot have a body argument. Bolt raises `TypeError` when you register it.

A request with no body gets a 422. Give the argument a default to make the body optional:

```python
@api.post("/articles/preview")
async def preview(article: ArticleIn | None = None) -> dict:
    return {"has_article": article is not None}
```

### Read a JSON object with no fixed fields

A `dict` argument on a `POST`, `PUT` or `PATCH` route reads a JSON object:

```python
@api.post("/events")
async def create_event(payload: dict) -> dict:
    return {"keys": sorted(payload)}
```

`dict[str, int]` also validates the keys and the values.

### Read one value from a JSON object

`Body(embed=True)` reads the value at the key of the argument name:

```python
from django_bolt.params import Body


@api.post("/articles/{article_id}/rating")
async def rate_article(article_id: int, stars: Annotated[int, Body(embed=True)]) -> dict:
    return {"article_id": article_id, "stars": stars}
```

This route reads `{"stars": 4}`. Use `Body(embed=True, alias="star-count")` to read another key.

### Read the raw body

`request.body` is the body as `bytes`:

```python
from django_bolt import Request


@api.post("/webhooks/mailer")
async def mailer_webhook(request: Request) -> dict:
    return {"size": len(request.body)}
```

### Stream a large body

`request.stream()` gives the body in chunks, as they arrive. Use it for a body that is too large for memory:

```python
import hashlib


@api.post("/backups")
async def upload_backup(request: Request) -> dict:
    digest = hashlib.sha256()
    async for chunk in request.stream():
        digest.update(chunk)
    return {"sha256": digest.hexdigest()}
```

In a sync handler, use `for`. Bolt runs the handler on a thread:

```python
@api.post("/backups/file")
def save_backup(request: Request) -> dict:
    with open("/tmp/backup.bin", "wb") as file:
        for chunk in request.stream():
            file.write(chunk)
    return {"saved": True}
```

A slow handler slows the client. Bolt keeps only a few chunks in memory.
When the client disconnects, the loop raises `ClientDisconnect`. Delete an incomplete file there.

`BOLT_MAX_UPLOAD_SIZE` limits this body too. The default is 1 MiB, so set a larger value.
A larger `Content-Length` gets `413` before the handler runs. A larger chunked body raises `RequestBodyTooLarge` in the loop, and the client gets `413`.
A client that sends nothing for `BOLT_BODY_STREAM_TIMEOUT` seconds gets `408`.

A `StreamingResponse` can read the body while it sends the response. After the first bytes of a `StreamingResponse`, the status cannot change.
When the upload then fails and the generator does not handle the exception, Bolt logs it and closes the connection.
The client thus gets an error, not a short body that looks complete.

A handler reads the body in one way. Bolt raises `TypeError` at registration when a handler or its dependencies use `request.stream()` and one of these:

- `request.body`
- A body, `Form()` or `File()` argument

In two cases the whole body goes to memory, and the loop gets one chunk:

- A Django middleware reads the body. `CsrfViewMiddleware` does this for a form that a client sends with `POST`.
- Only a helper function calls `request.stream()`. Write the call in the handler, and give the stream to the helper: `save(request.stream())`.

Middleware that runs on the event loop cannot read `request.body` on such a route. The read raises `RuntimeError`. This is true for async Bolt middleware and for async-only Django middleware.

## Read headers

Use `Header()`. Without an `alias`, Bolt reads the header with the argument name in lower case, with `-` for each `_`:

```python
@api.get("/articles/export")
async def export_articles(
    x_api_key: Annotated[str, Header()],
    x_page_size: Annotated[int, Header()] = 50,
) -> dict:
    return {"page_size": x_page_size}
```

This route reads `X-Api-Key` and `X-Page-Size`. Header names are not case-sensitive.
A typed header converts as a query parameter does:

```bash
curl localhost:8000/articles/export -H "X-Api-Key: secret" -H "X-Page-Size: abc"
```

```json
{"detail": "Header 'x-page-size': Invalid integer 'abc': expected a whole number such as 42 or -7"}
```

To read all the headers, use `request.headers`. It is a `dict` with lower-case names.

`request.META` has each header as `HTTP_` and the name in upper case, with `_` for each `-`.
`META` has no header with `_` in its name, as in Django's `runserver`, gunicorn and nginx.
Otherwise `X_Forwarded_For` from a client could replace the `X-Forwarded-For` of a proxy.
`request.headers` keeps such a header under its own name, so it cannot replace another header.

A header that the request sends more than once gives its last line. Bolt does not split a value at a comma.
Thus a sequence type, such as `list[str]`, gives a list of one item for a header, a cookie or a path parameter.
The OpenAPI schema of such a parameter has `maxItems: 1`.
A default of two or more items raises `TypeError` when the route registers. This rule also applies to a sequence field of a header or cookie model.

`DJANGO_BOLT_MAX_PARAM_LENGTH` (8192 bytes by default) applies to each header that the handler declares, also in a header model.
A longer value gets `422`. For a repeated header, the limit applies to the last line.
The limit does not apply to another header, also when the handler reads it from `request.headers`.
[`BOLT_MAX_HEADER_SIZE`](../ref/settings.md#bolt_max_header_size) and the limits of the server guard those headers.

## Read cookies

Use `Cookie()`. Without an `alias`, Bolt reads the cookie with the argument name:

```python
from django_bolt.params import Cookie


@api.get("/preferences")
async def preferences(theme: Annotated[str, Cookie()] = "light") -> dict:
    return {"theme": theme}
```

To read all the cookies, use `request.cookies`.

`DJANGO_BOLT_MAX_PARAM_LENGTH` applies to each cookie that the handler declares. A longer value gets `422`.
Another cookie in the same `Cookie` header gets no check.

## Read form data

Use `Form()`. Bolt reads URL-encoded bodies and multipart bodies:

```python
from django_bolt.params import Form


@api.post("/login")
async def login(
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
    remember: Annotated[bool, Form()] = False,
) -> dict:
    return {"username": username, "remember": remember}
```

```bash
curl -X POST localhost:8000/login -d "username=ana&password=secret&remember=true"
```

```json
{"username": "ana", "remember": true}
```

A repeated field takes its last value. Declare a `list` to take each value.

Bolt decodes the text of a form as Django `request.POST` does:

- A URL-encoded body that is UTF-8 decodes as a query string. An escape such as `%E9` that does not give UTF-8 becomes U+FFFD.
- A URL-encoded body that is not UTF-8 decodes as Latin-1, as a whole. Thus `name=caf` and the byte `0xE9` give `café`.
- A multipart text field decodes as UTF-8. Each bad byte sequence becomes U+FFFD.

A `bytes` form argument gets the UTF-8 bytes of this text. A file keeps the bytes that the client sent.
Bolt ignores the `charset` of a URL-encoded body and reads the body by the rules above.
For example, a body `name=caf` and the byte `0xE9` with `charset=latin-1` gives `café`.
Django answers `400` for a URL-encoded body with a `charset` that it knows and that is not `utf-8`. Bolt does not.
Bolt always decodes multipart text as UTF-8. It ignores the `charset` of the `Content-Type` header and the `DEFAULT_CHARSET` setting.
A multipart field name that is not UTF-8 gets `422`. Django drops such a field.

## Upload files

Use `UploadFile` with `File()`:

```python
from django_bolt import FileSize, UploadFile
from django_bolt.params import File


@api.post("/articles/{article_id}/cover")
async def upload_cover(
    article_id: int,
    cover: Annotated[UploadFile, File(max_size=FileSize.MB_5, allowed_types=["image/*"])],
) -> dict:
    data = await cover.read()
    return {"filename": cover.filename, "content_type": cover.content_type, "size": len(data)}
```

```bash
curl -X POST localhost:8000/articles/1/cover -F "cover=@cover.png;type=image/png"
```

```json
{"filename": "cover.png", "content_type": "image/png", "size": 8}
```

`File()` checks each file before the handler runs:

| Argument | Check | Error `type` |
| --- | --- | --- |
| (required argument) | The file is present | `file_missing` |
| `max_size` | Size in bytes is not above the limit | `file_too_large` |
| `min_size` | Size in bytes is not below the limit | `file_too_small` |
| `allowed_types` | The content type matches one item. `"image/*"` matches each image type | `file_invalid_content_type` |
| `max_files` | A `list[UploadFile]` has not more files than the limit | `file_too_many` |

```json
{"detail": [{"ctx": {"actual_type": "text/plain", "allowed_types": ["image/*"]}, "loc": ["body", "cover"], "msg": "Invalid content type 'text/plain'", "type": "file_invalid_content_type"}]}
```

The `BOLT_MAX_UPLOAD_SIZE` setting limits the whole request body, before `File()` runs. The default is 1 MiB. A larger body gets 413.
Set it above your largest upload, because the multipart boundaries and headers add some bytes. See the [settings reference](../ref/settings.md).

### Use an upload in the handler

`UploadFile` has these members:

- `filename`, `content_type`, `size` and `headers` describe the file.
- `await read(size=-1)`, `await seek(offset)`, `await write(data)` and `await close()` work on the content.
- `file` is a Django `File`. Assign it to a `FileField` or an `ImageField`.

```python
article.cover = cover.file
await article.asave()
```

Bolt keeps a small file in memory and writes a large file to a temporary file.
Bolt closes the files after the response.

### Take more than one file, or only the bytes

```python
@api.post("/articles/{article_id}/attachments")
async def add_attachments(article_id: int, files: Annotated[list[UploadFile], File(max_files=3)]) -> dict:
    return {"names": [f.filename for f in files]}


@api.post("/checksum")
async def checksum(data: Annotated[bytes, File(max_size=FileSize.MB_1)]) -> dict:
    return {"size": len(data)}
```

A `bytes` argument holds the full content in memory. Set `max_size` for it.

## Group parameters in a model

Give a `Query()`, `Header()`, `Cookie()` or `Form()` marker a `msgspec.Struct` type. Each field of the struct is one parameter:

```python
class ArticleFilters(msgspec.Struct):
    page: int = 1
    page_size: int = 20
    search: str | None = None
    tag: list[str] = []


@api.get("/articles/filtered")
async def filtered_articles(filters: Annotated[ArticleFilters, Query()]) -> dict:
    return {"page": filters.page, "search": filters.search, "tag": filters.tag}
```

```bash
curl "localhost:8000/articles/filtered?page=2&search=bolt&tag=a&tag=b"
```

```json
{"page": 2, "search": "bolt", "tag": ["a", "b"]}
```

- A header model reads each field name in lower case, with `-` for each `_`. The field `x_api_key` reads `X-Api-Key`.
- A form model can have `UploadFile` fields.
- A model ignores keys that it does not declare. Use `msgspec.Struct` with `forbid_unknown_fields=True` to reject them.
- With a default of `None`, the model is `None` when the request has none of its keys.

## Use the Request object

Name an argument `request` or `req` to get the request. The `Request` type hint is optional. It gives your editor the attribute names:

```python
from django_bolt import Request


@api.get("/debug/request")
async def show_request(request: Request) -> dict:
    return {
        "method": request.method,
        "path": request.path,
        "query": request.query,
        "url": request.build_absolute_uri(),
    }
```

```bash
curl "localhost:8000/debug/request?page=2"
```

```json
{"method": "GET", "path": "/debug/request", "query": {"page": "2"}, "url": "http://localhost:8000/debug/request?page=2"}
```

An argument with another name, such as `r: Request`, is a query parameter, and Bolt raises `TypeError`.

These are the most used attributes. The [Request reference](../ref/request.md) lists each one.

| Attribute | Value |
| --- | --- |
| `method`, `path` | The HTTP method and the path, as `str` |
| `body` | The raw body, as `bytes` |
| `stream()` | The body in chunks, as they arrive |
| `headers`, `cookies`, `query` | `dict` of the headers, cookies and query values |
| `params` | `dict` of the path parameters, converted to their types |
| `state` | A `dict` for your own data during the request, for example from middleware |
| `user` | The user that an authentication backend found, or Django's `AnonymousUser`. Without `django.contrib.auth` in `INSTALLED_APPS`, it is `None` |
| `context` | The authentication data, for example the JWT claims, or `None` |

### Get the current user

On a route with an authentication backend, `await request.auser()` returns the user. It returns `AnonymousUser` when no user is authenticated.

```python
from django_bolt import IsAuthenticated, JWTAuthentication


@api.get("/me", auth=[JWTAuthentication()], guards=[IsAuthenticated()])
async def me(request: Request) -> dict:
    user = await request.auser()
    return {"username": user.username}
```

`request.user` also works. In an async handler, it loads the user with a blocking database query. Use `await request.auser()` there.
See [Authentication](authentication.md).

### Build absolute URLs

`request.build_absolute_uri(location=None)`, `request.scheme` and `request.is_secure()` work as in Django.
`build_absolute_uri()` checks the host against `ALLOWED_HOSTS`. A host that is not allowed gets a 400 response.

Bolt checks the syntax of the `Host` header before each request, also on a route that does not read it.
The value must be a host name, an IPv4 address or an IPv6 address in brackets, with an optional port.
An invalid value gets `400` with `{"detail": "Invalid Host header"}` (RFC 9112, section 3.2).
Examples are `a, b` and `example.com:port`.
In HTTP/1, the parser refuses an empty value and a value with `@`, `/`, `?` or `#`. This `400` has no body and no access-log line.
A host name with `_`, such as `my_service`, passes. `ALLOWED_HOSTS` still applies to it.

A request target can have a host of its own, as in `GET http://example.com/path HTTP/1.1` (RFC 9112, section 3.2.2).
Bolt routes by the path of such a target. Django and `build_absolute_uri()` read the `Host` header.
Thus the target must name the host and port of `Host`, or the request gets `400` with `{"detail": "Invalid request target"}`.
Case does not matter. An empty port and the default port of the scheme (80 for `http`, 443 for `https`) are the same as no port.
The ports are compared as text, so `080` is not `80`.
In HTTP/1, the parser refuses a target with a user name, such as `http://user@example.com/`, with a `400` that has no body.
An HTTP/1.0 request with such a target and no `Host` passes.

Bolt does not end TLS, so the scheme is `"https"` only when a trusted proxy says so.
Set the proxies in [`BOLT_TRUSTED_PROXIES`](../ref/settings.md). Django's `SECURE_PROXY_SSL_HEADER` also applies.

## Validation errors

A value that fails conversion or validation gets a 422 response. The handler does not run.
The body has one of two forms.

A value that Bolt converts before Python runs gives a `detail` string. This covers a path, query, header, cookie or form value with the wrong type, and a missing value of these kinds:

```json
{"detail": "Query parameter 'page': Invalid integer 'x': expected a whole number such as 42 or -7"}
```

```json
{"detail": "Missing required query parameter: query"}
```

Each other error gives a `detail` list. This covers the JSON body, limits, parameter models and files:

```json
{"detail": [{"loc": ["body", "title"], "msg": "Object missing required field `title`", "type": "missing_field"}]}
```

Each item has `loc`, `msg` and `type`. Some items also have `input` and `ctx`.
`loc` starts with the source: `"path"`, `"query"`, `"header"`, `"cookie"` or `"body"`.

Use an error formatter to give each error the same form. See [Error handling](error-handling.md#change-the-error-format).

## See also

- [Parameters reference](../ref/params.md)
- [Request reference](../ref/request.md)
- [Responses](responses.md)
- [Error handling](error-handling.md)
- [Dependencies](dependencies.md)
- [Serializers](serializers.md)

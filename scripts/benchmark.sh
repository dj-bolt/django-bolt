#!/bin/bash
# Clean benchmark runner for Django-Bolt

P=${P:-2}
WORKERS=${WORKERS:-2}
C=${C:-50}
N=${N:-10000}
# Bombardier reports decimal counts without leading zeros.
if [[ ! $N =~ ^0*([1-9][0-9]*)$ ]]; then
    echo "N must be a positive decimal request count." >&2
    exit 1
fi
N=${BASH_REMATCH[1]}
HOST=${HOST:-127.0.0.1}
PORT=${PORT:-8000}
# Slow-op benchmark knobs
SLOW_MS=${SLOW_MS:-100}
SLOW_CONC=${SLOW_CONC:-50}
SLOW_DURATION=${SLOW_DURATION:-5}
# Benchmarks do not need production-length graceful draining between sections.
# Keep this configurable for shutdown testing, but fail fast by default.
SHUTDOWN_GRACE=${SHUTDOWN_GRACE:-1}

# Check if bombardier is available
BOMBARDIER_BIN=""
if command -v bombardier &> /dev/null; then
    BOMBARDIER_BIN="bombardier"
elif [ -f "$HOME/go/bin/bombardier" ]; then
    BOMBARDIER_BIN="$HOME/go/bin/bombardier"
elif [ -f "$HOME/.local/bin/bombardier" ]; then
    BOMBARDIER_BIN="$HOME/.local/bin/bombardier"
fi

if [ -z "$BOMBARDIER_BIN" ]; then
    echo "ERROR: bombardier not installed. Install with: go install github.com/codesenberg/bombardier@latest" >&2
    exit 1
fi

# Check if setsid is available (needed for process group management)
SETSID_BIN=""
if command -v setsid &> /dev/null; then
    SETSID_BIN="setsid"
elif [ -f "/opt/homebrew/opt/util-linux/bin/setsid" ]; then
    SETSID_BIN="/opt/homebrew/opt/util-linux/bin/setsid"
fi

if [ -z "$SETSID_BIN" ]; then
    echo "ERROR: setsid not installed. Install with: brew install util-linux (macOS) or apt install util-linux (Linux)" >&2
    exit 1
fi

# Wait for server to respond with 200 on /, retrying up to MAX_WAIT seconds.
wait_for_server() {
  local max_wait=${MAX_WAIT:-15}
  local elapsed=0
  while [ $elapsed -lt $max_wait ]; do
    CODE=$(curl -s -o /dev/null -w '%{http_code}' http://$HOST:$PORT/)
    if [ "$CODE" = "200" ]; then
      return 0
    fi
    sleep 1
    elapsed=$((elapsed + 1))
  done
  echo "Server not ready after ${max_wait}s (last status: $CODE); aborting." >&2
  stop_server
  exit 1
}

# Stop the current server tree (uv wrapper, supervisor, workers) and WAIT for
# it to die and release the port before returning. A fire-and-forget SIGTERM
# here is how stale servers stacked up across runs — and with SO_REUSEPORT, a
# draining worker from the previous section can still answer requests when the
# next section starts, so bombardier silently benchmarks the wrong server.
stop_server() {
  if [ -z "${SERVER_PGID:-}" ]; then
    return
  fi

  local cleanup_failed=0 code
  if [ "$USERS_SEEDED" = 1 ]; then
    USERS_SEEDED=0
    echo "Cleaning up test users..."
    code=$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' -X POST "http://$HOST:$PORT/users/delete")
    if [ "$code" != 200 ]; then
      echo "Failed to delete benchmark users. POST /users/delete returned $code." >&2
      cleanup_failed=1
    fi
  fi

  kill -TERM -- "-$SERVER_PGID" 2>/dev/null || true
  local waited=0
  local max_waits=$((SHUTDOWN_GRACE * 4))
  while ps -eo pgid=,stat= | awk -v pgid="$SERVER_PGID" \
    '$1 == pgid && $2 !~ /^Z/ { found=1 } END { exit !found }'
  do
    if [ $waited -ge $max_waits ]; then
      echo "Server did not exit within ${SHUTDOWN_GRACE}s of SIGTERM; sending SIGKILL" >&2
      kill -KILL -- "-$SERVER_PGID" 2>/dev/null || true
      break
    fi
    sleep 0.25
    waited=$((waited + 1))
  done

  # Reap the background launcher. Without this, Bash prints a noisy
  # "<pid> Killed" job diagnostic at an unrelated line in the benchmark.
  if [ -n "${SERVER_PID:-}" ]; then
    wait "$SERVER_PID" 2>/dev/null || true
    SERVER_PID=
  fi
  SERVER_PGID=

  waited=0
  while lsof -tiTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; do
    if [ $waited -ge 40 ]; then
      echo "ERROR: a listener still holds port $PORT 10s after server shutdown;" \
           "aborting instead of benchmarking a foreign server." >&2
      exit 1
    fi
    sleep 0.25
    waited=$((waited + 1))
  done
  if [ "$cleanup_failed" = 1 ]; then
    exit 1
  fi
}

# The benchmarks run in sequence. Reuse one request file and remove it on every exit.
cleanup() {
  local status=$?
  rm -f -- "$BODY_FILE" || status=1
  stop_server
  exit "$status"
}

SERVER_PGID=
USERS_SEEDED=0

start_server() {
  ${SETSID_BIN:+"$SETSID_BIN"} uv run python manage.py runbolt --host "$HOST" --port "$PORT" --processes "$P" --workers "$WORKERS" >/dev/null 2>&1 &
  SERVER_PID=$!
  # The launcher can still share our process group before setsid runs.
  # Give the exit trap a group only after we confirm that it belongs to the server.
  local pgid attempt
  for ((attempt=0; attempt<20; attempt++)); do
    pgid=$(ps -o pgid= -p "$SERVER_PID" | tr -d ' ')
    if [ "$pgid" = "$SERVER_PID" ]; then
      SERVER_PGID=$pgid
      wait_for_server
      return
    fi
    [ -n "$pgid" ] || break
    sleep 0.05
  done
  echo "ERROR: benchmark server did not start in an isolated process group." >&2
  kill "$SERVER_PID" 2>/dev/null || true
  wait "$SERVER_PID" 2>/dev/null || true
  exit 1
}

# Check the command and the status counts before printing any timings.
# Bombardier reports redirects as 3xx responses by default.
benchmark() {
  local path=$1 expected=$2 result code
  shift 2
  # Bombardier groups status codes. Check the exact response for intentional errors and redirects.
  if [[ "$expected" != 2xx ]]; then
    code=$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' "http://$HOST:$PORT$path") || exit 1
    if [ "$code" != "$expected" ]; then
      echo "Rejected benchmark for $path. Expected $expected but got $code." >&2
      exit 1
    fi
    expected="${expected:0:1}xx"
  fi
  result=$("$BOMBARDIER_BIN" -p result -c "$C" -n "$N" -l "$@" "http://$HOST:$PORT$path") || exit 1
  if [[ "$result" != *"$expected - $N,"* || "$result" != *"Reqs/sec"* ]]; then
    echo "Rejected benchmark for $path. Expected $N $expected responses and a throughput result." >&2
    grep -E '1xx -|others -' <<< "$result" >&2
    exit 1
  fi
  grep -E "(Reqs/sec|Latency|50%|75%|90%|99%)" <<< "$result" || exit 1
}

echo "# Django-Bolt Benchmark"
echo "Generated: $(date)"
echo "Config: $P processes × $WORKERS workers | C=$C N=$N"
echo ""

echo "## Root Endpoint Performance"
cd python/example || exit 1
BODY_FILE=$(mktemp) || exit 1
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# Migrate before the first server start. The auth benchmarks create a user and
# a JWT for it, so a new checkout needs the auth tables before that section.
uv run python manage.py makemigrations users --noinput >/dev/null 2>&1 || true
uv run python manage.py migrate --noinput >/dev/null 2>&1 || true
# Collect static into STATIC_ROOT so the native Rust static scope serves admin
# AND the benchmark fixtures (static/bench/*) from one canonical directory —
# the production flow. Without this, STATIC_ROOT is empty and the static
# scope won't register.
uv run python manage.py collectstatic --noinput >/dev/null 2>&1 || echo "Warning: collectstatic failed; native static benchmarks may be skipped" >&2
start_server

benchmark "/" 2xx

echo ""
echo "## 10kb JSON Response Performance"

printf "### 10kb JSON (Async) (/10k-json)\n"
benchmark "/10k-json" 2xx

printf "### 10kb JSON (Sync) (/sync-10k-json)\n"
benchmark "/sync-10k-json" 2xx

echo ""
echo "## Response Type Endpoints"

printf "### Header Endpoint (/header)\n"
benchmark "/header" 2xx -H 'x-test: val'

printf "### Cookie Endpoint (/cookie)\n"
benchmark "/cookie" 2xx -H 'Cookie: session=abc'

printf "### Exception Endpoint (/exc)\n"
benchmark "/exc" 404

printf "### HTML Response (/html)\n"
benchmark "/html" 2xx

printf "### Redirect Response (/redirect)\n"
benchmark "/redirect" 302

printf "### File Static via FileResponse (/file-static)\n"
benchmark "/file-static" 2xx

echo ""
echo "## Native Static & Media File Serving"
# Served entirely by the Rust handler (src/static_files.rs) — no Python in the
# request path. Small (1KB) files isolate per-request fixed overhead (path
# canonicalization, header building, app_data lookups); large (100KB) files
# show streaming throughput. Static emits `public` Cache-Control + nosniff;
# media emits `private` Cache-Control + nosniff (+ dangerous-ext disarm check).

# Static config only registers if STATICFILES_DIRS / STATIC_ROOT exist; media
# only if MEDIA_ROOT exists. Sanity-check each so a 404 (misconfig) doesn't
# silently report bogus "fast" numbers.
SCODE=$(curl -s -o /dev/null -w '%{http_code}' http://$HOST:$PORT/static/bench/asset_1k.css)
if [ "$SCODE" = "200" ]; then
  printf "### Static 1KB CSS (GET /static/bench/asset_1k.css)\n"
  benchmark "/static/bench/asset_1k.css" 2xx

  printf "### Static 1KB CSS (HEAD /static/bench/asset_1k.css)\n"
  benchmark "/static/bench/asset_1k.css" 2xx -m HEAD

  printf "### Static 100KB JS (GET /static/bench/asset_100k.js)\n"
  benchmark "/static/bench/asset_100k.js" 2xx

  printf "### Static 404 miss (GET /static/bench/missing.css)\n"
  benchmark "/static/bench/missing.css" 404
else
  echo "Skipped static file benchmarks: /static/bench/asset_1k.css returned $SCODE" >&2
fi

MCODE=$(curl -s -o /dev/null -w '%{http_code}' http://$HOST:$PORT/media/bench/upload_1k.bin)
if [ "$MCODE" = "200" ]; then
  printf "### Media 1KB (GET /media/bench/upload_1k.bin)\n"
  benchmark "/media/bench/upload_1k.bin" 2xx

  printf "### Media 100KB (GET /media/bench/upload_100k.bin)\n"
  benchmark "/media/bench/upload_100k.bin" 2xx
else
  echo "Skipped media file benchmarks: /media/bench/upload_1k.bin returned $MCODE" >&2
fi

echo ""
echo "## Authentication & Authorization Performance"

# Sign a fresh token for each run, including the final latency test.
benchmark_authenticated() {
    local token
    token=$(uv run python <<'PYTHON_TOKEN_SCRIPT'
import os
import sys

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'testproject.settings')

try:
    import django
    django.setup()

    from django_bolt.auth import create_jwt_for_user
    from django.contrib.auth.models import User

    # Get or create a test user
    user, created = User.objects.get_or_create(
        username='benchuser',
        defaults={'email': 'bench@example.com'}
    )

    print(create_jwt_for_user(user))
except Exception as e:
    print(f"Error: {e}", file=sys.stderr)
    sys.exit(1)
PYTHON_TOKEN_SCRIPT
    ) || return 1

    benchmark "$1" 2xx -H "Authorization: Bearer $token"
}

printf "### Get Authenticated User (/auth/me) - accesses request.user, triggers DB query\n"
benchmark_authenticated /auth/me || exit 1

printf "### Get Auth Context (/auth/context) validated jwt no db\n"
benchmark_authenticated /auth/context || exit 1

# Additional endpoint: GET /items/{item_id}
echo ""
echo "## Items GET Performance (/items/1?q=hello)"
benchmark "/items/1?q=hello" 2xx

# Additional endpoint: PUT /items/{item_id} with JSON body
echo ""
echo "## Items PUT JSON Performance (/items/1)"
echo '{"name":"bench","price":1.23,"is_offer":true}' > "$BODY_FILE"

# Sanity check: ensure PUT returns 200 OK before benchmarking
PCODE=$(curl -s -o /dev/null -w '%{http_code}' -X PUT -H 'Content-Type: application/json' --data-binary @"$BODY_FILE" http://$HOST:$PORT/items/1)
if [ "$PCODE" != "200" ]; then
  echo "Expected 200 from PUT /items/1 but got $PCODE; skipping Items PUT benchmark." >&2
else
  benchmark "/items/1" 2xx -m PUT -H 'Content-Type: application/json' -f "$BODY_FILE"
fi

stop_server
sleep 1

echo ""
echo "## ORM Performance"

start_server

# Sanity check
UCODE=$(curl -s -o /dev/null -w '%{http_code}' http://$HOST:$PORT/users/full10)
if [ "$UCODE" != "200" ]; then
  echo "Expected 200 from /users/full10 but got $UCODE; aborting ORM benchmark." >&2
  stop_server
  exit 1
fi

# Seed users for benchmarking (create 1000 test users)
echo "Seeding 1000 users for benchmark..."
SEED_CODE=$(curl -s -o /dev/null -w '%{http_code}' -X GET http://$HOST:$PORT/users/seed?count=1000)
if [ "$SEED_CODE" != "200" ]; then
  echo "Warning: Failed to seed users (got $SEED_CODE), benchmarking with empty database" >&2
else
  USERS_SEEDED=1
  echo "Successfully seeded users"

  # Validate users exist by checking /users/full10
  USERS_RESPONSE=$(curl -s http://$HOST:$PORT/users/full10)
  USER_COUNT=$(echo "$USERS_RESPONSE" | grep -o '"id"' | wc -l)
  if [ "$USER_COUNT" -eq 0 ]; then
    echo "Warning: No users found after seeding, benchmarking with empty database" >&2
  else
    echo "Validated: $USER_COUNT users exist in database"
  fi
fi

echo "### Users Full10 (Async) (/users/full10)"
benchmark "/users/full10" 2xx

echo "### Users Full10 (Sync) (/users/sync-full10)"
benchmark "/users/sync-full10" 2xx

echo "### Users Mini10 (Async) (/users/mini10)"
benchmark "/users/mini10" 2xx

stop_server

echo ""
echo "## Class-Based Views (CBV) Performance"

start_server

echo "### Simple APIView GET (/cbv-simple)"
benchmark "/cbv-simple" 2xx

echo "### Simple APIView POST (/cbv-simple)"
echo '{"name":"bench","price":1.23,"is_offer":true}' > "$BODY_FILE"
benchmark "/cbv-simple" 2xx -m POST -H 'Content-Type: application/json' -f "$BODY_FILE"
echo ""
echo "## CBV Items - Basic Operations"

echo "### CBV Items GET (Retrieve) (/cbv-items/1)"
GCODE=$(curl -s -o /dev/null -w '%{http_code}' "http://$HOST:$PORT/cbv-items/1?q=test")
if [ "$GCODE" = "200" ]; then
  benchmark "/cbv-items/1?q=test" 2xx
else
  echo "Skipped: CBV Items GET returned $GCODE" >&2
fi

echo "### CBV Items PUT (Update) (/cbv-items/1)"
echo '{"name":"updated-item","price":79.99,"is_offer":true}' > "$BODY_FILE"
PCODE=$(curl -s -o /dev/null -w '%{http_code}' -X PUT -H 'Content-Type: application/json' --data-binary @"$BODY_FILE" http://$HOST:$PORT/cbv-items/1)
if [ "$PCODE" = "200" ]; then
  benchmark "/cbv-items/1" 2xx -m PUT -H 'Content-Type: application/json' -f "$BODY_FILE"
else
  echo "Skipped: CBV Items PUT returned $PCODE" >&2
fi

stop_server

echo ""
echo "## Form and File Upload Performance"

# Start server for form/file tests
start_server

echo "### Form Data (POST /form)"
# Create form data
printf '%s' "name=TestUser&age=25&email=test%40example.com" > "$BODY_FILE"
benchmark "/form" 2xx -m POST -H 'Content-Type: application/x-www-form-urlencoded' -f "$BODY_FILE"

echo "### File Upload (POST /upload)"
# Create a multipart form data file with proper CRLF line endings
BOUNDARY="----BoltBenchmark$(date +%s)"
# Use printf with \r\n for proper CRLF line endings (required by HTTP multipart/form-data spec)
printf -- "--%s\r\n" "$BOUNDARY" > "$BODY_FILE"
printf "Content-Disposition: form-data; name=\"file\"; filename=\"test1.txt\"\r\n" >> "$BODY_FILE"
printf "Content-Type: text/plain\r\n" >> "$BODY_FILE"
printf "\r\n" >> "$BODY_FILE"
printf "This is test file content 1\r\n" >> "$BODY_FILE"
printf -- "--%s\r\n" "$BOUNDARY" >> "$BODY_FILE"
printf "Content-Disposition: form-data; name=\"file\"; filename=\"test2.txt\"\r\n" >> "$BODY_FILE"
printf "Content-Type: text/plain\r\n" >> "$BODY_FILE"
printf "\r\n" >> "$BODY_FILE"
printf "This is test file content 2\r\n" >> "$BODY_FILE"
printf -- "--%s--\r\n" "$BOUNDARY" >> "$BODY_FILE"
benchmark "/upload" 2xx -m POST -H "Content-Type: multipart/form-data; boundary=$BOUNDARY" -f "$BODY_FILE"
echo "### Form Repeated Keys urlencoded (POST /form-list)"
printf '%s' "name=Bench&tags=red&tags=green&tags=blue&tags=yellow&counts=1&counts=2&counts=3" > "$BODY_FILE"
benchmark "/form-list" 2xx -m POST -H 'Content-Type: application/x-www-form-urlencoded' -f "$BODY_FILE"

echo "### Form Repeated Keys multipart (POST /form-list)"
BOUNDARY="----BoltFormList$(date +%s)"
# Append one form field with CRLF line endings.
emit_part() {
    printf -- "--%s\r\n" "$BOUNDARY" >> "$BODY_FILE"
    printf "Content-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" "$1" "$2" >> "$BODY_FILE"
}
: > "$BODY_FILE"
emit_part "name" "Bench"
emit_part "tags" "red"
emit_part "tags" "green"
emit_part "tags" "blue"
emit_part "tags" "yellow"
emit_part "counts" "1"
emit_part "counts" "2"
emit_part "counts" "3"
printf -- "--%s--\r\n" "$BOUNDARY" >> "$BODY_FILE"
benchmark "/form-list" 2xx -m POST -H "Content-Type: multipart/form-data; boundary=$BOUNDARY" -f "$BODY_FILE"

stop_server

echo ""
echo "## Django Middleware Performance"

# Start server for middleware test
start_server

# Sanity check middleware endpoint
MCODE=$(curl -s -o /dev/null -w '%{http_code}' http://$HOST:$PORT/middleware/demo)
if [ "$MCODE" != "200" ]; then
  echo "Expected 200 from /middleware/demo but got $MCODE; skipping middleware benchmark." >&2
else
  echo "### Django Middleware + Messages Framework (/middleware/demo)"
  echo "Tests: SessionMiddleware, AuthenticationMiddleware, MessageMiddleware, custom middleware, template rendering"
  benchmark "/middleware/demo" 2xx
fi

stop_server

echo ""
echo "## Django Ninja-style Benchmarks"

# JSON Parsing/Validation

cat > "$BODY_FILE" << 'JSON'
{
  "title": "bench",
  "count": 100,
  "items": [
    {"name": "a", "price": 1.0, "is_offer": true}
  ]
}
JSON

echo "### JSON Parse/Validate (POST /bench/parse)"
# Start a fresh server for this test
start_server

# Sanity check
PCODE=$(curl -s -o /dev/null -w '%{http_code}' http://$HOST:$PORT/)
if [ "$PCODE" != "200" ]; then
  echo "Expected 200 from / before parse test but got $PCODE; skipping." >&2
else
  benchmark "/bench/parse" 2xx -m POST -H 'Content-Type: application/json' -f "$BODY_FILE"
fi

echo "## Union Response Performance"
echo "Polymorphic feed with tagged msgspec Struct union (PostActivity | CommentActivity | LikeActivity)"

echo ""
echo "### Feed of 100 mixed union items (/feed)"
benchmark "/feed" 2xx

stop_server

echo ""
echo "## Latency Percentile Benchmarks"
echo "Measures p50/p75/p90/p99 latency for type coercion overhead analysis"

# Start server for latency tests
start_server

echo ""
echo "### Baseline - No Parameters (/)"
benchmark "/" 2xx

echo ""
echo "### Path Parameter - int (/items/12345)"
benchmark "/items/12345" 2xx

echo ""
echo "### Path + Query Parameters (/items/12345?q=hello)"
benchmark "/items/12345?q=hello" 2xx

echo ""
echo "### Header Parameter (/header)"
benchmark "/header" 2xx -H "x-test: testvalue"

echo ""
echo "### Cookie Parameter (/cookie)"
benchmark "/cookie" 2xx -H "Cookie: session=abc123"

echo ""
echo "### Auth Context - JWT validated, no DB (/auth/context)"
benchmark_authenticated /auth/context || exit 1

stop_server

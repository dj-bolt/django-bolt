# Spike: measure `request.stream()`

Run from the repository root. `SPIKE_DIR` is an empty scratch directory.

```bash
export SPIKE_DIR=/path/to/scratch REPO=$PWD D=scripts/spike_body_stream; mkdir -p $SPIKE_DIR/so
git fetch origin refs/pull/1037/head && git worktree add --detach $SPIKE_DIR/pr FETCH_HEAD
git worktree add --detach $SPIKE_DIR/base af18590
bash $D/build.sh        # release builds of spike, base and pr
PY=.venv/bin/python
# Memory, and backpressure (start one server for each line)
$PY $D/srv.py spike 9201 body_stream 400000000 & $PY $D/upload.py 9201 /stream 200
$PY $D/upload.py 9201 /buffered 200; $PY $D/upload.py 9201 "/stream?delay=0.02" 50
EXTRA_SETTINGS="BOLT_BODY_SPOOL_THRESHOLD=1048576" $PY $D/srv.py pr 9204 spool_app 400000000 & $PY $D/upload.py 9204 /spool 200
# Failure modes, then dispatch shapes
$PY $D/srv.py spike 9102 body_stream 50000000 & $PY $D/fail.py 9102
PATCH_ADAPTER=1 $PY $D/srv.py spike 9103 stream_probe 50000000 & $PY $D/shapes.py 9103 /sync-inline /sync-pool /sync-worker /mw/sync-lane /mw/async /echo
# Throughput: base on 9301 and 9303, spike on 9302 and 9304, app bench_app, access log off
export EXTRA_SETTINGS="LOGGING={'version':1,'disable_existing_loggers':False,'loggers':{'django.server':{'level':'ERROR','handlers':[],'propagate':False}}}"
for x in base:9301 spike:9302 base:9303 spike:9304; do $PY $D/srv.py ${x%%:*} ${x#*:} bench_app 1000000 0 & done; $PY $D/ab.py
```

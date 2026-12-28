"""usage: srv.py SO(or -) PORT APP LIMIT [cpu] : exec runbolt with the given extension"""
import os, sys, pathlib, shutil
so, port, app, limit = sys.argv[1:5]
cpu = sys.argv[5] if len(sys.argv) > 5 else None
S = pathlib.Path(os.environ["SPIKE_DIR"])
REPO = pathlib.Path(__file__).resolve().parents[2]
root = S/"proj"/port; root.mkdir(parents=True, exist_ok=True)
src = {"base": S/"base", "pr": S/"pr"}.get(so, REPO)
if so != "-":
    pkg = root/"lib"; shutil.rmtree(pkg, ignore_errors=True); pkg.mkdir()
    shutil.copytree(src/"python/django_bolt", pkg/"django_bolt", ignore=shutil.ignore_patterns("*.so","__pycache__"))
    shutil.copy(S/"so"/f"{so}.so", pkg/"django_bolt/_core.abi3.so")
    path = str(pkg)
    if os.environ.get("PATCH_ADAPTER"):  # probe: Django middleware with no body in memory
        a = pkg/"django_bolt/middleware/django_adapter.py"; t = a.read_text()
        assert 'body = request.body or b""' in t
        a.write_text(t.replace('body = request.body or b""', 'body = b""'))
else:
    path = str(REPO/"python")
extra = os.environ.get("EXTRA_SETTINGS", "")
(root/f"st_{port}.py").write_text(f"""
SECRET_KEY='x'*50
DEBUG=False
ALLOWED_HOSTS=['*']
INSTALLED_APPS=['django.contrib.contenttypes','django.contrib.auth','django_bolt']
ROOT_URLCONF='st_{port}'
urlpatterns=[]
DATABASES={{'default':{{'ENGINE':'django.db.backends.sqlite3','NAME':r'{root}/db.sqlite3'}}}}
BOLT_API=['{app}:api']
BOLT_MAX_UPLOAD_SIZE={limit}
{extra}
""")
os.environ.update(DJANGO_SETTINGS_MODULE=f"st_{port}", PYTHONPATH=f"{path}:{root}:{S}:{pathlib.Path(__file__).parent}:{REPO}/python/tests/integration/apps", TMPDIR=str(root))
args = [sys.executable, "-m", "django", "runbolt", "--host","127.0.0.1","--port",port,"--workers","1","--processes","1","--no-admin"]
if cpu: os.sched_setaffinity(0, {int(c) for c in cpu.split(",")})
os.execv(sys.executable, args)

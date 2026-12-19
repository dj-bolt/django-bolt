"""Check the public package in a fresh interpreter, outside pytest's Django setup."""

import os
import subprocess
import sys
from pathlib import Path


def test_orm_setup_and_late_http_imports(tmp_path):
    import django_bolt  # noqa: PLC0415

    env = os.environ.copy()
    env.pop("DJANGO_SETTINGS_MODULE", None)
    root = str(Path(django_bolt.__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH"))))
    subprocess.run([sys.executable, __file__], env=env, cwd=tmp_path, check=True, timeout=30)


if __name__ == "__main__":
    from importlib import import_module

    import django
    from django.conf import settings

    settings.configure(
        SECRET_KEY="standalone",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django_bolt.orm"],
    )
    django.setup()
    import django_bolt

    assert "django_bolt.async_orm" in sys.modules
    assert set(django_bolt.__all__) <= set(dir(django_bolt))
    assert not hasattr(django_bolt, "unknown_attribute")
    for module in ("api", "auth", "middleware.django_adapter", "openapi", "serialization", "serializers"):
        assert f"django_bolt.{module}" not in sys.modules

    # Both the public decorator and its package are named middleware.
    adapter = import_module("django_bolt.middleware.django_adapter")
    package = import_module("django_bolt.middleware")
    assert callable(django_bolt.middleware)
    assert django_bolt.middleware is package.middleware
    assert django_bolt.DjangoMiddleware is adapter.DjangoMiddleware
    assert django_bolt.status is django_bolt.status_codes
    assert django_bolt.Request is django_bolt.request.Request
    assert django_bolt.RequestProtocol is django_bolt.types.Request
    for module in (django_bolt, package):
        for name in module.__all__:
            assert getattr(module, name) is vars(module)[name]

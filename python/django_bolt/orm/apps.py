"""Register loop execution independently of Bolt's HTTP server."""

from django.apps import AppConfig


class AsyncORMConfig(AppConfig):
    name = "django_bolt.orm"
    label = "django_bolt_orm"
    verbose_name = "Django Bolt async ORM"

    def ready(self):
        from django_bolt import async_orm  # noqa: PLC0415
        from django_bolt._orm_runtime import install  # noqa: PLC0415

        install()
        async_orm.configure()

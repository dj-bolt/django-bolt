"""APIs for the tests of the OpenAPI routes in ``django_bolt.urls``."""

from django_bolt import BoltAPI
from django_bolt.openapi import OpenAPIConfig

api = BoltAPI(openapi_config=OpenAPIConfig(title="Test API", version="1.0.0", path="/docs"))


@api.get("/{lang}/about", name="about")
def about(lang: str):
    return {"route": "about", "lang": lang}


disabled_api = BoltAPI(
    openapi_config=OpenAPIConfig(title="Test API", version="1.0.0", path="/docs", enabled=False),
)


@disabled_api.get("/{lang}/about", name="about")
def disabled_about(lang: str):
    return {"route": "about", "lang": lang}

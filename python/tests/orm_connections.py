"""Scoped replacements for Django's connection wrappers in ORM tests."""

from django.db import connections


class _LocalConnections:
    """Present only initialized wrappers to monkeypatch.setitem().

    Django stores aliases on an asgiref Local. Its instance dictionary
    contains the storage object, so monkeypatch.setattr() can delete an
    existing wrapper at teardown instead of restoring it. A regular
    connections[alias] lookup would create a missing wrapper.
    """

    def get(self, alias, default):
        return getattr(connections._connections, alias, default)

    def __setitem__(self, alias, wrapper):
        connections[alias] = wrapper

    def __delitem__(self, alias):
        del connections[alias]


local_connections = _LocalConnections()

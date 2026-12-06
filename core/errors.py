"""Exceptions shared by the V2 sources.

A fetcher raises a subclass of SourceUnavailable when it knows why it failed; the Refresher shows
str(exc) as the cache error. Anything else a fetcher raises is reported as "unexpected error: <Type>".
"""


class SourceUnavailable(Exception):
    """A source could not produce data. str(exc) is a short, user-safe reason (no paths, no secrets)."""

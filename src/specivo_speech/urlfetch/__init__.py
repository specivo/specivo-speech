"""Fetch by URL: the outbound GET that brings a file's content in. Added in 0.4.0.

- ``download``: one checked fetch of a URL on the tenant's allow-list (``core.url_prefixes``)
  through the egress rules of ``webhooks.egress`` (every resolved address checked and
  connected to, private and loopback addresses refused), with at most 3 redirects, each
  checked again; bounded in size and time; the body handed to a sink (the blob store).

The housekeeper (``housekeeper.url_fetch``) runs it; the API only checks a URL's syntax and
allow-list and stores it sealed.
"""

"""The public HTTP API, version 1 (``/v1``).

``schemas/`` holds the request and response models (the contract), ``errors`` the one
error body every status uses, ``routers/`` the routes and ``openapi`` the generator of
the checked-in document ``schemas/openapi-v1.json`` at the repository root.

Inside ``/v1`` fields and endpoints are only added. A breaking change makes ``/v2``.
"""

"""The single-user local profile (``specivo-speech local``): the whole service in one process,
on SQLite, for one person's computer. Added in 0.4.0.

- ``datadir``: the one directory it lives in, its permissions and its lock;
- ``credentials``: the API key file and the secret key file;
- ``app``: the API with ``POST /v1/recognize``;
- ``workers``: the inference worker, the media worker and the housekeeper as threads;
- ``process``: puts them together and stops them.

It composes what the server processes run and adds no behaviour of its own: the settings it
gives them are in ``core.settings_local``.
"""

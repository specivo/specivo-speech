"""The blob store: media, transcripts and work files behind one interface.

``base`` (the interface, ``TenantBlobs``), ``keys`` (the key layout), ``local`` (a
directory), ``s3`` (S3-compatible object storage, optional extra ``s3``), ``factory``
(the store the settings name), ``sweep`` (orphans and missing blobs). Import the
submodules; this package imports nothing, so ``boto3`` loads only with ``s3``.
"""

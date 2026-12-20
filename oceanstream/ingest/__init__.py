"""Ingest a campaign's raw data from object storage: scan it, process it, catalogue it.

The OceanStream platform hands a run to a Kubernetes Job as an ingest spec (``spec.py``,
schema ``oceanstream.ingest-spec/v1``): which campaign, which kind of data, where it is and
where the products go. The Job runs ``oceanstream ingest run --spec spec.json``.

A campaign keeps everything under one prefix of its organisation's bucket::

    <campaign>/raw/<type>/...                  the raw files, as the organisation uploaded them
    <campaign>/products/<type>/...             the products of each kind of data
    <campaign>/products/<type>/collection.json its STAC Collection (geotrack: in stac/)
    <campaign>/collection.json                 the campaign's STAC Collection, a child per type
    <campaign>/runs/<run>/run-manifest.json    what a run did, and how it ended

Every bucket is reached with the keys in ``AWS_ACCESS_KEY_ID`` and ``AWS_SECRET_ACCESS_KEY``
and the endpoint and addressing style in the spec (``storage.py``), so a CloudFerro bucket
(virtual-host) and an EDITO MinIO bucket (path-style) both work.

A run prints its progress as JSON lines on stdout (``events.py``), for the runner that
started the Job; everything else it prints is log.
"""

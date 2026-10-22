"""pygeoapi integration for cirrus_wmo.

Ships a pygeoapi feature provider (:class:`provider.WMOHeaderProvider`) that
exposes the WMO-header resolver as an OGC API - Features collection: each
feature is one product in an icechunk store, resolved to its WMO abbreviated
heading (or marked unresolved with the reason).
"""

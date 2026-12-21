"""Patch upstream render configs at interpreter start.

Python imports this module at startup (PYTHONPATH=/app). It gives MODIS NDVI
rendering a vegetation-focused rescale range, so that real NDVI values
(0-9000) spread across the rdylgn colormap instead of being compressed into
the yellow mid-band.
"""


def _patch_ndvi_rendering() -> None:
    """Give the MODIS NDVI collections a 0-9000 rescale and the rdylgn colormap."""
    # Imported here, under a broad except: this module runs at every interpreter
    # start in the image (pip, pytest, uvicorn); a failing upstream import would
    # print "Error in sitecustomize" on each run.
    try:
        from hybrid_rendering_system import EXPLICIT_RENDER_CONFIGS

        for cid in ("modis-13Q1-061", "modis-13A1-061"):
            if cid in EXPLICIT_RENDER_CONFIGS:
                cfg = EXPLICIT_RENDER_CONFIGS[cid]
                cfg.rescale = (0.0, 9000.0)
                cfg.colormap = "rdylgn"
    except Exception:  # noqa: BLE001, S110
        pass


_patch_ndvi_rendering()

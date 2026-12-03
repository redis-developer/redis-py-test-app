"""Load the stats add-on at interpreter start when STATS_ADDON_OUT is set.

Python imports ``sitecustomize`` automatically when its directory is on
``sys.path``. Put this directory on PYTHONPATH and set STATS_ADDON_OUT to turn
the add-on on; without STATS_ADDON_OUT nothing is patched. See README.md.
"""

import os

if os.environ.get("STATS_ADDON_OUT"):
    import stats_addon_hooks

    stats_addon_hooks.install()

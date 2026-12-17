"""Run Home Assistant, then leave without interpreter finalisation.

Home Assistant has stopped and closed everything by the time ``main()``
returns. On CPython 3.14 the module teardown that follows can segfault (and
a CoreBluetooth callback arriving during it aborts), which macOS reports as
"Python quit unexpectedly". Skipping finalisation avoids that.
"""

import logging
import os
import sys

# This file's own folder holds the stand-in integrations under
# custom_components/; left on sys.path it would shadow the config dir's.
sys.path.pop(0)

from homeassistant.__main__ import main

code = main()
logging.shutdown()
sys.stdout.flush()
sys.stderr.flush()
os._exit(code if isinstance(code, int) else 1)

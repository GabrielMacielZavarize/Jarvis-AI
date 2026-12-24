"""`python calendar_tools.py --login/--logout/--hoje`: o código mora em `jarvis.alerts.calendar_tools`."""

import logging
import sys

from jarvis.alerts.calendar_tools import main

if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    sys.exit(main())

"""Windows has no system time zone database: the app must still find Europe/Amsterdam."""

import os
import subprocess
import sys


def test_app_starts_without_system_time_zone_database():
    env = dict(os.environ, PYTHONTZPATH="")  # as on Windows: only the tzdata package
    code = (
        "import salesagent.api.app\nfrom zoneinfo import ZoneInfo\nZoneInfo('Europe/Amsterdam')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr[-2000:]

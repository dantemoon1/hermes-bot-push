"""What the plugin's hooks and its dashboard route share."""

import re
from pathlib import Path

PLUGIN = "hermes-bot-push"

_MANIFEST = Path(__file__).resolve().parents[1] / "plugin.yaml"
_VERSION_LINE = re.compile(r"^version:\s*['\"]?([0-9][0-9A-Za-z.+-]*)['\"]?\s*$", re.MULTILINE)


def installed_version() -> str:
    """The version in ``plugin.yaml`` as it is on disk now, which an update replaces: so a copy
    of this code loaded before an update says what is installed, not what it was. Read without
    a YAML library, which not every Hermes has. Also in ``dashboard/manifest.json``, which is
    what Hermes's own list of dashboard plugins says."""
    try:
        found = _VERSION_LINE.search(_MANIFEST.read_text(encoding="utf-8"))
    except OSError:
        found = None
    return found.group(1) if found else "0"


# What this copy of the code is.
VERSION = installed_version()

# The relay used unless the host names its own. While neither names one, pairing answers 409
# and nothing is ever sent.
RELAY_URL = "https://hermes-push.dantemoon.com"
# How a host names a relay of its own, in its environment or Hermes's .env.
RELAY_URL_ENV = "HERMES_BOT_PUSH_RELAY_URL"

"""What the plugin's hooks and its dashboard route share."""

PLUGIN = "hermes-bot-push"
VERSION = "0.1.0"  # also in plugin.yaml and dashboard/manifest.json

# The relay used unless the host names its own. While neither names one, pairing answers 409
# and nothing is ever sent.
RELAY_URL = "https://hermes-push.dantemoon.com"
# How a host names a relay of its own, in its environment or Hermes's .env.
RELAY_URL_ENV = "HERMES_BOT_PUSH_RELAY_URL"

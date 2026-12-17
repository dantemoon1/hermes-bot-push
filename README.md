# hermes-bot-push

Notifications for the Hermie iPhone app. Turning them on in the app installs this on your
Hermes; there is nothing to set up.

You are notified when a bot answers you, or speaks by itself, and when it is waiting for you: for
approval, an answer, a secret, a password or a connection. A group chat notifies when one of its
bots needs approval. Not when you have read or answered it within a few seconds, on any device,
and never for other chats: the terminal, Telegram, and the like.

For scheduled work, have the routine deliver to its bot chat (`deliver="bot-chat"`).
The bot’s reply can notify you there. To keep a routine quiet when nothing changed,
ask it to return only `[SILENT]`. A refresh that only updates a file stays quiet.

What a notification says is sealed on this machine, with a key only your phone has, before it
goes anywhere. A request id, when available, stays inside those sealed words.

For a Live Activity started on the phone, the relay also gets an opaque conversation tag,
a time and a phase (working, waiting, finished, failed or stopped). Apple updates the activity
with just the phase and timing. For a group, the plugin reports approvals and checks Hermes's
shared room state when a member ends to report when the room finishes or stops.

It needs Hermes 0.21.6 or later, and 0.23.4 to notify you of a bot asking for a secret. Its keys are in `~/.hermes/plugin-data/hermes-bot-push/`;
deleting that folder unpairs every phone.

To use a relay of your own, put its address in `~/.hermes/.env` and restart Hermes:

    HERMES_BOT_PUSH_RELAY_URL=https://push.example.com

From [hermex-push](https://github.com/uzairansaruzi/hermex-push) by Uzair Ansar (MIT).

## Optional nearby discovery

On a trusted home network, your iPhone or iPad can find this server during
setup. Discovery is off by default. It needs a working, sign-in protected
Hermes Webapp at a private IPv4 address on this computer. The Webapp must
already accept HTTP connections from that network.

1. Install `zeroconf` with `python3 -m pip install zeroconf` in the Python
   environment that runs Hermes.
2. Set `HERMIE_NEARBY=192.168.1.20:9120` in the gateway process environment,
   substituting the computer's local address and Webapp port. Restart the
   gateway when convenient. To turn discovery off, remove the variable and
   restart the gateway.
3. On the same network, tap **Find nearby servers** in Hermie. Check the
   address before signing in. Other devices on the network can see the name
   “Hermes Server”, address and port. Credentials stay out of the announcement.

The plugin checks the Webapp's public status every 30 seconds and withdraws
the announcement if that check fails. It leaves the Webapp and firewall
settings alone. If a container runs on a separate network, you can run the
announcer on the host instead. With `zeroconf` installed there, run this from
the plugin directory using the host's existing Webapp address and port.

    HERMIE_NEARBY=192.168.1.20:9120 python3 hermes_bot_push/nearby.py

Stop the command to stop announcing. For HTTPS, private tunnels or networks
that block Bonjour, enter the address directly in Hermie.

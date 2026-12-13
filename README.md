# hermes-bot-push

Notifications for the Hermes Bot iPhone app. Turning them on in the app installs this on your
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
with just the phase and timing. For a group, the plugin can report an approval wait but cannot
infer when the whole group has finished.

It needs Hermes 0.21.6 or later, and 0.23.4 to notify you of a bot asking for a secret. Its keys are in `~/.hermes/plugin-data/hermes-bot-push/`;
deleting that folder unpairs every phone.

To use a relay of your own, put its address in `~/.hermes/.env` and restart Hermes:

    HERMES_BOT_PUSH_RELAY_URL=https://push.example.com

## How Hermie asks for progress

General chat guidance requires plugin 0.5.0 or later, a gateway that identifies
the client for each turn, and an app that sends the label. An app update alone
leaves general chat unchanged on a host running plugin 0.4.0.

The app announces `client.name = hermie` with `client.capabilities` on chat connections
using the session authority. Hermes stamps the submitting client onto each turn.
The plugin reads `ctx.turn_client()` in `pre_llm_call` and returns a short writing guide
only for a matching turn. That label grants no permissions. The guide works without a
paired phone. It never travels through the push relay.

Quick questions can go straight to the answer. For longer work the guide encourages
updates at meaningful milestones, then a verified result, with the detail the person
requested. The model still chooses what to say. No extra model call, output filtering
or stream buffering is involved. Hermes may replay model context in later turns,
so the guide explicitly limits itself to the current turn.

Without attribution, including on older gateways, the plugin leaves the prompt alone.
A chat created by Hermie can be used by another client immediately. Never infer the
sender from a profile, chat owner, past message or session creator. Space and routine
requests carry their own instructions so those actions also work without the plugin.
Scheduled deliveries and messages from other bots keep their existing handling.

From [hermex-push](https://github.com/uzairansaruzi/hermex-push) by Uzair Ansar (MIT).

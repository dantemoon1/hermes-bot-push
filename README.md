# hermes-bot-push

Notifications for the Hermes Bot iPhone app. Turning them on in the app installs this on your
Hermes; there is nothing to set up.

You are notified when a bot answers you, or speaks by itself, and when it is waiting for you: for
approval, an answer, a secret, a password or a connection. A group chat notifies when one of its
bots needs approval. Not when you have read or answered it within a few seconds, on any device,
and never for other chats: the terminal, Telegram, and the like.

What a notification says is sealed on this machine, with a key only your phone has, before it
goes anywhere.

It needs Hermes 0.21.6 or later, and 0.23.4 to notify you of a bot asking for a secret. Its keys are in `~/.hermes/plugin-data/hermes-bot-push/`;
deleting that folder unpairs every phone.

To use a relay of your own, put its address in `~/.hermes/.env` and restart Hermes:

    HERMES_BOT_PUSH_RELAY_URL=https://push.example.com

From [hermex-push](https://github.com/uzairansaruzi/hermex-push) by Uzair Ansar (MIT).

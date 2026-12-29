---
description: Connect a Telegram chat to a Specivo project — make the bot in Telegram, set up its source and service account, run the Specivo Telegram bot, connect a chat with a code, and what the people in it can do.
---

# Connect a Telegram chat

The [Specivo Telegram bot](https://github.com/specivo/specivo-telegram-bot) records group chats from Telegram
as conversations of your projects. You run it yourself, next to Specivo or on another machine. It needs no
public address and no database, and Specivo never gets the bot's token.

Before you connect a chat with people from outside, read
[Recording chats: notice and consent](../install/recording-chats.md). There is no shared bot and no hosted
Specivo: **whoever runs them is responsible for recording lawfully.**

## Set up the bot

An administrator does this once.

### 1. Make the bot in Telegram

1. Write to **@BotFather** in Telegram, send `/newbot`, and choose a name and a username. The answer has the
   bot's token. Keep it like a password: whoever has it controls the bot.
2. Make sure the bot can see the messages. By default a Telegram bot is in **privacy mode** and sees only
   commands and answers to itself. Do one of these:
    - **Make the bot an administrator of each chat**, with the right **Pin messages** and no other. It then also
      sees reactions, and in large groups who joins and leaves. This is the better way.
    - Or send `/setprivacy` to @BotFather, choose the bot, then **Disable**. This holds for all its groups. A
      group the bot is already in has to remove it and add it again.

### 2. Prepare Specivo

1. [Fill in who records and whom to ask](../install/recording-chats.md#fill-in-who-you-are). Without that there
   is no notice to post, and nothing is recorded.
2. [Set up a source](chat-sources.md#set-up-a-source) of the kind **Telegram** under **Admin → Conversations →
   Sources**, and let Specivo create the service account. If you use an account you have, its **works for** has to
   be empty: the bot acts for nobody.
3. Copy the API key, which is shown once, and the source id.

### 3. Start the bot

```bash
git clone https://github.com/specivo/specivo-telegram-bot && cd specivo-telegram-bot
cp .env.example .env    # fill in the four values at the top
docker build -t specivo-telegram-bot .
docker run -d --name specivo-telegram-bot --restart unless-stopped --env-file .env \
  --read-only --cap-drop ALL --security-opt no-new-privileges specivo-telegram-bot
```

The four values are the token from @BotFather, the address of your Specivo, the `id` of the source and the API
key. The bot's [README](https://github.com/specivo/specivo-telegram-bot#settings) lists the other settings. Run
one copy of the bot for each token.

To have voice messages as text, also give the bot the address and a key of a
[speech service](speech-service.md). Without one, a voice message is recorded without its words. The voice of
somebody who does not want to be recorded is never sent to that service.

## Connect a chat

1. Somebody with **Manage conversations** in the project [makes a connect code](chat-sources.md#connect-a-chat).
   It works for one chat and expires after 30 minutes.
2. They add the bot to the chat and send `/connect` with the code there.
3. The bot posts the recording notice and pins it if it may. What is written from then on is recorded, what
   was written before is not.

If the bot cannot see all messages, it says so once in the chat, with what to do about it.

When a basic group becomes a supergroup, Telegram gives it a new id, so it is a new chat for Specivo. The bot
says so there. Connect it again with a new code; the old conversation keeps what it has.

## What the people in the chat can do

| Command | Where | What it does |
|---|---|---|
| `/forget`, as an answer to a message | in the chat | Removes the recorded copy of that message. For its author and the administrators of the chat. The message in Telegram stays |
| `/norecord` | in a private chat with the bot | From now on nothing this person writes is recorded, in any chat of the bot. What was recorded before stays |
| `/record` | in a private chat with the bot | Records the person again |

If the source is set to `hide` deleted messages, or the conversation is under a legal hold, administrators of
Specivo can still read a message after `/forget`.

Two more commands are for your team:

- `/link` with a [link code](chat-sources.md#link-your-own-chat-account), in a private chat with the bot, connects
  your Telegram account with your Specivo user. The bot shows whose code it is and asks before it links. Say yes only to a
  code you made yourself.
- `/notice` in the chat posts the recording notice again, for example after somebody deleted it. For
  administrators of the chat.

## What is recorded

Text and captions, edits, answers, topics, reactions, and who joins and leaves, as far as Telegram tells the bot.
Of a photo, a file or a video message, Specivo gets the kind, name and size; the file itself stays at Telegram.

Telegram does not tell bots everything:

- **Deleting a message in Telegram does not delete it in Specivo.** Use `/forget`, or delete it in Specivo.
- Messages of other bots, and those from before the bot was in the chat, never reach it. You can
  [import older history](chat-sources.md#import-older-history) of a supergroup from an export file. Messages from before the
  notice are left out there too.
- After an outage the bot goes on where it stopped, if it is back within 24 hours. Telegram keeps messages for a
  bot no longer than that.

## If something does not work

| What you see | What to do |
|---|---|
| The bot does not answer `/connect` | See if it runs: `docker logs specivo-telegram-bot`. A refused token or a wrong address is named there |
| "This code is wrong, used or older than 30 minutes" | Make a new code. Each works once |
| "Specivo did not take the code now" | The source is paused, or the service account may not send to this project. Check its role and the projects of its API key |
| "Nothing is recorded yet" | [Fill in who records and whom to ask](../install/recording-chats.md#fill-in-who-you-are). The bot posts the notice within ten minutes |
| Only some messages arrive | The bot is in privacy mode. Make it an administrator of the chat |
| The log says that another copy of the bot is running | Stop one of them. Telegram gives messages to one program only |

## What's next

- [Recording chats: notice and consent](../install/recording-chats.md): your own notice text, and what to decide
  first
- [Chat sources](chat-sources.md): who may open a chat, how long messages are kept, and the API
- [Client requests](client-requests.md): messages that wait for an answer

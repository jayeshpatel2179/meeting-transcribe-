# meeting-transcribe-

A Telegram bot that turns a Loom recording into a text transcript. Send it a Loom share link and it replies with `meeting-summary.txt`.

This is a Python port of an n8n workflow. It does the same steps:

1. Receives a Telegram message.
2. Checks it is a Loom link (`https://www.loom.com/share/...`).
3. Asks Loom for the video's download URL.
4. Sends that URL to Deepgram (nova-2, with speaker detection) for transcription.
5. Sends the transcript back to the chat as a text file.

## Setup

```
pip install -r requirements.txt
copy .env.example .env
```

Fill in `.env`:

- `TELEGRAM_BOT_TOKEN`: from @BotFather
- `DEEPGRAM_API_KEY`: from the Deepgram console
- `DEEPGRAM_LANGUAGE`: transcription language, `hi` (Hindi) by default

## Run

```
python bot.py
```

The bot polls Telegram for messages, so it needs no public URL. On startup it removes any webhook set on the bot, so don't run it while another service (such as n8n) uses the same bot.

"""
Summarize Meeting bot: Python port of the n8n workflow "Summarize Meeting".

Flow (same as the n8n nodes):
  Telegram Trigger -> Valid Loom URL? -> Extract Video ID -> Fetch Download URL
  -> Deepgram transcription -> clean text -> Convert to File -> Send a document

Send the bot a Loom share link (https://www.loom.com/share/<id>) and it replies
with a meeting-summary.txt file holding the transcript.
"""

import logging
import os
import sys
import threading
import time

import requests
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY")
DEEPGRAM_LANGUAGE = os.getenv("DEEPGRAM_LANGUAGE", "hi")

LOOM_PREFIX = "https://www.loom.com/share/"
TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
DEEPGRAM_URL = "https://api.deepgram.com/v1/listen"
OUTPUT_FILENAME = "meeting-summary.txt"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("summarize-meeting")


# --- Node: Valid Loom URL? ---------------------------------------------------
def is_valid_loom_url(text: str) -> bool:
    return isinstance(text, str) and text.startswith(LOOM_PREFIX)


# --- Node: Extract Video ID --------------------------------------------------
def extract_video_id(url: str) -> str:
    # n8n: $json.message.text.split('/').pop().split("?")[0]
    return url.split("/")[-1].split("?")[0]


# --- Node: Fetch Download URL ------------------------------------------------
def fetch_download_url(video_id: str) -> str:
    resp = requests.post(
        f"https://www.loom.com/api/campaigns/sessions/{video_id}/transcoded-url",
        timeout=60,
    )
    resp.raise_for_status()
    url = resp.json().get("url")
    if not url:
        raise RuntimeError("Loom did not return a download URL for this video.")
    return url


# --- Node: HTTP Request1 (Deepgram) ------------------------------------------
def transcribe(media_url: str) -> dict:
    resp = requests.post(
        DEEPGRAM_URL,
        params={
            "model": "nova-2",
            "smart_format": "true",
            "punctuate": "true",
            "diarize": "true",
            "language": DEEPGRAM_LANGUAGE,
        },
        headers={"Authorization": f"Token {DEEPGRAM_API_KEY}"},
        json={"url": media_url},
        timeout=900,  # long recordings can take a while
    )
    resp.raise_for_status()
    return resp.json()


# --- Node: clean text --------------------------------------------------------
def clean_text(deepgram_result: dict) -> str:
    return deepgram_result["results"]["channels"][0]["alternatives"][0]["transcript"]


# --- Nodes: Convert to File + Send a document --------------------------------
def send_document(chat_id: int, text: str) -> None:
    resp = requests.post(
        f"{TELEGRAM_API}/sendDocument",
        data={"chat_id": chat_id},
        files={"document": (OUTPUT_FILENAME, text.encode("utf-8"), "text/plain")},
        timeout=120,
    )
    resp.raise_for_status()


def send_message(chat_id: int, text: str) -> None:
    try:
        requests.post(
            f"{TELEGRAM_API}/sendMessage",
            data={"chat_id": chat_id, "text": text},
            timeout=30,
        )
    except requests.RequestException as exc:
        log.warning("Could not send message to %s: %s", chat_id, exc)


# --- Workflow ----------------------------------------------------------------
def handle_message(message: dict) -> None:
    chat_id = message["chat"]["id"]
    text = (message.get("text") or "").strip()

    if not is_valid_loom_url(text):
        # n8n's false branch did nothing; a short hint is friendlier.
        send_message(chat_id, f"Please send a Loom link that starts with {LOOM_PREFIX}")
        return

    try:
        send_message(chat_id, "Got it, transcribing your meeting...")
        video_id = extract_video_id(text)
        log.info("Chat %s: video %s", chat_id, video_id)

        media_url = fetch_download_url(video_id)
        result = transcribe(media_url)
        final_text = clean_text(result)
        if not final_text.strip():
            send_message(chat_id, "The transcript came back empty.")
            return

        send_document(chat_id, final_text)
        log.info("Chat %s: sent transcript (%d chars)", chat_id, len(final_text))
    except Exception as exc:  # report any failure back to the user
        log.exception("Chat %s: workflow failed", chat_id)
        send_message(chat_id, f"Sorry, something went wrong: {exc}")


# --- Node: Telegram Trigger (long polling) -----------------------------------
def poll_forever() -> None:
    offset = None
    log.info("Bot started, waiting for messages...")
    while True:
        try:
            resp = requests.get(
                f"{TELEGRAM_API}/getUpdates",
                params={"timeout": 50, "offset": offset, "allowed_updates": '["message"]'},
                timeout=60,
            )
            resp.raise_for_status()
            for update in resp.json().get("result", []):
                offset = update["update_id"] + 1
                message = update.get("message")
                if message:
                    # Each job runs in its own thread so a long transcription
                    # does not block other users.
                    threading.Thread(target=handle_message, args=(message,), daemon=True).start()
        except requests.RequestException as exc:
            log.warning("Polling error: %s; retrying in 5s", exc)
            time.sleep(5)


def main() -> None:
    missing = [n for n in ("TELEGRAM_BOT_TOKEN", "DEEPGRAM_API_KEY") if not os.getenv(n)]
    if missing:
        sys.exit(f"Missing environment variables: {', '.join(missing)} (see .env.example)")
    # getUpdates does not work while a webhook is set (e.g. by n8n), so remove it.
    requests.post(f"{TELEGRAM_API}/deleteWebhook", timeout=30)
    poll_forever()


if __name__ == "__main__":
    main()

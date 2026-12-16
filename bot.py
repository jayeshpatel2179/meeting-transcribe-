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
from concurrent.futures import ThreadPoolExecutor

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
LOOM_API = "https://www.loom.com/api/campaigns/sessions/{video_id}/{endpoint}"


def fetch_transcoded_url(video_id: str):
    """MP4 link. Loom answers 204 (empty body) when the video has no MP4,
    which happens for many newer videos, so return None in that case."""
    resp = requests.post(LOOM_API.format(video_id=video_id, endpoint="transcoded-url"), timeout=60)
    resp.raise_for_status()
    if resp.status_code == 204 or not resp.content:
        return None
    return resp.json().get("url")


def fetch_hls_audio(video_id: str) -> bytes:
    """Fallback: download the video's HLS audio stream and join its pieces.
    MPEG-TS segments can be concatenated byte for byte into one valid file."""
    resp = requests.post(LOOM_API.format(video_id=video_id, endpoint="raw-url"), timeout=60)
    resp.raise_for_status()
    info = resp.json()
    master_url = info.get("url")
    if not master_url:
        raise RuntimeError("Loom did not return a download link for this video (is it private?).")

    creds = info.get("part_credentials") or {}
    auth = {k: creds[k] for k in ("Policy", "Key-Pair-Id", "Signature") if k in creds}

    def get(url: str) -> requests.Response:
        r = requests.get(url, params=auth, timeout=60)
        r.raise_for_status()
        return r

    def join(base: str, ref: str) -> str:
        return ref if ref.startswith("http") else base.rsplit("/", 1)[0] + "/" + ref

    # Prefer the audio-only playlist; otherwise use the first video variant
    # (its segments carry the audio too).
    master = get(master_url).text
    playlist_ref = None
    for line in master.splitlines():
        if line.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in line and 'URI="' in line:
            playlist_ref = line.split('URI="', 1)[1].split('"', 1)[0]
            break
    if playlist_ref is None:
        playlist_ref = next((l for l in master.splitlines() if l and not l.startswith("#")), None)
    if playlist_ref is None:
        raise RuntimeError("Could not find an audio stream for this Loom video.")

    playlist_url = join(master_url, playlist_ref)
    segments = [
        join(playlist_url, l.strip())
        for l in get(playlist_url).text.splitlines()
        if l.strip() and not l.startswith("#")
    ]
    if not segments:
        raise RuntimeError("Loom's audio stream for this video is empty.")

    with ThreadPoolExecutor(max_workers=8) as pool:  # map keeps segment order
        return b"".join(pool.map(lambda u: get(u).content, segments))


def fetch_media(video_id: str):
    """Returns ("url", mp4_link) or ("bytes", audio_data)."""
    url = fetch_transcoded_url(video_id)
    if url:
        return "url", url
    log.info("Video %s has no MP4, downloading its HLS audio instead", video_id)
    return "bytes", fetch_hls_audio(video_id)


# --- Node: HTTP Request1 (Deepgram) ------------------------------------------
def transcribe(kind: str, media) -> dict:
    headers = {"Authorization": f"Token {DEEPGRAM_API_KEY}"}
    if kind == "url":
        body = {"json": {"url": media}}
    else:
        headers["Content-Type"] = "application/octet-stream"
        body = {"data": media}
    resp = requests.post(
        DEEPGRAM_URL,
        params={
            "model": "nova-2",
            "smart_format": "true",
            "punctuate": "true",
            "diarize": "true",
            "language": DEEPGRAM_LANGUAGE,
        },
        headers=headers,
        timeout=900,  # long recordings can take a while
        **body,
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


def redact(exc: Exception) -> str:
    """Error text with the bot token removed (request errors include the URL)."""
    return str(exc).replace(TELEGRAM_BOT_TOKEN or "\0", "<token>")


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

        kind, media = fetch_media(video_id)
        result = transcribe(kind, media)
        final_text = clean_text(result)
        if not final_text.strip():
            send_message(chat_id, "The transcript came back empty.")
            return

        send_document(chat_id, final_text)
        log.info("Chat %s: sent transcript (%d chars)", chat_id, len(final_text))
    except Exception as exc:  # report any failure back to the user
        log.error("Chat %s: workflow failed: %s", chat_id, redact(exc), exc_info=False)
        send_message(chat_id, f"Sorry, something went wrong: {redact(exc)}")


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
            log.warning("Polling error: %s; retrying in 5s", redact(exc))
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

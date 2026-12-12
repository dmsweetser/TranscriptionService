"""Translation via Google Translate (deep-translator).

Rewritten Dec 2026 after field feedback: the old design spawned one
thread per transcription line per language, all of them queueing on a
semaphore and eventually firing — so Google received a nonstop stream
of requests for text that was already stale, and answered with
rate-limit warnings ("5 requests per second / 200k per day… try
translate_batch").

The fix is structural, not a bigger delay:

* **Latest wins.** Each language has a one-slot mailbox. A new line
  replaces any still-pending line for that language — stale text is
  never sent at all. For a live caption stream, only the newest line
  matters.
* **One worker, paced.** A single background thread makes the calls:
  at most one request per second globally and one per language per
  few seconds, however fast transcriptions arrive.
* **Backoff.** When Google does refuse a request, that language backs
  off exponentially (30s -> 60s -> 120s -> 240s cap) instead of being
  retried on the next line.
* **English is free.** The transcription is already English, so the
  English "translation" is the text itself — no API call.
"""

import logging
import threading
import time

from deep_translator import GoogleTranslator

logger = logging.getLogger("app.translation")

LANG_CODE_MAP = {
    "English": "en",
    "French": "fr",
    "Spanish": "es",
    "Arabic": "ar",
    "German": "de",
    "Italian": "it",
    "Japanese": "ja",
    "Korean": "ko",
}

_GLOBAL_MIN_INTERVAL = 1.1   # seconds between any two Google requests
_PER_LANG_MIN_INTERVAL = 2.0  # seconds between requests per language
_BACKOFF_BASE = 30.0         # first backoff after a failed request
_BACKOFF_MAX = 240.0         # backoff cap


class TranslationService:
    def __init__(self):
        self._cond = threading.Condition()
        self._mailbox = {}        # lang -> (text, callback); latest wins
        self._last_text = {}      # lang -> last successfully translated text
        self._last_sent_at = {}   # lang -> timestamp of last request
        self._backoff_until = {}  # lang -> timestamp
        self._backoff_level = {}  # lang -> int
        self._last_call_at = 0.0
        self._worker = threading.Thread(
            target=self._run, name="translation-worker", daemon=True
        )
        self._worker.start()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def translate_async(self, text, target_lang, callback):
        """Queue text for translation; callback(translated) fires from
        the worker thread when (and if) this text is actually sent and
        translated. Superseded or backed-off text is dropped silently —
        the next line will follow shortly in a live stream."""
        if not text or not text.strip():
            return
        if target_lang == "English":
            # Source language: the transcript IS the English text.
            callback(text)
            return
        with self._cond:
            self._mailbox[target_lang] = (text, callback)
            self._cond.notify()

    def translate(self, text, target_lang="English"):
        """Synchronous one-off translation (not used by the live path)."""
        if not text or not text.strip():
            return ""
        if target_lang == "English":
            return text
        try:
            return self._call_google(text, target_lang)
        except Exception as e:
            logger.error("Translation error (%s): %s", target_lang, e)
            return text

    # ------------------------------------------------------------------
    # Worker
    # ------------------------------------------------------------------
    def _call_google(self, text, target_lang):
        lang_code = LANG_CODE_MAP.get(target_lang, target_lang)
        translator = GoogleTranslator(source="auto", target=lang_code)
        translated = translator.translate(text)
        return translated if translated else text

    def _eligible(self, lang, now):
        if now < self._backoff_until.get(lang, 0.0):
            return False
        if now - self._last_sent_at.get(lang, 0.0) < _PER_LANG_MIN_INTERVAL:
            return False
        return True

    def _run(self):
        while True:
            job = None
            with self._cond:
                while job is None:
                    now = time.time()
                    for lang, (text, callback) in list(self._mailbox.items()):
                        if text == self._last_text.get(lang):
                            # Already showing exactly this line.
                            del self._mailbox[lang]
                            continue
                        if self._eligible(lang, now):
                            job = (lang, text, callback)
                            del self._mailbox[lang]
                            break
                    if job is None:
                        self._cond.wait(timeout=0.5)
                # Global pacing: hold the lock while sleeping so calls
                # can never bunch up.
                wait = _GLOBAL_MIN_INTERVAL - (time.time() - self._last_call_at)
                if wait > 0:
                    time.sleep(wait)
                self._last_call_at = time.time()
                self._last_sent_at[job[0]] = self._last_call_at

            lang, text, callback = job
            try:
                result = self._call_google(text, lang)
            except Exception as e:
                level = self._backoff_level.get(lang, 0)
                backoff = min(_BACKOFF_BASE * (2 ** level), _BACKOFF_MAX)
                self._backoff_level[lang] = level + 1
                self._backoff_until[lang] = time.time() + backoff
                logger.error(
                    "Translation error (%s): %s — backing off %.0fs",
                    lang, e, backoff,
                )
                continue
            self._backoff_level[lang] = 0
            self._last_text[lang] = text
            try:
                callback(result)
            except Exception as e:
                logger.error("Translation callback error (%s): %s", lang, e)

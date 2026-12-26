"""Transcription via AssemblyAI.

How it works now (rewritten Dec 2026 after field feedback):

* Live transcription uses AssemblyAI's **streaming** API — ONE persistent
  WebSocket connection for the whole session. Audio frames are pushed as
  they arrive and finalized "turns" come back. The old design uploaded a
  brand-new pre-recorded transcription job every ~0.5 seconds, which
  hammered the API (rate-limit warnings), cost a fortune in requests,
  and produced context-free fragments. That design is gone.

* AssemblyAI *translation* only exists on the pre-recorded API (speech
  understanding), so languages the admin routes to AssemblyAI are served
  by a side pipeline: the same audio is cut into utterance-sized
  segments (voice-activity detection), and each segment gets ONE
  pre-recorded call whose translation request covers every
  AssemblyAI-routed language at once. Results come back per language.

* If the streaming client is unavailable (SDK too old) the segment
  pipeline takes over transcription as well — a call every few seconds
  of speech instead of two calls per second.

* With no API key the service runs in mock mode (canned phrases), so the
  UI can be exercised without an account.

Round 3 (Dec 2026, field feedback: "it's trying to do way too much to
process the audio into chunks before it sends it"): the send path is
now the minimal-frame pattern of AssemblyAI's own realtime examples.
The capture callback emits raw PCM byte frames (3200 samples each);
the streaming session consumes them straight off the capture queue —
one hop — and the SDK's internal write/read threads run send and
receive concurrently, full-duplex. The voice-activity segmenter no
longer sits in that path: it runs in its own thread, fed by a
subscription on the capture stream, and only the translation side
pipeline ever sees its output.
"""

import os
import time
import wave
import queue
import logging
import tempfile
import threading
from collections import deque

import numpy as np

logger = logging.getLogger("app.transcription")


def sanitize_api_key(raw):
    """Normalize an API key typed/pasted by a human.

    Strips surrounding whitespace and one pair of surrounding quotes —
    the two things that made keys "not take" when entered in the admin
    panel or in .env by hand.
    """
    if not raw:
        return ""
    key = str(raw).strip()
    if len(key) >= 2 and key[0] == key[-1] and key[0] in ("'", '"'):
        key = key[1:-1].strip()
    return key


class _Segmenter:
    """Cuts a stream of int16 chunks into utterance-sized segments.

    A segment opens when the audio level crosses the speech threshold
    and closes after a stretch of silence (provided it is long enough
    to be worth an API call) or at the max length. A short pre-roll is
    kept so word onsets are not clipped.
    """

    def __init__(
        self,
        sample_rate,
        threshold=300.0,
        silence_s=1.2,
        min_segment_s=2.0,
        max_segment_s=20.0,
        preroll_s=0.3,
    ):
        self.sample_rate = sample_rate
        self.threshold = threshold
        self.silence_samples = int(silence_s * sample_rate)
        self.min_samples = int(min_segment_s * sample_rate)
        self.max_samples = int(max_segment_s * sample_rate)
        self.preroll_samples = int(preroll_s * sample_rate)
        self._preroll = deque()
        self._preroll_len = 0
        self._current = []
        self._current_len = 0
        self._silence_len = 0
        self._in_speech = False

    @staticmethod
    def _rms(chunk):
        if chunk.size == 0:
            return 0.0
        return float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2)))

    def feed(self, chunk):
        """Feed one frame; returns a list of completed segments (0 or 1).

        Accepts the raw PCM byte frames the capture layer produces
        (converted here, in the segment pipeline's own thread — the
        send path never pays for this) or an int16 numpy array.
        """
        if isinstance(chunk, (bytes, bytearray)):
            chunk = np.frombuffer(chunk, dtype=np.int16)
        if chunk is None or chunk.size == 0:
            return []
        loud = self._rms(chunk) >= self.threshold
        if not self._in_speech:
            self._preroll.append(chunk)
            self._preroll_len += chunk.shape[0]
            while self._preroll_len > self.preroll_samples and len(self._preroll) > 1:
                self._preroll_len -= self._preroll.popleft().shape[0]
            if loud:
                self._in_speech = True
                self._current = list(self._preroll)
                self._current_len = self._preroll_len
                self._preroll.clear()
                self._preroll_len = 0
                self._silence_len = 0
            return []

        self._current.append(chunk)
        self._current_len += chunk.shape[0]
        if loud:
            self._silence_len = 0
        else:
            self._silence_len += chunk.shape[0]

        if self._current_len >= self.max_samples:
            return [self._emit()]
        if (
            self._silence_len >= self.silence_samples
            and self._current_len >= self.min_samples
        ):
            return [self._emit()]
        return []

    def flush(self):
        """Emit whatever is buffered (e.g. at stop), if it is non-trivial."""
        if self._in_speech and self._current_len >= self.sample_rate // 2:
            return [self._emit()]
        self._current = []
        self._current_len = 0
        self._in_speech = False
        return []

    def _emit(self):
        segment = np.concatenate(self._current)
        self._current = []
        self._current_len = 0
        self._silence_len = 0
        self._in_speech = False
        return segment


class TranscriptionService:
    @staticmethod
    def _parse_max_turn_silence(raw):
        """Max pause (ms) before AssemblyAI force-finalizes a turn.

        Caps how long an unbroken stretch of speech can wait before it
        becomes a finalized chunk that translation can start on (field
        feedback, Dec 2026: "sometimes it waits too long to translate a
        long paragraph"). Default 5000 ms, clamped to [500, 60000];
        an unparseable value falls back to the default rather than
        breaking the session.
        """
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            return 5000
        return max(500, min(60000, value))

    def __init__(self):
        self._stop_event = threading.Event()
        self._client = None
        self._transcriber = None
        self.api_key = ""
        self.bias_words = []
        self.configure()

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------
    def configure(self):
        """(Re)read settings from the environment.

        Called at startup and again whenever the admin saves config, so a
        corrected API key or new bias words take effect without an app
        restart — previously the service was built once at import time
        and ignored every later change.
        """
        import assemblyai as aai

        self.api_key = sanitize_api_key(os.getenv("ASSEMBLYAI_API_KEY", ""))
        self.bias_words = [
            w.strip()
            for w in os.getenv("BIAS_WORDS", "").split(",")
            if w.strip()
        ]
        self.max_turn_silence_ms = self._parse_max_turn_silence(
            os.getenv("MAX_TURN_SILENCE_MS", "")
        )
        self._transcriber = None  # rebuilt lazily with the current key
        if self.has_key:
            aai.settings.api_key = self.api_key
            logger.info(
                "TranscriptionService configured: api_key set (len=%d), "
                "bias_words=%d, max_turn_silence_ms=%d",
                len(self.api_key), len(self.bias_words),
                self.max_turn_silence_ms,
            )
        else:
            logger.warning(
                "AssemblyAI API key not set. Transcription will be mocked."
            )

    @property
    def has_key(self):
        return bool(self.api_key) and self.api_key != "***"

    def _get_transcriber(self):
        import assemblyai as aai

        if self._transcriber is None:
            aai.settings.api_key = self.api_key
            self._transcriber = aai.Transcriber()
        return self._transcriber

    # ------------------------------------------------------------------
    # Pre-recorded API: one segment per call (translation lives here)
    # ------------------------------------------------------------------
    def transcribe_segment(self, samples, sample_rate, target_codes=None):
        """Transcribe one audio segment.

        samples: int16 numpy array, mono. target_codes: optional list of
        language codes to translate into via AssemblyAI speech
        understanding. Returns (text, {lang_code: translated_text}).
        Raises on API error — callers log it; error text is never passed
        off as a transcript (the old code did exactly that).
        """
        import assemblyai as aai

        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                suffix=".wav", delete=False
            ) as tmp:
                tmp_path = tmp.name
            with wave.open(tmp_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                if samples.dtype != np.int16:
                    samples = (samples * 32767).astype(np.int16)
                wf.writeframes(samples.tobytes())

            config = aai.TranscriptionConfig()
            if self.bias_words:
                config.set_word_boost(self.bias_words)
            if target_codes:
                config.speech_understanding = aai.SpeechUnderstandingRequest(
                    request=aai.SpeechUnderstandingFeatureRequests(
                        translation=aai.TranslationRequest(
                            target_languages=list(target_codes)
                        )
                    )
                )
            transcript = self._get_transcriber().transcribe(
                tmp_path, config=config
            )
            if transcript.status == aai.TranscriptStatus.error:
                raise RuntimeError(
                    f"AssemblyAI transcription failed: {transcript.error}"
                )
            return transcript.text or "", transcript.translated_texts or {}
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def transcribe_chunk(self, audio_data, sample_rate=16000):
        """Backwards-compatible single-shot helper. Returns text or ""."""
        try:
            text, _ = self.transcribe_segment(
                audio_data, sample_rate
            )
            return text
        except Exception as e:
            logger.error("Transcription error: %s", e)
            return ""

    # ------------------------------------------------------------------
    # Mock mode (no API key)
    # ------------------------------------------------------------------
    def _mock_transcription(self):
        phrases = [
            "Hello world",
            "Testing transcription",
            "Production ready",
            "Mock data stream",
        ]
        return phrases[int(time.time()) % len(phrases)]

    # ------------------------------------------------------------------
    # Main entry: yields final transcript strings until stopped
    # ------------------------------------------------------------------
    def stop(self):
        self._stop_event.set()
        client, self._client = self._client, None
        if client is not None:
            try:
                client.disconnect(terminate=True)
            except Exception:
                pass

    def stream_transcription(
        self, audio_streamer, get_aai_targets=None, on_aai_translation=None
    ):
        """Yield finalized transcript text until the streamer stops.

        get_aai_targets: optional callable returning [(lang_name,
        lang_code), ...] for languages routed to AssemblyAI translation.
        on_aai_translation: optional callable(lang_name, text) invoked
        with AssemblyAI translations as segments complete.
        """
        self._stop_event.clear()
        if not self.has_key:
            yield from self._mock_stream(audio_streamer)
            return
        try:
            yield from self._streaming_stream(
                audio_streamer, get_aai_targets, on_aai_translation
            )
        except ImportError as e:
            logger.warning(
                "AssemblyAI streaming client unavailable (%s); falling "
                "back to segment-based transcription. Upgrade the "
                "assemblyai package (>=0.44) for real-time streaming.",
                e,
            )
            yield from self._segment_stream(
                audio_streamer, get_aai_targets, on_aai_translation
            )

    def _mock_stream(self, audio_streamer):
        last = ""
        while audio_streamer.is_running and not self._stop_event.is_set():
            text = self._mock_transcription()
            if text != last:
                last = text
                yield text
            time.sleep(2.5)

    # ------------------------------------------------------------------
    # Shared plumbing: segment pump + segment worker
    # ------------------------------------------------------------------
    def _segment_pump(self, get_frame, source_done, segment_sink,
                      sample_rate):
        """Segment thread body: cut frames into utterance segments.

        get_frame(timeout) returns the next raw PCM byte frame (or
        None); source_done() reports that no more frames will come.
        This runs in its own thread, fed either by a subscription on
        the capture stream (streaming mode) or by the primary capture
        queue (segment fallback mode). It is NEVER in the streaming
        send path — the round-2 pump ran this segmentation work on the
        same thread that fed the socket, so every chunk paid RMS math
        (and an occasional multi-second np.concatenate when a segment
        closed) before its bytes were allowed to move.
        """
        segmenter = _Segmenter(sample_rate)
        while not self._stop_event.is_set():
            frame = get_frame(timeout=0.25)
            if frame is None:
                if source_done():
                    break
                continue
            for segment in segmenter.feed(frame):
                try:
                    segment_sink.put_nowait(segment)
                except queue.Full:
                    logger.warning(
                        "Segment queue full; dropping a segment "
                        "(AssemblyAI calls are backing up)"
                    )
        for segment in segmenter.flush():
            try:
                segment_sink.put_nowait(segment)
            except queue.Full:
                pass

    def _segment_worker(self, audio_streamer, segment_sink, results,
                        get_aai_targets, on_aai_translation, emit_text):
        """Serial segment processor — one AssemblyAI call at a time.

        emit_text=True (fallback mode): the segment's transcript goes to
        `results`. emit_text=False (streaming mode): streaming already
        produced the transcript; only translations are dispatched.
        Segments are skipped entirely when nothing needs them.
        """
        while not self._stop_event.is_set():
            try:
                segment = segment_sink.get(timeout=0.5)
            except queue.Empty:
                if not audio_streamer.is_running:
                    return
                continue
            targets = []
            if get_aai_targets is not None:
                try:
                    targets = get_aai_targets() or []
                except Exception:
                    targets = []
            if not emit_text and not targets:
                continue  # streaming covers transcription; nothing to do
            codes = [code for _name, code in targets]
            try:
                text, translated = self.transcribe_segment(
                    segment,
                    audio_streamer.sample_rate,
                    target_codes=codes or None,
                )
            except Exception as e:
                logger.error("Segment transcription failed: %s", e)
                continue
            if emit_text and text:
                results.put(text)
            if on_aai_translation and translated:
                for name, code in targets:
                    t = translated.get(code)
                    if t:
                        try:
                            on_aai_translation(name, t)
                        except Exception as e:
                            logger.error(
                                "AssemblyAI translation callback error: %s", e
                            )

    # ------------------------------------------------------------------
    # Mode 1: true streaming (one WebSocket)
    # ------------------------------------------------------------------
    def _streaming_stream(self, audio_streamer, get_aai_targets,
                          on_aai_translation):
        from assemblyai.streaming.v3 import (
            StreamingClient,
            StreamingClientOptions,
            StreamingEvents,
            StreamingParameters,
        )

        results = queue.Queue()
        segment_sink = queue.Queue(maxsize=3)
        failed = threading.Event()

        def on_turn(_client, event):
            if getattr(event, "end_of_turn", False):
                text = (event.transcript or "").strip()
                if text:
                    results.put(text)

        def on_error(_client, error):
            logger.error("AssemblyAI streaming error: %s", error)
            failed.set()

        def on_termination(_client, _event):
            failed.set()

        client = StreamingClient(
            StreamingClientOptions(**{"api_key": self.api_key})
        )
        self._client = client
        client.on(StreamingEvents.Turn, on_turn)
        client.on(StreamingEvents.Error, on_error)
        client.on(StreamingEvents.Termination, on_termination)

        # The segment pipeline taps the capture stream through a
        # subscription: it receives the same frames in parallel, in its
        # own thread, and can never delay the send path below.
        seg_frames = audio_streamer.subscribe()

        def seg_get_frame(timeout=0.25):
            try:
                return seg_frames.get(timeout=timeout)
            except queue.Empty:
                return None

        seg_pump = threading.Thread(
            target=self._segment_pump,
            args=(seg_get_frame, lambda: not audio_streamer.is_running,
                  segment_sink, audio_streamer.sample_rate),
            daemon=True,
        )
        seg_worker = threading.Thread(
            target=self._segment_worker,
            args=(audio_streamer, segment_sink, results,
                  get_aai_targets, on_aai_translation, False),
            daemon=True,
        )

        def byte_iter():
            # The whole send path: raw frames straight off the capture
            # queue, yielded to the SDK as they arrive. No pump thread,
            # no intermediate queue, no per-frame processing — the
            # SDK's write thread sends each frame while its read thread
            # delivers turns back, full-duplex.
            while not self._stop_event.is_set() and not failed.is_set():
                frame = audio_streamer.get_audio_chunk(timeout=0.5)
                if frame is not None:
                    yield frame
                elif not audio_streamer.is_running:
                    return

        def run_client():
            try:
                client.connect(
                    StreamingParameters(
                        sample_rate=audio_streamer.sample_rate,
                        format_turns=True,
                        keyterms_prompt=self.bias_words or None,
                        max_turn_silence=self.max_turn_silence_ms,
                    )
                )
                client.stream(byte_iter())
            except Exception as e:
                logger.error("AssemblyAI streaming session failed: %s", e)
                failed.set()

        stream_thread = threading.Thread(target=run_client, daemon=True)
        seg_pump.start()
        seg_worker.start()
        stream_thread.start()
        logger.info(
            "AssemblyAI streaming session started (%d Hz)",
            audio_streamer.sample_rate,
        )

        last_text = ""
        try:
            while not self._stop_event.is_set() and not failed.is_set():
                try:
                    text = results.get(timeout=0.5)
                except queue.Empty:
                    if not audio_streamer.is_running:
                        break
                    continue
                if text and text != last_text:
                    last_text = text
                    yield text
        finally:
            self._stop_event.set()
            audio_streamer.unsubscribe(seg_frames)
            try:
                client.disconnect(terminate=True)
            except Exception:
                pass
            if self._client is client:
                self._client = None

    # ------------------------------------------------------------------
    # Mode 2: segment fallback (older SDK without the streaming client)
    # ------------------------------------------------------------------
    def _segment_stream(self, audio_streamer, get_aai_targets,
                        on_aai_translation):
        results = queue.Queue()
        segment_sink = queue.Queue(maxsize=3)
        seg_pump = threading.Thread(
            target=self._segment_pump,
            args=(audio_streamer.get_audio_chunk,
                  lambda: not audio_streamer.is_running,
                  segment_sink, audio_streamer.sample_rate),
            daemon=True,
        )
        seg_worker = threading.Thread(
            target=self._segment_worker,
            args=(audio_streamer, segment_sink, results,
                  get_aai_targets, on_aai_translation, True),
            daemon=True,
        )
        seg_pump.start()
        seg_worker.start()

        last_text = ""
        while not self._stop_event.is_set():
            try:
                text = results.get(timeout=0.5)
            except queue.Empty:
                if not audio_streamer.is_running:
                    break
                continue
            if text and text != last_text:
                last_text = text
                yield text

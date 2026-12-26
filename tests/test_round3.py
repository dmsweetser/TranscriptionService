"""Round-3 regression tests for TranscriptionService (Dec 26, 2026).

Covers Daniel's round-3 field feedback:

1. Latency / audio pipeline — the send path is now the minimal-frame
   pattern: capture emits raw PCM byte frames (3200 samples, the frame
   size of AssemblyAI's realtime template), the streaming session
   consumes them straight off the capture queue, and send/receive run
   concurrently (a transcript is delivered while audio is still
   flowing). The VAD segmenter moved off the send path onto a
   subscription feed; the AssemblyAI-translation side pipeline still
   receives every frame. A fake AssemblyAI streaming client stands in
   for the network — these tests prove the pipeline SHAPE, not a live
   round trip.

2. AudioStreamer frame contract — raw bytes out of the capture
   callback, template-sized capture buffer, subscriber fan-out.

The auto-scroll half of round 3 is covered in ui_test.js (item 1b).
"""
import os
import sys
import time
import types
import queue
import threading

import numpy as np

# --- stub sounddevice before any app module imports it ---
sd = types.ModuleType("sounddevice")
_DEVICES = [
    {
        "name": "Fake Mic",
        "hostapi": 0,
        "max_input_channels": 2,
        "default_samplerate": 48000.0,
    }
]


def _query_devices(index=None):
    if index is None:
        return list(_DEVICES)
    return _DEVICES[index]


sd.query_devices = _query_devices
sd.query_hostapis = lambda *a, **k: [{"name": "FakeAPI"}]
sd.default = types.SimpleNamespace(device=(0, None))
sd.PortAudioError = type("PortAudioError", (Exception,), {})
sd.sleep = lambda ms: time.sleep(ms / 1000.0)


class FakeInputStream:
    last_kwargs = None

    def __init__(self, **kwargs):
        FakeInputStream.last_kwargs = kwargs
        self.active = False

    def start(self):
        self.active = True

    def stop(self):
        self.active = False

    def close(self):
        pass


sd.InputStream = FakeInputStream
sys.modules["sounddevice"] = sd

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _REPO_ROOT)

passed = failed = 0


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {name}")
    else:
        failed += 1
        print(f"  FAIL {name}")


# ----------------------------------------------------------------------
# AudioStreamer: raw byte frames, template buffer size, subscribers
# ----------------------------------------------------------------------
print("== AudioStreamer frame contract ==")
from audio_streamer import AudioStreamer, FRAMES_PER_BUFFER

check("frame buffer is the template size (3200 samples)",
      FRAMES_PER_BUFFER == 3200)

streamer = AudioStreamer(device_name=None)
streamer._open_stream(16000)
check("capture blocksize is exactly one frame",
      FakeInputStream.last_kwargs["blocksize"] == FRAMES_PER_BUFFER)
check("capture is mono int16",
      FakeInputStream.last_kwargs["channels"] == 1
      and FakeInputStream.last_kwargs["dtype"] == "int16")

samples = (np.arange(3200, dtype=np.int16) - 1600).reshape(-1, 1)
streamer._callback(samples, 3200, None, None)
frame = streamer.get_audio_chunk(timeout=0.5)
check("callback emits raw PCM bytes, untransformed",
      isinstance(frame, bytes) and frame == samples.tobytes())
check("one frame is 6400 bytes (3200 int16 samples)",
      frame is not None and len(frame) == 6400)

sub = streamer.subscribe()
streamer._callback(samples, 3200, None, None)
check("subscriber receives the same frame in parallel",
      sub.get(timeout=0.5) == samples.tobytes())
streamer.unsubscribe(sub)
streamer._callback(samples, 3200, None, None)
check("unsubscribed queue receives nothing further", sub.empty())


# ----------------------------------------------------------------------
# Fake AssemblyAI streaming v3 client
# ----------------------------------------------------------------------
class FakeTurnEvent:
    def __init__(self, text):
        self.transcript = text
        self.end_of_turn = True


class FakeStreamingClient:
    instances = []

    def __init__(self, options):
        self.options = options
        self.handlers = {}
        self.received = []
        self.params = None
        self.disconnected = False
        self.turn_after = 3
        self.turn_text = "Hello from fake"
        FakeStreamingClient.instances.append(self)

    def on(self, event, handler):
        self.handlers[event] = handler

    def connect(self, params):
        self.params = params

    def stream(self, iterable):
        for chunk in iterable:
            self.received.append(chunk)
            if len(self.received) == self.turn_after:
                # A transcript comes back WHILE audio is still flowing
                # in — the full-duplex property under test.
                self.handlers["turn"](self, FakeTurnEvent(self.turn_text))

    def disconnect(self, terminate=True):
        self.disconnected = True


fake_v3 = types.ModuleType("assemblyai.streaming.v3")
fake_v3.StreamingClient = FakeStreamingClient
fake_v3.StreamingClientOptions = lambda **kw: types.SimpleNamespace(**kw)
fake_v3.StreamingParameters = lambda **kw: types.SimpleNamespace(**kw)
fake_v3.StreamingEvents = types.SimpleNamespace(
    Turn="turn", Error="error", Termination="termination"
)
sys.modules["assemblyai.streaming.v3"] = fake_v3


class FakeStreamer:
    """In-memory stand-in for AudioStreamer with the same fan-out
    semantics: push() delivers one raw frame to the primary queue and
    to every subscriber, as the capture callback does."""

    def __init__(self):
        self.sample_rate = 16000
        self.is_running = True
        self._q = queue.Queue()
        self._subs = []

    def get_audio_chunk(self, timeout=1.0):
        try:
            return self._q.get(timeout=timeout)
        except queue.Empty:
            return None

    def subscribe(self, maxsize=600):
        q = queue.Queue(maxsize=maxsize)
        self._subs.append(q)
        return q

    def unsubscribe(self, q):
        if q in self._subs:
            self._subs.remove(q)

    def push(self, frame):
        self._q.put(frame)
        for q in self._subs:
            q.put_nowait(frame)


def run_session(svc, streamer, frames, interval=0.02, **kwargs):
    """Drive one stream_transcription session; returns (texts, produced)
    where produced[0] counts frames pushed by the time each text was
    received (recorded in the returned list parallel to texts)."""
    texts = []
    produced_at_text = []
    produced = [0]

    def producer():
        for f in frames:
            streamer.push(f)
            produced[0] += 1
            time.sleep(interval)
        time.sleep(0.3)
        streamer.is_running = False

    def consume():
        for text in svc.stream_transcription(streamer, **kwargs):
            texts.append(text)
            produced_at_text.append(produced[0])

    consumer = threading.Thread(target=consume, daemon=True)
    consumer.start()
    time.sleep(0.25)  # let the session connect + subscribe first
    threading.Thread(target=producer, daemon=True).start()
    consumer.join(timeout=10)
    return texts, produced_at_text, consumer


def make_service():
    os.environ.pop("ASSEMBLYAI_API_KEY", None)
    from transcription_service import TranscriptionService

    svc = TranscriptionService()
    svc.api_key = "test-key"  # has_key without a real account
    return svc


# ----------------------------------------------------------------------
# Streaming: frames flow unbatched; send/receive concurrent
# ----------------------------------------------------------------------
print("== streaming send path: minimal frames, full-duplex ==")
svc = make_service()
fake_streamer = FakeStreamer()
frames = [bytes([i]) * 6400 for i in range(10)]
texts, produced_at_text, consumer = run_session(svc, fake_streamer, frames)
client = FakeStreamingClient.instances[-1]

check("session finished", not consumer.is_alive())
check("client received every frame", len(client.received) == len(frames))
check("frames unbatched and untransformed (order + bytes intact)",
      client.received == frames)
check("finalized turn delivered to the consumer", texts == ["Hello from fake"])
check("transcript arrived while audio was still flowing (full-duplex)",
      bool(produced_at_text) and produced_at_text[0] < len(frames))
check("max_turn_silence still passed to the session (round-2 behavior)",
      client.params is not None
      and client.params.max_turn_silence == svc.max_turn_silence_ms)
check("client disconnected at session end", client.disconnected)
check("segment subscription released at session end",
      fake_streamer._subs == [])


# ----------------------------------------------------------------------
# Streaming + AssemblyAI translation: segment path rides along without
# touching the send path
# ----------------------------------------------------------------------
print("== streaming + AssemblyAI translation side pipeline ==")
svc2 = make_service()
svc2.transcribe_segment = lambda samples, sr, target_codes=None: (
    "Texte source",
    {"fr": "Bonjour segment"},
)
streamer2 = FakeStreamer()
translations = []
loud = np.full(3200, 5000, dtype=np.int16).tobytes()
silent = bytes(6400)
frames2 = [loud] * 12 + [silent] * 8  # 2.4s speech + 1.6s silence

consumer2 = threading.Thread(
    target=lambda: list(
        svc2.stream_transcription(
            streamer2,
            get_aai_targets=lambda: [("French", "fr")],
            on_aai_translation=lambda lang, text: translations.append(
                (lang, text)
            ),
        )
    ),
    daemon=True,
)
consumer2.start()
time.sleep(0.25)
for f in frames2:
    streamer2.push(f)
    time.sleep(0.01)
deadline = time.time() + 3.0
while time.time() < deadline and not translations:
    time.sleep(0.05)
streamer2.is_running = False
consumer2.join(timeout=10)
client2 = FakeStreamingClient.instances[-1]

check("AssemblyAI translation delivered from the segment pipeline",
      translations == [("French", "Bonjour segment")])
check("send path still received every frame, unbatched",
      client2.received == frames2)


# ----------------------------------------------------------------------
# Segment fallback (older SDK without the streaming client) still works
# on the new frame plumbing
# ----------------------------------------------------------------------
print("== segment fallback mode ==")
sys.modules["assemblyai.streaming.v3"] = None  # import now raises
try:
    svc3 = make_service()
    svc3.transcribe_segment = lambda samples, sr, target_codes=None: (
        "Segment fallback text",
        {},
    )
    streamer3 = FakeStreamer()
    texts3, _, consumer3 = run_session(
        svc3, streamer3, [loud] * 12 + [silent] * 8, interval=0.01
    )
finally:
    sys.modules["assemblyai.streaming.v3"] = fake_v3

check("fallback session finished", not consumer3.is_alive())
check("fallback yields segment transcripts",
      "Segment fallback text" in texts3)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)

import sounddevice as sd
import numpy as np
import queue
import threading
import logging

logger = logging.getLogger(__name__)

# One capture buffer = one streamed frame: 3200 samples of 16-bit mono
# PCM (200 ms at 16 kHz), the frame size used by AssemblyAI's own
# realtime examples. Frames leave the capture callback as raw bytes and
# are handed to consumers untouched — no batching, decoding, resampling
# or level math happens between the microphone and the socket (round 3,
# Dec 2026: the old path queued numpy arrays through a pump thread that
# also ran voice-activity segmentation over every chunk before the
# bytes were allowed to move).
FRAMES_PER_BUFFER = 3200


def list_input_devices():
    """Return all devices that can actually record, as plain dicts.

    Each entry: {index, name, hostapi, channels, default_samplerate,
    is_default}. Output-only devices (speakers etc.) are excluded — the
    old code listed every device, so the admin dropdown happily offered
    devices that can never be opened for input.
    """
    result = []
    try:
        devices = sd.query_devices()
    except Exception as e:
        logger.error("Could not query audio devices: %s", e)
        return result
    try:
        hostapis = sd.query_hostapis()
    except Exception:
        hostapis = []
    try:
        default_in = sd.default.device[0]
    except Exception:
        default_in = None

    if isinstance(devices, dict):
        devices = [devices]
    for i, dev in enumerate(devices):
        if not isinstance(dev, dict):
            continue
        if dev.get("max_input_channels", 0) <= 0:
            continue
        hostapi_name = ""
        ha = dev.get("hostapi")
        if ha is not None and 0 <= ha < len(hostapis):
            hostapi_name = hostapis[ha].get("name", "")
        result.append(
            {
                "index": i,
                "name": dev.get("name", f"Device {i}"),
                "hostapi": hostapi_name,
                "channels": dev.get("max_input_channels", 0),
                "default_samplerate": dev.get("default_samplerate", 0),
                "is_default": (i == default_in),
            }
        )
    return result


class AudioStreamer:
    """Captures microphone audio as raw int16 PCM byte frames.

    Each frame is FRAMES_PER_BUFFER samples converted to bytes once, in
    the capture callback. The primary queue (get_audio_chunk) feeds the
    streaming send path; extra consumers (e.g. the segment pipeline
    behind AssemblyAI translation) subscribe() to their own queue and
    receive the same frames without ever sitting in — or slowing down —
    the send path.

    device_spec may be:
      * None / "" / "Default Audio Device"  -> system default input
      * an int or integer string ("3")      -> that device index (this is
        what the admin UI now saves — indices are unambiguous, names are
        not: Windows exposes the same mic several times, once per host
        API, all with identical names)
      * a device name                        -> matched against INPUT
        devices only, exact match first, then substring
    """

    def __init__(self, device_name=None, sample_rate=16000):
        self.sample_rate = sample_rate
        self.queue = queue.Queue(maxsize=0)
        self._subscribers = []
        self._subscribers_lock = threading.Lock()
        self.device_index = self._find_device(device_name)
        self.device_label = self._device_label(self.device_index)
        self.stream = None
        self.is_running = False
        self.thread = None

    # -- device resolution -------------------------------------------------
    @staticmethod
    def _device_label(index):
        if index is None:
            return "default input device"
        try:
            dev = sd.query_devices(index)
            return f"{dev.get('name', 'Device')} (index {index})"
        except Exception:
            return f"device index {index}"

    def _find_device(self, device_spec):
        inputs = list_input_devices()
        default_index = None
        for d in inputs:
            if d["is_default"]:
                default_index = d["index"]
                break
        if default_index is None and inputs:
            default_index = inputs[0]["index"]

        if device_spec is None:
            return default_index
        spec = str(device_spec).strip()
        if spec in ("", "Default Audio Device"):
            return default_index

        # Integer spec -> use the index directly, if it is a real input.
        try:
            idx = int(spec)
        except (TypeError, ValueError):
            idx = None
        if idx is not None:
            for d in inputs:
                if d["index"] == idx:
                    logger.info(
                        "Audio device selected by index: %s (%s)",
                        idx, d["name"],
                    )
                    return idx
            logger.warning(
                "Audio device index %s is not an input device; "
                "falling back to name matching / default", spec,
            )

        # Name spec -> exact match, then substring, INPUT devices only.
        name_lower = spec.lower()
        for d in inputs:
            if d["name"].lower() == name_lower:
                logger.info(
                    "Audio device selected by exact name: %s (index %s)",
                    d["name"], d["index"],
                )
                return d["index"]
        for d in inputs:
            if name_lower in d["name"].lower():
                logger.info(
                    "Audio device selected by partial name: %s (index %s)",
                    d["name"], d["index"],
                )
                return d["index"]

        available = ", ".join(
            f"[{d['index']}] {d['name']}" for d in inputs
        ) or "none"
        logger.warning(
            "Audio device '%s' not recognized. Available input devices: %s. "
            "Using default input device.",
            device_spec, available,
        )
        return default_index

    # -- lifecycle ----------------------------------------------------------
    def start(self):
        self.is_running = True
        try:
            self.stream = self._open_stream(self.sample_rate)
        except sd.PortAudioError as e:
            # Some devices (notably Windows WASAPI/MME endpoints) refuse
            # 16 kHz. Fall back to the device's native rate and report the
            # rate actually in use — the transcription service reads
            # self.sample_rate, so the two stay in sync.
            native = None
            try:
                native = int(
                    sd.query_devices(self.device_index)["default_samplerate"]
                )
            except Exception:
                pass
            if not native or native == self.sample_rate:
                raise
            logger.warning(
                "Device %s refused %d Hz (%s); retrying at native %d Hz",
                self.device_label, self.sample_rate, e, native,
            )
            self.stream = self._open_stream(native)
            self.sample_rate = native
        self.stream.start()
        logger.info(
            "Audio stream started: %s at %d Hz",
            self.device_label, self.sample_rate,
        )
        self.thread = threading.Thread(target=self._keep_alive, daemon=True)
        self.thread.start()

    def _open_stream(self, samplerate):
        return sd.InputStream(
            device=self.device_index,
            channels=1,
            samplerate=samplerate,
            dtype="int16",
            blocksize=FRAMES_PER_BUFFER,
            callback=self._callback,
        )

    def _keep_alive(self):
        while self.is_running:
            sd.sleep(100)
        if self.stream and self.stream.active:
            self.stream.stop()
            self.stream.close()

    def _callback(self, indata, frames, time, status):
        if status:
            logger.warning("Stream status: %s", status)
        if indata.size == 0:
            return
        # The one and only transform on the send path: samples -> the
        # raw PCM bytes that go on the wire. The same bytes object is
        # shared by every consumer; nobody downstream re-processes it.
        data = np.ascontiguousarray(indata).tobytes()
        try:
            self.queue.put_nowait(data)
        except queue.Full:
            logger.warning("Audio queue full, dropping chunk")
        with self._subscribers_lock:
            subscribers = list(self._subscribers)
        for sub in subscribers:
            try:
                sub.put_nowait(data)
            except queue.Full:
                # A slow side consumer (segmentation) must never stall
                # capture or the send path; it just misses a frame.
                logger.debug("Subscriber queue full, dropping frame")

    # -- side consumers -----------------------------------------------------
    def subscribe(self, maxsize=600):
        """Register an additional frame consumer and return its queue.

        Subscribers receive the same raw byte frames as the primary
        queue, in parallel. Bounded and drop-on-full: side pipelines
        (segmentation for translation) can lag or drop, never block.
        """
        q = queue.Queue(maxsize=maxsize)
        with self._subscribers_lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q):
        with self._subscribers_lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def get_audio_chunk(self, timeout=1.0):
        """Next raw PCM byte frame from the primary queue, or None."""
        try:
            return self.queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self):
        self.is_running = False
        if self.thread:
            self.thread.join(timeout=3.0)
        if self.stream:
            try:
                if self.stream.active:
                    self.stream.stop()
                self.stream.close()
            except Exception:
                pass

import sounddevice as sd
import numpy as np
import queue
import threading
import logging

logger = logging.getLogger(__name__)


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
    """Captures microphone audio as int16 PCM chunks.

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
            blocksize=max(512, int(samplerate * 0.1)),  # ~100 ms frames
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
        try:
            data = indata.flatten().copy()
            self.queue.put_nowait(data)
        except queue.Full:
            logger.warning("Audio queue full, dropping chunk")

    def get_audio_chunk(self, timeout=1.0):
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

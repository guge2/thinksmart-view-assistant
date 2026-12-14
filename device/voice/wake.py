"""Wake word spotting on two microphone streams: the echo-cancelled one, which ignores the device's own
voice, and the raw one, which still hears the user over loud music."""

import logging
import math
import os
import re
import select
import threading
import time
from contextlib import contextmanager

import sherpa_onnx

from audio import frame_level, open_recorder, pcm_to_floats, stop_process
from config import FRAME_BYTES, KEYWORDS_FILE, KWS_MODEL, RAW_CAPTURE_SOURCE, SAMPLE_RATE
from offline import KeywordStream, keyword_spotter

# Allow the speaker echo and capture buffers to drain after the device says its own name.
RAW_CAPTURE_TAIL = 0.3
RAW_GAIN = 4.0
AEC_GAIN = 2.0


def music_keywords(phrase, settings):
    """Boost the whole name over music. Only a repeated name can also be heard in two parts."""
    if not re.fullmatch(r"[一-鿿]{2,8}", phrase):
        return None
    words = [phrase]
    if phrase[:2] * 2 == phrase:
        words.append(phrase[:2])
    tokens = sherpa_onnx.text2token(words, tokens=f"{KWS_MODEL}/tokens.txt", tokens_type="ppinyin")
    score, threshold = settings.kws_score, settings.kws_threshold
    full = f"{' '.join(tokens[0])} :{score + 1:g} #{threshold * .64:g} @{phrase}"
    prefix = (f"{' '.join(tokens[1])} :{score + 2:g} #{threshold * .72:g} @music-prefix"
              if len(tokens) > 1 else None)
    return full, prefix


class WakeWord:
    """The wake phrase, its spotter, and the guard that keeps the raw microphone from waking on the
    device saying its own name."""

    def __init__(self, phrase, spotter, music_keywords=None):
        self.phrase = phrase
        self.spotter = spotter
        self.music_keywords = music_keywords
        self.raw_muted_until = 0.0

    @classmethod
    def from_settings(cls, phrase, settings):
        # Keep competing pronunciations alive when the singer masks a syllable.
        spotter = keyword_spotter(KWS_MODEL, KEYWORDS_FILE, settings.kws_threads,
                                  settings.kws_score, settings.kws_threshold, paths=6)
        return cls(phrase, spotter, music_keywords(phrase, settings))

    def stream(self, playing, *, raw=False):
        full, prefix = self.music_keywords if playing and self.music_keywords else (None, None)
        stream = KeywordStream(self.spotter, full)
        if not raw or not full:
            return stream
        # The encoder runs every eight 40 ms frames. Stagger the raw streams
        # against AEC with leading silence to spread out CPU work without delaying input.
        samples = FRAME_BYTES // 2
        stream.feed([0.0] * ((3 if prefix else 4) * samples))
        if not prefix:
            return stream
        half = KeywordStream(self.spotter, prefix)
        half.feed([0.0] * (5 * samples))
        return RepeatedWake(self.phrase, stream, half)

    def raw_allowed(self):
        return time.monotonic() >= self.raw_muted_until

    @contextmanager
    def guard(self, guarded):
        """Yields the callback to run when the guarded text starts playing, or None when unguarded."""
        def on_play():
            self.raw_muted_until = math.inf
        try:
            yield on_play if guarded else None
        finally:
            if guarded and self.raw_muted_until == math.inf:
                self.raw_muted_until = time.monotonic() + RAW_CAPTURE_TAIL


class RepeatedWake:
    """A single 小度 is only evidence for the next one. It never changes playback."""

    def __init__(self, phrase, full, prefix):
        self.phrase = phrase
        self.full = full
        self.prefix = prefix
        self.frames = 0
        self.last_prefix = -math.inf

    def feed(self, samples):
        self.frames += 1
        hit = self.full.feed(samples) or self.prefix.feed(samples)
        if hit != "music-prefix":
            if hit:
                self.last_prefix = -math.inf
            return hit
        gap = (self.frames - self.last_prefix) * FRAME_BYTES / (2 * SAMPLE_RATE)
        self.last_prefix = self.frames
        if 0.24 <= gap <= 2.0:
            self.last_prefix = -math.inf
            return self.phrase
        return ""


class WakeDetector:
    """Reads the echo-cancelled capture frame by frame and keeps a separate, continuous raw stream.

    mic supplies the capture statistics (progress, levels, dropped frames); session, music and
    alarms decide which stream may wake the assistant."""

    def __init__(self, mic, session, wake_word, music, alarms, open_raw=open_recorder):
        self.mic = mic
        self.session = session
        self.wake_word = wake_word
        self.music = music
        self.alarms = alarms
        self.open_recorder = open_raw
        self.aec_stream = None
        self.raw_capture = None
        self.raw_stream = None
        self.music_generation = None
        self.aec_buffer = bytearray()
        self.raw_buffer = bytearray()
        self.raw_retry_at = 0.0
        self.raw_started = 0.0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close_raw()

    def open_raw(self):
        if self.raw_capture is None and time.monotonic() >= self.raw_retry_at:
            try:
                self.raw_capture = self.open_recorder(RAW_CAPTURE_SOURCE)
                os.set_blocking(self.raw_capture.stdout.fileno(), False)
                self.raw_started = time.monotonic()
            except Exception as error:
                logging.warning("启动原始麦克风流失败: %s", error)
                self.close_raw()

    def close_raw(self, retry=True):
        capture, self.raw_capture = self.raw_capture, None
        self.raw_stream = None
        self.raw_buffer.clear()
        self.raw_retry_at = time.monotonic() + 5 if retry else 0
        if capture is not None:
            threading.Thread(target=stop_process, args=(capture,), name="raw-capture-close", daemon=True).start()

    def samples(self, frame, source, gain):
        peak = self.mic.levels[source] = frame_level(frame)
        # Leave headroom for loud syllables and speaker peaks, without changing playback.
        if self.music_generation is not None and peak * gain > 100:
            gain = 100 / peak
        return pcm_to_floats(frame, gain)

    def read_raw(self, allowed):
        capture = self.raw_capture
        if capture is None:
            return ""
        mic = self.mic
        result = ""
        try:
            received = 0
            while received < 128 * 1024:
                try:
                    data = os.read(capture.stdout.fileno(), 16384)
                except BlockingIOError:
                    break
                if not data:
                    raise RuntimeError("raw microphone stream ended")
                self.raw_buffer.extend(data)
                received += len(data)
            if received:
                mic.raw_progress = time.monotonic()
            elif time.monotonic() - max(self.raw_started, mic.raw_progress) > 2:
                raise RuntimeError("raw microphone stream timed out")
            if not allowed:
                self.raw_buffer.clear()
                self.raw_stream = None
                return ""
            # Keep a whole name through a short playback stall. Catch up two frames
            # at a time so raw decoding cannot starve the echo-cancelled microphone.
            limit = FRAME_BYTES * (25 if self.music_generation is not None else 8)
            if len(self.raw_buffer) > limit:
                drop = (len(self.raw_buffer) - limit + FRAME_BYTES - 1) // FRAME_BYTES * FRAME_BYTES
                mic.raw_dropped_frames += drop // FRAME_BYTES
                del self.raw_buffer[:drop]
                self.raw_stream = None
            if self.raw_stream is None:
                self.raw_stream = self.wake_word.stream(self.music_generation is not None, raw=True)
            for _ in range(min(2, len(self.raw_buffer) // FRAME_BYTES)):
                frame = bytes(self.raw_buffer[:FRAME_BYTES])
                del self.raw_buffer[:FRAME_BYTES]
                detected = self.raw_stream.feed(self.samples(frame, "raw", RAW_GAIN))
                result = result or detected
            return result
        except (OSError, RuntimeError, ValueError) as error:
            logging.warning("读取原始麦克风流失败: %s", error)
            self.close_raw()
            return ""

    def poll(self, capture):
        """Waits up to 0.25 s for audio. Returns (frame, wake word, source): the next complete
        echo-cancelled frame or None, the wake word heard or "", and which stream heard it."""
        session = self.session
        if session.mic_enabled.is_set():
            self.open_raw()
        elif self.raw_capture is not None:
            self.close_raw(retry=False)

        pipes = [capture.stdout]
        if self.raw_capture is not None:
            pipes.append(self.raw_capture.stdout)
        ready, _, _ = select.select(pipes, [], [], 0 if len(self.raw_buffer) >= FRAME_BYTES else 0.25)
        frame = None
        if capture.stdout in ready:
            chunk = os.read(capture.stdout.fileno(), FRAME_BYTES - len(self.aec_buffer))
            if not chunk:
                raise RuntimeError("microphone stream ended")
            self.aec_buffer.extend(chunk)
            if len(self.aec_buffer) == FRAME_BYTES:
                frame = bytes(self.aec_buffer)
                self.aec_buffer.clear()
        if frame is None and time.monotonic() - self.mic.progress > 4:
            raise RuntimeError("microphone stream timed out")

        player = self.music.player
        playing = session.phase == "idle" and player.state in ("loading", "playing") and not self.alarms.ringing
        generation = player.generation if playing and self.wake_word.music_keywords else None
        if generation != self.music_generation:
            if generation is None or self.music_generation is None:
                self.aec_stream = self.raw_stream = None
            elif isinstance(self.raw_stream, RepeatedWake):
                # A complete wake may span a track change, but two isolated hints may not.
                self.raw_stream.last_prefix = -math.inf
            self.music_generation = generation

        wake_enabled = session.mic_enabled.is_set() and session.phase not in ("wake", "listen")
        aec = ""
        if not wake_enabled:
            self.aec_stream = None
            if frame:
                self.mic.levels["aec"] = frame_level(frame)
        elif frame:
            if self.aec_stream is None:
                self.aec_stream = self.wake_word.stream(generation is not None)
            aec = self.aec_stream.feed(self.samples(frame, "aec", AEC_GAIN))
        if aec and (player.state == "playing" or session.phase == "speak" or self.alarms.ringing):
            self.read_raw(False)
            return frame, aec, "AEC"
        raw = self.read_raw(wake_enabled and self.wake_word.raw_allowed())
        if aec and not raw:
            return frame, aec, "AEC"
        return frame, raw, "raw"

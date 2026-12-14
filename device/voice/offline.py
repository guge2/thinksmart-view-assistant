"""Local keyword spotting for wake words and offline commands, and offline speech."""

import logging
import os
import subprocess
import tempfile
import time

import sherpa_onnx

from audio import frame_level, pcm_to_floats, stop_process
from config import SAMPLE_RATE


def model_paths(model_dir):
    prefix = "epoch-13-avg-2-chunk-16-left-64"
    if not os.path.isfile(os.path.join(model_dir, f"encoder-{prefix}.int8.onnx")):
        prefix = "epoch-12-avg-2-chunk-16-left-64"
    return {
        "tokens": os.path.join(model_dir, "tokens.txt"),
        "encoder": os.path.join(model_dir, f"encoder-{prefix}.int8.onnx"),
        "decoder": os.path.join(model_dir, f"decoder-{prefix}.onnx" if prefix.startswith("epoch-13-") else f"decoder-{prefix}.int8.onnx"),
        "joiner": os.path.join(model_dir, f"joiner-{prefix}.int8.onnx"),
    }


def keyword_spotter(model_dir, keywords_file, threads, score, threshold, *, paths=4):
    return sherpa_onnx.KeywordSpotter(
        **model_paths(model_dir), keywords_file=keywords_file, num_threads=threads,
        sample_rate=SAMPLE_RATE, feature_dim=80, max_active_paths=paths,
        keywords_score=score, keywords_threshold=threshold, provider="cpu",
    )


class KeywordStream:
    def __init__(self, spotter, keywords=None):
        self.spotter = spotter
        self.stream = spotter.create_stream(keywords)

    def feed(self, samples):
        # Include quiet frames. The spotter needs the gaps between words.
        self.stream.accept_waveform(SAMPLE_RATE, samples)
        while self.spotter.is_ready(self.stream):
            self.spotter.decode_stream(self.stream)
            result = self.spotter.get_result(self.stream)
            if result:
                self.spotter.reset_stream(self.stream)
                return result
        return ""


class OfflineCommands:
    def __init__(self, model_dir, keywords_file, threads=1):
        self.spotter = keyword_spotter(model_dir, keywords_file, threads, 3.0, 0.1)

    def listen(self, session, mic, ui, wait_seconds=8):
        """Capture one command; caller owns the already-open microphone."""
        stream = KeywordStream(self.spotter)
        deadline = time.monotonic() + wait_seconds
        while not session.stop_requested and time.monotonic() < deadline:
            if session.cancel_requested.is_set() or not session.mic_enabled.is_set():
                return ""
            frame = mic.read()
            ui.emit("level", v=frame_level(frame))
            result = stream.feed(pcm_to_floats(frame))
            if result:
                return result
        return ""


def speak(text, cancelled=None, on_play=None):
    """Speak a short response without network; return whether playback succeeded."""
    try:
        # pw-play reads stdin as raw 48 kHz stereo; a file keeps espeak's WAV header and rate.
        with tempfile.NamedTemporaryFile(suffix=".wav") as sound:
            subprocess.run(
                ["/usr/bin/espeak-ng", "-v", "cmn", "-s", "160", "-a", "100", "-w", sound.name, "--", text],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=True,
            )
            if cancelled is not None and cancelled():
                return False
            if on_play is not None:
                on_play()
            playback = subprocess.Popen(
                ["/usr/bin/pw-play", "--media-role", "Assistant", sound.name],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    if cancelled is not None and cancelled():
                        return False
                    if playback.poll() is not None:
                        return playback.returncode == 0
                    time.sleep(0.05)
                return False
            finally:
                stop_process(playback)
    except (OSError, subprocess.SubprocessError) as error:
        logging.warning("离线语音播放失败：%s", error)
        return False

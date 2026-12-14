import os
import struct
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import device_stubs  # noqa: F401
import session as S
import wake
from config import FRAME_BYTES
from session import Session


class WakeCooldownTests(unittest.TestCase):
    def test_only_accepted_hits_start_cooldown(self):
        s = Session()
        s.phase = "listen"
        with patch.object(S.time, "monotonic", side_effect=[10, 11, 12]):
            self.assertIsNone(s.accept_wake("raw"))
            s.phase = "speak"
            self.assertEqual(s.accept_wake("raw"), "barge")
            self.assertTrue(s.cancel_requested.is_set())
            s.barge_in_requested.clear()
            self.assertIsNone(s.accept_wake("AEC"))
        self.assertEqual(s.wake_hits, 1)
        self.assertEqual(s.last_wake_mono, 11)
        self.assertEqual(s.timing["source"], "raw")

    def test_idle_wake_starts_a_turn_and_keeps_the_screen_on(self):
        s = Session()
        s.screen_off_pending = True
        self.assertEqual(s.accept_wake("AEC"), "start")
        self.assertFalse(s.cancel_requested.is_set())
        self.assertFalse(s.screen_off_pending)


class WakeGuardTests(unittest.TestCase):
    def test_guard_mutes_raw_only_while_and_just_after_playing(self):
        word = wake.WakeWord("小度小度", Mock())
        with word.guard(False) as on_play:
            self.assertIsNone(on_play)
        self.assertTrue(word.raw_allowed())
        with word.guard(True) as on_play:
            on_play()
            self.assertFalse(word.raw_allowed())
        remaining = word.raw_muted_until - time.monotonic()
        self.assertLessEqual(remaining, wake.RAW_CAPTURE_TAIL)
        self.assertGreater(remaining, 0)

    def test_guard_unused_when_the_word_never_played(self):
        word = wake.WakeWord("小度小度", Mock())
        with word.guard(True):
            pass
        self.assertTrue(word.raw_allowed())


class MusicWakeTests(unittest.TestCase):
    def test_only_raw_music_streams_get_staggered_start_times(self):
        spotter = Mock()
        spotter.is_ready.return_value = False
        aec, full, half, idle = [Mock() for _ in range(4)]
        spotter.create_stream.side_effect = [aec, full, half, idle]
        word = wake.WakeWord("小度小度", spotter, ("full", "half"))
        word.stream(True)
        word.stream(True, raw=True)
        word.stream(False, raw=True)
        aec.accept_waveform.assert_not_called()
        idle.accept_waveform.assert_not_called()
        for stream, frames in ((full, 3), (half, 5)):
            stream.accept_waveform.assert_called_once_with(wake.SAMPLE_RATE, [0.0] * (frames * FRAME_BYTES // 2))

    def test_gain_matches_the_original_for_every_s16_sample(self):
        values = range(-32768, 32768)
        data = struct.pack("<65536h", *values)
        for gain in (1, wake.AEC_GAIN, wake.RAW_GAIN):
            expected = [max(-1.0, min(1.0, value / 32768 * gain)) for value in values]
            self.assertEqual(wake.pcm_to_floats(data, gain), expected)

    def test_repeated_name_needs_two_separate_hits(self):
        stream = wake.WakeWord("小度小度", Mock(), ("full", "prefix")).stream(True, raw=True)
        stream.full.feed = Mock(return_value="")
        stream.prefix.feed = Mock(return_value="music-prefix")
        self.assertEqual(stream.feed([]), "")
        self.assertEqual(stream.feed([]), "")
        stream.frames += 12
        self.assertEqual(stream.feed([]), "小度小度")
        self.assertEqual(stream.feed([]), "")
        stream.frames += 90
        self.assertEqual(stream.feed([]), "")

    def test_custom_name_uses_only_the_full_keyword(self):
        settings = SimpleNamespace(kws_score=1.0, kws_threshold=0.25)
        with patch.object(wake.sherpa_onnx, "text2token", return_value=[["x"]]) as tokens:
            self.assertEqual(wake.music_keywords("小爱同学", settings), ("x :2 #0.16 @小爱同学", None))
        self.assertEqual(tokens.call_args.args[0], ["小爱同学"])

    def test_music_keywords_need_a_chinese_name(self):
        settings = SimpleNamespace(kws_score=1.0, kws_threshold=0.25)
        self.assertIsNone(wake.music_keywords("hey", settings))
        with patch.object(wake.sherpa_onnx, "text2token", return_value=[["x", "iao3"], ["x"]]):
            full, prefix = wake.music_keywords("小度小度", settings)
        self.assertEqual(full, "x iao3 :2 #0.16 @小度小度")
        self.assertEqual(prefix, "x :3 #0.18 @music-prefix")


class DetectorTests(unittest.TestCase):
    def test_music_boosts_both_mics_without_turning_down_the_player(self):
        session = Session()
        session.mic_enabled.set()
        player = Mock(state="playing", generation=1)
        spotter = Mock()
        spotter.is_ready.return_value = False
        word = wake.WakeWord("小度小度", spotter, ("full", "half"))
        mic = SimpleNamespace(progress=time.monotonic(), raw_progress=0, levels={}, raw_dropped_frames=0)
        aec, aec_write = os.pipe()
        raw, raw_write = os.pipe()
        self.addCleanup(os.close, aec_write)
        self.addCleanup(os.close, raw_write)
        aec, raw = self.enter_pipe(aec), self.enter_pipe(raw)
        detector = wake.WakeDetector(mic, session, word, SimpleNamespace(player=player),
                                     SimpleNamespace(ringing=False), open_raw=lambda _: raw)

        def poll():
            os.write(aec_write, bytes(FRAME_BYTES))
            os.write(raw_write, bytes(FRAME_BYTES))
            return detector.poll(aec)[1:]

        self.assertEqual(poll()[0], "")
        self.assertEqual(spotter.create_stream.call_args_list, [call("full"), call("full"), call("half")])
        detector.raw_stream.prefix.feed = Mock(return_value="music-prefix")
        self.assertEqual(poll()[0], "")
        self.assertEqual(player.mock_calls, [])
        previous = detector.raw_stream
        player.generation += 1
        player.state = "loading"
        previous.frames += 12
        self.assertEqual(poll()[0], "")
        player.state = "playing"
        poll()
        self.assertIs(detector.raw_stream, previous)
        os.write(raw_write, bytes(10 * FRAME_BYTES))
        for _ in range(5):
            detector.poll(aec)
        self.assertEqual((mic.raw_dropped_frames, len(detector.raw_buffer)), (0, 0))
        self.assertIs(detector.raw_stream, previous)
        detector.aec_stream.feed = Mock(return_value="小度小度")
        self.assertEqual(poll(), ("小度小度", "AEC"))
        player.state = "paused"
        poll()
        self.assertEqual(spotter.create_stream.call_args_list[-2:], [call(None), call(None)])

    def test_playback_peaks_do_not_clip_loud_syllables(self):
        mic = SimpleNamespace(levels={})
        detector = wake.WakeDetector(mic, Session(), Mock(), Mock(), Mock())
        detector.music_generation = 1
        frame = struct.pack("<3h", 8192, 16384, -24576)
        self.assertEqual(detector.samples(frame, "raw", 4), [1/3, 2/3, -1.0])
        self.assertEqual(mic.levels["raw"], 75)

    def test_raw_hit_while_aec_frame_is_incomplete(self):
        session = Session()
        session.mic_enabled.set()
        spotter = Mock()
        spotter.get_result.return_value = "小度小度"
        mic = SimpleNamespace(progress=time.monotonic(), raw_progress=0, levels={}, raw_dropped_frames=0)
        music = SimpleNamespace(player=SimpleNamespace(state="stopped"))
        alarms = SimpleNamespace(ringing=False)
        pipes = [os.pipe(), os.pipe()]
        for _, write_fd in pipes:
            self.addCleanup(os.close, write_fd)
        (aec, aec_write), (raw, raw_write) = pipes
        aec = self.enter_pipe(aec)
        raw = self.enter_pipe(raw)
        detector = wake.WakeDetector(mic, session, wake.WakeWord("小度小度", spotter), music, alarms,
                                     open_raw=lambda _: raw)
        os.write(aec_write, b"\0\0")
        os.write(raw_write, bytes(FRAME_BYTES))
        self.assertEqual(detector.poll(aec), (None, "小度小度", "raw"))
        os.write(aec_write, bytes(FRAME_BYTES - 2))
        self.assertEqual(detector.poll(aec)[0], bytes(FRAME_BYTES))
        for phase in ("wake", "listen"):
            session.phase = phase
            os.write(aec_write, bytes(FRAME_BYTES))
            os.write(raw_write, bytes(FRAME_BYTES))
            self.assertEqual(detector.poll(aec), (bytes(FRAME_BYTES), "", "raw"))
        session.phase = "speak"
        os.write(raw_write, bytes(FRAME_BYTES))
        self.assertEqual(detector.poll(aec), (None, "小度小度", "raw"))

    def test_capture_timeout(self):
        session = Session()
        mic = SimpleNamespace(progress=time.monotonic() - 5, raw_progress=0, levels={}, raw_dropped_frames=0)
        detector = wake.WakeDetector(mic, session, wake.WakeWord("小度小度", Mock()), Mock(), Mock())
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, write_fd)
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            detector.poll(self.enter_pipe(read_fd))

    def enter_pipe(self, fd):
        pipe = os.fdopen(fd, "rb", buffering=0)
        self.addCleanup(pipe.close)
        return SimpleNamespace(stdout=pipe)


if __name__ == "__main__":
    unittest.main()

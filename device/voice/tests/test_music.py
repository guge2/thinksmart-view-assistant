import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import music


class SelectionTests(unittest.TestCase):
    def setUp(self):
        service = self.service = music.MusicService.__new__(music.MusicService)
        service.request_lock = threading.RLock()
        service.request_serial = 0
        service.requests = self.enterContext(ThreadPoolExecutor(max_workers=1))
        service.player = Mock(mode="shuffle", ducked=False)
        service.qq = Mock()
        service.sources = [service.qq, Mock()]
        service.resolve = Mock(return_value=("url", {}))
        self.song = {"title": "晴天", "artist": "周杰伦"}
        self.wrong = {"title": "宅", "artist": "晴天"}

    def test_song_and_artist_on_fallback_source(self):
        self.service.qq.search.return_value = [self.wrong, dict(self.song, artist="翻唱")]
        self.service.sources[1].search.return_value = [self.wrong, dict(self.song, title="晴天 (Live)"), self.song]
        for text in ("周杰伦的《晴天》。", "周杰伦的晴天", "周杰伦的《晴天》晴天晴天"):
            self.assertEqual(self.service.search(music.clean_query(text)), [self.song])
        self.service.sources[1].search.return_value = [self.wrong]
        self.assertFalse(self.service.play_query("周杰伦的《晴天》")[1])
        self.service.player.play.assert_not_called()

    def test_qq_search_accepts_sparse_song_metadata(self):
        qq = music.QQMusic.__new__(music.QQMusic)
        songs = [{"id": 1}, {"id": 2, "mid": "song", "title": "晴天", "singer": [{"name": "周杰伦"}]}]
        qq.call = Mock(return_value={"body": {"item_song": songs}})
        self.assertEqual(qq.search("周杰伦 晴天"), [
            {**self.song, "src": "qq", "id": 2, "mid": "song", "media": None, "dur": 0}
        ])

    def test_play_music_prefers_favorites_and_keeps_explicit_recommendations(self):
        self.service.qq.favorites.return_value = [self.song]
        self.service.qq.recommend.return_value = [self.wrong]
        self.service.play_query(music.clean_query("音乐"))
        self.assertEqual(self.service.player.play.call_args.args[1], self.song)
        self.service.qq.recommend.assert_not_called()
        self.service.play_query(music.clean_query("推荐歌曲"))
        self.assertEqual(self.service.player.play.call_args.args[1], self.wrong)
        self.service.resolve.side_effect = [(None, None), ("url", {})]
        self.assertTrue(self.service.play_query("")[1])
        self.assertEqual(self.service.player.play.call_args.args[1], self.wrong)


class MusicRegressionTest(unittest.TestCase):
    def test_describe_sleep_timer_uses_monotonic(self):
        service = music.MusicService.__new__(music.MusicService)
        service.account = {"s": "none"}
        service.held = False
        service.player = music.Player(
            resolve=lambda t: (None, None),
            extend=lambda t: [],
            notify=lambda *a, **k: None,
            duck_level=0.3,
            mode="shuffle",
        )
        service.player.queue = [{"src": "qq", "id": "1", "title": "稻香", "artist": "周杰伦"}]
        service.player.index = 0
        service.player.state = "playing"
        service.player.set_sleep(15)
        desc = service.describe()
        self.assertIn("剩余约15分钟停止", desc)

    def test_alarm_fade_does_not_leak_into_normal_playback(self):
        with patch.object(threading.Thread, "start"):
            player = music.Player(None, None, lambda _: None, 0.2, "order")
        song = {"src": "qq", "id": "1", "title": "稻香", "artist": "周杰伦"}
        with patch.object(music.time, "monotonic", side_effect=[10, 10, 25, 41, 42]):
            player.play([song], alarm=True)
            self.assertAlmostEqual(player.playback_gain(), 0.15)
            self.assertAlmostEqual(player.playback_gain(), 0.575)
            self.assertEqual(player.playback_gain(), 1)
            player.play([song], alarm=True)
        player.play([song])
        self.assertEqual(player.playback_gain(), 1)
        player.ducked = True
        self.assertEqual(player.playback_gain(), 0.2)

    def test_download_rejects_non_http_scheme(self):
        dl = music.Download("file:///etc/passwd", {}, threading.Condition())
        deadline = time.monotonic() + 2
        while not dl.finished and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(dl.finished)
        self.assertIsInstance(dl.error, ValueError)

    def test_track_change_wakes_decoder_waiting_for_download(self):
        condition = threading.Condition()
        track_changed = threading.Event()
        waiting = threading.Event()
        with patch.object(music.Download, "run"):
            download = music.Download("https://example.com/song.mp3", {}, condition)

        def alive():
            waiting.set()
            return not track_changed.is_set()

        chunks = []
        reader = threading.Thread(target=lambda: chunks.append(download.get(0, alive)), daemon=True)
        reader.start()
        self.assertTrue(waiting.wait(1))
        with condition:
            track_changed.set()
            condition.notify_all()
        reader.join(1)
        self.assertEqual(chunks, [None])


if __name__ == "__main__":
    unittest.main()

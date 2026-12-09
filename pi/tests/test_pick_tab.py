import unittest

from adswap import player

WATCH = {"type": "page", "url": "https://tv.youtube.com/watch/abc?vp=1"}
GUIDE = {"type": "page", "url": "https://tv.youtube.com/live"}
SCRATCH = {"type": "page", "url": "https://tv.youtube.com/live" + player.SCRATCH_MARK}
OTHER = {"type": "page", "url": "about:blank"}


class PickTab(unittest.TestCase):
    def test_the_watch_page_wins_whatever_the_order(self):
        for pages in ([SCRATCH, GUIDE, WATCH], [WATCH, SCRATCH], [OTHER, GUIDE, WATCH, SCRATCH]):
            self.assertIs(player.pick_tab(pages), WATCH)

    def test_no_watch_page_means_the_first_youtube_page_that_is_not_the_scratch_tab(self):
        self.assertIs(player.pick_tab([SCRATCH, OTHER, GUIDE]), GUIDE)

    def test_no_match_falls_back_to_the_first_page_as_before(self):
        self.assertIs(player.pick_tab([OTHER, SCRATCH]), OTHER)

    def test_the_scratch_tab_alone_is_no_tab(self):
        for pages in ([], [SCRATCH]):
            with self.assertRaises(ConnectionError):
                player.pick_tab(pages)

    def test_a_scratch_tab_that_wandered_to_a_watch_url_is_still_not_the_tv(self):
        wandered = {"type": "page", "url": WATCH["url"] + player.SCRATCH_MARK}
        self.assertIs(player.pick_tab([wandered, GUIDE]), GUIDE)


if __name__ == "__main__":
    unittest.main()

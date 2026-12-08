import unittest

from adswap.state import BREAK, GAME, Signals, StateMachine

AD = Signals(scorebug=False, ad_audio=0.9, game_audio=0.1)
PLAY = Signals(scorebug=True, game_audio=0.9)
SKYCAM = Signals(scorebug=False, game_audio=0.9)  # no scorebug but commentators


def run(sm, signals, start, secs, hz=4):
    t = start
    for _ in range(int(secs * hz)):
        sm.update(signals, t)
        t += 1 / hz
    return t


class StateTests(unittest.TestCase):
    def test_enters_break_after_sustained_ad_evidence(self):
        sm = StateMachine()
        run(sm, AD, 0, 1.0)
        self.assertEqual(sm.state, GAME)  # too brief
        run(sm, AD, 1.0, 3.0)
        self.assertEqual(sm.state, BREAK)

    def test_one_noisy_tick_does_not_flip(self):
        sm = StateMachine()
        t = run(sm, PLAY, 0, 5)
        sm.update(AD, t)
        sm.update(PLAY, t + 0.25)
        self.assertEqual(sm.state, GAME)

    def test_scorebug_missing_but_game_audio_stays_game(self):
        sm = StateMachine()
        run(sm, SKYCAM, 0, 20)
        self.assertEqual(sm.state, GAME)

    def test_replay_wipe_is_not_an_ad(self):
        sm = StateMachine()
        run(sm, Signals(scorebug=False, replay_wipe=True, ad_audio=0.9), 0, 10)
        self.assertEqual(sm.state, GAME)

    def test_leaves_break_when_game_returns(self):
        sm = StateMachine()
        t = run(sm, AD, 0, 5)
        self.assertEqual(sm.state, BREAK)
        run(sm, PLAY, t, 2)
        self.assertEqual(sm.state, GAME)

    def test_black_silence_alone_counts_as_ad(self):
        sm = StateMachine()
        run(sm, Signals(black_silence=True), 0, 4)
        self.assertEqual(sm.state, BREAK)


if __name__ == "__main__":
    unittest.main()

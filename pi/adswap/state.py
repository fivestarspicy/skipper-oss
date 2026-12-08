"""the GAME / BREAK state machine, with hysteresis.

pure logic, no hardware: feed it one `Signals` per tick (a tick = one sampled
frame, ~2-5 per second) and it tells you the current state. that makes it easy
to test with fake inputs now and plug real detectors in later.

hysteresis = don't flip on one noisy tick. we need evidence to *stay* true for
a while before switching, and the two directions use different amounts of time
(asymmetric), because the two mistakes cost different things:
  - slow to enter BREAK  -> a few seconds of ad leak through
  - slow to exit  BREAK  -> nature image covers a few seconds of play
design choice: ~3s of ad leak is acceptable, so we lean toward not covering real play: enter slow-ish (3s), exit fast (1s).
"""
from dataclasses import dataclass

GAME, BREAK = "GAME", "BREAK"


@dataclass
class Signals:
    """each field is None when the detector has no opinion this tick."""
    scorebug: bool | None = None       # score/clock overlay visible? strong "game"
    game_audio: float | None = None    # 0..1 commentator+crowd bed likelihood
    ad_audio: float | None = None      # 0..1 jingle / loudness-jump likelihood
    black_silence: bool | None = None  # black frames + silence between spots
    replay_wipe: bool | None = None    # network stinger: replay, still in game


@dataclass
class Config:
    enter_break_s: float = 3.0   # ad evidence must hold this long to enter BREAK (~3s of ad leak is acceptable)
    exit_break_s: float = 1.0    # game evidence must hold this long to leave it
    ad_threshold: float = 0.5
    game_threshold: float = 0.5


def ad_evidence(s: Signals, c: Config) -> bool:
    """do the signals say 'this is an ad'? scorebug absence alone is weak, so
    it never counts by itself; it needs an audio or black/silence signal too."""
    if s.replay_wipe or s.scorebug:
        return False
    audio_ad = s.ad_audio is not None and s.ad_audio >= c.ad_threshold
    no_game_audio = s.game_audio is not None and s.game_audio < c.game_threshold
    return bool(s.black_silence) or audio_ad or (s.scorebug is False and no_game_audio)


def game_evidence(s: Signals, c: Config) -> bool:
    """do the signals say 'the game is back'? scorebug alone is enough."""
    if s.scorebug or s.replay_wipe:
        return True
    return s.game_audio is not None and s.game_audio >= c.game_threshold


class StateMachine:
    def __init__(self, config: Config | None = None):
        self.cfg = config or Config()
        self.state = GAME
        self._since: float | None = None  # when the current run of evidence began

    def update(self, s: Signals, now: float) -> str:
        """feed one tick at time `now` (seconds). returns the state after it."""
        if self.state == GAME:
            evidence, needed = ad_evidence(s, self.cfg), self.cfg.enter_break_s
            target = BREAK
        else:
            evidence, needed = game_evidence(s, self.cfg), self.cfg.exit_break_s
            target = GAME

        if not evidence:
            self._since = None  # streak broken, start over
        else:
            if self._since is None:
                self._since = now
            if now - self._since >= needed:
                self.state, self._since = target, None
        return self.state

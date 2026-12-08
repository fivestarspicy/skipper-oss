"""turn raw frames/audio into the `Signals` the state machine eats.

two visual detectors use template matching (slide a small reference picture
over the frame, get a 0..1 'how much does it look like this' score):
  - corner logo bug (the network's little logo, top right). stays on during
    replays, skycam, crowd shots, and disappears in commercials: the most
    robust single visual signal we've found so far
  - scorebug band (score/clock bar at the bottom). a strong 'game' signal,
    but hides during some shots
audio: ads are *jumpy* (spot to spot, music, voices) while commentary + crowd
is a steady bed, so we track how much per-second loudness moves.

templates are crops of network graphics, so they live outside git
(not in this repo) until we decide how to ship them.
"""
from collections import deque

import cv2
import numpy as np

W, H = 1280, 720  # all regions below are in 1280x720 coordinates


class TemplateDetector:
    """present(frame) -> (score, bool). region = (x0, y0, x1, y1) to search in;
    the template is a crop that fits inside it with a few px of slack."""

    def __init__(self, template_path, region, threshold=0.5):
        tpl = cv2.imread(template_path)
        if tpl is None:
            raise FileNotFoundError(template_path)
        self.tpl = cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY)
        self.region = region
        self.threshold = threshold

    def score(self, frame):
        x0, y0, x1, y1 = self.region
        g = cv2.cvtColor(frame[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
        return float(cv2.matchTemplate(g, self.tpl, cv2.TM_CCOEFF_NORMED).max())

    def present(self, frame):
        s = self.score(frame)
        return s, s >= self.threshold


# regions for the fox 'big noon saturday' broadcast we recorded (1280x720)
FOX_DOG_REGION = (1050, 18, 1245, 105)
FOX_SCOREBUG_REGION = (355, 568, 945, 708)


class LoudnessJumpiness:
    """mean |change| in per-second loudness (dB) over the last `window` seconds.
    commentary bed ~0.5, ad breaks ~1.8 on our one sample clip."""

    def __init__(self, window=8):
        self.recent = deque(maxlen=window)
        self.prev = None

    def update(self, rms_db):
        if self.prev is not None:
            self.recent.append(abs(rms_db - self.prev))
        self.prev = rms_db
        return float(np.mean(self.recent)) if self.recent else 0.0

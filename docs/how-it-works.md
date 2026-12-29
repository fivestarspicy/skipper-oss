# How it works

```mermaid
flowchart LR
    A[YouTube TV plays<br>in Chromium on the Pi] --> B[Once a second,<br>take one frame]
    B --> C[A small image model<br>describes the frame]
    C --> D[A classifier says<br>game, studio or ad]
    D --> E[A filter weighs that<br>against the last minutes]
    E -->|break| F[Cover the picture,<br>mute the sound]
    E -->|game| G[Show the game]
```

One frame isn't enough to decide on. A replay can look like an ad, and an ad can show football. So the filter also uses time: breaks usually last minutes, and so do stretches of play. It covers when it's at least 60% sure it's a break, and uncovers when that drops below 40%. The gap keeps the cover from flickering.

The video keeps playing under the cover. That's how Skipper notices the game is back.

All of this happens on the Pi. Frames are looked at and thrown away, unless you turn on recording yourself. [Security](../SECURITY.md#what-leaves-your-pi) lists every connection the Pi makes.

## How often it's wrong

In tests on 44 recorded games, it hid about **92% of ad time** and covered about **1.5% of the game** by mistake. Every game was scored by a version of the detector that hadn't seen it. The games were NFL, college football, NBA, WNBA, MLB and NHL.

These are all recordings of live games, with no studio shows among them. Expect more wrong covers on studio shows like pregame and highlights.

- Most breaks are covered about a second after they start. About 1 in 10 takes more than 10 seconds.
- The game is usually back about a second after the break ends.
- In about 1 break in 3, the cover comes off early and you see a few seconds of an ad, typically 4. That's the price of getting the game back quickly.
- Basketball is the weakest sport.
- NBA TV is the hardest channel, because it fills breaks with highlights of other games.

## What we haven't tested

- Any Pi other than the Pi 5.
- Many different TVs. Skipper runs the TV at 1080p, 60 times a second. A TV that needs something else needs [a changed setting](../pi/systemd/README.md#hardened-defaults-player-mode).
- Sports other than the ones above. Expect more mistakes there.
- Shows and movies. Skipper is made for live sports.

## When it gets it wrong

These limits keep a mistake from ruining the game:

- A cover never stays up for more than 9 minutes.
- If the video stops coming for 60 seconds while the cover is up, the cover comes down and the sound comes back.
- A frozen stream or an error page gets restarted without you doing anything.

The commands, files and settings behind this are in [the runtime's README](../pi/README.md).

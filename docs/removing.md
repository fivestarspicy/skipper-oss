# Removing Skipper, or giving the Pi away

## Take it off your own Raspberry Pi OS

```
skipper uninstall --dry-run    # only shows what would go
skipper uninstall
```

It lists what it will remove and asks first. That includes the YouTube TV sign-in on this Pi, its settings and its logs. Your files and your other programs stay. A cover picture you chose is saved as `~/skipper-picture.jpg`.

- To keep the sign-in for later: `skipper uninstall --keep-login`.
- System packages stay, since other programs may use them by now. It prints the command that removes them.

## Stop using the SD card image

Skipper is the whole system on that card, so there's nothing to uninstall. Put another card in the Pi, or flash this one again with Raspberry Pi Imager.

## Before you give the Pi or the card away

The card holds your YouTube TV sign-in and your Wi-Fi password. `skipper uninstall` removes the sign-in, but not the Wi-Fi password, which belongs to Raspberry Pi OS.

1. **Sign the Pi out from Google's side.** Open [your Google Account](https://myaccount.google.com), then **Security & sign-in**, then **Manage all devices**. Pick the Pi and sign out. This also works when the Pi is already gone. It may be listed as a Linux computer.
2. **Flash the card again.** Use the Skipper image if the next person wants Skipper, and they get the setup from the first step. Otherwise use Raspberry Pi OS.
3. **If you don't know the person, keep the card** and give the Pi away without it. Flashing doesn't overwrite every old byte. Nothing from Skipper is stored on the Pi itself.

If your Pi starts from an SSD, the same goes for the SSD.

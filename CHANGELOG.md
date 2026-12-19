# Changelog

## 0.5.0
- Music shows: the room's lights follow whatever Music Assistant plays, phone closed. Glowform joins Music Assistant as a "Glowform lights" player; group it with a speaker. Each light gets its frame early by its own delay, so every light lands on the beat with the music. The lights go back to what they were doing when the music stops. Save one from the app's Music mode.

## 0.4.4
- Glowform now lives at github.com/glowform/glowform-homeassistant. If you installed it from the old address, remove that repository in HACS and add this one.
- Shows the Glowform icon in Home Assistant (2026.3 and later).

## 0.4.3
- Says what stopped the last show and when: the Glowform panel and app show "Stopped … by …", and `switch.glowform_show` carries `stopped_at`, `stopped_by` and `stop_reason`, so Home Assistant's history explains a show that ended overnight. The app sends why it stopped one (a scan, an effect on the phone, Colour & Brightness…).
- A light whose frame fails no longer ends the show for every light, and the frame loop starts again by itself if it ever fails, instead of leaving the switch on while the lights stop.

## 0.4.2
- Older Twinkly firmware plays shows: Gen I sets and Gen II sets before firmware 2.4.14 get the real-time frames they take (the app now asks each light which it takes). Shows saved by older apps keep working as before.
- The panel says when something else keeps signing in to a Twinkly set (such as Home Assistant's own Twinkly integration), since the set pauses each time.

## 0.4.1
- Version bump so HACS offers a fresh download. If setup failed with "No module named custom_components.glowform.switch", the earlier download was incomplete: redownload in HACS and restart.

## 0.4.0
- Glowform is now a Home Assistant integration (install with HACS), replacing the Glowform Hub add-on.
  It runs on Home Assistant's own address and sign-in: no port, no hub key, nothing to discover.
- Glowform panel in the sidebar, `switch.glowform_show` and `select.glowform_saved_show`.
- Plays pixel controllers over sACN (E1.31), Art-Net and DDP.
- Keeps up to 12 saved shows, one per room and effect.
- Twinkly sets are checked every second, so a show comes back fast when another app signs in to the light.
- A pixel controller that can't be found yet (still booting, or a .local name) is tried again every 20 s.
- Stopping a show ends each pixel controller on a dark frame, so it doesn't hold the last look.

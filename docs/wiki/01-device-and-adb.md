# Device & ADB

## Device

| Property             | Value                                        |
| -------------------- | -------------------------------------------- |
| Model                | reference Android device (Android 13)                      |
| Serial               | `10608373C6104128`                           |
| `wm size`            | 720x1612 (portrait)                          |
| Real screencap frame | **1612x720** (landscape) RGBA PNG            |
| Density              | 320                                          |
| Game package         | `com.mobile.legends`                         |
| Game activity        | `com.moba.unityplugin.MobaGameUnityActivity` |

## First rule: trust the PNG, not `wm size`

`wm size` reports the panel in its natural portrait orientation. MLBB renders
landscape, and `adb exec-out screencap -p` returns what is actually on screen:

```python
img = decode_png(controller.screencap_png())
h, w = img.shape[:2]        # 720, 1612  ← use these
```

Every ROI in a profile is written against a profile `base_width/base_height` and
rescaled by `LayoutProfile.scaled()`. Getting the base wrong silently breaks all
detection (empty crops, no error).

## Orientation is not constant

```bash
adb shell dumpsys display | rg mCurrentOrientation   # 0 = portrait, 1 = landscape
```

The device flips to **0** on the launcher, the notification shade, or when the
screen sleeps. In that state a 1612x720 button box is partly outside the frame —
`TicketGuard.read_ticket()` returns `TicketReading(None, 0.0)` instead of
crashing (it used to crash, and that killed a recording).

## ADB recipes used by this project

```bash
adb devices -l                                     # serials and models
adb kill-server && adb start-server                # fix "unauthorized"
adb exec-out screencap -p > shot.png               # lossless frame (RGBA PNG)
adb shell input tap X Y                            # tap
adb shell input swipe X1 Y1 X2 Y2 MS               # swipe / drag
adb shell wm size                                  # panel size (portrait!)
adb shell dumpsys window | rg mCurrentFocus        # which app has focus
adb shell am force-stop com.mobile.legends         # DISABLED by policy (see 05)
adb shell monkey -p com.mobile.legends -c android.intent.category.LAUNCHER 1
adb shell input keyevent KEYCODE_WAKEUP            # wake screen
adb shell wm dismiss-keyguard                      # dismiss lock screen
adb shell cmd statusbar collapse                   # close the notification shade
```

## Performance reality

| Operation               | Measured cost                      |
| ----------------------- | ---------------------------------- |
| `exec-out screencap -p` | 0.4–1.3 s                          |
| Achieved capture rate   | **~1.3 fps** (101 frames / 73.8 s) |
| Ticket pre-read         | ~0.9–1.1 s                         |

Consequences:

- Reaction-driven play at 1.3 fps is not enough. Long term, use
  `adb shell screenrecord` or scrcpy's video stream for a real frame rate; the
  current path is fine for observation and calibration.
- `TicketGuard.start_bounded` enforces its budget with a **watchdog thread**
  precisely because one screencap can take over a second.
- `config.yaml` `runtime.tick_seconds: 0.45` describes intent, not the current
  achievable rate.

## Failure modes seen

| Symptom                                        | Cause                                   | Fix                                             |
| ---------------------------------------------- | --------------------------------------- | ----------------------------------------------- |
| `unauthorized` in `adb devices`                | stale adb server                        | `adb kill-server && adb start-server`           |
| black portrait screencap                       | notification shade open / screen asleep | wake + collapse shade                           |
| `libpng error: PNG input buffer is incomplete` | truncated screencap                     | retry; never abort a session over one bad frame |
| `error: device ... not found`                  | device unplugged mid-run                | runs must degrade gracefully, not crash         |
| `app is not responding`                        | not seen yet                            | —                                               |

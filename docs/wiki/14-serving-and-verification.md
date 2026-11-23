# Serving and semantic verification

Serving is believed to use a drag from finished food to the customer, based on
COMMUNITY_2025 reports. There is no local serving recording or attached device
in this work, so the drag path is **not locally verified**. `serve_gesture`
therefore defaults to `tap`; drag remains an explicit, evidence-limited option,
not a proven gesture.

A whole-screen image difference is never accepted as proof that a serve
succeeded. The screen may change for unrelated reasons. `verify_serve` requires
a semantic change on the targeted customer's card: the card disappears, or the
requested food's outstanding count decreases (or any food decreases only when
the action has no item specified). Confidence below the configured floor rejects
the evidence.

## Evidence needed to promote drag serving

Record a real, manually served order on the target device, including frames
immediately before and after the gesture, source food position, drag start/end
coordinates and duration, customer/card identity, and the card's item
quantities. Include a failed or rejected drag if possible, to establish a
negative control. Replay the recording and verify the card-level quantity
transition before treating drag as validated or changing the default.

Offline synthetic observations and community reports do not establish real
device behavior.

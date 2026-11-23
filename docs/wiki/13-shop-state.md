# Read-only shop state

`core/shop_state.py` models individual shop-screen reads separately from
gameplay state. It records evidence provenance, verified shop values, station
capacities, speed deltas, timed buffs, and deterministic non-executable
recommendations. It has no purchasing or device-control path; guide-sourced
values are never runtime constraints, and prices are never inferred.

Nothing on this machine is verified yet: there are no local shop screenshots.
Consequently unknown values remain unknown, and recommendations that depend on
them are `evidence_blocked`.

`CookConstraints` is the scheduler-facing projection. Consume only its observed
verified limits; `None` and empty collections mean no constraint is known, while
`unlocked_foods=None` specifically means the menu must not be restricted on that
evidence. Do not convert recommendations into purchase actions.

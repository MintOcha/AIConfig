---
name: googlemaps
description: Keyless Google Maps places, reviews, and routing via stdlib only. Use for place search, Google ratings/reviews, walking/driving routes, nearby and along-route discovery, and hotel prices without API keys.
---

# Google Maps (keyless)

Stdlib-only Google Maps + OSRM routing. No API key, no browser.

Script: `scripts/gmaps_tools.py`

```bash
# Nearby: keyword around a place or lat,lng
python3 scripts/gmaps_tools.py near --near "1.28436,103.85137" --query "sky garden" --radius 1000 --limit 8
python3 scripts/gmaps_tools.py near --near "Marina Bay Sands, Singapore" --query "observation deck" --limit 8

# Route (walking/driving/cycling via OSRM)
python3 scripts/gmaps_tools.py route --origin "Raffles Place MRT" --destination "Marina Bay Sands" --mode walking

# Places along a corridor
python3 scripts/gmaps_tools.py along-route --origin "Kuala Lumpur" --destination "Melaka" --query "kopitiam" --samples 5 --limit 10

# Reviews for any Maps place (query, Maps URL, or data_id)
python3 scripts/gmaps_tools.py reviews --query "CapitaSpring Sky Garden Singapore" --maps
python3 scripts/gmaps_tools.py reviews --data-id "0x31da19853ef24d95:0xfa2838d074d04263" --limit 3

# Hotel reviews + live prices (Google Hotels entity URL)
python3 scripts/gmaps_tools.py reviews --url "<Google Hotels entity URL>"
python3 scripts/gmaps_tools.py prices --url "<Google Hotels entity URL>" --check-in YYYY-MM-DD --check-out YYYY-MM-DD --adults 2 --currency SGD
```

Notes:
- `near --near` accepts a place name or `lat,lng`.
- `reviews --query` with `--maps` skips the Hotels lookup; without it a hotel query resolves to Google Hotels first.
- `route --mode` is `walking`, `driving`, or `cycling`.

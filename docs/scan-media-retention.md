# Scan media retention

Persist a ticker chart only for a paper buy, partial or full exit, stop exit,
or a position already in the paper portfolio. WATCH_READY, capital-blocked
opportunities, and regular rejected candidates retain their decision evidence
but do not get a new stored chart.

Save a full-page screenshot only when the scanner encounters a non-auth scan
failure. A successful run, including one with partial coverage, has no new
screenshot or dangling screenshot link in the tracker. Existing media and
history are not removed by this policy.

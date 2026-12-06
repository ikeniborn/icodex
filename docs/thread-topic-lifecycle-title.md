# Thread title hook retirement

The launcher removes the former thread-title hook registration on startup. Sessions with a cached registration can still invoke its empty entry point. The task ledger continues to record lifecycle changes.

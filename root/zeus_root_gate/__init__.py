"""zeus-root-gate: passes messages between the key page and root's inbox (docs/design.md §16.4 step 5, contract §8c).

It runs as its own account without rights and is powerless by design: it never decides whether a signature is good,
never runs a script, and root trusts nothing it writes. Its rules keep the owner's normal path tidy and refuse
everything else early. It imports the standard library, `zeus_root` (its pure checks and readers, never the part that
loads `cryptography`) and itself, never `zeus`. On the server it runs as `/usr/bin/python3 -I` from root-owned files.
"""

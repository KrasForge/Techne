"""ADR-0023: a browser that can fill in a job application and cannot send it.

Chromium runs in Bubblewrap without a network; its one way out is the egress proxy, which knows the hosts of this one
application. What it must not have stays outside of it: the contact data, the keys and the submit lock.
"""

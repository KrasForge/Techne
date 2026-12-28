"""Chromium in Bubblewrap: no network, no home, no files but its own; one socket to the egress proxy.

Playwright starts a browser as a program and talks to it over the file descriptors 3 and 4. ``launcher`` writes a program
that is Chromium in a sandbox and hands both of them through.
"""

import os
import shlex
import shutil
import sys
from pathlib import Path

from praxis_harness.egress import MOUNT, RELAY

from techne.browser_cell.submit_lock import CellError

# On NixOS the files of /etc/fonts are links into /etc/static, which is a link into the store.
RUNTIME = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/nix/store", "/etc/static", "/etc/fonts", "/run/current-system/sw")
_CALL = "subprocess.call(sys.argv[1:])"


def launcher(directory: Path, chromium: Path, proxy: Path) -> Path:
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise CellError("sandbox_unavailable", "bwrap is not installed")
    assert _CALL in RELAY
    relay = RELAY.replace(_CALL, "subprocess.call(sys.argv[1:], pass_fds=(3, 4))")
    python = Path(sys.executable).resolve()
    roots = [r for r in (*RUNTIME, sys.base_prefix, str(chromium.resolve().parent)) if os.path.exists(r)]
    argv = [bwrap, "--unshare-all", "--die-with-parent", "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for root in dict.fromkeys(roots):
        argv += ["--symlink", os.readlink(root), root] if os.path.islink(root) else ["--ro-bind", root, root]
    argv += ["--ro-bind", str(proxy), MOUNT, "--setenv", "HOME", "/tmp", "--setenv", "PATH", "/usr/bin:/bin",
             "--setenv", "LANG", "C.UTF-8"]
    script = directory / "chromium"
    script.write_text(
        "#!/bin/sh\n# The profile that Playwright made is the only thing from outside that Chromium may write to.\n"
        'for a in "$@"; do case "$a" in --user-data-dir=*) profile=${a#--user-data-dir=};; esac; done\n'
        '[ -d "$profile" ] || exit 64\n'
        f'exec {shlex.join(argv)} --bind "$profile" "$profile" -- '
        f'{shlex.join([str(python), "-I", "-S", "-c", relay, str(chromium.resolve())])} "$@"\n')
    script.chmod(0o700)
    return script

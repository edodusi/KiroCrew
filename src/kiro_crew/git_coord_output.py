"""Read a git child's output until git exits, not until every holder of its pipes does.

A hook git runs (``post-commit``, ``post-checkout``) can start a background job
that inherits git's stdout and stderr, which are the task runner's pipes: ``nohup
job &`` is one, since ``nohup`` redirects stdout only when it is a terminal.
``Process.communicate()`` returns only at end of file on both pipes, so it waits
for that job, which for a watcher or a dev server is forever.

:func:`read_until_exit` reads both pipes while git runs, however long that is (a
``pre-commit`` hook that runs a test suite is not cut short). Once git has exited
the readers get ``EXIT_DRAIN_SECS`` for output still in flight; past that the
parent's end of the pipes is closed and what was read is returned. Git writes its
own output before it exits, so only what a leftover job writes later is dropped.
The job itself keeps running; a later write of its to the closed pipe fails with
``EPIPE`` (``SIGPIPE`` where it does not handle that signal).

The exit is read from ``Process.returncode``, which the child watcher sets when
git exits. ``Process.wait()`` cannot be used for it: it also waits for the pipes
to close unless the exit has already been seen.
"""

from __future__ import annotations

import asyncio

#: After git exits, how long output still in flight is read before the pipes are
#: closed. App Kit gives a sandboxed child the same allowance
#: (``apps/backend_sdk/children.py``).
EXIT_DRAIN_SECS = 5.0
#: How often the reader looks at whether git has exited while its pipes are open.
_EXIT_POLL_SECS = 0.25
_PIPE_CHUNK_BYTES = 64 * 1024


async def _read_to_end(stream: asyncio.StreamReader | None, buf: bytearray) -> None:
    if stream is None:
        return
    while chunk := await stream.read(_PIPE_CHUNK_BYTES):
        buf += chunk


async def read_until_exit(proc: asyncio.subprocess.Process) -> tuple[bytes, bytes, bool]:
    """``proc.communicate()`` for a child with no input, bounded after the child exits.

    Returns ``(stdout, stderr, stopped)``. ``stopped`` is True when something other
    than the child still held its output ``EXIT_DRAIN_SECS`` after it exited and the
    pipes were closed on it. ``proc.returncode`` is set on every return. A reader's
    own failure propagates, as it does from ``communicate``; a cancellation stops
    the readers and propagates, and leaves the child as ``communicate`` leaves it.
    """
    out, err = bytearray(), bytearray()
    readers = [
        asyncio.ensure_future(_read_to_end(proc.stdout, out)),
        asyncio.ensure_future(_read_to_end(proc.stderr, err)),
    ]
    both = asyncio.gather(*readers)
    loop = asyncio.get_running_loop()
    exited_at: float | None = None
    try:
        while not both.done():
            if proc.returncode is not None:
                now = loop.time()
                if exited_at is None:
                    exited_at = now
                elif now - exited_at >= EXIT_DRAIN_SECS:
                    break
            await asyncio.wait({both}, timeout=_EXIT_POLL_SECS)
        stopped = not both.done()
        if not stopped:
            both.result()
    finally:
        # No reader outlives the call, whether it returns, fails or is cancelled.
        left = [reader for reader in readers if not reader.done()]
        for reader in left:
            reader.cancel()
        if left:
            await asyncio.gather(*left, return_exceptions=True)
    if stopped:
        # The pipe transports stay open while another holder keeps the far end;
        # closing them releases this process's descriptors. The child has exited,
        # so the close sends it no signal.
        transport = getattr(proc, "_transport", None)
        if transport is not None:
            transport.close()
    await proc.wait()
    return bytes(out), bytes(err), stopped

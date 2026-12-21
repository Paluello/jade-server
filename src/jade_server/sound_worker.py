"""Analyses audio files in a process of its own: `python -m jade_server.sound_worker`.

Reads a JSON list of paths on standard input and prints one JSON line per file:
{"path": ..., "features": [23 numbers]} or {"path": ..., "error": "..."}. It runs apart from the server so
a broken file can take down only this process, and the memory it uses is given back when it ends.
"""

from __future__ import annotations

import json
import os
import sys


def main() -> None:
    try:
        os.nice(19)
    except OSError:
        pass
    from bliss_audio import Song

    for path in json.load(sys.stdin):
        try:
            features = [float(x) for x in Song(path).analysis]
            line = {"path": path, "features": features}
        except BaseException as error:  # noqa: BLE001 - the library panics on files it cannot decode
            if isinstance(error, KeyboardInterrupt | SystemExit):
                raise
            line = {"path": path, "error": str(error)[:300]}
        print(json.dumps(line), flush=True)


if __name__ == "__main__":
    main()

#!/usr/bin/env bash
# Run in a disposable, healthy production Compose stack.
set -euo pipefail

docker compose exec -T api python - <<'PY'
import json
import os
import shutil
import time
import uuid
import wave
from pathlib import Path

from specivo.core.media_tools import RESULT_KEY, get_media_tool_settings
from specivo.tasks.entity_links import queue_link_graph_backfill
from specivo.tasks.media import probe_media_file, valkey

assert shutil.which("uv") is None
assert shutil.which("ffprobe") is None
assert shutil.which("ffmpeg") is None
assert isinstance(queue_link_graph_backfill.delay().get(timeout=45), list)
print("Application worker completed the link backfill task.")

directory = Path(get_media_tool_settings().media_input_dir)
directory.mkdir(parents=True, exist_ok=True)
path = directory / f"{uuid.uuid4()}.wav"
try:
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(16000))
    os.chmod(path, 0o644)
    result = probe_media_file.apply_async(args=[path.name], queue="media")
    key = RESULT_KEY.format(task_id=result.id)
    with valkey() as cache:
        for _ in range(45):
            answer = cache.get(key)
            if answer is not None:
                break
            time.sleep(1)
        else:
            raise TimeoutError("The isolated media worker did not report a probe result")
        metadata = json.loads(answer)
        assert metadata["status"] == "ok", metadata
        assert metadata["duration_ms"] == 1000, metadata
        cache.delete(key)
    print("Isolated worker probed a WAV through its media queue.")
finally:
    path.unlink(missing_ok=True)
PY

docker compose exec -T celery-media sh -ec '
    test "$(id -u)" -ne 0
    test -z "$(command -v uv)"
    ffprobe -version | head -n 1
'

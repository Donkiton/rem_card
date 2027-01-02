"""Install local Graphify Git hooks and build the Remcard code map."""

import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
EVENTS = ("post-commit", "post-merge", "post-checkout", "post-rewrite")
MARKER = "# remcard: local Graphify refresh"


def main():
    os.chdir(ROOT)
    if not Path(".graphifyignore").is_file():
        sys.exit("Не найден .graphifyignore")
    exe = shutil.which("graphify")
    if not exe:
        sys.exit(
            "Не найден graphify в PATH. Установите graphifyy в отдельное окружение."
        )
    subprocess.run([exe, "--version"], check=True)
    if subprocess.run(["git", "config", "--get", "core.hooksPath"]).returncode != 1:
        sys.exit(
            "Задан свой core.hooksPath. Существующие хуки оставлены без изменений."
        )
    hooks = Path(
        subprocess.check_output(
            ["git", "rev-parse", "--git-path", "hooks"], text=True
        ).strip()
    )
    hooks.mkdir(parents=True, exist_ok=True)
    paths = [hooks / event for event in EVENTS]
    for path in paths:
        if path.is_symlink() or (
            path.exists()
            and not path.read_bytes().startswith(f"#!/bin/sh\n{MARKER}\n".encode())
        ):
            sys.exit(f"Сторонний хук {path} сохранён. Установка отменена.")

    # Git for Windows runs hooks via sh. Detach all streams, including post-rewrite stdin.
    script = f"""#!/bin/sh
{MARKER}
[ -f .graphifyignore ] || exit 0
event=${{0##*/}}
# An amend also triggers post-commit.
if [ "$event" = post-rewrite ] && [ "$1" = amend ]; then exit 0; fi
mkdir -p graphify-out || exit 0
(
    export PYTHONUTF8=1
    tool={shlex.quote(Path(exe).as_posix())}
    [ -x "$tool" ] || tool=graphify
    echo "Graphify $(git rev-parse --short HEAD) $event"
    "$tool" update . || echo "Graphify update failed"
) </dev/null >"graphify-out/$event.log" 2>&1 &
exit 0
"""
    for path in paths:
        path.write_bytes(script.encode())
        path.chmod(0o755)
    print(f"Хуки Graphify установлены в {hooks}", flush=True)
    subprocess.run(
        [exe, "update", "."], env={**os.environ, "PYTHONUTF8": "1"}, check=True
    )


if __name__ == "__main__":
    main()

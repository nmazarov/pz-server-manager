"""Package a checkout as a single transferable Bash installer (no Git on VPS)."""
import base64
import io
from pathlib import Path
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]
HEADER = """#!/usr/bin/env bash
set -euo pipefail
umask 077
dest="$HOME/pz-manager-2.0.1"
if [[ -d "$dest" ]]; then
    if [[ ! -f "$dest/.pz-bundle-2" ]]; then
        echo "Папка $dest уже существует. Данные не изменены."
        exit 1
    fi
    exec bash "$dest/setup_vps.sh" "$@"
fi
mkdir "$dest"
base64 -d <<'PZ_BUNDLE_END' | tar -xzf - -C "$dest"
"""
FOOTER = """PZ_BUNDLE_END
touch "$dest/.pz-bundle-2"
echo "PZ Manager 2.0.1 · $dest"
exec bash "$dest/setup_vps.sh" "$@"
"""


def build():
    files = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode().split('\0')
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode='w:gz') as archive:
        for name in files:
            if not name or name.startswith(('tests/', 'assets/screenshots/', '.')):
                continue
            archive.add(ROOT/name, arcname=name, recursive=False)
    output = ROOT/'dist'/'PZ-Manager-2.0.1-VPS.sh'
    output.parent.mkdir(exist_ok=True)
    output.write_bytes(HEADER.encode() + base64.encodebytes(data.getvalue()) + FOOTER.encode())
    output.chmod(0o755)
    print(output)


if __name__ == '__main__':
    build()

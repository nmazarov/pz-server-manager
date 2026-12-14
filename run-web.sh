#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
if [[ $# == 0 && -t 0 && $(uname) == Linux ]]; then
    exec bash scripts/setup_vps.sh
fi
[[ ${1:-} != --foreground ]] || shift
python=python3
[[ ! -x venv/bin/python3 ]] || python=venv/bin/python3
exec "$python" web_main.py "$@"

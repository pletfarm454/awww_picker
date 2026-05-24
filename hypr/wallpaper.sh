#!/bin/bash
# start CSS server for Stylus auto-update (idempotent)
python3 "$HOME/.config/hypr/awww-picker.py" --start-css-server 2>/dev/null &
# open/toggle picker
exec python3 "$HOME/.config/hypr/awww-picker.py" "$@"

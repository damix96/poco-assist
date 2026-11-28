#!/bin/bash
# Toggle graphical lockscreen / Phrog / Phoc (greetd) on POCO F1 to save battery/CPU when headless.
# Usage: poco-gui [on|off|status]

set -euo pipefail

cmd="${1:-status}"

case "$cmd" in
    on|enable|start)
        sudo systemctl enable --now greetd.service
        echo "GUI (greetd / Phrog / Phoc): ON"
        ;;
    off|disable|stop)
        sudo systemctl disable --now greetd.service
        echo "GUI (greetd / Phrog / Phoc): OFF (headless server mode)"
        ;;
    status)
        active=$(systemctl is-active greetd.service 2>/dev/null || true)
        enabled=$(systemctl is-enabled greetd.service 2>/dev/null || true)
        echo "GUI (greetd): active=$active enabled=$enabled"
        ;;
    *)
        echo "Usage: poco-gui [on|off|status]" >&2
        exit 2
        ;;
esac

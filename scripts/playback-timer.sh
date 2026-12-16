#!/usr/bin/env bash
set -Eeuo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
unit="cinema-playback-scan@$(systemd-escape --path "$root")"
install_units() {
    install -m 0644 "$root/scripts/cinema-playback-scan@.service" "$root/scripts/cinema-playback-scan@.timer" /etc/systemd/system/
    systemctl daemon-reload
}
case "${1:-}" in
    enable)
        install_units
        systemctl enable --now "$unit.timer"
        systemctl start --no-block "$unit.service"
        ;;
    refresh) install_units ;;
    disable)
        if [[ -f /etc/systemd/system/cinema-playback-scan@.timer ]]; then
            systemctl disable --now "$unit.timer"
        fi
        ;;
    verify) systemctl is-active --quiet "$unit.timer" && ! systemctl is-failed --quiet "$unit.service" ;;
    *) exit 2 ;;
esac

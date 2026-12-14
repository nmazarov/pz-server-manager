#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
root=$PWD
unit=pz-web-manager.service
file=/etc/systemd/system/$unit
admin() {
    if (( EUID )); then sudo "$@"; else "$@"; fi
}
service_action() {
    admin systemctl "$1" "$unit"
}
check_linux() {
    [[ $(uname) == Linux && -d /run/systemd/system ]] || {
        echo "Нужен Linux с systemd. Для обычного запуска используйте ./run-web.sh --foreground"
        return 1
    }
}
panel_user() {
    local owner
    owner=$(systemctl show -p User --value "$unit")
    [[ -n $owner && $owner != root ]] || { echo 'Не найдена служба с отдельным пользователем.'; return 1; }
    admin runuser -u "$owner" -- "$@"
}
install_panel() {
    check_linux
    [[ $(uname -m) == x86_64 ]] || { echo 'SteamCMD требует VPS x86_64.'; return 1; }
    local owner=${SUDO_USER:-$(id -un)} host=127.0.0.1 port remote
    if [[ -e $file ]]; then
        echo "Служба уже установлена. Для запуска используйте пункт 2. Настройки сохранены."
        return 0
    fi
    if [[ $owner == root ]]; then
        if [[ -f web_auth.json || -d PZServer || -d /root/Zomboid ]]; then
            echo 'Обнаружены данные root. Сначала перенесите проект и мир в домашнюю папку обычного пользователя.'
            return 1
        fi
        owner=pzmanager
        if ! id "$owner" >/dev/null 2>&1; then useradd -m -s /bin/bash "$owner"; fi
        root=$(getent passwd "$owner" | cut -d: -f6)/pz-server-manager
        if [[ $root != "$PWD" ]]; then
            runuser -u "$owner" -- mkdir -p "$root"
            tar -cf - core web ui assets data scripts *.py *.sh requirements*.txt | runuser -u "$owner" -- tar -xf - -C "$root"
            cd "$root"
        fi
    fi
    [[ $root =~ ^/[a-zA-Z0-9_./-]+$ && $owner =~ ^[a-zA-Z0-9_.-]+$ ]] || { echo 'Используйте путь без пробелов и спецсимволов.'; return 1; }
    read -rp 'Порт панели [8080]: ' port
    port=${port:-8080}
    [[ $port =~ ^[1-9][0-9]{3,4}$ ]] && ((port >= 1024 && port <= 65535)) || { echo 'Введите порт от 1024 до 65535.'; return 1; }
    read -rp 'Открыть HTTP на всех интерфейсах? Без TLS пароль передаётся открыто. [y/N] ' remote
    if [[ $remote == y || $remote == Y ]]; then host=0.0.0.0; fi
    echo '[1/4] Системные зависимости'
    if command -v apt-get >/dev/null; then
        admin apt-get update
        admin apt-get install -y python3 python3-venv python3-pip curl tar gzip lib32gcc-s1 lib32stdc++6 default-jre-headless libgl1 libegl1 libglib2.0-0
    elif command -v dnf >/dev/null; then
        admin dnf install -y python3 python3-pip curl tar gzip java-17-openjdk-headless glibc.i686 libstdc++.i686 libglvnd-glx libglvnd-egl
    elif command -v pacman >/dev/null; then
        admin pacman -S --needed --noconfirm python python-pip curl tar gzip jre17-openjdk-headless mesa lib32-gcc-libs
    else
        echo 'Нужен apt-get, dnf или pacman.'; return 1
    fi
    echo '[2/4] Окружение Python'
    as_owner() { admin runuser -u "$owner" -- "$@"; }
    as_owner python3 -m venv venv
    as_owner venv/bin/python -m pip install --upgrade pip
    as_owner venv/bin/python -m pip install PyQt5 -r requirements-web.txt
    as_owner venv/bin/python web_main.py --help >/dev/null
    as_owner venv/bin/python -c 'import socket,sys; s=socket.socket(); s.bind((sys.argv[1],int(sys.argv[2])))' "$host" "$port"
    echo '[3/4] Учётная запись'
    if [[ ! -s web_auth.json ]]; then as_owner venv/bin/python scripts/panel_password.py; fi
    echo '[4/4] Автозапуск'
    admin tee "$file" >/dev/null <<UNIT
[Unit]
Description=PZ Manager 2.0
After=network.target

[Service]
User=$owner
WorkingDirectory=$root
ExecStart=$root/venv/bin/python $root/web_main.py --host $host --port $port
Restart=on-failure
RestartSec=5
UMask=0077
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
UNIT
    admin systemctl daemon-reload
    admin systemctl enable --now "$unit"
    for attempt in {1..25}; do
        if curl -fsS --max-time 2 "http://127.0.0.1:$port/" >/dev/null 2>&1 && systemctl is-active --quiet "$unit"; then
            echo "Панель готова · $root · http://127.0.0.1:$port"
            if [[ $host == 127.0.0.1 ]]; then
                echo "На своём компьютере: ssh -N -L $port:127.0.0.1:$port ${SUDO_USER:-$(id -un)}@IP_VPS"
            else
                echo "Внешний адрес http://IP_VPS:$port · проверьте правила сети VPS."
            fi
            echo 'Для установки игры откройте раздел «Установка».'
            return 0
        fi
        sleep 1
    done
    echo 'Панель не ответила. Проверьте журнал через пункт 6.'; return 1
}
game() {
    check_linux
    local port
    port=$(systemctl show -p ExecStart --value "$unit" | sed -nE 's/.*--port ([0-9]+).*/\1/p' | head -1)
    [[ -n $port ]] && systemctl is-active --quiet "$unit" || { echo "Запустите панель через пункт 2."; return 1; }
    python3 scripts/game_menu.py "$port" "$1"
}
action() {
    case "$1" in
        1|install) install_panel ;;
        2|start) service_action start ;;
        3|stop) service_action stop ;;
        4|restart) service_action restart ;;
        5|status) systemctl status --no-pager "$unit" ;;
        6|logs) admin journalctl -u "$unit" -n 80 --no-pager ;;
        7|password)
            local dir
            dir=$(systemctl show -p WorkingDirectory --value "$unit")
            [[ -f $dir/scripts/panel_password.py ]] || { echo 'Установите панель 2.0.'; return 1; }
            panel_user "$dir/venv/bin/python" "$dir/scripts/panel_password.py"
            service_action try-restart ;;
        8|foreground) exec bash ./run-web.sh --foreground --host 127.0.0.1 ;;
        9|ports)
            check_linux
            read -rp 'Открыть игровые порты 16261/tcp, 16261:16262/udp и 8766/udp в UFW? [y/N] ' reply
            if [[ $reply == y ]]; then
                admin ufw allow 16261/tcp
                admin ufw allow 16261:16262/udp
                admin ufw allow 8766/udp
            fi ;;
        10|game-install) game install ;;
        11|game-start) game start ;;
        12|game-stop) game stop ;;
        13|game-restart) game restart ;;
        *) echo 'Неизвестный пункт'; return 2 ;;
    esac
}
if (( $# )); then action "$1"; exit; fi
while true; do
    printf '\n  PZ MANAGER  2.0    /    VPS\n'
    systemctl is-active "$unit" 2>/dev/null || true
    cat <<'MENU'
  1  Установить панель и включить автозапуск
  2  Запустить панель       5  Состояние
  3  Остановить панель      6  Журнал
  4  Перезапустить панель   7  Сменить пароль (перезапуск)
  8  Запуск в терминале     9  Игровые порты UFW

  ИГРОВОЙ СЕРВЕР
  10 Установить / обновить   11 Запустить игру
  12 Остановить игру         13 Перезапустить игру

  0  Выход
MENU
    read -rp 'Выберите пункт: ' choice || break
    [[ $choice != 0 ]] || break
    if [[ $choice =~ ^(3|4|7|stop|restart|password)$ ]]; then
        read -rp 'Остановка панели прервёт и игру. Сначала остановите игру через 12. Продолжить? [y/N] ' answer || break
        [[ $answer == y ]] || continue
    fi
    # A separate shell keeps errexit active for every installation step.
    if ! bash "$root/scripts/setup_vps.sh" "$choice"; then echo 'Команда завершилась с ошибкой.'; fi
done

"""Local client for the same authenticated operations as the Web UI."""
import getpass
import json
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def main(port, action):
    headers = {"Content-Type": "application/json"}

    def api(route, data=None):
        body = json.dumps(data).encode() if data is not None else None
        req = Request(f"http://127.0.0.1:{port}/api/{route}", data=body, headers=headers)
        with urlopen(req, timeout=180) as response:
            result = json.load(response)
        if result.get("success") is False:
            raise ValueError(result.get("message", "Операция не выполнена"))
        return result

    session = api("login", {"password": getpass.getpass("Пароль панели: ")})
    headers["Authorization"] = "Bearer " + session["token"]
    try:
        state = api("status")
        name, ram = state["server_name"], state["ram_gb"]
        print(f"Мир {name} · {ram} GB ·", "запущен" if state["running"] else "остановлен")
        if action == "install":
            if state["running"]:
                raise ValueError("Сначала остановите игру.")
            branch = input("Ветка Steam [public]: ").strip() or "public"
            if input(f"Установить или обновить сервер ({branch})? [y/N] ").lower() != "y":
                return
            api("install/start", {"branch": branch})
            while True:
                status = api("install/status")
                print(f"{status['progress']}%  {status['message']}", flush=True)
                if not status["running"]:
                    if status["progress"] != 100 or status["message"].startswith("Failed"):
                        raise ValueError("Проверьте журнал установки в веб-панели.")
                    break
                time.sleep(3)
        elif action == "start":
            if not state["installed"]:
                raise ValueError("Сначала установите игровой сервер через пункт 10.")
            if state["running"]:
                return
            name = input(f"Имя мира [{name}]: ").strip() or name
            ram = int(input(f"ОЗУ в ГБ [{ram}]: ") or ram)
            if ram < 1:
                raise ValueError("Укажите положительное число ГБ.")
            api("server/start", {"server_name": name, "ram_gb": ram})
            print("Запуск начат. Следите за консолью в веб-панели.")
        elif action in ("stop", "restart") and state["running"]:
            if input("Игроки будут отключены. Продолжить? [y/N] ").lower() == "y":
                api("server/" + action, {})
                print("Команда выполнена.")
    finally:
        api("logout", {})


if __name__ == "__main__":
    try:
        main(int(sys.argv[1]), sys.argv[2])
    except HTTPError as e:
        raise SystemExit(f"HTTP {e.code} · Проверьте пароль и состояние панели.")
    except (URLError, TimeoutError, ValueError, EOFError) as e:
        raise SystemExit(str(e))

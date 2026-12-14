"""Set panel credentials without starting the panel or passing a secret in argv."""
import getpass
import json
import os
from pathlib import Path
import secrets
import tempfile

import bcrypt


def main():
    path = Path(__file__).resolve().parents[1] / "web_auth.json"
    password = getpass.getpass("Новый пароль (Enter — создать автоматически): ")
    generated = not password
    if generated:
        password = secrets.token_urlsafe(18)
    elif password != getpass.getpass("Повторите пароль: "):
        raise SystemExit("Пароли не совпадают.")
    if not 12 <= len(password.encode()) <= 72:
        raise SystemExit("Введите от 12 до 72 байт.")
    digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump({"hashed_pw": digest, "sessions": []}, f)
    os.replace(f.name, path)
    if generated:
        print("Сохраните пароль:", password)


if __name__ == "__main__":
    main()

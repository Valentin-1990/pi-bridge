"""Задати пароль адміністратора з консолі: python -m app.setpass"""
import getpass
import sys

from . import auth, config

pw = sys.argv[1] if len(sys.argv) > 1 else getpass.getpass("Новий пароль: ")
if len(pw) < 8:
    sys.exit("Пароль має бути не коротший за 8 символів")
s = config.load(); s.password_hash = auth.hash_password(pw); config.save(s)
print("Пароль збережено")

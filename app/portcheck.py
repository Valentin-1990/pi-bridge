"""Перевірка портів відеосервера з консолі (для install.sh / update.sh): python -m app.portcheck"""
import sys

from . import config, video

c = video.port_conflicts(config.load().cameras.ports)
for line in c:
    print("УВАГА: " + line)
if c:
    print("Змініть порти у веб-інтерфейсі: Камери → Порти відеосервера.")
sys.exit(1 if c else 0)

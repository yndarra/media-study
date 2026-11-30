# -*- coding: utf-8 -*-
"""
Карточки удалённых фрагментов не показываются в Anki, пока их не удалит очередь.

Карточку фрагмента, который пометили на удаление (или слили с соседним,
разделили), очередь этапа 3 (worker._drop_orphans) удаляет только при
следующем запуске – по кнопке «Anki», и только если Anki открыт. До этого
старая карточка продолжала попадаться в повторениях. Поэтому сразу после
правки в редакторе такие карточки ПРИОСТАНАВЛИВАЮТСЯ (suspend): из
повторений пропадают, а история повторений цела – если удаление отменят
(«Вернуть», Ctrl+Z), карточка просто возвращается (unsuspend).

Какие карточки приостановило приложение – в export/suspended.json (id
карточек): снимается приостановка только с них. Карточки, которые
пользователь приостановил сам, приложение не трогает (если карточка уже
была приостановлена – её в список не записываем).

Карточка «нужна», когда её фрагмент живой, или когда фрагмент удалён, но его
запись в index.json – наследник (worker.heir_entry) ещё не забрал её себе:
такие (удалённые) – приостановлены. Забрал наследник – фрагмент записи живой,
приостановка снимается.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

from media_study.core.manifest import Manifest, STATUS_ACTIVE

from . import anki

SUSPENDED_FILE = "suspended.json"


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def wanted_notes(project_dir: Path) -> set[int]:
    """Заметки (прямые и обратные), которые сейчас должны быть приостановлены: их фрагмент не живой."""
    project_dir = Path(project_dir)
    index = _read(project_dir / "export" / "index.json", [])
    if not index:
        return set()
    manifest = Manifest.load(project_dir / "manifest.json")
    status = {f.id: f.status for f in manifest.fragments}
    return {n for e in index if status.get(e["fragment_id"]) != STATUS_ACTIVE
            for n in (e.get("anki_note_id"), e.get("anki_rev_note_id")) if n}


def sync(project_dir: Path, log=print) -> int:
    """
    Приостановить карточки удалённых фрагментов, снять приостановку с вернувшихся.
    Anki закрыт – AnkiUnavailable (ничего не меняется, повторится в следующий раз).
    Возвращает, сколько карточек изменено.
    """
    project_dir = Path(project_dir)
    path = project_dir / "export" / SUSPENDED_FILE
    state = _read(path, {"notes": {}})
    ours: dict[str, list[int]] = state.get("notes", {})  # заметка -> приостановленные нами карточки
    wanted = wanted_notes(project_dir)
    to_suspend = [n for n in wanted if str(n) not in ours]
    to_release = [int(n) for n in ours if int(n) not in wanted]
    if not to_suspend and not to_release:
        return 0
    changed = 0
    if to_suspend:
        cards = anki.invoke("cardsInfo", cards=anki.invoke(
            "findCards", query="nid:" + ",".join(str(n) for n in to_suspend)))
        # Уже приостановленные (queue -1) – чужое решение пользователя, не наше.
        mine = [c for c in cards if c.get("queue") != -1]
        if mine:
            anki.invoke("suspend", cards=[c["cardId"] for c in mine])
            changed += len(mine)
        for n in to_suspend:
            ours[str(n)] = [c["cardId"] for c in mine if c["note"] == n]
    if to_release:
        cards = [c for n in to_release for c in ours.pop(str(n), [])]
        if cards:
            # Заметку могли уже удалить (очередь) – unsuspend несуществующих безвреден.
            anki.invoke("unsuspend", cards=cards)
            changed += len(cards)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"notes": ours}, indent=1), encoding="utf-8")
    from media_study.core.manifest import replace_file

    replace_file(tmp, path)
    if changed and log:
        log(f"{project_dir.name}: карточки удалённых фрагментов – приостановлено {len(to_suspend)}, "
            f"возвращено {len(to_release)} (заметок)")
    return changed


# -- из редактора: после каждой правки, в фоне -----------------------------------------
#
# AnkiConnect отвечает ~секунду, правка в редакторе ждать этого не должна.
# Сначала дешёвая проверка без Anki (index.json + манифест): меняется ли
# набор; только тогда – поток с вызовами Anki. Подряд идущие правки
# сливаются: пока поток работает, повторный запрос только ставит отметку.

_lock = threading.Lock()
_busy: set[str] = set()
_again: set[str] = set()


def _differs(project_dir: Path) -> bool:
    if not (project_dir / "export" / "index.json").exists():
        return False
    ours = set(_read(project_dir / "export" / SUSPENDED_FILE, {"notes": {}}).get("notes", {}))
    return {str(n) for n in wanted_notes(project_dir)} != ours


def schedule(project_dir: Path) -> None:
    project_dir = Path(project_dir)
    try:
        if not _differs(project_dir):
            return
    except Exception:  # битый файл и т.п. – не мешать правке
        return
    key = str(project_dir)
    with _lock:
        if key in _busy:
            _again.add(key)
            return
        _busy.add(key)

    def run():
        try:
            while True:
                try:
                    sync(project_dir)
                except Exception as error:  # Anki закрыт – удалит очередь при следующем запуске
                    print(f"{project_dir.name}: приостановка карточек не удалась ({error})", flush=True)
                with _lock:
                    if key not in _again:
                        _busy.discard(key)
                        return
                    _again.discard(key)
        except BaseException:
            with _lock:
                _busy.discard(key)
            raise

    threading.Thread(target=run, daemon=True).start()

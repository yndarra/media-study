# -*- coding: utf-8 -*-
"""
Фоновая очередь этапа 3: переданные фрагменты -> клипы -> карточки Anki.

Кнопка "добавить в Anki" в редакторе только помечает фрагменты exported
(мгновенно) и запускает этот процесс. Он живёт отдельно от редактора: его
не останавливает ни перезапуск редактора, ни переключение на другое видео,
а повторное нажатие кнопки просто добавляет фрагменты в хвост очереди —
процесс перечитывает манифесты по кругу, пока есть работа. Одновременно
работает только один такой процесс (блокировка файла data/.stage3_worker.lock).

Для каждого проекта в data/ (папка с manifest.json):
  1. каждый переданный живой фрагмент (и с текстом, и без — у пустых
     карточка с меткой без_текста), которого ещё нет в export/index.json,
     превращается в клип (media_study.export.clips.render_clip) и запись
     в index.json;
  2. для каждой записи без карточки создаётся карточка в Anki. Правка
     вернувшегося фрагмента (границы, текст, говорящие) обновляет ЕГО ЖЕ
     карточку (поля заметки, история повторений сохраняется, флаг
     снимается). Если же вернувшийся фрагмент объединили или разделили,
     карточку наследует первый преемник (heir_entry) – тоже с историей,
     остальные части получают новые карточки по порядку фрагментов
     (resequence, п. 3). Карточки фрагментов, которые удалили, удаляются из
     Anki (а до этого – приостановлены, см. export/suspend.py);
  3. после изменений новые карточки всех видео выстраиваются по порядку
     фрагментов (anki.resequence): вставка в середину сдвигает последующие.
  Если Anki закрыт, клипы продолжают резаться, а карточки создаются, как
  только он откроется (повтор раз в ANKI_RETRY_SECONDS).
Манифест процесс только читает; пишет он index.json и файл состояния
export/stage3_status.json (редактор берёт из него скорость кодирования,
чтобы показать оставшееся время).

Запуск вручную: py -3.12 -m media_study.export.worker --data-dir data
"""
import argparse
import json
import msvcrt
import sys
import time
from datetime import datetime
from pathlib import Path

from media_study.core.manifest import Manifest, STATUS_ACTIVE, replace_file, retry_windows_lock

from . import anki
from .clips import render_clip

DEFAULT_SECONDS_PER_FRAME = 0.16  # ~13 с на 3-секундный клип 4K (замер на RTX 5070 + CPU libx265)
ANKI_RETRY_SECONDS = 30
STATUS_FILE = "stage3_status.json"


def default_deck(project_dir: Path) -> str:
    """
    Claude::2. VIDEOS::<автор>::<видео>; автор — заданный в приложении или канал.
    Аудио – в свою корневую колоду (настройка anki_deck_root_audio).
    """
    from media_study.web.library import app_settings, group_of, title_of, video_info

    def clean(name: str) -> str:
        return " ".join(name.replace("::", " ").replace('"', "").split()) or Path(project_dir).name

    group = clean(group_of(project_dir))
    title = clean(title_of(project_dir))
    settings = app_settings(Path(project_dir).parent)
    if video_info(project_dir).get("audio_only"):
        deck_root = (settings.get("anki_deck_root_audio") or "").strip(":") or "Claude::1. SONGS"
    else:
        deck_root = settings["anki_deck_root"].strip(":") or "Claude::2. VIDEOS"
    return f"{deck_root}::{group}::{title}"


def read_json(path: Path, default):
    try:
        return json.loads(retry_windows_lock(lambda: path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    # Windows: файл могут в этот момент читать (сервер редактора) — с повторами.
    replace_file(tmp_path, path)


def known_speakers(project: Path, manifest: Manifest) -> set[str]:
    """
    Говорящие этого видео: из источника текста (transcript.txt, строки
    "Имя: реплика") и из начал строк фрагментов — чтобы при записи в Anki
    отличать имя персонажа от обычного текста с двоеточием.
    """
    from media_study.ingest.sources.notion import dialogue_line

    names = set()
    transcript = project / "transcript.txt"
    if transcript.exists():
        for line in transcript.read_text(encoding="utf-8").splitlines():
            parsed = dialogue_line(line)
            if parsed:
                names.add(parsed[0])
    return names


def active_successors(manifest: Manifest, fragment_id: str) -> list:
    """
    Живые фрагменты, в которые превратился удалённый фрагмент (объединение —
    absorbed_into, разделение — split_into, по цепочке). Пусто — его просто удалили.
    """
    by_id = {f.id: f for f in manifest.fragments}
    result, queue, seen = [], [fragment_id], set()
    while queue:
        fid = queue.pop(0)
        if fid in seen or fid not in by_id:
            continue
        seen.add(fid)
        f = by_id[fid]
        if f.status == STATUS_ACTIVE:
            result.append(f)
        else:
            queue += [f.absorbed_into] if f.absorbed_into else []
            queue += list(f.split_into or [])
    order = {f.id: k for k, f in enumerate(manifest.fragments)}
    return sorted(result, key=lambda f: order[f.id])


def heir_entry(manifest: Manifest, index: list[dict], fragment) -> dict | None:
    """
    Запись index.json, карточку которой забирает себе фрагмент fragment.

    Вернувшиеся из Anki фрагменты объединили или разделили: раньше у
    результата появлялась НОВАЯ карточка, а старая удалялась – вместе с
    историей повторений (пройденный этап терялся). Теперь карточка
    наследуется и обновляется на месте, как у простой правки:
      - объединение A+B -> F: F забирает карточку первого из них (A),
        карточка B удаляется (_drop_orphans), когда F передан;
      - разделение A -> A1, A2: карточку A забирает первая часть A1,
        у A2 – новая карточка (встанет за A1 по порядку фрагментов).
    Наследник – первый по порядку живой преемник удалённого фрагмента.
    """
    by_id = {f.id: f for f in manifest.fragments}
    order = {f.id: k for k, f in enumerate(manifest.fragments)}
    candidates = []
    for entry in index:
        gone = by_id.get(entry["fragment_id"])
        if gone is None or gone.status == STATUS_ACTIVE or not entry.get("anki_note_id"):
            continue
        successors = active_successors(manifest, entry["fragment_id"])
        if successors and successors[0].id == fragment.id:
            candidates.append(entry)
    candidates.sort(key=lambda e: order.get(e["fragment_id"], 0))
    return candidates[0] if candidates else None


def orphan_entries(manifest: Manifest, index: list[dict]) -> list[dict]:
    """
    Записи, карточки которых пора удалить: фрагмент удалён, и все его живые
    преемники (если есть) уже переданы в Anki. Пока преемник ещё правится –
    ждём: он может забрать карточку себе (heir_entry).
    """
    by_id = {f.id: f for f in manifest.fragments}
    drop = []
    for entry in index:
        fragment = by_id.get(entry["fragment_id"])
        if fragment is not None and fragment.status == STATUS_ACTIVE:
            continue
        if any(not s.exported for s in active_successors(manifest, entry["fragment_id"])):
            continue
        drop.append(entry)
    return drop


def pending_fragments(manifest: Manifest, index: list[dict]) -> list:
    """
    Переданные фрагменты, по которым клипа ещё нет или его надо переделать
    (вернулся из Anki). Пустые (без текста) — тоже: у них карточка без_текста.
    """
    done = {entry["fragment_id"] for entry in index if not entry.get("redo")}
    return [
        f for f in manifest.fragments
        if f.exported and f.status == STATUS_ACTIVE and f.id not in done
    ]


class Worker:
    def __init__(self, data_dir: Path, only_project: Path | None = None):
        self.data_dir = Path(data_dir)
        self.only_project = Path(only_project) if only_project else None
        self.anki_ready = False
        self.speakers: dict[str, set[str]] = {}  # говорящие по видео (для меток Anki)
        self.anki_down_until = 0.0
        self.reorder_needed = False  # создавались/удалялись карточки — выровнять порядок
        self._media_dir: Path | None = None  # папка медиа Anki (collection.media)

    # -- промежуточные клипы ---------------------------------------------------------
    #
    # Клип нарезается в export/ проекта, а при создании карточки Anki копирует
    # его к себе (collection.media) – дальше копия в export/ только занимает
    # место (столько же, сколько клипы в Anki). Удаляется, когда тот же файл
    # (того же размера) уже лежит в медиа Anki и карточка не ждёт обновления.
    # Понадобится снова (вернули фрагмент, правка только текста) – клип просто
    # нарежется из оригинала заново.
    def media_dir(self) -> Path | None:
        if self._media_dir is None and self._anki_available():
            try:
                self._media_dir = Path(anki.invoke("getMediaDirPath"))
            except (anki.AnkiUnavailable, RuntimeError):
                return None
        return self._media_dir

    def drop_local_clips(self, project: Path, index: list[dict]) -> int:
        """Удалить клипы export/, которые уже есть в медиа Anki. Возвращает, сколько удалено."""
        media = self.media_dir()
        if media is None or not media.is_dir():
            return 0
        dropped = 0
        for entry in index:
            if not entry.get("anki_note_id") or entry.get("redo") or entry.get("anki_update_pending") or entry.get("unvoiced"):
                continue
            local = project / "export" / entry["clip"]
            if not local.is_file():
                continue
            # Имя в медиа Anki – как при передаче (регистр Windows не различает).
            in_anki = media / f"{project.name}_{entry['clip']}"
            try:
                if in_anki.is_file() and in_anki.stat().st_size == local.stat().st_size:
                    local.unlink()
                    dropped += 1
            except OSError:
                pass  # занят и т.п. – удалится в следующий раз
        if dropped:
            print(f"{project.name}: промежуточные клипы, уже лежащие в Anki, удалены: {dropped}", flush=True)
        return dropped

    def projects(self) -> list[Path]:
        if self.only_project:
            return [self.only_project]
        return sorted(d for d in self.data_dir.iterdir() if (d / "manifest.json").exists())

    def status(self, project: Path, state: str, message: str = "", **extra) -> None:
        out_dir = project / "export"
        out_dir.mkdir(exist_ok=True)
        previous = read_json(out_dir / STATUS_FILE, {})
        write_json(out_dir / STATUS_FILE, {
            "state": state,
            "message": message,
            "seconds_per_frame": extra.get("seconds_per_frame", previous.get("seconds_per_frame", DEFAULT_SECONDS_PER_FRAME)),
            "updated": time.time(),
        })

    def _still_queued(self, project: Path, fragment_id: str) -> bool:
        """Фрагмент всё ещё передан в Anki (манифест перечитывается — его меняет редактор)."""
        try:
            current = Manifest.load(project / "manifest.json")
            return bool(current.by_id(fragment_id).exported)
        except (KeyError, OSError, ValueError):
            return False

    def _anki_available(self) -> bool:
        return time.time() >= self.anki_down_until

    def _make_note(self, project: Path, deck: str, entry: dict) -> bool:
        """Создаёт карточку для записи index.json. False — Anki сейчас недоступен."""
        if not self._anki_available():
            return False
        try:
            if not self.anki_ready:
                anki.ensure_model()
                self.anki_ready = True
            anki.ensure_deck(deck)
            # Перевод, сделанный заранее (фрагмент перевели до передачи в Anki), —
            # сразу на оборот, если текст фрагмента с тех пор не менялся.
            from .translator import stored_translation

            back = stored_translation(project, entry["fragment_id"], entry["text"])
            try:
                entry["anki_note_id"] = anki.add_clip_note(
                    deck,
                    project / "export" / entry["clip"],
                    f"{project.name}_{entry['clip']}",
                    entry["text"],
                    project.name,
                    entry["fragment_id"],
                    entry["clip"],
                    self.speakers.get(project.name, set()),
                    back=back,
                    extra_tags=["агент_перевод"] if back else None,
                    unvoiced=bool(entry.get("unvoiced")),
                )
            except RuntimeError as error:
                # Карточка уже создана прошлым запуском, который упал, не успев
                # записать её номер в index.json, — находим её по тегу фрагмента.
                if "duplicate" not in str(error):
                    raise
                found = anki.invoke("findNotes", query=f'"tag:media-study::{project.name}::{entry["fragment_id"]}"')
                if not found:
                    raise
                entry["anki_note_id"] = found[0]
                print(f"{project.name}: {entry['clip']} — карточка уже была в Anki, привязал её", flush=True)
            entry["anki_deck"] = deck
            return True
        except anki.AnkiUnavailable as error:
            print(f"Anki недоступен: {error} — карточки создадутся позже", flush=True)
            self.anki_down_until = time.time() + ANKI_RETRY_SECONDS
            return False

    def _drop_orphans(self, project: Path, manifest: Manifest, index: list[dict], index_path: Path) -> bool:
        """Записи удалённых фрагментов: карточку (если осталась) — из Anki, запись и клип — прочь."""
        drop = orphan_entries(manifest, index)
        dropped = {id(e) for e in drop}
        keep = [e for e in index if id(e) not in dropped]
        if not drop:
            return False
        try:
            anki.delete_notes([n for e in drop for n in (e.get("anki_note_id"), e.get("anki_rev_note_id")) if n])
        except anki.AnkiUnavailable:
            return False
        for entry in drop:
            for name in (entry.get("clip"), entry.get("text_file")):
                if name and not any(k.get("clip") == name or k.get("text_file") == name for k in keep):
                    (project / "export" / name).unlink(missing_ok=True)
            print(f"{project.name}: {entry['fragment_id']} удалён — его карточка убрана из Anki", flush=True)
        index[:] = keep
        write_json(index_path, index)
        self.reorder_needed = True
        return True

    def reorder(self) -> None:
        """
        Новые карточки всех видео — по порядку: видео в порядке их первых
        карточек в Anki, внутри видео — по порядку фрагментов на шкале времени.
        """
        projects = []
        for project in self.projects():
            manifest = Manifest.load(project / "manifest.json")
            index = read_json(project / "export" / "index.json", [])
            start = {f.id: f.algo_start_frame for f in manifest.fragments}
            notes = sorted(
                (e for e in index if e.get("anki_note_id")),
                key=lambda e: (start.get(e["fragment_id"], e.get("start_frame", 0)), e["clip"]),
            )
            if notes:
                # Прямая карточка, за ней её обратная (export/reverse.py).
                projects.append([n for e in notes for n in (e["anki_note_id"], e.get("anki_rev_note_id")) if n])
        if not projects:
            return
        # Порядок видео — по наименьшему id карточки (кто раньше попал в Anki).
        projects.sort(key=min)
        moved = anki.resequence([n for notes in projects for n in notes])
        if moved:
            print(f"Порядок карточек в Anki обновлён: переставлено {moved}", flush=True)

    def _update_note(self, project: Path, entry: dict) -> bool:
        """Обновляет существующую карточку переделанным клипом и текстом. False — Anki недоступен."""
        if not self._anki_available():
            return False
        try:
            anki.update_clip_note(
                entry["anki_note_id"], project / "export" / entry["clip"], f"{project.name}_{entry['clip']}", entry["text"],
                project.name, entry["fragment_id"], self.speakers.get(project.name, set()),
                unvoiced=bool(entry.get("unvoiced")),
            )
            entry.pop("anki_update_pending", None)
            return True
        except anki.AnkiUnavailable as error:
            print(f"Anki недоступен: {error} — карточка обновится позже", flush=True)
            self.anki_down_until = time.time() + ANKI_RETRY_SECONDS
            return False

    def process_project(self, project: Path) -> tuple[bool, bool]:
        """Один проход по проекту. Возвращает (что-то сделано, остались карточки без Anki)."""
        manifest = Manifest.load(project / "manifest.json")
        self.speakers[project.name] = known_speakers(project, manifest)
        out_dir = project / "export"
        out_dir.mkdir(exist_ok=True)
        index_path = out_dir / "index.json"
        index = read_json(index_path, [])
        deck = manifest.settings.get("anki_deck") or default_deck(project)
        fps = manifest.video.fps
        master = project / (manifest.video.master_file or manifest.video.source_file)
        spf = read_json(out_dir / STATUS_FILE, {}).get("seconds_per_frame", DEFAULT_SECONDS_PER_FRAME)
        # Аудио без видео -> звуковые клипы .m4a.
        audio_only = bool(read_json(project / "video_info.json", {}).get("audio_only"))
        ext = ".m4a" if audio_only else ".mp4"
        did = False

        for fragment in pending_fragments(manifest, index):
            # Очередь могли остановить, пока кодировались предыдущие (кнопка
            # "Остановить") — снятый с очереди фрагмент пропускается.
            if not self._still_queued(project, fragment.id):
                continue
            self.status(project, "encoding", f"Кодирую {fragment.id}", seconds_per_frame=spf)
            # Вернувшийся из Anki фрагмент переделывается под тем же именем клипа
            # (и обновляет ту же карточку), новый — получает следующий номер.
            redo = next((e for e in index if e["fragment_id"] == fragment.id and e.get("redo")), None)
            # Нет своей записи, но это результат объединения/разделения
            # вернувшихся фрагментов – наследует карточку предшественника.
            heir = redo is None and fragment.id not in {e["fragment_id"] for e in index}
            redo = redo or (heir_entry(manifest, index, fragment) if heir else None)
            number = int(redo["clip"].split(".")[0]) if redo else max((int(e["clip"].split(".")[0]) for e in index), default=0) + 1
            name = f"{number:04d}"
            # "Только озвучка" – звуковой клип и у видео (картинка в Anki не идёт).
            sound = audio_only or bool(fragment.sound_only)
            ext = ".m4a" if sound else ".mp4"
            clip_path = out_dir / f"{name}{ext}"
            # Отметку поменяли у вернувшегося фрагмента – прежний клип (другого вида) больше не нужен.
            if redo and redo["clip"] != clip_path.name:
                (out_dir / redo["clip"]).unlink(missing_ok=True)
            frames = fragment.algo_end_frame - fragment.algo_start_frame
            started = time.time()
            # Вернувшийся фрагмент с теми же границами (поменялся только текст –
            # например, включили/выключили строку говорящих): клип уже готов,
            # перекодировать не нужно – обновится только карточка.
            same_clip = bool(redo and redo.get("start_frame") == fragment.algo_start_frame
                             and redo.get("end_frame") == fragment.algo_end_frame and clip_path.exists())
            if same_clip:
                height = redo.get("height")
            else:
                height = render_clip(master, project / "audio.pcm", clip_path, fragment.algo_start_frame, fragment.algo_end_frame, fps, sound)
                # Скорость кодирования — скользящее среднее, по ней редактор считает оставшееся время.
                spf = 0.7 * spf + 0.3 * (time.time() - started) / max(frames, 1)
            (out_dir / f"{name}.txt").write_text(fragment.text + "\n", encoding="utf-8")
            entry = {
                "clip": f"{name}{ext}",
                "text_file": f"{name}.txt",
                "text": fragment.text,
                "unvoiced": fragment.is_unvoiced,
                "sound_only": bool(fragment.sound_only),
                "fragment_id": fragment.id,
                "start_frame": fragment.algo_start_frame,
                "end_frame": fragment.algo_end_frame,
                "start_seconds": round(fragment.algo_start_frame / fps, 6),
                "end_seconds": round(fragment.algo_end_frame / fps, 6),
                "frames": frames,
                "fps": fps,
                "height": height or "исходное",
                "size_bytes": clip_path.stat().st_size,
                "exported_at": datetime.now().isoformat(timespec="seconds"),
            }
            if redo:
                entry["anki_note_id"] = redo.get("anki_note_id")
                entry["anki_deck"] = redo.get("anki_deck")
                # Обратная карточка – та же (раньше терялась: появлялась вторая).
                if redo.get("anki_rev_note_id"):
                    entry["anki_rev_note_id"] = redo["anki_rev_note_id"]
                if redo["fragment_id"] != fragment.id:
                    entry["inherited_from"] = redo["fragment_id"]
                entry["redone_at"] = entry["exported_at"]
                index[index.index(redo)] = entry
            else:
                index.append(entry)
            write_json(index_path, index)
            first_line = fragment.text.splitlines()[0][:50] if fragment.text.strip() else "(без текста)"
            print(f"{project.name}: {name}{ext} ({frames} кадров, {clip_path.stat().st_size / 2**20:.1f} МБ) {first_line}", flush=True)
            # Вернувшийся (или наследник объединения/разделения) – обновляется
            # та же карточка, история повторений сохраняется; новые встают
            # по порядку фрагментов (reorder -> anki.resequence).
            if entry.get("anki_note_id"):
                entry["anki_update_pending"] = True
                self._update_note(project, entry)
            else:
                self._make_note(project, deck, entry)
            write_json(index_path, index)
            did = True
            self.reorder_needed = True

        # Фрагменты, которые удалили (без живых преемников) или чьи преемники
        # уже получили свои карточки, — их карточки больше не нужны.
        if self._anki_available():
            did |= self._drop_orphans(project, manifest, index, index_path)

        for entry in [e for e in index if e.get("anki_update_pending")]:
            if not self._update_note(project, entry):
                break
            write_json(index_path, index)
            did = True
        without_note = [e for e in index if not e.get("anki_note_id") and not e.get("orphan")]
        for entry in without_note:
            self.status(project, "anki", "Создаю карточки", seconds_per_frame=spf)
            if not self._make_note(project, deck, entry):
                break
            write_json(index_path, index)
            did = True
            self.reorder_needed = True
        # Обратные карточки – по прямым (создать/обновить), если включены.
        if did and self._anki_available():
            from . import reverse

            try:
                if reverse.sync_project(project):
                    self.reorder_needed = True
            except anki.AnkiUnavailable:
                pass
            except RuntimeError as error:
                print(f"Обратные карточки: {error}", flush=True)
        # Приостановка карточек удалённых фрагментов (export/suspend.py):
        # наследник забрал карточку – она снова в повторениях.
        if self._anki_available():
            from . import suspend

            try:
                suspend.sync(project)
            except anki.AnkiUnavailable:
                pass
            except RuntimeError as error:
                print(f"Приостановка карточек: {error}", flush=True)
        # Ждать Anki: карточки ещё не созданы/не обновлены – или не удалены
        # карточки удалённых фрагментов (Anki был закрыт).
        waiting = any((not e.get("anki_note_id") and not e.get("orphan")) or e.get("anki_update_pending") for e in index)
        waiting |= bool(orphan_entries(manifest, index))
        self.drop_local_clips(project, read_json(project / "export" / "index.json", []))
        self.status(project, "waiting_anki" if waiting else "idle",
                    "Жду Anki, чтобы создать карточки" if waiting else "", seconds_per_frame=spf)
        return did, waiting

    def run(self) -> None:
        while True:
            did_any = False
            waiting_any = False
            for project in self.projects():
                did, waiting = self.process_project(project)
                did_any |= did
                waiting_any |= waiting
            if did_any:
                continue
            if self.reorder_needed and self._anki_available():
                try:
                    self.reorder()
                    self.reorder_needed = False
                except anki.AnkiUnavailable:
                    self.anki_down_until = time.time() + ANKI_RETRY_SECONDS
            if waiting_any:
                time.sleep(ANKI_RETRY_SECONDS)
                continue
            return


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Фоновая очередь этапа 3: клипы и карточки Anki.")
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--project-dir", help="Обработать только этот проект")
    args = parser.parse_args()
    data_dir = Path(args.data_dir)
    lock = open(data_dir / ".stage3_worker.lock", "a+")
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        print("Очередь этапа 3 уже обрабатывается другим процессом.", flush=True)
        return
    Worker(data_dir, args.project_dir).run()
    print("Очередь этапа 3 пуста.", flush=True)


if __name__ == "__main__":
    main()

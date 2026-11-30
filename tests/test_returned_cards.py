# -*- coding: utf-8 -*-
"""
Вернувшиеся из Anki фрагменты и удалённые (media_study/export/worker.py,
media_study/export/suspend.py):
  - объединение/разделение вернувшихся наследует карточку (история повторений);
  - карточки удалённых фрагментов ждут преемников или удаляются;
  - удалённые – в списке на приостановку, вернули удаление – выходят из него.
"""
import json
import tempfile
import unittest
from pathlib import Path

from media_study.core.manifest import STATUS_ACTIVE
from media_study.export import suspend
from media_study.export.worker import heir_entry, orphan_entries, pending_fragments
from media_study.web.manifest_store import ManifestStore
from tests.test_manifest_store import make_fixture_manifest


class ReturnedCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        manifest = make_fixture_manifest()
        for f in manifest.fragments:
            f.exported = True
        manifest.save(self.dir / "manifest.json")
        (self.dir / "export").mkdir()
        # У каждого фрагмента – карточка в Anki (номер заметки = 100 + номер).
        self.index = [{"fragment_id": f.id, "clip": f"{k + 1:04d}.mp4", "anki_note_id": 100 + k}
                      for k, f in enumerate(manifest.fragments)]
        self.write_index()
        self.store = ManifestStore(self.dir)

    def tearDown(self):
        self._tmp.cleanup()

    def write_index(self):
        (self.dir / "export" / "index.json").write_text(json.dumps(self.index), encoding="utf-8")

    def returned(self, *ids):
        self.store.return_from_stage3(list(ids))
        self.index = json.loads((self.dir / "export" / "index.json").read_text(encoding="utf-8"))

    def export_all(self):
        last = self.store.load().fragments[-1].id
        return self.store.queue_for_stage3(last, "deck")[0]


class TestHeir(ReturnedCase):
    def test_merge_inherits_first_card_and_drops_second(self):
        self.returned("frag_0001", "frag_0002")
        _, merged_id = self.store.merge("frag_0001", "next")
        manifest = self.store.load()
        # Пока результат правится – старые карточки ждут, ничего не удаляется.
        self.assertEqual(orphan_entries(manifest, self.index), [])
        manifest = self.export_all()
        merged = manifest.by_id(merged_id)
        self.assertEqual([f.id for f in pending_fragments(manifest, self.index)], ["frag_0001", "frag_0002", merged_id][2:])
        heir = heir_entry(manifest, self.index, merged)
        self.assertEqual((heir["fragment_id"], heir["anki_note_id"]), ("frag_0001", 101))

    def test_split_first_part_inherits_second_is_new(self):
        self.returned("frag_0004")
        _, left, right = self.store.split("frag_0004", 240)
        manifest = self.export_all()
        self.assertEqual(heir_entry(manifest, self.index, manifest.by_id(left))["anki_note_id"], 104)
        self.assertIsNone(heir_entry(manifest, self.index, manifest.by_id(right)))

    def test_plain_delete_drops_card(self):
        self.returned("frag_0002")
        self.store.soft_delete("frag_0002")
        manifest = self.store.load()
        self.assertEqual([e["fragment_id"] for e in orphan_entries(manifest, self.index)], ["frag_0002"])


class TestSuspendList(ReturnedCase):
    def test_deleted_suspended_restored_released(self):
        self.assertEqual(suspend.wanted_notes(self.dir), set())
        self.returned("frag_0002")
        self.store.soft_delete("frag_0002")
        self.assertEqual(suspend.wanted_notes(self.dir), {102})
        self.store.restore("frag_0002")
        self.assertEqual(self.store.load().by_id("frag_0002").status, STATUS_ACTIVE)
        self.assertEqual(suspend.wanted_notes(self.dir), set())

    def test_on_save_hook_called(self):
        calls = []
        ManifestStore.on_save = calls.append
        try:
            self.returned("frag_0001")
            calls.clear()
            self.store.soft_delete("frag_0001")
        finally:
            ManifestStore.on_save = None
        self.assertEqual(calls, [self.dir])


if __name__ == "__main__":
    unittest.main()

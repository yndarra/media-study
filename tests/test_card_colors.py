# -*- coding: utf-8 -*-
"""Цвета на карточках Anki и строка говорящих (media_study/export/anki.py, decorate)."""
import unittest

from media_study.export import anki

C = {"en": "#e", "ru": "#r", "dash": "#d", "who": "#w"}


class TestDecorate(unittest.TestCase):
    def test_translated_card_names_at_end_of_back(self):
        front, back = anki.decorate("[sound:a.mp4]<br>Hi.", "Привет.<br><br><i>hi</i> – привет", ["Rover"], C)
        self.assertIn('<span class="ms-en" style="color:#e">Hi.</span>', front)
        self.assertIn('<span class="ms-dash" style="color:#d">–</span>', back)
        # строка имён – после пустой строки (как между блоками оборота)
        self.assertTrue(back.endswith('</span><br><br><div class="ms-who" style="color:#w">Rover</div>'))
        self.assertNotIn("ms-who", front)

    def test_untranslated_card_keeps_back_empty(self):
        front, back = anki.decorate("[sound:a.mp4]<br>Hi.", "", ["Rover"], C)
        self.assertEqual(back, "")
        self.assertIn("ms-who", front)
        self.assertEqual(anki.plain_front(front), "Hi.")

    def test_repaint_is_stable_and_recolors(self):
        front, back = anki.decorate("[sound:a.mp4]<br>Hi.", "Привет.", ["A"], C)
        self.assertEqual(anki.decorate(front, back, None, C), (front, back))
        _, back2 = anki.decorate(front, back, None, {**C, "ru": "#new"})
        self.assertIn("#new", back2)
        self.assertNotIn('color:#r"', back2)

    def test_old_margin_card_gets_blank_line(self):
        # Карточки с прежним отступом (margin-top) перекрашиваются в новый вид.
        old = 'Привет.<div class="ms-who" style="color:#w;margin-top:0.6em">A</div>'
        _, back = anki.decorate("Hi.", old, None, C)
        self.assertEqual(back.count("<br>"), 2)
        self.assertNotIn("margin", back)
        self.assertEqual(anki.decorate("Hi.", back, None, C)[1], back)

    def test_after_list_single_break(self):
        _, back = anki.decorate("Hi.", "<ul><li>a</li></ul>", ["A"], C)
        self.assertIn('</ul><br><div class="ms-who"', back)

    def test_unvoiced_front_without_name(self):
        text, speakers, _ = anki.card_content("Rover: Where am I?", {"Rover"}, unvoiced=True)
        self.assertEqual((text, speakers), ("Where am I?", ["Rover"]))


if __name__ == "__main__":
    unittest.main()

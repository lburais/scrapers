"""Focused tests for the Geneanet archive and GEDCOM export."""

import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import geneanet


ROOT = "https://gw.geneanet.org/tree?p=alice&n=martin"
FATHER = "https://gw.geneanet.org/tree?p=paul&n=martin"
MOTHER = "https://gw.geneanet.org/tree?p=lea&n=durand"
SIBLING = "https://gw.geneanet.org/tree?p=luc&n=martin"
PARTNER = "https://gw.geneanet.org/tree?p=marc&n=roy"
CHILD = "https://gw.geneanet.org/tree?p=emma&n=roy"


def link(url, label):
    return f'<a href="{url.replace("&", "&amp;")}">{label}</a>'


def page(given, surname, sex="F", extra=""):
    return f"""<div id="perso">
    <!-- Portrait -->
    <div id="person-title"><h1><img alt="{sex}">{given} {surname}</h1></div>
    <span><a href="?m=P&amp;v=x">{given}</a><a href="?m=N&amp;v=x">{surname}</a></span>
    <ul><li>Née le 9 mars 1920 - Paris, France</li>
        <li>Décédée avant 2005 - Lyon, France, à l'âge de 84 ans</li></ul>
    {extra}</div>"""


ROOT_PAGE = page("Alice", "MARTIN", extra=f"""
<!-- Parents --><ul><li>{link(FATHER, 'Paul')}</li><li>{link(MOTHER, 'Léa')}</li></ul>
<!-- Frères et Sœurs --><ul><li>{link(SIBLING, 'Luc')}</li></ul>
<!-- Unions --><ul class="fiche_union"><li>{link(PARTNER, 'Marc')}
<ul><li>{link(CHILD, 'Emma')}</li></ul></li></ul>
<!-- Notes --><h2>Notes</h2><p>Une note @ familiale.</p><p>Deuxième ligne.</p>
""")


class GeneanetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / "archive"

    def save(self, url, html):
        path = geneanet.snapshot_path(geneanet.person_url(url), self.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(html, encoding="utf-8")

    def test_extracts_relationships_events_and_notes(self):
        person = geneanet.parse_person(ROOT, ROOT_PAGE)
        self.assertEqual((person.given, person.surname, person.sex), ("Alice", "MARTIN", "F"))
        self.assertEqual(person.events["BIRT"], ("9 MAR 1920", "Paris, France", ""))
        self.assertEqual(person.events["DEAT"], ("BEF 2005", "Lyon, France", ""))
        self.assertEqual(person.parents, [FATHER, MOTHER])
        self.assertEqual(person.siblings, [SIBLING])
        self.assertEqual(person.unions, [(PARTNER, [CHILD])])
        self.assertIn("Une note @ familiale.", person.notes[0])

    def test_skip_depth_and_family_references(self):
        self.save(ROOT, ROOT_PAGE)
        for url, given, surname in ((FATHER, "Paul", "MARTIN"), (MOTHER, "Léa", "DURAND"),
                                    (SIBLING, "Luc", "MARTIN"), (PARTNER, "Marc", "ROY"),
                                    (CHILD, "Emma", "ROY")):
            self.save(url, page(given, surname))
        with patch("playwright.sync_api.sync_playwright", side_effect=AssertionError("network not allowed")):
            destination = geneanet.scrape(ROOT, self.output, depth=1, skip=True, force=True)
        gedcom = destination.read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"^0 @I\d+@ INDI$", gedcom, re.M)), 6)
        self.assertIn("1 NAME Alice /MARTIN/", gedcom)
        self.assertIn("1 BIRT\n2 DATE 9 MAR 1920\n2 PLAC Paris, France", gedcom)
        self.assertIn("Une note @@ familiale.", gedcom)
        records = re.split(r"(?=^0 @)", gedcom, flags=re.M)
        individuals = {re.match(r"0 (@I\d+@) INDI", record).group(1): record for record in records
                       if re.match(r"0 (@I\d+@) INDI", record)}
        families = {re.match(r"0 (@F\d+@) FAM", record).group(1): record for record in records
                    if re.match(r"0 (@F\d+@) FAM", record)}
        self.assertTrue(families)
        for family_id, family in families.items():
            for role, individual_id in re.findall(r"^1 (HUSB|WIFE|CHIL) (@I\d+@)$", family, re.M):
                backref = "FAMC" if role == "CHIL" else "FAMS"
                self.assertIn(f"1 {backref} {family_id}\n", individuals[individual_id])
        ids = {next(line[7:] for line in record.splitlines() if line.startswith("1 NAME ")): key
               for key, record in individuals.items()}
        def has_family(parents, children):
            return any(all(f"@{ids[name][1:-1]}@" in family for name in parents + children)
                       and all(f"1 CHIL {ids[name]}" in family for name in children)
                       for family in families.values())
        self.assertTrue(has_family(["Paul /MARTIN/", "Léa /DURAND/"], ["Alice /MARTIN/"]))
        self.assertTrue(has_family(["Alice /MARTIN/", "Marc /ROY/"], ["Emma /ROY/"]))
        self.assertTrue(has_family([], ["Alice /MARTIN/", "Luc /MARTIN/"]))

    def test_depth_zero_creates_relative_stubs_without_loading_them(self):
        self.save(ROOT, ROOT_PAGE)
        gedcom = geneanet.scrape(ROOT, self.output, depth=0, skip=True).read_text(encoding="utf-8")
        self.assertIn("1 NAME Luc /Martin/", gedcom)
        self.assertEqual(len(re.findall(r"^0 @I\d+@ INDI$", gedcom, re.M)), 6)

    def test_id_only_relative_preserves_link_name_at_depth_boundary(self):
        html = page("Alice", "MARTIN", extra="""
<!-- Parents --><ul><li><a href="?i=42">Marie Durand</a></li></ul>""")
        self.save(ROOT, html)
        gedcom = geneanet.scrape(ROOT, self.output, depth=0, skip=True).read_text(encoding="utf-8")
        self.assertIn("1 NAME Marie Durand //", gedcom)

    def test_missing_snapshot_fails_without_overwriting_gedcom(self):
        self.save(ROOT, ROOT_PAGE)
        destination = self.output / "geneanet.ged"
        destination.write_text("existing", encoding="utf-8")
        with self.assertRaisesRegex(FileNotFoundError, "No saved HTML snapshot"):
            geneanet.scrape(ROOT, self.output, depth=1, skip=True)
        self.assertEqual(destination.read_text(encoding="utf-8"), "existing")

    def test_invalid_page_and_url_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "person content not found"):
            geneanet.parse_person(ROOT, "<html>Access denied</html>")
        for url in ("https://example.com/tree?p=a&n=b",
                    "https://gw.geneanet.org/tree?m=N&v=smith",
                    "https://gw.geneanet.org/tree?p=a"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                geneanet.person_url(url)
        with self.assertRaisesRegex(ValueError, "portrait section not found"):
            geneanet.parse_person(ROOT, '<div id="perso"><div id="person-title"><h1>A</h1></div></div>')

    def test_depth_two_follows_cycles_only_once(self):
        self.save(ROOT, ROOT_PAGE)
        father_page = page("Paul", "MARTIN", "H", extra=f"""
<!-- Parents --><ul><li>{link('https://gw.geneanet.org/tree?p=jean&n=martin', 'Jean')}</li></ul>
<!-- Unions --><ul class="fiche_union"><li>{link(MOTHER, 'Léa')}
<ul><li>{link(ROOT, 'Alice')}</li></ul></li></ul>""")
        self.save(FATHER, father_page)
        for url in (MOTHER, SIBLING, PARTNER, CHILD):
            self.save(url, page("Other", "PERSON"))
        with self.assertRaisesRegex(FileNotFoundError, "No saved HTML snapshot"):
            geneanet.scrape(ROOT, self.output, depth=2, skip=True)
        grandparent = "https://gw.geneanet.org/tree?p=jean&n=martin"
        self.save(grandparent, page("Jean", "MARTIN", "H"))
        gedcom = geneanet.scrape(ROOT, self.output, depth=2, skip=True).read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"^0 @I\d+@ INDI$", gedcom, re.M)), 7)
        self.assertEqual(gedcom.count("1 NAME Alice /MARTIN/"), 1)

    def test_unparseable_event_date_and_portrait_details_are_preserved(self):
        html = page("Alice", "MARTIN").replace(
            "le 9 mars 1920", "le 32 mars 1920"
        ).replace("</ul>", "<li>Institutrice</li></ul>")
        person = geneanet.parse_person(ROOT, html)
        self.assertEqual(person.events["BIRT"], ("", "Paris, France", "le 32 mars 1920"))
        self.assertIn("Institutrice", person.notes)

    def test_current_portrait_markup_and_empty_sources(self):
        html = """<div id="perso">
<!-- Portrait -->
<div id="person-title"><h1><img alt="Homme">
<a href="?m=P&amp;v=paul">PAUL</a> <a href="?m=N&amp;v=martin">MARTIN</a></h1></div>
<ul><li>Né le 28 septembre 1908 (lundi) - Avignon, France</li></ul>
<!-- Parents simple --><ul><li><a href="?p=jean&amp;n=martin&amp;type=fiche">Jean</a></li></ul>
<!-- notes --><p></p><!-- sources --><div></div>
<div id="block-media"><h2>Photos et documents</h2>Not a source</div>
</div>"""
        person = geneanet.parse_person(FATHER, html)
        self.assertEqual((person.given, person.surname, person.sex), ("PAUL", "MARTIN", "M"))
        self.assertEqual(person.events["BIRT"], ("28 SEP 1908", "Avignon, France", ""))
        self.assertEqual(len(person.parents), 1)
        self.assertEqual(person.notes, [])

    def test_multibyte_notes_are_wrapped_without_losing_text(self):
        text = "é" * 140 + "@x\nsecond line"
        lines = geneanet._line(1, "NOTE", text)
        self.assertTrue(all(len(line.encode("utf-8")) <= 255 for line in lines))
        self.assertTrue(any(line.startswith("2 CONC ") for line in lines))
        reconstructed = "".join(line.split(" ", 2)[2] if not line.startswith("2 CONT") else
                                "\n" + line.split(" ", 2)[2] for line in lines)
        self.assertEqual(reconstructed.replace("@@", "@"), text)

    def test_browser_fetch_saves_snapshots_and_http_failure_is_explicit(self):
        manager = MagicMock()
        browser = manager.return_value.__enter__.return_value.chromium.launch.return_value
        page_mock = browser.new_page.return_value
        page_mock.url = ROOT
        page_mock.goto.return_value.ok = True
        page_mock.content.return_value = ROOT_PAGE
        self.output.mkdir()
        (self.output / "old.txt").write_text("old", encoding="utf-8")
        with patch("playwright.sync_api.sync_playwright", manager):
            geneanet.scrape(ROOT, self.output, depth=0, force=True)
            self.assertFalse((self.output / "old.txt").exists())
            self.assertEqual(geneanet.snapshot_path(ROOT, self.output).read_text(encoding="utf-8"), ROOT_PAGE)
            page_mock.goto.return_value.ok = False
            page_mock.goto.return_value.status = 403
            destination = self.output / "geneanet.ged"
            previous = destination.read_text(encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                geneanet.scrape(ROOT, self.output, depth=0)
            self.assertEqual(destination.read_text(encoding="utf-8"), previous)
        browser.close.assert_called()


if __name__ == "__main__":
    unittest.main()

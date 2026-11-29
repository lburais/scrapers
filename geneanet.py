"""Archive Geneanet person pages and export their relationships as GEDCOM."""

from collections import deque
from dataclasses import dataclass, field
import calendar
import hashlib
import os
from pathlib import Path
import re
import tempfile
import unicodedata
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Comment

from output_safety import clear_folders


@dataclass
class Person:
    url: str
    given: str = ""
    surname: str = ""
    sex: str = ""
    events: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)
    parents: list = field(default_factory=list)
    siblings: list = field(default_factory=list)
    unions: list = field(default_factory=list)
    labels: dict = field(default_factory=dict)


def person_url(url, base=None):
    """Canonicalize an individual URL, excluding Geneanet navigation parameters."""
    parts = urlsplit(urljoin(base, url) if base else url)
    if parts.scheme not in ("http", "https") or parts.hostname != "gw.geneanet.org":
        raise ValueError(f"Not a Geneanet tree URL: {url}")
    if parts.username or parts.password or parts.port or not re.fullmatch(r"/[^/]+", parts.path):
        raise ValueError(f"Invalid Geneanet tree URL: {url}")
    query = parse_qs(parts.query, keep_blank_values=False)
    if "m" in query or not (query.get("i") or (query.get("p") and query.get("n"))):
        raise ValueError(f"Not a Geneanet person URL: {url}")
    keys = ("i",) if query.get("i") else ("p", "n", "oc")
    values = [(key, query[key][0]) for key in keys if query.get(key)]
    if ("oc", "0") in values:
        values.remove(("oc", "0"))
    return urlunsplit(("https", "gw.geneanet.org", parts.path, urlencode(values), ""))


def snapshot_path(url, output):
    """Return the deterministic path for an individual HTML snapshot."""
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return Path(output) / "html" / f"page-{digest}.html"


def _write_text(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".geneanet-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(value)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _section_name(value):
    value = unicodedata.normalize("NFKD", value.lower())
    return "".join(char for char in value if not unicodedata.combining(char)).replace("œ", "oe")


def _sections(root):
    names = ("portrait", "parents", "union", "freres et soeurs", "notes", "relations", "related", "sources")
    boundaries = names + ("famille", "photos", "arbre", "chronologie")
    result = {}
    for comment in root.find_all(string=lambda value: isinstance(value, Comment)):
        name = _section_name(str(comment).strip())
        key = next((item for item in names if item in name), None)
        if not key or name.startswith(("ng", "end ng")):
            continue
        fragments = []
        for sibling in comment.next_siblings:
            if isinstance(sibling, Comment):
                sibling_name = _section_name(str(sibling).strip())
                if any(item in sibling_name for item in boundaries) and not sibling_name.startswith(("ng", "end ng")):
                    break
            fragments.append(str(sibling))
        result.setdefault(key, []).append(BeautifulSoup("".join(fragments), "html.parser"))
    return result


def _links(element, base, labels):
    """Find individual links, ignoring search, Sosa and external links."""
    found = []
    for anchor in element.find_all("a", href=True):
        if not anchor.get_text(" ", strip=True) or anchor.find("img", alt="sosa"):
            continue
        try:
            url = person_url(anchor["href"], base)
        except ValueError:
            continue
        labels.setdefault(url, anchor.get_text(" ", strip=True))
        if url not in found:
            found.append(url)
    return found


MONTHS = {
    "janvier": "JAN", "fevrier": "FEB", "mars": "MAR", "avril": "APR",
    "mai": "MAY", "juin": "JUN", "juillet": "JUL", "aout": "AUG",
    "septembre": "SEP", "octobre": "OCT", "novembre": "NOV", "decembre": "DEC",
}


def _date(value):
    value = _section_name(" ".join(value.split())).strip()
    value = re.sub(r"\s*\((?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)\)$", "", value)
    prefix = ""
    for french, gedcom in (("vers ", "ABT "), ("avant ", "BEF "), ("apres ", "AFT ")):
        if value.startswith(french):
            prefix, value = gedcom, value[len(french):]
            break
    value = re.sub(r"^(?:le|en) ", "", value)
    match = re.fullmatch(r"(?:(\d{1,2})(?:er)? )?([a-z]+) (\d{4})", value)
    if match and match.group(2) in MONTHS:
        day, month, year = match.groups()
        month_number = list(MONTHS).index(month) + 1
        if int(year) == 0 or (day and not 1 <= int(day) <= calendar.monthrange(int(year), month_number)[1]):
            return ""
        return prefix + (f"{int(day)} " if day else "") + f"{MONTHS[month]} {year}"
    if re.fullmatch(r"\d{4}", value) and int(value) > 0:
        return prefix + value
    return ""


def parse_person(url, html):
    """Parse the Geneanet portrait, family sections and notes from one snapshot."""
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one("#perso") or soup.select_one("#content")
    title = root.select_one("#person-title h1") if root else None
    if not root or not title:
        raise ValueError(f"Geneanet person content not found in {url}")
    person = Person(url=url)
    params = parse_qs(urlsplit(url).query)
    person.given = params.get("p", [""])[0].title()
    person.surname = params.get("n", [""])[0].title()
    for anchor in root.select("#person-title a[href], #person-title ~ span a[href]"):
        query = parse_qs(urlsplit(anchor.get("href", "")).query)
        if query.get("m") == ["P"]:
            person.given = anchor.get_text(" ", strip=True)
        elif query.get("m") == ["N"]:
            person.surname = anchor.get_text(" ", strip=True)
    if not person.given and not person.surname:
        copy = BeautifulSoup(str(title), "html.parser")
        for tag in copy.find_all(["em", "img"]):
            tag.decompose()
        person.given = copy.get_text(" ", strip=True)
    image = title.find("img", alt=True)
    if image:
        person.sex = {"H": "M", "M": "M", "HOMME": "M", "F": "F", "FEMME": "F"}.get(image["alt"].upper(), "")

    sections = _sections(root)
    if not sections.get("portrait"):
        raise ValueError(f"Geneanet portrait section not found in {url}")
    for portrait in sections.get("portrait", []):
        portrait_title = portrait.select_one("#person-title")
        listing = portrait_title.find_next("ul") if portrait_title else None
        for item in listing.find_all("li", recursive=False) if listing else []:
            text = " ".join(item.get_text(" ", strip=True).split())
            match = re.match(r"^(Né(?:e)?|Décédé(?:e)?|Baptisé(?:e)?|Inhumé(?:e)?)\s*(.*)", text, re.I)
            if not match:
                if text:
                    person.notes.append(text)
                continue
            tag = {"ne": "BIRT", "nee": "BIRT", "decede": "DEAT", "decedee": "DEAT",
                   "baptise": "BAPM", "baptisee": "BAPM", "inhume": "BURI", "inhumee": "BURI"}[_section_name(match.group(1))]
            details = re.split(r"\s+-\s+", match.group(2), maxsplit=1)
            date = _date(details[0].strip())
            place = re.split(r",\s+à\s+l['’]âge", details[1], maxsplit=1)[0].strip() if len(details) > 1 else ""
            person.events[tag] = (date, place, "" if date or not details[0].strip() else details[0].strip())

    for section in sections.get("parents", []):
        person.parents.extend(url for url in _links(section, url, person.labels) if url not in person.parents)
    for section in sections.get("freres et soeurs", []):
        listing = section.find("ul")
        if listing:
            for item in listing.find_all("li", recursive=False):
                links = _links(item, url, person.labels)
                if links and links[0] not in person.siblings:
                    person.siblings.append(links[0])
    for section in sections.get("union", []):
        listing = section.find("ul", class_=re.compile("fiche_union"))
        if not listing:
            continue
        for item in listing.find_all("li", recursive=False):
            children_list = item.find("ul")
            children = []
            if children_list:
                for child in children_list.find_all("li", recursive=False):
                    links = _links(child, url, person.labels)
                    if links:
                        children.append(links[0])
                children_list.extract()
            partners = _links(item, url, person.labels)
            person.unions.append((partners[0] if partners else None, children))
    for kind in ("notes", "relations", "related", "sources"):
        for section in sections.get(kind, []):
            for media in section.select("#block-media"):
                media.decompose()
            text = section.get_text("\n", strip=True)
            if text:
                person.notes.append(text)
    return person


def _line(level, tag, value=""):
    """Encode text into GEDCOM lines without exceeding the 255-byte line limit."""
    lines = []
    for index, paragraph in enumerate(str(value).replace("\r\n", "\n").replace("\r", "\n").split("\n")):
        prefix = f"{level} {tag}" if index == 0 else f"{level + 1} CONT"
        paragraph = paragraph.replace("@", "@@")
        while len((prefix + " " + paragraph).encode("utf-8")) > 255:
            size = 255 - len((prefix + " ").encode("utf-8"))
            end = 0
            used = 0
            for char in paragraph:
                if used + len(char.encode("utf-8")) > size:
                    break
                used += len(char.encode("utf-8"))
                end += 1
            if end < len(paragraph) and paragraph[end] == "@":
                previous = len(paragraph[:end]) - len(paragraph[:end].rstrip("@"))
                if previous % 2:
                    end -= 1
            lines.append(prefix + " " + paragraph[:end])
            paragraph = paragraph[end:]
            prefix = f"{level + 1} CONC"
        lines.append(prefix + (" " + paragraph if paragraph else ""))
    return lines


def build_gedcom(people):
    """Build GEDCOM 5.5.1 with reciprocal individual and family references."""
    families = {}
    sibling_pairs = set()
    for person in people.values():
        if person.parents:
            key = tuple(sorted(set(person.parents)))
            if len(key) > 2:
                raise ValueError(f"More than two parents on {person.url}")
            families.setdefault(key, set()).add(person.url)
        for partner, children in person.unions:
            parents = tuple(sorted({person.url, *([partner] if partner else [])}))
            if partner or children:
                families.setdefault(parents, set()).update(children)
        for sibling in person.siblings:
            if sibling != person.url:
                sibling_pairs.add(tuple(sorted((person.url, sibling))))

    # A one-parent family can be merged only when the child's other parent is unambiguous.
    for parents, children in list(families.items()):
        if len(parents) != 1:
            continue
        for child in list(children):
            matches = [key for key, members in families.items()
                       if len(key) == 2 and parents[0] in key and child in members]
            if len(matches) == 1:
                children.remove(child)
        if not children:
            del families[parents]

    family_records = [(parents, sorted(children)) for parents, children in families.items()]
    for first, second in sorted(sibling_pairs):
        if not any(first in children and second in children for _, children in family_records):
            family_records.append(((), [first, second]))

    ids = {url: f"I{index}" for index, url in enumerate(people, 1)}
    links = {url: {"FAMS": [], "FAMC": []} for url in people}
    for index, (parents, children) in enumerate(family_records, 1):
        for parent in parents:
            links[parent]["FAMS"].append(index)
        for child in children:
            links[child]["FAMC"].append(index)

    lines = ["0 HEAD", "1 SOUR GENEANET_SCRAPER", "1 GEDC", "2 VERS 5.5.1",
             "2 FORM LINEAGE-LINKED", "1 CHAR UTF-8"]
    for url, person in people.items():
        lines.append(f"0 @{ids[url]}@ INDI")
        name = f"{person.given} /{person.surname}/".strip()
        lines.extend(_line(1, "NAME", name))
        if person.sex:
            lines.append(f"1 SEX {person.sex}")
        for tag, (date, place, original) in person.events.items():
            lines.append(f"1 {tag}" if date or place or original else f"1 {tag} Y")
            if date:
                lines.extend(_line(2, "DATE", date))
            if place:
                lines.extend(_line(2, "PLAC", place))
            if original:
                lines.extend(_line(2, "NOTE", original))
        for kind, indices in links[url].items():
            lines.extend(f"1 {kind} @F{index}@" for index in indices)
        for note in person.notes:
            lines.extend(_line(1, "NOTE", note))
        lines.extend(_line(1, "NOTE", f"Source: {url}"))

    for index, (parents, children) in enumerate(family_records, 1):
        lines.append(f"0 @F{index}@ FAM")
        ordered = sorted(parents, key=lambda url: (people[url].sex != "M", people[url].sex == "F"))
        if len(ordered) == 1 and people[ordered[0]].sex == "F":
            lines.append(f"1 WIFE @{ids[ordered[0]]}@")
        else:
            for tag, parent in zip(("HUSB", "WIFE"), ordered):
                lines.append(f"1 {tag} @{ids[parent]}@")
        lines.extend(f"1 CHIL @{ids[child]}@" for child in children)
    lines.append("0 TRLR")
    return "\n".join(lines) + "\n"


def _accept_cookies(page):
    """Accept the consent banner, as the Selenium loader does; absence is fine."""
    try:
        page.locator("button#tarteaucitronPersonalize2").click(timeout=3000)
    except Exception:
        pass


def _wait_for_challenge(page, response, timeout=180):
    """Give the user time to pass a Cloudflare check in the visible browser."""
    def blocked():
        try:
            return "just a moment" in page.title().lower()
        except Exception:
            return False

    if not blocked():
        return response
    print("  Cloudflare check detected: complete it in the browser window...")
    for _ in range(timeout):
        page.wait_for_timeout(1000)
        if not blocked():
            page.wait_for_load_state("domcontentloaded")
            return None if page.url == "about:blank" else _Ok(response)
    raise RuntimeError("Cloudflare check was not completed (use a visible browser, without --headless)")


class _Ok:
    """Stand-in response once a challenge passed: the real one reported the block."""
    ok = True
    status = 200

    def __init__(self, original):
        self.original = original


def scrape(url, output="output", depth=1, force=False, skip=False, headless=False):
    """Scrape up to `depth` relationship links and write HTML snapshots and GEDCOM."""
    if depth < 0:
        raise ValueError("--depth must be non-negative")
    start = person_url(url)
    if force and skip:
        print("  --skip disables --force to preserve saved snapshots")
    elif force:
        clear_folders(output, [])
    output = Path(output)
    people = {start: Person(start)}
    queue = deque([(start, 0)])

    def collect(page):
        while queue:
            current, level = queue.popleft()
            path = snapshot_path(current, output)
            if skip:
                if not path.is_file():
                    raise FileNotFoundError(f"No saved HTML snapshot for {current}: {path}")
                html = path.read_text(encoding="utf-8")
            else:
                page_url = current + "&lang=fr" + "&type=fiche"
                response = page.goto(page_url, wait_until="domcontentloaded", timeout=30000)
                response = _wait_for_challenge(page, response)
                if response is None or not response.ok:
                    raise RuntimeError(f"Geneanet request failed for {current}: HTTP {response.status if response else 'no response'}")
                if urlsplit(page.url).hostname != "gw.geneanet.org":
                    raise RuntimeError(f"Geneanet redirected away from its tree site: {page.url}")
                _accept_cookies(page)
                html = page.content()
            person = parse_person(current, html)
            if not skip:
                _write_text(path, html)
            people[current] = person
            related = person.parents + person.siblings
            for partner, children in person.unions:
                related.extend(([partner] if partner else []) + children)
            for relative in related:
                if relative not in people:
                    params = parse_qs(urlsplit(relative).query)
                    given = params.get("p", [""])[0].title() or person.labels.get(relative, "")
                    people[relative] = Person(relative, given, params.get("n", [""])[0].title())
                    if level < depth:
                        queue.append((relative, level + 1))

    if skip:
        collect(None)
    else:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=headless)
            try:
                collect(browser.new_page())
            finally:
                browser.close()
    gedcom = build_gedcom(people)
    destination = output / "geneanet.ged"
    _write_text(destination, gedcom)
    print(f"GEDCOM: {destination} ({len(people)} people)")
    return destination

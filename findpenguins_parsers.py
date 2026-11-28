"""Parsers for FindPenguins profile, trip, and footprint pages."""

import datetime
import json
import os
import re
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup

from findpenguins_config import BASE_URL, HEADERS
from findpenguins_utils import download_image, download_video, download_file, load_page, snapshot_path, SnapshotError
from common_utils import clean_text, strip_leading_flag, extract_private_references, gpx_tag

def extract_expandable_text(node):
    """! @brief Extract normalized text from footprint expandable HTML blocks.
    @param node BeautifulSoup node to transform.
    @return Plain-text rendering with line break semantics preserved.
    """
    if not node:
        return ""

    parsed = BeautifulSoup(str(node), "html.parser")
    root = parsed.find()
    if not root:
        return ""

    def strip_scheme(url):
        """! @brief Remove URL scheme and protocol-relative prefix.
        @param url Input URL.
        @return URL body without leading scheme.
        """
        if not url:
            return ""
        cleaned = url.strip()
        cleaned = re.sub(r"^//", "", cleaned)
        return re.sub(r"^https?://", "", cleaned, flags=re.IGNORECASE)

    def to_https_url(url):
        """! @brief Normalize any URL-ish text to explicit https URL.
        @param url Input URL-like value.
        @return Normalized https URL or empty string.
        """
        body = strip_scheme(url)
        if not body:
            return ""
        return "https://" + body

    for dots in root.select(".dots"):
        prev_a = dots.find_previous("a")
        next_a = dots.find_next("a")
        if not prev_a or not next_a:
            continue
        prev_href = prev_a.get("href", "")
        next_href = next_a.get("href", "")
        prev_body = strip_scheme(prev_href)
        next_body = strip_scheme(next_href)
        if not (prev_body and next_body):
            continue
        merged_body = prev_body + next_body
        merged_url = "https://" + merged_body
        prev_a["href"] = merged_url
        prev_a.string = merged_url
        next_a.decompose()

    for a in root.select("a[href]"):
        href = a.get("href", "")
        if re.match(r"^(https?://|//)", href.strip(), flags=re.IGNORECASE):
            normalized = to_https_url(href)
            if normalized:
                a.string = normalized

    for tag in root.select(".readMore, .dots, i.icon-font"):
        tag.decompose()

    for br in root.find_all("br"):
        br.replace_with("\n")
    for dbl in root.select(".double-break"):
        dbl.replace_with("\n\n")

    text = root.get_text(separator="", strip=False)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def apply_gpx_coordinates(footprints, gpx_path):
    """! @brief Overwrite footprint lat/lon with the waypoint coordinates of the downloaded GPX.
    @param footprints List of footprint dictionaries, modified in place.
    @param gpx_path Path of the GPX downloaded from FindPenguins.
    @return None
    """
    if not os.path.exists(gpx_path):
        return

    waypoints = []
    for wpt in ET.parse(gpx_path).getroot().findall(gpx_tag("wpt")):
        waypoints.append((clean_text(wpt.findtext(gpx_tag("name")) or ""), wpt.get("lat", ""), wpt.get("lon", "")))

    # Match by title in order, so repeated titles consume successive waypoints.
    remaining = list(waypoints)
    unmatched = []
    for fp in footprints:
        title = clean_text(fp.get("title", ""))
        idx = next((i for i, w in enumerate(remaining) if w[0] == title), None)
        if idx is None:
            unmatched.append(fp)
            continue
        _, fp["lat"], fp["lon"] = remaining.pop(idx)

    if unmatched:
        print(f"  WARNING: {len(unmatched)} footprint(s) without a matching GPX waypoint")


def apply_day_numbers(footprints):
    """! @brief Set `day` on each footprint: days since the first footprint date, first day being 1.
    @param footprints List of footprint dictionaries, modified in place.
    @return None
    """
    def to_date(value):
        """Parse the leading ISO date of `value`, or return None."""
        try:
            return datetime.date.fromisoformat(str(value or "").strip()[:10])
        except ValueError:
            return None

    dates = [to_date(fp.get("date")) for fp in footprints]
    valid = [d for d in dates if d]
    first = min(valid) if valid else None
    for fp, d in zip(footprints, dates):
        fp["day"] = str((d - first).days + 1) if d else ""


def click_footprint_menu(page):
    """! @brief Extract weather/location metadata from the footprint popup menu.
    @param page Active Playwright page positioned on a footprint page.
    @return Dictionary with popup-derived fields, or empty dict when unavailable.
    """
    menu = page.locator("a.menu[role='button']")
    if menu.count() == 0:
        return {}

    try:
        menu.first.click(timeout=5000)
    except Exception:
        return {}

    modal = page.locator("#_fpMenuPopup, div._pup._modal, div._pup._modal._white, div._pup")
    try:
        modal.first.wait_for(state="visible", timeout=5000)
        page.wait_for_selector("#_fpMenuPopup ._fpMenu", timeout=7000)
    except Exception:
        return {}

    popup_data = {
        "overnights": "",
        "weather": "",
        "temperature": "",
        "altitude": "",
        "places": [],
    }

    try:
        modal_html = page.locator("#_fpMenuPopup ._fpMenu").first.inner_html()
        modal_soup = BeautifulSoup(modal_html, "html.parser")

        overnights_icon = modal_soup.select_one(
            "li i.overnights, li .icon-font.overnights, li i[class*='overnight'], li i[class*='nights']"
        )
        if overnights_icon and overnights_icon.parent:
            raw_overnights = clean_text(overnights_icon.parent.get_text(" ", strip=True))
            overnights_match = re.search(r"(\d+)", raw_overnights)
            popup_data["overnights"] = overnights_match.group(1) if overnights_match else ""

        temp_icon = modal_soup.select_one("li .icon-font.temperature")
        if temp_icon and temp_icon.parent:
            raw_temp = clean_text(temp_icon.parent.get_text(" ", strip=True))
            weather_match = re.search(r"^\s*(\S+)", raw_temp)
            popup_data["weather"] = weather_match.group(1) if weather_match else ""
            temp_match = re.search(r"(-?\d+(?:[.,]\d+)?)", raw_temp)
            popup_data["temperature"] = temp_match.group(1).replace(",", "") if temp_match else ""
            # popup_data["temperature"] = temp_match.group(1).replace(".", "") if temp_match else ""

        alt_icon = modal_soup.select_one("li .icon-font.altitude")
        if alt_icon and alt_icon.parent:
            raw_alt = clean_text(alt_icon.parent.get_text(" ", strip=True))
            alt_match = re.search(r"(-?\d+(?:[.,]\d+)?)", raw_alt)
            popup_data["altitude"] = alt_match.group(1).replace(",", "") if alt_match else ""
            # popup_data["altitude"] = alt_match.group(1).replace(".", "") if alt_match else ""

        def dms_to_decimal(coord_text):
            """! @brief Convert DMS coordinates text into decimal latitude/longitude.
            @param coord_text Coordinate string potentially containing N/S/E/W values.
            @return Tuple (lat, lon) where values may be None when missing.
            """
            matches = re.findall(
                r"(\d+(?:\.\d+)?)\D+(\d+(?:\.\d+)?)\D+(\d+(?:\.\d+)?)?\D*([NSEW])",
                (coord_text or "").upper(),
            )
            values = {}
            for deg, minute, second, hemi in matches:
                d = float(deg)
                m = float(minute)
                s = float(second) if second else 0.0
                val = d + (m / 60.0) + (s / 3600.0)
                if hemi in ("S", "W"):
                    val = -val
                values[hemi] = val

            lat = values.get("N") if "N" in values else values.get("S")
            lon = values.get("E") if "E" in values else values.get("W")
            return lat, lon

        place_block = modal_soup.select_one(".fpMenuPlacesList")
        if place_block:
            flag = ""
            country = ""
            city = ""
            lat = ""
            lon = ""

            for tag in place_block.select("a.tag"):
                classes = tag.get("class", [])
                label = clean_text(tag.get_text(" ", strip=True).replace("\xa0", " "))
                href = clean_text(tag.get("href", ""))

                if "coordAction" in classes:
                    text_area = tag.select_one("textarea")
                    coord_text = clean_text(text_area.get_text(" ", strip=True)) if text_area else label
                    dms_lat, dms_lon = dms_to_decimal(coord_text)
                    if dms_lat is not None:
                        lat = f"{dms_lat:.6f}"
                    if dms_lon is not None:
                        lon = f"{dms_lon:.6f}"
                    continue

                if href.startswith("/explore/"):
                    city = label
                    bbox = re.search(r"/explore/[^/]+/([\-\d.]+),([\-\d.]+),([\-\d.]+),([\-\d.]+)", href)
                    if bbox and (not lat or not lon):
                        lat_min = float(bbox.group(1))
                        lon_min = float(bbox.group(2))
                        lat_max = float(bbox.group(3))
                        lon_max = float(bbox.group(4))
                        lat = f"{((lat_min + lat_max) / 2.0):.6f}"
                        lon = f"{((lon_min + lon_max) / 2.0):.6f}"
                    continue

                if href.startswith("/") and not href.startswith("/explore/"):
                    flag_img = tag.select_one("img.flag-icon, img.flag-sm")
                    if flag_img:
                        src = clean_text(flag_img.get("src", ""))
                        flag = urljoin(BASE_URL, src) if src else ""

                    country = strip_leading_flag(label)

            if country or city or lat or lon:
                popup_data["places"].append(
                    {
                        "flag": flag,
                        "country": country,
                        "city": city,
                        "latitude": lat,
                        "longitude": lon,
                    }
                )
    except Exception:
        popup_data = {
            "overnights": "",
            "weather": "",
            "temperature": "",
            "altitude": "",
            "places": [],
        }

    try:
        close_btn = modal.first.locator(
            "a.closeBtn, a[aria-label='Close'], button[aria-label='Close'], .closeBtn, .icon-font.close"
        )
        if close_btn.count() > 0:
            close_btn.first.click(timeout=3000)
        else:
            page.keyboard.press("Escape")
    except Exception:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass

    try:
        modal.first.wait_for(state="hidden", timeout=3000)
    except Exception:
        pass

    if (
        not popup_data["overnights"]
        and not popup_data["weather"]
        and not popup_data["temperature"]
        and not popup_data["altitude"]
        and not popup_data["places"]
    ):
        return {}
    return popup_data


def parse_profile(soup):
    """! @brief Parse user profile fields from the profile page HTML.
    @param soup BeautifulSoup object for profile page.
    @return Dictionary containing normalized user fields.
    @exception RuntimeError Raised when expected user container is missing.
    """
    user_box = soup.find("div", class_="userBox")
    if not user_box:
        raise RuntimeError("userBox not found")

    name_el = user_box.select_one(".nameBox h1 a")
    name = clean_text(name_el.get_text()) if name_el else ""

    bio_el = user_box.select_one(".detailBox #clampedBox span")
    bio = clean_text(bio_el.get_text()) if bio_el else ""

    loc_el = user_box.select_one(".detailBox .extras a[href*='explore?q=']")
    location = clean_text(loc_el.get_text()) if loc_el else ""

    web_el = user_box.select_one(".detailBox .extras a.website")
    website = web_el["href"] if web_el and web_el.has_attr("href") else ""

    pic_el = user_box.select_one(".pictureBox .pp img")
    picture = pic_el["src"] if pic_el and pic_el.has_attr("src") else ""
    if picture.startswith("//"):
        picture = "https:" + picture

    return {
        "name": name,
        "bio": bio,
        "location": location,
        "website": website,
        "picture": picture,
    }


def parse_trips(soup, tripid):
    """! @brief Parse trip cards shown on a user profile page.
    @param soup BeautifulSoup object for profile page.
    @param tripid FindPenguins profile identifier used to filter valid trip URLs.
    @return List of trip dictionaries with metadata and companion previews.
    """

    trips = []
    for box in soup.select(".tripList .tripPreviewBox"):
        link_el = box.select_one("a[href*='/trip/']")
        if not link_el:
            continue
        href = link_el.get("href", "")
        trip_url = urljoin(BASE_URL, href)

        path_parts = urlparse(trip_url).path.strip("/").split("/")
        if not path_parts or path_parts[0] != tripid:
            continue
        slug = path_parts[-1]

        title_el = link_el.select_one(".content .title h2")
        title = clean_text(title_el.get_text()) if title_el else ""

        stats = link_el.select(".content .stats li")
        period = clean_text(stats[0].get_text()) if stats else ""
        days_b = stats[1].find("b") if len(stats) > 1 else None
        days = days_b.get_text(strip=True) if days_b else ""
        km = ""
        if len(stats) > 2:
            km_text = clean_text(stats[2].get_text())
            if "kilometer" in km_text.lower():
                km_b = stats[2].find("b")
                km = km_b.get_text(strip=True) if km_b else ""
                # km = km.replace(".", ",")

        is_current = box.select_one(".badge.current") is not None

        companions = []
        for span in box.select(".userIconBar span.item"):
            uid = span.get("data-id", "")
            img = span.find("img")
            if not img:
                continue
            avatar = img.get("src", "")
            if avatar.startswith("//"):
                avatar = "https:" + avatar
            elif avatar.startswith("/"):
                avatar = urljoin(BASE_URL, avatar)
            companions.append({"uid": uid, "name": clean_text(img.get("alt", "")), "avatar": avatar})

        trips.append(
            {
                "slug": slug,
                "title": title,
                "period": period,
                "days": days,
                "km": km,
                "is_current": str(is_current),
                "url": trip_url,
                "companions": companions,
            }
        )
    return trips


def parse_footprints(soup):
    """! @brief Parse footprint identifiers and URLs from a trip page.
    @param soup BeautifulSoup object for a trip page.
    @return List of dictionaries with footprint id and URL.
    """

    footprints = []
    for fp in soup.select("ul.FootprintList li.footprint"):
        fp_id = fp.get("data-id", "")

        link_el = fp.select_one(".title h2.headline a[href]")
        href = link_el.get("href", "") if link_el else ""
        fp_url = urljoin(BASE_URL, href) if href else ""

        footprints.append({"id": fp_id, "url": fp_url})
    return footprints


def parse_trip_insights(page, trip_url, trip_dir, skip=False):
    """! @brief Extract all details from the Insights subpage of a trip.
    @param page Active Playwright page.
    @param trip_url URL of the trip page; insights are at `<trip_url>/insights`.
    @param trip_dir Directory where the page HTML snapshot is saved.
    @return Tuple (insights, companions): a dictionary {"description", "countries", "distance", "transports"} where countries is a list of
        {"name", "flag"},
        transports is a list of {"name", "distance"}, and a list of {"uid", "name", "avatar"}
        dictionaries (both empty when unavailable).
    """
    insights_url = trip_url.rstrip("/") + "/insights"
    snapshot = os.path.join(trip_dir, "insights.html")
    if skip:
        if not os.path.isfile(snapshot):
            raise SnapshotError(f"No saved HTML snapshot for {insights_url} at {snapshot}; scrape the page first")
        print(f"  - Reading saved page [{snapshot}] ...")
        with open(snapshot, encoding="utf-8") as handle:
            page_html = handle.read()
    else:
        print(f"  - Getting page [{insights_url}] ...")
        try:
            response = page.goto(insights_url, wait_until="domcontentloaded", timeout=30000)
            if response is not None and not response.ok:
                return {}, []
            page.wait_for_timeout(1000)
            page_html = page.content()
        except Exception:
            return {}, []

        with open(snapshot, "w", encoding="utf-8") as f:
            f.write(page_html)

    page_soup = BeautifulSoup(page_html, "html.parser")
    insights = {"description": "", "countries": [], "distance": "", "transports": []}

    description_el = page_soup.select_one(".tripInsights .tripInsightsSection p")
    if description_el:
        insights["description"] = extract_expandable_text(description_el)

    def to_km(text):
        """Extract the first number of `text` as a digits-only kilometre string ('' if none)."""
        match = re.search(r"\d[\d.,\s]*", text or "")
        return re.sub(r"[^\d]", "", match.group(0)) if match else ""

    for li in page_soup.select("#countryBubbles li"):
        name = strip_leading_flag(clean_text(li.get_text(" ", strip=True)))
        if not name:
            continue
        img = li.select_one("img")
        src = clean_text(img.get("src", "")) if img else ""
        flag = urljoin(BASE_URL, src) if src else ""
        insights["countries"].append({"name": name, "flag": flag})

    for label_el in page_soup.select(".statsSection .sml"):
        if "kilomet" in label_el.get_text().lower():
            number = label_el.find_previous_sibling(class_="number")
            if number:
                insights["distance"] = to_km(number.get_text())
            break

    for li in page_soup.select(".transportStats li"):
        name = li.select_one(".transport")
        value = li.select_one(".value")
        if name and value and to_km(value.get_text()):
            insights["transports"].append(
                {"name": clean_text(name.get_text()).lower(), "distance": to_km(value.get_text())}
            )

    companions = []
    for li in page_soup.select("#FollowersList li.follower"):
        link = li.select_one("a[href]")
        img = li.select_one(".ppBox img")
        name_el = li.select_one(".name")
        uid = (link.get("href", "") if link else "").strip("/")
        if not uid:
            continue
        avatar = img.get("src", "") if img else ""
        if avatar.startswith("//"):
            avatar = "https:" + avatar
        elif avatar.startswith("/"):
            avatar = urljoin(BASE_URL, avatar)
        name = clean_text(name_el.get_text()) if name_el else clean_text(img.get("alt", "") if img else "")
        companions.append({"uid": uid, "name": name, "avatar": avatar})

    return insights, companions


def parse_trip_image(soup):
    """! @brief Extract the main (cover) image URL of a trip from its trip page.
    @param soup BeautifulSoup object for the trip page.
    @return Absolute image URL, or empty string when missing or when it is the default placeholder.
    """
    title_box = soup.select_one("#tripBox .titleBox")
    style = title_box.get("style", "") if title_box else ""
    match = re.search(r"url\(\s*['\"]?([^'\")]+)", style)
    if not match:
        return ""
    url = match.group(1).strip()
    if "trip_preview" in url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return urljoin(BASE_URL, url)
    return url


def parse_trip(page, session, soup, trip_dir, photos_dir, skip=False):
    """! @brief Parse one trip in detail and collect enriched footprint data.
    @param page Active Playwright page.
    @param session Authenticated requests session used for GPX download.
    @param soup BeautifulSoup object for the trip page.
    @param trip_dir Directory where trip artifacts are stored.
    @param photos_dir Directory where downloaded photos are stored.
    @return List of normalized footprint dictionaries.
    """

    trip_box = soup.select_one("div.tripBox[data-trip-id]")
    if trip_box and not skip:
        trip_internal_id = trip_box.get("data-trip-id", "")
        if trip_internal_id:
            gpx_url = urljoin(BASE_URL, f"/account/trips/{trip_internal_id}/travel-route.gpx")
            gpx_path = os.path.join(trip_dir, os.path.basename(trip_dir) + ".gpx")
            print(f"  - Downloading GPX [{gpx_url}] ...")
            try:
                resp = session.get(gpx_url, headers=HEADERS, timeout=30)
                resp.raise_for_status()
                with open(gpx_path, "wb") as f:
                    f.write(resp.content)
            except Exception as e:
                print(f"  GPX download failed: {e}")

    footprints = []
    for footprint_ref in parse_footprints(soup):
        fp_id = footprint_ref.get("id", "")
        fp_url = footprint_ref.get("url", "")

        if not fp_url:
            continue

        fp_soup = load_page(page, fp_url, trip_dir, skip=skip, footprint_id=fp_id)
        popup_path = snapshot_path(fp_url, trip_dir, "popup.json")
        if skip:
            if os.path.isfile(popup_path):
                try:
                    with open(popup_path, encoding="utf-8") as handle:
                        popup_data = json.load(handle)
                    if not isinstance(popup_data, dict):
                        raise ValueError("expected a JSON object")
                except (OSError, ValueError) as exc:
                    raise SnapshotError(f"Unable to read popup snapshot {popup_path}: {exc}") from exc
            else:
                print(f"  WARNING: no saved popup data for {fp_url}; popup fields are unavailable")
                popup_data = {}
        else:
            popup_data = click_footprint_menu(page)
            with open(popup_path, "w", encoding="utf-8") as handle:
                json.dump(popup_data, handle, ensure_ascii=False)
        fp = fp_soup.select_one(f"li.footprint[data-id='{fp_id}']")
        if not fp:
            fp = fp_soup.select_one("ul.FootprintList li.footprint")
        if not fp:
            continue

        lat, lon = "", ""
        for script in fp_soup.find_all("script"):
            m = re.search(
                r"MapSingleFootprintController\.initMap\(([\d.+-]+),([\d.+-]+)\)",
                script.get_text(),
            )
            if m:
                lat, lon = m.group(1), m.group(2)
                break

        title_el = fp.select_one(".title h1.headline a") or fp.select_one(".title h2.headline a")
        title = clean_text(title_el.get_text()) if title_el else ""

        date = ""
        weather = ""
        date_el = fp.select_one(".title .flag-n-date[content]")
        if date_el:
            date = date_el.get("content", "").strip()
        weather_el = fp.select_one(".title .weather")
        if weather_el:
            weather = clean_text(weather_el.get_text())

        text_el = fp.select_one(".content-container .text:not(.text-private)")
        text = extract_expandable_text(text_el)

        text_private_el = fp.select_one(".content-container .text-private")
        text_private = extract_expandable_text(text_private_el)
        text_private, references = extract_private_references(text_private)

        photos = []
        for anchor in fp.select("a.image.photo[data-url]"):
            img_url = anchor.get("data-url", "")
            if not img_url:
                continue
            if img_url.startswith("//"):
                img_url = "https:" + img_url
            try:
                local_path = download_image(img_url, photos_dir, prefix=f"{fp_id}_")
                photos.append(local_path)
            except Exception as e:
                print(f"Photo download failed: {img_url} -> {e}")

        videos = []
        for anchor in fp.select("a.image.video[data-url]"):
            video_url = anchor.get("data-url", "")
            if not video_url:
                continue
            try:
                videos.append(download_video(video_url, photos_dir, prefix=f"{fp_id}_"))
            except Exception as e:
                print(f"Video download failed: {video_url} -> {e}")

        # Attachments are links to .gpx / .pdf files (href or data-url), anywhere in the footprint.
        attachments = {"gpx": [], "pdf": []}
        for anchor in fp.select("a[href], a[data-url]"):
            for attr in ("data-url", "href"):
                file_url = anchor.get(attr, "")
                ext = os.path.splitext(urlparse(file_url).path)[1].lower().lstrip(".")
                if ext not in attachments:
                    continue
                try:
                    local_path = download_file(file_url, photos_dir, prefix=f"{fp_id}_", default_ext=f".{ext}")
                    if local_path not in attachments[ext]:
                        attachments[ext].append(local_path)
                except Exception as e:
                    print(f"{ext.upper()} download failed: {file_url} -> {e}")
                break

        if popup_data and popup_data.get("weather"):
            weather = popup_data["weather"]

        footprints.append(
            {
                "url": fp_url,
                "title": title,
                "date": date,
                "weather": weather,
                "temperature": popup_data.get("temperature", "") if popup_data else "",
                "altitude": popup_data.get("altitude", "") if popup_data else "",
                "overnights": popup_data.get("overnights", "") if popup_data else "",
                "flag": (
                    popup_data.get("places", [{}])[0].get("flag", "")
                    if popup_data and popup_data.get("places")
                    else ""
                ),
                "country": (
                    popup_data.get("places", [{}])[0].get("country", "")
                    if popup_data and popup_data.get("places")
                    else ""
                ),
                "city": (
                    popup_data.get("places", [{}])[0].get("city", "")
                    if popup_data and popup_data.get("places")
                    else ""
                ),
                "lat": lat,
                "lon": lon,
                "text": text,
                "text-private": text_private,
                "references": references,
                "photos": photos,
                "videos": videos,
                "gpx": attachments["gpx"],
                "pdf": attachments["pdf"],
            }
        )
    gpx_dir = os.path.dirname(trip_dir) if skip else trip_dir
    apply_gpx_coordinates(footprints, os.path.join(gpx_dir, os.path.basename(trip_dir) + ".gpx"))
    apply_day_numbers(footprints)
    return footprints



import os
import re
import shutil
import threading
import time
import traceback
import random
import platform
import requests
from urllib.parse import urljoin, urlparse, quote_plus
from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.webdriver.firefox.service import Service as FireFoxService
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from thefuzz import fuzz
from webdriver_manager.firefox import GeckoDriverManager


GOODREADS_BASE = "https://www.goodreads.com"
_GECKO_LOCK = threading.Lock()
_GECKO_PATH = None


def _geckodriver_path():
    global _GECKO_PATH
    with _GECKO_LOCK:
        if _GECKO_PATH is None:
            _GECKO_PATH = shutil.which("geckodriver") or GeckoDriverManager().install()
        return _GECKO_PATH

_WS = re.compile(r"\s+")
_READERS_ALSO_ENJOYED = re.compile(r"readers\s+also\s+enjoyed", re.I)
_COUNT = re.compile(r"(\d+(?:\.\d+)?)\s*(million|thousand|billion|k|m|b)?\b", re.I)
_UNITS = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "b": 1e9, "billion": 1e9}


def _clean(text):
    """Collapse runs of whitespace ('Dan    Brown' -> 'Dan Brown')."""
    return _WS.sub(" ", text or "").strip()


def _fmt_exc(e):
    """'TimeoutException: message (at _scrapers.py:312)' - Selenium messages are often empty or multi-line, and the
    plain str(e) says nothing about where it happened."""
    text = str(e).strip()
    lines = [] if text in ("", "None", "Message: None") else text.splitlines()
    detail = lines[0][:200] if lines else "(no message)"
    frames = traceback.extract_tb(e.__traceback__)
    where = f" (at {os.path.basename(frames[-1].filename)}:{frames[-1].lineno})" if frames else ""
    return f"{type(e).__name__}: {detail}{where}"


def _parse_count(text):
    """'4m' -> 4000000, '46.6k' -> 46600, '1,234' -> 1234, '4 million ratings' -> 4000000, junk -> None."""
    match = _COUNT.search(_clean(text).replace(",", ""))
    if not match:
        return None
    return int(float(match.group(1)) * _UNITS.get((match.group(2) or "").lower(), 1))


def _parse_float(text):
    match = re.search(r"\d+(?:\.\d+)?", text or "")
    return float(match.group(0)) if match else None


def _find_readers_also_enjoyed(soup):
    """Locate the carousel root. The heading is split across tags ('Readers <span>also</span> enjoyed'), so it has to be
    matched on text, never on raw HTML."""
    for section in soup.select("section.Carousel, [data-testid='carousel']"):
        heading = section.select_one("[data-testid='header'], h2, h3")
        if heading and _READERS_ALSO_ENJOYED.search(_clean(heading.get_text(" "))):
            return section
    slot = soup.select_one("[data-csa-c-slot-id$='enjoyed']") 
    if slot:
        return slot
    return soup.select_one(".BookPage__relatedTopContent")


def carousel_headings(html):
    """Headings of every carousel on the page - handy in failure logs to see what *did* load."""
    soup = BeautifulSoup(html, "html.parser")
    headings = []
    for section in soup.select("section.Carousel, [data-testid='carousel']"):
        heading = section.select_one("[data-testid='header'], h2, h3")
        headings.append(_clean(heading.get_text(" ")) if heading else "?")
    return headings


def parse_readers_also_enjoyed(html):
    """Return every card of the 'Readers also enjoyed' carousel found in `html`, off-screen slides included."""
    soup = BeautifulSoup(html, "html.parser")
    root = _find_readers_also_enjoyed(soup)
    if root is None:
        return []

    books = []
    for card in root.select("[data-testid='book-card'], .BookCard"):
        link_el = card.select_one("a.BookCard__stretchedLink, a[href*='/book/show/']")
        title_el = card.select_one("[data-testid='title'], .BookCard__title")
        title = _clean(title_el.get_text(" ")) if title_el else ""
        if not title and link_el:
            title = _clean(link_el.get("aria-label", ""))

        author_el = card.select_one("[data-testid='author'], .BookCard__authorName")
        author = _clean(author_el.get_text(" ")) if author_el else ""
        if not author and author_el is not None:
            author = re.sub(r"^by\s+", "", _clean(author_el.get("aria-label", "")), flags=re.I)

        avg_el = card.select_one(".AverageRating")
        label = avg_el.get("aria-label", "") if avg_el else ""

        rating_el = card.select_one("[data-testid='ratingValue']")
        rating_text = _clean(rating_el.get_text(" ")) if rating_el else ""
        if not rating_text:
            rating_text = (re.match(r"\s*(\d+(?:\.\d+)?)\s*stars?", label) or [None, ""])[1]

        votes_el = card.select_one("[data-testid='ratingsCount']")
        votes_text = _clean(votes_el.get_text(" ")) if votes_el else ""
        if not votes_text and "," in label:
            votes_text = _clean(label.split(",", 1)[1])

        image = ""
        img = card.select_one("img")
        if img:
            image = img.get("src") or ""
            if not image or image.startswith("data:"):
                srcset = img.get("srcset") or ""
                image = srcset.split(",")[0].strip().split(" ")[0] if srcset else ""
            if image.startswith("data:"):
                image = ""

        books.append({
            "title": title,
            "author": author,
            "rating": _parse_float(rating_text),
            "rating_text": rating_text,
            "votes": _parse_count(votes_text),
            "votes_text": votes_text,
            "url": urljoin(GOODREADS_BASE, link_el["href"]) if link_el and link_el.get("href") else "",
            "image": image,
        })
    return books


_JS_COUNT_AND_SCROLL = """
const n = document.querySelectorAll(
    "section.Carousel [data-testid='book-card'], .BookPage__relatedTopContent .BookCard").length;
if (n === 0) {
    const target = document.querySelector('.BookPage__relatedTopContent');
    if (target) { target.scrollIntoView({block: 'center'}); }
    else { window.scrollBy(0, Math.max(400, window.innerHeight * 0.8)); }
}
return n;
"""

_JS_DISMISS_OVERLAY = """
const overlay = document.querySelector('.Overlay__window, .Overlay');
if (!overlay) { return false; }
const btn = overlay.querySelector("[aria-label*='ismiss' i], [aria-label*='lose' i], .modal__close, img[alt='Dismiss']");
if (btn) { try { btn.click(); } catch (e) {} }
const root = overlay.closest('.Overlay') || overlay;
if (root.isConnected) { root.remove(); }
document.body.style.overflow = '';
document.body.style.position = '';
return true;
"""


class Goodreads_Scraper:
    def __init__(self, logger, stop_event, minimum_rating, minimum_votes, goodreads_wait_delay):
        self.diagnostic_logger = logger
        self.stop_event = stop_event
        self.minimum_rating = minimum_rating
        self.minimum_votes = minimum_votes
        self.goodreads_wait_delay = goodreads_wait_delay
        self.user_agents = [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/111.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/111.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/109.0.0.0 Safari/537.36",
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/111.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/111.0.0.0 Safari/537.36 Edg/111.0.1661.62",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/90.0.4430.93 Safari/537.36",
        ]
        self.firefox_headless = True
        self.debug_dir = os.environ.get("goodreads_debug_dir", "").strip()
        self.diagnostic_logger.info(
            f"Goodreads scraper config: min_rating={minimum_rating!r} min_votes={minimum_votes!r} "
            f"wait_delay={goodreads_wait_delay!r} debug_dir={self.debug_dir or 'off'}"
        )

    def _log(self, query, message, level="info"):
        getattr(self.diagnostic_logger, level)(f"[Goodreads] {query!r}: {message}")
    def get_firexfox_driver(self):
        firefox_options = webdriver.FirefoxOptions()
        firefox_options.add_argument("--headless")
        firefox_options.add_argument("--width=1280")
        firefox_options.add_argument("--height=768")
        firefox_options.add_argument(f"--user-agent={random.choice(self.user_agents)}")
        firefox_options.set_preference("permissions.default.image", 2)
        firefox_options.set_preference("browser.cache.disk.enable", False)
        firefox_options.set_preference("browser.cache.memory.enable", False)
        if "linux" in platform.platform().lower():
            return webdriver.Firefox(options=firefox_options, service=FireFoxService(_geckodriver_path()))
        return webdriver.Firefox(options=firefox_options)

    def _dismiss_overlay(self, driver):
        try:
            if driver.execute_script(_JS_DISMISS_OVERLAY):
                self.diagnostic_logger.info("Overlay displayed on book page, dismissed it")
        except Exception as e:
            self.diagnostic_logger.info(f"Overlay check skipped: {e}")

    def _wait_for_recommendations(self, driver, query=""):
        """Scroll to trigger the lazy-loaded carousel and return the page HTML once its cards are stable, else None."""
        try:
            timeout = float(self.goodreads_wait_delay)
        except (TypeError, ValueError):
            timeout = 12.5
        started = time.monotonic()
        deadline = started + timeout
        last_count = -1
        script_error_logged = False
        while time.monotonic() < deadline:
            if self.stop_event.is_set():
                return None
            try:
                count = driver.execute_script(_JS_COUNT_AND_SCROLL)
            except Exception as e:
                count = 0
                if not script_error_logged:
                    script_error_logged = True
                    self._log(query, f"page script failed while polling for the carousel: {_fmt_exc(e)}", "warning")
            if count and count == last_count:
                html = driver.page_source
                if parse_readers_also_enjoyed(html):
                    self._log(query, f"carousel ready after {time.monotonic() - started:.1f}s ({count} cards)")
                    return html
            last_count = count
            if self.stop_event.wait(0.5):
                return None
        self._log(query, f"gave up waiting after {timeout:.1f}s (most cards seen at once: {max(last_count, 0)})", "warning")
        return None

    def _report_failure(self, driver, query, reason, html=None):
        """Log what the browser actually saw and, if goodreads_debug_dir is set, save it for offline inspection."""
        try:
            html = html if html is not None else driver.page_source
            probe = f"{driver.title} {driver.current_url} {html[:5000]}".lower()
            if any(w in probe for w in ("sign_in", "sign in", "signin")):
                hint = "redirected to / showing a sign-in page"
            elif any(w in probe for w in ("captcha", "robot", "just a moment", "access denied", "forbidden", "blocked")):
                hint = "looks like a bot-check / block page"
            elif len(html) < 20000:
                hint = "page is very small - probably an error or block page"
            else:
                hint = "normal-looking Goodreads page, but the carousel is missing"
            self._log(
                query,
                f"{reason} | likely cause: {hint} | title={driver.title!r} url={driver.current_url!r} "
                f"html_bytes={len(html)} carousels={carousel_headings(html)}",
                "error",
            )
            if self.debug_dir:
                os.makedirs(self.debug_dir, exist_ok=True)
                slug = re.sub(r"[^A-Za-z0-9]+", "_", query)[:60].strip("_") or "query"
                base = os.path.join(self.debug_dir, f"goodreads_debug_{slug}")
                with open(base + ".html", "w", encoding="utf-8") as f:
                    f.write(html)
                driver.save_screenshot(base + ".png")
                self.diagnostic_logger.error(f"Saved debug page to {base}.html / .png")
        except Exception as e:
            self.diagnostic_logger.warning(f"Could not record debug info: {e}")

    def goodreads_recommendations(self, query):
        similar_books = []
        book_link = None
        driver = None
        started = time.monotonic()
        stage = "autocomplete"
        outcome = "ok"
        try:
            expected_author, expected_title = "", query
            if " - " in query:
                expected_author, expected_title = query.split(" - ", 1)
            normalize = lambda value: " ".join((value or "").casefold().replace("’", "'").replace("–", "-").split())
            self._log(query, "step 1/4: looking the book up via Goodreads autocomplete")
            try:
                response = requests.get(
                    "https://www.goodreads.com/book/auto_complete",
                    params={"format": "json", "q": query},
                    headers={
                        "User-Agent": random.choice(self.user_agents),
                        "Accept": "application/json, text/javascript, */*; q=0.01",
                        "X-Requested-With": "XMLHttpRequest",
                    },
                    timeout=12,
                )
                response.raise_for_status()
                suggestions = response.json()
                self._log(query, f"autocomplete HTTP {response.status_code}, "
                                 f"{len(suggestions) if isinstance(suggestions, list) else type(suggestions).__name__} suggestions")
                best = None
                best_score = -1
                if isinstance(suggestions, list):
                    for suggestion in suggestions:
                        title = suggestion.get("bookTitleBare") or suggestion.get("title") or ""
                        author_data = suggestion.get("author") or {}
                        author = author_data.get("name", "") if isinstance(author_data, dict) else str(author_data)
                        title_score = max(
                            fuzz.ratio(normalize(expected_title), normalize(title)),
                            fuzz.partial_ratio(normalize(expected_title), normalize(title)),
                            fuzz.token_set_ratio(normalize(expected_title), normalize(title)),
                        )
                        author_score = max(
                            fuzz.ratio(normalize(expected_author), normalize(author)),
                            fuzz.token_set_ratio(normalize(expected_author), normalize(author)),
                        ) if expected_author and author else 0
                        score = title_score + (author_score * 0.35 if expected_author and author else 0)
                        if score > best_score:
                            best, best_score = (suggestion, title_score, author_score), score
                if best:
                    suggestion, title_score, author_score = best
                    suggestion_author = suggestion.get("author") or {}
                    suggestion_author_name = suggestion_author.get("name", "") if isinstance(suggestion_author, dict) else str(suggestion_author)
                    if title_score >= 75 and (not expected_author or not suggestion_author_name or author_score >= 60):
                        book_url = suggestion.get("bookUrl") or ""
                        if book_url:
                            book_link = book_url if book_url.startswith("http") else f"https://www.goodreads.com{book_url}"
                            self.diagnostic_logger.info(
                                f"Autocomplete matched {suggestion.get('title')} by {suggestion_author_name} "
                                f"(title {title_score}% / author {author_score}%) for {query}"
                            )
                if not book_link:
                    self.diagnostic_logger.info(f"Goodreads autocomplete found no confident match for {query}; trying search page")
            except Exception as e:
                self.diagnostic_logger.warning(f"Goodreads autocomplete unavailable for {query}: {_fmt_exc(e)}; trying search page")

            try:
                if self.stop_event.is_set():
                    self.diagnostic_logger.info("Stop request detected, exiting...")
                    return []
                stage = "starting the browser"
                self._log(query, "step 2/4: starting the browser")
                driver = self.get_firexfox_driver()
                if not book_link:
                    stage = "loading the search page"
                    url = f"https://www.goodreads.com/search?q={quote_plus(query)}&search_type=books&page=1"
                    self._log(query, f"step 2/4: no autocomplete match, loading search page {url}")
                    driver.get(url)

            except Exception as e:
                outcome = f"failed while {stage}: {_fmt_exc(e)}"
                self._log(query, outcome, "error")
                raise Exception(f"Failed while {stage}")

            overlay = None
            if not book_link:
                try:
                    wait = WebDriverWait(driver, self.goodreads_wait_delay)
                    self.diagnostic_logger.info("Waiting to see if Overlay is displayed...")
                    overlay = wait.until(lambda d: self.stop_event.is_set() or EC.visibility_of_element_located((By.CLASS_NAME, "Overlay__window"))(d))
                    if self.stop_event.is_set():
                        self.diagnostic_logger.info("Stop request detected, exiting...")
                        return []
                except Exception:
                    self.diagnostic_logger.info("No Overlay displayed, continuing...")

            try:
                if self.stop_event.is_set():
                    self.diagnostic_logger.info("Stop request detected, exiting...")
                    return []
                if overlay and not book_link:
                    self.diagnostic_logger.info(f"Overlay displayed on search, attempting to close it...")
                    close_div = overlay.find_element(By.CLASS_NAME, "modal__close")
                    close_button = close_div.find_element(By.CSS_SELECTOR, "img[alt='Dismiss']")
                    close_button.click()

            except Exception as e:
                self.diagnostic_logger.error(f"Failed to close overlay: {_fmt_exc(e)}")
                self.diagnostic_logger.info(f"Trying to continue")

            try:
                if not book_link:

                    stage = "reading the search results"
                    driver.find_element(By.TAG_NAME, "body").send_keys(Keys.PAGE_DOWN)
                    rows = driver.find_elements(
                        By.CSS_SELECTOR,
                        "tr[itemscope][itemtype*='schema.org/Book'], tr[itemscope]"
                    )
                    candidates = []
                    for row in rows:
                        links = row.find_elements(By.CSS_SELECTOR, "a[href*='/book/show/']")
                        if links:
                            candidates.append((row, links[0]))

                    if not candidates:
                        links = driver.find_elements(
                            By.CSS_SELECTOR,
                            "a[href*='/book/show/'], a.BookCard__stretchedLink"
                        )
                        for link in links:
                            try:
                                row = link.find_element(By.XPATH, "./ancestor::tr[1]")
                            except Exception:
                                try:
                                    row = link.find_element(By.XPATH, "./ancestor::*[contains(@class,'BookCard')][1]")
                                except Exception:
                                    row = link
                            candidates.append((row, link))

                    self._log(query, f"search page: {len(candidates)} candidate links, title={driver.title!r}")
                    for card, link in candidates:
                        if self.stop_event.is_set():
                            return []
                        href = link.get_attribute("href") or ""
                        if "/book/show/" not in href:
                            continue
                        title = ""
                        author = ""
                        for selector in (
                            "span[itemprop='name']", "[data-testid='title']",
                            ".BookCard__title", "a.bookTitle", "a[href*='/book/show/']"
                        ):
                            found = card.find_elements(By.CSS_SELECTOR, selector)
                            if found:
                                title = (found[0].text or found[0].get_attribute("aria-label") or "").strip()
                                if title:
                                    break
                        for selector in (
                            ".authorName", "[data-testid='author']",
                            ".BookCard__authorName", "span[itemprop='author']"
                        ):
                            found = card.find_elements(By.CSS_SELECTOR, selector)
                            if found:
                                author = found[0].text.strip()
                                if author:
                                    break
                        if not title:
                            title = (link.get_attribute("aria-label") or link.text or "").strip()
                        if not title:
                            continue

                        title_score = max(
                            fuzz.ratio(normalize(expected_title), normalize(title)),
                            fuzz.partial_ratio(normalize(expected_title), normalize(title)),
                            fuzz.token_set_ratio(normalize(expected_title), normalize(title)),
                        )
                        author_score = max(
                            fuzz.ratio(normalize(expected_author), normalize(author)),
                            fuzz.token_set_ratio(normalize(expected_author), normalize(author)),
                        ) if expected_author and author else 0
                        matched = title_score >= 78 and (
                            not expected_author or not author or author_score >= 65
                        )
                        if matched:
                            book_link = href if href.startswith("http") else f"https://www.goodreads.com{href}"
                            self.diagnostic_logger.info(
                                f"Found: {title} by {author} (title {title_score}% / author {author_score}%) for {query}"
                            )
                            break
                    if not book_link:
                        self.diagnostic_logger.info(f"No matching book found for {query}")
            except Exception as e:
                self.diagnostic_logger.error(f"Error trying to get Goodreads search result link: {_fmt_exc(e)}")

            try:
                if not book_link:
                    raise Exception(f"Could not Find a link for book: {query}")
                if not all([urlparse(book_link).scheme, urlparse(book_link).netloc]):
                    raise Exception(f"Invalid URL: {book_link}")

                stage = "opening the book page"
                self._log(query, f"step 3/4: opening {book_link}")
                driver.get(book_link)
                self._log(query, f"book page loaded: title={driver.title!r} url={driver.current_url!r}")
                self._dismiss_overlay(driver)

                stage = "waiting for the 'Readers also enjoyed' carousel"
                self._log(query, "step 4/4: waiting for the 'Readers also enjoyed' carousel")
                html = self._wait_for_recommendations(driver, query)
                if self.stop_event.is_set():
                    self.diagnostic_logger.info("Stop request detected, exiting...")
                    return []
                if html is None:
                    self._report_failure(driver, query, "No 'Readers also enjoyed' cards appeared")
                    raise Exception("No Valid Carousel")

                stage = "parsing the recommendations"
                parsed = parse_readers_also_enjoyed(html)
                seen = set()
                skipped = filtered = low_rating = low_votes = 0
                for item in parsed:
                    try:
                        title, author = item["title"], item["author"]
                        if not title or not author or title.casefold() in seen:
                            skipped += 1
                            continue
                        seen.add(title.casefold())

                        rating_ok = (item["rating"] or 0) > self.minimum_rating
                        votes_ok = (item["votes"] or 0) > self.minimum_votes
                        low_rating += not rating_ok
                        low_votes += not votes_ok
                        if rating_ok and votes_ok:
                            similar_books.append({
                                "Name": title,
                                "Author": author,
                                "Rating": f"Rating: {item['rating_text']}",
                                "Votes": f"Votes: {item['votes_text']}",
                                "Overview": "",
                                "Image_Link": item["image"],
                                "Base_Book": query,
                                "Status": "",
                                "Page_Count": "",
                                "Published_Date": "",
                            })
                        else:
                            filtered += 1
                    except Exception as e:
                        self._log(query, f"could not process card {item.get('title')!r}: {_fmt_exc(e)}", "error")
                self._log(
                    query,
                    f"parsed {len(parsed)} cards: kept {len(similar_books)}, filtered out {filtered} "
                    f"(rating <= {self.minimum_rating}: {low_rating}, votes <= {self.minimum_votes}: {low_votes}), "
                    f"skipped {skipped} (missing title/author or duplicate)",
                )

            except Exception as e:
                outcome = f"failed while {stage}: {_fmt_exc(e)}"  

        except Exception as e:
            if outcome == "ok":
                outcome = f"failed while {stage}: {_fmt_exc(e)}"
            self.diagnostic_logger.error(f"Failed to get similar books: {_fmt_exc(e)}")

        finally:
            if self.stop_event.is_set():
                outcome = "stopped before finishing"
            level = "error" if outcome != "ok" else ("info" if similar_books else "warning")
            self._log(query, f"RESULT: {len(similar_books)} books in {time.monotonic() - started:.1f}s | outcome: {outcome}", level)
            self.diagnostic_logger.info(f"Discovered {len(similar_books)} potential books")
            if driver:
                try:
                    driver.quit()
                except Exception as e:
                    self._log(query, f"could not close the browser cleanly: {_fmt_exc(e)}", "warning")
            return similar_books

import random
import platform
from urllib.parse import urlparse
from selenium import webdriver
from selenium.webdriver.firefox.service import Service as FireFoxService
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from thefuzz import fuzz
from webdriver_manager.firefox import GeckoDriverManager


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
            return webdriver.Firefox(options=firefox_options, service=FireFoxService(GeckoDriverManager().install()))
        return webdriver.Firefox(options=firefox_options)

    def goodreads_recommendations(self, query):
        similar_books = []
        book_link = None
        driver = None
        try:
            try:
                if self.stop_event.is_set():
                    self.diagnostic_logger.info("Stop request detected, exiting...")
                    return []
                self.diagnostic_logger.error(f"Creating New Driver...")
                driver = self.get_firexfox_driver()
                url = f"https://www.goodreads.com/search?q={query.replace(' ', '+')}"
                driver.get(url)

            except Exception as e:
                self.diagnostic_logger.error(f"Failed to create driver: {str(e)}")
                raise Exception("Failed to create driver...")

            try:
                wait = WebDriverWait(driver, self.goodreads_wait_delay)
                self.diagnostic_logger.info(f"Waiting to see if Overlay is displayed...")
                overlay = wait.until(lambda driver: self.stop_event.is_set() or EC.visibility_of_element_located((By.CLASS_NAME, "Overlay__window"))(driver))
                if self.stop_event.is_set():
                    self.diagnostic_logger.info("Stop request detected, exiting...")
                    return []

            except Exception as e:
                self.diagnostic_logger.info(f"No Overlay displayed, continuing...")
                overlay = None

            try:
                if self.stop_event.is_set():
                    self.diagnostic_logger.info("Stop request detected, exiting...")
                    return []
                if overlay:
                    self.diagnostic_logger.info(f"Overlay displayed on search, attempting to close it...")
                    close_div = overlay.find_element(By.CLASS_NAME, "modal__close")
                    close_button = close_div.find_element(By.CSS_SELECTOR, "img[alt='Dismiss']")
                    close_button.click()

            except Exception as e:
                self.diagnostic_logger.error(f"Failed to close overlay: {str(e)}")
                self.diagnostic_logger.info(f"Trying to continue")

            try:
                driver.find_element(By.TAG_NAME, "body").send_keys(Keys.PAGE_DOWN)
                candidates = driver.find_elements(
                    By.CSS_SELECTOR,
                    "a.BookCard__stretchedLink[href*='/book/show/'], "
                    "a.bookTitle[href*='/book/show/'], "
                    "tr a[href*='/book/show/']"
                )
                for link in candidates:
                    if self.stop_event.is_set():
                        return []
                    href = link.get_attribute("href")
                    card = link.find_element(By.XPATH, "./ancestor::*[contains(@class,'BookCard')][1]") if "BookCard" in (link.get_attribute("class") or "") else None
                    if card is None:
                        try:
                            card = link.find_element(By.XPATH, "./ancestor::tr[1]")
                        except Exception:
                            card = link
                    title = ""
                    author = ""
                    for selector in ("[data-testid='title']", ".BookCard__title", "span[itemprop='name']"):
                        found = card.find_elements(By.CSS_SELECTOR, selector)
                        if found:
                            title = found[0].text.strip()
                            if title:
                                break
                    for selector in ("[data-testid='author']", ".BookCard__authorName", "span[itemprop='author']"):
                        found = card.find_elements(By.CSS_SELECTOR, selector)
                        if found:
                            author = found[0].text.strip()
                            if author:
                                break
                    if not title:
                        title = (link.get_attribute("aria-label") or link.text or "").strip()
                    candidate = f"{author} - {title}" if author else title
                    match_ratio = fuzz.ratio(candidate.lower(), query.lower())
                    if title and (match_ratio > 90 or query.lower() in candidate.lower()):
                        book_link = href
                        self.diagnostic_logger.info(
                            f"Found: {title} by {author} as {match_ratio}% match for {query}"
                        )
                        break
                if not book_link:
                    self.diagnostic_logger.info(f"No matching book found for {query}")
            except Exception as e:
                self.diagnostic_logger.error(f"Error trying to get Goodreads search result link: {str(e)}")

            try:
                if not book_link:
                    raise Exception(f"Could not Find a link for book: {query}")
                if not all([urlparse(book_link).scheme, urlparse(book_link).netloc]):
                    raise Exception(f"Invalid URL: {book_link}")

                driver.get(book_link)
                try:
                    wait = WebDriverWait(driver, self.goodreads_wait_delay)
                    self.diagnostic_logger.info(f"Waiting to see if Overlay is displayed...")
                    overlay = wait.until(lambda driver: self.stop_event.is_set() or EC.visibility_of_element_located((By.CLASS_NAME, "Overlay__window"))(driver))

                    if self.stop_event.is_set():
                        self.diagnostic_logger.info("Stop request detected, exiting...")
                        return []
                except Exception as e:
                    self.diagnostic_logger.info(f"No Overlay displayed, continuing...")
                    overlay = None

                if overlay:
                    try:
                        self.diagnostic_logger.info(f"Overlay displayed on book link, attempting to close it...")
                        overlay.click()
                        close_button = overlay.find_element(By.CLASS_NAME, "Button__container")
                        close_button.click()
                    except Exception as e:
                        self.diagnostic_logger.error(f"Failed to close overlay: {str(e)}")
                        self.diagnostic_logger.info(f"Attempting to Continue")

                try:
                    if self.stop_event.is_set():
                        return []
                    related = driver.find_elements(
                        By.CSS_SELECTOR,
                        ".BookPage__relatedTopContent, .Carousel__itemsArea, "
                        "[class*='relatedTopContent']"
                    )
                    if related:
                        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", related[0])
                    wait = WebDriverWait(driver, self.goodreads_wait_delay)
                    wait.until(lambda d: self.stop_event.is_set() or bool(
                        d.find_elements(By.CSS_SELECTOR,
                            ".BookPage__relatedTopContent .BookCard a[href*='/book/show/'], "
                            ".BookPage__relatedTopContent .CarouselGroup__item a[href*='/book/show/'], "
                            ".Carousel__itemsArea a[href*='/book/show/']")
                    ))
                except Exception as e:
                    self.diagnostic_logger.error(f"Failed waiting for Goodreads recommendations: {str(e)}")
                    raise Exception("No Valid Carousel")

                if self.stop_event.is_set():
                    return []

                book_cards = driver.find_elements(
                    By.CSS_SELECTOR,
                    ".BookPage__relatedTopContent .BookCard, "
                    ".BookPage__relatedTopContent .CarouselGroup__item, "
                    ".Carousel__itemsArea .BookCard, "
                    ".CarouselGroup__item .BookCard"
                )
                seen = set()
                for card in book_cards:
                    try:
                        if self.stop_event.is_set():
                            return []
                        title_nodes = card.find_elements(By.CSS_SELECTOR,
                            "[data-testid='title'], .BookCard__title, a[href*='/book/show/']")
                        author_nodes = card.find_elements(By.CSS_SELECTOR,
                            "[data-testid='author'], .BookCard__authorName, [class*='authorName']")
                        rating_nodes = card.find_elements(By.CSS_SELECTOR,
                            ".AverageRating__ratingValue, [data-testid='ratingValue'], [class*='ratingValue']")
                        vote_nodes = card.find_elements(By.CSS_SELECTOR,
                            "[data-testid='ratingsCount'], .AverageRating__ratingsCount")
                        image_nodes = card.find_elements(By.CSS_SELECTOR, "img.ResponsiveImage, img")
                        title = title_nodes[0].text.strip() if title_nodes else ""
                        author = author_nodes[0].text.strip() if author_nodes else ""
                        rating = rating_nodes[0].text.strip() if rating_nodes else ""
                        votes = vote_nodes[0].text.strip() if vote_nodes else ""
                        image_url = image_nodes[0].get_attribute("src") if image_nodes else ""
                        if not title or not author or title.casefold() in seen:
                            continue
                        seen.add(title.casefold())

                        vote_text = votes.lower().replace(",", "").strip()
                        multiplier = 1
                        if vote_text.endswith("m"):
                            multiplier, vote_text = 1_000_000, vote_text[:-1]
                        elif vote_text.endswith("k"):
                            multiplier, vote_text = 1_000, vote_text[:-1]
                        try:
                            vote_count = int(float(vote_text or 0) * multiplier)
                            ratings_value = float(rating or 0)
                        except ValueError:
                            continue

                        if ratings_value > self.minimum_rating and vote_count > self.minimum_votes:
                            similar_books.append({
                                "Name": title,
                                "Author": author,
                                "Rating": f"Rating: {rating}",
                                "Votes": f"Votes: {votes}",
                                "Overview": "",
                                "Image_Link": image_url or "",
                                "Base_Book": query,
                                "Status": "",
                                "Page_Count": "",
                                "Published_Date": "",
                            })
                    except Exception as e:
                        self.diagnostic_logger.error(f"Failed to parse Goodreads recommendation card: {str(e)}")

            except Exception as e:
                self.diagnostic_logger.error(f"Error extracting data: {str(e)}")

        except Exception as e:
            self.diagnostic_logger.error(f"Failed to get similar books: {str(e)}")

        finally:
            self.diagnostic_logger.info(f"Discovered {len(similar_books)} potential books")
            if driver:
                driver.quit()
            return similar_books

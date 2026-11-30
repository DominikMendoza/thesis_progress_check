import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

PRONABEC_HOME_URL = "https://mitramite.pronabec.gob.pe/"
PENDING_STATUS = "POR ATENDER"
LIMA_TIMEZONE = timezone(timedelta(hours=-5))
HEARTBEAT_INTERVAL = timedelta(days=3)
# GitHub can start a scheduled run late, so a run near the 3-day mark can come a few hours early.
SCHEDULE_DELAY_TOLERANCE = timedelta(hours=6)
MAX_CAPTURE_ATTEMPTS = 3
PAGE_TIMEOUT_MS = 60000
POPUP_TIMEOUT_MS = 10000
STATE_FILE = Path(".state/route_state.json")
ROUTE_SCREENSHOT_FILE = Path("pronabec_route.png")
FAILURE_SCREENSHOT_FILE = Path("pronabec_failure.png")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("pronabec_route_check")


def capture_route(expediente, password):
    """Logs in with the expediente, saves the route screenshot and returns its steps and normalized text."""
    logger.info("Opening the PRONABEC route for expediente %s", expediente)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1920, "height": 1080}, locale="es-PE")
            try:
                page.goto(PRONABEC_HOME_URL, timeout=PAGE_TIMEOUT_MS, wait_until="networkidle")
                close_welcome_popup(page)
                page.fill("#num_expediente", expediente)
                page.fill("#contrasenia", password)
                page.press("#contrasenia", "Enter")
                route_card = page.locator(".resultado .div_card")
                route_card.locator("p.accion").first.wait_for(timeout=PAGE_TIMEOUT_MS)
                route_card.screenshot(path=ROUTE_SCREENSHOT_FILE)
                route_steps = route_card.locator(".tree li > a").evaluate_all(
                    """anchors => anchors.map(anchor => ({
                        office: anchor.querySelector("strong")?.innerText.trim() ?? "",
                        status: anchor.querySelector("p.accion")?.innerText.trim() ?? ""
                    }))"""
                )
                route_text = " ".join(route_card.inner_text().split())
            except PlaywrightError:
                page.screenshot(path=FAILURE_SCREENSHOT_FILE, full_page=True)
                raise
        finally:
            browser.close()
    return route_steps, route_text


def close_welcome_popup(page):
    """The popup keeps the keyboard focus, so the form ignores the Enter key while it is open."""
    try:
        page.locator(".mfp-close").click(timeout=POPUP_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        logger.warning("The PRONABEC welcome popup did not show up, continuing with the login")


def capture_route_with_retries(expediente, password):
    for attempt in range(1, MAX_CAPTURE_ATTEMPTS + 1):
        try:
            return capture_route(expediente, password)
        except PlaywrightError as error:
            if attempt == MAX_CAPTURE_ATTEMPTS:
                raise
            logger.warning("Route capture for expediente %s failed on attempt %s, trying again: %s", expediente, attempt, first_line(error))


def load_previous_state():
    if not STATE_FILE.exists():
        logger.info("No previous state found in %s, this run starts the monitoring", STATE_FILE)
        return None
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def save_state(route_text, last_notification_at):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state = {"route_text": route_text, "last_notification_at": last_notification_at.isoformat()}
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def choose_headline(previous_state, route_text, is_pending, checked_at):
    """Returns None when this run must not send a message."""
    if previous_state is None:
        return "🔎 Empezó el monitoreo del trámite"
    if route_text != previous_state["route_text"]:
        return "🔔 Hubo un cambio en la ruta del trámite" if is_pending else "✅ El trámite ya no está POR ATENDER"
    time_since_last_notification = checked_at - datetime.fromisoformat(previous_state["last_notification_at"])
    if time_since_last_notification < HEARTBEAT_INTERVAL - SCHEDULE_DELAY_TOLERANCE:
        return None
    if is_pending:
        return "⏳ Se sigue revisando, sin cambios en los últimos 3 días"
    return "✅ El trámite sigue sin pasos POR ATENDER, sin cambios en los últimos 3 días"


def build_caption(headline, route_steps, expediente, checked_at):
    last_step = route_steps[-1]
    lima_time = checked_at.astimezone(LIMA_TIMEZONE).strftime("%d/%m/%Y %H:%M")
    return f"{headline}\nÚltimo paso: {last_step['office']}, {last_step['status']}\nExpediente {expediente} · {lima_time} hora de Lima"


def send_telegram_photo(image_path, caption):
    logger.info("Sending the route screenshot %s to Telegram", image_path)
    with open(image_path, "rb") as photo:
        response = requests.post(
            f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/sendPhoto",
            data={"chat_id": os.environ["TELEGRAM_CHAT_ID"], "caption": caption},
            files={"photo": photo},
            timeout=60,
        )
    if not response.ok:
        raise RuntimeError(f"Telegram rejected the photo with status {response.status_code}: {response.text}")


def send_telegram_message(text):
    logger.info("Sending a text message to Telegram")
    response = requests.post(
        f"https://api.telegram.org/bot{os.environ['TELEGRAM_TOKEN']}/sendMessage",
        data={"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text},
        timeout=60,
    )
    if not response.ok:
        raise RuntimeError(f"Telegram rejected the message with status {response.status_code}: {response.text}")


def first_line(error):
    return str(error).strip().splitlines()[0]


def run_route_check():
    expediente = os.environ["PRONABEC_EXPEDIENTE"]
    logger.info("Starting the PRONABEC route check for expediente %s", expediente)
    previous_state = load_previous_state()
    checked_at = datetime.now(timezone.utc)

    try:
        route_steps, route_text = capture_route_with_retries(expediente, os.environ["PRONABEC_PASSWORD"])
    except PlaywrightError as error:
        logger.error("Route capture for expediente %s failed after %s attempts: %s", expediente, MAX_CAPTURE_ATTEMPTS, first_line(error))
        send_telegram_message(f"⚠️ No se pudo revisar el trámite {expediente}: {first_line(error)}")
        raise

    is_pending = any(step["status"].upper() == PENDING_STATUS for step in route_steps)
    logger.info("Route for expediente %s has %s steps and pending is %s", expediente, len(route_steps), is_pending)

    headline = choose_headline(previous_state, route_text, is_pending, checked_at)
    if headline is None:
        logger.info("Route for expediente %s has no changes and the last message is recent, so no message is sent", expediente)
        save_state(route_text, datetime.fromisoformat(previous_state["last_notification_at"]))
        return

    send_telegram_photo(ROUTE_SCREENSHOT_FILE, build_caption(headline, route_steps, expediente, checked_at))
    save_state(route_text, checked_at)


if __name__ == "__main__":
    load_dotenv()
    run_route_check()

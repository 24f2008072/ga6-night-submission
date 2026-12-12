from pathlib import Path
from playwright.sync_api import sync_playwright

TARGET_URL = "https://exam.sanand.workers.dev/tds-2026-09-ga6"
STORAGE_STATE_PATH = Path(__file__).resolve().parent / "storage_state.json"


def main() -> None:
    """Open Chrome for manual login and persist Playwright storage state."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=False)
        context = browser.new_context()
        try:
            page = context.new_page()
            page.goto(TARGET_URL)
            input(
                "Log in manually in the opened Chrome window, "
                "then press Enter here to save storage_state.json..."
            )
            context.storage_state(path=str(STORAGE_STATE_PATH))
            print(f"Saved storage state to {STORAGE_STATE_PATH}")
        finally:
            context.close()
            browser.close()


if __name__ == "__main__":
    main()

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

TARGET_URL = "https://exam.sanand.workers.dev/tds-2026-09-ga6"
POLL_INTERVAL_SECONDS = 30
NO_CHART_TEXT = "no chart currently available"
DEFAULT_GEMINI_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
]

BASE_DIR = Path(__file__).resolve().parent
STORAGE_STATE_PATH = BASE_DIR / "storage_state.json"
LOG_PATH = BASE_DIR / "log.txt"
CHART_PNG_PATH = BASE_DIR / "chart.png"
PAGE_CONTEXT_PNG_PATH = BASE_DIR / "_page_context.png"
PAGE_DUMP_PATH = BASE_DIR / "_page_dump.json"
RESULTS_JSON_PATH = BASE_DIR / "results.json"

FORBIDDEN_COMMIT_FILES = {"storage_state.json", ".env", "log.txt"}


def log(message: str) -> None:
    """Append a timestamped log line to log.txt and print to stdout."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = message.splitlines() or [""]
    formatted = "\n".join(f"[{timestamp}] {line}" for line in lines)
    print(formatted, flush=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(formatted + "\n")


def find_executable(name: str, fallback_paths: list[str]) -> str:
    """Resolve an executable path via PATH or known install locations."""
    resolved = shutil.which(name)
    if resolved:
        return resolved
    for candidate in fallback_paths:
        if Path(candidate).exists():
            return candidate
    raise FileNotFoundError(f"Could not locate executable '{name}'.")


def run_cmd(
    args: list[str],
    *,
    cwd: Path = BASE_DIR,
    timeout: int = 120,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a non-interactive subprocess with UTF-8 output capture."""
    proc = subprocess.run(
        args,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(args)}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def load_storage_state() -> dict[str, Any] | str:
    """Load Playwright storage state from env secret (in memory) or local file."""
    env_state = (
        os.environ.get("STORAGE_STATE_JSON")
        or os.environ.get("STORAGE_STATE")
        or ""
    ).strip()
    if env_state:
        try:
            parsed = json.loads(env_state)
        except json.JSONDecodeError:
            decoded = base64.b64decode(env_state).decode("utf-8")
            parsed = json.loads(decoded)
        if not isinstance(parsed, dict):
            raise ValueError("STORAGE_STATE_JSON secret must decode to a JSON object.")
        log("Loaded login session from environment secret in memory.")
        return parsed

    if STORAGE_STATE_PATH.exists():
        log(f"Loaded login session from {STORAGE_STATE_PATH.name}.")
        return str(STORAGE_STATE_PATH)

    raise FileNotFoundError(
        "No login session found. Set STORAGE_STATE_JSON env var or run login_once.py."
    )


def launch_headless_browser(playwright: Playwright) -> Browser:
    """Launch headless Chromium, falling back to installed Chrome channel locally."""
    try:
        return playwright.chromium.launch(headless=True)
    except Exception as exc:
        log(f"Default headless Chromium unavailable ({exc}); trying channel='chrome'.")
        return playwright.chromium.launch(channel="chrome", headless=True)


def wait_for_exam_load(page: Page) -> None:
    """Wait until exam questions finish loading or a login prompt appears."""
    page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60_000)
    page.wait_for_function(
        """() => {
            const loading = document.querySelector('#loading-questions');
            const form = document.querySelector('#exam-form');
            const login = document.querySelector('#login');
            const loadingHidden = !loading || loading.classList.contains('d-none');
            const formReady = form && !form.classList.contains('d-none');
            const loginReady = login && login.innerText.trim().length > 0;
            return (loadingHidden && (formReady || loginReady));
        }""",
        timeout=30_000,
    )
    page.wait_for_timeout(1_500)


def expand_question_details(page: Page) -> None:
    """Open any collapsed <details> blocks inside #questions so charts/inputs are visible."""
    page.evaluate(
        """() => {
            document.querySelectorAll('#questions details').forEach(d => {
                d.open = true;
            });
        }"""
    )
    page.wait_for_timeout(500)


def inspect_page_state(page: Page) -> dict[str, Any]:
    """Inspect whether the user is logged in and whether a chart is present."""
    return page.evaluate(
        """(noChartNeedle) => {
            const bodyText = (document.body?.innerText || '').trim();
            const form = document.querySelector('#exam-form');
            const formVisible = Boolean(form && !form.classList.contains('d-none'));
            const questionsEl = document.querySelector('#questions');
            const questionsText = (questionsEl?.innerText || '').trim();
            const loginEl = document.querySelector('#login');
            const loginText = (loginEl?.innerText || '').trim();

            const hasNoChartMsg =
                bodyText.toLowerCase().includes(noChartNeedle) ||
                questionsText.toLowerCase().includes(noChartNeedle);

            const chartCandidates = [];
            const root = questionsEl || document.body;
            root.querySelectorAll('canvas, svg, img, iframe').forEach((el, idx) => {
                if (el.closest('nav') || el.classList.contains('bi')) return;
                const rect = el.getBoundingClientRect();
                if (rect.width >= 80 && rect.height >= 80) {
                    chartCandidates.push({
                        tag: el.tagName.toLowerCase(),
                        index: idx,
                        width: rect.width,
                        height: rect.height,
                        area: rect.width * rect.height,
                    });
                }
            });

            return {
                formVisible,
                loginText,
                questionsText,
                hasNoChartMsg,
                chartCount: chartCandidates.length,
                bodyPreview: bodyText.slice(0, 600),
            };
        }""",
        NO_CHART_TEXT,
    )


def capture_chart_and_context(page: Page) -> None:
    """Capture chart.png, full-page context screenshot, and DOM/chart data dump."""
    page.wait_for_timeout(1_500)
    page.screenshot(path=str(PAGE_CONTEXT_PNG_PATH), full_page=True)

    largest_idx = page.evaluate(
        """() => {
            const root = document.querySelector('#questions') || document.body;
            const els = Array.from(root.querySelectorAll('canvas, svg, img, iframe'));
            let bestIdx = -1;
            let bestArea = 0;
            els.forEach((el, idx) => {
                if (el.closest('nav') || el.classList.contains('bi')) return;
                const r = el.getBoundingClientRect();
                const area = r.width * r.height;
                if (r.width >= 80 && r.height >= 80 && area > bestArea) {
                    bestArea = area;
                    bestIdx = idx;
                }
            });
            return bestIdx;
        }"""
    )

    if largest_idx is not None and largest_idx >= 0:
        locator = page.locator("#questions canvas, #questions svg, #questions img, #questions iframe")
        if locator.count() > largest_idx:
            locator.nth(largest_idx).screenshot(path=str(CHART_PNG_PATH))
        else:
            page.locator("#questions").screenshot(path=str(CHART_PNG_PATH))
    elif page.locator("#questions").count() > 0:
        page.locator("#questions").screenshot(path=str(CHART_PNG_PATH))
    else:
        page.screenshot(path=str(CHART_PNG_PATH), full_page=True)

    dump = page.evaluate(
        """() => {
            const questionsEl = document.querySelector('#questions');
            const formEl = document.querySelector('#exam-form');
            const root = questionsEl || formEl || document.body;

            const cssSelectorFor = (el) => {
                if (el.id) return '#' + CSS.escape(el.id);
                if (el.name) return `${el.tagName.toLowerCase()}[name="${el.name}"]`;
                const q = el.closest('[data-question]')?.dataset?.question;
                if (q) return `[data-question="${q}"] ${el.tagName.toLowerCase()}`;
                return el.tagName.toLowerCase();
            };

            const formInputs = Array.from((formEl || document).querySelectorAll('input, textarea, select'))
                .map(el => ({
                    tag: el.tagName.toLowerCase(),
                    type: el.getAttribute('type') || '',
                    name: el.getAttribute('name') || '',
                    id: el.id || '',
                    placeholder: el.getAttribute('placeholder') || '',
                    value: el.value || '',
                    disabled: Boolean(el.disabled),
                    selector: cssSelectorFor(el),
                }));

            const buttons = Array.from((formEl || document).querySelectorAll('button, input[type="submit"]'))
                .map(el => ({
                    tag: el.tagName.toLowerCase(),
                    text: (el.innerText || el.value || '').trim(),
                    id: el.id || '',
                    className: el.className || '',
                    disabled: Boolean(el.disabled),
                    selector: cssSelectorFor(el),
                }));

            const chartjsInstances = [];
            if (window.Chart && window.Chart.instances) {
                const instList = Array.isArray(window.Chart.instances)
                    ? window.Chart.instances
                    : Object.values(window.Chart.instances);
                for (const ch of instList) {
                    try {
                        chartjsInstances.push({
                            type: ch.config?.type || null,
                            data: ch.data || null,
                            options: ch.options ? {
                                plugins: ch.options.plugins || null,
                                scales: ch.options.scales || null,
                            } : null,
                        });
                    } catch (e) {}
                }
            }

            const svgs = Array.from(root.querySelectorAll('svg'))
                .filter(s => {
                    const r = s.getBoundingClientRect();
                    return !s.classList.contains('bi') && r.width >= 80 && r.height >= 80;
                })
                .map(s => ({
                    text: (s.textContent || '').trim(),
                    outerHTML: s.outerHTML.slice(0, 50000),
                }));

            const tables = Array.from(root.querySelectorAll('table')).map(tbl =>
                Array.from(tbl.querySelectorAll('tr')).map(tr =>
                    Array.from(tr.querySelectorAll('th, td')).map(c => c.innerText.trim())
                )
            );

            const scripts = Array.from(root.querySelectorAll('script'))
                .map(s => s.textContent || '')
                .filter(Boolean);

            const images = Array.from(root.querySelectorAll('img'))
                .filter(img => {
                    const r = img.getBoundingClientRect();
                    return r.width >= 60 && r.height >= 60;
                })
                .map(img => ({ src: img.src, alt: img.alt }));

            return {
                url: window.location.href,
                pageText: (document.body?.innerText || '').trim(),
                questionsText: (questionsEl?.innerText || '').trim(),
                questionsHtml: (questionsEl?.innerHTML || '').slice(0, 100000),
                formInputs,
                buttons,
                chartjsInstances,
                svgs,
                tables,
                scripts,
                images,
            };
        }"""
    )
    dump["capturedAt"] = datetime.now().isoformat()
    PAGE_DUMP_PATH.write_text(json.dumps(dump, indent=2, ensure_ascii=False), encoding="utf-8")
    log(f"Captured chart screenshot ({CHART_PNG_PATH.name}) and page dump ({PAGE_DUMP_PATH.name}).")


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract a JSON object from raw text or fenced ```json``` markdown."""
    stripped = text.strip()
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL)
    for block in reversed(fenced):
        try:
            parsed = json.loads(block)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(stripped[start : end + 1])
        if isinstance(parsed, dict):
            return parsed

    raise ValueError("Could not parse a JSON object from Gemini response.")


def solve_chart_task_with_gemini(api_key: str) -> dict[str, Any]:
    """Use Google Gemini multimodal API to reason, extract data, and solve the chart task."""
    from google import genai
    from google.genai import types

    env_model = (os.environ.get("GEMINI_MODEL") or "").strip()
    candidate_models = [env_model] if env_model else list(DEFAULT_GEMINI_MODELS)
    dump_text = PAGE_DUMP_PATH.read_text(encoding="utf-8")
    if len(dump_text) > 120_000:
        dump_text = dump_text[:120_000] + "\n... [truncated]"

    prompt = (
        "You are solving a data/chart assessment task captured from a web page.\n"
        "Inspect BOTH attached screenshots (the isolated chart image and the full page context) "
        "and the extracted DOM/chart JSON dump below.\n\n"
        "Instructions:\n"
        "1. First, explain your reasoning step-by-step thoroughly.\n"
        "2. Extract all relevant data accurately from the chart and DOM (use chartjsInstances, svgs, "
        "tables, scripts, or visual chart readings).\n"
        "3. Solve the exact question asked on the page.\n"
        "4. Return your final output as a single JSON object (no trailing text after the JSON block) "
        "with this structure:\n"
        "{\n"
        '  "reasoning": "<detailed step-by-step explanation>",\n'
        '  "results_json": <exact JSON object or array to save to results.json, matching any schema required by the exam question>,\n'
        '  "file_to_submit": "results.json",\n'
        '  "input_selector": "<css selector for the submission input box, or empty string>",\n'
        '  "submit_selector": "<css selector for the submit/save button, or empty string>"\n'
        "}\n\n"
        "Page dump JSON:\n"
        f"{dump_text}"
    )

    contents: list[Any] = [prompt]
    if CHART_PNG_PATH.exists():
        contents.append(types.Part.from_bytes(data=CHART_PNG_PATH.read_bytes(), mime_type="image/png"))
    if PAGE_CONTEXT_PNG_PATH.exists():
        contents.append(types.Part.from_bytes(data=PAGE_CONTEXT_PNG_PATH.read_bytes(), mime_type="image/png"))

    client = genai.Client(api_key=api_key)
    response = None
    last_exc: Exception | None = None
    for model_name in candidate_models:
        try:
            log(f"Calling Gemini API ({model_name}) to reason, extract data, and solve the task...")
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                ),
            )
            break
        except Exception as exc:
            last_exc = exc
            log(f"Model {model_name} failed ({exc}); trying next fallback if available.")
    if response is None:
        raise RuntimeError(f"All Gemini models failed: {last_exc}") from last_exc

    raw_text = response.text or ""
    if not raw_text.strip():
        raise RuntimeError("Gemini returned an empty response.")

    payload = extract_json_object(raw_text)
    reasoning = str(payload.get("reasoning") or "").strip()
    if reasoning:
        log("Gemini reasoning:\n" + reasoning)

    if "results_json" not in payload:
        raise KeyError("Gemini response JSON did not include 'results_json'.")

    results_data = payload["results_json"]
    if isinstance(results_data, dict) and reasoning and "reasoning" not in results_data:
        results_data = {"reasoning": reasoning, **results_data}

    RESULTS_JSON_PATH.write_text(
        json.dumps(results_data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    log(f"Saved solved output to {RESULTS_JSON_PATH.name}.")

    return {
        "file_to_submit": str(payload.get("file_to_submit") or "results.json"),
        "input_selector": str(payload.get("input_selector") or ""),
        "submit_selector": str(payload.get("submit_selector") or ""),
    }


def solve_chart_task_with_agy() -> dict[str, Any]:
    """Fallback local solver using agy CLI when GEMINI_API_KEY is not set."""
    agy_exe = find_executable(
        "agy",
        [str(Path.home() / "AppData/Local/agy/bin/agy.exe")],
    )
    prompt = (
        "A chart task has appeared on the exam page. "
        "Read _page_dump.json, chart.png, and _page_context.png in the current workspace. "
        "1) First, explain your reasoning step-by-step in detail before concluding. "
        "2) Extract all relevant data accurately from the chart (use chartjsInstances, svgs, tables, scripts, or visual inspection of chart.png). "
        "3) Solve the exact task/question asked on the page. "
        "4) Write results.json in the workspace following any exact JSON schema/requirements from the page (and include a 'reasoning' field if allowed by the prompt). "
        "5) At the very end of your response, output a single line starting with SUBMISSION_META: followed by valid JSON like: "
        '{"file_to_submit": "results.json", "input_selector": "<css selector or empty>", "submit_selector": "<css selector or empty>"}'
    )

    log("GEMINI_API_KEY not set; invoking agy -p fallback solver...")
    proc = run_cmd(
        [
            agy_exe,
            "--output-format",
            "text",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--mode",
            "auto",
            f"-p={prompt}",
        ],
        timeout=300,
    )
    log("agy solver output:\n" + proc.stdout.strip())

    if not RESULTS_JSON_PATH.exists():
        raise FileNotFoundError("Solver did not create results.json.")
    json.loads(RESULTS_JSON_PATH.read_text(encoding="utf-8"))

    meta: dict[str, Any] = {"file_to_submit": "results.json", "input_selector": "", "submit_selector": ""}
    match = re.findall(r"SUBMISSION_META:\s*(\{.*\})", proc.stdout)
    if match:
        try:
            parsed = json.loads(match[-1])
            if isinstance(parsed, dict):
                meta.update(parsed)
        except json.JSONDecodeError:
            log("Warning: Could not parse SUBMISSION_META JSON; using defaults.")
    return meta


def solve_chart_task() -> dict[str, Any]:
    """Solve the chart task using Gemini API (preferred) or local agy CLI fallback."""
    api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if api_key:
        return solve_chart_task_with_gemini(api_key)
    return solve_chart_task_with_agy()


def ensure_github_repo_info() -> tuple[str, str]:
    """Return (owner/repo, branch) and ensure git credentials are configured."""
    branch_proc = run_cmd(["git", "branch", "--show-current"], check=False)
    branch = branch_proc.stdout.strip() or os.environ.get("GITHUB_REF_NAME") or "main"

    env_repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    if env_repo:
        return env_repo, branch

    gh_exe = shutil.which("gh") or (r"C:\Program Files\GitHub CLI\gh.exe" if Path(r"C:\Program Files\GitHub CLI\gh.exe").exists() else "")
    if gh_exe:
        run_cmd([gh_exe, "auth", "setup-git"], check=False)
        gh_proc = run_cmd([gh_exe, "repo", "view", "--json", "nameWithOwner"], check=False)
        if gh_proc.returncode == 0 and gh_proc.stdout.strip():
            info = json.loads(gh_proc.stdout)
            return info["nameWithOwner"], branch

    remote_proc = run_cmd(["git", "remote", "get-url", "origin"])
    remote_url = remote_proc.stdout.strip()
    m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", remote_url)
    if not m:
        raise RuntimeError(f"Could not parse GitHub owner/repo from remote URL: {remote_url}")
    return m.group(1), branch


def git_commit_and_push(file_to_submit: str) -> str:
    """Stage only result artifacts, commit, push to origin, and return raw GitHub URL."""
    owner_repo, branch = ensure_github_repo_info()

    candidate_files = [
        RESULTS_JSON_PATH,
        CHART_PNG_PATH,
        BASE_DIR / "results.png",
        BASE_DIR / file_to_submit,
    ]
    unique_rel_paths = sorted(
        {
            str(p.relative_to(BASE_DIR))
            for p in candidate_files
            if p.exists() and p.name not in FORBIDDEN_COMMIT_FILES
        }
    )
    if not unique_rel_paths:
        raise FileNotFoundError("No result files exist to stage and push.")

    run_cmd(["git", "add", "--", *unique_rel_paths])

    staged_files = {
        Path(line.strip()).name
        for line in run_cmd(["git", "diff", "--cached", "--name-only"]).stdout.splitlines()
        if line.strip()
    }
    leaked = staged_files & FORBIDDEN_COMMIT_FILES
    if leaked:
        run_cmd(["git", "reset", "HEAD", "--", *leaked], check=False)
        raise RuntimeError(f"Refusing to commit sensitive/ignored files: {sorted(leaked)}")

    if staged_files:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        run_cmd(["git", "commit", "-m", f"Submit GA6 chart results ({ts})"])
        log(f"Committed changes: {', '.join(sorted(staged_files))}")
    else:
        log("No new git changes to commit.")

    run_cmd(["git", "push", "-u", "origin", branch])
    raw_url = f"https://raw.githubusercontent.com/{owner_repo}/{branch}/{file_to_submit.lstrip('/')}"
    log(f"Pushed to GitHub. Raw URL: {raw_url}")

    for attempt in range(1, 6):
        try:
            req = urllib.request.Request(raw_url, method="GET")
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status == 200:
                    log(f"Verified raw GitHub URL returns HTTP 200 (attempt {attempt}).")
                    return raw_url
        except urllib.error.URLError as exc:
            log(f"Waiting for raw GitHub URL to propagate (attempt {attempt}/5): {exc}")
        time.sleep(2)

    return raw_url


def submit_raw_url(page: Page, raw_url: str, meta: dict[str, Any]) -> None:
    """Paste raw GitHub URL into the submission box and click submit/save."""
    dump = json.loads(PAGE_DUMP_PATH.read_text(encoding="utf-8"))
    expand_question_details(page)

    input_selector = (meta.get("input_selector") or "").strip()
    if not input_selector or page.locator(input_selector).count() == 0:
        enabled_inputs = [
            inp for inp in dump.get("formInputs", [])
            if not inp.get("disabled") and inp.get("type") not in {"hidden", "submit", "button"}
        ]
        if enabled_inputs:
            input_selector = enabled_inputs[0]["selector"]
        else:
            input_selector = "#questions input:not([type='hidden']), #questions textarea"

    target_input = page.locator(input_selector).first
    target_input.wait_for(state="visible", timeout=15_000)
    target_input.fill(raw_url)
    target_input.dispatch_event("input")
    target_input.dispatch_event("change")
    log(f"Filled submission box ({input_selector}) with: {raw_url}")

    submit_selector = (meta.get("submit_selector") or "").strip()
    if submit_selector and page.locator(submit_selector).count() > 0:
        submit_btn = page.locator(submit_selector).first
    elif page.locator("#questions button:has-text('Submit')").count() > 0:
        submit_btn = page.locator("#questions button:has-text('Submit')").first
    elif page.locator("#exam-form button.save-action").count() > 0:
        submit_btn = page.locator("#exam-form button.save-action").first
    else:
        submit_btn = page.locator("#exam-form button[type='submit']").first

    submit_btn.wait_for(state="visible", timeout=15_000)
    submit_btn.click()
    log("Clicked submit/save button; waiting for server confirmation...")

    page.wait_for_timeout(4_000)
    status_text = ""
    if page.locator("#submission-status").count() > 0:
        status_text = page.locator("#submission-status").inner_text().strip()
    feedback_text = page.evaluate(
        """() => Array.from(document.querySelectorAll('#questions .valid-feedback, #questions .invalid-feedback'))
            .map(el => el.innerText.trim())
            .filter(Boolean)
            .join(' | ')"""
    )
    log(f"Submission status: {status_text or '(none)'} | Question feedback: {feedback_text or '(none)'}")

    if "save not confirmed" in status_text.lower() or "error" in status_text.lower():
        raise RuntimeError(f"Submission reported error: {status_text}")


def run_once(playwright: Playwright) -> bool:
    """Check the exam page once. Returns True if solved & submitted, False if no chart yet."""
    storage_state = load_storage_state()
    browser = launch_headless_browser(playwright)
    context: BrowserContext | None = None
    try:
        context = browser.new_context(storage_state=storage_state)
        page = context.new_page()
        page.on("dialog", lambda dialog: dialog.accept())

        wait_for_exam_load(page)
        expand_question_details(page)
        state = inspect_page_state(page)

        if not state["formVisible"]:
            raise RuntimeError(
                "Exam form is not visible (login session may be missing or expired). "
                f"Login text: {state['loginText']!r}"
            )

        if state["hasNoChartMsg"] and state["chartCount"] == 0:
            log("No chart currently available; exiting cleanly until next scheduled check.")
            return False

        if state["hasNoChartMsg"] and state["chartCount"] > 0:
            log(
                f"Detected {state['chartCount']} chart element(s) despite text; proceeding to capture & inspect."
            )

        log("Chart detected! Starting screenshot, extraction, reasoning, solve, push, and submit.")
        capture_chart_and_context(page)
        meta = solve_chart_task()
        file_to_submit = meta.get("file_to_submit") or "results.json"
        raw_url = git_commit_and_push(file_to_submit)
        submit_raw_url(page, raw_url, meta)
        log("Workflow completed and submitted successfully!")
        return True
    finally:
        if context is not None:
            context.close()
        browser.close()


def parse_args() -> argparse.Namespace:
    """Parse CLI options for single-check vs optional polling loop."""
    parser = argparse.ArgumentParser(description="Check GA6 exam chart, solve, push, and submit.")
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Keep polling every 30s locally instead of doing one check per run.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Run check even if results.json already exists in the repository.",
    )
    return parser.parse_args()


def main() -> int:
    """Run one check by default and exit, or poll every 30s with --loop."""
    args = parse_args()
    if RESULTS_JSON_PATH.exists() and not args.force:
        log(f"{RESULTS_JSON_PATH.name} already exists; skipping check (pass --force to re-run).")
        return 0

    log(f"Starting watch_and_submit.py checking {TARGET_URL} (mode={'loop' if args.loop else 'single-run'}).")
    with sync_playwright() as playwright:
        if not args.loop:
            try:
                run_once(playwright)
                return 0
            except Exception as exc:
                log(f"Error during check/submit run: {exc}\n{traceback.format_exc()}")
                return 1

        while True:
            try:
                if run_once(playwright):
                    return 0
            except Exception as exc:
                log(f"Error during poll/submit cycle: {exc}\n{traceback.format_exc()}")
            time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())

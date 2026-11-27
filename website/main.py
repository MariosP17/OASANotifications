from datetime import datetime
import json
import logging
import threading
import subprocess
import time
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo
from fastapi import FastAPI, Form, HTTPException, Request, File, UploadFile
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from crontab import CronTab
from google_auth_oauthlib.flow import Flow
from oauthlib.oauth2.rfc6749.errors import OAuth2Error
from requests.exceptions import RequestException

# Access the current user's crontab. 
# Use user='username' for a specific user (requires root privileges).
cron = CronTab(user=True)
logger = logging.getLogger(__name__)

SERVICE_NAME = "oasa-notifications.service"
CONFIG_FILE = Path("../user_settings.json")

def load_settings():
    if not CONFIG_FILE.exists():
        return {"times": [], "tracked_routes_codes": {}}

    try:
        return json.loads(CONFIG_FILE.read_text())
    except json.JSONDecodeError:
        return {"times": [], "tracked_routes_codes": {}}
    
PROJECT_ROOT = Path(__file__).resolve().parent.parent
GOOGLE_CREDENTIALS_FILE = PROJECT_ROOT / "credentials.json"
GOOGLE_TOKEN_FILE = PROJECT_ROOT / "token.json"
GOOGLE_OAUTH_REDIRECT_URI = load_settings().get("calendar", {}).get("google_oauth_redirect_uri") if isinstance(load_settings().get("calendar", {}), dict) else None
OASA_ROOT_PATH = load_settings().get("root_path", "")
app = FastAPI(root_path=OASA_ROOT_PATH)
templates = Jinja2Templates(directory="templates")

GOOGLE_CALENDAR_READONLY_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
OAUTH_STATE_TTL_SECONDS = 600
pending_google_flows: dict[str, tuple[Flow, float]] = {}
pending_google_flows_lock = threading.Lock()
day_map = {
        "SUNDAY": 0,
        "MONDAY": 1,
        "TUESDAY": 2,
        "WEDNESDAY": 3,
        "THURSDAY": 4,
        "FRIDAY": 5,
        "SATURDAY": 6
    }

app.mount("/static", StaticFiles(directory="static"), name="static")


def get_service_status():
    result = subprocess.run(
        ["systemctl", "is-active", SERVICE_NAME],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return result.stdout.strip()


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    settings = load_settings()
    calendar_settings = settings.get("calendar", {})
    if not isinstance(calendar_settings, dict):
        calendar_settings = {}
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "settings": settings,
            "calendar_settings": calendar_settings,
            "google_authenticated": GOOGLE_TOKEN_FILE.is_file(),
            "google_credentials_configured": GOOGLE_CREDENTIALS_FILE.is_file(),
            "mute_topic": settings.get("mute_topic", "")
        },
    )


@app.post("/api/settings/mute-topic/save", response_class=HTMLResponse)
def save_mute_topic(mute_topic: str = Form(...)):
    settings = load_settings()
    settings["mute_topic"] = mute_topic.strip()
    CONFIG_FILE.write_text(json.dumps(settings, indent=2))
    return '<span style="color: green;">Mute topic saved successfully!</span>'


@app.post("/api/calendar/settings/save", response_class=HTMLResponse)
def save_calendar_settings(
    work_calendar_id: str = Form(...),
    holidays_calendar_id: str = Form(...),
):
    settings = load_settings()
    calendar_settings = settings.get("calendar", {})
    if not isinstance(calendar_settings, dict):
        calendar_settings = {}

    calendar_settings.update({
        "work": work_calendar_id.strip(),
        "holidays": holidays_calendar_id.strip(),
    })
    calendar_settings.setdefault(
        "scope",
        GOOGLE_CALENDAR_READONLY_SCOPE,
    )
    settings["calendar"] = calendar_settings
    CONFIG_FILE.write_text(json.dumps(settings, indent=2))
    return '<span style="color: green;">Calendar settings saved successfully!</span>'


def calendar_auth_result_redirect(request: Request, result: str, reason: str | None = None):
    root_path = request.scope.get("root_path", "").rstrip("/")
    if GOOGLE_OAUTH_REDIRECT_URI:
        callback_path = urlsplit(GOOGLE_OAUTH_REDIRECT_URI).path
        callback_suffix = "/api/calendar/oauth/callback"
        if callback_path.endswith(callback_suffix):
            root_path = callback_path[:-len(callback_suffix)].rstrip("/")
    target = f"{root_path}/?calendar_auth={result}"
    if reason:
        target += f"&calendar_auth_reason={quote(reason, safe='')}"
    return RedirectResponse(target, status_code=303)


@app.get("/api/calendar/auth")
def start_google_calendar_auth(request: Request):
    if not GOOGLE_CREDENTIALS_FILE.is_file():
        raise HTTPException(status_code=500, detail="Google OAuth client credentials are not configured.")

    calendar_settings = load_settings().get("calendar", {})
    scope = calendar_settings.get("scope") if isinstance(calendar_settings, dict) else None
    flow = Flow.from_client_secrets_file(
        str(GOOGLE_CREDENTIALS_FILE),
        scopes=[scope or GOOGLE_CALENDAR_READONLY_SCOPE],
        redirect_uri=GOOGLE_OAUTH_REDIRECT_URI or str(request.url_for("google_calendar_oauth_callback")),
    )
    authorization_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )
    now = time.monotonic()
    with pending_google_flows_lock:
        expired_states = [
            pending_state
            for pending_state, (_, expires_at) in pending_google_flows.items()
            if expires_at <= now
        ]
        for expired_state in expired_states:
            del pending_google_flows[expired_state]
        pending_google_flows[state] = (flow, now + OAUTH_STATE_TTL_SECONDS)

    return RedirectResponse(authorization_url)


@app.get("/api/calendar/oauth/callback", name="google_calendar_oauth_callback")
def google_calendar_oauth_callback(
    request: Request,
    state: str | None = None,
    error: str | None = None,
):
    with pending_google_flows_lock:
        pending = pending_google_flows.pop(state, None) if state else None

    if error or pending is None or pending[1] <= time.monotonic():
        return calendar_auth_result_redirect(request, "failed")

    flow = pending[0]
    try:
        authorization_response = f"{flow.redirect_uri}?{request.url.query}"
        flow.fetch_token(authorization_response=authorization_response)
    except OAuth2Error as exc:
        logger.warning("Google OAuth token exchange failed (%s)", type(exc).__name__)
        return calendar_auth_result_redirect(request, "exchange_failed", type(exc).__name__)
    except RequestException as exc:
        logger.warning("Google OAuth token request failed (%s)", type(exc).__name__)
        return calendar_auth_result_redirect(request, "google_unavailable")

    if not flow.credentials.refresh_token:
        logger.warning("Google OAuth completed without issuing a refresh token")
        return calendar_auth_result_redirect(request, "refresh_token_missing")

    try:
        GOOGLE_TOKEN_FILE.write_text(flow.credentials.to_json(), encoding="utf-8")
        GOOGLE_TOKEN_FILE.chmod(0o600)
    except OSError as exc:
        logger.error("Could not save Google OAuth token (%s)", type(exc).__name__)
        return calendar_auth_result_redirect(request, "token_save_failed")

    return calendar_auth_result_redirect(request, "success")

@app.post("/api/credentials/configure", response_class=HTMLResponse)
async def configure_credentials(google_credentials: UploadFile = File(...)):
    try:
        raw_text = (await google_credentials.read()).decode("utf-8")
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict) or "installed" not in parsed and "web" not in parsed:
            return '<span style="color: red;">Invalid Google credentials JSON structure.</span>'
        
        GOOGLE_CREDENTIALS_FILE.write_text(json.dumps(parsed, indent=2), encoding="utf-8")
        GOOGLE_CREDENTIALS_FILE.chmod(0o600)
        return '<span style="color: green;">Google credentials configured successfully!</span>'
    except json.JSONDecodeError as e:
        return f'<span style="color: red;">Invalid JSON: {e}</span>'
    except OSError as e:
        return f'<span style="color: red;">Failed to save credentials: {e}</span>'

@app.get("/api/service/status", response_class=HTMLResponse)
def status():
    st = get_service_status()
    color = "green" if st == "active" else "red"
    return f'<span style="color: {color}; font-weight: bold;">{st}</span>'


@app.post("/api/service/{action}", response_class=HTMLResponse)
def control_service(action: str):
    if action in ["start", "stop", "restart"]:
        subprocess.run(["sudo", "systemctl", action, SERVICE_NAME], check=True)
    return status()


@app.get("/api/service/logs", response_class=HTMLResponse)
def logs():
    result = subprocess.run(
        ["journalctl", "-u", SERVICE_NAME, "-n", "30", "--no-pager"],
        stdout=subprocess.PIPE,
        text=True,
    )
    return f"<pre><code>{result.stdout}</code></pre>"

@app.get("/api/UUID", response_class=HTMLResponse)
def generate_uuid():
    return str(uuid4())

@app.post("/api/settings/save", response_class=HTMLResponse)
def save_settings(raw_json: str = Form(...)):
    try:
        parsed = json.loads(raw_json)
        removeDeletedCronJobs(parsed.get("times", []))
        checkUidsAndGenerate(parsed.get("times", []))
        editCron(parsed.get("times", []))
        settings = load_settings()
        settings.update(parsed)
        CONFIG_FILE.write_text(json.dumps(settings, indent=2))
        return '<span style="color: green;">Saved successfully!</span>'
    except json.JSONDecodeError as e:
        return f'<span style="color: red;">Invalid JSON: {e}</span>'

def checkUidsAndGenerate(times):
    neededGeneration = False
    if not times or len(times) == 0:
        return
    print("Checking and generating UUIDs for time entries...")
    for time in times:
        if not time.get("id"):
            print(f"No ID found for time entry: {time}. Generating a new UUID.")
            time["id"] = str(uuid4())
            neededGeneration = True
    if not neededGeneration:
        print("No new UUIDs were needed for the time entries.")

def editCron(times):
    if not times or len(times) == 0:
        return
    for time in times:
        if time.get("active", False):
            if time.get("id"):
                if time.get("start_time"):
                    if len(list(cron.find_comment(time.get("id")+"-start"))) == 1:
                        job = list(cron.find_comment(time.get("id")+"-start"))[0]
                        hour, minute = convert_time_to_server_tz(
                            int(time.get("start_time").split(":")[0]),
                            int(time.get("start_time").split(":")[1]),
                            time.get("timezone", "Europe/Athens")
                        )
                        job.setall(minute, hour , "*", "*", convert_days_to_cron_format(time.get("active_days", [])))
                        job.set_command("sudo systemctl start oasa-notifications.service")
                        job.enable(True)
                    elif len(list(cron.find_comment(time.get("id")+"-start"))) == 0:
                        job = cron.new(command="sudo systemctl start oasa-notifications.service", comment=time.get("id")+"-start")
                        hour, minute = convert_time_to_server_tz(
                            int(time.get("start_time").split(":")[0]),
                            int(time.get("start_time").split(":")[1]),
                            time.get("timezone", "Europe/Athens")
                        )
                        job.setall(minute, hour , "*", "*", convert_days_to_cron_format(time.get("active_days", [])))
                        job.enable(True)
                if time.get("end_time"):
                    if len(list(cron.find_comment(time.get("id")+"-stop"))) == 1:
                        job = list(cron.find_comment(time.get("id")+"-stop"))[0]
                        hour, minute = convert_time_to_server_tz(
                            int(time.get("end_time").split(":")[0]),
                            int(time.get("end_time").split(":")[1]),
                            time.get("timezone", "Europe/Athens")
                        )
                        job.setall(minute, hour , "*", "*", convert_days_to_cron_format(time.get("active_days", [])))
                        job.set_command("sudo systemctl stop oasa-notifications.service")
                        job.enable(True)
                    elif len(list(cron.find_comment(time.get("id")+"-stop"))) == 0:
                        job = cron.new(command="sudo systemctl stop oasa-notifications.service", comment=time.get("id")+"-stop")
                        hour, minute = convert_time_to_server_tz(
                            int(time.get("end_time").split(":")[0]),
                            int(time.get("end_time").split(":")[1]),
                            time.get("timezone", "Europe/Athens")
                        )
                        job.setall(minute, hour , "*", "*", convert_days_to_cron_format(time.get("active_days", [])))
                        job.enable(True)
        else:
            if time.get("id"):
                if len(list(cron.find_comment(time.get("id")+"-start"))) == 1:
                    for job in cron.find_comment(time.get("id")+"-start"):
                        job.enable(False)
                if len(list(cron.find_comment(time.get("id")+"-stop"))) == 1:
                    for job in cron.find_comment(time.get("id")+"-stop"):
                        job.enable(False)
    cron.write()  # Save the changes to the crontab

def removeDeletedCronJobs(times):
    initial_times = json.loads(CONFIG_FILE.read_text()).get("times", [])
    deleted_times = [time.get("id") for time in initial_times if time.get("id") not in [t.get("id") for t in times]]
    print("Deleted times:", deleted_times)
    if deleted_times and len(deleted_times) > 0:
        for deleted_id in deleted_times:
            for job in cron.find_comment(deleted_id+"-start"):
                cron.remove(job)
            for job in cron.find_comment(deleted_id+"-stop"):
                cron.remove(job)
        print(f"Removed cron jobs for deleted time ID: {deleted_id}")
    cron.write()

def convert_time_to_server_tz(hour, minute, source_tz_name):
    # We grab today's date just to resolve the Daylight Saving Time rules
    today = datetime.now()
    
    # Create the time in the source timezone
    source_dt = datetime(
        year=today.year, 
        month=today.month, 
        day=today.day, 
        hour=hour, 
        minute=minute, 
        tzinfo=ZoneInfo(source_tz_name)
    )
    
    # Convert to the server's local timezone and extract only the time
    server_time = source_dt.astimezone().time()
    
    return str(server_time.hour).zfill(2), str(server_time.minute).zfill(2)

def convert_days_to_cron_format(active_days):
    # Clean inputs, remove duplicates, and map to integers
    valid_days = {day_map[day.upper().strip()] for day in active_days if day.upper().strip() in day_map}
    
    if not valid_days:
        return "1-5"  # Default to every weekday if list is empty or invalid
        
    if len(valid_days) == 7:
        return "*"  # If all 7 days are selected, use the standard asterisk
        
    sorted_days = sorted(list(valid_days))
    if sorted_days == list(range(min(sorted_days), max(sorted_days)+1)):
        return f"{min(sorted_days)}-{max(sorted_days)}"
    return ",".join(str(d) for d in sorted_days)
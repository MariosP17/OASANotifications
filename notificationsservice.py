from zoneinfo import ZoneInfo

import requests
import time
import threading
import json
import os
from datetime import date, datetime
from datetime import timedelta
from dateutil.relativedelta import relativedelta
from dotenv import load_dotenv

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

load_dotenv()
USERS_SETTINGS = "user_settings.json"

def getMuteTopic():
    try:
        with open(USERS_SETTINGS, 'r', encoding='utf-8') as f:
            data = json.load(f)
            mute_topic = data.get("mute_topic", None)
            if mute_topic:
                return mute_topic
            else:
                print("Mute topic not found in user settings.")
                return None
    except Exception as exc:
        print(f"Error reading mute topic from user settings: {exc}")
        return None
    
def getCalendarSettings():
    try:
        with open(USERS_SETTINGS, 'r', encoding='utf-8') as f:
            data = json.load(f)
            calendar_settings = data.get("calendar", {})
            work_calendar_id = calendar_settings.get("work", None)
            holidays_calendar_id = calendar_settings.get("holidays", None)
            scope = calendar_settings.get("scope", None)
            if not work_calendar_id or not holidays_calendar_id or not scope:
                print("Calendar settings are incomplete in user settings.")
            return work_calendar_id, holidays_calendar_id, scope
    except Exception as exc:
        print(f"Error reading calendar settings from user settings: {exc}")
        return None, None, None

MUTE_TOPIC = getMuteTopic() or "oasa-notifications"
WORK_CALENDAR_ID, HOLIDAYS_CALENDAR_ID, GOOGLE_CALENDAR_SCOPE = getCalendarSettings()
STOP_NAMES = "stops_names.json"
ROUTE_NAMES = "routes_names.json"
TIMEOUT = (60, 15)  # (connect timeout, read timeout) in seconds

# Google Calendar read-only scope
SCOPES = [GOOGLE_CALENDAR_SCOPE] if GOOGLE_CALENDAR_SCOPE else ["https://www.googleapis.com/auth/calendar.readonly"]

is_muted = False
mute_until = None
listener_stop_event = threading.Event()

class BusData:
    def __init__(self, bus_number="XXX", bus_name= None, route_number="YYY", vehicle_number="ZZZ", arrival_time="-1"):
        self.bus_number = bus_number
        self.bus_name = bus_name
        self.route_number = route_number
        self.vehicle_number = vehicle_number
        self.arrival_time = arrival_time

    def is_default(self):
            return (
                self.bus_number == "XXX" and
                self.bus_name == None and
                self.route_number == "YYY" and
                self.vehicle_number == "ZZZ" and
                self.arrival_time == "-1"
            )

class UserSettings:
    def __init__(self, user_settings_times_list_dict= {}, tracked_routes_codes = {}, stop_names = {}, route_names = {}):
        self.user_settings_times_list = UserSettingsTime.createUserSettingsTimeList(user_settings_times_list_dict)
        self.tracked_routes_codes = tracked_routes_codes
        self.stop_names = stop_names
        self.route_names = route_names

class UserSettingsTime:
    def __init__(self, start = "00:00", end = "23:59",timezone = "Europe/Athens", stop_codes = [], topic = ""):
        self.start = start
        self.end = end
        self.timezone = timezone
        self.stop_codes = stop_codes
        self.topic = topic

    def is_in_time_window(self, now : datetime):

        user_tz = ZoneInfo(self.timezone)

        start_time = datetime.strptime(self.start, "%H:%M").time()
        end_time = datetime.strptime(self.end, "%H:%M").time()

        now_user_time = now.astimezone(user_tz).time().replace(second=0, microsecond=0)


        if start_time <= end_time:
            check = "✅" if start_time <= now_user_time <= end_time else "❌"
            print(UserSettingsTime.getUTCTimeString(start_time, user_tz, now), "<=", UserSettingsTime.getUTCTimeString(now_user_time, user_tz, now), "<=", UserSettingsTime.getUTCTimeString(end_time, user_tz, now), check)
            return start_time <= now_user_time <= end_time
        else:
            check = "✅" if now_user_time >= start_time or now_user_time <= end_time else "❌"
            print(UserSettingsTime.getUTCTimeString(now_user_time, user_tz, now), ">=", UserSettingsTime.getUTCTimeString(start_time, user_tz, now), "or", UserSettingsTime.getUTCTimeString(now_user_time, user_tz, now), "<=", UserSettingsTime.getUTCTimeString(end_time, user_tz, now), check)
            return now_user_time >= start_time or now_user_time <= end_time

    @staticmethod
    def createUserSettingsTimeList(user_settings_list_dict):
        user_settings_list = []
        for item in user_settings_list_dict:
            if item.get("active", False):
                user_settings = UserSettingsTime(
                    stop_codes=item.get("codes", []),
                    start=item.get("start_time", "00:00"),
                    timezone=item.get("timezone","Europe/Athens"),
                    end=item.get("end_time", "23:59"),
                    topic=item.get("topic", "")
                )
                if user_settings.topic:
                    user_settings_list.append(user_settings)
        return user_settings_list
    @staticmethod
    def getUTCTimeString(local_time, timezone, now):
        return str(local_time.strftime("%H:%M")) + " UTC+" + str(int(timezone.utcoffset(now).total_seconds() / 3600))
    
def createBusDataList(stop_codes,current_list):
    for stop_code in stop_codes:
            if current_list.get(stop_code) is None:
                current_list[stop_code] = BusData()
    return current_list

def createsecondBusList(stop_codes):
    list = {}
    for stop_code in stop_codes:
        list[stop_code] = None
    return list

def createBus(route_names,arrivals):
    bus_data = BusData()
    if (len(arrivals)) == 0:
        return bus_data
    bus = arrivals[0]
    if str(bus["route_code"]) in tracked_routes_codes.keys():
        bus_data.bus_number = tracked_routes_codes[str(bus["route_code"])]
        bus_data.route_number = str(bus["route_code"])
        bus_data.arrival_time = bus["btime2"]
        bus_data.vehicle_number = int(bus["veh_code"])
        if route_names.get(str(bus["route_code"]), {}).get("name") is not None and datetime.strptime(route_names.get(str(bus["route_code"]), {}).get("last_update"), "%Y-%m-%d").date() + relativedelta(months=1) >= date.today():
            print(f"Route name for route {bus['route_code']} already fetched recently. Using cached value.")
            bus_data.bus_name = route_names[str(bus["route_code"])]["name"]
        else:
            try:
                print(f"Fetching route name for route {bus['route_code']}...")
                response2 = requests.get(f"https://telematics.oasa.gr/api/?act=getRouteName&p1={bus['route_code']}",timeout=TIMEOUT)
                if response2.status_code == 200:
                    data = response2.json()
                    bus_data.bus_name = data[0].get("route_descr", None)
                    route_names[str(bus["route_code"])] = {
                        "name": bus_data.bus_name,
                        "last_update": datetime.now().strftime("%Y-%m-%d")
                    }
                else:
                    if route_names.get(str(bus["route_code"]), {}).get("name") is None:
                        bus_data.bus_name = None
                        route_names[str(bus["route_code"])] = {
                            "name": bus_data.bus_name,
                            "last_update": "2020-01-01"
                        }
                    else:
                        print(f"Failed to fetch route name for route {bus['route_code']}. Status code: {response2.status_code}. Using cached value if available.")
                        bus_data.bus_name = route_names.get(str(bus["route_code"]), {}).get("name")
            except requests.RequestException as e:
                print(f"Error fetching route name for route {bus['route_code']}: {e}")
                if route_names.get(str(bus["route_code"]), {}).get("name") is None:
                    bus_data.bus_name = None
                    route_names[str(bus["route_code"])] = {
                        "name": bus_data.bus_name,
                        "last_update": "2020-01-01"
                    }   
                else:
                    print(f"Failed to fetch route name for route {bus['route_code']}. Status code: {response2.status_code}. Using cached value if available.")
                    bus_data.bus_name = route_names.get(str(bus["route_code"]), {}).get("name") 

    return bus_data 

def buildMuteList(bus: BusData):
    if bus.is_default():
        return
    if routes_muted.get(bus.route_number, {}).get(bus.vehicle_number) == None:
                print(f"Adding vehicle {bus.vehicle_number} on route {bus.route_number} on tracking list.")
                inner = routes_muted.setdefault(bus.route_number, {})
                # Set ALL existing vehicles to False
                for v in inner:
                    inner[v] = False

                # Add/update the new vehicle as False
                inner[bus.vehicle_number] = False

def checkSendNotification(bus: BusData, current_bus_data_list: dict, second_arrival_data: dict, arrivals: list, stop_code: str,empty_message: bool, success_message: bool):
    if routes_muted.get(bus.route_number, {}).get(bus.vehicle_number, False):
        print(f"Vehicle {bus.vehicle_number} on route {bus.route_number} is muted. Skipping notification.")
        return False
    if success_message and not empty_message :
        old_time = int(current_bus_data_list[stop_code].arrival_time)
        new_time = int(bus.arrival_time)

        #Skip if arrival time hasn't changed at all
        if new_time == old_time:
            print(f"No change in arrival time ({old_time}). Skipping notification for route {bus.route_number} on stop {stops_names.get(stop_code, {}).get('name')}.")
            return False

        #Skip if change is small (<5 min) and remaining time is above 5 minutes
        if current_bus_data_list[stop_code].arrival_time != "-1" and 0 < (old_time - new_time) < 5 and new_time > 4:
            print(f"Arrival time hasn't changed significantly ({old_time} -> {new_time}). Skipping notification for route {bus.route_number} on stop {stops_names.get(stop_code,{}).get('name')}.")
            return False
        if (len(arrivals) > 1 and any(str(arrival.get("route_code")) == bus.route_number and arrival.get("veh_code") != str(bus.vehicle_number) for arrival in arrivals) and int(bus.arrival_time) <= 4):
            print(f"First bus is too close. Adding second bus notification data.")
            chosen_arrival = [arrival for arrival in arrivals if str(arrival.get("route_code")) == bus.route_number and arrival.get("veh_code") != str(bus.vehicle_number)][0]
            second_arrival_data[stop_code] = f"\nNext in **{chosen_arrival['btime2']}\'**" if int(chosen_arrival['btime2']) > 0 else "\nNext arriving **now**!"
        current_bus_data_list[stop_code] = bus
    return True

def sendNotification(current_bus_data_list: dict, stop_code: str, topic: str, sendEmpty :bool,success: bool):
    try:
        if (sendEmpty):
            if success:
                requests.post(f"https://ntfy.sh/{topic}",
                                data= "No bus is arriving at this stop right now".encode('utf-8'),
                                headers={
                                    "Title": f"No Data - {stops_names.get(stop_code, {}).get('name')}".encode('utf-8'),
                                    "Priority": "high",
                                    "Click": f"https://telematics.oasa.gr/content.php#stationInfo_{stop_code}",
                                    "Markdown": "yes",
                                    "Tags": "warning,bus",
                                    "Actions": f"http, Mute, https://ntfy.sh/{MUTE_TOPIC}, body=Mute 10m, headers.X-Priority=1, clear=true; http, Stop, https://ntfy.sh/{MUTE_TOPIC}, body=mute, headers.X-Priority=1, clear=true;"
                                },timeout=TIMEOUT)
                print(f"Empty notification sent for stop {stops_names.get(stop_code, {}).get('name')}.")
            else:
                requests.post(f"https://ntfy.sh/{topic}",
                                data= "Couldn't load data for this stop".encode('utf-8'),
                                headers={
                                    "Title": f"No Data - {stops_names.get(stop_code, {}).get('name')}".encode('utf-8'),
                                    "Priority": "high",
                                    "Click": f"https://telematics.oasa.gr/content.php#stationInfo_{stop_code}",
                                    "Markdown": "yes",
                                    "Tags": "warning,bus",
                                    "Actions": f"http, Mute, https://ntfy.sh/{MUTE_TOPIC}, body=Mute 10m, headers.X-Priority=1, clear=true; http, Stop, https://ntfy.sh/{MUTE_TOPIC}, body=mute, headers.X-Priority=1, clear=true;"
                                },timeout=TIMEOUT)
                print(f"Empty notification sent for stop {stops_names.get(stop_code, {}).get('name')}.")
        else:
            if success:
                requests.post(f"https://ntfy.sh/{topic}",
                                data= f"{f'Arriving in **{current_bus_data_list[stop_code].arrival_time}\'** *({current_bus_data_list[stop_code].bus_name if current_bus_data_list[stop_code].bus_name else 'Unknown Route'})*' if int(current_bus_data_list[stop_code].arrival_time) > 0 else f'Arriving **now** *({current_bus_data_list[stop_code].bus_name if current_bus_data_list[stop_code].bus_name else 'Unknown Route'})*'}{second_arrival_data[stop_code] if second_arrival_data[stop_code] else ''}".encode('utf-8'),
                                headers={
                                    "Title": f"{current_bus_data_list[stop_code].bus_number} - {stops_names.get(stop_code, {}).get('name')}".encode('utf-8'),
                                    "Priority": "high",
                                    "Click": f"https://telematics.oasa.gr/content.php#stationInfo_{stop_code}",
                                    "Markdown": "yes",
                                    "Tags": "warning,bus",
                                    "Actions": f"http, Mute, https://ntfy.sh/{MUTE_TOPIC}, body=Mute 10m, headers.X-Priority=1, clear=true; http, Mute route, https://ntfy.sh/{MUTE_TOPIC}, body=mute {current_bus_data_list[stop_code].route_number}_{current_bus_data_list[stop_code].vehicle_number}, headers.X-Priority=1, clear=true; http, Stop, https://ntfy.sh/{MUTE_TOPIC}, body=mute, headers.X-Priority=1, clear=true;"
                                },timeout=TIMEOUT)
                print(f"Notification sent for route {current_bus_data_list[stop_code].route_number} with vehicle {current_bus_data_list[stop_code].vehicle_number} at stop {stops_names.get(stop_code, {}).get('name')}.")
            else:
                requests.post(f"https://ntfy.sh/{topic}",
                                data= "Couldn't load data for this stop".encode('utf-8'),
                                headers={
                                    "Title": f"No Data - {stops_names.get(stop_code, {}).get('name')}".encode('utf-8'),
                                    "Priority": "high",
                                    "Click": f"https://telematics.oasa.gr/content.php#stationInfo_{stop_code}",
                                    "Markdown": "yes",
                                    "Tags": "warning,bus",
                                    "Actions": f"http, Mute, https://ntfy.sh/{MUTE_TOPIC}, body=Mute 10m, headers.X-Priority=1, clear=true; http, Stop, https://ntfy.sh/{MUTE_TOPIC}, body=mute, headers.X-Priority=1, clear=true;"
                                },timeout=TIMEOUT)
                print(f"Fail notification sent for stop {stops_names.get(stop_code, {}).get('name')}.")
    except requests.RequestException as e:
        print(f"Error sending notification for route {current_bus_data_list[stop_code].route_number}: {e}")

def listen_for_mute(stop_event):
    """Background thread that listens for the 'mute' command on the topic."""
    global is_muted
    global mute_until
    print(f"Listening for mute commands on: {MUTE_TOPIC}\n")

    subscribe_url = f"https://ntfy.sh/{MUTE_TOPIC}/json"

    while not stop_event.is_set():
        try:
            # Timeout lets the loop periodically check stop_event and exit quickly.
            with requests.get(subscribe_url, stream=True) as response:
                response.raise_for_status()
                for line in response.iter_lines():
                    if stop_event.is_set():
                        return
                    if not line:
                        continue
                    data = json.loads(line)
                    message = data.get("message", "").strip()
                    message_lower = message.lower()
                    if message_lower == "mute":
                        print("Mute command received! Silencing on next loop...")
                        is_muted = True
                        return
                    if message_lower == "mute 10m":
                        if mute_until and datetime.now() < mute_until:
                            print(f"Already temporarily muted until {mute_until.strftime('%H:%M:%S')}. Ignoring new mute command.")
                            continue
                        mute_until = datetime.now() + timedelta(minutes=10)
                        print(f"Temporary mute enabled until {mute_until.strftime('%H:%M:%S')}")
                        continue
                    if message_lower.startswith("mute ") and message_lower not in ("mute", "mute 10m"):
                        route_code = message.split(" ",1)[1].split("_",1)[0].strip()
                        veh_code = message.split(" ",1)[1].split("_",1)[1].strip()
                        print(f"Received specific mute command: {message}")
                        routes_muted[route_code][int(veh_code)] = True
        except (requests.exceptions.ReadTimeout, requests.exceptions.Timeout):
            continue
        except requests.RequestException as exc:
            if "Read timed out" in str(exc):
                continue
            print(f"Listener connection error: {exc}. Retrying...")
            time.sleep(2)
        except json.JSONDecodeError:
            continue
    print("Mute listener thread exiting.")
def getStopNameFromCode(stop_codes,stops_names):
    for code in stop_codes:
        if  stops_names.get(code) is None or stops_names.get(code).get('name') == f"Unknown Stop {code}" or datetime.strptime(stops_names.get(code, {}).get("last_update", "2020-01-01"),"%Y-%m-%d").date() <= date.today() - relativedelta(months=1):
            try:
                print(f"Fetching name for stop {code}...")
                response = requests.get(f"https://telematics.oasa.gr/api/?act=getStopNameAndXY&p1={code}", timeout=TIMEOUT)
                response.raise_for_status()
                data = response.json()
                if isinstance(data, list) and data:
                    stops_names[code] = {"name": data[0].get("stop_descr", f"Unknown Stop {code}"), "last_update": datetime.now().strftime("%Y-%m-%d")}
                else:
                    if stops_names.get(code, {}).get("name") is None or "unknown" in (stops_names.get(code, {}).get("name")).lower():
                        stops_names[code] = {"name": f"Unknown Stop {code}", "last_update": "2020-01-01"}
            except requests.RequestException as exc:
                print(f"Failed to fetch name for stop {code}: {exc}")
                if stops_names.get(code, {}).get("name") is None or "unknown" in (stops_names.get(code, {}).get("name")).lower():
                    stops_names[code] = {"name": f"Unknown Stop {code}", "last_update": "2020-01-01"}
            except ValueError:
                print(f"Invalid name data for stop {code}")
                if stops_names.get(code, {}).get("name") is None or "unknown" in (stops_names.get(code, {}).get("name")).lower():
                    stops_names[code] = {"name": f"Unknown Stop {code}", "last_update": "2020-01-01"}
    return stops_names


def is_remote_or_holiday_today():
    """Return True if a configured Google Calendar has a relevant event today.

    This function stores/uses `token.json` for cached credentials.
    If Google API libraries or credentials are not available it will return False.
    """

    if not WORK_CALENDAR_ID and not HOLIDAYS_CALENDAR_ID:
        print("No Google Calendars configured; skipping calendar check.")
        return False

    token_path = 'token.json'
    creds = None
    try:
        if os.path.exists(token_path):
            creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Error loading Google Calendar token ({type(exc).__name__}); cannot check Google Calendar.")
        creds = None

    try:
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            else:
                print('No valid Google Calendar token found; cannot check Google Calendar.')
                return False
     
        service = build('calendar', 'v3', credentials=creds)
        now = datetime.now().astimezone()
        start = datetime(now.year, now.month, now.day, tzinfo=ZoneInfo("Europe/Athens")).isoformat()
        end = datetime(now.year, now.month, now.day, hour=23, minute=59, second=59, tzinfo=ZoneInfo("Europe/Athens")).isoformat()
        items = []
        if WORK_CALENDAR_ID:
            try:
                events_result = service.events().list(
                    calendarId=WORK_CALENDAR_ID, timeMin=start, timeMax=end,
                    singleEvents=True, orderBy='startTime'
                ).execute()
                items.extend(events_result.get('items', []))
            except Exception as exc:
                print(f"Error fetching calendar events for Work Calendar: {exc}")
        if HOLIDAYS_CALENDAR_ID:
            try:
                holidays_result = service.events().list(
                    calendarId=HOLIDAYS_CALENDAR_ID, timeMin=start, timeMax=end,
                    singleEvents=True, orderBy='startTime'
                ).execute()
                items.extend(holidays_result.get('items', []))
            except Exception as exc:
                print(f"Error fetching calendar events for Holidays Calendar: {exc}")
        for ev in items:
            summary = ev.get('summary', '')
            description = ev.get('description', '')
            if 'remote' in summary.lower():
                print("Found 'Remote' event in calendar today.")
                return True
            if 'άδεια'.lower() in summary.lower() or 'αδεια'.lower() in summary.lower():
                print("Found Greek leave event in calendar today.")
                return True
            if 'Επίσημη αργία'.lower() in description.lower():
                print("Found Greek official holiday in calendar today.")
                return True
        return False
    except Exception as exc:
        print(f"Error querying Google Calendar: {exc}")
        return False

def getCurrentStopCodesWithNames(user_settings_times_list, stop_codes, stop_names):
    now = datetime.now()
    print(f"Current time: {now.astimezone(ZoneInfo(user_settings_times_list[0].timezone)).time()}. Checking for bus arrivals...")
    # If the user's calendar indicates a remote day, skip notifications
    try:
        if is_remote_or_holiday_today():
            print("Remote day, leave or Greek official holiday detected in calendar — skipping notifications for today.")
            return [],[],{}
    except Exception as exc:
        print(f"Calendar check failed: {exc}")
    alltimes = [t for t in user_settings_times_list if t.is_in_time_window(now)]
    if len(alltimes) > 0:
        times = alltimes[0]  # Get the first matching settings
        none_codes = [code for code in times.stop_codes if stop_names.get(code) is None or stop_names.get(code)["name"] == f"Unknown Stop {code}" or datetime.strptime(stops_names.get(code)["last_update"],"%Y-%m-%d").date() <= date.today() - relativedelta(months=1)]
        if none_codes:
            for code in none_codes:
                stop_names[code] = getStopNameFromCode([code], stop_names).get(code, f"Unknown Stop {code}")
        else:
            print("Stop codes haven't changed since last check. Skipping API call.")
        return times.stop_codes, stop_names, { code: times.topic for code in times.stop_codes}
    else:
        print("Outside of specified time windows. No notifications will be sent.")
        return [],[],{}  # Return an empty list if it's outside the specified time windows

def buildarrivals(stop_code):
    try:
        print(f"Fetching arrivals for stop {stop_code}...")
        arrivals = requests.get(f"https://telematics.oasa.gr/api/?act=getStopArrivals&p1={stop_code}", timeout=TIMEOUT).json()
        arrivals = arrivals if isinstance(arrivals, list) else []
        arrivals = [x for x in arrivals if str(x.get("route_code")) in tracked_routes_codes]
        return arrivals,True
    except requests.RequestException as e:
        print(f"Error fetching arrivals for stop {stop_code}: {e}")
        return [],False

def buildUserSettings(path, stopspath, routespath):
    user_settings = UserSettings()
    try:
        with open(path, 'r') as f:
            data = json.load(f)
            times = data.get("times", [])
            tracked_routes_codes = data.get("tracked_routes_codes", {})
        with open(stopspath, 'r') as f2:
            stop_data = json.load(f2)
            stop_names = stop_data.get("stop_names", {})
        with open(routespath, 'r') as f3:
            route_data = json.load(f3)
            route_names = route_data.get("route_names", {})
        user_settings = UserSettings(user_settings_times_list_dict=times, tracked_routes_codes=tracked_routes_codes, stop_names=stop_names, route_names=route_names)
    except Exception as exc:
        print(f"Error loading user settings: {exc}")
    return user_settings
listener_thread = threading.Thread(target=listen_for_mute, args=(listener_stop_event,), daemon=True)
listener_thread.start()

def initEmpty(stop_codes,empty_messages):
    for stop_code in stop_codes:
        if empty_messages.get(stop_code) == None:
            empty_messages[stop_code] = None
    return empty_messages

def checkandSaveStopNames():
    try:
        with open(STOP_NAMES, 'r', encoding='utf-8') as f:
            data = json.load(f)
            existing_stop_names = data.get("stop_names", {})
        if type(stops_names) == dict and (len(stops_names) > len(existing_stop_names) or any(datetime.strptime(stops_names.get(code, {}).get("last_update"), "%Y-%m-%d").date() > datetime.strptime(existing_stop_names.get(code, {}).get("last_update"), "%Y-%m-%d").date() and "unknown" not in (stops_names.get(code, {}).get("name")).lower() for code in stops_names)):
            print("Saving stop names to file...")
            data = {
                "stop_names": stops_names
            }

            with open(STOP_NAMES, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=4)
    except Exception as exc:
        print(f"Error saving stop names: {exc}")

def checkandSaveRouteNames():
    try:
        with open(ROUTE_NAMES, 'r', encoding='utf-8') as f:
            data = json.load(f)
            existing_route_names = data.get("route_names", {})
        if type(route_names) == dict and (len(route_names) > len(existing_route_names) or any(datetime.strptime(route_names.get(route_code, {}).get("last_update"), "%Y-%m-%d").date() > datetime.strptime(existing_route_names.get(route_code, {}).get("last_update"), "%Y-%m-%d").date() for route_code in route_names)):
            print("Saving route names to file...")
            data = {
                "route_names": route_names
            }

            with open(ROUTE_NAMES, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=4)
    except Exception as exc:
        print(f"Error saving route names: {exc}")

if __name__ == "__main__":
    try:
        user_settings = buildUserSettings(USERS_SETTINGS, STOP_NAMES, ROUTE_NAMES)
        tracked_routes_codes = user_settings.tracked_routes_codes
        stop_codes = []
        stops_names = user_settings.stop_names
        route_names = user_settings.route_names
        routes_muted = {}
        bus_data_list = {}  
        empty_messages = {}
        while True:
            if is_muted:
                print("System is muted. Notification blocked.")
                requests.post(f"https://ntfy.sh/{MUTE_TOPIC}",
                    data= "System is muted. Notification blocked.".encode('utf-8'),
                    headers={
                        "Priority": "min"
                    },
                    timeout=TIMEOUT)
                break
            if mute_until and datetime.now() < mute_until:
                print(f"System temporarily muted until {mute_until.strftime('%H:%M:%S')}. Skipping this cycle.")
                time.sleep(30)
                continue
            if mute_until and datetime.now() >= mute_until:
                print("Temporary mute expired. Resuming notifications.")
                mute_until = None
            stop_codes,stops_names,stop_topics = getCurrentStopCodesWithNames(user_settings.user_settings_times_list, stop_codes, stops_names)
            if stop_codes == [] or stop_topics == {}:
                break 
            bus_data_list = createBusDataList(stop_codes,bus_data_list)
            second_arrival_data = createsecondBusList(stop_codes)
            empty_messages = initEmpty(stop_codes,empty_messages)
            for stop_code in stop_codes:
                arrivals,success = buildarrivals(stop_code)
                bus = createBus(route_names,arrivals)
                if bus.is_default():
                    if bus_data_list[stop_code].is_default() and empty_messages[stop_code] == None:
                        print("First call returned no data. Sending empty message")
                        empty_messages[stop_code] = True
                    else:
                        empty_messages[stop_code] = False
                        if success:
                            print(f"No bus data available for stop {stops_names.get(stop_code, {}).get('name')}. Skipping notification.")
                            continue
                        else:
                            print(f"Failed to fetch bus data for stop {stops_names.get(stop_code, {}).get('name')}. Sending fail notification.")
                else:
                    if empty_messages[stop_code]:
                        empty_messages[stop_code] = False
                buildMuteList(bus)
                if checkSendNotification(bus,bus_data_list,second_arrival_data,arrivals,stop_code,empty_messages[stop_code],success):
                    sendNotification(bus_data_list,stop_code,stop_topics.get(stop_code),empty_messages[stop_code],success)

            time.sleep(75) # Wait 1.25 minutes before checking again
        checkandSaveStopNames()
        checkandSaveRouteNames()
    finally:
        listener_stop_event.set()
        listener_thread.join(timeout=6)

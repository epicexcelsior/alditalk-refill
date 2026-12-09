import base64
import binascii
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit

if os.name == "nt":
    import msvcrt
else:
    import fcntl

try:
    import requests
except ImportError:
    sys.exit("Install dependencies with: python3 -m pip install -r requirements.txt")

PORTAL_BASE = "https://www.alditalk-kundenportal.de"
AUTH_BASE = "https://login.alditalk-kundenbetreuung.de"
AUTH_API = f"{AUTH_BASE}/signin/json/authenticate"
REALM = "/alditalk"
SERVICE = "Login"
OVERVIEW_URL = f"{PORTAL_BASE}/portal/auth/uebersicht/"
BFF207 = "/scs/bff/scs-207-customer-master-data-bff/customer-master-data"
BFF209 = "/scs/bff/scs-209-selfcare-dashboard-bff/selfcare-dashboard"

KIB_PER_GB = 1048576
BACKOFF_STEPS = (30, 60, 120, 300, 600, 900, 1800)
FIRST_CYCLE_SPREAD_SECONDS = 180
FAILURE_ALERT_COOLDOWN_SECONDS = 6 * 3600
_KEEP = object()
RESEND_API_URL = "https://api.resend.com/emails"
CONFIG_DIR = Path(__file__).parent.resolve()
CONFIG_PATH = CONFIG_DIR / "config.json"
LOCK_PATH = CONFIG_DIR / ".watch.lock"
STATE_PATH = CONFIG_DIR / ".watch-state.json"
BOOKINGS_PATH = CONFIG_DIR / ".watch-bookings.log"
DEFAULT_CHROME_PROFILE_PATH = Path(__file__).parent / ".chrome-profile"
JITTER_RANDOM = secrets.SystemRandom()


class SessionDead(Exception):
    pass


class TransientPortalError(RuntimeError):
    """Portal temporarily unavailable (5xx/429/invalid JSON).

    Subclasses RuntimeError so existing watch-loop handling keeps working.
    Unlike SessionDead it must not force an immediate Chrome restart:
    callers retry once on the same session before re-authenticating.
    """


class LoginRejected(Exception):
    pass


class OtpRequired(RuntimeError):
    pass


def load_config():
    global CONFIG_DIR, CONFIG_PATH, LOCK_PATH, STATE_PATH, BOOKINGS_PATH
    CONFIG_DIR = Path(
        os.environ.get("ALDITALK_CONFIG_DIR", Path(__file__).parent)
    ).resolve()
    CONFIG_PATH = CONFIG_DIR / "config.json"
    LOCK_PATH = CONFIG_DIR / ".watch.lock"
    STATE_PATH = CONFIG_DIR / ".watch-state.json"
    BOOKINGS_PATH = CONFIG_DIR / ".watch-bookings.log"
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        cfg = {}
    except json.JSONDecodeError as exc:
        sys.exit(f"Invalid config.json: {exc}")
    if not isinstance(cfg, dict):
        sys.exit("config.json must contain one JSON object.")

    configured_username = cfg.get("username", "")
    configured_password = cfg.get("password", "")
    if os.name != "nt" and CONFIG_PATH.exists() and (
        configured_username or configured_password
    ):
        mode = stat.S_IMODE(CONFIG_PATH.stat().st_mode)
        if mode & 0o077:
            sys.exit("config.json contains credentials. Run: chmod 600 config.json")

    username_from_env = os.environ.get("ALDITALK_USERNAME")
    password_from_env = os.environ.get("ALDITALK_PASSWORD")
    cfg["username"] = username_from_env or configured_username
    cfg["password"] = password_from_env or configured_password

    if not isinstance(cfg["username"], str) or not isinstance(cfg["password"], str):
        sys.exit("username and password must be strings.")
    placeholders = ("HIER", "YOUR_PHONE", "YOUR_PASSWORD")
    if any(
        marker in value.upper()
        for marker in placeholders
        for value in (cfg["username"], cfg["password"])
    ):
        sys.exit(
            "Fill username/password into config.json or set "
            "ALDITALK_USERNAME and ALDITALK_PASSWORD."
        )
    if not cfg["username"] or not cfg["password"]:
        sys.exit(
            "Fill username/password into config.json or set "
            "ALDITALK_USERNAME and ALDITALK_PASSWORD."
        )

    try:
        interval = int(cfg.get("watch_interval_seconds", 3600))
        jitter = float(cfg.get("jitter_fraction", 0.2))
    except (TypeError, ValueError):
        sys.exit("watch_interval_seconds and jitter_fraction must be numbers.")
    if interval < 60:
        sys.exit("watch_interval_seconds must be at least 60.")
    if not 0 <= jitter <= 0.5:
        sys.exit("jitter_fraction must be between 0 and 0.5.")

    otp_command = cfg.get("otp_command")
    if otp_command in (None, ""):
        otp_command = None
    elif not isinstance(otp_command, list) or not otp_command or not all(
        isinstance(arg, str) and arg for arg in otp_command
    ):
        sys.exit("otp_command must be a non-empty JSON array of command arguments.")
    try:
        otp_timeout = int(cfg.get("otp_timeout_seconds", 120))
    except (TypeError, ValueError):
        sys.exit("otp_timeout_seconds must be a number.")
    if not 30 <= otp_timeout <= 600:
        sys.exit("otp_timeout_seconds must be between 30 and 600.")

    transport = str(cfg.get("transport", "browser")).lower()
    if transport not in ("browser", "api"):
        sys.exit("transport must be browser or api.")

    raw_alerts = cfg.get("alerts")
    if raw_alerts is None:
        alerts_cfg = None
    else:
        if not isinstance(raw_alerts, dict):
            sys.exit("alerts must be an object or null.")
        api_key = raw_alerts.get("resend_api_key")
        if not isinstance(api_key, str) or not api_key:
            sys.exit("alerts.resend_api_key must be a non-empty string.")
        for field in ("from", "to"):
            value = raw_alerts.get(field)
            if not isinstance(value, str) or "@" not in value:
                sys.exit(f"alerts.{field} must contain an email address.")
        error_to = raw_alerts.get("error_to")
        if error_to is not None and (
            not isinstance(error_to, str) or "@" not in error_to
        ):
            sys.exit("alerts.error_to must contain an email address or be null.")
        try:
            failure_threshold = int(raw_alerts.get("failure_threshold", 3))
        except (TypeError, ValueError):
            sys.exit("alerts.failure_threshold must be a number.")
        if failure_threshold < 1:
            sys.exit("alerts.failure_threshold must be at least 1.")
        alerts_cfg = {
            "resend_api_key": api_key,
            "from": raw_alerts["from"],
            "to": raw_alerts["to"],
            "error_to": error_to,
            "on_booking": bool(raw_alerts.get("on_booking", False)),
            "on_failure": bool(raw_alerts.get("on_failure", True)),
            "failure_threshold": failure_threshold,
        }
        if alerts_cfg["on_failure"] and not alerts_cfg["error_to"]:
            print(
                "Note: alerts.error_to is unset. Failure emails go to alerts.to."
            )

    chrome_path = cfg.get("chrome_path")
    if chrome_path is not None and not isinstance(chrome_path, str):
        sys.exit("chrome_path must be a string or null.")

    profile_setting = cfg.get("chrome_profile_path")
    if profile_setting in (None, ""):
        chrome_profile_path = DEFAULT_CHROME_PROFILE_PATH
    elif not isinstance(profile_setting, str):
        sys.exit("chrome_profile_path must be a string or null.")
    else:
        chrome_profile_path = Path(profile_setting).expanduser()
        if not chrome_profile_path.is_absolute():
            chrome_profile_path = CONFIG_DIR / chrome_profile_path
    chrome_profile_path = chrome_profile_path.resolve()
    project_path = Path(__file__).parent.resolve()
    config_dir_path = CONFIG_DIR
    home_path = Path.home().resolve()
    root_path = Path(chrome_profile_path.anchor)
    if chrome_profile_path in (project_path, config_dir_path, home_path, root_path):
        sys.exit("chrome_profile_path must name a dedicated subdirectory.")

    cfg["watch_interval_seconds"] = interval
    cfg["jitter_fraction"] = jitter
    cfg["otp_command"] = otp_command
    cfg["otp_timeout_seconds"] = otp_timeout
    cfg["transport"] = transport
    cfg["chrome_path"] = chrome_path
    cfg["chrome_profile_path"] = chrome_profile_path
    cfg["alerts"] = alerts_cfg
    cfg["account_name"] = account_label()
    return cfg


def account_label():
    """Name used in alert subjects and log lines for this config directory."""
    override = os.environ.get("ALDITALK_ACCOUNT_NAME", "").strip()
    if override:
        return override
    if CONFIG_DIR == Path(__file__).parent.resolve():
        return "main"
    return CONFIG_DIR.name


def resolve_secret(value):
    if value.startswith("env:"):
        return os.environ.get(value[4:]) or None
    return value or None


def send_alert(alerts_cfg, subject, body):
    """Send a booking notice to the address that owns this account."""
    if not alerts_cfg:
        return False
    return _post_alert(alerts_cfg, alerts_cfg["to"], subject, body)


def send_error_alert(alerts_cfg, subject, body):
    """Send a failure notice to alerts.error_to only.

    Other people must never see another person's failure, so this address is
    separate from alerts.to. Configs written before error_to existed fall back
    to alerts.to.
    """
    if not alerts_cfg:
        return False
    recipient = alerts_cfg.get("error_to") or alerts_cfg["to"]
    return _post_alert(alerts_cfg, recipient, subject, body)


def _post_alert(alerts_cfg, recipient, subject, body):
    api_key = resolve_secret(alerts_cfg["resend_api_key"])
    if not api_key:
        print("Alert skipped: resend API key unavailable (env var unset?).")
        return False
    try:
        r = requests.post(
            RESEND_API_URL,
            json={
                "from": alerts_cfg["from"],
                "to": [recipient],
                "subject": subject,
                "text": body,
            },
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=20,
        )
    except requests.RequestException as e:
        print(f"Alert delivery failed: {e}")
        return False
    if r.status_code >= 300:
        print(f"Alert delivery failed: HTTP {r.status_code}: {r.text[:200]}")
        return False
    return True


def alert_subject(cfg, title):
    return f"[ALDI TALK {cfg.get('account_name', 'main')}] {title}"


def alert_header(cfg):
    name = cfg.get("account_name", "main")
    number = cfg.get("username", "unknown number")
    return f"Account: {name} ({number})\n"


def send_failure_alert(alerts_cfg, cfg, title, body):
    """Send one failure alert, at most once per cooldown window.

    A rejected password or a required SMS check exits the watcher, and systemd
    restarts it every minute. Without the cooldown that loop emails every
    minute until someone intervenes.
    """
    if not alerts_cfg or not alerts_cfg.get("on_failure"):
        return False
    now = time.time()
    last = read_watch_state().get("last_failure_alert_ts")
    if isinstance(last, (int, float)) and now - last < FAILURE_ALERT_COOLDOWN_SECONDS:
        sent_ago = int((now - last) / 60)
        print(
            f"Failure alert suppressed: one was sent {sent_ago} min ago "
            f"(cooldown {FAILURE_ALERT_COOLDOWN_SECONDS // 60} min)."
        )
        return False
    sent = send_error_alert(
        alerts_cfg, alert_subject(cfg, title), alert_header(cfg) + body
    )
    if sent:
        write_watch_state(last_failure_alert_ts=int(now))
    return sent


def read_watch_state():
    """Return the last structured watcher state, or {} when unavailable."""
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def write_watch_state(
    *,
    remaining_gb=_KEEP,
    last_cycle_ts=_KEEP,
    last_error=_KEEP,
    eu_refill_stalled=_KEEP,
    last_failure_alert_ts=_KEEP,
):
    """Persist one watch-cycle outcome for the watchdog heartbeat.

    The heartbeat script prefers this file over parsing journal text, so a
    log-format change can no longer break monitoring. Omitted fields keep
    their previous value. Failures here must never stop the watcher.
    """
    try:
        previous = read_watch_state()
        now = int(time.time())

        def keep(value, key):
            return previous.get(key) if value is _KEEP else value

        payload = {
            "ts": now,
            "remaining_gb": keep(remaining_gb, "remaining_gb"),
            "last_cycle_ts": keep(last_cycle_ts, "last_cycle_ts"),
            "last_error": keep(last_error, "last_error"),
            "eu_refill_stalled": bool(keep(eu_refill_stalled, "eu_refill_stalled")),
            "last_failure_alert_ts": keep(
                last_failure_alert_ts, "last_failure_alert_ts"
            ),
        }
        tmp = STATE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, STATE_PATH)
        if os.name != "nt":
            try:
                os.chmod(STATE_PATH, 0o600)
            except OSError:
                pass
    except OSError as exc:
        print(f"Watch state write failed: {exc}")


def record_watch_success(remaining_kb_value, eu_refill_stalled=_KEEP):
    write_watch_state(
        remaining_gb=round(remaining_kb_value / KIB_PER_GB, 2),
        last_cycle_ts=int(time.time()),
        last_error=None,
        eu_refill_stalled=eu_refill_stalled,
    )


def record_watch_error(message):
    write_watch_state(last_error=str(message)[:300])


def record_booking(amount_kb, remaining_kb_value):
    """Append one verified refill to a durable booking log.

    The journal only keeps days of history, so this file is the permanent
    record of bookings. Failures here must never break the booking itself.
    """
    try:
        line = (
            f"{time.strftime('%F %T')} booked={amount_kb / KIB_PER_GB:g} GB "
            f"remaining={remaining_kb_value / KIB_PER_GB:.2f} GB\n"
        )
        with open(BOOKINGS_PATH, "a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError as exc:
        print(f"Booking log write failed: {exc}")


def acquire_watch_lock():
    lock_file = LOCK_PATH.open("a+", encoding="utf-8")
    try:
        if os.name == "nt":
            lock_file.seek(0)
            if not lock_file.read(1):
                lock_file.write(" ")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        lock_file.close()
        sys.exit("Another ALDI refill process already runs in this directory.")
    lock_file.seek(0)
    lock_file.truncate()
    lock_file.write(str(os.getpid()))
    lock_file.flush()
    return lock_file


def request_shutdown(_signal_number, _frame):
    raise KeyboardInterrupt


class AldiTalk:
    def __init__(self, username, password, *, otp_command=None, otp_timeout_seconds=120):
        self.username = username
        self.password = password
        self.otp_command = otp_command
        self.otp_timeout_seconds = otp_timeout_seconds
        self.session = None
        self.contract_id = None

    def _fresh_session(self):
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            }
        )

    def _auth_headers(self):
        return {
            "Accept-API-Version": "protocol=1.0,resource=2.1",
            "Content-Type": "application/json",
            "X-Username": "anonymous",
            "X-Password": "anonymous",
            "X-NoSession": "true",
            "Origin": AUTH_BASE,
            "Referer": f"{AUTH_BASE}/signin/XUI/",
        }

    def login(self):
        self._fresh_session()
        self.session.get(OVERVIEW_URL, allow_redirects=True, timeout=30)

        r = self.session.post(
            AUTH_API,
            params={
                "realm": REALM,
                "authIndexType": "service",
                "authIndexValue": SERVICE,
            },
            json={},
            headers=self._auth_headers(),
            timeout=30,
        )
        r.raise_for_status()
        payload = r.json()
        auth_id = payload.get("authId")
        callbacks = payload.get("callbacks")
        if not auth_id or callbacks is None:
            raise RuntimeError("Unexpected authentication response.")

        pow_work, pow_difficulty = self._extract_pow(callbacks)
        pow_solution = self._solve_pow(pow_work, pow_difficulty) if pow_work else "0"
        callbacks = self._fill_callbacks(callbacks, pow_solution)

        r = self.session.post(
            AUTH_API,
            params={
                "realm": REALM,
                "authIndexType": "service",
                "authIndexValue": SERVICE,
            },
            json={"authId": auth_id, "callbacks": callbacks},
            headers=self._auth_headers(),
            timeout=30,
        )
        r.raise_for_status()
        result = r.json()
        success_url = result.get("successUrl")
        if not success_url:
            reason = str(
                result.get("message") or result.get("detail") or "unknown response"
            )
            lowered = reason.lower()
            if "passwort" in lowered or "password" in lowered or "login" in lowered:
                raise LoginRejected(reason)
            raise RuntimeError(f"Login failed: {reason}")

        resolved = (
            success_url
            if success_url.startswith("http")
            else urljoin(AUTH_BASE, success_url)
        )
        self.session.headers.update({"Accept": "text/html,application/xhtml+xml,*/*"})
        self.session.get(resolved, allow_redirects=True, timeout=60)

        r = self.session.get(OVERVIEW_URL, allow_redirects=True, timeout=30)
        final_url = r.url or ""
        if r.status_code != 200 or AUTH_BASE in final_url or "/signin" in final_url:
            raise RuntimeError(
                "Login failed: portal did not reach authenticated overview."
            )

        self.contract_id = self._get_contract_id()
        print("Logged in.")

    def _extract_pow(self, callbacks):
        for cb in callbacks:
            if cb.get("type") != "TextOutputCallback":
                continue
            message = next(
                (
                    o.get("value", "")
                    for o in cb.get("output", [])
                    if o.get("name") == "message"
                ),
                "",
            )
            work_match = re.search(r'var work\s*=\s*"([^"]+)"', message)
            diff_match = re.search(r"var difficulty\s*=\s*(\d+)", message)
            if work_match:
                return work_match.group(1), int(
                    diff_match.group(1)
                ) if diff_match else 3
        return None, 3

    def _solve_pow(self, work, difficulty):
        if not isinstance(difficulty, int) or not 1 <= difficulty <= 7:
            raise RuntimeError(
                "Authentication returned an invalid proof-of-work difficulty."
            )
        prefix = "0" * difficulty
        nonce = 0
        deadline = time.monotonic() + 30
        while True:
            digest = hashlib.sha1(
                f"{work}{nonce}".encode(), usedforsecurity=False
            ).hexdigest()
            if digest.startswith(prefix):
                return str(nonce)
            nonce += 1
            if nonce % 10_000 == 0 and time.monotonic() >= deadline:
                raise RuntimeError("Authentication proof-of-work exceeded 30 seconds.")

    def _fill_callbacks(self, callbacks, pow_solution):
        for cb in callbacks:
            ctype = cb.get("type", "")
            inputs = cb.get("input", [])
            outputs = cb.get("output", [])
            if ctype == "HiddenValueCallback":
                is_pow = any(
                    o.get("name") == "id" and o.get("value") == "proofOfWorkNonce"
                    for o in outputs
                )
                if is_pow:
                    for item in inputs:
                        item["value"] = pow_solution
                    continue
                fallback = next(
                    (o.get("value") for o in outputs if o.get("name") == "value"), None
                )
                if fallback is not None:
                    for item in inputs:
                        item["value"] = fallback
                continue
            if ctype == "NameCallback":
                for item in inputs:
                    item["value"] = self.username
            elif ctype == "PasswordCallback":
                for item in inputs:
                    item["value"] = self.password
            elif ctype == "ConfirmationCallback":
                for item in inputs:
                    item["value"] = 2
        return callbacks

    def _portal_request(self, method, path, *, params=None, body=None):
        request = getattr(self.session, method)
        kwargs = {
            "headers": {
                "Accept": "application/json, text/plain, */*",
                "Referer": OVERVIEW_URL,
            },
            "allow_redirects": True,
            "timeout": 30,
        }
        if params is not None:
            kwargs["params"] = params
        if body is not None:
            kwargs["json"] = body
            kwargs["headers"].update(
                {"Content-Type": "application/json", "Origin": PORTAL_BASE}
            )
        r = request(PORTAL_BASE + path, **kwargs)
        ctype = r.headers.get("content-type", "")
        final_url = r.url or ""
        if (
            r.status_code == 490
            or r.status_code in (401, 403)
            or AUTH_BASE in final_url
            or "/signin" in final_url
        ):
            raise SessionDead(f"HTTP {r.status_code} on {path}")
        if r.status_code == 429 or 500 <= r.status_code < 600:
            raise TransientPortalError(
                f"Portal returned HTTP {r.status_code} on {path} (transient)."
            )
        r.raise_for_status()
        if "text/html" in ctype:
            raise SessionDead(f"Portal returned a login page on {path}")
        return r

    def _portal_request_json(self, method, path, *, params=None, body=None):
        r = self._portal_request(method, path, params=params, body=body)
        try:
            return r.json()
        except ValueError as exc:
            raise TransientPortalError(
                f"Portal returned invalid JSON on {path} (transient)."
            ) from exc

    def _portal_get_json(self, path, params=None):
        return self._portal_request_json("get", path, params=params or {})

    def _portal_post_json(self, path, body):
        return self._portal_request_json("post", path, body=body)

    def _portal_post_status(self, path, body):
        return self._portal_request("post", path, body=body).status_code

    def _decode_msisdn(self):
        lgrs = self.session.cookies.get("lgrs_id", "")
        if not lgrs:
            return ""
        try:
            return base64.b64decode(lgrs + "=" * (-len(lgrs) % 4)).decode()
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return ""

    def _get_contract_id(self):
        params = {}
        msisdn = self._decode_msisdn()
        if msisdn:
            params["msisdn"] = msisdn
        payload = self._portal_get_json(f"{BFF207}/v1/navigation-list", params)
        subs = payload.get("userDetails", {}).get("subscriptions", [])
        if not subs or not subs[0].get("contractId"):
            count = len(subs) if isinstance(subs, list) else 0
            raise RuntimeError(
                "No subscription in navigation-list "
                f"(subscriptions={count}). Portal response shape may have changed."
            )
        return subs[0]["contractId"]

    def get_offer_snapshot(self):
        payload = self._portal_get_json(
            f"{BFF209}/v1/offers",
            {"contractId": self.contract_id, "productType": ""},
        )
        offers = payload.get("subscribedOffers", [])
        if not offers:
            raise RuntimeError(
                "The offers response has no subscribed offers. "
                "Portal response shape may have changed."
            )
        offer = next(
            (
                candidate
                for candidate in offers
                if candidate.get("isOnDemandRefillApplicable") is True
                and candidate.get("status") == "active"
            ),
            None,
        )
        if offer is None:
            summary = ",".join(
                f"{o.get('status')}/{o.get('isOnDemandRefillApplicable')}"
                for o in offers[:5]
            )
            raise RuntimeError(
                "No active offer is eligible for on-demand refill "
                f"(offers={len(offers)}: {summary}). Portal offers may have changed."
            )
        packs = [p for p in offer.get("pack", []) if p.get("type") == "data"]
        if not packs:
            pack_count = len(offer.get("pack", []) or [])
            raise RuntimeError(
                f"No data pack found (pack entries={pack_count}). "
                "Portal pack shape may have changed."
            )
        return payload, offer, packs

    @staticmethod
    def _pack_kib(pack, field):
        """Read ALDI's whole-KiB fields, including decimal/exponent notation."""
        value = pack.get(field)
        if isinstance(value, bool):
            raise RuntimeError("Data pack has invalid allocated or used values.")
        try:
            kib = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise RuntimeError("Data pack has invalid allocated or used values.") from exc
        if (
            not kib.is_finite()
            or kib < 0
            or kib != kib.to_integral_value()
        ):
            raise RuntimeError("Data pack has invalid allocated or used values.")
        return int(kib)

    @staticmethod
    def _pack_kib_display(pack, field):
        """Parse a pack field for display only. Roaming grants can be fractional KiB."""
        value = pack.get(field)
        if isinstance(value, bool):
            return None
        try:
            kib = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return None
        if not kib.is_finite() or kib < 0:
            return None
        return kib

    @classmethod
    def remaining_kb(cls, packs):
        standard = next(
            (
                p
                for p in packs
                if p.get("balanceAttributeReference") != "dataGrantAmountFUP"
            ),
            packs[0] if packs else None,
        )
        if standard is None:
            raise RuntimeError("No data pack found.")
        if standard.get("unit") != "kilobytes":
            raise RuntimeError(f"Unexpected data unit: {standard.get('unit')!r}")
        return cls._pack_kib(standard, "allocated") - cls._pack_kib(standard, "used")

    @classmethod
    def pack_remaining(cls, pack):
        """Remaining KiB for one pack, as Decimal.

        The EU roaming grant uses fractional KiB, so it cannot go through
        _pack_kib. Returns None when a value cannot be read.
        """
        allocated = cls._pack_kib_display(pack, "allocated")
        used = cls._pack_kib_display(pack, "used")
        if allocated is None or used is None:
            return None
        return allocated - used

    @classmethod
    def eu_remaining_kb(cls, packs):
        """Remaining KiB of the EU fair-use grant, or None when absent."""
        roaming = next(
            (
                p
                for p in packs
                if p.get("balanceAttributeReference") == "dataGrantAmountFUP"
            ),
            None,
        )
        if roaming is None:
            return None
        return cls.pack_remaining(roaming)

    @staticmethod
    def _positive_offer_int(offer, field):
        value = offer.get(field)
        if isinstance(value, bool):
            raise RuntimeError(f"Offer has an invalid {field}.")
        try:
            val = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise RuntimeError(f"Offer has an invalid {field}.") from exc
        if not val.is_finite() or val <= 0 or val != val.to_integral_value():
            raise RuntimeError(f"Offer has an invalid {field}.")
        return int(val)

    @classmethod
    def _refill_applicable(cls, offer):
        return (
            offer.get("isOnDemandRefillApplicable") is True
            and offer.get("status") == "active"
        )

    @classmethod
    def _refill_threshold(cls, offer):
        return cls._positive_offer_int(offer, "refillThresholdValueUid")

    @classmethod
    def domestic_is_due(cls, offer, packs):
        """True when the German volume is at or below the refill threshold."""
        if not cls._refill_applicable(offer):
            return False
        return cls.remaining_kb(packs) <= cls._refill_threshold(offer)

    @classmethod
    def eu_is_due(cls, offer, packs):
        """True when the EU fair-use grant is at or below the refill threshold.

        ALDI's EU volume is a fair-use cap. EU usage also drains the German
        volume, which the refill restores, so this only fires when the cap
        itself runs low while German volume is still plentiful.
        """
        if not cls._refill_applicable(offer):
            return False
        remaining = cls.eu_remaining_kb(packs)
        if remaining is None:
            return False
        return remaining <= cls._refill_threshold(offer)

    @classmethod
    def refill_is_due(cls, offer, packs):
        return cls.domestic_is_due(offer, packs) or cls.eu_is_due(offer, packs)

    @classmethod
    def _refill_payload(cls, offer):
        required = (
            "offerId",
            "subscriptionId",
            "resourceId",
            "onDemandAmountValueUid",
            "refillThresholdValueUid",
        )
        missing = [field for field in required if not offer.get(field)]
        if missing:
            raise RuntimeError(f"Offer is missing refill fields: {', '.join(missing)}")
        amount = cls._positive_offer_int(offer, "onDemandAmountValueUid")
        threshold = cls._positive_offer_int(offer, "refillThresholdValueUid")
        return {
            "offerId": str(offer["offerId"]),
            "subscriptionId": str(offer["subscriptionId"]),
            "updateOfferResourceID": str(offer["resourceId"]),
            "amount": str(amount),
            "refillThresholdValue": str(threshold),
        }

    def _verify_refill(self, previous_remaining_kb, attempts=5, delay_seconds=2):
        for attempt in range(attempts):
            if attempt:
                time.sleep(delay_seconds)
            snapshot = self.get_offer_snapshot()
            if self.remaining_kb(snapshot[2]) > previous_remaining_kb:
                return snapshot
        raise RuntimeError(
            "Booking returned success, but the data balance did not increase."
        )

    def _otp_identifiers(self):
        phone = self._decode_msisdn()
        uid = self.session.cookies.get("user_id", "")
        if not phone or not uid:
            raise OtpRequired("ALDI did not provide the identifiers needed for OTP.")
        return phone, uid

    def _request_otp(self, phone, uid):
        try:
            self._portal_post_status(
                f"{BFF209}/v1/generateOtp",
                {"telephoneNumber": phone, "uid": uid},
            )
        except SessionDead:
            raise
        except requests.RequestException as exc:
            raise OtpRequired(
                "ALDI could not send the OTP. The process stopped to avoid repeated SMS messages."
            ) from exc

    def _read_otp(self, requested_at=None):
        if not self.otp_command:
            raise OtpRequired(
                "ALDI requires SMS verification, but no OTP provider is configured."
            )

        deadline = time.monotonic() + self.otp_timeout_seconds
        command_env = os.environ.copy()
        command_env["ALDITALK_OTP_REQUESTED_AT"] = str(
            int(time.time()) if requested_at is None else requested_at
        )
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                result = subprocess.run(
                    self.otp_command,
                    capture_output=True,
                    text=True,
                    timeout=max(1, min(15, remaining)),
                    check=False,
                    env=command_env,
                )
            except subprocess.TimeoutExpired:
                continue
            except OSError as exc:
                raise OtpRequired("The configured OTP provider could not start.") from exc

            candidate = result.stdout.strip()
            if result.returncode == 0 and re.fullmatch(r"\d{6}", candidate):
                return candidate

            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(2, remaining))

        raise OtpRequired(
            "The OTP provider did not return one six-digit code before the timeout."
        )

    def _validate_otp(self, phone, uid, otp):
        if not re.fullmatch(r"\d{6}", otp):
            raise OtpRequired("The OTP provider returned an invalid code.")
        try:
            self._portal_post_status(
                f"{BFF209}/v1/validateOtp",
                {"telephoneNumber": phone, "uid": uid, "otp": otp},
            )
        except SessionDead:
            raise
        except requests.RequestException as exc:
            raise OtpRequired(
                "ALDI rejected the OTP. The process stopped to avoid repeated attempts."
            ) from exc

    def book_one_gb(self):
        _, offer, packs = self.get_offer_snapshot()
        previous_remaining = self.remaining_kb(packs)
        if not self.refill_is_due(offer, packs):
            raise RuntimeError("Refill is not eligible at the current data balance.")

        bot_score = self._portal_get_json(f"{BFF209}/v1/offer/validateBotScore")
        otp_required = bot_score.get("botProtectionOtpRequired")
        if not isinstance(otp_required, bool):
            raise RuntimeError("The bot-protection response has an invalid OTP flag.")
        if otp_required:
            if not self.otp_command:
                raise OtpRequired(
                    "ALDI requires SMS verification, but no OTP provider is configured."
                )
            phone, uid = self._otp_identifiers()
            otp_requested_at = int(time.time())
            self._request_otp(phone, uid)
            otp = self._read_otp(otp_requested_at)
            self._validate_otp(phone, uid, otp)

        payload = self._refill_payload(offer)
        self._portal_post_json(f"{BFF209}/v1/offer/updateUnlimited", payload)
        snapshot = self._verify_refill(previous_remaining)
        amount_kb = self._positive_offer_int(offer, "onDemandAmountValueUid")
        record_booking(amount_kb, self.remaining_kb(snapshot[2]))
        print(f"Booked {amount_kb / KIB_PER_GB:g} GB and verified the new balance.")
        return snapshot

    def ensure_session(self):
        if self.session is None or self.contract_id is None:
            self.login()
            try:
                return self.get_offer_snapshot()
            except TransientPortalError as exc:
                print(f"Transient portal error ({exc}) - retrying once...")
                time.sleep(5)
                return self.get_offer_snapshot()
        try:
            return self.get_offer_snapshot()
        except TransientPortalError as exc:
            print(f"Transient portal error ({exc}) - retrying once...")
            time.sleep(5)
            try:
                return self.get_offer_snapshot()
            except TransientPortalError:
                print("Transient error persists - re-authenticating...")
                self.login()
                return self.get_offer_snapshot()
        except Exception as exc:
            print(f"Session check failed ({exc}) - re-authenticating...")
            self.login()
            return self.get_offer_snapshot()


class ChromeAldiTalk(AldiTalk):
    """Use a normal headed Chrome session, then call the portal API in that page."""

    def __init__(
        self,
        username,
        password,
        *,
        chrome_path=None,
        chrome_profile_path=DEFAULT_CHROME_PROFILE_PATH,
        otp_command=None,
        otp_timeout_seconds=120,
    ):
        super().__init__(
            username,
            password,
            otp_command=otp_command,
            otp_timeout_seconds=otp_timeout_seconds,
        )
        self.chrome_path = chrome_path
        self.chrome_profile_path = Path(chrome_profile_path)
        self._chrome_process = None
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None

    def _find_chrome(self):
        if self.chrome_path:
            configured = Path(self.chrome_path).expanduser()
            if configured.is_file():
                return str(configured)
            resolved = shutil.which(self.chrome_path)
            if resolved:
                return resolved
            raise RuntimeError(f"Chrome was not found at {self.chrome_path!r}.")

        names = (
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
        )
        for name in names:
            resolved = shutil.which(name)
            if resolved:
                return resolved

        candidates = []
        if sys.platform == "darwin":
            candidates.extend(
                [
                    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                    "/Applications/Chromium.app/Contents/MacOS/Chromium",
                ]
            )
        elif os.name == "nt":
            for root_name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
                root = os.environ.get(root_name)
                if root:
                    candidates.extend(
                        [
                            str(Path(root) / "Google/Chrome/Application/chrome.exe"),
                            str(Path(root) / "Chromium/Application/chrome.exe"),
                        ]
                    )
        candidates.append("/opt/google/chrome/google-chrome")
        for candidate in candidates:
            if Path(candidate).is_file():
                return candidate
        raise RuntimeError(
            "Google Chrome or Chromium is required. Set chrome_path in config.json."
        )

    @staticmethod
    def _free_local_port():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def _cleanup_stale_profile_locks(self):
        if not self.chrome_profile_path.exists():
            return
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            target = self.chrome_profile_path / name
            try:
                if target.is_symlink() or target.exists():
                    target.unlink()
            except OSError:
                pass

    def _start_browser(self):
        if self._page is not None and not self._page.is_closed():
            return
        if not os.environ.get("DISPLAY"):
            raise RuntimeError(
                "Browser mode requires a graphical desktop. DISPLAY is not set."
            )
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Install dependencies with: python3 -m pip install -r requirements.txt"
            ) from exc

        self.chrome_profile_path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            self.chrome_profile_path.chmod(0o700)
        chrome = self._find_chrome()
        port = self._free_local_port()
        args = [
            chrome,
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-allow-origins=http://127.0.0.1:{port}",
            f"--user-data-dir={self.chrome_profile_path}",
            "--profile-directory=Default",
            "--disable-extensions",
            # Never block on the Secret Service/keyring: in a headless
            # session no prompter can answer and navigation stalls.
            "--password-store=basic",
            "--use-mock-keychain",
            "--start-minimized",
            "--window-position=-32000,-32000",
            "--no-first-run",
            "--no-default-browser-check",
            "about:blank",
        ]
        try:
            self._cleanup_stale_profile_locks()
            popen_kwargs = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if os.name != "nt":
                popen_kwargs["start_new_session"] = True
            self._chrome_process = subprocess.Popen(args, **popen_kwargs)
            endpoint = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if self._chrome_process.poll() is not None:
                    raise RuntimeError("Chrome stopped during startup.")
                try:
                    response = requests.get(f"{endpoint}/json/version", timeout=1)
                    if response.status_code == 200:
                        break
                except requests.RequestException:
                    pass
                time.sleep(0.2)
            else:
                raise RuntimeError("Chrome did not open its local control port.")

            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.connect_over_cdp(endpoint)
            if not self._browser.contexts:
                raise RuntimeError("Chrome did not create a browser context.")
            self._context = self._browser.contexts[0]
            self._page = self._context.pages[-1]
            if self._page.evaluate("navigator.webdriver") is not False:
                raise RuntimeError(
                    "Chrome exposed browser automation. Headless mode is not supported."
                )
        except Exception:
            self.close()
            raise

    @staticmethod
    def _authenticated_portal_url(url):
        parsed = urlsplit(url)
        return (
            parsed.netloc == "www.alditalk-kundenportal.de"
            and parsed.path.startswith("/portal/auth/")
        )

    def _accept_cookie_dialog(self):
        self._page.evaluate(
            """() => {
                const visit = root => {
                    for (const element of root.querySelectorAll('*')) {
                        const text = (element.innerText || element.textContent || '').trim();
                        const isButton = element.tagName === 'BUTTON'
                            || element.getAttribute('role') === 'button';
                        if (isButton && (text === 'Akzeptieren'
                            || text === 'Alle akzeptieren')) {
                            element.click();
                        }
                        if (element.shadowRoot) visit(element.shadowRoot);
                    }
                };
                visit(document);
            }"""
        )

    def _login_diagnostics(self):
        """Best-effort login context without credentials for faster fixes."""
        try:
            url = self._page.url if self._page is not None else "no-page"
        except Exception:
            url = "unavailable"
        try:
            title = (
                self._page.evaluate("() => document.title || ''")
                if self._page is not None and not self._page.is_closed()
                else ""
            )
        except Exception:
            title = ""
        return f"url={url} title={title[:120]!r}"

    def _login_flow(self):
        self._start_browser()
        self._page.goto(OVERVIEW_URL, wait_until="domcontentloaded", timeout=60_000)
        if not self._authenticated_portal_url(self._page.url):
            try:
                self._page.wait_for_selector(
                    'input[autocomplete="username"], input[name*="user" i], '
                    'input[id*="user" i], input[type="tel"]:visible',
                    timeout=30_000,
                )
            except Exception as exc:
                raise RuntimeError(
                    "The login form is not available "
                    f"({self._login_diagnostics()}). Portal form may have changed."
                ) from exc
            self._accept_cookie_dialog()
            proof = self._page.locator(
                'input[name*="proof" i], input[id*="proof" i]'
            )
            if proof.count():
                self._page.wait_for_function(
                    "element => Boolean(element && element.value)",
                    arg=proof.first.element_handle(),
                    timeout=10_000,
                )
            self._page.locator(
                'input[autocomplete="username"], input[name*="user" i]:visible'
            ).first.fill(self.username)
            self._page.locator(
                'input[autocomplete="current-password"], '
                'input[type="password"]:visible'
            ).first.fill(self.password)
            buttons = self._page.locator("one-button:visible, button:visible")
            login_button = next(
                (
                    buttons.nth(index)
                    for index in range(buttons.count())
                    if " ".join(buttons.nth(index).inner_text().split())
                    in ("Anmelden", "Login", "Einloggen")
                ),
                None,
            )
            if login_button is None:
                raise RuntimeError(
                    "The login button is not available "
                    f"({self._login_diagnostics()}). Portal form may have changed."
                )
            # Usercentrics can cover the component after its consent action
            # runs. Invoke ALDI's component handler without a pointer event.
            login_button.evaluate("element => element.click()")

            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if self._authenticated_portal_url(self._page.url):
                    break
                failed = self._page.locator('[role="alert"]').filter(
                    has_text="Anmeldung fehlgeschlagen"
                )
                if failed.count() and failed.first.is_visible():
                    raise LoginRejected("The portal rejected the login.")
                failed_en = self._page.locator('[role="alert"]').filter(
                    has_text="login failed"
                )
                if failed_en.count() and failed_en.first.is_visible():
                    raise LoginRejected("The portal rejected the login.")
                if (
                    self._chrome_process is not None
                    and self._chrome_process.poll() is not None
                ):
                    raise RuntimeError("Chrome stopped during login.")
                time.sleep(0.25)
            else:
                raise RuntimeError(
                    "The browser login did not reach the portal "
                    f"({self._login_diagnostics()}). Portal flow may have changed."
                )

        self._page.wait_for_load_state("domcontentloaded", timeout=30_000)
        for attempt in range(3):
            try:
                self.contract_id = self._get_contract_id()
                break
            except Exception as exc:
                if attempt == 2:
                    raise RuntimeError(
                        f"Login reached the portal but contract lookup failed: "
                        f"{exc} ({self._login_diagnostics()})"
                    ) from exc
                time.sleep(1)

    def login(self, max_attempts=2):
        last_exc = None
        for attempt in range(1, max_attempts + 1):
            try:
                self.close()
                self._login_flow()
                print("Logged in with headed Chrome.")
                return
            except (LoginRejected, SessionDead):
                self.close()
                raise
            except Exception as exc:
                self.close()
                last_exc = exc
                if attempt < max_attempts:
                    time.sleep(2)
        raise RuntimeError(f"Browser login failed: {last_exc}") from last_exc

    def _browser_request(self, method, path, *, params=None, body=None):
        if self._page is None or self._page.is_closed():
            raise SessionDead("The browser page is not available.")
        url = PORTAL_BASE + path
        if params:
            url = f"{url}?{urlencode(params)}"
        attempts = 2 if method.lower() == "get" else 1
        for attempt in range(attempts):
            try:
                result = self._page.evaluate(
                    """async ({method, url, body}) => {
                        const options = {
                            method,
                            credentials: 'include',
                            cache: 'no-store',
                            headers: {'Accept': 'application/json, text/plain, */*'},
                        };
                        if (body !== null) {
                            options.headers['Content-Type'] = 'application/json';
                            options.body = JSON.stringify(body);
                        }
                        try {
                            const response = await fetch(url, options);
                            return {
                                status: response.status,
                                url: response.url,
                                contentType: response.headers.get('content-type') || '',
                                text: await response.text(),
                            };
                        } catch (error) {
                            return {error: String(error)};
                        }
                    }""",
                    {"method": method.upper(), "url": url, "body": body},
                )
                break
            except Exception as exc:
                if attempt + 1 == attempts or self._page.is_closed():
                    raise SessionDead("The browser session is unavailable.") from exc
                try:
                    self._page.wait_for_load_state(
                        "domcontentloaded", timeout=10_000
                    )
                except Exception as wait_exc:
                    raise SessionDead("The browser session is unavailable.") from wait_exc

        if result.get("error") and method.lower() == "get":
            raise SessionDead(f"Portal read failed on {path}.")
        if result.get("error"):
            raise TransientPortalError(
                f"Portal request failed on {path} (transient)."
            )
        status = int(result.get("status", 0))
        final_url = result.get("url", "")
        content_type = result.get("contentType", "")
        if (
            status == 490
            or status in (401, 403)
            or AUTH_BASE in final_url
            or "/signin" in final_url
        ):
            raise SessionDead(f"HTTP {status} on {path}")
        if status == 429 or 500 <= status < 600:
            raise TransientPortalError(
                f"Portal returned HTTP {status} on {path} (transient)."
            )
        if not 200 <= status < 300:
            raise RuntimeError(f"Portal returned HTTP {status} on {path}.")
        if "text/html" in content_type:
            raise SessionDead(f"Portal returned a login page on {path}")
        return result

    def _portal_request_json(self, method, path, *, params=None, body=None):
        result = self._browser_request(method, path, params=params, body=body)
        try:
            return json.loads(result.get("text", ""))
        except (TypeError, ValueError) as exc:
            raise TransientPortalError(
                f"Portal returned invalid JSON on {path} (transient)."
            ) from exc

    def _portal_post_status(self, path, body):
        return self._browser_request("post", path, body=body)["status"]

    def _cookie_value(self, name):
        if self._context is None:
            return ""
        try:
            cookies = self._context.cookies([PORTAL_BASE, AUTH_BASE])
        except Exception as exc:
            raise SessionDead("The browser cookies are unavailable.") from exc
        return next((cookie["value"] for cookie in cookies if cookie["name"] == name), "")

    def _decode_msisdn(self):
        value = self._cookie_value("lgrs_id")
        if not value:
            return ""
        try:
            return base64.b64decode(value + "=" * (-len(value) % 4)).decode()
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return ""

    def _otp_identifiers(self):
        phone = self._decode_msisdn()
        uid = self._cookie_value("user_id")
        if not phone or not uid:
            raise OtpRequired("ALDI did not provide the identifiers needed for OTP.")
        return phone, uid

    def _request_otp(self, phone, uid):
        try:
            self._portal_post_status(
                f"{BFF209}/v1/generateOtp",
                {"telephoneNumber": phone, "uid": uid},
            )
        except SessionDead:
            raise
        except RuntimeError as exc:
            raise OtpRequired(
                "ALDI could not send the OTP. The process stopped to avoid repeated SMS messages."
            ) from exc

    def _validate_otp(self, phone, uid, otp):
        if not re.fullmatch(r"\d{6}", otp):
            raise OtpRequired("The OTP provider returned an invalid code.")
        try:
            self._portal_post_status(
                f"{BFF209}/v1/validateOtp",
                {"telephoneNumber": phone, "uid": uid, "otp": otp},
            )
        except SessionDead:
            raise
        except RuntimeError as exc:
            raise OtpRequired(
                "ALDI rejected the OTP. The process stopped to avoid repeated attempts."
            ) from exc

    def ensure_session(self):
        if self._page is None or self._page.is_closed() or self.contract_id is None:
            self.login()
            try:
                return self.get_offer_snapshot()
            except TransientPortalError as exc:
                print(f"Transient portal error ({exc}) - retrying once...")
                time.sleep(5)
                try:
                    return self.get_offer_snapshot()
                except Exception:
                    self.close()
                    raise
            except Exception:
                self.close()
                raise
        try:
            return self.get_offer_snapshot()
        except TransientPortalError as exc:
            print(f"Transient portal error ({exc}) - retrying once...")
            time.sleep(5)
            try:
                return self.get_offer_snapshot()
            except TransientPortalError as retry_exc:
                print(
                    f"Session check failed ({retry_exc}) - restarting Chrome "
                    "and re-authenticating..."
                )
            except Exception as exc2:
                print(
                    f"Session check failed ({exc2}) - restarting Chrome "
                    "and re-authenticating..."
                )
            self.close()
            self.login()
            try:
                return self.get_offer_snapshot()
            except Exception:
                self.close()
                raise
        except Exception as exc:
            print(
                f"Session check failed ({exc}) - restarting Chrome and re-authenticating..."
            )
            self.close()
            self.login()
            try:
                return self.get_offer_snapshot()
            except Exception:
                self.close()
                raise

    def close(self):
        browser, playwright, process = (
            self._browser,
            self._playwright,
            self._chrome_process,
        )
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        self._chrome_process = None
        self.contract_id = None
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass
        if process is not None and process.poll() is None:
            try:
                if os.name != "nt" and hasattr(os, "killpg"):
                    pgid = os.getpgid(process.pid)
                    os.killpg(pgid, signal.SIGTERM)
                else:
                    process.terminate()
            except (ProcessLookupError, OSError):
                pass
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    if os.name != "nt" and hasattr(os, "killpg"):
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    else:
                        process.kill()
                except (ProcessLookupError, OSError):
                    pass
                try:
                    process.wait(timeout=2)
                except (subprocess.TimeoutExpired, OSError):
                    pass
        self._cleanup_stale_profile_locks()


def cmd_check(client):
    payload, offer, packs = client.ensure_session()
    rem = client.remaining_kb(packs)
    print(f"Offer: {offer.get('offerName')}  status={offer.get('status')}")
    for p in packs:
        tag = (
            "roaming"
            if p.get("balanceAttributeReference") == "dataGrantAmountFUP"
            else "domestic"
        )
        a = client._pack_kib_display(p, "allocated")
        u = client._pack_kib_display(p, "used")
        if a is None or u is None:
            print(f"  [{tag}] n/a (portal value is not whole KiB)")
            continue
        print(
            f"  [{tag}] left={(a - u) / KIB_PER_GB:.2f} GB of {a / KIB_PER_GB:.2f} GB"
        )
    print(f"Balance: {payload.get('totalBalance')} EUR")
    print(f"Remaining (domestic): {rem / KIB_PER_GB:.2f} GB")


def cmd_book(client):
    _, _, packs = client.ensure_session()
    print(f"Remaining before booking: {client.remaining_kb(packs) / KIB_PER_GB:.2f} GB")
    _, _, packs = client.book_one_gb()
    print(f"Remaining after booking:  {client.remaining_kb(packs) / KIB_PER_GB:.2f} GB")


def spread_first_cycle():
    """Wait a random 0-FIRST_CYCLE_SPREAD_SECONDS before the first cycle.

    A reboot or the daily self-update starts every watcher within the same
    second. The delay keeps their portal logins apart as accounts are added.
    """
    time.sleep(JITTER_RANDOM.uniform(0, FIRST_CYCLE_SPREAD_SECONDS))


def cmd_watch(cfg, client):
    interval = int(cfg.get("watch_interval_seconds", 3600))
    jitter = float(cfg.get("jitter_fraction", 0.2))
    alerts = cfg.get("alerts")
    failures = 0
    while True:
        try:
            _, offer, packs = client.ensure_session()
            rem = client.remaining_kb(packs)
            eu = client.eu_remaining_kb(packs)
            line = f"[{time.strftime('%F %T')}] {rem / KIB_PER_GB:.2f} GB remaining"
            if eu is not None:
                line += f" (EU: {float(eu) / KIB_PER_GB:.2f} GB)"
            print(line)
            record_watch_success(rem)
            stalled = bool(read_watch_state().get("eu_refill_stalled"))
            domestic_due = client.domestic_is_due(offer, packs)
            eu_due = client.eu_is_due(offer, packs)
            if stalled and not eu_due:
                stalled = False
                write_watch_state(eu_refill_stalled=False)
            if domestic_due or (eu_due and not stalled):
                if eu_due and not domestic_due:
                    print(
                        "EU roaming volume at or below the refill threshold, booking..."
                    )
                else:
                    print("At or below the refill threshold, booking...")
                _, _, packs_after = client.book_one_gb()
                rem_after = client.remaining_kb(packs_after)
                eu_after = client.eu_remaining_kb(packs_after)
                stalled_after = client.eu_is_due(
                    offer, packs_after
                ) and not client.domestic_is_due(offer, packs_after)
                record_watch_success(rem_after, eu_refill_stalled=stalled_after)
                if alerts and alerts["on_booking"]:
                    body = alert_header(cfg) + (
                        f"Booked 1 GB at {time.strftime('%F %T')}.\n"
                        f"German volume: {rem / KIB_PER_GB:.2f} -> "
                        f"{rem_after / KIB_PER_GB:.2f} GB.\n"
                    )
                    if eu_after is not None:
                        before = (
                            f"{float(eu) / KIB_PER_GB:.2f} GB"
                            if eu is not None
                            else "n/a"
                        )
                        body += (
                            f"EU roaming volume: {before} -> "
                            f"{float(eu_after) / KIB_PER_GB:.2f} GB.\n"
                        )
                    send_alert(alerts, alert_subject(cfg, "refill booked"), body)
                if stalled_after and not stalled and alerts and alerts["on_failure"]:
                    send_error_alert(
                        alerts,
                        alert_subject(
                            cfg, "EU roaming volume did not rise after a refill"
                        ),
                        alert_header(cfg)
                        + f"A free 1 GB refill was booked at {time.strftime('%F %T')}, "
                        f"but the EU volume stayed at "
                        f"{float(eu_after) / KIB_PER_GB:.2f} GB.\n"
                        "German volume refills still run. EU-only refills are off "
                        "until the EU volume rises again.\n"
                        "ALDI can charge a surcharge past the EU fair-use limit. "
                        "Check the portal if you travel in the EU.\n",
                    )
            failures = 0
        except LoginRejected as e:
            record_watch_error(f"login rejected: {e}")
            send_failure_alert(
                alerts,
                cfg,
                "login rejected",
                f"The watcher exited at {time.strftime('%F %T')}.\n{e}\n"
                "Check username/password in config.json, then restart the service.\n",
            )
            sys.exit(f"FATAL credentials rejected: {e}")
        except OtpRequired as e:
            record_watch_error(f"OTP required: {e}")
            send_failure_alert(
                alerts,
                cfg,
                "SMS verification required",
                f"The watcher stopped at {time.strftime('%F %T')}.\n{e}\n"
                "Log in once through the portal on a phone or browser to clear it, "
                "then restart the service.\n",
            )
            sys.exit(f"FATAL OTP automation stopped: {e}")
        except (SessionDead, RuntimeError, requests.RequestException, ValueError) as e:
            failures += 1
            record_watch_error(str(e))
            wait = BACKOFF_STEPS[min(failures - 1, len(BACKOFF_STEPS) - 1)]
            print(f"[{time.strftime('%F %T')}] Error ({e}); backing off {wait}s")
            if alerts and failures == alerts["failure_threshold"]:
                next_try = time.strftime(
                    "%F %T", time.localtime(time.time() + wait)
                )
                send_failure_alert(
                    alerts,
                    cfg,
                    f"watcher failing ({failures} consecutive cycles)",
                    f"Last error at {time.strftime('%F %T')}:\n{e}\n"
                    f"Next attempt around {next_try}.\n"
                    "The watcher keeps retrying with backoff. No action is needed "
                    "unless this repeats.\n",
                )
            time.sleep(wait)
            continue
        time.sleep(interval * (1 + JITTER_RANDOM.uniform(-jitter, jitter)))


def cmd_probe(client):
    start = time.time()
    print("Probing session lifetime (read-only, every 5 min). Ctrl+C to stop.")
    while True:
        try:
            _, _, packs = client.ensure_session()
            hours = (time.time() - start) / 3600
            print(
                f"[{time.strftime('%F %T')}] alive ({client.remaining_kb(packs) / KIB_PER_GB:.2f} GB) - uptime {hours:.2f} h"
            )
        except (SessionDead, RuntimeError, requests.RequestException, ValueError) as e:
            print(
                f"[{time.strftime('%F %T')}] session ended after {(time.time() - start) / 3600:.2f} h: {e}"
            )
            return
        time.sleep(300)


def main():
    usage = "Usage: aldi.py check|book|watch|probe   (check/probe are read-only)"
    if len(sys.argv) != 2 or sys.argv[1] not in ("check", "book", "watch", "probe"):
        sys.exit(usage)
    signal.signal(signal.SIGTERM, request_shutdown)
    cfg = load_config()
    common = {
        "otp_command": cfg["otp_command"],
        "otp_timeout_seconds": cfg["otp_timeout_seconds"],
    }
    if cfg["transport"] == "browser":
        client = ChromeAldiTalk(
            cfg["username"],
            cfg["password"],
            chrome_path=cfg["chrome_path"],
            chrome_profile_path=cfg["chrome_profile_path"],
            **common,
        )
    else:
        client = AldiTalk(cfg["username"], cfg["password"], **common)
    process_lock = (
        acquire_watch_lock()
        if cfg["transport"] == "browser" or sys.argv[1] in ("book", "watch")
        else None
    )
    if sys.argv[1] == "watch":
        spread_first_cycle()
    try:
        {
            "check": lambda: cmd_check(client),
            "book": lambda: cmd_book(client),
            "watch": lambda: cmd_watch(cfg, client),
            "probe": lambda: cmd_probe(client),
        }[sys.argv[1]]()
    except LoginRejected as e:
        sys.exit(f"FATAL credentials rejected: {e}")
    except OtpRequired as e:
        sys.exit(f"FATAL OTP automation stopped: {e}")
    except SessionDead as e:
        sys.exit(f"\nSession could not be established.\n{e}")
    except (RuntimeError, requests.RequestException, ValueError) as e:
        sys.exit(f"FATAL: {e}")
    except KeyboardInterrupt:
        print("Stopped.")
    finally:
        close = getattr(client, "close", None)
        if close is not None:
            close()
        if process_lock is not None:
            process_lock.close()


if __name__ == "__main__":
    main()

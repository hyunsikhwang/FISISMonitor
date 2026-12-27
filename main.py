"""Quarterly FISIS monitor with an at-least-once notification outbox."""
import json
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()
API_KEY = os.getenv('FISIS_API_KEY')
BASE_URL = 'https://fisis.fss.or.kr/openapi/statisticsInfoSearch.json'
NTFY_TOPIC = os.getenv('NTFY_TOPIC', 'stock-info')
LAST_MONTH_FILE = Path('last_month.txt')
STATE_FILE = Path('monitor_state.json')
KEEP_ALIVE_FILE = Path('keep_alive.txt')
KST = timezone(timedelta(hours=9))
FISIS_RETRY_DELAYS = (5, 15, 30, 60)


class MonitorError(Exception):
    """A failed check or notification, never equivalent to no data."""


def get_kst_now():
    return datetime.now(KST)


def valid_quarter(month):
    return isinstance(month, str) and re.fullmatch(r'[1-9][0-9]{3}(03|06|09|12)', month) is not None


def next_quarter(month):
    year, m = int(month[:4]), int(month[4:])
    return f'{year + (m == 12):04d}{3 if m == 12 else m + 3:02d}'


def quarters_after(month, current):
    month = next_quarter(month)
    while month <= current:
        yield month
        month = next_quarter(month)


def atomic_write(path, content):
    path = Path(path)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as f:
            tmp = f.name
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def load_state():
    if not STATE_FILE.exists():
        # Trust the existing legacy checkpoint; never silently reset corrupt state.
        checkpoint = LAST_MONTH_FILE.read_text(encoding='utf-8').strip()
        state = {'checkpoint': checkpoint, 'delivered': [], 'pending': {}}
    else:
        state = json.loads(STATE_FILE.read_text(encoding='utf-8'))
    if not isinstance(state, dict):
        raise MonitorError('invalid state object')
    checkpoint = state.get('checkpoint')
    delivered, pending = state.get('delivered'), state.get('pending')
    if (not valid_quarter(checkpoint) or not isinstance(delivered, list)
            or not isinstance(pending, dict)
            or any(not valid_quarter(m) or m <= checkpoint for m in delivered)
            or len(set(delivered)) != len(delivered)
            or any(not valid_quarter(m) or m <= checkpoint or not isinstance(v, str)
                   or not v for m, v in pending.items())
            or set(delivered) & set(pending)):
        raise MonitorError('invalid checkpoint/outbox state')
    return state


def save_state(state):
    # JSON is authoritative; last_month.txt is a backwards-compatible mirror.
    atomic_write(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + '\n')
    atomic_write(LAST_MONTH_FILE, state['checkpoint'] + '\n')


def request_with_retry(method, url, *, retry_delays=(1, 2), **kwargs):
    for delay in (*retry_delays, None):
        try:
            response = method(url, **kwargs)
        except requests.exceptions.RequestException as exc:
            # Do not log exceptions containing the request URL/API key.
            reason = type(exc).__name__
        else:
            code = response.status_code
            if 200 <= code < 300:
                return response
            reason = f'HTTP {code}'
            if code not in (408, 429) and not 500 <= code < 600:
                raise MonitorError(reason)
        if delay is None:
            raise MonitorError(f'{reason} ({len(retry_delays) + 1} attempts)')
        time.sleep(delay)


def classify_response(data):
    """Only a confirmed successful response with an empty list means no data."""
    if not isinstance(data, dict) or not isinstance(data.get('result'), dict):
        raise MonitorError('invalid FISIS response: missing result')
    result = data['result']
    code = result.get('err_cd')
    if code != '000':
        safe_code = code if isinstance(code, str) and re.fullmatch(r'\d{3}', code) else 'unknown'
        raise MonitorError(f'FISIS err_cd={safe_code}')
    rows = result.get('list')
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not row for row in rows):
        raise MonitorError('invalid FISIS response: malformed list')
    return rows


def call_fisis_api(month):
    if not API_KEY:
        raise MonitorError('FISIS_API_KEY is missing')
    params = {'auth': API_KEY, 'accountCd': 'A', 'financeCd': '0010635',
              'listNo': 'SI021', 'lang': 'kr', 'term': 'Q',
              'startBaseMm': month, 'endBaseMm': month}
    response = request_with_retry(requests.get, BASE_URL, params=params, timeout=15,
                                  retry_delays=FISIS_RETRY_DELAYS)
    try:
        data = response.json()
    except ValueError:
        raise MonitorError('invalid FISIS JSON') from None
    return classify_response(data)


def notification_message(month, rows):
    item = rows[0]
    return (f"새로운 FISIS 데이터가 등록되었습니다.\n\n"
            f"대상: {item.get('finance_nm', '금융기관')}\n기준월: {month}\n"
            f"항목: {item.get('account_nm', '항목')}\n값: {item.get('a', '값 없음')}\n"
            f"알림 ID: FISIS-0010635-SI021-{month}")


def send_ntfy_notification(month, message):
    payload = {'topic': NTFY_TOPIC, 'message': message,
               'title': 'FISIS 데이터 업데이트 알림', 'priority': 3,
               'tags': ['chart_with_upwards_trend', 'moneybag']}
    request_with_retry(requests.post, 'https://ntfy.sh/', json=payload, timeout=10)
    print(f'{month}: ntfy accepted')


def advance_checkpoint(state):
    delivered = set(state['delivered'])
    while next_quarter(state['checkpoint']) in delivered:
        month = next_quarter(state['checkpoint'])
        delivered.remove(month)
        state['checkpoint'] = month
    state['delivered'] = sorted(delivered)


def warn_stale_run():
    if not KEEP_ALIVE_FILE.exists():
        print('::warning::No previous successful run timestamp')
        return
    stamp = KEEP_ALIVE_FILE.read_text(encoding='utf-8').strip().removeprefix('Last run: ')
    try:
        try:
            previous = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
        except ValueError:
            previous = datetime.strptime(stamp, '%a %b %d %H:%M:%S UTC %Y').replace(tzinfo=timezone.utc)
        if previous.tzinfo is None:
            raise ValueError('missing timezone')
        elapsed = (datetime.now(timezone.utc) - previous).total_seconds() / 3600
        if elapsed > 2:
            print(f'::warning::Last successful monitor was {elapsed:.2f} hours ago')
    except ValueError:
        print('::warning::Unrecognized previous run timestamp')


def monitor_fisis_data():
    if not API_KEY:
        raise MonitorError('FISIS_API_KEY is missing')
    state = load_state()
    current = get_kst_now().strftime('%Y%m')
    if state['checkpoint'] > current or any(m > current for m in state['delivered'] + list(state['pending'])):
        raise MonitorError('state contains a future quarter')
    errors = []
    # A later successful quarter must not close an earlier unresolved quarter.
    months = list(quarters_after(state['checkpoint'], current))
    for month in months:
        if month <= state['checkpoint'] or month in state['delivered']:
            continue
        operation = 'FISIS lookup'
        try:
            if month not in state['pending']:
                rows = call_fisis_api(month)
                if not rows:
                    print(f'{month}: NO_DATA (confirmed empty list)')
                    continue
                state['pending'][month] = notification_message(month, rows)
                save_state(state)
                print(f'{month}: DATA, notification pending')
            operation = 'ntfy notification'
            send_ntfy_notification(month, state['pending'][month])
        except MonitorError as exc:
            print(f'::error::{month}: {operation}: {exc}')
            errors.append(month)
            continue
        del state['pending'][month]
        state['delivered'].append(month)
        advance_checkpoint(state)
        save_state(state)
    print(f"checkpoint={state['checkpoint']}, pending={sorted(state['pending'])}, delivered_ahead={state['delivered']}")
    if errors:
        raise MonitorError('Unresolved checks/notifications: ' + ', '.join(errors))


if __name__ == '__main__':
    try:
        warn_stale_run()
        monitor_fisis_data()
    except (MonitorError, OSError, ValueError) as exc:
        # State errors are fatal; the workflow still persists completed progress.
        print(f'::error::{type(exc).__name__}: {exc}' if isinstance(exc, MonitorError)
              else f'::error::State or I/O failure ({type(exc).__name__})')
        raise SystemExit(1)

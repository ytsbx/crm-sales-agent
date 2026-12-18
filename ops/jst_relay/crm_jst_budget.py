"""Install next to the JST bridge on the actual API egress host. No credentials or order data."""
import fcntl
import json
from pathlib import Path
import time
from contextlib import contextmanager

STATE = Path('/var/lib/crm-jst-budget')


class Busy(RuntimeError):
    pass


def throttled(response):
    if response.status_code == 429:
        return True
    try:
        data = response.json()
    except ValueError:
        return False
    if not isinstance(data, dict) or str(data.get('code')) == '0':
        return False
    message = str(data.get('msg') or data.get('message') or '').lower()
    return str(data.get('code')) == '429' or any(word in message for word in (
        '限流', '调用频率', '频率超限', '请求过于频繁', '访问频繁', '并发超限', 'too many requests', 'rate limit'))


@contextmanager
def state(folder):
    # Root provisions a non-writable directory with group-writable regular files.
    with (folder / 'state').open('r+') as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        obj = json.load(file)
        yield obj
        file.seek(0)
        json.dump(obj, file)
        file.truncate()
        file.flush()


def reserve(folder, write):
    with state(folder) as data:
        now = time.time()
        if data.get('until', 0) > now:
            raise Busy('聚水潭接口冷却中')
        recent = [(t, w) for t, w in data.get('calls', []) if t > now - 60]
        reads = [t for t, w in recent if not w]
        if len(recent) >= 80 or (not write and len(reads) >= 60):
            raise Busy('聚水潭调用预算已用完')
        delay = max(0, recent[-1][0] + .26 - now) if recent else 0
        if reads and not write:
            delay = max(delay, reads[-1] + 1.01 - now)
        if delay > 0:
            return delay
        data['calls'] = recent + [(now, write)]
        return 0


@contextmanager
def permit(folder, write):
    stop = time.monotonic() + (2 if write else 8)
    while time.monotonic() < stop:
        delay = .1
        for index in ([3] if write else [0, 1, 2]):
            with (folder / str(index)).open('r+') as slot:
                try:
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                delay = reserve(folder, write)
                if not delay:
                    yield
                    return
                break
        time.sleep(min(delay, max(0, stop-time.monotonic())))
    raise Busy('聚水潭调用排队超时')


def guard(client, *, write=False, folder=STATE):
    # Charge HTTP calls, not helper invocations (one helper can request multiple pages).
    transport = client._client
    send = transport.send

    def limited(*args, **kwargs):
        with permit(folder, write):
            response = send(*args, **kwargs)
            if throttled(response):
                with state(folder) as data:
                    now = time.time()
                    level = min(5, data.get('level', 0)+1) if now-data.get('last', 0)<900 else 1
                    raw = response.headers.get('Retry-After', '')
                    retry = int(raw) if raw.isdigit() and len(raw)<=6 else 0
                    data.update(last=now, level=level, until=max(data.get("until", 0), now+max(60*2**(level-1), retry)))
                if not write:
                    raise Busy('聚水潭要求降低调用频率')
            # Never replay writes. Keep the original response for receipt reconciliation.
            return response

    transport.send = limited
    return client

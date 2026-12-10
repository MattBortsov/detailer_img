#!/usr/bin/env python3
"""Read-only fill monitor. Durable cursors, deduplication and Telegram outbox."""
import argparse
from datetime import datetime, timezone, timedelta
from decimal import Decimal
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import time
import urllib.error
import urllib.request

LOG = logging.getLogger('hl-watch')
API = 'https://api.hyperliquid.xyz/info'
D = Decimal
TZ = timezone(timedelta(hours=7))


class RequestFailed(Exception):
    def __init__(self, message, retry_after=30):
        super().__init__(message)
        self.retry_after = retry_after


def post(url, payload):
    request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                    headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        retry = 30
        try:
            retry = int(json.loads(exc.read()).get('parameters', {}).get('retry_after', 30))
        except (ValueError, TypeError):
            pass
        raise RequestFailed('HTTP status '+str(exc.code), retry) from None
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        # Never log urllib exception text: Telegram URLs contain the token.
        raise RequestFailed(type(exc).__name__) from None


def connect_db(path):
    db = sqlite3.connect(path)
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS cursors(wallet TEXT PRIMARY KEY, since_ms INTEGER NOT NULL, checked_ms INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS seen(id TEXT PRIMARY KEY, time_ms INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, text TEXT NOT NULL, created_ms INTEGER NOT NULL,
            sent_ms INTEGER, telegram_id INTEGER, attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    ''')
    db.commit()
    return db


def identity(wallet, fill):
    data = [wallet, fill['coin'], fill['time'], fill['tid'], fill.get('hash', '')]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def transitions(fill):
    """Classify by signed base quantity, never by a changing dollar valuation."""
    if fill.get('dir') in ('Buy', 'Sell') or fill['coin'].startswith('@') or '/' in fill['coin']:
        return []
    before = D(fill['startPosition'])
    size = D(fill['sz'])
    if size <= 0 or fill['side'] not in ('B', 'A'):
        raise ValueError('Invalid fill')
    after = before + (size if fill['side'] == 'B' else -size)
    side = lambda value: 'LONG' if value > 0 else 'SHORT'
    def event(action, direction, qty, start, end):
        return {'action': action, 'side': direction, 'qty': str(qty), 'before': str(start),
                'after': str(end), 'px': fill['px'], 'coin': fill['coin'], 'time': fill['time']}
    if before == 0:
        return [event('open', side(after), abs(after), before, after)]
    if after == 0:
        return [event('close', side(before), abs(before), before, after)]
    if before * after < 0:
        return [event('close', side(before), abs(before), before, D(0)),
                event('open', side(after), abs(after), D(0), after)]
    action = 'increase' if abs(after) > abs(before) else 'reduce'
    return [event(action, side(after), abs(after-before), before, after)]


def amount(value):
    return f'{D(value):,.8f}'.rstrip('0').rstrip('.')


def messages(wallet, events):
    groups = []
    for event in events:
        key = (event['coin'], event['action'], event['side'])
        if groups and groups[-1]['key'] == key:
            group = groups[-1]
            group['qty'] += D(event['qty'])
            group['notional'] += D(event['qty']) * D(event['px'])
            group['after'] = event['after']
            group['time'] = event['time']
            group['count'] += 1
        else:
            groups.append(dict(key=key, **event, count=1,
                               notional=D(event['qty'])*D(event['px'])))
            groups[-1]['qty'] = D(event['qty'])
    actions = {'open':'ОТКРЫЛ', 'increase':'УВЕЛИЧИЛ', 'reduce':'СОКРАТИЛ', 'close':'ЗАКРЫЛ'}
    result = []
    for g in groups:
        stamp = datetime.fromtimestamp(g['time']/1000, TZ).strftime('%d.%m %H:%M:%S')
        price = g['notional'] / g['qty']
        result.append(
            f"Кит {wallet['label']} · {actions[g['action']]} {g['side']} {g['coin']}\n"
            f"Объём изменения: {amount(g['qty'])} ≈ ${g['notional']:,.0f}\n"
            f"Размер позиции: {amount(abs(D(g['before'])))} → {amount(abs(D(g['after'])))}\n"
            f"Средняя цена исполнения: {amount(price)}\n"
            f"Время: {stamp} (UTC+7) · исполнений: {g['count']}\n"
            f"https://app.hyperliquid.xyz/explorer/address/{wallet['address']}"
        )
    return result


def fetch_fills(address, start, end):
    """Bisect full pages, preserving all fills at timestamp boundaries."""
    data = post(API, {'type':'userFillsByTime', 'user':address,
                     'startTime':start, 'endTime':end, 'aggregateByTime':False})
    if not isinstance(data, list):
        raise RequestFailed('Unexpected Hyperliquid response')
    if len(data) >= 2000:
        if start >= end:
            raise RequestFailed('Too many fills in one millisecond; manual reconciliation needed', 300)
        middle = (start + end)//2
        return fetch_fills(address, start, middle) + fetch_fills(address, middle+1, end)
    return data


def collect(db, wallet, now_ms):
    address = wallet['address']
    cursor = db.execute('SELECT since_ms,checked_ms FROM cursors WHERE wallet=?', (address,)).fetchone()
    if cursor is None:
        fetch_fills(address, now_ms-1, now_ms)
        with db:
            db.execute('INSERT INTO cursors VALUES (?,?,?)', (address, now_ms, now_ms))
        LOG.info('Baseline initialized for %s', wallet['label'])
        return 0
    since, checked = cursor
    start = max(since, checked - 120000)
    # Bounded windows prevent broad queries silently losing history beyond API retention.
    end = min(now_ms, start + 3600000)
    fills = sorted(fetch_fills(address, start, end), key=lambda x:(x['time'], x['tid']))
    events = []
    with db:
        for fill in fills:
            if not start <= fill['time'] <= end:
                raise ValueError('Unexpected fill timestamp')
            fill_id = identity(address, fill)
            if db.execute('SELECT 1 FROM seen WHERE id=?', (fill_id,)).fetchone():
                continue
            events.extend(transitions(fill))
            db.execute('INSERT INTO seen VALUES (?,?)', (fill_id, fill['time']))
        for text in messages(wallet, events):
            db.execute('INSERT INTO outbox(text,created_ms) VALUES (?,?)', (text, now_ms))
        db.execute('UPDATE cursors SET checked_ms=? WHERE wallet=?', (end, address))
    return len(events)


def deliver(db, token, chat_id, limit=15):
    rows = db.execute('SELECT id,text FROM outbox WHERE sent_ms IS NULL AND retry_at<=? ORDER BY id LIMIT ?',
                      (time.time(), limit)).fetchall()
    for row_id, text in rows:
        try:
            result = post('https://api.telegram.org/bot'+token+'/sendMessage',
                          {'chat_id':chat_id, 'text':text, 'link_preview_options':{'is_disabled':True}})
            if not result.get('ok'):
                raise RequestFailed('Telegram rejected message')
            with db:
                db.execute('UPDATE outbox SET sent_ms=?,telegram_id=? WHERE id=?',
                           (int(time.time()*1000), result['result']['message_id'], row_id))
            time.sleep(1.1)
        except RequestFailed as exc:
            with db:
                db.execute('UPDATE outbox SET attempts=attempts+1,retry_at=? WHERE id=?',
                           (time.time()+max(30,exc.retry_after),row_id))
            LOG.warning('Telegram delivery pending: %s', exc)
            break


def run(config, state_dir, once=False, announce=False, dry_run=False):
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = (state_dir/'monitor.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    db = connect_db(state_dir/'state.sqlite3')
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '')
    chat_id = os.environ.get('TELEGRAM_CHAT_ID', '')
    if not dry_run:
        if not token or not chat_id:
            raise ValueError('Telegram configuration is missing')
        me = post('https://api.telegram.org/bot'+token+'/getMe', {})
        if not me.get('ok') or me['result'].get('username','').lower() != config['bot_username'].lower():
            raise ValueError('Unexpected Telegram bot identity')
    while True:
        now_ms = int(time.time()*1000)
        ok = 0
        for wallet in config['wallets']:
            try:
                count = collect(db, wallet, now_ms)
                ok += 1
                with db:
                    key='failures:'+wallet['address']
                    old=db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
                    if old and int(old[0]) >= 3:
                        db.execute('INSERT INTO outbox(text,created_ms) VALUES (?,?)',
                                   (f"Связь с Hyperliquid для кита {wallet['label']} восстановлена. Обрабатываю доступные пропущенные исполнения.",now_ms))
                    db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',(key,'0'))
                if count:
                    LOG.info('%s: %d position changes queued', wallet['label'], count)
            except Exception as exc:
                LOG.warning('%s collection failed: %s', wallet['label'], type(exc).__name__)
                with db:
                    key='failures:'+wallet['address']
                    old=db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
                    failures=int(old[0])+1 if old else 1
                    db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',(key,str(failures)))
                    if failures == 3:
                        db.execute('INSERT INTO outbox(text,created_ms) VALUES (?,?)',
                                   (f"Не удаётся проверить кита {wallet['label']} три цикла подряд. Уведомления могут задерживаться. Повторяю подключение.",now_ms))
        with db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('last_cycle',?)", (str(now_ms),))
            if ok == len(config['wallets']):
                db.execute("INSERT OR REPLACE INTO meta VALUES ('last_success',?)", (str(now_ms),))
            if announce and not dry_run and ok == len(config['wallets']) and not db.execute("SELECT 1 FROM meta WHERE key='announced'").fetchone():
                text = ('Слежение Hyperliquid включено.\nКошельки A, B, C.\n'
                        'Сообщу об открытии, увеличении, сокращении и закрытии позиций.\n'
                        f"Проверка каждые {config['poll_seconds']} секунд. Исторические сделки не рассылаются.")
                db.execute('INSERT INTO outbox(text,created_ms) VALUES (?,?)', (text,now_ms))
                db.execute("INSERT INTO meta VALUES ('announced','1')")
        if not dry_run:
            deliver(db, token, chat_id)
        if once:
            LOG.info('Read cycle complete: %d/%d wallets', ok,len(config['wallets']))
            return ok == len(config['wallets'])
        time.sleep(config['poll_seconds'])


def health_check(state_dir):
    """Read-only probe: require a successful cycle and a bounded delivery queue."""
    try:
        db=sqlite3.connect('file:'+str(state_dir/'state.sqlite3')+'?mode=ro',uri=True)
        with db:
            row=db.execute("SELECT value FROM meta WHERE key='last_success'").fetchone()
            oldest=db.execute('SELECT MIN(created_ms) FROM outbox WHERE sent_ms IS NULL').fetchone()[0]
        db.close()
        now_ms=int(time.time()*1000)
        return bool(row and now_ms-int(row[0]) < 180000 and (oldest is None or now_ms-oldest < 300000))
    except (OSError,sqlite3.Error,ValueError):
        return False


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, default=Path(__file__).with_name('config.json'))
    parser.add_argument('--state-dir', type=Path, default=Path('/var/lib/car-wrap/whale-watch'))
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--announce', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--health-check', action='store_true')
    args = parser.parse_args()
    if args.health_check:
        raise SystemExit(0 if health_check(args.state_dir) else 1)
    try:
        success=run(json.loads(args.config.read_text()),args.state_dir,args.once,args.announce,args.dry_run)
        if success is False:
            raise SystemExit(1)
    except Exception as exc:
        LOG.error('Monitor stopped: %s',type(exc).__name__)
        raise SystemExit(1)


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Telegram alerts: a message to a chat through a bot, for things a person must hear about.

Needs a bot token (from @BotFather) and a chat id, saved on the panel's Profile tab (telegram.json)
or set as TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env; the saved ones win. Every message starts
with this project's name in bold, so alerts from several projects in one chat can be told apart.

An alert is never dropped. One that cannot go out at once (no network, Telegram down, the machine
stalling, no token saved yet) is written to alerts-queue.json and sent again in the background,
oldest first, until Telegram takes it; the queue outlives a restart of the server.
"""
import html
import json
import os
import threading
import time
import urllib.error
import urllib.request

import reports

HERE = os.path.dirname(os.path.abspath(__file__))
TELEGRAM_FILE = os.path.join(HERE, 'telegram.json')
QUEUE_FILE = os.path.join(HERE, 'alerts-queue.json')
API = 'https://api.telegram.org'
INSTANT_TRIES = (0, 5, 15)      # seconds before each try made right away, before queueing
RETRY_WAITS = (15, 30, 60, 120, 300)    # then between background tries; the last one repeats

queue_lock = threading.Lock()
wake = threading.Event()
sender = None


def saved():
    try:
        with open(TELEGRAM_FILE, encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def save(token, chat):
    with open(TELEGRAM_FILE, 'w', encoding='utf-8') as handle:
        json.dump({'token': token, 'chat': chat}, handle, indent=2)
    wake.set()                  # alerts held for want of a token can go now


def settings():
    """(token, chat id, where they came from): the Profile tab's, else .env / the environment."""
    mine = saved()
    if mine.get('token') and mine.get('chat'):
        return mine['token'], mine['chat'], 'profile'
    found = reports.env()
    token, chat = found.get('TELEGRAM_BOT_TOKEN'), found.get('TELEGRAM_CHAT_ID')
    return token, chat, ('env' if token and chat else None)


def summary():
    """What the panel may show: never the whole token, which is the bot's password."""
    token, chat, source = settings()
    waiting = load_queue()
    return {'chatId': chat or '', 'tokenEnd': (token or '')[-4:], 'source': source,
            'waiting': len(waiting), 'problem': waiting[0].get('problem') if waiting else None}


def post(text, error):
    """One try. (sent, why not, seconds Telegram asks to wait or None)."""
    token, chat, _ = settings()
    if not token or not chat:
        return False, 'no Telegram bot token and chat id saved on the Profile tab', None
    # the name in bold; everything is escaped, since an error may hold "<" or "&"
    message = '%s<b>%s</b>\n%s' % ('❌ ' if error else '', html.escape(reports.project_name()),
                                   html.escape(text[:3900]))
    body = {'chat_id': chat, 'text': message, 'parse_mode': 'HTML', 'disable_web_page_preview': True}
    for formatted in (True, False):
        if not formatted:
            # Telegram refused the formatting: the words matter more than the bold
            body = {'chat_id': chat, 'text': ('❌ ' if error else '') + reports.project_name()
                    + '\n' + text[:3900], 'disable_web_page_preview': True}
        request = urllib.request.Request(
            '%s/bot%s/sendMessage' % (API, token), method='POST',
            data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                answer = json.loads(response.read().decode('utf-8', 'replace') or '{}')
        except urllib.error.HTTPError as problem:
            detail = problem.read().decode('utf-8', 'replace')
            try:
                parsed = json.loads(detail)
                detail = parsed.get('description') or detail
                wait = (parsed.get('parameters') or {}).get('retry_after')
            except ValueError:
                wait = None
            if formatted and problem.code == 400 and 'parse' in str(detail).lower():
                continue
            return False, 'Telegram answered %s: %s' % (problem.code, str(detail)[:150]), wait
        except Exception as problem:        # noqa: BLE001 - no network, a stall, a broken pipe
            return False, 'Telegram unreachable: %s' % getattr(problem, 'reason', problem), None
        if answer.get('ok'):
            return True, None, None
        return False, str(answer)[:150], None
    return False, 'Telegram refused the message', None


def load_queue():
    with queue_lock:
        try:
            with open(QUEUE_FILE, encoding='utf-8') as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return []


def write_queue(items):
    with queue_lock:
        target = os.path.realpath(QUEUE_FILE)   # on Railway it is a link into the /data volume
        temporary = target + '.tmp'
        with open(temporary, 'w', encoding='utf-8') as handle:
            json.dump(items, handle, indent=2)
        os.replace(temporary, target)       # never half a file, even if the machine stops mid-write


def telegram(text, error=False, keep=True):
    """Send text to the configured chat. Returns 'sent' or what happened instead; never raises.

    An error alert gets a red cross before the name, so it stands out in the chat at a glance.
    Tried a few times over about 20 seconds; if it still has not gone, it is queued and retried in
    the background until it does (keep=False, for the test button: one try, the plain answer).
    """
    problem = None
    for wait in INSTANT_TRIES if keep else (0,):
        time.sleep(wait)
        sent, problem, _ = post(text, error)
        if sent:
            return 'sent'
    if not keep:
        return 'not sent: ' + problem
    first = time.strftime('%Y-%m-%d %H:%M')
    items = load_queue()
    items.append({'text': text, 'error': error, 'first': first, 'tries': len(INSTANT_TRIES),
                  'problem': problem})
    write_queue(items)
    start_sender()
    return 'not sent yet (%s): kept, and sent again until it goes through' % problem


def start_sender():
    global sender
    wake.set()
    if sender is None or not sender.is_alive():
        sender = threading.Thread(target=send_queued, daemon=True)
        sender.start()


def send_queued():
    """Background: send what is queued, oldest first, waiting longer after each failure."""
    failures = 0
    while True:
        items = load_queue()
        if not items:
            return
        wake.clear()
        item = items[0]
        text = item['text']
        if not text.startswith('(Delayed'):
            text = '(Delayed: could not be sent at %s.)\n%s' % (item['first'], text)
        sent, problem, asked = post(text, item.get('error'))
        items = load_queue()            # telegram() may have added more meanwhile
        if sent:
            failures = 0
            write_queue([i for i in items if i != item])
            continue
        failures += 1
        for i in items:
            if i == item:
                i['tries'], i['problem'] = i.get('tries', 0) + 1, problem
        write_queue(items)
        # a new token or a new alert is a reason to try again sooner
        wake.wait(asked or RETRY_WAITS[min(failures, len(RETRY_WAITS)) - 1])


if load_queue():
    start_sender()                      # alerts left over from before a restart

#!/usr/bin/env python3
"""Local control panel for the scraper.

    python3 server.py            # then open http://127.0.0.1:8787

Sessions are Chrome profiles kept in profiles/<name>. "New" opens a normal Chrome window so you
can log in; clicking Done closes it and makes the session usable for scraping.
"""
import json
import os
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import auto
import events
import notify
import reports
import scrape

HERE = os.path.dirname(os.path.abspath(__file__))
PROFILES_DIR = os.path.join(HERE, 'profiles')
LEGACY_PROFILE = os.path.join(HERE, 'chrome-profile')
STATE_FILE = os.path.join(HERE, 'state.json')
VOLLNA_LOGIN = 'https://www.vollna.com/login'
VOLLNA_DASHBOARD = 'https://www.vollna.com/dashboard'
PORT = int(os.environ.get('PORT') or os.environ.get('SCRAPER_PORT', '8787'))
# 127.0.0.1 keeps the panel on this machine; a host such as Railway sets HOST=0.0.0.0
HOST = os.environ.get('HOST', '127.0.0.1')
# when set, every request needs it (browser login: any user name, this password). Required once the
# panel is reachable from the internet, since it drives a logged-in Vollna session.
UI_PASSWORD = os.environ.get('UI_PASSWORD', '')

# What can be pulled off a page, what is pulled by default, and what is sent on by default.
ITEMS = ['Job title', 'Job link', 'Job description', 'Screening Questions', 'Skills', 'Attachments', 'Project info',
         'Client info', 'Work history', 'Client name']
DEFAULT_EXTRACT = ['Job title', 'Job link', 'Job description', 'Skills', 'Project info', 'Client info']
DEFAULT_SEND = ['Job title', 'Job link', 'Job description', 'Skills']

# name -> {"state": "ready" | "waiting", "proc": Popen or None, "url": str, "check": dict}
sessions = {}
lock = threading.Lock()


def profile_path(name):
    return LEGACY_PROFILE if name == 'default' else os.path.join(PROFILES_DIR, name)


def load_state():
    """Settings that outlive a page reload or a server restart, kept in state.json."""
    try:
        with open(STATE_FILE, encoding='utf-8') as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def save_state(**changes):
    state = load_state()
    state.update(changes)
    with open(STATE_FILE, 'w', encoding='utf-8') as handle:
        json.dump(state, handle, indent=2)
    return state


def save_check(name, check):
    checks = load_state().get('checks', {})
    checks[name] = check
    save_state(checks=checks)


def load_checks():
    return load_state().get('checks', {})


def preferences():
    state = load_state()
    extract = [i for i in state.get('extract', DEFAULT_EXTRACT) if i in ITEMS] or DEFAULT_EXTRACT
    send = [i for i in state.get('send', DEFAULT_SEND) if i in ITEMS]
    return {'items': ITEMS, 'extract': extract, 'send': send}


def selected_session(names):
    """The session to use: the remembered one if it still exists, else the first available."""
    remembered = load_state().get('selected')
    if remembered in names:
        return remembered
    return names[0] if names else None


def list_sessions():
    names = []
    if os.path.isdir(LEGACY_PROFILE):
        names.append('default')
    if os.path.isdir(PROFILES_DIR):
        names += sorted(d for d in os.listdir(PROFILES_DIR)
                        if os.path.isdir(os.path.join(PROFILES_DIR, d)))
    # The saved session and the watcher's open page can disagree: the watcher works on a copy taken
    # at Start, and the logins Vollna renews there are not written back. So both are shown.
    watch = auto.status()
    out = []
    for name in names:
        info = sessions.get(name, {})
        proc = info.get('proc')
        state = info.get('state', 'ready')
        if state == 'waiting' and proc and proc.poll() is not None:
            state = 'ready'  # the window was closed by hand
            info = dict(info, state=state, proc=None)
            sessions[name] = info
        watcher = None
        if watch['session'] == name and watch['running'] and watch['checked']:
            watcher = {'signedIn': True, 'at': watch['checked'], 'sync': watch['loginSync']}
        elif watch['session'] == name and 'logged out' in (watch['error'] or ''):
            watcher = {'signedIn': False, 'at': watch['checked']}
        check = info.get('check') or load_checks().get(name)
        saved = watch['loginSaved'] if watch['session'] == name else None
        # the watcher wrote its signed-in login to disk after the last check: that is the newer answer
        if saved and (not check or saved > (check.get('at') or '').replace('T', ' ')[:16]):
            check = dict(check or {}, name=name, ok=True, status='logged-in', at=saved.replace(' ', 'T'),
                         detail="The watcher's signed-in login was copied into this session.")
        out.append({'name': name, 'state': state, 'watcher': watcher, 'check': check})
    return out


def keep_session_cookies(profile):
    """Turn on "Continue where you left off" for this profile.

    Chrome throws session cookies away when it quits, and many sites (Vollna included) keep you
    signed in with exactly that kind of cookie. With this setting Chrome writes them to disk on
    exit instead, so the login survives closing the window.
    """
    path = os.path.join(profile, 'Default', 'Preferences')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = {}
    if os.path.exists(path):
        try:
            with open(path, encoding='utf-8') as handle:
                data = json.load(handle)
        except (ValueError, OSError):
            data = {}
    data.setdefault('session', {})['restore_on_startup'] = 1
    data.setdefault('profile', {})['exit_type'] = 'Normal'
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(data, handle)


def tell_when_closed(proc):
    """Let open pages know when this Chrome window is closed, so its session shows as ready."""
    def watch():
        proc.wait()
        events.changed()
    threading.Thread(target=watch, daemon=True).start()


def open_login_window(name, url):
    profile = profile_path(name)
    os.makedirs(profile, exist_ok=True)
    keep_session_cookies(profile)
    proc = subprocess.Popen(
        [scrape.CHROME_BIN, '--user-data-dir=' + profile] + scrape.COMMON_FLAGS + [url or 'about:blank'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with lock:
        sessions[name] = {'state': 'waiting', 'proc': proc, 'url': url or ''}
    tell_when_closed(proc)


def open_window(name, url):
    """Open a normal Chrome window on this session's profile, already logged in."""
    profile = profile_path(name)
    os.makedirs(profile, exist_ok=True)
    keep_session_cookies(profile)
    proc = subprocess.Popen(
        [scrape.CHROME_BIN, '--user-data-dir=' + profile] + scrape.COMMON_FLAGS + [url],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with lock:
        sessions[name] = dict(sessions.get(name, {}), proc=proc, state='ready')
    tell_when_closed(proc)


def finish_login(name, close_window=False):
    """Mark the login as finished. The window may stay open: scraping reads a copy of the profile,
    and keeping it open preserves session cookies, which is how many sites hold a login."""
    if close_window:
        info = sessions.get(name, {})
        proc = info.get('proc')
        if proc and proc.poll() is None:
            proc.terminate()
            for _ in range(40):
                if proc.poll() is not None:
                    break
                time.sleep(0.25)
            if proc.poll() is None:
                proc.kill()
        scrape.kill_profile_chromes(profile_path(name))
        time.sleep(1.5)
    with lock:
        sessions[name] = dict(sessions.get(name, {}), state='ready', proc=None)


def check_session(name):
    """Answer one question: is this session logged into Vollna? Access to a given page is a
    separate matter, decided per URL when you run it."""
    profile = profile_path(name)
    result = {'name': name, 'ok': False, 'status': 'logged-out', 'detail': '',
              'at': time.strftime('%Y-%m-%dT%H:%M:%S')}

    if not os.path.isdir(profile):
        result['status'] = 'missing'
        result['detail'] = 'No profile folder for this session.'
        return result

    try:
        html = scrape.chrome_dump(VOLLNA_DASHBOARD, profile, 20000, use_snapshot=True)
    except SystemExit as stop:
        result['detail'] = str(stop)
        return result

    context = scrape.page_context(html)
    result['account'] = context['account']

    if needs_login(html):
        result['detail'] = 'Vollna showed the sign-in page, so this session is logged out.'
        return result

    result.update(ok=True, status='logged-in',
                  detail='Logged in as %s.' % (context['account'] or 'an account Vollna did not name'))
    return result


def delete_session(name):
    """Close any window using the session, then remove its Chrome profile from disk."""
    if not name or not name.replace('-', '').replace('_', '').isalnum():
        raise ValueError('Unknown session name.')
    path = os.path.abspath(profile_path(name))
    allowed = (os.path.abspath(PROFILES_DIR), os.path.abspath(LEGACY_PROFILE))
    if not (path == allowed[1] or os.path.dirname(path) == allowed[0]):
        raise ValueError('That is not a session folder.')
    if not os.path.isdir(path):
        raise ValueError('Session "%s" does not exist.' % name)

    finish_login(name, close_window=True)   # a deleted profile must not stay in use
    shutil.rmtree(path)
    with lock:
        sessions.pop(name, None)
    checks = load_state().get('checks', {})
    checks.pop(name, None)
    save_state(checks=checks)
    if load_state().get('selected') == name:
        save_state(selected=None)


def needs_login(html):
    return scrape.needs_login(html)         # one definition, shared with the auto watcher


def run_scrape(name, url, selector, wait, extract=None):
    profile = profile_path(name)
    if not os.path.isdir(profile):
        return {'error': 'Session "%s" does not exist yet. Set it up first.' % name}
    # Reading a copy of the profile means an open login window is fine.
    wanted = extract or preferences()['extract']
    html = scrape.chrome_dump(url, profile, wait * 1000, use_snapshot=True)
    result = scrape.result_from_html(html, url, {'textSelector': selector or None})

    # the client's name is read out of the work history, so that fetch is needed for either item
    needs_history = 'Work history' in wanted or 'Client name' in wanted
    history = scrape.fetch_work_history(html, profile, wait * 1000) if needs_history else None
    name_found, mentions = scrape.client_name(history) if 'Client name' in wanted else (None, 0)

    jobs = scrape.parse_vollna(html)
    payload = {
        'extract': wanted,
        'history': history if 'Work history' in wanted else None,
        'clientName': {'name': name_found, 'mentions': mentions,
                       'engine': 'spaCy' if scrape.spacy_model() else 'rules'}
                      if 'Client name' in wanted else None,
        'title': result['title'],
        'url': url,
        'text': result['data']['text'],
        'fields': {k: v for k, v in jobs.items() if k in wanted},
        'client': scrape.parse_client(html) if 'Client info' in wanted else None,
        'project': scrape.parse_project(html) if 'Project info' in wanted else None,
        'loginNeeded': needs_login(html),
        **scrape.page_context(html),
        'chars': len(result['data']['text']),
    }
    os.makedirs(scrape.OUT_DIR, exist_ok=True)
    stamp = time.strftime('%Y%m%d-%H%M%S')
    with open(os.path.join(scrape.OUT_DIR, 'ui-%s.json' % stamp), 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
    return payload


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # keep the terminal quiet

    def send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def stream_events(self):
        """Server-sent events: one line each time something changes, a comment now and then so a
        dropped connection is noticed. The page redraws on each event; EventSource reconnects by
        itself after a restart."""
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        seen = events.version()
        try:
            while True:
                now = events.wait(seen, 25)
                self.wfile.write(b'data: changed\n\n' if now != seen else b': still here\n\n')
                self.wfile.flush()
                seen = now
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return                          # the page was closed or reloaded (Windows: aborted)

    def allowed(self):
        """Without UI_PASSWORD everyone is let in; with it, ask the browser for a login first."""
        if not UI_PASSWORD:
            return True
        import base64
        import hmac
        given = self.headers.get('Authorization', '')
        if given.startswith('Basic '):
            try:
                password = base64.b64decode(given[6:]).decode().partition(':')[2]
            except ValueError:
                password = ''
            if hmac.compare_digest(password.encode(), UI_PASSWORD.encode()):
                return True
        self.send_response(401)
        self.send_header('WWW-Authenticate', 'Basic realm="scraper"')
        self.send_header('Content-Length', '0')
        self.end_headers()
        return False

    def upload_session(self):
        """Take a logged-in session made on another machine, as a .tar.gz of the profile.

        A server has no screen for the login window, so log in locally and send the result here.
        Only the files a scrape reads (scrape.SNAPSHOT_FILES) are unpacked; anything else in the
        archive is ignored, which also keeps odd paths in it from landing anywhere else.
        """
        import io
        import tarfile
        from urllib.parse import parse_qs, urlparse
        name = parse_qs(urlparse(self.path).query).get('name', [''])[0].strip()
        if not name or not name.replace('-', '').replace('_', '').isalnum():
            return self.send_json({'error': 'Give ?name= with letters, digits, - and _.'}, 400)
        length = int(self.headers.get('Content-Length', 0))
        try:
            archive = tarfile.open(fileobj=io.BytesIO(self.rfile.read(length)), mode='r:*')
        except tarfile.TarError:
            return self.send_json({'error': 'Send a .tar.gz of the profile folder.'}, 400)
        profile = profile_path(name)
        unpacked = []
        with archive:
            for member in archive.getmembers():
                relative = member.name.lstrip('./')
                if member.isfile() and relative in scrape.SNAPSHOT_FILES:
                    target = os.path.join(profile, relative)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with open(target, 'wb') as handle:
                        shutil.copyfileobj(archive.extractfile(member), handle)
                    unpacked.append(relative)
        if not unpacked:
            return self.send_json({'error': 'No login files found. Make the archive from inside '
                                            'the profile folder (tar -C profiles/NAME ...).'}, 400)
        keep_session_cookies(profile)
        with lock:
            sessions[name] = dict(sessions.get(name, {}), state='ready', proc=None)
        events.changed()
        return self.send_json({'ok': True, 'session': name, 'files': unpacked})

    def do_GET(self):
        if not self.allowed():
            return
        if self.path.startswith('/api/reports/thread'):
            from urllib.parse import parse_qs, urlparse
            wanted = parse_qs(urlparse(self.path).query).get('id', [''])[0]
            found = reports.thread(wanted)
            if not found:
                return self.send_json({'error': 'No such conversation.'}, 404)
            return self.send_json({'thread': found})

        if self.path.startswith('/api/reports'):
            # what the listener has filed; the relay itself is not asked from here
            return self.send_json({'threads': reports.threads(), 'note': relay_trouble['note'],
                                   'projectName': reports.project_name(),
                                   'registered': reports.registered(),
                                   'serverId': reports.load().get('serverId'),
                                   'channels': reports.channels(),
                                   'jobChannel': reports.job_channel(),
                                   'lastPoll': reports.load().get('lastPoll')})

        if self.path.startswith('/api/auto'):
            return self.send_json(auto.status())

        if self.path.startswith('/api/events'):
            return self.stream_events()

        if self.path.startswith('/api/prefs'):
            return self.send_json(preferences())

        if self.path.startswith('/api/telegram'):
            return self.send_json(notify.summary())

        if self.path.startswith('/api/sessions'):
            listing = list_sessions()
            return self.send_json({'sessions': listing,
                                   'selected': selected_session([s['name'] for s in listing])})
        if self.path.startswith('/favicon'):
            icon = os.path.join(HERE, 'favicon.svg')
            if not self.path.startswith('/favicon.svg') or not os.path.exists(icon):
                self.send_response(404)             # .ico and friends: there is only the SVG
                self.end_headers()
                return
            with open(icon, 'rb') as handle:
                art = handle.read()
            self.send_response(200)
            self.send_header('Content-Type', 'image/svg+xml')
            self.send_header('Cache-Control', 'max-age=86400')
            self.send_header('Content-Length', str(len(art)))
            self.end_headers()
            return self.wfile.write(art)

        page = os.path.join(HERE, 'ui.html')
        with open(page, 'rb') as handle:
            body = handle.read()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if not self.allowed():
            return
        if self.path.startswith('/api/session/upload'):
            return self.upload_session()
        length = int(self.headers.get('Content-Length', 0))
        try:
            data = json.loads(self.rfile.read(length) or b'{}')
        except json.JSONDecodeError:
            return self.send_json({'error': 'bad request'}, 400)

        try:
            if self.path == '/api/session/new':
                name = (data.get('name') or '').strip()
                if not name.replace('-', '').replace('_', '').isalnum():
                    return self.send_json({'error': 'Use letters, digits, - and _ for the name.'}, 400)
                open_login_window(name, data.get('url'))
                save_state(selected=name)       # a session you just made is the one you want
                return self.send_json({'sessions': list_sessions(), 'waiting': name, 'selected': name})

            if self.path == '/api/session/done':
                name = (data.get('name') or '').strip()
                finish_login(name)
                check = check_session(name)
                with lock:
                    sessions[name] = dict(sessions.get(name, {}), check=check)
                save_check(name, check)
                return self.send_json({'sessions': list_sessions(), 'check': check})

            if self.path == '/api/reports/message':
                thread = reports.send((data.get('id') or '').strip(), (data.get('text') or '').strip())
                return self.send_json({'thread': thread})

            if self.path == '/api/reports/complete':
                thread = reports.set_completed((data.get('id') or '').strip(),
                                               bool(data.get('completed', True)))
                return self.send_json({'thread': thread})

            if self.path == '/api/reports/register':
                url = (data.get('url') or '').strip()
                if not url.startswith('http'):
                    return self.send_json({'error': 'Give the server URL, starting with http.'}, 400)
                thread = reports.register(url)
                registration_sent.set()         # start listening for the approval
                return self.send_json({'thread': thread})

            if self.path == '/api/reports/again':
                thread = reports.request_again((data.get('id') or '').strip())
                registration_sent.set()
                return self.send_json({'thread': thread})

            if self.path == '/api/reports/new':
                text = (data.get('text') or '').strip()
                if not text:
                    return self.send_json({'error': 'Write something to send.'}, 400)
                thread = reports.start((data.get('title') or '').strip(), text)
                return self.send_json({'thread': thread})

            if self.path == '/api/session/open':
                name = (data.get('name') or '').strip()
                if not os.path.isdir(profile_path(name)):
                    return self.send_json({'error': 'No session called "%s".' % name}, 400)
                open_window(name, (data.get('url') or '').strip() or VOLLNA_DASHBOARD)
                return self.send_json({'sessions': list_sessions()})

            if self.path == '/api/session/fix':
                name = (data.get('name') or '').strip()
                if not os.path.isdir(profile_path(name)):
                    return self.send_json({'error': 'No session called "%s".' % name}, 400)
                open_login_window(name, VOLLNA_LOGIN)
                return self.send_json({'sessions': list_sessions(), 'waiting': name})

            if self.path == '/api/auto/start':
                name = (data.get('session') or selected_session([s['name'] for s in list_sessions()]) or '').strip()
                url = (data.get('url') or '').strip()
                if not url.startswith('http'):
                    return self.send_json({'error': 'Give the page URL to watch.'}, 400)
                if not os.path.isdir(profile_path(name)):
                    return self.send_json({'error': 'Session "%s" does not exist.' % name}, 400)
                if not reports.registered():
                    return self.send_json({'error': 'Not registered with a server yet: use Report -> '
                                                    'New -> Register me first.'}, 400)
                if not reports.job_channel():
                    return self.send_json({'error': 'The server has not allocated a channel to this '
                                                    'project yet, so jobs would have nowhere to go.'}, 400)
                prefs = preferences()
                return self.send_json(auto.start(url, name, profile_path(name),
                                                 int(data.get('interval') or 120),
                                                 prefs['extract'], prefs['send'],
                                                 catch_up=bool(data.get('catchUp')),
                                                 reload_after=int(data.get('reloadAfter') or 1800)))

            if self.path == '/api/auto/stop':
                return self.send_json(auto.stop())

            if self.path == '/api/auto/forget':
                return self.send_json(auto.forget())

            if self.path == '/api/prefs':
                keep = lambda names: [i for i in (names or []) if i in ITEMS]
                save_state(extract=keep(data.get('extract')) or DEFAULT_EXTRACT,
                           send=keep(data.get('send')))
                return self.send_json(preferences())

            if self.path == '/api/telegram':
                # a blank token keeps the saved one, so the chat id can change without retyping it
                token = (data.get('token') or '').strip() or notify.saved().get('token', '')
                chat = str(data.get('chatId') or '').strip()
                if not token or not chat:
                    return self.send_json({'error': 'Give both the bot token and the chat id.'}, 400)
                if ':' not in token:
                    return self.send_json({'error': 'That does not look like a bot token '
                                                    '(it has the form 123456:ABC...).'}, 400)
                notify.save(token, chat)
                return self.send_json(notify.summary())

            if self.path == '/api/telegram/test':
                # one try and the plain answer: a test is about whether it works right now
                result = notify.telegram('Test message: alerts from this project will arrive here.', keep=False)
                if result != 'sent':
                    return self.send_json({'error': 'Test ' + result}, 400)
                return self.send_json({'ok': True})

            if self.path == '/api/session/select':
                name = (data.get('name') or '').strip()
                names = [s['name'] for s in list_sessions()]
                if name not in names:
                    return self.send_json({'error': 'No session called "%s".' % name}, 400)
                save_state(selected=name)
                return self.send_json({'selected': name})

            if self.path == '/api/session/delete':
                delete_session((data.get('name') or '').strip())
                return self.send_json({'sessions': list_sessions()})

            if self.path == '/api/run':
                result = run_scrape((data.get('session') or 'default').strip(),
                                    (data.get('url') or '').strip(),
                                    (data.get('selector') or '').strip(),
                                    int(data.get('wait') or 20),
                                    data.get('extract'))
                return self.send_json(result)
        except SystemExit as stop:          # scrape.py exits on Chrome problems
            return self.send_json({'error': str(stop)}, 500)
        except RuntimeError as problem:     # relay trouble, bad conversation id, …
            return self.send_json({'error': str(problem)}, 400)
        except Exception as problem:        # noqa: BLE001 - surface anything else in the UI
            return self.send_json({'error': '%s: %s' % (type(problem).__name__, problem)}, 500)

        self.send_json({'error': 'unknown endpoint'}, 404)


relay_trouble = {'note': None}
registration_sent = threading.Event()


def note_trouble(note):
    if relay_trouble['note'] != note:
        relay_trouble['note'] = note
        events.changed()


def listen_to_relay(hold=50):
    """Hear from the server as soon as it has something: approvals, notices, channel changes.

    Once registered, a long poll stays open and the relay answers the moment it sends anything, so
    nothing is asked on a timer. Before that there is no id to listen with: the only way to hear of
    an approval is the registration ticket, asked about now and then while one is pending.
    """
    while True:
        try:
            if reports.registered():
                reports.poll(wait=hold)
            elif reports.pending_ticket():
                reports.check_tickets()
                registration_sent.wait(30)
            else:
                registration_sent.wait()    # nothing to listen for until a registration is sent
            registration_sent.clear()
            note_trouble(None)
        except Exception as problem:        # noqa: BLE001 - relay down: say so, retry shortly
            note_trouble(str(problem)[:200])
            time.sleep(10)


if __name__ == '__main__':
    os.makedirs(PROFILES_DIR, exist_ok=True)
    threading.Thread(target=listen_to_relay, daemon=True).start()
    print('Scraper UI: http://%s:%d  (Ctrl+C to stop)' % (HOST, PORT), flush=True)
    if HOST != '127.0.0.1' and not UI_PASSWORD:
        print('WARNING: reachable from other machines with no UI_PASSWORD set', flush=True)
    # threaded: an open /api/events stream or a long scrape must not hold up every other request
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()

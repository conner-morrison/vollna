#!/usr/bin/env python3
"""One Vollna page kept open in headless Chrome, read again on every check instead of reloaded.

Vollna's filter page fetches new jobs into itself as they are posted, so a watcher only has to look
at the open page. Chrome is driven over its DevTools pipe (--remote-debugging-pipe: requests and
answers are JSON, each ended by a NUL byte on file descriptors 3 and 4), which needs nothing outside
the standard library. Windows cannot hand a child those descriptors, so there Chrome listens on a
local DevTools port instead and a small WebSocket client below talks to it.

The page runs on a copy of the session's login files (scrape.snapshot_profile), so a login window
open on the same session is not in the way.
"""
import base64
import json
import os
import select
import socket
import struct
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

import scrape

# what the page shows right now: enough to tell a job list from a sign-in page or a refusal
STATE_JS = """JSON.stringify({
  url: location.href, ready: document.readyState,
  rows: document.querySelectorAll('[data-project-context]').length,
  password: !!document.querySelector('input[type="password"]'),
  denied: /do(?:n['’]t| not) have access to this page/i.test(document.body ? document.body.innerText : '')
})"""


# newer Chrome keeps cookies under Network/, older builds directly in Default/
COOKIE_FILES = (os.path.join('Default', 'Network', 'Cookies'), os.path.join('Default', 'Cookies'))
VOLLNA_HOSTS = "(host_key = 'vollna.com' OR host_key LIKE '%.vollna.com')"
# the cookies that carry the login itself; the rest (analytics) change on every visit
LOGIN_COOKIES = ('PHPSESSID', 'REMEMBERME', 'auth_token')
# what Storage.setCookies takes from a cookie Storage.getCookies gave
COOKIE_FIELDS = ('name', 'value', 'domain', 'path', 'secure', 'httpOnly', 'sameSite', 'expires',
                 'priority', 'sourceScheme', 'sourcePort')


def is_vollna(cookie):
    domain = cookie.get('domain', '').lstrip('.')
    return domain == 'vollna.com' or domain.endswith('.vollna.com')


def devtools_call(link, number, method, params=None, session=None, timeout=30):
    """Send one DevTools command over a link and return its result."""
    message = {'id': number, 'method': method, 'params': params or {}}
    if session:
        message['sessionId'] = session
    link.write(json.dumps(message))
    until = time.time() + timeout
    while True:
        raw = link.read(until)
        if raw is None:
            raise PageGone('Chrome did not answer %s within %ds' % (method, timeout))
        answer = json.loads(raw)
        if answer.get('id') == number:                    # anything else is an event: not needed
            if 'error' in answer:
                raise RuntimeError('Chrome: %s' % answer['error'].get('message'))
            return answer.get('result', {})


def profile_in_use(profile):
    """Whether a Chrome is running on this profile: Chrome links SingletonLock to host-pid; on
    Windows it holds a file called lockfile open instead, and nobody else can open it then."""
    if scrape.IS_WINDOWS:
        lock = os.path.join(profile, 'lockfile')
        if not os.path.exists(lock):
            return False
        try:
            open(lock, 'ab').close()
        except PermissionError:
            return True
        except OSError:
            pass
        return False                    # left behind by a Chrome that is gone
    try:
        owner = os.readlink(os.path.join(profile, 'SingletonLock'))
    except OSError:
        return False
    try:
        os.kill(int(owner.rsplit('-', 1)[1]), 0)
    except (ValueError, IndexError, ProcessLookupError):
        return False                    # left behind by a Chrome that is gone
    except PermissionError:
        pass
    return True


class PageGone(RuntimeError):
    """Chrome quit or stopped answering."""


class PipeLink:
    """DevTools over --remote-debugging-pipe: JSON messages ended by NUL on descriptors 3 and 4."""

    def __init__(self, flags):
        self.buffer = b''
        to_chrome, self.to_chrome = os.pipe()
        self.from_chrome, from_chrome = os.pipe()

        def pipes_as_3_and_4():
            os.dup2(to_chrome, 3)
            os.dup2(from_chrome, 4)

        self.process = subprocess.Popen(
            [scrape.CHROME_BIN, '--remote-debugging-pipe'] + flags,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(3, 4), preexec_fn=pipes_as_3_and_4, start_new_session=True)
        os.close(to_chrome)
        os.close(from_chrome)

    def write(self, text):
        os.write(self.to_chrome, text.encode() + b'\0')

    def read(self, until):
        """One message from Chrome, or None if none came by the time until."""
        while b'\0' not in self.buffer:
            left = until - time.time()
            if left <= 0 or not select.select([self.from_chrome], [], [], left)[0]:
                return None
            chunk = os.read(self.from_chrome, 1 << 20)
            if not chunk:
                raise PageGone('Chrome has quit')
            self.buffer += chunk
        raw, self.buffer = self.buffer.split(b'\0', 1)
        return raw

    def close(self):
        for fd in (self.to_chrome, self.from_chrome):
            try:
                os.close(fd)
            except OSError:
                pass


class SocketLink:
    """DevTools over a WebSocket on a local port, for Windows. Chrome picks the port and writes it
    to DevToolsActivePort in the profile, so nothing else on the machine can be in the way."""

    def __init__(self, flags, profile):
        self.buffer = b''
        self.parts = []
        self.sock = None
        self.process = subprocess.Popen(
            [scrape.CHROME_BIN, '--remote-debugging-port=0'] + flags,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.connect(profile)
        except BaseException:
            scrape.kill_group(self.process)
            self.close()
            raise

    def connect(self, profile):
        port_file = os.path.join(profile, 'DevToolsActivePort')
        until = time.time() + 30
        lines = []
        while len(lines) < 2:
            if self.process.poll() is not None:
                raise PageGone('Chrome quit before it opened its DevTools port')
            if time.time() > until:
                raise PageGone('Chrome did not open its DevTools port within 30s')
            time.sleep(0.2)
            try:
                with open(port_file, encoding='utf-8') as handle:
                    lines = handle.read().split()
            except OSError:
                pass
        port, path = int(lines[0]), lines[1]
        self.sock = socket.create_connection(('127.0.0.1', port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(('GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nUpgrade: websocket\r\n'
                           'Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n'
                           'Sec-WebSocket-Version: 13\r\n\r\n' % (path, port, key)).encode())
        if not self.fill(lambda: b'\r\n\r\n' in self.buffer, time.time() + 10):
            raise PageGone('Chrome did not answer the DevTools handshake')
        head, self.buffer = self.buffer.split(b'\r\n\r\n', 1)
        if b' 101 ' not in head.split(b'\r\n', 1)[0]:
            raise PageGone('Chrome refused the DevTools connection: %s' % head[:200].decode(errors='replace'))

    def fill(self, enough, until):
        """Read from the socket until enough() holds (True) or the time is up (False)."""
        while not enough():
            left = until - time.time()
            if left <= 0:
                return False
            self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(1 << 20)
            except socket.timeout:
                return False
            except OSError:
                raise PageGone('Chrome has quit')
            if not chunk:
                raise PageGone('Chrome has quit')
            self.buffer += chunk
        return True

    def send_frame(self, opcode, payload):
        size = len(payload)
        if size < 126:
            header = struct.pack('!BB', 0x80 | opcode, 0x80 | size)
        elif size < 1 << 16:
            header = struct.pack('!BBH', 0x80 | opcode, 0x80 | 126, size)
        else:
            header = struct.pack('!BBQ', 0x80 | opcode, 0x80 | 127, size)
        mask = os.urandom(4)
        # a client must mask what it sends: XOR with the 4-byte mask, done as one big integer
        repeated = (mask * (size // 4 + 1))[:size]
        masked = (int.from_bytes(payload, 'big') ^ int.from_bytes(repeated, 'big')).to_bytes(size, 'big')
        try:
            self.sock.sendall(header + mask + masked)
        except OSError:
            raise PageGone('Chrome has quit')

    def write(self, text):
        self.send_frame(0x1, text.encode())

    def read(self, until):
        """One message from Chrome, or None if none came by the time until."""
        while True:
            if not self.fill(lambda: len(self.buffer) >= 2, until):
                return None
            first, second = self.buffer[0], self.buffer[1]
            size, start = second & 0x7f, 2
            if size == 126:
                start = 4
            elif size == 127:
                start = 10
            if second & 0x80:
                start += 4                      # a server never masks, but allow for it
            if not self.fill(lambda: len(self.buffer) >= start, until):
                return None
            if size == 126:
                size = struct.unpack('!H', self.buffer[2:4])[0]
            elif size == 127:
                size = struct.unpack('!Q', self.buffer[2:10])[0]
            if not self.fill(lambda: len(self.buffer) >= start + size, until):
                return None
            payload = self.buffer[start:start + size]
            if second & 0x80:
                mask = self.buffer[start - 4:start]
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            self.buffer = self.buffer[start + size:]
            opcode = first & 0x0f
            if opcode == 0x8:
                raise PageGone('Chrome closed the DevTools connection')
            if opcode == 0x9:
                self.send_frame(0xA, payload)  # ping: answer pong
                continue
            if opcode in (0x0, 0x1, 0x2):
                self.parts.append(payload)
                if first & 0x80:
                    message, self.parts = b''.join(self.parts), []
                    return message

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass


class LivePage:
    def __init__(self, profile, url):
        self.snapshot = scrape.snapshot_profile(profile)
        self.next_id = 0
        flags = (['--headless=new', '--disable-gpu', '--user-data-dir=' + self.snapshot]
                 + scrape.COMMON_FLAGS + ['about:blank'])
        self.link = None
        try:
            self.link = SocketLink(flags, self.snapshot) if scrape.IS_WINDOWS else PipeLink(flags)
        except BaseException:
            self.close()
            raise
        self.process = self.link.process
        try:
            target = self.send('Target.createTarget', {'url': 'about:blank'}, session=False)['targetId']
            self.session = self.send('Target.attachToTarget', {'targetId': target, 'flatten': True},
                                     session=False)['sessionId']
            self.go(url)
        except Exception:
            self.close()
            raise

    def alive(self):
        return self.process.poll() is None

    def send(self, method, params=None, session=True, timeout=30):
        """Run one DevTools command and return its result."""
        if not self.alive():
            raise PageGone('Chrome has quit')
        self.next_id += 1
        return devtools_call(self.link, self.next_id, method, params,
                             self.session if session else None, timeout)

    def evaluate(self, expression, timeout=30):
        """The value of a JavaScript expression in the page; a promise is waited for."""
        result = self.send('Runtime.evaluate', {'expression': expression, 'returnByValue': True,
                                                'awaitPromise': True, 'timeout': timeout * 1000},
                           timeout=timeout + 5)
        if result.get('exceptionDetails'):
            details = result['exceptionDetails']
            raise RuntimeError((details.get('exception') or {}).get('description') or details.get('text'))
        return result.get('result', {}).get('value')

    def go(self, url):
        self.send('Page.navigate', {'url': url})

    def state(self):
        try:
            return json.loads(self.evaluate(STATE_JS, timeout=10))
        except PageGone:
            raise
        except Exception:               # noqa: BLE001 - between two documents: nothing to read yet
            return None

    def html(self):
        return self.evaluate('document.documentElement.outerHTML')

    def wait(self, timeout):
        """Wait for a job list, a sign-in page or a refusal. (True, loaded) when one shows up within
        timeout, else (False, whether the page itself finished loading)."""
        until = time.time() + timeout
        loaded = False
        while time.time() < until:
            state = self.state()
            if state:
                loaded = loaded or state['ready'] == 'complete'
                if state['rows'] or state['password'] or state['denied']:
                    time.sleep(1.5)                  # let the rest of the list arrive
                    return True, loaded
            time.sleep(2)
        return False, loaded

    def fetch_text(self, path, timeout=30):
        """GET a Vollna address from inside the page, with the page's own login."""
        return self.evaluate('fetch(%s, {credentials: "include"}).then(r => r.text())' % json.dumps(path),
                             timeout=timeout)

    def signed_in(self, url, timeout=30):
        """Whether Vollna still takes the page's login: an open page keeps showing its last list
        after the session ends, so only asking tells. None when the question itself failed."""
        try:
            answer = self.evaluate('fetch(%s, {method: "HEAD", credentials: "include", cache: "no-store"})'
                                   '.then(r => r.status + " " + r.url)' % json.dumps(url), timeout=timeout)
        except PageGone:
            raise
        except Exception:               # noqa: BLE001 - a network hiccup is not a logout
            return None
        status, _, where = (answer or '').partition(' ')
        return not (status == '401' or '/login' in where)

    def save_login(self, profile):
        """Copy this page's Vollna cookies back into the session's profile.

        Vollna renews the login (its PHPSESSID cookie) in the page that uses it, so the session on
        disk goes stale while this page stays signed in; the next page opened from it would land on
        the sign-in page. Call only while this page is signed in. Answers 'saved', 'unchanged', or
        why it was skipped: a Chrome window holding the profile owns its cookie file, and would
        write over a copy anyway.
        """
        if profile_in_use(profile):
            return 'skipped: a Chrome window is open on the session'
        if scrape.IS_WINDOWS:
            return self.save_login_through_chrome(profile)
        relative = next((f for f in COOKIE_FILES if os.path.exists(os.path.join(profile, f))), COOKIE_FILES[0])
        source = os.path.join(self.snapshot, relative)
        target = os.path.join(profile, relative)
        if not os.path.exists(source) or not os.path.exists(target):
            return 'skipped: no cookie file'
        # Chrome writes cookies out every half minute or so; read a copy, never its live file
        work = tempfile.mkdtemp(prefix='scraper-cookies-')
        try:
            for suffix in ('', '-journal'):
                if os.path.exists(source + suffix):
                    shutil.copy2(source + suffix, os.path.join(work, 'Cookies' + suffix))
            theirs = sqlite3.connect(os.path.join(work, 'Cookies'))
            mine = sqlite3.connect(target, timeout=5)
            try:
                columns = [c[1] for c in mine.execute('PRAGMA table_info(cookies)')]
                columns = [c for c in columns if c in {c[1] for c in theirs.execute('PRAGMA table_info(cookies)')}]
                pick = 'SELECT %s FROM cookies WHERE %s ORDER BY host_key, name, path' % (
                    ', '.join('"%s"' % c for c in columns), VOLLNA_HOSTS)
                fresh = theirs.execute(pick).fetchall()
                if not any(row[columns.index('name')] == 'PHPSESSID' for row in fresh):
                    return 'skipped: the page has no login cookie on disk yet'
                # the cookies themselves, not when Chrome last touched them
                same = 'SELECT host_key, name, path, encrypted_value, expires_utc FROM cookies WHERE %s ' \
                       'ORDER BY host_key, name, path' % VOLLNA_HOSTS
                if theirs.execute(same).fetchall() == mine.execute(same).fetchall():
                    return 'unchanged'
                with mine:              # one transaction: the profile never holds half a login
                    mine.execute('DELETE FROM cookies WHERE ' + VOLLNA_HOSTS)
                    mine.executemany('INSERT INTO cookies (%s) VALUES (%s)' % (
                        ', '.join('"%s"' % c for c in columns), ', '.join('?' * len(columns))), fresh)
                return 'saved'
            finally:
                theirs.close()
                mine.close()
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def save_login_through_chrome(self, profile):
        """save_login for Windows. There Chrome locks the page's cookie file while it runs and
        encrypts cookies with a key only Chrome itself uses, so the file cannot simply be copied:
        the page's cookies are read over DevTools and written into the session by a short headless
        Chrome on the session's own profile, which stores them the way Chrome does."""
        fresh = [c for c in self.send('Storage.getCookies', session=False)['cookies'] if is_vollna(c)]
        if not any(c['name'] == 'PHPSESSID' for c in fresh):
            return 'skipped: the page has no login cookie yet'
        # the login cookies and the day they run out: a save starts a Chrome, so not on every check
        login = sorted((c['domain'], c['name'], c['path'], c['value'],
                        -1 if c.get('session') else int(c.get('expires', 0) // 86400))
                       for c in fresh if c['name'] in LOGIN_COOKIES)
        if login == getattr(self, 'saved_login', None):
            return 'unchanged'
        flags = (['--headless=new', '--disable-gpu', '--user-data-dir=' + profile]
                 + scrape.COMMON_FLAGS + ['about:blank'])
        link = SocketLink(flags, profile)
        number = iter(range(1, 1000))
        try:
            def call(method, params=None, session=None):
                return devtools_call(link, next(number), method, params, session)

            pages = [t for t in call('Target.getTargets')['targetInfos'] if t['type'] == 'page']
            target = pages[0]['targetId'] if pages else call('Target.createTarget', {'url': 'about:blank'})['targetId']
            session = call('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']
            for old in call('Storage.getCookies')['cookies']:
                if is_vollna(old):
                    call('Network.deleteCookies', {'name': old['name'], 'domain': old['domain'],
                                                   'path': old['path']}, session)
            cookies = []
            for cookie in fresh:
                param = {k: cookie[k] for k in COOKIE_FIELDS if k in cookie}
                if cookie.get('session'):
                    param.pop('expires', None)
                cookies.append(param)
            call('Storage.setCookies', {'cookies': cookies})
            # a clean quit, so Chrome writes the cookies (session ones too: see keep_session_cookies)
            try:
                call('Browser.close')
            except PageGone:
                pass
            try:
                link.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                raise RuntimeError('the Chrome writing the login did not quit')
        finally:
            if link.process.poll() is None:
                scrape.kill_group(link.process)
            link.close()
            try:
                os.remove(os.path.join(profile, 'DevToolsActivePort'))
            except OSError:
                pass
        self.saved_login = login
        return 'saved'

    def close(self):
        process = getattr(self.link, 'process', None)
        if process is not None:
            if process.poll() is None:
                scrape.kill_group(process)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        if self.link is not None:
            self.link.close()
        shutil.rmtree(self.snapshot, ignore_errors=True)

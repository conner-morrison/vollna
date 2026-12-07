#!/usr/bin/env python3
"""Pick the port app-start.bat should use.

    python app_port.py 8787

Looks at the given port and the ones after it, and prints one line:
    ours <port>   the Vollna server is already running there: just open it
    free <port>   nothing is listening there: start the server on it
    none <port>   no usable port in the range
Ports held by some other program are skipped, and named on stderr so the console shows why.
"""
import json
import socket
import subprocess
import sys
import urllib.error
import urllib.request

TRIES = 20


def listening(port):
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(('127.0.0.1', port)) == 0


def is_scraper(port):
    """Whether what answers on this port is this project's control panel."""
    base = 'http://127.0.0.1:%d' % port
    try:
        with urllib.request.urlopen(base + '/', timeout=3) as response:
            if b'<title>Scraper</title>' not in response.read(4096):
                return False
        with urllib.request.urlopen(base + '/api/sessions', timeout=3) as response:
            return 'sessions' in json.load(response)
    except urllib.error.HTTPError as answer:
        # with UI_PASSWORD set, the panel asks for a login under its own realm
        return answer.code == 401 and 'realm="scraper"' in (answer.headers.get('WWW-Authenticate') or '')
    except (OSError, ValueError):
        return False


def owner(port):
    """The program listening on a port, as "name (PID n)", for the message."""
    try:
        lines = subprocess.run(['netstat', '-ano', '-p', 'TCP'], capture_output=True, text=True,
                               errors='replace', timeout=10).stdout.splitlines()
        pid = next(parts[-1] for parts in (line.split() for line in lines)
                   if len(parts) >= 5 and parts[3] == 'LISTENING' and parts[1].endswith(':%d' % port))
        row = subprocess.run(['tasklist', '/FI', 'PID eq %s' % pid, '/FO', 'CSV', '/NH'],
                             capture_output=True, text=True, errors='replace', timeout=10).stdout
        name = row.split('","')[0].strip().strip('"') if row.startswith('"') else 'a program'
        return '%s (PID %s)' % (name, pid)
    except (OSError, StopIteration, subprocess.SubprocessError):
        return 'another program'


def main():
    start = int(sys.argv[1]) if len(sys.argv) > 1 else 8787
    for port in range(start, start + TRIES):
        if not listening(port):
            print('free', port)
            return
        if is_scraper(port):
            print('ours', port)
            return
        print('Port %d is used by %s, not by the Vollna server.' % (port, owner(port)), file=sys.stderr)
    print('none', start)


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Extract data from a page in the Chrome window you are already signed into.

    python3 scrape.py recipes/example.json
    python3 scrape.py recipes/example.json --url https://site/other-page
    python3 scrape.py recipes/example.json --json          # print raw JSON
    python3 scrape.py --url https://example.com --text     # no recipe: just the page text

A recipe is JSON describing one page and what to pull out of it. See README.md.
When the page turns out to be a login page, the script says so and waits while you
log in in Chrome, then carries on by itself.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CHROME_JS = os.path.join(HERE, 'chrome.js')
OUT_DIR = os.path.join(HERE, 'out')
PAGES_DIR = os.path.join(HERE, 'pages')
PROFILE_DIR = os.path.join(HERE, 'chrome-profile')
IS_MAC = sys.platform == 'darwin'
IS_WINDOWS = sys.platform == 'win32'
MAC_CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
LINUX_CHROMES = ('google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser')
WINDOWS_CHROMES = [os.path.join(os.environ.get(base, ''), 'Google', 'Chrome', 'Application', 'chrome.exe')
                   for base in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA')]


def find_chrome():
    """Chrome's executable: $CHROME_BIN if set, else the usual place on macOS or Linux."""
    import shutil

    if os.environ.get('CHROME_BIN'):
        return os.environ['CHROME_BIN']
    if IS_MAC:
        return MAC_CHROME
    if IS_WINDOWS:
        for path in WINDOWS_CHROMES:
            if os.path.isfile(path):
                return path
    for name in LINUX_CHROMES:
        found = shutil.which(name)
        if found:
            return found
    return LINUX_CHROMES[0]        # not found: launching it gives a clear "No such file" error


CHROME_BIN = find_chrome()
COMMON_FLAGS = ['--no-first-run', '--no-default-browser-check']
if not IS_MAC:
    # Linux Chrome encrypts cookies with a key from the desktop keyring, which a headless run may
    # not reach. The basic store uses a fixed key, so the login window and the headless snapshot
    # always agree, and no keyring prompt appears.
    COMMON_FLAGS.append('--password-store=basic')
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        # in a container: Chrome refuses to run as root with its sandbox on, and the default
        # /dev/shm there is too small for it
        COMMON_FLAGS += ['--no-sandbox', '--disable-dev-shm-usage']

STATUS_JS = """(function () {
  var login = %s;
  var text = (document.body ? document.body.innerText : '') || '';
  var needed = false;
  if (login) {
    if (login.selector && document.querySelector(login.selector)) needed = true;
    (login.textIncludes || []).forEach(function (t) { if (text.indexOf(t) >= 0) needed = true; });
    if (login.urlIncludes && location.href.indexOf(login.urlIncludes) >= 0) needed = true;
  }
  var waitFor = %s;
  return JSON.stringify({
    ready: document.readyState,
    url: location.href,
    title: document.title,
    loginNeeded: needed,
    waitReady: waitFor ? !!document.querySelector(waitFor) : true,
    chars: text.length
  });
})()"""

EXTRACT_JS = """(function () {
  var recipe = %s;
  function all(root, selector) { return Array.prototype.slice.call(root.querySelectorAll(selector)); }
  function value(el, spec) {
    if (!el) return null;
    if (spec.attr) return el.getAttribute(spec.attr);
    if (spec.html) return el.innerHTML.trim();
    return ((el.innerText || el.textContent || '')).replace(/[ \\t]+/g, ' ').trim();
  }
  function fields(root, defs) {
    var out = {};
    Object.keys(defs).forEach(function (name) {
      var spec = defs[name];
      if (typeof spec === 'string') spec = { selector: spec };
      if (spec.each) {
        out[name] = all(root, spec.each).map(function (el) {
          return spec.fields ? fields(el, spec.fields) : value(el, spec);
        });
      } else if (spec.all) {
        out[name] = all(root, spec.selector).map(function (el) { return value(el, spec); });
      } else {
        out[name] = value(spec.selector ? root.querySelector(spec.selector) : root, spec);
      }
    });
    return out;
  }
  var data = recipe.fields ? fields(document, recipe.fields) : {};
  if (recipe.text) {
    var main = recipe.textSelector ? document.querySelector(recipe.textSelector) : document.body;
    data.text = main ? (main.innerText || '').replace(/\\n{3,}/g, '\\n\\n').trim() : '';
  }
  return JSON.stringify({ url: location.href, title: document.title, data: data });
})()"""


def find_element(html, selector):
    """Inner HTML of the first element matching a simple selector: tag, .class, #id, or a mix."""
    import re as regex

    parsed = regex.match(r'^([A-Za-z][\w-]*)?((?:[.#][\w-]+)*)$', selector.strip())
    if not parsed:
        return None
    tag = parsed.group(1) or r'[A-Za-z][\w-]*'
    wanted = regex.findall(r'[.#][\w-]+', parsed.group(2) or '')
    classes = [w[1:] for w in wanted if w[0] == '.']
    ids = [w[1:] for w in wanted if w[0] == '#']

    for opening in regex.finditer(r'<(%s)\b([^>]*)>' % tag, html, regex.I):
        attrs = opening.group(2)
        found = regex.search(r'class\s*=\s*"([^"]*)"', attrs, regex.I)
        present = found.group(1).split() if found else []
        if not all(c in present for c in classes):
            continue
        if ids:
            found_id = regex.search(r'id\s*=\s*"([^"]*)"', attrs, regex.I)
            if not found_id or found_id.group(1) not in ids:
                continue
        name = opening.group(1)
        pattern = regex.compile(r'<(/?)%s\b[^>]*>' % regex.escape(name), regex.I)
        depth, pos = 1, opening.end()
        while pos < len(html):
            nxt = pattern.search(html, pos)
            if not nxt:
                break
            depth += -1 if nxt.group(1) else 1
            if depth == 0:
                return html[opening.end():nxt.start()]
            pos = nxt.end()
        return html[opening.end():]
    return None


def text_from_html(html, text_selector=None):
    """Readable text from a saved page, without needing a browser."""
    import html as html_module
    import re as regex

    if text_selector:
        inner = find_element(html, text_selector)
        if inner is None:
            print('note: nothing matched "%s"; using the whole page.' % text_selector, file=sys.stderr)
        else:
            html = inner
    body = regex.sub(r'(?is)<(script|style|head|noscript)[^>]*>.*?</\1>', ' ', html)
    body = regex.sub(r'(?i)<br\s*/?>|</(p|div|tr|td|th|li|h\d|section|article)>', '\n', body)
    body = regex.sub(r'(?s)<[^>]+>', '', body)
    body = html_module.unescape(body)
    body = regex.sub(r'[ \t ]+', ' ', body)
    body = regex.sub(r'\n\s*\n\s*\n+', '\n\n', body)
    return '\n'.join(line.strip() for line in body.splitlines()).strip()


VOLLNA_CATEGORIES = ('Job title', 'Job link', 'Job description', 'Screening Questions', 'Skills',
                     'Attachments')


def attachments(html):
    """The files attached to a job, as [{'name': 'spec.pdf', 'size': '149 KB', 'link': url}], from the last
    "Attachments (N)" list in html. An empty list when there is none.

    On a feed, a job's details (this list included) sit just above that job's data-project-context
    marker, so pass the stretch between the previous marker and the job's own.
    """
    import html as html_module
    import re as regex

    blocks = list(regex.finditer(r'>\s*Attachments \((\d+)\)\s*</div>\s*<ul[^>]*>([\s\S]*?)</ul>', html or ''))
    if not blocks:
        return []
    files = []
    for item in regex.findall(r'<li[^>]*>([\s\S]*?)</li>', blocks[-1].group(2)):
        name = regex.search(r'<span[^>]*\btruncate\b[^>]*>([\s\S]*?)</span>', item)
        size = regex.search(r'<span[^>]*>\s*\(([^()<]*)\)\s*</span>', item)
        if not name:                    # fall back to the link's tooltip: "name - Opens on Upwork..."
            name = regex.search(r'title="([^"]*?)\s*\S\s*Opens on Upwork', item)
        # the file's own Upwork download link; it opens for someone signed in to Upwork
        link = regex.search(r'href="(https://www\.upwork\.com/[^"]+)"', item)
        if name and plain_text(name.group(1)):
            files.append({'name': plain_text(name.group(1)), 'size': size.group(1).strip() if size else None,
                          'link': html_module.unescape(link.group(1)) if link else None})
    return files


def screening_questions(context, html):
    """The client's screening questions, in order, as plain text. An empty list when there are none.

    The row's JSON carries them as clientQuestions; the page also lists them under "Client's
    questions:", which is read when the JSON has none.
    """
    import re as regex

    asked = [plain_text(q) for q in ((context or {}).get('clientQuestions') or [])]
    asked = [q for q in asked if q]
    if asked:
        return asked
    block = regex.search(r"Client(?:'|&#0?39;|&apos;|’)s questions:\s*</div>\s*<ul[^>]*>([\s\S]*?)</ul>", html or '')
    if not block:
        return []
    items = regex.findall(r'<li[^>]*>([\s\S]*?)</li>', block.group(1))
    return [q for q in (plain_text(item) for item in items) if q]


def page_context(html):
    """Who the page thinks you are, and whether Vollna refused to show it."""
    import re as regex

    text = text_from_html(html)
    account = None
    signed = regex.search(r'Signed in as\s*\n?\s*([\w.+-]+@[\w.-]+\.\w+)', text)
    if signed:
        account = signed.group(1)
    else:
        any_email = regex.search(r'[\w.+-]+@[\w.-]+\.\w+', text)
        account = any_email.group(0) if any_email else None
    denied = bool(regex.search(r"do(?:n['’]t| not) have access to this page", text, regex.I))
    return {'account': account, 'accessDenied': denied}


def needs_login(html):
    """True when the page is Vollna's sign-in screen rather than the content asked for."""
    import re as regex

    if regex.search(r'type\s*=\s*["\']password["\']', html, regex.I):
        return True
    head = text_from_html(html)[:400].lower()
    return any(sign in head for sign in ('sign in to', 'log in to', 'sign in with google'))


def parse_vollna(html):
    """Pull the job title, the real Upwork link and the description out of a Vollna result page."""
    import re as regex
    import urllib.parse

    found = dict.fromkeys(VOLLNA_CATEGORIES)

    title_html = find_element(html, '.table-column-title')
    if title_html:
        lines = text_from_html(title_html)
        found['Job title'] = lines.splitlines()[0].strip() if lines else None

    # Vollna wraps the job link in /go?...&url=<double-encoded Upwork URL>
    redirect = regex.search(r'href="(/go\?[^"]*url=[^"&]+)"', html)
    if redirect:
        query = urllib.parse.urlparse(redirect.group(1).replace('&amp;', '&')).query
        encoded = urllib.parse.parse_qs(query).get('url', [''])[0]
        found['Job link'] = urllib.parse.unquote(urllib.parse.unquote(encoded)) or None
    if not found['Job link']:
        direct = regex.search(r'https://www\.upwork\.com/jobs/~\d+', html)
        found['Job link'] = direct.group(0) if direct else None

    description_html = find_element(html, 'div.break-words')
    if description_html:
        found['Job description'] = text_from_html(description_html) or None

    # the first job on the page, like everything else here
    import html as html_module
    import json as json_module
    context = None
    marker = regex.search(r'data-project-context="([^"]*)"', html)
    if marker:
        try:
            context = json_module.loads(html_module.unescape(marker.group(1)))
        except ValueError:
            context = None
    found['Screening Questions'] = screening_questions(context, html)
    # the job's skill tags (the rounded chips between the questions and the project info)
    found['Skills'] = [plain_text(skill) for skill in ((context or {}).get('skills') or [])]
    # the first job's files: its details, this list included, come before its marker
    found['Attachments'] = attachments(html[:marker.start()] if marker else html)
    return found


CLIENT_CATEGORIES = ('Client Rank', 'Payment method verified', 'total spent', 'Hired number',
                     'active job', 'Posted job', 'Hire rate', 'Opened job', 'avg hourly rate',
                     'total hours', 'review score', 'review number', 'Registered', 'country', 'Region')


def parse_client(html):
    """Client details from a Vollna feed row (the first job shown on the page)."""
    import re as regex

    found = dict.fromkeys(CLIENT_CATEGORIES)
    lines = text_from_html(html).splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip().startswith('Client Rank')), None)
    if start is None:
        return found

    window = []
    for line in lines[start:start + 60]:
        if regex.match(r'^(Save job|Required Connects|Mark as)', line.strip()):
            break
        if line.strip():
            window.append(line.strip())
    block = '\n'.join(window)
    digits = lambda text: regex.sub(r'[\s,]', '', text)

    def grab(pattern, clean=True):
        hit = regex.search(pattern, block, regex.I)
        if not hit:
            return None
        return digits(hit.group(1)) if clean else hit.group(1).strip()

    found['Client Rank'] = grab(r'Client Rank\s*-?\s*([A-Za-z ]+)', clean=False)
    payment = regex.search(r'Payment method (not verified|verified|unverified)', block, regex.I)
    found['Payment method verified'] = payment.group(1).lower() if payment else None
    spent = grab(r'\$([\d\s,]+)\s*total spent')
    found['total spent'] = '$' + spent if spent else None
    found['Hired number'] = grab(r'([\d\s,]+)\s*hires')
    found['active job'] = grab(r'([\d\s,]+)\s*active')
    found['Posted job'] = grab(r'([\d\s,]+)\s*jobs posted')
    found['Hire rate'] = grab(r'([\d\s,]+%)\s*hire rate')
    found['Opened job'] = grab(r'([\d\s,]+)\s*open job')
    rate = grab(r'([\d.,\s]+)/hr avg hourly rate')
    found['avg hourly rate'] = rate + '/hr' if rate else None
    found['total hours'] = grab(r'([\d\s,]+)\s*hours paid')
    if regex.search(r'\bno reviews\b', block, regex.I):
        found['review number'] = '0'          # new clients show "no reviews" instead of a score
    else:
        found['review score'] = grab(r'([\d.]+)\s*\n?\s*of\s+[\d\s,]+\s*reviews')
        found['review number'] = grab(r'of\s+([\d\s,]+)\s*reviews')
    found['Registered'] = grab(r'Registered:\s*(.+)', clean=False)

    # After "Registered:" Vollna prints the country (twice) and then the city.
    after = []
    seen_registered = False
    for line in window:
        if seen_registered:
            after.append(line)
        if line.lower().startswith('registered:'):
            seen_registered = True
    if after:
        found['country'] = after[0]
        for line in after[1:]:
            # skip the repeated country, the client's local time and bare counters
            if (line != found['country'] and not regex.match(r'^\d{1,2}:\d{2}', line)
                    and not regex.match(r'^[\d.,]+$', line)):
                found['Region'] = line
                break
    return found


PROJECT_CATEGORIES = ('Time per week', 'Project period', 'Expecting level', 'Project type')


def parse_project(html):
    """How the job is set up: weekly hours, duration, experience level and one-time vs ongoing."""
    import re as regex

    found = dict.fromkeys(PROJECT_CATEGORIES)
    patterns = {
        'Time per week': r'^(?:(?:Less|More) than\s*\d+\s*hrs?/week|\d+\+?\s*hrs?/week)$',
        'Project period': r'^(?:Less than \d+ months?|More than \d+ months?|\d+\s*to\s*\d+\s*months?)$',
        'Expecting level': r'^(?:Entry level|Intermediate|Expert)$',
        'Project type': r'^(?:One-time project|Ongoing project|Complex project)$',
    }

    lines = text_from_html(html).splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip().startswith('Client Rank')), 0)
    for line in lines[start:start + 260]:
        line = line.strip()
        if line.startswith("Client's Work History"):
            break                     # end of the first job's details
        for name, pattern in patterns.items():
            if found[name] is None and regex.match(pattern, line, regex.I):
                found[name] = line
    return found


HISTORY_CATEGORIES = ('job title', 'feedback score to freelancer', 'written feedback to freelancer',
                      'feedback score to client', 'written feedback to client', 'Project period',
                      'project time commitment', 'hourly rate', 'total billed', 'payment type')

WORK_HISTORY_URL = 'https://www.vollna.com/project/%s/work-history'


def parse_work_history(fragment):
    """One dict per past contract in Vollna's "Client's recent history" fragment."""
    import re as regex

    entries = []
    running = regex.search(r'Jobs in progress\s*\((\d+)\)', fragment)
    in_progress = int(running.group(1)) if running else 0
    blocks = fragment.split('<div class="flex items-start gap-2 justify-between">')[1:]
    for block in blocks:
        entry = dict.fromkeys(HISTORY_CATEGORIES)
        entry['status'] = 'in progress' if len(entries) < in_progress else 'completed'

        link = regex.search(r'<a\b[^>]*>([\s\S]*?)</a>', block)
        if link:
            entry['job title'] = ' '.join(text_from_html(link.group(1)).split()) or None
        else:                                   # private jobs have no link
            head = text_from_html(block.split('Freelancer:')[0])
            entry['job title'] = head.splitlines()[0].strip() if head.strip() else None

        for who, score_key, text_key in (
                ('To freelancer:', 'feedback score to freelancer', 'written feedback to freelancer'),
                ('To client:', 'feedback score to client', 'written feedback to client')):
            part = block.split(who, 1)
            if len(part) < 2:
                continue
            # one side's feedback ends where the other side's starts, or at the date column, so a
            # side with no text can never borrow the other side's
            chunk = regex.split(r'To (?:freelancer|client):|<div class="text-sm text-gray-600 w-\[200px\]',
                                part[1], 1)[0]
            score = regex.search(r'<span class="text-sm font-medium">([\d.]+)</span>', chunk)
            if score:
                entry[score_key] = score.group(1)
            # long feedback is shown cut off with a "More" button; the whole text sits in a hidden
            # js-comment-full span next to it
            written = (regex.search(r'<span class="js-comment-full[^"]*">([\s\S]*?)</span>', chunk)
                       or regex.search(r'<div class="text-sm text-gray-700 break-words">([\s\S]*?)</div>', chunk))
            if written:
                entry[text_key] = ' '.join(text_from_html(written.group(1)).split()) or None

        column = regex.search(r'<div class="text-sm text-gray-600 w-\[200px\][^"]*"[^>]*>([\s\S]*?)</div>', block)
        if column:
            info = text_from_html(column.group(1))
            flat = ' '.join(info.split())
            period = regex.match(r'([A-Z][a-z]{2}\s+\d{4})(?:\s*-\s*([A-Z][a-z]{2}\s+\d{4}|Present))?', flat)
            if period:
                entry['Project period'] = (period.group(1) + ' - ' + period.group(2)
                                           if period.group(2) else period.group(1))
            # hourly contracts read "5 hrs @ $31.50/hr Billed: $157.50", fixed-price ones "FIXED $69.00"
            worked = regex.search(r'([\d,.]+)\s*hrs?\s*@\s*\$([\d,.]+)/hr', flat)
            if worked:
                entry['payment type'] = 'hourly'
                entry['project time commitment'] = worked.group(1) + 'hrs'
                entry['hourly rate'] = '$' + worked.group(2) + '/hr'
            billed = regex.search(r'Billed:\s*\$([\d,.]+)', flat)
            if billed:
                entry['total billed'] = '$' + billed.group(1)
            fixed = regex.search(r'FIXED\s*\$([\d,.]+)', flat, regex.I)
            if fixed:
                entry['payment type'] = 'fixed'
                entry['total billed'] = '$' + fixed.group(1)
        entries.append(entry)
    return entries


NAME_STOPWORDS = set("""a an the and or but so if then than that this these those it its he she they them him her
his their was were is are be been being have has had do does did very highly great good nice excellent brilliant
awesome perfect cool amazing wonderful pleasure happy glad thank thanks looking forward recommend recommended
client clients customer buyer employer contract project projects job jobs work working worked task tasks team
communication communications payment paid time timely fast quick easy clear kind friendly professional again
future hope will would can could i we you my our your all always much more best better experience hire hired
hiring freelancer person guy sir madam ok okay yes no cooperation collaboration test finished after agreed
english availability really lot""".split())

_SPACY = 'unloaded'


def spacy_model():
    """The small English model, loaded once. None when spaCy is not installed."""
    global _SPACY
    if _SPACY == 'unloaded':
        try:
            import spacy
            _SPACY = spacy.load('en_core_web_sm')
        except Exception:                      # not installed, or model missing
            _SPACY = None
    return _SPACY


def client_name(history):
    """The client's own name, read out of what freelancers wrote to them.

    spaCy picks the people out of each feedback; a name mentioned in several of them wins. With no
    spaCy available it falls back to capitalised words that are not ordinary praise vocabulary.
    """
    import collections
    import re as regex

    texts = [(entry.get('written feedback to client') or '',
              (entry.get('job title') or ''), entry) for entry in history or []]
    nlp = spacy_model()
    counts = collections.Counter()
    for text, _, _ in texts:
        if not text.strip():
            continue
        # spaCy mislabels plenty of real names (it calls "Devanshu" a place), so take any
        # name-like entity and add the capitalised-word rule as a second opinion.
        found = {word for word in regex.findall(r'\b([A-Z][a-z]{1,14})\b', text)
                 if word.lower() not in NAME_STOPWORDS}
        if nlp is not None:
            for ent in nlp(text).ents:
                if ent.label_ in ('PERSON', 'GPE', 'ORG', 'NORP', 'FAC') and ent.text.split():
                    found.add(ent.text.split()[0].strip())
        for name in found:
            if name.lower() not in NAME_STOPWORDS:
                counts[name] += 1
    if not counts:
        return None, 0

    # "Dev" and "Devanshu" are the same person: merge a short form into the longer one it starts.
    groups = []                       # [{'variants': Counter-like dict, 'total': int}]
    for name, hits in counts.most_common():
        for group in groups:
            if any(name.lower().startswith(other.lower()) or other.lower().startswith(name.lower())
                   for other in group['variants']):
                group['variants'][name] = hits
                group['total'] += hits
                break
        else:
            groups.append({'variants': {name: hits}, 'total': hits})

    best = max(groups, key=lambda group: group['total'])
    # the most used spelling wins; when equally used, the longer one rather than the short prefix
    name = sorted(best['variants'].items(), key=lambda item: (item[1], len(item[0])))[-1][0]
    return name, best['total']


def fetch_work_history(page_html, profile, wait_ms=20000):
    """Vollna loads work history only on demand, from /project/<id>/work-history."""
    import json as json_module
    import re as regex

    project = regex.search(r'data-project-id="(\d+)"', page_html)
    if not project:
        return []
    dom = chrome_dump(WORK_HISTORY_URL % project.group(1), profile, wait_ms, use_snapshot=True)
    try:
        payload = json_module.loads(text_from_html(dom))
    except ValueError:
        return []
    return parse_work_history(payload.get('content') or '')


def plain_text(value):
    """Readable text: no tags, no HTML entities, no stray whitespace.

    Vollna's row JSON is escaped twice and carries <span class="keyword-highlighted"> markup, so a
    description taken straight from it is unreadable.
    """
    import html as html_module
    import re as regex

    if not isinstance(value, str):
        return value
    text = value
    for _ in range(3):                       # &amp;#x27; -> &#x27; -> '
        unescaped = html_module.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    text = regex.sub(r'(?is)<(script|style)[^>]*>.*?</\1>', ' ', text)
    text = regex.sub(r'(?i)<br\s*/?>|</(p|div|li)>', '\n', text)
    text = regex.sub(r'<[^>]+>', '', text)
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = regex.sub(r'[ \t]+', ' ', text)
    text = regex.sub(r'\n{3,}', '\n\n', text)
    return '\n'.join(line.rstrip() for line in text.split('\n')).strip()


def text_lines(value):
    """One entry per line, so a description travels as readable lines instead of escaped "\\n".

    Blank lines are dropped: in JSON each line stands on its own anyway.
    """
    if not isinstance(value, str):
        return value
    return [line for line in (part.strip() for part in value.split('\n')) if line]


def parse_rows(html):
    """Every job row on a feed page, newest first, the way Vollna lists them."""
    import html as html_module
    import json as json_module
    import re as regex
    import urllib.parse

    rows = []
    marks = [m.start() for m in regex.finditer(r'data-project-context="', html)]
    for index, mark in enumerate(marks):
        raw = html[mark + len('data-project-context="'):].split('"', 1)[0]
        try:
            context = json_module.loads(html_module.unescape(raw))
        except ValueError:
            continue
        # a row runs from the end of the previous row to its own context marker: the client block
        # sits above the marker, the details below it
        start = marks[index - 1] if index else 0
        body = html[start:mark] + html[mark:marks[index + 1] if index + 1 < len(marks) else len(html)][:40000]

        # body also holds the previous row's details, links included, so the link must carry this
        # row's own pid; the first link in body would be the previous job's
        project_id = str(context.get('projectId') or '')
        link = None
        redirect = None
        for found in regex.finditer(r'href="(/go\?[^"]*url=[^"&]+)"', body):
            if regex.search(r'[?&;]pid=%s(?:&|$)' % regex.escape(project_id), found.group(1)):
                redirect = found
                break
        if redirect:
            query = urllib.parse.urlparse(redirect.group(1).replace('&amp;', '&')).query
            encoded = urllib.parse.parse_qs(query).get('url', [''])[0]
            link = urllib.parse.unquote(urllib.parse.unquote(encoded)) or None
        if not link:
            # without a pid to match, only look below this row's own marker
            own = html[mark:marks[index + 1] if index + 1 < len(marks) else len(html)][:40000]
            direct = regex.search(r'https://www\.upwork\.com/jobs/(~\d+)', own)
            link = 'https://www.upwork.com/jobs/' + direct.group(1) if direct else None

        budget = context.get('budgetRaw') or {}
        rows.append({
            'projectId': str(context.get('projectId') or ''),
            'Job title': plain_text(context.get('title')),
            'Job link': link,
            'Job description': plain_text(context.get('description')),
            # the row's JSON is the only safe source on a feed: the visible "Client's questions" list
            # sits above the NEXT row's marker, so a page search would hand one job another's questions
            'Screening Questions': screening_questions(context, None),
            # the skill tags: the rounded chips between the client's questions and the project info
            'Skills': [plain_text(skill) for skill in (context.get('skills') or [])],
            # the attached files: listed with the job's details, above its own marker
            'Attachments': attachments(html[start:mark]),
            'budget': budget,
            'client': parse_client(body),
            'project': parse_project(body),
        })
    return rows


def result_from_html(html, url, recipe):
    import html as html_module
    import re as regex

    found = regex.search(r'(?is)<title[^>]*>(.*?)</title>', html)
    title = html_module.unescape(found.group(1)).strip() if found else ''
    return {'url': url, 'title': title,
            'data': {'text': text_from_html(html, recipe.get('textSelector'))}}


def scrape_file(path, recipe):
    with open(path, encoding='utf-8', errors='replace') as handle:
        html = handle.read()
    return result_from_html(html, 'file://' + os.path.abspath(path), recipe)


def chrome_login(url, profile):
    """Open a normal Chrome window on the scraper's own profile so you can log in once."""
    os.makedirs(profile, exist_ok=True)
    subprocess.Popen([CHROME_BIN, '--user-data-dir=' + profile] + COMMON_FLAGS + [url],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print('A separate Chrome window is opening on the scraper profile:\n  %s\n' % profile)
    print('Log in there, then CLOSE that window (the profile cannot be used twice at once)')
    print('and run the same command again without --login.')


# A -journal file exists while Chrome is writing that database. Copying it along lets SQLite roll
# the copy back to the last complete state instead of reading a half-written cookie store.
SNAPSHOT_FILES = ('Local State', 'Default/Cookies', 'Default/Cookies-journal',
                  'Default/Network/Cookies', 'Default/Network/Cookies-journal',
                  'Default/Preferences', 'Default/Login Data')


def snapshot_profile(profile):
    """Copy just the login-related files, so a profile in use by an open window can still be read.

    Chrome only lets one process use a profile, and closing that window throws away session
    cookies - which is how many sites (Vollna included) keep you signed in. Working from a copy
    avoids both problems.
    """
    import shutil
    import tempfile

    snapshot = tempfile.mkdtemp(prefix='scraper-profile-')
    for relative in SNAPSHOT_FILES:
        source = os.path.join(profile, relative)
        if os.path.exists(source):
            target = os.path.join(snapshot, relative)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            try:
                shutil.copy2(source, target)
            except PermissionError:
                # Windows Chrome locks its cookie store while a window is open on the profile
                shutil.rmtree(snapshot, ignore_errors=True)
                sys.exit('A Chrome window is open on this session and Windows lets no one else read '
                         'its login while it is. Close that window (or press Done with close) and '
                         'try again.')
    return snapshot


def chrome_dump(url, profile, wait_ms, use_snapshot=False):
    """Render a page headlessly on the scraper profile and return its HTML."""
    if not os.path.isdir(profile):
        sys.exit('No scraper Chrome profile yet. Run the same command with --login first.')
    if use_snapshot:
        snapshot = snapshot_profile(profile)
        try:
            return chrome_dump(url, snapshot, wait_ms)
        finally:
            import shutil
            shutil.rmtree(snapshot, ignore_errors=True)
    command = ([CHROME_BIN, '--headless=new', '--user-data-dir=' + profile, '--disable-gpu']
               + COMMON_FLAGS + ['--virtual-time-budget=%d' % wait_ms, '--dump-dom', url])
    # Headless Chrome prints the DOM but then keeps running on a saved profile, so take what it
    # printed and stop waiting for it to quit.
    limit = max(20, wait_ms / 1000 + 15)
    # Chrome's own session, so a timeout can kill its renderer and helper processes too; killing
    # only the main one left them running, and a pile of them slowed every later render
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               encoding='utf-8', errors='replace', start_new_session=True)
    try:
        html, stderr = process.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        kill_group(process)
        html, stderr = process.communicate()
    finally:
        kill_group(process)

    if 'profile appears to be in use' in stderr or 'ProcessSingleton' in stderr:
        sys.exit('The scraper Chrome window is still open. Close it and run this again.')
    if not html.strip():
        raise EmptyRender('Chrome rendered nothing within %ds.\n%s' % (limit, stderr.strip()[:500]))
    return html


class EmptyRender(SystemExit):
    """Headless Chrome printed no page. Usually a one-off stall, so a watcher tries again."""


def kill_group(process):
    if IS_WINDOWS:
        # no process groups here: taskkill /T stops Chrome and the helper processes it started
        subprocess.run(['taskkill', '/T', '/F', '/PID', str(process.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return
    import signal

    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def kill_profile_chromes(profile):
    """Stop every Chrome running on this profile, including ones this process did not start."""
    if not IS_WINDOWS:
        subprocess.run(['pkill', '-f', 'user-data-dir=%s' % profile], check=False)
        return
    script = ("Get-CimInstance Win32_Process -Filter \"name='chrome.exe'\" | "
              "Where-Object { $_.CommandLine -and $_.CommandLine.Contains('user-data-dir=' + $env:SCRAPER_PROFILE) } | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }")
    subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
                   env=dict(os.environ, SCRAPER_PROFILE=profile),
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def looks_like_login(html, recipe):
    login = recipe.get('loginWhen') or {}
    text = text_from_html(html)
    for needle in login.get('textIncludes', []):
        if needle in text:
            return True
    return False


def osascript(args):
    """Run the JXA helper and return its stdout, explaining the common Chrome blocks."""
    done = subprocess.run(['osascript', '-l', 'JavaScript', CHROME_JS] + args,
                          capture_output=True, text=True)
    if done.returncode != 0:
        stderr = done.stderr.strip()
        if 'Apple Events' in stderr or '-1743' in stderr or 'not allowed' in stderr:
            sys.exit('Chrome is refusing automation. Two one-time settings:\n'
                     '  1. Chrome menu: View > Developer > Allow JavaScript from Apple Events\n'
                     '  2. macOS: System Settings > Privacy & Security > Automation > allow your terminal to control Chrome')
        sys.exit('Chrome automation failed: ' + stderr)
    return done.stdout.strip()


def run_js(url_prefix, code):
    with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False) as handle:
        handle.write(code)
        path = handle.name
    try:
        raw = osascript(['eval', url_prefix, path])
    finally:
        os.unlink(path)
    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        return {'error': 'unexpected reply from Chrome: ' + raw[:300]}
    if isinstance(result, dict) and 'Apple Events' in str(result.get('error', '')):
        sys.exit('Chrome will not run JavaScript for scripts yet.\n'
                 '  Turn it on once: Chrome menu bar > View > Developer > Allow JavaScript from Apple Events\n'
                 '  Then run this command again.')
    return result


def open_in_chrome(url):
    subprocess.run(['open', '-a', 'Google Chrome', url], check=False)


def tab_prefix(url):
    """Match a tab by scheme+host+path, ignoring any query or fragment."""
    return url.split('?')[0].split('#')[0]


def wait_for_page(url, recipe, wait_seconds):
    """Wait until the page is loaded and not a login page, prompting once if a login is needed."""
    prefix = tab_prefix(url)
    login = json.dumps(recipe.get('loginWhen')) if recipe.get('loginWhen') else 'null'
    wait_for = json.dumps(recipe.get('waitFor')) if recipe.get('waitFor') else 'null'
    code = STATUS_JS % (login, wait_for)

    asked = False
    missing_since = None
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        status = run_js(prefix, code)
        if status.get('error'):
            # A tab that never appears means Chrome opened it somewhere else, or the URL redirected.
            missing_since = missing_since or time.time()
            if time.time() - missing_since > 20:
                sys.exit('No Chrome tab whose address starts with:\n  %s\n'
                         'Chrome said: %s\n'
                         'Open the page yourself and run this again, or check the --url.'
                         % (prefix, status['error']))
            time.sleep(2)
            continue
        missing_since = None
        if status.get('ready') != 'complete' or not status.get('waitReady'):
            time.sleep(2)
            continue
        if status.get('loginNeeded'):
            if not asked:
                print('LOGIN NEEDED: "%s" is showing a sign-in page.' % status.get('title', ''))
                print('Log in in the Chrome window that just opened; this keeps waiting (%ds).' % wait_seconds)
                asked = True
            time.sleep(3)
            continue
        return status
    sys.exit('Gave up after %ds. Page never became ready (log in, then run the command again).' % wait_seconds)


def extract(url, recipe):
    payload = dict(recipe)
    payload.setdefault('text', not recipe.get('fields'))
    return run_js(tab_prefix(url), EXTRACT_JS % json.dumps(payload))


def render(result):
    """Plain text for reading; lists become numbered blocks."""
    lines = ['# %s' % result.get('title', ''), result.get('url', ''), '']
    data = result.get('data', {})
    for name, value in data.items():
        if isinstance(value, list):
            lines.append('%s (%d):' % (name, len(value)))
            for n, item in enumerate(value, 1):
                if isinstance(item, dict):
                    lines.append('  %d.' % n)
                    for key, val in item.items():
                        lines.append('     %-12s %s' % (key + ':', val))
                else:
                    lines.append('  %d. %s' % (n, item))
            lines.append('')
        elif name == 'text':
            lines += ['text:', value, '']
        else:
            lines.append('%-14s %s' % (name + ':', value))
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description='Scrape a page through your logged-in Chrome.')
    parser.add_argument('recipe', nargs='?', help='path to a recipe JSON file')
    parser.add_argument('--url', help='page to open (overrides the recipe url)')
    parser.add_argument('--file', help='read a page saved from the browser (Cmd+S) instead of using Chrome')
    parser.add_argument('--headless', action='store_true',
                        help="render with the scraper's own Chrome profile (no Apple Events needed)")
    parser.add_argument('--login', action='store_true',
                        help='open that profile in a normal window so you can log in, then close it')
    parser.add_argument('--profile', default=PROFILE_DIR, help='where that profile lives')
    parser.add_argument('--save-html', action='store_true', help='also keep the rendered HTML in pages/')
    parser.add_argument('--text', action='store_true', help='include the page text')
    parser.add_argument('--json', action='store_true', dest='as_json', help='print raw JSON')
    parser.add_argument('--wait', type=int, default=300, help='seconds to wait for load/login (default 300)')
    parser.add_argument('--keep-open', action='store_true', help='(tabs are always left open)')
    args = parser.parse_args()

    recipe = {}
    if args.recipe:
        with open(args.recipe, encoding='utf-8') as handle:
            recipe = json.load(handle)
    if args.text:
        recipe['text'] = True

    if args.login:
        url = args.url or recipe.get('url')
        if not url:
            sys.exit('Give a --url or a recipe containing one.')
        chrome_login(url, args.profile)
        return

    if args.file:
        result = scrape_file(args.file, recipe)
    elif args.headless:
        url = args.url or recipe.get('url')
        if not url:
            sys.exit('Give a --url or a recipe containing one.')
        html = chrome_dump(url, args.profile, args.wait * 1000)
        if looks_like_login(html, recipe):
            sys.exit('That page is still showing a login. Run the same command with --login, '
                     'sign in, close that window, then try again.')
        if args.save_html:
            os.makedirs(PAGES_DIR, exist_ok=True)
            path = os.path.join(PAGES_DIR, '%s-%s.html' % (recipe.get('name') or 'page',
                                                           time.strftime('%Y%m%d-%H%M%S')))
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(html)
            print('rendered HTML: %s' % path)
        result = result_from_html(html, url, recipe)
    else:
        url = args.url or recipe.get('url')
        if not url:
            sys.exit('Give a --url, a --file, or a recipe containing a url.')
        if not IS_MAC:
            sys.exit('Driving your open Chrome uses AppleScript, which only exists on macOS.\n'
                     'Use --headless (after --login once) or --file instead.')
        open_in_chrome(url)
        time.sleep(2)
        wait_for_page(url, recipe, args.wait)
        result = extract(url, recipe)
        if result.get('error'):
            sys.exit('Extract failed: %s' % result['error'])

    output = json.dumps(result, indent=2, ensure_ascii=False) if args.as_json else render(result)
    print(output)

    os.makedirs(OUT_DIR, exist_ok=True)
    name = recipe.get('name') or 'page'
    stamp = time.strftime('%Y%m%d-%H%M%S')
    path = os.path.join(OUT_DIR, '%s-%s.json' % (name, stamp))
    with open(path, 'w', encoding='utf-8') as handle:
        json.dump(result, handle, indent=2, ensure_ascii=False)
    print('\nsaved: %s' % path)


if __name__ == '__main__':
    main()

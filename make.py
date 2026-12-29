#!/usr/bin/env python3
"""Makes one small sound file for each public line of The OBJECT:PARADISE Archive, and the page folder that holds them.

    python make.py --set poems --out site        the lines used in public poems
    python make.py --set tapes --tapes a,b ...   every line of these tapes
    python make.py --set more --hours 3 ...      the next tapes that have no sounds yet, about this many hours of them
    python make.py --set update ...              nothing new; only takes out what is no longer public
    python make.py --set beep ...                adds a made-up beep (the test of taking something away again)
    python make.py --set off ...                 an empty page: every sound is gone
    python make.py --set timed ...               what the timer does: takes out what is no longer public, adds what is new; and
                                                 with --look only says if there is anything to do

The page is this script's only memory: what is on it now is kept, as long as the public list still names it. The sounds are
never put in git and never in a cache. A line that is not on the public list is never made, and is checked once more at the end.
"""
import argparse, difflib, email.utils, json, os, re, shutil, subprocess, sys, tempfile, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

SITE = 'https://www.objectparadise.com/'
LISTS = 'https://storage.googleapis.com/op-tv-comments.firebasestorage.app/live/transcripts/'
AGENT = {'User-Agent': 'poem-sounds-maker'}
KBPS, RATE, FRAME, FOLDER = 24, 24000, 72, '24'   # 24 kbps at 24 kHz: every MP3 frame is 72 bytes and 24 ms
ROOM, LEAD, TAIL = 2.5, .12, .22                  # sound taken around a line; what stays around its first and last word
PLAIN_LEAD, PLAIN_TAIL = .1, .2                   # the same for an edge whose word was not found
MOST_OVER = .8                                    # a line never starts earlier or ends later than its written times by more
LOUD, MAX_GAIN = -17.0, 40.0                      # speech level in dB (about -18 LUFS), and the most a quiet tape is raised
MOST_BYTES = 900_000_000                          # the page host allows 1 GB
ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,199}')
KEY = re.compile(r'([A-Za-z0-9][A-Za-z0-9._-]{0,199}):(\d+):([fs])')
BEEP = 'test/beep.mp3'
EAR = ('Systran/faster-whisper-small', '536b0662742c02347bc0e980a01041f333bce120')   # the open listening model, this exact one


NEW_DAYS = 7                                      # the timer makes the lines of tapes whose words changed this recently


class Stop(Exception):
    """Something is not as it should be: publish nothing."""


def why(e): return str(e) if isinstance(e, Stop) else f"{type(e).__name__}{f' {e.code}' if hasattr(e, 'code') else ''}"


# ---------------------------------------------------------------- the network, gently
def ask(url, tries=4, timeout=60):
    for n in range(tries):
        try:
            return urllib.request.urlopen(url if isinstance(url, urllib.request.Request) else urllib.request.Request(url, headers=AGENT), timeout=timeout)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or n == tries - 1: raise
            wait = e.headers.get('Retry-After', '')
            time.sleep(min(300, int(wait)) if wait.isdigit() else 10 * 3 ** n)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if n == tries - 1: raise
            time.sleep(5 * 3 ** n)


def read(url, **k):
    with ask(url, **k) as r: return r.read()


def save(url, path, most):
    with ask(url, timeout=120) as r, open(path, 'wb') as f:
        size = 0
        while part := r.read(1 << 20):
            size += len(part)
            if size > most: raise Stop('a tape answered with far more than was asked')
            f.write(part)
        told = r.headers.get('Content-Length', '')
        if told.isdigit() and int(told) != size: raise Stop('a download was cut off')


# ---------------------------------------------------------------- what is public now
def public_list():
    m = json.loads(read(f'{LISTS}manifest.json?now={int(time.time())}'))
    if m.get('v') != 1 or not isinstance(m.get('films'), dict) or not m['films']: raise Stop('the public list cannot be read')
    return {i: f['file'] for i, f in m['films'].items() if ID.fullmatch(i) and f.get('n', 0) > 0}


def tape_lines(tape, file):
    d = json.loads(read(LISTS + urllib.parse.quote(file)))
    if d.get('id') != tape: raise Stop('the list names another tape')
    return d


def days_old(file):
    """How long ago the public words of a tape last changed."""
    with ask(urllib.request.Request(LISTS + urllib.parse.quote(file), method='HEAD', headers=AGENT)) as r: said = r.headers.get('Last-Modified')
    return (time.time() - email.utils.parsedate_to_datetime(said).timestamp()) / 86400 if said else 0


def name_of(line): return f"{line['s']}-{line['e']}.mp3"


def poem_keys():
    keys = []
    for u in re.findall(r'<loc>(https://www\.objectparadise\.com/poems/[\w-]+)</loc>', read(SITE + 'sitemap-poems.xml').decode()):
        m = re.search(r'<script[^>]*id="op-poem-data"[^>]*>(.*?)</script>', read(u).decode(), re.S)
        if not m: raise Stop('a public poem could not be read')
        p = json.loads(m[1])
        keys += [i['key'] for i in p['items'] if KEY.fullmatch(i.get('key', '')) and i['key'] not in p.get('removed', {})]
    return keys


# ---------------------------------------------------------------- where a line really starts and ends
def plain(word):
    w = unicodedata.normalize('NFKD', word.lower())
    return ''.join(c for c in w if c.isalnum())


def near(a, b): return 1.0 if a == b else difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def align(heard, written):
    """Which heard word is which written word. Returns {written index: heard index}, in order, never crossing."""
    n, m = len(heard), len(written)
    best = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            s = near(heard[i], written[j])
            best[i][j] = max(best[i + 1][j] - .05, best[i][j + 1] - .3, best[i + 1][j + 1] + (s if s >= .65 else -.4))
    i = j = 0; pairs = {}
    while i < n and j < m:
        s = near(heard[i], written[j]); v = best[i][j]
        if abs(v - (best[i + 1][j] - .05)) < 1e-9: i += 1   # equal words: the one that lies with the rest of the line
        elif abs(v - (best[i + 1][j + 1] + (s if s >= .65 else -.4))) < 1e-9:
            if s >= .65: pairs[j] = i
            i += 1; j += 1
        else: j += 1
    return pairs


def edges(line, words, before=True, after=True):
    """(from, to, start word found, end word found), in seconds of the tape. `words`: [(start, end, word)].
    `before`/`after`: the neighbour on that side is public. Beside one that is not, the sound never leaves the written times."""
    s, e = line['s'] / 1000, line['e'] / 1000
    heard = [w for w in words if w[1] > s - 1.6 and w[0] < e + 1.6 and plain(w[2])]
    written = [p for p in map(plain, line['t'].split()) if p]
    pairs = align([plain(w[2]) for w in heard], written)
    a, b, got_a, got_b = s - PLAIN_LEAD * before, e + PLAIN_TAIL * after, False, False
    if len(pairs) >= .6 * len(written):
        if 0 in pairs and abs(heard[pairs[0]][0] - s) <= 1.6:
            k = pairs[0]; got_a = True
            a = max(heard[k][0] - LEAD, min(heard[k - 1][1], heard[k][0]) if k else 0)
        last = len(written) - 1
        if last in pairs and heard[pairs[last]][1] > a + .1:
            k = pairs[last]; got_b = True
            b = min(heard[k][1] + TAIL, max(heard[k][1], heard[k + 1][0] - .03) if k + 1 < len(heard) else 1e9)
    if a < s - MOST_OVER: a, got_a = s - PLAIN_LEAD, False
    if b > e + MOST_OVER: b, got_b = e + PLAIN_TAIL, False
    if not before: a = max(a, s)
    if not after: b = min(b, e)
    if b - a < .15: return max(0, s), e, False, False
    return max(0, a), b, got_a, got_b


def starts(film):
    """The public pieces of a tape: {number: start}."""
    return {int(l['k'].split(':')[1]): l['s'] for l in film['lines']}


def still_right(name, over, film):
    """A file that holds a bit of a neighbour's time may stay only while that very neighbour is public."""
    now = starts(film); return all(now.get(n) == s for n, s in over.get(name, ()))


def groups(lines, room=ROOM, most=28.0):
    """Lines that lie together are listened to together: [(from, to, [lines])], each about `most` seconds or one line."""
    out = []
    for l in sorted(lines, key=lambda l: (l['s'], l['e'])):
        a, b = max(0, l['s'] / 1000 - room), l['e'] / 1000 + room
        if out and a <= out[-1][1] and max(b, out[-1][1]) - out[-1][0] <= most:
            out[-1] = (out[-1][0], max(b, out[-1][1]), out[-1][2] + [l])
        else: out.append((a, b, [l]))
    return out


# ---------------------------------------------------------------- sound
def decode(path, rate, clean):
    import numpy as np
    f = f'aresample={rate}:async=1:first_pts=0' + (',highpass=f=90,lowpass=f=9000' if clean else '')
    r = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-i', path, '-map', '0:a:0', '-vn', '-ac', '1', '-af', f, '-f', 's16le', '-'], capture_output=True)
    if r.returncode or not r.stdout: raise Stop('no sound could be read')
    return np.frombuffer(r.stdout, np.int16)


def level(x):
    """How loud the speech is, in dB: the mean of the parts that are not pauses."""
    import numpy as np
    n = RATE // 10; x = x.astype(np.float64) / 32768
    p = np.array([np.mean(x[i:i + n] ** 2) for i in range(0, max(1, len(x) - n // 2), n)]) + 1e-12
    p = p[p > 1e-7] if (p > 1e-7).any() else p
    return float(10 * np.log10(np.mean(p[p >= np.mean(p) / 10])))


def encode(x):
    gain = min(MAX_GAIN, LOUD - level(x)); d = len(x) / RATE
    f = f'volume={gain:.2f}dB,alimiter=limit=0.8:attack=3:release=60:level=0,afade=t=in:d=0.015,afade=t=out:st={max(0, d - .06):.3f}:d=0.06'
    r = subprocess.run(['ffmpeg', '-v', 'error', '-f', 's16le', '-ar', str(RATE), '-ac', '1', '-i', 'pipe:0', '-af', f, '-c:a', 'libmp3lame', '-b:a', f'{KBPS}k',
                        '-reservoir', '0', '-write_xing', '0', '-id3v2_version', '0', '-f', 'mp3', 'pipe:1'], input=x.tobytes(), capture_output=True)
    if r.returncode or not good(r.stdout): raise Stop('a sound file came out wrong')
    return r.stdout


def good(b):
    """Every frame whole and on its own: that is what lets a player put files one after another."""
    return len(b) >= 4 * FRAME and len(b) % FRAME == 0 and all(b[i] == 0xFF and b[i + 1] == 0xF3 for i in range(0, len(b), FRAME))


def fetch_sound(row, tape, parts, folder):
    """The sound of a tape as [(from, path)]. A few lines: archive.org cuts out just those seconds. Many: the tape once, whole."""
    names = [n for n, there in ((f'light/{tape}.aac', row.get('s')), (f'light/{tape}.mp4', row.get('l')), (row['f'], True)) if there]   # lightest first
    need = sum(b - a for a, b, _ in parts); hosts = [h for h in (row.get('d1'), row.get('d2')) if h]
    few = need < .25 * row['len'] and len(parts) <= 40
    for name in (n for n in names if not (few and n.endswith('.aac'))):   # it cuts films, not sound files
        for host in hosts:
            url = f"https://{host}{row['dir']}/{urllib.parse.quote(name)}"
            try:
                if not few:
                    p = os.path.join(folder, 'tape'); save(url, p, 6_000_000_000); return [(0.0, p)]
                got = []
                for n, (a, b, _) in enumerate(parts):
                    p = os.path.join(folder, f'part{n}'); save(f'{url}?start={a:.3f}&end={b:.3f}', p, int(4e6 + (b - a) * 2e6))
                    d = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', p], capture_output=True, text=True).stdout or 0)
                    if d > b - a + 1: raise Stop('the cut was not made')
                    got.append((a, p)); time.sleep(1)
                return got
            except (Stop, OSError) as e: print(f'  one address did not work ({why(e)})')
    raise Stop('no sound')


class Ear:
    def __init__(self, folder=None):
        from faster_whisper import WhisperModel
        which = {} if folder else {'revision': EAR[1]}
        self.m = WhisperModel(folder or EAR[0], device='cpu', compute_type='int8', cpu_threads=os.cpu_count() or 2, **which)

    def words(self, x, at, lang):
        import numpy as np
        x = x.astype(np.float32) / 32768; top = float(np.abs(x).max()) if len(x) else 0
        if top < 1e-4: return []
        seg, _ = self.m.transcribe(x * min(100, .9 / top), language=lang, word_timestamps=True, beam_size=1, condition_on_previous_text=False)
        return [(at + float(w.start), at + float(w.end), w.word) for s in seg for w in s.words]


def make_tape(tape, row, film, lines, out, ear, pool):
    """Makes the files of `lines` (of one tape). Returns (made, both edges found, {file: the neighbours whose time it touches})."""
    made = found = 0; over = {}
    cues = starts(film)
    parts = groups(lines)
    with tempfile.TemporaryDirectory() as tmp:
        jobs = []; sources = fetch_sound(row, tape, parts, tmp); whole = len(sources) == 1 and sources[0][0] == 0.0 and sources[0][1].endswith('tape')
        pcm = {}
        for n, (a, b, some) in enumerate(parts):
            base, path = sources[0] if whole else sources[n]
            if path not in pcm: pcm = {path: (decode(path, 16000, False), decode(path, RATE, True))}
            low, high = pcm[path]
            words = ear.words(low[int((a - base) * 16000):int((b - base) * 16000)], a, film.get('lang') or 'en')
            for l in some:
                i, kind = int(l['k'].split(':')[1]), l['k'][-1]
                end = i if kind == 'f' else max([i] + [c for c in cues if c > i and any(x['k'] == f'{tape}:{c}:f' and x['e'] <= l['e'] for x in film['lines'])])
                f, t, ga, gb = edges(l, words, i - 1 in cues, end + 1 in cues)
                x = high[int((f - base) * RATE):int((t - base) * RATE)]
                if len(x) < RATE * .15: continue
                near_by = [(n, cues[n]) for n, yes in ((i - 1, f < l['s'] / 1000), (end + 1, t > l['e'] / 1000)) if yes and n in cues]
                if near_by: over[name_of(l)] = near_by
                found += ga and gb; jobs.append((l, pool.submit(encode, x)))
        os.makedirs(os.path.join(out, FOLDER, tape), exist_ok=True)
        for l, job in jobs:
            with open(os.path.join(out, FOLDER, tape, name_of(l)), 'wb') as f: f.write(job.result())
            made += 1
    return made, found, over


# ---------------------------------------------------------------- the page as it is now
def page_now(page, first):
    """(files, over, full: every tape was tried once, beep: the made-up beep is on it)."""
    try: d = json.loads(read(f'{page}list.json?now={time.time_ns()}', tries=2))
    except urllib.error.HTTPError as e:
        if e.code == 404 and first: return {}, {}, False, False
        raise Stop('the page cannot be read (is this its first time? then say --first)')
    if d.get('v') != 1 or d.get('kbps') != KBPS: raise Stop('the page holds something else')
    return {t: set(n) for t, n in d['files'].items()}, d['over'], d['full'], d['beep']


def bring_over(page, keep, out, pool):
    """Copies the sounds that stay from the page. Returns how many came over whole."""
    def one(x):
        t, n = x
        try: b = read(f'{page}{FOLDER}/{t}/{n}')
        except OSError: return 0
        if not good(b): return 0
        os.makedirs(os.path.join(out, FOLDER, t), exist_ok=True)
        with open(os.path.join(out, FOLDER, t, n), 'wb') as f: f.write(b)
        return 1
    return sum(pool.map(one, [(t, n) for t in keep for n in sorted(keep[t])]))


def on_disk(out):
    root = os.path.join(out, FOLDER)
    return {t: set(os.listdir(os.path.join(root, t))) for t in (os.listdir(root) if os.path.isdir(root) else [])}


def last_look(out, over):
    """The list again, right before publishing: whatever is no longer public goes, and what holds a bit of it."""
    public = public_list(); gone = 0
    for t, names in on_disk(out).items():
        film = tape_lines(t, public[t]) if t in public else {'lines': []}
        ok = {n for n in map(name_of, film['lines']) if still_right(n, over.get(t, {}), film)}
        for n in names - ok: os.remove(os.path.join(out, FOLDER, t, n)); gone += 1
        if not names & ok: os.rmdir(os.path.join(out, FOLDER, t))
    return gone


def finish(out, over, full=False):
    files = on_disk(out); over = {t: {n: v for n, v in over.get(t, {}).items() if n in files[t]} for t in sorted(files)}; size = sum(os.path.getsize(os.path.join(out, FOLDER, t, n)) for t in files for n in files[t])
    if size > MOST_BYTES: raise Stop(f'{size // 10**6} MB is more than the page may hold')
    with open(os.path.join(out, 'list.json'), 'w') as f:
        json.dump({'v': 1, 'kbps': KBPS, 'made': time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime()), 'files': {t: sorted(files[t]) for t in sorted(files)}, 'over': over, 'full': full, 'beep': os.path.exists(os.path.join(out, BEEP))}, f, separators=(',', ':'))
    shutil.copy(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'page.html'), os.path.join(out, 'index.html'))
    return sum(map(len, files.values())), size


def tell(**k):
    """For the workflow. go: there is something to publish. tools: sound will be made (taking away needs no tools, and never waits for them)."""
    if p := os.environ.get('GITHUB_OUTPUT'):
        with open(p, 'a') as f: f.write(''.join(f"{n}={'true' if v else 'false'}\n" for n, v in k.items()))


class Plan:
    """What stays on the page, and what is to be made."""
    def __init__(self, o):
        self.now, self.over, self.full, self.beep = page_now(o.page, o.first); self.public = public_list(); self.films = {}; self.rows = None
        self.keep = {t: {n for n in names & set(self.listed(t)) if still_right(n, self.over.get(t, {}), self.film(t))} for t, names in self.now.items() if t in self.public}
        self.had, self.stay = sum(map(len, self.now.values())), sum(map(len, self.keep.values()))
        if self.had > 200 and self.stay < .6 * self.had and not o.shrink: raise Stop(f'{self.had - self.stay} of {self.had} sounds would go at once: look first, then say --shrink')
        self.want = {t: {n: self.listed(t)[n] for n in self.now[t] & set(self.listed(t)) - self.keep[t]} for t in self.keep}   # held a bit of a line that went: made anew
        if o.set in ('poems', 'timed'):
            for k in poem_keys():
                t = k.split(':')[0]
                if t in self.public: self.add(t, [l for l in self.film(t)['lines'] if l['k'] == k])
        if o.set == 'tapes':
            ids = [t for t in o.tapes.split(',') if t]
            if bad := [t for t in ids if t not in self.public]: raise Stop(f'{len(bad)} of these tapes are not on the public list')
            for t in ids: self.add(t, self.film(t)['lines'])
        if o.set == 'more' or (o.set == 'timed' and self.full): self.next_tapes(o)
        self.want = {t: v for t, v in self.want.items() if v}

    def film(self, t): return self.films.get(t) or self.films.setdefault(t, tape_lines(t, self.public[t]))
    def listed(self, t): return {name_of(l): l for l in self.film(t)['lines']}
    def add(self, t, lines): self.want.setdefault(t, {}).update({name_of(l): l for l in lines if name_of(l) not in self.keep.get(t, ())})
    def row(self, t):
        if self.rows is None: self.rows = json.loads(read(SITE + 'op-archive-files.json')); self.rows = self.rows.get('files', self.rows)
        return self.rows.get(t)

    def next_tapes(self, o):
        """Tapes with lines that have no sound yet, about o.hours of them. The timer looks only at tapes whose words are new or
        changed: one that cannot be made is not fetched again day after day."""
        left = o.hours * 3600
        for t in sorted(self.public):
            if all(n in self.keep.get(t, ()) for n in self.listed(t)) or not self.row(t): continue
            if o.set == 'timed' and days_old(self.public[t]) > NEW_DAYS: continue
            long = self.row(t).get('len') or 0
            if long > left and left < o.hours * 3600: return
            self.add(t, self.film(t)['lines']); left -= long
        if o.set == 'more': self.full = True

    @property
    def anything(self): return bool(self.had != self.stay or self.want or self.beep)


def run(o):
    if o.look:
        if o.set == 'off': return tell(go=True, tools=False)
        p = Plan(o); print(f'{p.had - p.stay} to take out, {sum(map(len, p.want.values()))} to make')
        return tell(go=o.set != 'timed' or p.anything, tools=bool(p.want) or o.set == 'beep')
    if os.path.exists(o.out): raise Stop(f'{o.out} is already there')
    os.makedirs(o.out)
    if o.set == 'off': tell(go=True); return finish(o.out, {})
    p = Plan(o); over = p.over
    with ThreadPoolExecutor(8) as pool:
        copied = bring_over(o.page, p.keep, o.out, pool)
        if copied < p.stay: raise Stop(f'{p.stay - copied} sounds could not be read from the page')
        made = found = 0; failed = []
        if p.want and not o.no_tools:   # without tools the hidden still goes, and what is missing is made another time
            ear = Ear(o.ear)
            for n, (t, lines) in enumerate(p.want.items(), 1):   # by number: anyone may read this log, and tape names hold people's names
                t0 = time.time()
                try: a, b, c = make_tape(t, p.row(t), p.film(t), list(lines.values()), o.out, ear, pool)
                except (Stop, KeyError, TypeError, OSError, subprocess.SubprocessError) as e: failed.append(t); print(f'tape {n} of {len(p.want)}: left out ({why(e)})'); continue
                made += a; found += b; over[t] = {f: v for f, v in over.get(t, {}).items() if f not in lines} | c
                print(f'tape {n} of {len(p.want)}: {a} of {len(lines)} lines in {time.time() - t0:.0f} s, both edge words found in {b}', flush=True); time.sleep(3)
    gone = last_look(o.out, over)
    if o.set == 'beep':
        os.makedirs(os.path.join(o.out, 'test'))
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1', '-ac', '1', '-ar', str(RATE), '-c:a', 'libmp3lame', '-b:a', f'{KBPS}k', '-reservoir', '0', '-write_xing', '0', '-id3v2_version', '0', os.path.join(o.out, BEEP)], check=True)
    count, size = finish(o.out, over, p.full)
    say = f'{count} sounds on the page, {size / 1e6:.1f} MB. New: {made} (both edge words found in {found}). Kept: {copied}. Taken out: {p.had - p.stay} before, {gone} at the last look. Tapes left out: {len(failed)}.'
    print(say); tell(go=o.set != 'timed' or made or gone or p.had != p.stay or p.beep)   # the timer publishes only a real change
    if s := os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(s, 'a') as f: f.write(say + '\n')
    return count, size


def options(argv=None):
    a = argparse.ArgumentParser(description='Makes the poem sounds.')
    a.add_argument('--set', required=True, choices=['beep', 'update', 'poems', 'tapes', 'more', 'timed', 'off']); a.add_argument('--look', action='store_true'); a.add_argument('--no-tools', action='store_true')
    a.add_argument('--tapes', default=''); a.add_argument('--hours', type=float, default=3)
    a.add_argument('--page', default='https://object-paradise.github.io/poem-sounds/'); a.add_argument('--out', default='site')
    a.add_argument('--first', action='store_true'); a.add_argument('--shrink', action='store_true'); a.add_argument('--ear', default=None)
    return a.parse_args(argv)


if __name__ == '__main__':
    try: run(options())
    except Stop as e: sys.exit(f'STOPPED, nothing to publish: {e}')
    except Exception as e: sys.exit(f'STOPPED, nothing to publish: {why(e)}, line {e.__traceback__.tb_next and e.__traceback__.tb_next.tb_lineno}')   # no more than this: the log is public

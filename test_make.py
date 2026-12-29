"""python3 -m unittest   (needs ffmpeg and numpy; no network, no listening model)"""
import io, json, os, pathlib, shutil, subprocess, tempfile, unittest, urllib.error
from unittest import mock
import numpy as np
import make

def line(i, s, e, t='one two three four', k='f', tape='a'): return {'k': f'{tape}:{i}:{k}', 's': s, 'e': e, 't': t}
def said(at, text, step=.4): return [(at + n * step, at + n * step + .3, w) for n, w in enumerate(text.split())]
def noise(sec, amp=.05): return (np.random.default_rng(1).normal(0, amp, int(make.RATE * sec)) * 32767).clip(-32768, 32767).astype(np.int16)


class Edges(unittest.TestCase):
    def test_cut_at_the_words_and_not_into_the_neighbours(self):
        words = said(9.3, 'and so') + said(10.4, 'one two three four') + said(12.15, 'then more')
        f, t, a, b = make.edges(line(3, 10000, 12000), words)
        self.assertTrue(a and b); self.assertAlmostEqual(f, 10.28, 2); self.assertAlmostEqual(t, 12.12, 2)
    def test_a_long_pause_after_the_last_word_is_left_off(self):
        f, t, a, b = make.edges(line(3, 10000, 13500, 'place as well'), said(10, 'place as well'))
        self.assertTrue(b); self.assertLess(t, 11.4)
    def test_small_mishearings_still_count(self):
        f, t, a, b = make.edges(line(3, 10000, 12000, 'some coincidences, some passersby'), said(10.1, 'some coincidence some passers-by'))
        self.assertTrue(a and b)
    def test_words_not_found_keep_the_written_times_with_a_little_extra(self):
        self.assertEqual(make.edges(line(3, 10000, 12000), said(10, 'nothing like it here'))[:2], (9.9, 12.2))
    def test_no_extra_beside_a_line_that_is_not_public(self):
        self.assertEqual(make.edges(line(3, 10000, 12000), [], before=False, after=False)[:2], (10.0, 12.0))
        self.assertEqual(make.edges(line(3, 10000, 12000), [], before=False)[:2], (10.0, 12.2))
    def test_hidden_words_beside_a_line_never_get_in(self):
        w = said(8.8, 'the secret name') + said(10.1, 'the dog went home')
        self.assertEqual(make.edges(line(3, 10000, 12000, 'the dog went home'), w, before=False)[0], 10.0)
        self.assertGreater(make.edges(line(3, 10000, 12000, 'the dog went home'), w)[0], 9.8)   # and the nearer "the" is the line's own
        w = said(10, 'and then we') + said(12.2, 'never tell him go')
        self.assertEqual(make.edges(line(3, 10000, 12000, 'and then we go'), w, after=False)[1], 12.0)
        self.assertLessEqual(make.edges(line(3, 10000, 12000, 'and then we go'), w)[1], 12.2)   # too far to be this line's word
        for words in (w, said(9.5, 'one two three four'), said(10.6, 'one two three four')):
            f, t, *_ = make.edges(line(3, 10000, 12000), words, before=False, after=False); self.assertTrue(f >= 10 and t <= 12)
    def test_the_same_words_far_away_are_not_this_line(self):
        self.assertEqual(make.edges(line(3, 10000, 12000), said(4, 'one two three four'))[:2], (9.9, 12.2))


class Sound(unittest.TestCase):
    def test_files_are_whole_frames_even_loudness_and_can_be_joined(self):
        quiet, loud = make.encode(noise(1.5, .002)), make.encode(noise(1.5, .2))   # .002 needs 37 dB, as the quietest real tape does
        for b in (quiet, loud): self.assertTrue(make.good(b)); self.assertAlmostEqual(len(b) / 3000, 1.5, delta=.12)
        back = lambda b: np.frombuffer(subprocess.run(['ffmpeg', '-v', 'error', '-f', 'mp3', '-i', 'pipe:0', '-f', 's16le', 'pipe:1'], input=b, capture_output=True).stdout, np.int16)
        self.assertLess(abs(make.level(back(quiet)) - make.level(back(loud))), 2)
        self.assertAlmostEqual(len(back(quiet + loud)) / make.RATE, len(quiet + loud) / 3000, delta=.06)
    def test_near_silence_is_not_blown_up_without_end(self):
        back = np.frombuffer(subprocess.run(['ffmpeg', '-v', 'error', '-f', 'mp3', '-i', 'pipe:0', '-f', 's16le', 'pipe:1'], input=make.encode(noise(1.5, .0004)), capture_output=True).stdout, np.int16)
        self.assertLess(make.level(back), make.LOUD - 5)
    def test_a_broken_file_is_seen(self):
        b = make.encode(noise(1)); self.assertFalse(make.good(b[:-1])); self.assertFalse(make.good(b'<html>' + b[6:])); self.assertFalse(make.good(b''))
    def test_lines_together_are_heard_together(self):
        g = make.groups([line(1, 10000, 12000), line(2, 12000, 15000), line(9, 200000, 260000)])
        self.assertEqual([len(x[2]) for x in g], [2, 1])


class Page(unittest.TestCase):
    """The whole round with a made-up archive and a made-up page: what `live` holds is what the last run published."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.live = None
        self.lines = {t: [line(i, i * 2000, i * 2000 + 1500, tape=t) for i in range(5)] for t in ('a', 'b')}
        self.poems = ['a:1:f', 'b:2:f', 'gone:1:f', 'a:77:f']
        def read(url, **k):
            if url.startswith('page/'):
                p = os.path.join(self.live or '/nowhere', url[5:].split('?')[0])
                if not os.path.isfile(p): raise urllib.error.HTTPError(url, 404, 'no', {}, io.BytesIO())
                return pathlib.Path(p).read_bytes()
            return json.dumps({t: {'f': 'x.mp4', 'len': 10} for t in ('a', 'b', 'c')}).encode()
        def tape(t, row, film, lines, out, ear, pool):
            os.makedirs(f'{out}/24/{t}', exist_ok=True)
            self.made += [make.name_of(l) for l in lines]
            for l in lines: pathlib.Path(out, '24', t, make.name_of(l)).write_bytes(self.sound)
            now = make.starts(film); near = {make.name_of(l): [(n - 1, now[n - 1])] for l in lines if (n := int(l['k'].split(':')[1])) - 1 in now}
            return len(lines), 0, near   # every line here holds a bit of the one before it
        self.sound = make.encode(noise(.5))
        for name, f in dict(read=read, days_old=lambda f: self.old, public_list=lambda: {t: t for t in self.lines}, tape_lines=lambda t, f: {'id': t, 'lines': self.lines[t]},
                            poem_keys=lambda: self.poems, make_tape=tape, Ear=lambda folder: None).items():
            p = mock.patch.object(make, name, f); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(make.time, 'sleep'); p.start(); self.addCleanup(p.stop); self.addCleanup(shutil.rmtree, self.tmp)
        self.n = 0; self.made = []; self.old = 1
        p = mock.patch.dict(os.environ); p.start(); self.addCleanup(p.stop); os.environ.pop('GITHUB_STEP_SUMMARY', None)   # made-up numbers stay out of the real report
    def go(self, which, *more):
        self.n += 1; out = f'{self.tmp}/{self.n}'
        with mock.patch('builtins.print'): make.run(make.options(['--set', which, '--page', 'page/', '--out', out, *more]))
        self.live = out; return {f'{t}/{n}' for t, v in make.on_disk(out).items() for n in v}
    def test_poems_then_all_then_a_line_and_a_tape_withdrawn(self):
        self.assertEqual(self.go('poems', '--first'), {'a/2000-3500.mp3', 'b/4000-5500.mp3'})
        self.assertEqual(len(self.go('tapes', '--tapes', 'a')), 6)
        self.made = []; self.lines['a'].pop(1); self.assertNotIn('a/2000-3500.mp3', self.go('update'))
        del self.lines['b']; self.assertFalse([x for x in self.go('update') if x.startswith('b')])
        self.assertFalse(os.path.exists(f'{self.live}/24/b'))
        self.assertNotIn('b', json.loads(pathlib.Path(self.live, 'list.json').read_text())['files'])
    def test_a_line_withdrawn_while_the_job_runs_never_gets_out(self):
        real = make.make_tape
        def late(*a): r = real(*a); self.lines['a'] = [l for l in self.lines['a'] if l['k'] != 'a:1:f']; return r
        with mock.patch.object(make, 'make_tape', late): self.assertEqual(self.go('poems', '--first'), {'b/4000-5500.mp3'})
    def test_a_file_with_a_bit_of_a_line_hidden_later_is_made_anew(self):
        self.go('tapes', '--first', '--tapes', 'a'); self.made.clear(); self.lines['a'].pop(1)
        after = self.go('update'); self.assertIn('a/4000-5500.mp3', after); self.assertEqual(self.made, ['4000-5500.mp3'])
        self.assertNotIn('4000-5500.mp3', json.loads(pathlib.Path(self.live, 'list.json').read_text())['over'].get('a', {}))
    def test_a_neighbour_hidden_while_the_job_runs_takes_the_file_along(self):
        real = make.make_tape
        def late(*a): r = real(*a); self.lines['a'] = [l for l in self.lines['a'] if l['k'] != 'a:0:f']; return r
        with mock.patch.object(make, 'make_tape', late): self.assertNotIn('a/2000-3500.mp3', self.go('poems', '--first'))
    def test_it_stops_when_a_sound_cannot_be_read_back(self):
        self.go('poems', '--first'); os.remove(f'{self.live}/24/a/2000-3500.mp3')
        with self.assertRaises(make.Stop): self.go('update')
    def timer(self):
        """What the workflow does on a timer: look, and only then make; returns None when nothing is published."""
        self.tools = None
        def said(f):
            p = f'{self.tmp}/out'; pathlib.Path(p).write_text(''); os.environ['GITHUB_OUTPUT'] = p
            try: r = f()
            finally: del os.environ['GITHUB_OUTPUT']
            told = dict(x.split('=') for x in pathlib.Path(p).read_text().split()); self.tools = told.get('tools', self.tools)
            return told['go'] == 'true', r
        live = self.live
        with mock.patch('builtins.print'): go, _ = said(lambda: make.run(make.options(['--set', 'timed', '--look', '--page', 'page/'])))
        if not go: return None
        go, files = said(lambda: self.go('timed'))
        if not go: self.live = live; return None
        return files
    def test_the_timer_rests_when_nothing_changed(self):
        self.go('poems', '--first'); self.made.clear(); self.assertIsNone(self.timer()); self.assertEqual(self.made, [])
    def test_the_timer_takes_out_a_hidden_line_and_a_hidden_tape(self):
        self.go('poems', '--first'); self.lines['a'].pop(1); self.assertEqual(self.timer(), {'b/4000-5500.mp3'}); self.assertEqual(self.tools, 'false')
        del self.lines['b']; self.assertEqual(self.timer(), set()); self.assertIsNone(self.timer())
    def test_the_timer_follows_a_corrected_time_and_a_new_poem(self):
        self.go('poems', '--first'); self.lines['a'][1] = line(1, 2100, 3600); self.assertEqual(self.timer(), {'a/2100-3600.mp3', 'b/4000-5500.mp3'})
        self.assertEqual(self.tools, 'true'); self.poems.append('b:4:f'); self.assertIn('b/8000-9500.mp3', self.timer())
    def test_the_timer_does_not_start_the_big_run_by_itself(self):
        self.go('poems', '--first'); self.assertIsNone(self.timer())
        self.go('more'); self.lines['c'] = [line(0, 0, 1500, tape='c')]; self.assertIn('c/0-1500.mp3', self.timer())
    def test_the_timer_does_not_try_an_old_tape_that_fails_every_day(self):
        self.go('more', '--first'); self.lines['c'] = [line(0, 0, 1500, tape='c')]; self.old = 30; self.assertIsNone(self.timer())
    def test_the_timer_publishes_nothing_when_making_failed(self):
        self.go('more', '--first'); self.lines['c'] = [line(0, 0, 1500, tape='c')]
        with mock.patch.object(make, 'make_tape', mock.Mock(side_effect=make.Stop('no sound'))): self.assertIsNone(self.timer())
    def test_a_big_run_goes_on_where_it_stopped(self):
        first = self.go('more', '--first', '--hours', '0.003'); self.assertEqual({x[0] for x in first}, {'a'})
        self.assertFalse(json.loads(pathlib.Path(self.live, 'list.json').read_text())['full'])
        self.assertEqual({x[0] for x in self.go('more', '--hours', '0.003')}, {'a', 'b'}); self.assertTrue(json.loads(pathlib.Path(self.live, 'list.json').read_text())['full'])
    def test_the_log_names_no_tape_and_no_words(self):
        said = io.StringIO(); real = make.make_tape; self.lines['ann-smith'] = [line(0, 0, 1500, 'my own secret words', tape='ann-smith')]
        def some(t, *a):
            if t == 'b': raise make.Stop('no sound')
            if t == 'ann-smith': raise KeyError(t)
            return real(t, *a)
        out = f'{self.tmp}/log'
        with mock.patch.object(make, 'make_tape', some), mock.patch('sys.stdout', said), mock.patch.object(make.Plan, 'row', lambda s, t: {'len': 1}):
            make.run(make.options(['--set', 'more', '--first', '--page', 'page/', '--out', out]))
        self.assertIn('tape 2 of 3: left out (KeyError)', said.getvalue()); self.assertNotRegex(said.getvalue(), 'ann|smith|secret|one two')
    def test_without_the_tools_the_hidden_line_still_goes(self):
        self.go('poems', '--first'); self.lines['a'].pop(1); self.poems.append('b:4:f'); self.made.clear()
        self.assertEqual(self.go('update', '--no-tools'), {'b/4000-5500.mp3'}); self.assertEqual(self.go('timed', '--no-tools'), {'b/4000-5500.mp3'}); self.assertEqual(self.made, [])
    def test_the_beep_comes_and_goes(self):
        self.go('beep', '--first'); self.assertTrue(os.path.isfile(f'{self.live}/test/beep.mp3'))
        self.poems = []; self.assertEqual(self.timer(), set()); self.assertFalse(os.path.exists(f'{self.live}/test'))
        self.go('beep'); self.go('update'); self.assertFalse(os.path.exists(f'{self.live}/test'))
    def test_off_leaves_nothing(self):
        self.go('poems', '--first'); self.assertEqual(self.go('off'), set())
        self.assertEqual(sorted(os.listdir(self.live)), ['index.html', 'list.json'])
    def test_it_stops_when_the_page_cannot_be_read(self):
        with self.assertRaises(make.Stop): self.go('update')
    def test_it_stops_when_too_much_would_go_at_once(self):
        self.lines['a'] = [line(i, i * 2000, i * 2000 + 1500) for i in range(300)]; self.go('tapes', '--first', '--tapes', 'a')
        self.lines['a'] = self.lines['a'][:20]
        with self.assertRaises(make.Stop): self.go('update')
        self.assertEqual(len(self.go('update', '--shrink')), 20)
    def test_a_tape_that_is_not_public_cannot_be_asked_for(self):
        with self.assertRaises(make.Stop): self.go('tapes', '--first', '--tapes', '../x')


class Net(unittest.TestCase):
    def test_a_download_that_is_cut_off_is_not_used(self):
        class R(io.BytesIO): headers = {'Content-Length': '10'}
        with mock.patch.object(make, 'ask', lambda *a, **k: R(b'12345')), tempfile.TemporaryDirectory() as t, self.assertRaises(make.Stop): make.save('u', t + '/x', 100)
    def test_a_busy_server_is_given_time_and_a_no_is_a_no(self):
        def answer(codes):
            def f(*a, **k):
                c = codes.pop(0)
                if c == 200: return 'ok'
                raise urllib.error.HTTPError('u', c, 'x', {'Retry-After': '7'}, io.BytesIO())
            return f
        with mock.patch.object(make.time, 'sleep') as s, mock.patch('urllib.request.urlopen', answer([429, 503, 200])):
            self.assertEqual(make.ask('http://x'), 'ok'); self.assertEqual([c.args[0] for c in s.call_args_list], [7, 7])
        with mock.patch.object(make.time, 'sleep') as s, mock.patch('urllib.request.urlopen', answer([404])):
            with self.assertRaises(urllib.error.HTTPError): make.ask('http://x')
            s.assert_not_called()

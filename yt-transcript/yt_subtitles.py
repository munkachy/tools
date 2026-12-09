#!/usr/bin/env python3
"""A YouTube video's whole conversation: what is spoken (YouTube's captions) together with the subtitles burned into
the picture (often a translation of people speaking another language, which the captions leave out).

The burned-in subtitles are read off the video itself: it is downloaded (720p at most), a frame is taken twice a
second from a strip along the bottom, the white subtitle letters are kept and everything else turned white, the text
is read with Tesseract, and the many readings of each subtitle are merged into one. Everything runs on this computer.

Setup:   pip install -U yt-dlp ; brew install ffmpeg tesseract
Usage:   python yt_subtitles.py URL                # captions and on-screen subtitles, in time order
         python yt_subtitles.py URL -o out.txt     # also save to a file
         python yt_subtitles.py URL --only-screen  # just the on-screen subtitles
Options: --strip TOP,BOTTOM (fractions of the height, default 0.80,0.98) if a video puts its subtitles elsewhere;
         --level N (0-255, default 205): how white a pixel must be to count as subtitle (lower it for grey text).
"""
import argparse, concurrent.futures as cf, difflib, glob, os, re, shutil, subprocess, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from yt_transcript import fetch_vtt, parse_vtt  # noqa: E402

DICT = '/usr/share/dict/words'
EXTRA = {'yopo', 'okay', 'gonna', 'yeah', 'shaman', 'shamans', "don't", "can't", "it's", "i'm", "that's", "we're", "you're"}


def words():
    try:
        w = {x.strip().lower() for x in open(DICT, encoding='utf-8', errors='ignore')}
    except OSError:
        w = set()
    return w | EXTRA


def known(w, W):
    """A real word? The Mac's word list has no plurals or verb endings, so those are tried off too."""
    w = re.sub(r"[^A-Za-z']", '', w).lower().strip("'")
    if not w:
        return False
    if w in W or w in ('a', 'i'):
        return True
    w = re.sub(r"'s$", '', w)
    for end, back in (('ies', 'y'), ('es', ''), ('s', ''), ('ed', ''), ('ed', 'e'), ('ing', ''), ('ing', 'e'),
                      ('d', ''), ("n't", ''), ('er', ''), ('est', ''), ('ly', '')):
        if w.endswith(end) and (w[:-len(end)] + back) in W:
            return True
    return w in W


def download(url, d):
    out = os.path.join(d, 'v.mp4')
    subprocess.run(['yt-dlp', '-q', '--no-warnings', '-f',
                    'bv*[height<=720][vcodec^=avc1]/bv*[height<=720]/b[height<=720]/bv*/b',
                    '-o', os.path.join(d, 'v.%(ext)s'), url], check=True)
    return sorted(glob.glob(os.path.join(d, 'v.*')))[0]


def frames(video, d, strip, level):
    """Bottom strip, twice a second, white text kept black on white."""
    top, bottom = strip
    f = os.path.join(d, 'f')
    os.makedirs(f)
    crop = f"crop=iw*0.7:ih*{bottom - top}:iw*0.15:ih*{top}"
    subprocess.run(['ffmpeg', '-v', 'error', '-i', video, '-vf',
                    f"fps=2,{crop},scale=1100:-2:flags=lanczos,format=gray,lut=y='if(gt(val\\,{level})\\,0\\,255)'", os.path.join(f, '%05d.png')],
                   check=True)
    return sorted(glob.glob(os.path.join(f, '*.png')))


def ocr(png):
    r = subprocess.run(['tesseract', png, '-', '--psm', '6'], capture_output=True, text=True)
    return re.sub(r'\s+', ' ', r.stdout).strip()


def readings(pngs, W):
    """[(seconds, text)] for frames that hold real words; one entry per change."""
    with cf.ThreadPoolExecutor(os.cpu_count() or 4) as ex:
        texts = list(ex.map(ocr, pngs))
    out, prev = [], ''
    for k, t in enumerate(texts):
        long = [w for w in re.findall(r"[A-Za-z']+", t) if len(w) >= 3]
        good = [w for w in long if known(w, W)]
        if len(good) < 2 or len(good) / max(1, len(long)) < 0.8:
            prev = ''
            continue
        t = re.sub(r"[^A-Za-z0-9 ,.'?!\-:]", '', t)
        t = re.sub(r"^[^A-Za-z]*(?:[A-Za-z]{1,2}\s+){0,2}(?=[A-Z])", '', t).strip()
        if t.lower() != prev.lower():
            out.append((k / 2, t))
        prev = t
    return out


def merge_readings(L, W):
    """The same subtitle read several times, slightly differently: keep the best reading of each."""
    norm = lambda t: re.sub(r'[^a-z ]', '', t.lower().replace('-', ' ').replace(':', ' '))
    def score(t):
        toks = re.findall(r"[A-Za-z']+", t)
        good = sum(known(w, W) for w in toks)
        return good - 0.5 * len(re.findall(r'[:\-;]', t)) - 2 * (len(toks) - good) / max(1, len(toks))
    groups = []
    for s, t in L:
        if groups and s - groups[-1][-1][0] <= 8 and \
                difflib.SequenceMatcher(None, norm(groups[-1][-1][1]), norm(t)).ratio() > 0.72:
            groups[-1].append((s, t))
        else:
            groups.append([(s, t)])
    out = []
    for g in groups:
        best = max(g, key=lambda x: (score(x[1]), len(x[1])))[1]
        best = re.sub(r'\s*[:\-]\s*(?=[a-z])', ' ', best)
        # stray letters the background left at the ends
        best = re.sub(r'^(?:\W*\b[A-Za-z]{1,2}\b\W*)+(?=[A-Z])', '', best)
        best = re.sub(r'(?:\s+\S{1,3}){1,6}\s*$', lambda m: '' if not re.search(r'[A-Za-z]{2,}', m.group(0)) or
                      sum(known(w, W) for w in re.findall(r'[A-Za-z]+', m.group(0))) == 0 else m.group(0), best)
        best = re.sub(r'\s+', ' ', best).strip(' ,')
        best = tidy(best, W)
        if best:
            out.append((g[0][0], best))
    return out


def tidy(t, W):
    """Stray letters the background left at either end, OCR's usual slips; '' if no real line is left."""
    toks = t.split()
    def real(w):
        return known(w, W) and (len(re.sub(r'[^A-Za-z]', '', w)) >= 2 or w.lower() in ('a', 'i'))
    # a few lowercase scraps before the first capitalized word
    for k, w in enumerate(toks[:3]):
        if re.match(r'[A-Z¿¡"]', w) and k:
            if all(not re.match(r'[A-Z]', x) for x in toks[:k]):
                toks = toks[k:]
            break
    # scraps after the last real word: short bits, or not in the dictionary
    while toks and (not real(toks[-1]) or len(re.sub(r'[^A-Za-z]', '', toks[-1])) <= 2 and
                    re.sub(r'[^A-Za-z]', '', toks[-1]).lower() not in ('a', 'i', 'it', 'is', 'us', 'me', 'up', 'go',
                                                                     'do', 'so', 'no', 'we', 'he', 'to', 'in', 'on',
                                                                     'of', 'at', 'or', 'be', 'my', 'by', 'an', 'as')):
        toks.pop()
    t = ' '.join(toks)
    t = re.sub(r'\b1 (?=(was|am|saw|can|don|think|have)\b)', 'I ', t)
    t = re.sub(r'\bIm\b', "I'm", t)
    t = re.sub(r'\bis saw\b', 'I saw', t)
    words = re.findall(r"[A-Za-z']+", t)
    good = [w for w in words if known(w, W)]
    COMMON = {'a', 'i', 'an', 'as', 'at', 'be', 'by', 'do', 'go', 'he', 'if', 'in', 'is', 'it', 'me', 'my', 'no',
              'of', 'oh', 'ok', 'on', 'or', 'so', 'to', 'up', 'us', 'we', 'ow', 'im', 'am', 'id'}
    scraps = [x for x in t.split() if len(re.sub(r'[^A-Za-z]', '', x)) <= 2 and re.sub(r'[^A-Za-z]', '', x).lower()
              not in COMMON or re.search(r'[a-z][A-Z]', x) or re.fullmatch(r'[A-Z]{2,4}', x) and len(t.split()) <= 6]
    if len(scraps) > max(1, len(t.split()) // 5):
        return ''
    if len([w for w in good if len(w) >= 3]) < 2 or len(good) / max(1, len(words)) < 0.75 or \
            len(re.sub(r'[^A-Za-z]', '', t)) < 12:
        return ''
    return t.strip(' ,:')


def stamp(sec):
    sec = int(sec)
    return f'{sec // 60}:{sec % 60:02d}' if sec < 3600 else f'{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}'


def spoken_lines(url):
    """The captions as sentences with their start times."""
    vtt, _ = fetch_vtt(url)
    if vtt:
        cues = parse_vtt(vtt)
    else:                        # YouTube refusing yt-dlp for now (429): the other road
        try:
            from youtube_transcript_api import YouTubeTranscriptApi
            vid = re.search(r'(?:v=|youtu\.be/|shorts/)([\w-]{11})', url).group(1)
            cues = [(x.start, x.text.replace('\n', ' ')) for x in
                    YouTubeTranscriptApi().fetch(vid, languages=['en', 'en-US', 'en-GB'])]
            print('Captions came by the backup road (youtube-transcript-api).', file=sys.stderr)
        except Exception as e:
            print(f'No captions: {e}', file=sys.stderr)
            return []
    out, cur, start = [], [], None
    for s, t in cues:
        if start is None:
            start = s
        cur.append(t)
        joined = ' '.join(cur)
        if re.search(r'[.?!]["\']?$', t) and len(joined) > 60 or len(joined) > 400:
            out.append((start, joined))
            cur, start = [], None
    if cur:
        out.append((start, ' '.join(cur)))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('url')
    ap.add_argument('-o', '--output')
    ap.add_argument('--only-screen', action='store_true')
    ap.add_argument('--strip', default='0.80,0.98')
    ap.add_argument('--level', type=int, default=205)
    a = ap.parse_args()
    for tool in ('yt-dlp', 'ffmpeg', 'tesseract'):
        if not shutil.which(tool):
            sys.exit(f'{tool} is missing (see the setup line at the top of this file)')
    W = words()
    d = tempfile.mkdtemp(prefix='ytsubs-')
    try:
        r = subprocess.run(['yt-dlp', '--print', 'title', '--skip-download', '-q', '--no-warnings', a.url],
                           capture_output=True, text=True)
        title = r.stdout.strip().splitlines()[0] if r.stdout.strip() else ''
        print('Downloading the video ...', file=sys.stderr)
        video = download(a.url, d)
        print('Reading the subtitles off the picture ...', file=sys.stderr)
        screen = merge_readings(readings(frames(video, d, tuple(map(float, a.strip.split(','))), a.level), W), W)
        spoken = [] if a.only_screen else spoken_lines(a.url)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    items = [(s, 0, t) for s, t in spoken] + [(s, 1, t) for s, t in screen]
    items.sort(key=lambda x: (x[0], x[1]))
    lines = [f'Video: {title}', a.url, '',
             'Spoken: what YouTube\'s captions heard.  On screen: the subtitles in the picture (read by OCR, so a',
             'word may be off here and there; lines over bright backgrounds can be missed).', '']
    for s, kind, t in items:
        lines.append(f"[{stamp(s)}] {'On screen' if kind else 'Spoken'}: {t}")
    text = '\n'.join(lines) + '\n'
    if a.output:
        open(a.output, 'w', encoding='utf-8').write(text)
        print(f'Saved {a.output}', file=sys.stderr)
    sys.stdout.write(text)


if __name__ == '__main__':
    main()

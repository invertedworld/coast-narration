#!/usr/bin/env python3
"""Production pipeline for Coast's narration library.

    narr.py render  <id> (--text "..." | --file script.txt) [--model M] [--stability S] [--similarity S] [--style S] [--speed S]
    narr.py propose <id> --trigger T [--night yes|no] [--hours FROM TO] [--min-play MIN] [--after ID ...]
                         [--priority N] [--repeat] [--again MIN] [--note "..."]
    narr.py show    [<id>]          a staged narration, or all of them
    narr.py play    <id>            plays a staged clip on this Mac
    narr.py deploy  <id> [...]      copies approved clips into the library, updates narrations.json, commits and pushes
    narr.py list                    the narrations in the library
    narr.py retract <id>            removes a narration from the library and pushes
    narr.py check                   validates the library and compares it with what GitHub Pages serves

A narration is rendered into staging/<id>/ (not tracked by git): clip.mp3, render.json (ElevenLabs' answer, without the
audio) and entry.json (the text, the caption cues and the proposal). Nothing is published until deploy.

The ElevenLabs key is read from $ELEVENLABS_API_KEY or from the login keychain (service "elevenlabs-api").
"""
import argparse, base64, datetime, json, os, re, shutil, subprocess, sys, time, urllib.error, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STAGE = os.path.join(ROOT, 'staging')
INDEX = os.path.join(ROOT, 'narrations.json')
TRIGGERS = os.path.join(ROOT, 'triggers.json')
PUBLIC = 'https://invertedworld.github.io/coast-narration/'
VOICE = 'fjnwTZkKtQOJaYzGLa6n'
MODEL = 'eleven_multilingual_v2'
LUFS = -18          # loudness every clip is normalised to, so that one narration is not louder than another
ID_RE = re.compile(r'^[a-z0-9][a-z0-9-]{1,47}$')


def die(msg):
    sys.exit('narr: ' + msg)


def load(p, default=None):
    if not os.path.exists(p):
        return default
    with open(p) as f:
        return json.load(f)


def save(p, obj):
    with open(p + '.tmp', 'w') as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write('\n')
    os.replace(p + '.tmp', p)


def api_key():
    k = os.environ.get('ELEVENLABS_API_KEY')
    if not k:
        r = subprocess.run(['security', 'find-generic-password', '-s', 'elevenlabs-api', '-w'], capture_output=True, text=True)
        k = r.stdout.strip()
    if not k:
        die('no ElevenLabs API key: set ELEVENLABS_API_KEY or store it in the keychain under the service "elevenlabs-api"')
    return k


def eleven(path, body=None):
    req = urllib.request.Request('https://api.elevenlabs.io' + path, data=json.dumps(body).encode() if body is not None else None,
                                 headers={'xi-api-key': api_key(), 'Content-Type': 'application/json', 'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        die(f'ElevenLabs answered {e.code}: {e.read().decode(errors="replace")[:400]}')


# ---------------------------------------------------------------------------------------------------------- captions

def phrases(text, longest=100):
    """Splits the text into caption phrases: at the end of each sentence, and a sentence longer than `longest`
    characters at the clause break nearest its middle, repeatedly. Returns (start, end) character spans."""
    spans, i = [], 0
    for m in re.finditer(r'[.?!…]+["”’)\]]*(?=\s|$)', text):
        spans.append((i, m.end()))
        i = m.end()
    if text[i:].strip():
        spans.append((i, len(text)))
    out = []

    def split(a, b):
        while a < b and text[a].isspace():
            a += 1
        if b - a <= longest:
            if b > a:
                out.append((a, b))
            return
        mid = (a + b) / 2
        cuts = [m.end() for m in re.finditer(r'[,;:—–]\s', text[a:b])]
        cuts = [a + c for c in cuts if 15 < c < b - a - 15]
        if not cuts:
            out.append((a, b))
            return
        c = min(cuts, key=lambda c: abs(c - mid))
        split(a, c)
        split(c, b)

    for a, b in spans:
        split(a, b)
    return out


def cues_from(text, al, duration):
    chars, st, en = al['characters'], al['character_start_times_seconds'], al['character_end_times_seconds']
    exact = ''.join(chars) == text
    cues = []
    for a, b in phrases(text):
        seg = text[a:b].strip()
        if exact:
            t0, t1 = st[a], en[b - 1]
        else:   # the alignment does not match the text character for character: spread the time by length
            t0, t1 = duration * a / len(text), duration * b / len(text)
        cues.append({'t': round(t0, 2), 'e': round(t1, 2), 'text': seg})
    return cues, exact


def audio_seconds(p):
    r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', p], capture_output=True, text=True)
    return round(float(r.stdout.strip()), 2)


def normalise(p):
    """Two-pass EBU R128 loudness normalisation to LUFS, keeping the timing of the samples unchanged."""
    if not shutil.which('ffmpeg'):
        print('narr: ffmpeg not found; the clip is left at the level ElevenLabs gave it')
        return None
    f = f'loudnorm=I={LUFS}:TP=-1.5:LRA=11'
    r = subprocess.run(['ffmpeg', '-hide_banner', '-i', p, '-af', f + ':print_format=json', '-f', 'null', '-'], capture_output=True, text=True)
    m = re.search(r'\{[^{}]*"input_i"[^{}]*\}', r.stderr)
    if not m:
        return None
    s = json.loads(m.group(0))
    f2 = (f + f":measured_I={s['input_i']}:measured_TP={s['input_tp']}:measured_LRA={s['input_lra']}"
          f":measured_thresh={s['input_thresh']}:offset={s['target_offset']}:linear=true")
    tmp = p + '.norm.mp3'
    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', p, '-af', f2, '-ar', '44100', '-ac', '1', '-b:a', '128k', tmp], check=True)
    os.replace(tmp, p)
    return float(s['input_i'])


# ---------------------------------------------------------------------------------------------------------- commands

def stage_dir(i):
    if not ID_RE.match(i):
        die(f'"{i}" is not a valid id: lower-case letters, digits and hyphens, 2 to 48 characters')
    return os.path.join(STAGE, i)


def cmd_render(a):
    d = stage_dir(a.id)
    text = a.text if a.text is not None else open(a.file).read()
    text = re.sub(r'\s+', ' ', text).strip()
    if not text:
        die('the script is empty')
    os.makedirs(d, exist_ok=True)
    vs = {k: v for k, v in (('stability', a.stability), ('similarity_boost', a.similarity), ('style', a.style), ('speed', a.speed)) if v is not None}
    body = {'text': text, 'model_id': a.model}
    if vs:
        body['voice_settings'] = vs
    print(f'narr: rendering {a.id} ({len(text)} characters) with voice {VOICE}, model {a.model}')
    r = eleven(f'/v1/text-to-speech/{VOICE}/with-timestamps?output_format=mp3_44100_128', body)
    clip = os.path.join(d, 'clip.mp3')
    with open(clip, 'wb') as f:
        f.write(base64.b64decode(r['audio_base64']))
    loud = normalise(clip)
    dur = audio_seconds(clip)
    al = r.get('alignment') or r.get('normalized_alignment')
    cues, exact = cues_from(text, al, dur)
    save(os.path.join(d, 'render.json'), {k: v for k, v in r.items() if k != 'audio_base64'})
    old = load(os.path.join(d, 'entry.json'), {})
    e = {'id': a.id, 'text': text, 'duration': dur, 'cues': cues,
         'voice': VOICE, 'model': a.model, 'settings': vs,
         'rendered': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}
    for k in ('trigger', 'when', 'priority', 'once', 'again', 'note'):   # a re-render keeps its proposal
        if k in old:
            e[k] = old[k]
    save(os.path.join(d, 'entry.json'), e)
    print(f'narr: {clip}: {dur} s' + (f', normalised from {loud:.1f} to {LUFS} LUFS' if loud is not None else ''))
    if not exact:
        print('narr: the alignment did not match the script exactly; the captions are timed by length')
    for c in cues:
        print(f'  {c["t"]:6.2f}–{c["e"]:6.2f}  {c["text"]}')


def cmd_propose(a):
    d = stage_dir(a.id)
    p = os.path.join(d, 'entry.json')
    e = load(p) or die(f'{a.id} has not been rendered')
    T = load(TRIGGERS)['triggers']
    if a.trigger not in T:
        die(f'unknown trigger "{a.trigger}"; the triggers are: ' + ', '.join(T))
    when = {}
    if a.night:
        when['night'] = a.night == 'yes'
    if a.hours:
        when['hours'] = a.hours
    if a.min_play:
        when['minPlayMinutes'] = a.min_play
    if a.after:
        when['after'] = a.after
    e.update(trigger=a.trigger, when=when, priority=a.priority, once=not a.repeat)
    e.pop('again', None)
    if a.repeat:
        e['again'] = a.again
    if a.note:
        e['note'] = a.note
    save(p, e)
    show(e)


def show(e):
    print(f'{e["id"]}  ({e["duration"]} s, {e["model"]})')
    print(f'  "{e["text"]}"')
    if 'trigger' in e:
        w = e.get('when') or {}
        print(f'  trigger: {e["trigger"]}   priority: {e.get("priority", 0)}   '
              + ('once only' if e.get('once', True) else f'may repeat after {e.get("again", 60)} min')
              + ('   when: ' + json.dumps(w) if w else ''))
        if e.get('note'):
            print(f'  note: {e["note"]}')
    else:
        print('  no proposal yet')
    for c in e['cues']:
        print(f'    {c["t"]:6.2f}–{c["e"]:6.2f}  {c["text"]}')


def cmd_show(a):
    ids = [a.id] if a.id else sorted(x for x in os.listdir(STAGE) if os.path.exists(os.path.join(STAGE, x, 'entry.json'))) if os.path.isdir(STAGE) else []
    if not ids:
        print('narr: nothing is staged')
    for i in ids:
        show(load(os.path.join(stage_dir(i), 'entry.json')) or die(f'{i} is not staged'))
        print()


def cmd_play(a):
    subprocess.run(['afplay', os.path.join(stage_dir(a.id), 'clip.mp3')])


def git(*args, check=True):
    return subprocess.run(['git', '-C', ROOT, *args], check=check, capture_output=True, text=True)


def library():
    return load(INDEX, {'version': 0, 'gap': 180, 'narrations': []})


def publish(lib, msg):
    lib['version'] = lib.get('version', 0) + 1
    lib['updated'] = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    lib['narrations'].sort(key=lambda n: (n['trigger'], n['id']))
    save(INDEX, lib)
    git('add', '-A', 'narrations.json', 'clips')
    git('commit', '-q', '-m', f'{msg} (library version {lib["version"]})')
    r = git('push', '-q', 'origin', 'main', check=False)
    if r.returncode:
        die('the push failed: ' + r.stderr.strip())
    print(f'narr: pushed library version {lib["version"]}; waiting for GitHub Pages to serve it')
    for _ in range(60):
        time.sleep(5)
        try:
            with urllib.request.urlopen(urllib.request.Request(PUBLIC + 'narrations.json?t=' + str(time.time()), headers={'Cache-Control': 'no-cache'}), timeout=20) as r:
                if json.load(r).get('version') == lib['version']:
                    print(f'narr: live at {PUBLIC}narrations.json')
                    return
        except Exception:
            pass
    print('narr: GitHub Pages has not yet served the new version; run "narr.py check" in a few minutes')


def cmd_deploy(a):
    lib = library()
    T = load(TRIGGERS)['triggers']
    staged = []
    for i in a.ids:
        e = load(os.path.join(stage_dir(i), 'entry.json')) or die(f'{i} is not staged')
        if e.get('trigger') not in T:
            die(f'{i} has no valid proposal; run "narr.py propose" first')
        staged.append(e)
    for e in staged:
        shutil.copyfile(os.path.join(stage_dir(e['id']), 'clip.mp3'), os.path.join(ROOT, 'clips', e['id'] + '.mp3'))
        n = {k: e[k] for k in ('id', 'trigger', 'text', 'duration', 'cues', 'priority', 'once', 'when', 'again', 'note', 'voice', 'model', 'rendered') if k in e}
        n['file'] = 'clips/' + e['id'] + '.mp3'
        lib['narrations'] = [x for x in lib['narrations'] if x['id'] != e['id']] + [n]
    publish(lib, 'Deploy ' + ', '.join(a.ids))
    for e in staged:   # what is deployed leaves staging; the library holds it now
        shutil.rmtree(stage_dir(e['id']))


def cmd_list(a):
    lib = library()
    print(f'library version {lib.get("version")}, {len(lib["narrations"])} narrations, gap {lib.get("gap")} s')
    for n in lib['narrations']:
        print(f'  {n["trigger"]:<17} {n["id"]:<28} {n["duration"]:5.1f} s  p{n.get("priority", 0)}  {n["text"][:70]}')


def cmd_retract(a):
    lib = library()
    if not any(n['id'] == a.id for n in lib['narrations']):
        die(f'{a.id} is not in the library')
    lib['narrations'] = [n for n in lib['narrations'] if n['id'] != a.id]
    f = os.path.join(ROOT, 'clips', a.id + '.mp3')
    if os.path.exists(f):
        os.remove(f)
    publish(lib, 'Retract ' + a.id)


def cmd_check(a):
    lib, T, bad = library(), load(TRIGGERS)['triggers'], 0
    for n in lib['narrations']:
        if n['trigger'] not in T:
            print(f'  {n["id"]}: unknown trigger {n["trigger"]}'); bad += 1
        if not os.path.exists(os.path.join(ROOT, n['file'])):
            print(f'  {n["id"]}: {n["file"]} is missing'); bad += 1
        for x in (n.get('when') or {}).get('after', []):
            if not any(m['id'] == x for m in lib['narrations']):
                print(f'  {n["id"]}: waits for {x}, which is not in the library'); bad += 1
    try:
        with urllib.request.urlopen(PUBLIC + 'narrations.json?t=' + str(time.time()), timeout=20) as r:
            live = json.load(r)
            cors = r.headers.get('Access-Control-Allow-Origin')
        print(f'narr: local version {lib.get("version")}, served version {live.get("version")}, CORS {cors}')
    except Exception as e:
        print(f'narr: {PUBLIC}narrations.json could not be read: {e}'); bad += 1
    print('narr: the library is in order' if not bad else f'narr: {bad} problem(s)')
    sys.exit(1 if bad else 0)


def main():
    p = argparse.ArgumentParser(description='Coast narration pipeline')
    s = p.add_subparsers(dest='cmd', required=True)
    r = s.add_parser('render'); r.add_argument('id'); g = r.add_mutually_exclusive_group(required=True)
    g.add_argument('--text'); g.add_argument('--file')
    r.add_argument('--model', default=MODEL)
    for k in ('stability', 'similarity', 'style', 'speed'):
        r.add_argument('--' + k, type=float)
    r = s.add_parser('propose'); r.add_argument('id'); r.add_argument('--trigger', required=True)
    r.add_argument('--night', choices=['yes', 'no']); r.add_argument('--hours', nargs=2, type=float, metavar=('FROM', 'TO'))
    r.add_argument('--min-play', type=float); r.add_argument('--after', nargs='+')
    r.add_argument('--priority', type=int, default=0); r.add_argument('--repeat', action='store_true'); r.add_argument('--again', type=float, default=60)
    r.add_argument('--note')
    r = s.add_parser('show'); r.add_argument('id', nargs='?')
    r = s.add_parser('play'); r.add_argument('id')
    r = s.add_parser('deploy'); r.add_argument('ids', nargs='+')
    s.add_parser('list')
    r = s.add_parser('retract'); r.add_argument('id')
    s.add_parser('check')
    a = p.parse_args()
    globals()['cmd_' + a.cmd](a)


if __name__ == '__main__':
    main()

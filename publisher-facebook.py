import os, json, random, subprocess, tempfile, time, sys, hashlib
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlparse

STATE = Path('facebook-state.json')
MODE = os.environ['MODE']

def safe_exception(kind, value, traceback):
    if isinstance(value, RuntimeError) and str(value).startswith('Facebook HTTP '):
        print(str(value), file=sys.stderr)
    else:
        print('Execution failed:', kind.__name__, file=sys.stderr)

sys.excepthook = safe_exception

def now():
    return datetime.now(ZoneInfo('Africa/Cairo'))

def load():
    s = json.loads(STATE.read_text()) if STATE.exists() else dict(used=[], last=None, day=None, count=0, pending=None)
    if not isinstance(s['used'], list) or not isinstance(s['count'], int) or s['count'] < 0:
        raise SystemExit('Invalid Facebook state')
    return s

def output(key, value):
    with open(os.environ['GITHUB_OUTPUT'], 'a') as f:
        f.write(f'{key}={value}\n')

def daily_limit():
    n = int(os.getenv('FB_DAILY_LIMIT') or '5')
    if n not in (1, 2, 3, 4, 5):
        raise SystemExit('FB_DAILY_LIMIT must be between 1 and 5')
    return n

def effective_count(s, day):
    confirmed = s['count'] if s['day'] == day else 0
    reserved = sum(p.get('slot_reserved') is True and p.get('day') == day
                   for p in s.get('unconfirmed', []))
    return confirmed + reserved

def due(s):
    t = now()
    count = effective_count(s, t.date().isoformat())
    minute = t.hour * 60 + t.minute
    schedules = {
        1: [21],
        2: [17, 21],
        3: [12, 17, 21],
        4: [9, 12, 17, 21],
        5: [9, 12, 15, 17, 21],
    }
    slots = [hour * 60 for hour in schedules[daily_limit()]]
    return minute <= 23*60+55 and count < sum(minute >= slot for slot in slots)

if '--plan' in sys.argv:
    run = MODE in ('fb_preview', 'fb_publish')
    if MODE == 'auto' and os.getenv('FB_ENABLED') == 'true':
        s = load()
        run = bool(s.get('pending')) or due(s)
    output('fb_run', str(run).lower())
    print('Facebook due:', run)
    sys.exit(0)

import requests
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

s = load()
if MODE not in ('auto', 'fb_preview', 'fb_publish'):
    raise SystemExit('Invalid Facebook mode')

def save(message):
    STATE.write_text(json.dumps(s, ensure_ascii=False, indent=2) + '\n')
    for args in [('config','user.name','github-actions[bot]'), ('config','user.email','41898282+github-actions[bot]@users.noreply.github.com'), ('add',str(STATE)), ('commit','-m',message), ('push','origin','HEAD:main')]:
        subprocess.run(['git', *args], check=True)

def quarantine_pending(reason):
    pending = s.get('pending')
    if not pending:
        return
    entry = dict(pending, reason=reason, slot_reserved=True)
    records = s.setdefault('unconfirmed', [])
    if not any(p.get('fingerprint') == entry['fingerprint'] for p in records):
        records.append(entry)
    s['pending'] = None
    save('Quarantine unconfirmed Facebook Reel and reserve slot')
    print('::warning::Facebook publication unconfirmed; video excluded and daily slot reserved')

# A cancelled or interrupted run may leave a checkpoint. Never resend it.
# Preview is read-only, so it does not recover or change publication state.
if s.get('pending') and MODE != 'fb_preview':
    quarantine_pending('Recovered unresolved publication from previous run')

if MODE == 'auto' and not due(s):
    output('result', 'skipped_daily_limit')
    sys.exit(0)
if MODE == 'fb_publish' and effective_count(s, now().date().isoformat()) >= daily_limit():
    output('result', 'skipped_daily_limit')
    sys.exit(0)

page = os.environ['FB_PAGE_ID'].strip()
token = os.environ['FB_PAGE_ACCESS_TOKEN'].strip()
base = 'https://graph.facebook.com/' + (os.getenv('FB_API_VERSION') or 'v25.0')
headers = {'Authorization': 'Bearer ' + token}

def check(r):
    try:
        d = r.json()
    except ValueError:
        raise RuntimeError(f'Facebook HTTP {r.status_code}') from None
    if not r.ok or 'error' in d:
        e = d.get('error', {})
        raise RuntimeError(f"Facebook HTTP {r.status_code}, code {e.get('code')}, subcode {e.get('error_subcode')}")
    return d

me = check(requests.get(base+'/me', headers=headers, params={'fields':'id,name'}, timeout=30))
if str(me.get('id')) != page:
    raise SystemExit('Wrong Facebook Page token; no publication')
print('Facebook page verified')
creds = service_account.Credentials.from_service_account_info(json.loads(os.environ['GOOGLE_JSON']), scopes=['https://www.googleapis.com/auth/drive.readonly'])
drive = build('drive','v3',credentials=creds,cache_discovery=False)
folder = os.environ['FOLDER_ID'].strip()
files, cursor = [], None
while True:
    r = drive.files().list(q=f"'{folder}' in parents and trashed=false", fields='nextPageToken,files(id,name)', pageToken=cursor,pageSize=100).execute()
    files.extend(r.get('files',[]))
    cursor = r.get('nextPageToken')
    if not cursor: break
def fingerprint(v):
    return hashlib.sha256(v['id'].encode('utf-8')).hexdigest()

quarantined = {p['fingerprint'] for p in s.get('unconfirmed', [])}
if s.get('pending'):
    quarantined.add(s['pending']['fingerprint'])
videos = [v for v in files if v['name'].lower().endswith('.mp4') and fingerprint(v) not in quarantined]
if not videos:
    output('result','skipped_empty'); sys.exit(0)

used = set(s['used']) & {fingerprint(v) for v in videos}
available = [v for v in videos if fingerprint(v) not in used]
new_cycle = not available
if new_cycle:
    available = [v for v in videos if fingerprint(v) != s['last']] or videos
v = random.choice(available)
title = Path(v['name']).stem
sidecars = [f for f in files if f['name'] == title+'.txt']
if len(sidecars)>1: raise SystemExit('Duplicate caption sidecars')
caption = drive.files().get_media(fileId=sidecars[0]['id']).execute().decode('utf-8-sig').strip() if sidecars else title
caption = '\n\n'.join(x for x in (caption or title, os.getenv('FB_CAPTION','').strip(), os.getenv('FB_HASHTAGS','').strip()) if x)
print('Video and caption selected; library count:', len(videos))
if MODE == 'fb_preview':
    output('result','preview'); sys.exit(0)

endpoint = base+'/'+page+'/video_reels'
with tempfile.TemporaryDirectory() as td:
    filename = Path(td)/'reel.mp4'
    with filename.open('wb') as f:
        dl = MediaIoBaseDownload(f,drive.files().get_media(fileId=v['id']))
        done = False
        while not done: _, done = dl.next_chunk()
    start = check(requests.post(endpoint,headers=headers,data={'upload_phase':'start'},timeout=60))
    vid = str(start['video_id'])
    uri = start['upload_url']
    url = urlparse(uri)
    if url.scheme != 'https' or url.netloc != 'rupload.facebook.com':
        raise SystemExit('Unexpected upload URL')
    with filename.open('rb') as f:
        result = check(requests.post(uri,headers={'Authorization':'OAuth '+token,'offset':'0','file_size':str(filename.stat().st_size),'Content-Type':'application/octet-stream'},data=f,timeout=240,allow_redirects=False))
    if result.get('success') is not True: raise SystemExit('Facebook upload not confirmed')
    day = now().date().isoformat()
    if (MODE == 'auto' and not due(s)) or effective_count(s, day) >= daily_limit():
        output('result','skipped_daily_limit'); sys.exit(0)
    s['pending'] = dict(fingerprint=fingerprint(v),day=day,new_cycle=new_cycle)
    save('Checkpoint before Facebook publication')
    try:
        result = check(requests.post(endpoint,headers=headers,data={'video_id':vid,'upload_phase':'finish','video_state':'PUBLISHED','description':caption},timeout=60))
        if result.get('success') is not True: raise SystemExit('Facebook publish request not confirmed')
        for _ in range(30):
            try:
                status = check(requests.get(base+'/'+vid,headers=headers,params={'fields':'status'},timeout=20)).get('status',{})
            except requests.RequestException:
                print('Status check temporarily unavailable; retrying')
                time.sleep(10)
                continue
            except RuntimeError as exc:
                if 'code 100,' not in str(exc):
                    raise
                print('Video status not yet accessible (Meta code 100); retrying')
                time.sleep(10)
                continue
            phase = status.get('publishing_phase',{}).get('status')
            print('Facebook publishing phase:',phase)
            if phase == 'error' or status.get('video_status') == 'error': raise SystemExit('Facebook processing failed')
            if phase == 'complete': break
            time.sleep(10)
        else: raise SystemExit('Facebook confirmation timeout')
    except (Exception, SystemExit):
        quarantine_pending('Publication request or confirmation failed')
        output('result', 'unconfirmed')
        raise
    s.update(used=sorted((set() if new_cycle else used)|{fingerprint(v)}),last=fingerprint(v),day=day,count=(s['count'] if s['day']==day else 0)+1,pending=None)
    save('Record confirmed Facebook Reel')
    output('result','published')
    print('Facebook Reel published and recorded')
